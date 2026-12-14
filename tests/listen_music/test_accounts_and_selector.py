from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from run.streaming_media.service.listen_music.accounts import (
    AccountManager,
    CredentialStore,
    map_bili_dynamic_cookies,
    normalize_cookies,
)
from run.streaming_media.service.listen_music.selector import (
    FastMusicSelector,
    parse_selector_reply,
    resolve_selector_endpoint,
)
from run.streaming_media.service.listen_music.services import MusicCandidateSummary


def test_bili_dynamic_cookie_mapping_and_sanitization() -> None:
    mapped = map_bili_dynamic_cookies(
        {
            "sessdata": "s_val",
            "dedeuserid": "12345",
            "bili_jct": "jct_val",
            "buvid3": "b3_val",
            "ac_time_value": "ac_val",
            "subscribe_group_id": "ignored",
        }
    )
    assert mapped == {
        "SESSDATA": "s_val",
        "DedeUserID": "12345",
        "bili_jct": "jct_val",
        "buvid3": "b3_val",
        "ac_time_value": "ac_val",
    }

    cleaned = normalize_cookies(
        {"SESSDATA": "good", "bad\r\nname": "v", "k": "a;b", "k2": "line\nbreak"}
    )
    assert cleaned == {"SESSDATA": "good"}


@pytest.mark.asyncio
async def test_account_priority_and_logout_preserves_fallback(tmp_path: Path) -> None:
    store = CredentialStore(tmp_path / "accounts.json")
    fallback_cookies = {"SESSDATA": "fallback_sess", "DedeUserID": "999"}
    manager = AccountManager(store, fallback_getter=lambda: fallback_cookies)

    # 1. 无独立文件 -> 复用 bili_dynamic
    source, cookies, _, _ = await manager.resolve_cookies()
    assert source == "bili_dynamic"
    assert cookies == fallback_cookies

    # 2. 保存独立凭证 -> 优先使用 local，且 repr 不泄露 Cookie
    record = await manager.save_local_cookies(
        {"SESSDATA": "local_secret_value", "DedeUserID": "100"},
        display_name="测试号",
    )
    assert "local_secret_value" not in repr(record)
    source, cookies, profile, _ = await manager.resolve_cookies()
    assert source == "local"
    assert cookies["SESSDATA"] == "local_secret_value"
    assert profile is not None and profile.display_name == "测试号"

    # 3. 登出仅删独立文件，回退恢复 bili_dynamic，原 fallback 数据不受影响
    assert await manager.logout_local() is True
    assert not (tmp_path / "accounts.json").exists()
    source, cookies, _, _ = await manager.resolve_cookies()
    assert source == "bili_dynamic"
    assert cookies == fallback_cookies

    # 4. 无 fallback 时进入匿名模式
    anon_manager = AccountManager(store, fallback_getter=lambda: {})
    status = await anon_manager.get_status()
    assert status.source == "anonymous"


def test_selector_endpoint_fallback_chain() -> None:
    # 关闭选曲器
    cfg_off = {"streaming_media": {"config": {"listen_music": {"selector": {"enable": False}}}}}
    assert resolve_selector_endpoint(cfg_off) is None

    # 独立配置优先
    cfg_custom = {
        "streaming_media": {
            "config": {
                "listen_music": {
                    "selector": {
                        "enable": True,
                        "api_key": "sk-sel",
                        "base_url": "https://sel.example/v1",
                        "model": "fast-1",
                        "confidence_threshold": 0.7,
                    }
                }
            }
        },
        "core_reply": {
            "config": {
                "trigger_llm": {"api_key": "sk-trig", "base_url": "https://trig.example/v1", "model": "trig-1"},
                "llm": {"provider": "openai", "openai": {"api_keys": ["sk-main"], "model": "main-1"}},
            }
        },
    }
    ep = resolve_selector_endpoint(cfg_custom)
    assert ep is not None
    assert ep.provider == "openai"
    assert ep.api_key == "sk-sel"
    assert ep.model == "fast-1"
    assert ep.confidence_threshold == 0.7
    assert "sk-sel" not in repr(ep)

    # 留空回退 trigger_llm，再缺项回退主 OpenAI
    cfg_trigger = {
        "streaming_media": {"config": {"listen_music": {"selector": {"enable": True}}}},
        "core_reply": {
            "config": {
                "trigger_llm": {"api_key": "", "base_url": "", "model": "flash-model"},
                "llm": {
                    "provider": "openai",
                    "openai": {"api_keys": ["sk-main"], "base_url": "https://main.example/v1", "model": "pro-model"},
                },
            }
        },
    }
    ep2 = resolve_selector_endpoint(cfg_trigger)
    assert ep2 is not None
    assert ep2.api_key == "sk-main"
    assert ep2.model == "flash-model"
    assert ep2.base_url == "https://main.example/v1"

    # 主模型为 Gemini 时回退 Gemini
    cfg_gemini = {
        "streaming_media": {"config": {"listen_music": {"selector": {"enable": True}}}},
        "core_reply": {
            "config": {
                "trigger_llm": {"api_key": "", "base_url": "", "model": ""},
                "llm": {
                    "provider": "gemini",
                    "openai": {"api_keys": ["xxx"], "model": "gpt"},
                    "gemini": {"api_keys": ["gm-key"], "model": "gemini-2.0-flash"},
                },
            }
        },
    }
    ep3 = resolve_selector_endpoint(cfg_gemini)
    assert ep3 is not None
    assert ep3.provider == "gemini"
    assert ep3.model == "gemini-2.0-flash"


@pytest.mark.parametrize(
    ("raw", "valid", "expected"),
    [
        ('{"position": 2, "confidence": 0.9}', {1, 2, 3}, 2),
        ('```json\n{"position": 1, "confidence": 0.8}\n```', {1, 2}, 1),
        ('结果如下：{"position": 3, "confidence": 0.75} 完毕', {1, 2, 3}, 3),
        ('{"position": 2, "confidence": 0.5}', {1, 2, 3}, None),
        ('{"position": 1, "confidence": 0.3}', {1}, 1),
        ('{"position": 0, "confidence": 0}', {1, 2}, None),
        ('{"position": 9, "confidence": 0.99}', {1, 2}, None),
        ("not json", {1, 2}, None),
    ],
)
def test_parse_selector_reply(raw: str, valid: set[int], expected: int | None) -> None:
    assert parse_selector_reply(raw, valid, confidence_threshold=0.65) == expected


@pytest.mark.asyncio
async def test_fast_music_selector_single_candidate_skips_http() -> None:
    called = False

    class _NoCallSession:
        def post(self, *args: Any, **kwargs: Any):
            nonlocal called
            called = True
            raise AssertionError("single candidate should not call HTTP")

    selector = FastMusicSelector(_NoCallSession())
    pos = await selector.select_position(
        config={},
        request_desc="晴天",
        candidates=[MusicCandidateSummary(1, "晴天", "4:29", "晴天", "")],
    )
    assert pos == 1
    assert called is False

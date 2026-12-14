from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from developTools.message.message_components import File, Record, Text
from framework_common.framework_util.music_config import (
    BILIBILI_MUSIC_TOOLS,
    NETEASE_MUSIC_TOOLS,
    excluded_music_tools,
    filter_music_declarations,
    filter_music_tools,
    listen_music_enabled,
)
from run.streaming_media import function_declarations as streaming_decls
from run.streaming_media import listen_music as lm
from run.streaming_media.service.listen_music.accounts import AccountManager, CredentialStore
from run.streaming_media.service.listen_music.bilibili import (
    BilibiliPage,
    BilibiliSearchVideo,
    BilibiliVideo,
)
from run.streaming_media.service.listen_music.media import MediaStore
from run.streaming_media.service.listen_music.models import BilibiliCandidate, LocalMedia, ResolvedAudio
from run.streaming_media.service.listen_music.selection import SearchSnapshotStore
from run.streaming_media.service.listen_music.services import DeliveryResult, DeliveryService, SearchService


class _FakeBot:
    def __init__(self, *, voice_fail_mode: str | None = None) -> None:
        self.sent: list[tuple[Any, Any]] = []
        self.voice_fail_mode = voice_fail_mode
        self.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        )

    async def send(self, event: Any, message: Any, **kwargs: Any) -> Any:
        self.sent.append((event, message))
        if isinstance(message, Record):
            if self.voice_fail_mode == "none":
                return None
            if self.voice_fail_mode == "failed_dict":
                return {"status": "failed", "retcode": 1400}
            if self.voice_fail_mode == "raise":
                raise RuntimeError("record unsupported")
        return {"status": "ok", "retcode": 0, "data": {"message_id": len(self.sent)}}


class _FakeEvent:
    def __init__(
        self,
        text: str,
        *,
        user_id: int = 1001,
        group_id: int | None = 2001,
        message_id: int = 1,
    ) -> None:
        self.pure_text = text
        self.user_id = user_id
        if group_id is not None:
            self.group_id = group_id
        self.message_id = message_id
        self.sender = SimpleNamespace(user_id=user_id, nickname="tester")
        self.message_chain = None


class _StubBilibili:
    def __init__(self) -> None:
        self.videos = {
            "BV1aaaaaaaa1": BilibiliVideo(
                bvid="BV1aaaaaaaa1",
                title="晴天",
                uploader="周杰伦",
                pages=(BilibiliPage(cid=101, index=1, title="晴天", duration_ms=269_000),),
            ),
            "BV1bbbbbbbb2": BilibiliVideo(
                bvid="BV1bbbbbbbb2",
                title="超长演奏会",
                uploader="乐团",
                pages=(
                    BilibiliPage(cid=201, index=1, title="第一乐章", duration_ms=20 * 60 * 1000),
                    BilibiliPage(cid=202, index=2, title="安可曲", duration_ms=180_000),
                ),
            ),
        }

    async def search_videos(self, query: str, *, limit: int = 12):
        if "超长" in query:
            return (BilibiliSearchVideo(bvid="BV1bbbbbbbb2", title="超长演奏会"),)
        return (
            BilibiliSearchVideo(bvid="BV1aaaaaaaa1", title="晴天"),
            BilibiliSearchVideo(bvid="BV1bbbbbbbb2", title="超长演奏会"),
        )

    async def get_video(self, bvid: str):
        return self.videos[bvid]

    async def get_video_by_aid(self, aid: int):
        return self.videos["BV1bbbbbbbb2"]

    async def resolve_audio(self, bvid: str, cid: int):
        return ResolvedAudio(
            url=f"https://cdn.example/{bvid}_{cid}.m4s",
            mime_type="audio/mp4",
            duration_ms=269_000 if cid == 101 else 20 * 60 * 1000,
            needs_remux=True,
        )

    async def profile_from_cookies(self, cookies):
        return None


class _StubSelector:
    def __init__(self, position: int | None) -> None:
        self._position = position

    async def select_position(self, *, config, request_desc, candidates):
        return self._position


def _make_config(*, enable: bool = True, master_id: int = 9999, timeout_sec: float = 90.0) -> dict[str, Any]:
    return {
        "common_config": {"basic_config": {"master": {"id": master_id}, "proxy": {"http_proxy": ""}}},
        "streaming_media": {
            "config": {
                "listen_music": {
                    "enable": enable,
                    "max_concurrent_deliveries": 2,
                    "interaction_timeout_seconds": timeout_sec,
                    "snapshot_ttl_seconds": 300,
                    "voice_max_duration_minutes": 15,
                    "voice_max_size_mb": 25,
                    "download_max_size_mb": 100,
                    "use_proxy": False,
                    "selector": {"enable": True},
                }
            }
        },
    }


def _make_runtime(
    tmp_path: Path,
    cfg: dict[str, Any],
    *,
    selector_pos: int | None = 1,
) -> lm.ListenMusicRuntime:
    bili = _StubBilibili()
    media = MediaStore(None, tmp_path / "media", max_concurrent_deliveries=2)
    media._ffmpeg_path = "fake-ffmpeg"

    async def fake_prepare(audio, *, filename_stem, limits):
        media._media_dir.mkdir(parents=True, exist_ok=True)
        path = media._media_dir / f"{len(list(media._media_dir.iterdir())) + 1}.m4a"
        path.write_bytes(b"fake-m4a")
        return LocalMedia(path=path, filename=f"{filename_stem}.m4a", mime_type="audio/mp4", size_bytes=8)

    async def fake_release(local_media: LocalMedia):
        Path(local_media.path).unlink(missing_ok=True)

    media.prepare = fake_prepare  # type: ignore[method-assign]
    media.release = fake_release  # type: ignore[method-assign]

    runtime = lm.ListenMusicRuntime(
        cfg,
        data_dir=tmp_path,
        http_session=object(),
        accounts=AccountManager(CredentialStore(tmp_path / "accounts.json"), fallback_getter=lambda: {}),
        bilibili=bili,
        media=media,
        search=SearchService(bili, SearchSnapshotStore()),
        delivery=DeliveryService(bilibili=bili, media=media),
        selector=_StubSelector(selector_pos),
    )
    runtime._initialized = True
    lm.set_runtime_for_testing(runtime)
    return runtime


def test_yaml_configs_valid() -> None:
    root = Path(__file__).resolve().parents[2]
    sm_cfg = yaml.safe_load((root / "run/streaming_media/config.yaml").read_text(encoding="utf-8"))
    assert sm_cfg["listen_music"]["enable"] is True
    assert sm_cfg["listen_music"]["selector"]["confidence_threshold"] == 0.65

    tf_cfg = yaml.safe_load((root / "run/core_reply/trigger_filter.yaml").read_text(encoding="utf-8"))
    for prefix in ("搜索歌曲", "搜歌", "下载歌曲", "下载音乐", "/听歌"):
        assert prefix in tf_cfg["ignore_prefixes"]

    menu_cfg = yaml.safe_load((root / "run/common_config/menu.yaml").read_text(encoding="utf-8"))
    assert "help_menu" in menu_cfg


def test_bidirectional_mutual_exclusion_invariant(monkeypatch) -> None:
    cfg_on = _make_config(enable=True)
    cfg_off = _make_config(enable=False)

    assert listen_music_enabled(cfg_on) is True
    assert listen_music_enabled(cfg_off) is False

    # 互斥对称性不变量：开关两个状态下被排除集合互补且交集为空
    ex_on = excluded_music_tools(cfg_on)
    ex_off = excluded_music_tools(cfg_off)
    assert ex_on & ex_off == frozenset()
    assert ex_on | ex_off == BILIBILI_MUSIC_TOOLS | NETEASE_MUSIC_TOOLS

    all_tools = {
        "find_music": object(),
        "deliver_music": object(),
        "search_music": object(),
        "call_pick_music": object(),
        "call_weather_query": object(),
    }
    on_tools = filter_music_tools(all_tools, cfg_on)
    off_tools = filter_music_tools(all_tools, cfg_off)
    assert set(on_tools) == {"find_music", "deliver_music", "search_music", "call_weather_query"}
    assert set(off_tools) == {"call_pick_music", "call_weather_query"}

    # 验证 streaming_media/__init__.py 真实声明了全部三个 Bilibili 工具，且与 call_pick_music 互斥
    sample_decls = [*streaming_decls, {"name": "call_pick_music"}]
    decls_on = {d["name"] for d in filter_music_declarations(sample_decls, cfg_on)}
    decls_off = {d["name"] for d in filter_music_declarations(sample_decls, cfg_off)}
    assert BILIBILI_MUSIC_TOOLS <= decls_on and "call_pick_music" not in decls_on
    assert "call_pick_music" in decls_off and not (BILIBILI_MUSIC_TOOLS & decls_off)

    # ReplyEngine._active_tools 实时响应热切换（兼容未安装 aiosqlite/redis 的测试环境）
    try:
        from run.core_reply.service.reply_engine import ReplyEngine
    except (ModuleNotFoundError, AttributeError):
        import importlib
        import sys
        import types

        user_mod = types.ModuleType("framework_common.database_util.User")
        user_mod.get_user = lambda *a, **k: None  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "framework_common.database_util.User", user_mod)
        redis_mod = types.ModuleType("redis")
        redis_mod.exceptions = SimpleNamespace(ConnectionError=ConnectionError)  # type: ignore[attr-defined]
        redis_mod.StrictRedis = SimpleNamespace(from_url=lambda *a, **k: None)  # type: ignore[attr-defined]
        redis_mod.Redis = lambda *a, **k: None  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "redis", redis_mod)
        sys.modules.pop("run.core_reply.service.reply_engine", None)
        re_mod = importlib.import_module("run.core_reply.service.reply_engine")
        ReplyEngine = re_mod.ReplyEngine

    engine = object.__new__(ReplyEngine)
    engine.cfg = cfg_on
    engine._tools = all_tools
    engine._last_disabled = frozenset()
    assert "call_pick_music" not in engine._active_tools()
    assert "find_music" in engine._active_tools()
    engine.cfg = cfg_off
    assert "call_pick_music" in engine._active_tools()
    assert "find_music" not in engine._active_tools()


@pytest.mark.asyncio
async def test_basic_plugin_call_pick_music_respects_toggle(monkeypatch) -> None:
    import importlib
    import sys
    import types

    # 兼容未安装 aiosqlite/xpinyin 等可选运行库的精简测试环境，真实加载 basic_plugin.call_pick_music
    for stub_mod, attrs in (
        ("framework_common.database_util.User", {"get_user": lambda *a, **k: None}),
        ("framework_common.utils.utils", {"download_img": lambda *a, **k: None}),
        ("framework_common.manshuo_draw.manshuo_draw", {"manshuo_draw": lambda *a, **k: None, "menu_maker": lambda *a, **k: None}),
        ("run.basic_plugin.service.anime_setu", {"anime_setu": lambda *a, **k: None, "anime_setu1": lambda *a, **k: None}),
        ("run.basic_plugin.service.cloudMusic", {"cccdddm": lambda *a, **k: None}),
        ("run.basic_plugin.service.divination", {"tarotChoice": lambda *a, **k: None}),
        ("run.basic_plugin.service.weather_query", {"weather_query": lambda *a, **k: None}),
    ):
        if stub_mod not in sys.modules:
            mod = types.ModuleType(stub_mod)
            for k, v in attrs.items():
                setattr(mod, k, v)
            monkeypatch.setitem(sys.modules, stub_mod, mod)
    sys.modules.pop("run.basic_plugin.basic_plugin", None)
    bp = importlib.import_module("run.basic_plugin.basic_plugin")

    bot = _FakeBot()
    event = _FakeEvent("点歌 晴天")
    res = await bp.call_pick_music(bot, event, _make_config(enable=True), aim="晴天")
    assert res["status"] == "disabled"
    assert bot.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("voice_fail_mode", ["none", "failed_dict", "raise"])
async def test_pick_song_direct_and_voice_to_file_fallback(tmp_path: Path, voice_fail_mode: str) -> None:
    cfg = _make_config(enable=True)
    runtime = _make_runtime(tmp_path, cfg, selector_pos=1)
    bot = _FakeBot(voice_fail_mode=voice_fail_mode)
    event = _FakeEvent("点歌 晴天", user_id=1001, group_id=2001)

    handled = await runtime.handle_message(bot, event, cfg)
    assert handled is True
    # 顺序：歌名前言 -> Record（失败）-> File 回退
    assert bot.sent[0][1] == "《晴天》"
    assert isinstance(bot.sent[1][1], Record)
    assert isinstance(bot.sent[2][1], list) and isinstance(bot.sent[2][1][0], File)
    assert bot.sent[2][1][0].name == "晴天 - 周杰伦.m4a"
    # 发送完成后临时目录零残留
    assert list((tmp_path / "media").iterdir()) == []
    await runtime.aclose()


@pytest.mark.asyncio
async def test_search_selection_long_song_cancel_timeout_and_group_isolation(tmp_path: Path) -> None:
    cfg = _make_config(enable=True, timeout_sec=0.15)
    runtime = _make_runtime(tmp_path, cfg, selector_pos=None)
    bot = _FakeBot()

    # AV/BV 精确引用走选歌列表并展开全部 2 个分 P
    e_search = _FakeEvent("点歌 BV1bbbbbbbb2", user_id=1001, group_id=2001, message_id=10)
    assert await runtime.handle_message(bot, e_search, cfg) is True
    assert "，仅可下载" in bot.sent[-1][1]
    assert runtime.active_selection_count == 1

    # 同群其他群友发 "1" 或普通消息，既不能抢选也不能取消发起者的等待
    e_other = _FakeEvent("1", user_id=2002, group_id=2001, message_id=11)
    assert lm.is_active_selection_message(e_other, cfg) is False
    assert await runtime.handle_message(bot, e_other, cfg) is False
    assert runtime.active_selection_count == 1

    # 发起者对超 15 分钟曲目仅回复 "1"：提示改发 "1 下载" 且保留等待
    e_pick_long = _FakeEvent("1", user_id=1001, group_id=2001, message_id=12)
    assert await runtime.handle_message(bot, e_pick_long, cfg) is True
    assert "请回复“1 下载”" in bot.sent[-1][1]
    assert runtime.active_selection_count == 1

    # 发起者回复 "1 下载"：成功发文件并关闭等待
    e_dl = _FakeEvent("1 下载", user_id=1001, group_id=2001, message_id=13)
    assert await runtime.handle_message(bot, e_dl, cfg) is True
    assert isinstance(bot.sent[-1][1], list) and isinstance(bot.sent[-1][1][0], File)
    assert runtime.active_selection_count == 0

    # 超时提示验证
    e_timeout = _FakeEvent("搜歌 BV1bbbbbbbb2", user_id=1001, group_id=2001, message_id=14)
    await runtime.handle_message(bot, e_timeout, cfg)
    await asyncio.sleep(0.25)
    assert "没有收到选歌回复" in bot.sent[-1][1]
    assert runtime.active_selection_count == 0
    await runtime.aclose()


@pytest.mark.asyncio
async def test_eventbus_race_order_independence(tmp_path: Path) -> None:
    """不变量：无论 listen_music 与 core_reply 谁先被 EventBus 调度，选歌消息均被确定性拦截。"""
    cfg = _make_config(enable=True)
    runtime = _make_runtime(tmp_path, cfg, selector_pos=None)
    bot = _FakeBot()

    # 顺序 A：core_reply 先执行，再执行 listen_music
    await runtime.handle_message(bot, _FakeEvent("搜歌 晴天", user_id=1, group_id=10, message_id=1), cfg)
    reply_a = _FakeEvent("取消", user_id=1, group_id=10, message_id=2)
    assert lm.is_active_selection_message(reply_a, cfg) is True
    assert await runtime.handle_message(bot, reply_a, cfg) is True
    assert getattr(reply_a, "_listen_music_consumed", False) is True

    # 顺序 B：listen_music 先执行（弹出 waiter），再执行 core_reply
    await runtime.handle_message(bot, _FakeEvent("搜歌 晴天", user_id=1, group_id=10, message_id=3), cfg)
    reply_b = _FakeEvent("取消", user_id=1, group_id=10, message_id=4)
    assert await runtime.handle_message(bot, reply_b, cfg) is True
    assert runtime.active_selection_count == 0
    assert lm.is_active_selection_message(reply_b, cfg) is True

    # 非选歌消息两种顺序都不拦截，并静默取消旧等待
    await runtime.handle_message(bot, _FakeEvent("搜歌 晴天", user_id=1, group_id=10, message_id=5), cfg)
    chatter = _FakeEvent("今天天气真好", user_id=1, group_id=10, message_id=6)
    assert lm.is_active_selection_message(chatter, cfg) is False
    assert await runtime.handle_message(bot, chatter, cfg) is False
    assert runtime.active_selection_count == 0
    assert lm.is_active_selection_message(chatter, cfg) is False
    await runtime.aclose()


@pytest.mark.asyncio
async def test_llm_fc_terminal_flag_dedup_and_two_step_fallback(tmp_path: Path) -> None:
    cfg = _make_config(enable=True)
    runtime = _make_runtime(tmp_path, cfg, selector_pos=1)
    bot = _FakeBot()
    event = _FakeEvent("我想听晴天", user_id=50, group_id=60, message_id=100)

    # 一站式自动选曲交付 -> 返回 _terminal=True
    res1 = await lm.find_music(bot, event, cfg, title="晴天", artist="周杰伦")
    assert res1["_terminal"] is True
    assert res1["status"] == "delivered"

    # 180 秒同消息/同歌名去重
    sent_count = len(bot.sent)
    res_dup = await lm.find_music(bot, event, cfg, title="晴天")
    assert res_dup["_terminal"] is True
    assert len(bot.sent) == sent_count

    # LLMClient OpenAI 与 Gemini 均识别 _terminal=True 并标记 event._tool_terminated
    from run.core_reply.service.llm_client import LLMClient
    client = object.__new__(LLMClient)

    async def terminal_tool(bot=None, event=None, config=None):
        return {"_terminal": True, "status": "delivered"}

    ev_oa = _FakeEvent("test")
    _, cont_oa = await client._execute_openai_tool_calls(
        [{"id": "c1", "function": {"name": "find_music", "arguments": "{}"}}],
        {"find_music": {"func": terminal_tool}},
        bot=bot,
        event=ev_oa,
    )
    assert cont_oa is False
    assert getattr(ev_oa, "_tool_terminated", False) is True

    ev_gm = _FakeEvent("test")
    _, cont_gm = await client._execute_gemini_function_calls(
        [{"functionCall": {"name": "find_music", "args": {}}}],
        {"find_music": {"func": terminal_tool}},
        bot=bot,
        event=ev_gm,
    )
    assert cont_gm is False
    assert getattr(ev_gm, "_tool_terminated", False) is True

    # 选曲器降级 -> 返回 candidates -> deliver_music 交付并终止
    runtime._selector = _StubSelector(None)
    ev2 = _FakeEvent("来一首夜曲", user_id=51, group_id=60, message_id=101)
    cand_res = await lm.find_music(bot, ev2, cfg, title="夜曲")
    assert cand_res["status"] == "candidates"
    assert "_terminal" not in cand_res
    deliv_res = await lm.deliver_music(bot, ev2, cfg, search_id=cand_res["search_id"], position=1)
    assert deliv_res["_terminal"] is True
    assert deliv_res["status"] == "delivered"
    await runtime.aclose()


@pytest.mark.asyncio
async def test_websocket_adapter_forwards_file_name(monkeypatch) -> None:
    import importlib
    import sys
    import types

    # 隔离工作区 eventFactory.py 未提交变更，直接验证真实 WebSocketAdapter.send_to_server
    fake_factory = types.ModuleType("developTools.event.eventFactory")
    fake_factory.EventFactory = object  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "developTools.event.eventFactory", fake_factory)
    sys.modules.pop("developTools.adapters.websocket_adapter", None)
    ws_mod = importlib.import_module("developTools.adapters.websocket_adapter")
    WebSocketBot = ws_mod.WebSocketBot

    adapter = object.__new__(WebSocketBot)
    adapter.websocket = object()
    adapter.logger = SimpleNamespace(info_func=lambda *a: None, warning=lambda *a: None, error=lambda *a, **k: None)

    calls: list[tuple[str, Any, str, str | None]] = []

    async def fake_group(group_id: int, file: str, name: str | None = None):
        calls.append(("group", group_id, file, name))
        return {"status": "ok"}

    async def fake_private(user_id: int, file: str, name: str | None = None):
        calls.append(("private", user_id, file, name))
        return {"status": "ok"}

    adapter.upload_group_file = fake_group  # type: ignore[method-assign]
    adapter.upload_private_file = fake_private  # type: ignore[method-assign]

    from developTools.message.message_chain import MessageChain

    file_comp = File(file="file:///tmp/abc123.m4a", name="晴天 - 周杰伦.m4a")
    chain = MessageChain([file_comp])
    await adapter.send_to_server(_FakeEvent("", group_id=888, user_id=777), chain)
    await adapter.send_to_server(_FakeEvent("", group_id=None, user_id=777), chain)

    assert calls == [
        ("group", 888, "file:///tmp/abc123.m4a", "晴天 - 周杰伦.m4a"),
        ("private", 777, "file:///tmp/abc123.m4a", "晴天 - 周杰伦.m4a"),
    ]


@pytest.mark.asyncio
async def test_master_commands_and_disabled_toggle(tmp_path: Path) -> None:
    cfg = _make_config(enable=True, master_id=9999)
    runtime = _make_runtime(tmp_path, cfg, selector_pos=1)
    bot = _FakeBot()

    # 非主人发送 /听歌状态 忽略
    assert await runtime.handle_message(bot, _FakeEvent("/听歌状态", user_id=1001), cfg) is False
    assert bot.sent == []

    # 主人发送 /听歌状态 与 /听歌登出
    assert await runtime.handle_message(bot, _FakeEvent("/听歌状态", user_id=9999), cfg) is True
    assert "点歌开关：开启" in bot.sent[-1][1]
    assert "匿名模式" in bot.sent[-1][1]

    assert await runtime.handle_message(bot, _FakeEvent("/听歌登出", user_id=9999), cfg) is True
    assert "未保存" in bot.sent[-1][1]

    # 开关关闭后全部指令失效
    cfg_off = _make_config(enable=False, master_id=9999)
    assert await runtime.handle_message(bot, _FakeEvent("点歌 晴天", user_id=1001), cfg_off) is False
    assert await runtime.handle_message(bot, _FakeEvent("/听歌状态", user_id=9999), cfg_off) is False
    await runtime.aclose()

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from run.streaming_media.service.listen_music.bilibili import (
    BilibiliClient,
    BilibiliVideoRef,
    _unique_urls,
    derive_wbi_mixin_key,
    parse_bilibili_video_ref,
    sign_wbi_params,
)


class _FakeResponse:
    def __init__(self, payload: Any, *, status: int = 200, cookies: dict[str, str] | None = None) -> None:
        self._payload = payload
        self.status = status
        self.cookies = {k: _FakeMorsel(v) for k, v in (cookies or {}).items()}

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeMorsel(dict):
    def __init__(self, value: str, max_age: str = "") -> None:
        super().__init__({"max-age": max_age})
        self.value = value


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)


def test_wbi_mixin_key_and_signing_deterministic() -> None:
    img_url = "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
    sub_url = "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"
    key = derive_wbi_mixin_key(img_url, sub_url)
    assert len(key) == 32
    signed1 = sign_wbi_params({"bvid": "BV1xx411c7mD", "note": "a!b'c(d)*"}, key, timestamp=1700000000)
    signed2 = sign_wbi_params({"note": "a!b'c(d)*", "bvid": "BV1xx411c7mD"}, key, timestamp=1700000000)
    assert signed1 == signed2
    assert signed1["note"] == "abcd"
    assert len(signed1["w_rid"]) == 32


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BV1xx411c7mD", BilibiliVideoRef(bvid="BV1xx411c7mD")),
        ("bv1xx411c7mD", BilibiliVideoRef(bvid="BV1xx411c7mD")),
        ("https://www.bilibili.com/video/BV1GJ411x7h7?p=2", BilibiliVideoRef(bvid="BV1GJ411x7h7")),
        ("av170001", BilibiliVideoRef(aid=170001)),
        ("https://www.bilibili.com/video/av170001/", BilibiliVideoRef(aid=170001)),
        ("https://b23.tv/abc1234", None),
        ("普通歌名 晴天", None),
    ],
)
def test_parse_video_ref(text: str, expected: BilibiliVideoRef | None) -> None:
    assert parse_bilibili_video_ref(text) == expected


def test_upos_mirror_reordering_and_fallbacks() -> None:
    primary = "https://upos-sz-mirrorcosov.bilivideo.com/upgcxcode/12/34/test.m4s?token=1"
    backup = ["https://upos-hz-mirrorakam.akamaized.net/upgcxcode/12/34/test.m4s?token=1"]
    urls = _unique_urls(primary, backup)
    # 降权域名应排在末尾，稳定镜像优先
    assert urls[-2:] == (primary, backup[0])
    assert urls[0].startswith("https://upos-sz-mirroraliov.bilivideo.com/upgcxcode/")


@pytest.mark.asyncio
async def test_wbi_403_refreshes_key_and_retries_once() -> None:
    nav_calls = 0
    search_calls = 0

    def handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        nonlocal nav_calls, search_calls
        if "/nav" in url:
            nav_calls += 1
            suffix = f"{nav_calls:032d}"
            return _FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": f"https://i0.hdslb.com/bfs/wbi/{suffix}.png",
                            "sub_url": f"https://i0.hdslb.com/bfs/wbi/{suffix[::-1]}.png",
                        }
                    },
                }
            )
        if "/wbi/search/type" in url:
            search_calls += 1
            if search_calls == 1:
                return _FakeResponse({"code": -403, "message": "wbi expired"})
            return _FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "result": [
                            {"type": "video", "bvid": "BV1xx411c7mD", "title": "<em>晴天</em>"}
                        ]
                    },
                }
            )
        raise AssertionError(f"unexpected url: {url}")

    client = BilibiliClient(_FakeSession(handler))
    videos = await client.search_videos("晴天", limit=5)
    assert nav_calls == 2
    assert search_calls == 2
    assert len(videos) == 1
    assert videos[0].title == "晴天"


@pytest.mark.asyncio
async def test_dash_selection_and_progressive_fallback() -> None:
    nav_payload = {
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            }
        },
    }
    mode = "dash"

    def handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if "/nav" in url:
            return _FakeResponse(nav_payload)
        if "/playurl" in url:
            if mode == "dash":
                return _FakeResponse(
                    {
                        "code": 0,
                        "data": {
                            "timelength": 240000,
                            "dash": {
                                "audio": [
                                    {"id": 30216, "bandwidth": 64000, "baseUrl": "https://cdn.example/64.m4s", "mimeType": "audio/mp4"},
                                    {"id": 30280, "bandwidth": 192000, "baseUrl": "https://cdn.example/192.m4s", "mimeType": "audio/mp4"},
                                    {"id": 30251, "bandwidth": 320000, "baseUrl": "https://cdn.example/320.m4s", "mimeType": "audio/mp4"},
                                ]
                            },
                        },
                    }
                )
            return _FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "timelength": 180000,
                        "durl": [{"url": "https://cdn.example/progressive.mp4"}],
                    },
                }
            )
        raise AssertionError(url)

    client = BilibiliClient(_FakeSession(handler), credentials_getter=lambda: {"SESSDATA": "secret"})
    dash_audio = await client.resolve_audio("BV1xx411c7mD", 101)
    assert dash_audio.url == "https://cdn.example/192.m4s"
    assert dash_audio.headers["Cookie"] == "SESSDATA=secret"
    assert dash_audio.needs_remux is True

    mode = "durl"
    durl_audio = await client.resolve_audio("BV1xx411c7mD", 102)
    assert durl_audio.url == "https://cdn.example/progressive.mp4"
    assert durl_audio.mime_type == "video/mp4"


@pytest.mark.asyncio
async def test_qr_login_state_machine() -> None:
    poll_states = iter(
        [
            ({"code": 0, "data": {"code": 86101, "message": "未扫码"}}, {}),
            ({"code": 0, "data": {"code": 86090, "message": "已扫码"}}, {}),
            ({"code": 0, "data": {"code": 0, "message": ""}}, {"SESSDATA": "ok_cookie", "DedeUserID": "42"}),
        ]
    )

    def handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if "qrcode/generate" in url:
            return _FakeResponse(
                {"code": 0, "data": {"qrcode_key": "qk_1", "url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1"}},
                cookies={"buvid3": "b3"},
            )
        if "qrcode/poll" in url:
            assert kwargs["params"]["qrcode_key"] == "qk_1"
            payload, cookies = next(poll_states)
            return _FakeResponse(payload, cookies=cookies)
        raise AssertionError(url)

    client = BilibiliClient(_FakeSession(handler))
    session = await client.start_qr_login()
    assert (await client.poll_qr_login(session.poll_token)).state == "waiting"
    assert (await client.poll_qr_login(session.poll_token)).state == "scanned"
    confirmed = await client.poll_qr_login(session.poll_token)
    assert confirmed.state == "confirmed"
    assert confirmed.cookies == {"buvid3": "b3", "SESSDATA": "ok_cookie", "DedeUserID": "42"}
    assert (await client.poll_qr_login(session.poll_token)).state == "expired"

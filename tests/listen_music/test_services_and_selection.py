from __future__ import annotations

import pytest

from run.streaming_media.service.listen_music.bilibili import (
    BilibiliPage,
    BilibiliSearchVideo,
    BilibiliVideo,
    BilibiliVideoRef,
)
from run.streaming_media.service.listen_music.media import MediaStore, VOICE_MEDIA_LIMITS
from run.streaming_media.service.listen_music.models import BilibiliCandidate
from run.streaming_media.service.listen_music.selection import (
    DeliveryMode,
    SearchSnapshotStore,
    is_selection_reply,
    parse_selection_reply,
)
from run.streaming_media.service.listen_music.services import (
    DeliveryError,
    DeliveryService,
    MusicSearchError,
    SearchService,
    format_search_results,
)


class _FakeBilibili:
    def __init__(self) -> None:
        self.search_queries: list[str] = []
        self.videos: dict[str, BilibiliVideo] = {}
        self.aid_videos: dict[int, BilibiliVideo] = {}
        self.search_map: dict[str, list[BilibiliSearchVideo]] = {}
        self.resolve_calls: list[tuple[str, int]] = []
        self.fail_resolve = False

    async def search_videos(self, query: str, *, limit: int = 12):
        self.search_queries.append(query)
        return tuple(self.search_map.get(query, ()))[:limit]

    async def get_video(self, bvid: str):
        if bvid not in self.videos:
            raise RuntimeError("video not found")
        return self.videos[bvid]

    async def get_video_by_aid(self, aid: int):
        if aid not in self.aid_videos:
            raise RuntimeError("aid not found")
        return self.aid_videos[aid]

    async def resolve_audio(self, bvid: str, cid: int):
        self.resolve_calls.append((bvid, cid))
        if self.fail_resolve:
            raise RuntimeError("upstream unavailable")
        raise AssertionError("not expected in this test")


@pytest.mark.asyncio
async def test_multi_page_guard_and_two_pass_recall() -> None:
    bili = _FakeBilibili()
    bili.videos["BV1aaaaaaaa1"] = BilibiliVideo(
        bvid="BV1aaaaaaaa1",
        title="周杰伦合集",
        uploader="合集搬运",
        pages=(
            BilibiliPage(cid=11, index=1, title="稻香", duration_ms=220_000),
            BilibiliPage(cid=12, index=2, title="晴天 官方版", duration_ms=260_000),
        ),
    )
    bili.videos["BV1bbbbbbbb2"] = BilibiliVideo(
        bvid="BV1bbbbbbbb2",
        title="晴天 单曲",
        uploader="单曲UP",
        pages=(BilibiliPage(cid=21, index=1, title="晴天", duration_ms=250_000),),
    )
    bili.search_map["晴天 周杰伦"] = [BilibiliSearchVideo(bvid="BV1aaaaaaaa1", title="周杰伦合集")]
    bili.search_map["晴天"] = [
        BilibiliSearchVideo(bvid="BV1aaaaaaaa1", title="周杰伦合集"),
        BilibiliSearchVideo(bvid="BV1bbbbbbbb2", title="晴天 单曲"),
    ]

    service = SearchService(bili)
    snap = await service.search(session_id="group:1:2", query="晴天 周杰伦", song_title="晴天")

    assert bili.search_queries == ["晴天 周杰伦", "晴天"]
    # 多 P 合集只保留包含“晴天”的第 2 P，并补召回单曲且保序去重
    assert [c.candidate_id for c in snap.candidates] == ["BV1aaaaaaaa1:12", "BV1bbbbbbbb2:21"]


@pytest.mark.asyncio
async def test_video_ref_expands_all_pages_without_keyword_fallback() -> None:
    bili = _FakeBilibili()
    bili.videos["BV1cccccccc3"] = BilibiliVideo(
        bvid="BV1cccccccc3",
        title="专辑全集",
        uploader="官方",
        pages=(
            BilibiliPage(cid=31, index=1, title="P1 短曲", duration_ms=180_000),
            BilibiliPage(cid=32, index=2, title="P2 超长交响", duration_ms=20 * 60 * 1000),
        ),
    )
    service = SearchService(bili)
    snap = await service.search(
        session_id="private:9",
        query="BV1cccccccc3",
        video_ref=BilibiliVideoRef(bvid="BV1cccccccc3"),
    )
    assert bili.search_queries == []
    assert [c.candidate_id for c in snap.candidates] == ["BV1cccccccc3:31", "BV1cccccccc3:32"]

    rendered = format_search_results(snap, voice_limits=VOICE_MEDIA_LIMITS)
    assert "官方" not in rendered
    assert "，仅可下载" in rendered
    assert "1. 专辑全集 - P1 短曲 (3:00)" in rendered

    with pytest.raises(MusicSearchError, match="无法打开指定的 Bilibili 视频"):
        await service.search(
            session_id="private:9",
            query="BV1notfound9",
            video_ref=BilibiliVideoRef(bvid="BV1notfound9"),
        )
    assert bili.search_queries == []


@pytest.mark.asyncio
async def test_delivery_never_substitutes_or_researches_on_failure(tmp_path) -> None:
    bili = _FakeBilibili()
    bili.fail_resolve = True
    media = MediaStore(None, tmp_path / "media")
    media._ffmpeg_path = "ffmpeg"
    delivery = DeliveryService(bilibili=bili, media=media)
    candidate = BilibiliCandidate(
        bvid="BV1dddddddd4", cid=41, title="目标歌曲", uploader="UP", duration_ms=180_000
    )
    with pytest.raises(DeliveryError):
        await delivery.deliver(candidate)
    # 不可替换不变量：只解析选定的 bvid:cid，绝不发起搜索或换歌
    assert bili.resolve_calls == [("BV1dddddddd4", 41)]
    assert bili.search_queries == []


def test_snapshot_store_isolation_ttl_and_capacity() -> None:
    now = 100.0
    store = SearchSnapshotStore(ttl_seconds=30.0, max_entries=2, clock=lambda: now)
    c1 = (BilibiliCandidate(bvid="BV1aaaaaaaa1", cid=1, title="A", uploader="U", duration_ms=10_000),)

    s1 = store.create(session_id="group:1:10", query="A", candidates=c1)
    assert store.get(search_id=s1.search_id, session_id="group:1:10") is s1
    assert store.get(search_id=s1.search_id, session_id="group:1:20") is None

    s2 = store.create(session_id="group:1:10", query="B", candidates=c1)
    s3 = store.create(session_id="group:1:10", query="C", candidates=c1)
    assert store.get(search_id=s1.search_id, session_id="group:1:10") is None
    assert store.get(search_id=s2.search_id, session_id="group:1:10") is s2
    assert store.get(search_id=s3.search_id, session_id="group:1:10") is s3

    now += 31.0
    assert store.get(search_id=s2.search_id, session_id="group:1:10") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", (1, DeliveryMode.VOICE)),
        ("第3首", (3, DeliveryMode.VOICE)),
        ("十", (10, DeliveryMode.VOICE)),
        ("2 下载", (2, DeliveryMode.DOWNLOAD)),
        ("下载第5首", (5, DeliveryMode.DOWNLOAD)),
        ("帮我听第1首", (1, DeliveryMode.VOICE)),
        ("播放三", (3, DeliveryMode.VOICE)),
        ("下载 1 听", None),
        ("11", None),
        ("今天吃什么", None),
    ],
)
def test_selection_reply_grammar(text: str, expected) -> None:
    assert parse_selection_reply(text) == expected
    assert is_selection_reply("取消") is True
    assert is_selection_reply(text) is (expected is not None)

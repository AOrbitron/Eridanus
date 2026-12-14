from __future__ import annotations

import pytest

from run.streaming_media.service.listen_music.matcher import (
    filter_bilibili_candidates,
    prepare_bilibili_search_query,
)
from run.streaming_media.service.listen_music.models import BilibiliCandidate


def _cand(bvid: str, cid: int, title: str, duration_ms: int = 200_000) -> BilibiliCandidate:
    return BilibiliCandidate(
        bvid=bvid,
        cid=cid,
        title=title,
        uploader="UP主",
        duration_ms=duration_ms,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("帮我点一首周杰伦 晴天 无损 FLAC", "周杰伦 晴天"),
        ("请播放一下 夜曲 320kbps 完整版", "夜曲"),
        ("我想听 稻香 原版", "稻香"),
        ("来一首 富士山下 原唱 hi-res", "富士山下"),
        ("下载歌曲 Lemon original version mp3", "lemon"),
        ("晴天 Live 现场版", "晴天 live 现场版"),
        ("孤勇者 AI 翻唱 Remix DJ 伴奏 MV", "孤勇者 ai 翻唱 remix dj 伴奏 mv"),
    ],
)
def test_prepare_query_cleans_noise_and_keeps_version_evidence(raw: str, expected: str) -> None:
    cleaned = prepare_bilibili_search_query(raw)
    assert cleaned == expected


@pytest.mark.parametrize(
    "raw",
    ["晴天", "周杰伦 晴天", "Lemon 米津玄师", "夜曲 Live", "红豆 翻唱", "打上花火"],
)
def test_prepare_query_never_appends_original_marker(raw: str) -> None:
    cleaned = prepare_bilibili_search_query(raw)
    for forbidden in ("原版", "原唱", "原曲", "original"):
        assert forbidden not in cleaned


def test_filter_candidates_dedup_order_and_limits() -> None:
    items = [
        _cand("BV1aaaaaaaaa1"[:12], 1, "第一首 Live", 180_000),
        _cand("BV1aaaaaaaaa1"[:12], 1, "重复项", 180_000),
        _cand("BV1bbbbbbbbb2"[:12], 2, "零时长", 0),
        _cand("BV1ccccccccc3"[:12], 3, "超长合集", 20 * 60 * 1000),
        _cand("BV1ddddddddd4"[:12], 4, "AI 翻唱", 210_000),
        _cand("BV1eeeeeeeee5"[:12], 5, "伴奏版", 190_000),
    ]
    result = filter_bilibili_candidates(items, limit=2, max_duration_ms=15 * 60 * 1000)
    assert [c.candidate_id for c in result] == ["BV1aaaaaaaaa:1", "BV1ddddddddd:4"]
    assert filter_bilibili_candidates(items, limit=0) == ()

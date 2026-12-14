from __future__ import annotations

from collections.abc import Iterable
import re
import unicodedata

from .models import BilibiliCandidate

_WHITESPACE = re.compile(r"\s+")
_QUERY_PREFIX = re.compile(
    r"^\s*(?:(?:请(?:帮我)?|帮我)?(?:播放(?:一下)?(?:歌曲?|音乐)?|点歌|点(?:一)?首(?:歌曲?)?|"
    r"听(?:一下)?(?:歌曲?|音乐)?|下载(?:一)?首?(?:歌曲?)?)|"
    r"(?:我要|我想)(?:听(?:一下)?(?:歌曲?|音乐)?|播放(?:一下)?(?:歌曲?|音乐)?|"
    r"下载(?:一)?首?(?:歌曲?)?)?|来(?:一)?首(?:歌曲?)?)\s*",
    re.IGNORECASE,
)
_QUERY_QUALITY_MARKERS = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}p|\d{2,3}k(?:bps)?|flac|mp3|hi[ -]?res|hq|sq)(?![a-z0-9])|"
    r"无损|高音质|完整版",
    re.IGNORECASE,
)
_ORIGINAL_MARKERS = (
    re.compile(r"原版", re.IGNORECASE),
    re.compile(r"原唱", re.IGNORECASE),
    re.compile(r"原曲", re.IGNORECASE),
    re.compile(r"(?<![a-z])original(?:\s+version)?(?![a-z])", re.IGNORECASE),
)


def filter_bilibili_candidates(
    candidates: Iterable[BilibiliCandidate],
    *,
    limit: int = 10,
    max_duration_ms: int | None = None,
) -> tuple[BilibiliCandidate, ...]:
    """按原始顺序去重并仅执行交付时长守卫，不对标题标签做本地硬过滤。"""
    if limit < 1:
        return ()

    accepted: list[BilibiliCandidate] = []
    seen_ids: set[str] = set()
    for candidate in candidates:
        if candidate.candidate_id in seen_ids:
            continue
        seen_ids.add(candidate.candidate_id)
        if not _has_deliverable_duration(candidate.duration_ms, max_duration_ms):
            continue
        accepted.append(candidate)
        if len(accepted) >= limit:
            break
    return tuple(accepted)


def prepare_bilibili_search_query(query: str) -> str:
    """移除请求语法、音质词与原版标记，绝不自动追加“原版”等修饰词。"""
    cleaned = _strip_query_noise(_normalize_spaces(query))
    for pattern in _ORIGINAL_MARKERS:
        cleaned = pattern.sub(" ", cleaned)
    cleaned = _QUERY_QUALITY_MARKERS.sub(" ", cleaned)
    return _normalize_spaces(cleaned)


def _has_deliverable_duration(duration_ms: int, max_duration_ms: int | None) -> bool:
    return duration_ms > 0 and (
        max_duration_ms is None or duration_ms <= max_duration_ms
    )


def _strip_query_noise(query: str) -> str:
    value = query
    while True:
        stripped = _QUERY_PREFIX.sub("", value, count=1)
        if stripped == value:
            return value
        value = stripped


def _normalize_spaces(value: str) -> str:
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", value).casefold()).strip()

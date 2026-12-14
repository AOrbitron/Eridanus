from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any, Protocol
import unicodedata

from .bilibili import BilibiliVideoRef
from .matcher import filter_bilibili_candidates, prepare_bilibili_search_query
from .media import (
    FfmpegUnavailableError,
    MediaError,
    MediaLimits,
    MediaStore,
    MediaTooLargeError,
    VOICE_MEDIA_LIMITS,
)
from .models import BilibiliCandidate, LocalMedia, SearchSnapshot
from .selection import SearchSnapshotStore

SEARCH_LIMIT = 10
BILIBILI_VIDEO_LIMIT = 12
BILIBILI_DETAIL_CONCURRENCY = 4
BILIBILI_PAGE_LIMIT = 48

_PAGE_TITLE_TERM_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.IGNORECASE)


class MusicSearchError(RuntimeError):
    """面向用户的安全搜歌错误。"""


class DeliveryError(RuntimeError):
    """面向用户的安全音频交付错误。"""


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    candidate: BilibiliCandidate
    media: LocalMedia


@dataclass(frozen=True, slots=True)
class MusicCandidateSummary:
    position: int
    title: str
    duration: str
    search_title: str
    page_title: str


class _BilibiliClient(Protocol):
    async def search_videos(
        self, query: str, *, limit: int = BILIBILI_VIDEO_LIMIT
    ) -> Sequence[Any]: ...

    async def get_video(self, bvid: str) -> Any: ...

    async def get_video_by_aid(self, aid: int) -> Any: ...

    async def resolve_audio(self, bvid: str, cid: int) -> Any: ...


class SearchService:
    """保持 Bilibili 原始顺序，展开可交付分 P 并写入会话快照。"""

    def __init__(
        self,
        bilibili: _BilibiliClient,
        snapshots: SearchSnapshotStore | None = None,
    ) -> None:
        self._bilibili = bilibili
        self._snapshots = snapshots or SearchSnapshotStore()

    async def search(
        self,
        *,
        session_id: str,
        query: str,
        song_title: str | None = None,
        video_ref: BilibiliVideoRef | None = None,
        max_duration_ms: int | None = None,
    ) -> SearchSnapshot:
        if not session_id.strip():
            raise ValueError("session_id 不能为空")

        if video_ref is None:
            requested_query, candidates = await self._filtered_candidates(
                query,
                song_title=song_title,
                max_duration_ms=max_duration_ms,
            )
        else:
            requested_query = video_ref.bvid or f"av{video_ref.aid}"
            candidates = filter_bilibili_candidates(
                await self._reference_candidates(
                    video_ref,
                    max_duration_ms=max_duration_ms,
                ),
                limit=SEARCH_LIMIT,
                max_duration_ms=max_duration_ms,
            )
            if not candidates:
                raise MusicSearchError("指定的 Bilibili 视频没有可播放的音频")

        return self._snapshots.create(
            session_id=session_id,
            query=requested_query,
            candidates=candidates,
        )

    def snapshot(self, *, search_id: str, session_id: str) -> SearchSnapshot | None:
        return self._snapshots.get(search_id=search_id, session_id=session_id)

    async def _filtered_candidates(
        self,
        query: str,
        *,
        song_title: str | None,
        max_duration_ms: int | None,
    ) -> tuple[str, tuple[BilibiliCandidate, ...]]:
        requested_query = _normalize_query(query)
        api_query = prepare_bilibili_search_query(requested_query)
        if not api_query:
            raise MusicSearchError("请提供要搜索的歌曲名称")

        candidates = await self._search_candidates(
            api_query,
            song_title=song_title,
            max_duration_ms=max_duration_ms,
        )
        filtered = filter_bilibili_candidates(
            candidates,
            limit=SEARCH_LIMIT,
            max_duration_ms=max_duration_ms,
        )

        fallback_query = _song_title_fallback_query(song_title, api_query)
        if len(filtered) < SEARCH_LIMIT and fallback_query is not None:
            try:
                fallback_candidates = await self._search_candidates(
                    fallback_query,
                    song_title=song_title,
                    max_duration_ms=max_duration_ms,
                )
            except MusicSearchError:
                # 补召回失败不能丢弃主搜已有候选
                fallback_candidates = ()
            filtered = filter_bilibili_candidates(
                (*filtered, *fallback_candidates),
                limit=SEARCH_LIMIT,
                max_duration_ms=max_duration_ms,
            )

        if not filtered:
            raise MusicSearchError(f"没有找到“{requested_query}”的可播放 Bilibili 音乐")
        return requested_query, filtered

    async def _search_candidates(
        self,
        api_query: str,
        *,
        song_title: str | None,
        max_duration_ms: int | None,
    ) -> tuple[BilibiliCandidate, ...]:
        try:
            videos = await self._bilibili.search_videos(
                api_query,
                limit=BILIBILI_VIDEO_LIMIT,
            )
        except Exception as exc:
            raise MusicSearchError("Bilibili 搜索暂时不可用，请稍后重试") from exc
        if not videos:
            return ()

        semaphore = asyncio.Semaphore(BILIBILI_DETAIL_CONCURRENCY)

        async def fetch(video: Any) -> Any | None:
            bvid = str(getattr(video, "bvid", "")).strip()
            if not bvid:
                return None
            try:
                async with semaphore:
                    return await self._bilibili.get_video(bvid)
            except Exception:
                return None

        detailed = await asyncio.gather(*(fetch(v) for v in videos))
        candidates: list[BilibiliCandidate] = []
        for search_hit, video in zip(videos, detailed):
            if video is None:
                continue
            candidates.extend(
                _expand_video_candidates(
                    video,
                    search_title=str(getattr(search_hit, "title", "")).strip(),
                    song_title=song_title,
                    max_duration_ms=max_duration_ms,
                )
            )
            if len(candidates) >= BILIBILI_PAGE_LIMIT:
                return tuple(candidates[:BILIBILI_PAGE_LIMIT])
        return tuple(candidates)

    async def _reference_candidates(
        self,
        video_ref: BilibiliVideoRef,
        *,
        max_duration_ms: int | None,
    ) -> tuple[BilibiliCandidate, ...]:
        try:
            if video_ref.bvid is not None:
                video = await self._bilibili.get_video(video_ref.bvid)
            else:
                assert video_ref.aid is not None
                video = await self._bilibili.get_video_by_aid(video_ref.aid)
        except Exception as exc:
            raise MusicSearchError("无法打开指定的 Bilibili 视频") from exc
        return _expand_video_candidates(
            video,
            search_title=str(getattr(video, "title", "")).strip(),
            song_title=None,
            include_all_pages=True,
            max_duration_ms=max_duration_ms,
        )


class DeliveryService:
    """只解析并准备已选定的固定 bvid:cid 音频，禁止失败时重搜或换歌。"""

    def __init__(self, *, bilibili: _BilibiliClient, media: MediaStore) -> None:
        self._bilibili = bilibili
        self._media = media

    async def deliver(
        self,
        candidate: BilibiliCandidate,
        *,
        limits: MediaLimits = VOICE_MEDIA_LIMITS,
    ) -> DeliveryResult:
        if _duration_exceeds_limit(candidate.duration_ms, limits):
            raise DeliveryError(_delivery_duration_error(limits))
        if not self._media.ffmpeg_available:
            raise FfmpegUnavailableError("宿主机未安装 ffmpeg，暂时无法听歌或下载歌曲")
        try:
            audio = await self._bilibili.resolve_audio(candidate.bvid, candidate.cid)
            if _duration_exceeds_limit(audio.duration_ms, limits):
                raise DeliveryError(_delivery_duration_error(limits))
            media = await self._media.prepare(
                audio,
                filename_stem=_display_stem(candidate),
                limits=limits,
            )
        except (FfmpegUnavailableError, DeliveryError):
            raise
        except MediaTooLargeError as exc:
            raise DeliveryError(str(exc)) from exc
        except MediaError as exc:
            raise DeliveryError("Bilibili 音频下载失败") from exc
        except Exception as exc:
            raise DeliveryError("Bilibili 未返回可播放音频") from exc
        return DeliveryResult(candidate=candidate, media=media)


def format_search_results(
    snapshot: SearchSnapshot,
    *,
    voice_limits: MediaLimits = VOICE_MEDIA_LIMITS,
) -> str:
    lines = [f"Bilibili 搜索结果：{snapshot.query}"]
    for position, candidate in enumerate(snapshot.candidates, start=1):
        download_only = (
            "，仅可下载"
            if _duration_exceeds_limit(candidate.duration_ms, voice_limits)
            else ""
        )
        lines.append(
            f"{position}. {candidate.display_title} "
            f"({_duration_text(candidate.duration_ms)}{download_only})"
        )
    lines.extend(("听歌：回复“序号”", "下载：回复“序号 下载”"))
    return "\n".join(lines)


def summarize_search_candidates(
    snapshot: SearchSnapshot,
) -> tuple[MusicCandidateSummary, ...]:
    return tuple(
        MusicCandidateSummary(
            position=position,
            title=candidate.display_title,
            duration=_duration_text(candidate.duration_ms),
            search_title=candidate.search_title,
            page_title=candidate.page_title,
        )
        for position, candidate in enumerate(snapshot.candidates, start=1)
    )


def _normalize_query(query: str) -> str:
    normalized = " ".join(str(query).replace("\x00", "").split())
    if not normalized:
        raise MusicSearchError("请提供要搜索的歌曲名称")
    if len(normalized) > 120:
        raise MusicSearchError("搜索关键词不能超过 120 个字符")
    return normalized


def _expand_video_candidates(
    video: Any,
    *,
    search_title: str,
    song_title: str | None,
    include_all_pages: bool = False,
    max_duration_ms: int | None = None,
) -> tuple[BilibiliCandidate, ...]:
    bvid = str(getattr(video, "bvid", "")).strip()
    title = str(getattr(video, "title", "")).strip()
    uploader = str(getattr(video, "uploader", "")).strip()
    if not bvid or not title:
        return ()

    pages = tuple(getattr(video, "pages", ()))
    selected_pages = pages if include_all_pages else _select_pages(pages, song_title)
    candidates: list[BilibiliCandidate] = []
    for page in selected_pages:
        cid = _positive_int(getattr(page, "cid", 0))
        duration_ms = _nonnegative_int(getattr(page, "duration_ms", 0))
        if not cid or not _is_within_duration_limit(duration_ms, max_duration_ms):
            continue
        try:
            candidates.append(
                BilibiliCandidate(
                    bvid=bvid,
                    cid=cid,
                    title=title,
                    page_title=str(getattr(page, "title", "")).strip(),
                    uploader=uploader,
                    duration_ms=duration_ms,
                    search_title=search_title,
                )
            )
        except ValueError:
            continue
        if len(candidates) >= BILIBILI_PAGE_LIMIT:
            break
    return tuple(candidates)


def _song_title_fallback_query(
    song_title: str | None, primary_query: str
) -> str | None:
    if not isinstance(song_title, str):
        return None
    try:
        title_query = prepare_bilibili_search_query(_normalize_query(song_title))
    except MusicSearchError:
        return None
    return title_query if title_query and title_query != primary_query else None


def _is_within_duration_limit(duration_ms: int, max_duration_ms: int | None) -> bool:
    return duration_ms > 0 and (
        max_duration_ms is None or duration_ms <= max_duration_ms
    )


def _display_stem(candidate: BilibiliCandidate) -> str:
    uploader = candidate.uploader or "Bilibili"
    return f"{candidate.display_title} - {uploader}"


def _duration_text(duration_ms: int) -> str:
    seconds = max(0, duration_ms) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def _duration_exceeds_limit(duration_ms: int | None, limits: MediaLimits) -> bool:
    return bool(
        duration_ms
        and limits.max_duration_ms is not None
        and duration_ms > limits.max_duration_ms
    )


def _delivery_duration_error(limits: MediaLimits) -> str:
    assert limits.max_duration_ms is not None
    minutes = max(1, limits.max_duration_ms // 60_000)
    return f"歌曲时长超过 {minutes} 分钟，请回复“序号 下载”发送文件"


def _positive_int(value: Any) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return 0
    return result if result > 0 else 0


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _select_pages(pages: Any, song_title: str | None) -> tuple[Any, ...]:
    """单 P 直接保留；多 P 合集仅保留分 P 标题完整包含歌名词序列的页，不盲猜首 P。"""
    values = tuple(pages)
    if len(values) <= 1:
        return values

    terms = _page_title_terms(song_title)
    if not terms:
        return ()
    return tuple(
        page
        for page in values
        if _contains_page_title(_page_title_terms(getattr(page, "title", "")), terms)
    )


def _page_title_terms(value: Any) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return tuple(_PAGE_TITLE_TERM_RE.findall(normalized))


def _contains_page_title(
    page_terms: tuple[str, ...], requested_terms: tuple[str, ...]
) -> bool:
    window = len(requested_terms)
    return any(
        page_terms[i : i + window] == requested_terms
        for i in range(len(page_terms) - window + 1)
    )

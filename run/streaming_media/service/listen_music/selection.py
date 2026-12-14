from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import Enum
import re
import secrets
import time

from .models import BilibiliCandidate, SearchSnapshot

DEFAULT_SEARCH_LIMIT = 10
_CHINESE_POSITIONS = tuple("一二三四五六七八九十")
_SELECTION_POSITION_MAP = {
    **{str(i): i for i in range(1, DEFAULT_SEARCH_LIMIT + 1)},
    **{ch: i for i, ch in enumerate(_CHINESE_POSITIONS[:DEFAULT_SEARCH_LIMIT], start=1)},
}
_POSITION_PATTERN = "|".join(
    sorted((re.escape(k) for k in _SELECTION_POSITION_MAP), key=len, reverse=True)
)
_SELECTION_RE = re.compile(
    r"^(?:(?:我|我要|我想|帮我|请)\s*)?"
    r"(?:(下载|听(?:歌)?|播放)\s*)?"
    r"(?:(?:选择|选)\s*)?"
    rf"(?:第\s*)?({_POSITION_PATTERN})\s*(?:首(?:歌)?|个|号)?"
    r"(?:\s*(下载|听(?:歌)?|播放))?"
    r"(?:[，,。！？!]\s*)*$"
)


class DeliveryMode(str, Enum):
    VOICE = "voice"
    DOWNLOAD = "download"


def parse_selection_reply(
    message: str, *, max_position: int = DEFAULT_SEARCH_LIMIT
) -> tuple[int, DeliveryMode] | None:
    """解析用户选歌回复，返回 (1-based 序号, DeliveryMode) 或 None。"""
    normalized = " ".join(str(message or "").split())
    match = _SELECTION_RE.fullmatch(normalized)
    if match is None:
        return None
    prefix_action, raw_pos, suffix_action = match.groups()
    actions = {
        DeliveryMode.DOWNLOAD if word == "下载" else DeliveryMode.VOICE
        for word in (prefix_action, suffix_action)
        if word is not None
    }
    if len(actions) > 1:
        return None
    position = _SELECTION_POSITION_MAP[raw_pos]
    if position > max_position:
        return None
    return position, next(iter(actions), DeliveryMode.VOICE)


def is_selection_reply(
    message: str, *, max_position: int = DEFAULT_SEARCH_LIMIT
) -> bool:
    normalized = " ".join(str(message or "").split())
    return normalized == "取消" or (
        parse_selection_reply(normalized, max_position=max_position) is not None
    )


class SearchSnapshotStore:
    """会话隔离、带 TTL 与容量淘汰的搜索快照存储（单事件循环同步无锁）。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        max_entries: int = 1024,
        clock: Callable[[], float] = time.monotonic,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        if max_entries < 1:
            raise ValueError("max_entries 必须为正整数")

        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._token_factory = token_factory or _new_search_id
        self._snapshots: dict[str, SearchSnapshot] = {}

    def create(
        self,
        *,
        session_id: str,
        query: str,
        candidates: Sequence[BilibiliCandidate],
    ) -> SearchSnapshot:
        now = self._clock()
        self.purge_expired(now=now)
        self._evict_to_capacity()

        search_id = self._allocate_search_id()
        snapshot = SearchSnapshot(
            search_id=search_id,
            session_id=session_id,
            query=query,
            candidates=tuple(candidates),
            created_at=now,
            expires_at=now + self._ttl_seconds,
        )
        self._snapshots[search_id] = snapshot
        return snapshot

    def get(self, *, search_id: str, session_id: str) -> SearchSnapshot | None:
        snapshot = self._lookup(search_id, now=self._clock())
        if snapshot is None or snapshot.session_id != session_id.strip():
            return None
        return snapshot

    def purge_expired(self, *, now: float | None = None) -> int:
        current = self._clock() if now is None else now
        expired = [
            sid for sid, snap in self._snapshots.items() if snap.expires_at <= current
        ]
        for sid in expired:
            del self._snapshots[sid]
        return len(expired)

    def _lookup(self, search_id: str, *, now: float) -> SearchSnapshot | None:
        sid = search_id.strip()
        snapshot = self._snapshots.get(sid)
        if snapshot is None:
            return None
        if snapshot.expires_at <= now:
            del self._snapshots[sid]
            return None
        return snapshot

    def _evict_to_capacity(self) -> None:
        overflow = len(self._snapshots) - self._max_entries + 1
        if overflow <= 0:
            return
        oldest = sorted(
            self._snapshots.values(),
            key=lambda snap: (snap.expires_at, snap.created_at),
        )[:overflow]
        for snap in oldest:
            del self._snapshots[snap.search_id]

    def _allocate_search_id(self) -> str:
        for _ in range(8):
            sid = self._token_factory().strip()
            if sid and sid not in self._snapshots:
                return sid
        raise RuntimeError("无法分配唯一的 search_id")


def _new_search_id() -> str:
    return secrets.token_urlsafe(12)

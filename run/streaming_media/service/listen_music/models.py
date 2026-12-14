from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class BilibiliCandidate:
    """固定到具体视频分 P（bvid:cid）的不可变候选条目。"""

    bvid: str
    cid: int
    title: str
    uploader: str
    duration_ms: int
    page_title: str = ""
    search_title: str = ""

    def __post_init__(self) -> None:
        bvid = self.bvid.strip()
        title = self.title.strip()
        uploader = self.uploader.strip()
        page_title = self.page_title.strip()
        search_title = self.search_title.strip() or title

        if not bvid:
            raise ValueError("bvid 不能为空")
        if self.cid <= 0:
            raise ValueError("cid 必须为正整数")
        if not title:
            raise ValueError("title 不能为空")
        if self.duration_ms < 0:
            raise ValueError("duration_ms 不能为负数")

        object.__setattr__(self, "bvid", bvid)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "uploader", uploader)
        object.__setattr__(self, "page_title", page_title)
        object.__setattr__(self, "search_title", search_title)

    @property
    def candidate_id(self) -> str:
        return f"{self.bvid}:{self.cid}"

    @property
    def display_title(self) -> str:
        if not self.page_title or self.page_title == self.title:
            return self.title
        return f"{self.title} - {self.page_title}"


@dataclass(frozen=True, slots=True)
class ResolvedAudio:
    """短生命周期远程音频流及下载所需的请求头与备用链接。"""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    mime_type: str | None = None
    backup_urls: tuple[str, ...] | Sequence[str] = ()
    duration_ms: int | None = None
    needs_remux: bool = False

    def __post_init__(self) -> None:
        url = self.url.strip()
        if not url:
            raise ValueError("url 不能为空")
        if self.duration_ms is not None and self.duration_ms < 0:
            raise ValueError("duration_ms 不能为负数")

        headers = MappingProxyType(
            {
                str(name): str(value)
                for name, value in self.headers.items()
                if str(name).strip()
            }
        )
        backup_urls = tuple(
            dict.fromkeys(
                item
                for item in (str(raw).strip() for raw in self.backup_urls)
                if item and item != url
            )
        )

        object.__setattr__(self, "url", url)
        object.__setattr__(self, "headers", headers)
        object.__setattr__(self, "backup_urls", backup_urls)
        object.__setattr__(
            self, "mime_type", self.mime_type.strip() if self.mime_type else None
        )
        object.__setattr__(self, "needs_remux", bool(self.needs_remux))


@dataclass(frozen=True, slots=True)
class LocalMedia:
    """已落盘待发送的临时音频文件描述。"""

    path: Path | str
    filename: str
    mime_type: str
    size_bytes: int

    def __post_init__(self) -> None:
        path = Path(self.path)
        filename = self.filename.strip()
        mime_type = self.mime_type.strip()

        if not filename:
            raise ValueError("filename 不能为空")
        if not mime_type:
            raise ValueError("mime_type 不能为空")
        if self.size_bytes < 0:
            raise ValueError("size_bytes 不能为负数")

        object.__setattr__(self, "path", path)
        object.__setattr__(self, "filename", filename)
        object.__setattr__(self, "mime_type", mime_type)


@dataclass(frozen=True, slots=True)
class SearchSnapshot:
    """绑定单一会话且带过期的不可变候选快照。"""

    search_id: str
    session_id: str
    query: str
    candidates: tuple[BilibiliCandidate, ...]
    created_at: float
    expires_at: float

    def __post_init__(self) -> None:
        search_id = self.search_id.strip()
        session_id = self.session_id.strip()
        query = self.query.strip()
        candidates = tuple(self.candidates)

        if not search_id:
            raise ValueError("search_id 不能为空")
        if not session_id:
            raise ValueError("session_id 不能为空")
        if not query:
            raise ValueError("query 不能为空")
        if not candidates:
            raise ValueError("candidates 不能为空")
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at 必须晚于 created_at")

        candidate_ids = [candidate.candidate_id for candidate in candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidates 中存在重复的 candidate_id")

        object.__setattr__(self, "search_id", search_id)
        object.__setattr__(self, "session_id", session_id)
        object.__setattr__(self, "query", query)
        object.__setattr__(self, "candidates", candidates)

    def candidate(self, candidate_id: str) -> BilibiliCandidate | None:
        expected_id = candidate_id.strip()
        return next(
            (item for item in self.candidates if item.candidate_id == expected_id),
            None,
        )

    def candidate_at(self, position: int) -> BilibiliCandidate | None:
        if position < 1 or position > len(self.candidates):
            return None
        return self.candidates[position - 1]

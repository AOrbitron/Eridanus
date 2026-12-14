from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any

import aiohttp

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent
from developTools.message.message_components import File, Image, Record, Text
from framework_common.framework_util.music_config import (
    get_listen_music_config,
    listen_music_enabled,
)
from framework_common.framework_util.yamlLoader import YAMLManager

from run.streaming_media.service.listen_music.accounts import (
    AccountError,
    AccountManager,
    CredentialStore,
)
from run.streaming_media.service.listen_music.bilibili import (
    BilibiliClient,
    parse_bilibili_video_ref,
)
from run.streaming_media.service.listen_music.media import (
    FfmpegUnavailableError,
    MediaError,
    MediaLimits,
    MediaStore,
    build_download_limits,
    build_voice_limits,
)
from run.streaming_media.service.listen_music.models import BilibiliCandidate, SearchSnapshot
from run.streaming_media.service.listen_music.selection import (
    DeliveryMode,
    SearchSnapshotStore,
    is_selection_reply,
    parse_selection_reply,
)
from run.streaming_media.service.listen_music.selector import (
    SELECTOR_MAX_CANDIDATES,
    FastMusicSelector,
)
from run.streaming_media.service.listen_music.services import (
    SEARCH_LIMIT,
    DeliveryError,
    DeliveryResult,
    DeliveryService,
    MusicSearchError,
    SearchService,
    format_search_results,
    summarize_search_candidates,
)

logger = logging.getLogger("listen_music")

DATA_DIR = Path("data") / "listen_music"
DEFAULT_INTERACTION_TIMEOUT = 90.0
DEFAULT_SNAPSHOT_TTL = 300.0
DEFAULT_MAX_CONCURRENT = 4
SEARCH_SNAPSHOT_MAX_ENTRIES = 1024
DEDUP_WINDOW_SECONDS = 180.0
CONSUMED_EVENT_TTL_SECONDS = 30.0
MAX_DELIVERY_NOTE_LENGTH = 120

_CANONICAL_PREFERENCES = frozenset({"原版", "原唱", "original"})
_SEARCH_COMMAND_PREFIXES = ("搜索歌曲", "下载歌曲", "下载音乐", "搜歌")
_NOTE_REJECTED_MARKERS = (
    "正在找", "帮你找", "我帮你找", "找到了", "找到后", "搜索", "查找",
    "正在准备", "处理中", "正在处理", "下载中", "检索", "匹配",
    "关键词", "换用", "重试", "已送上", "播放", "发送",
)


@dataclass(frozen=True, slots=True)
class _MusicRequest:
    title: str
    artist: str | None = None
    version: str | None = None

    @classmethod
    def from_fields(
        cls,
        title: object,
        *,
        artist: object | None = None,
        version: object | None = None,
    ) -> "_MusicRequest":
        clean_title = _clean_field(title)
        if not clean_title:
            raise ValueError("请提供歌曲名称")
        return cls(
            title=clean_title,
            artist=_clean_field(artist) or None,
            version=_clean_field(version) or None,
        )

    @property
    def query(self) -> str:
        parts = [self.title]
        if self.artist:
            parts.append(self.artist)
        if self.version and not self.prefers_canonical:
            parts.append(self.version)
        return " ".join(parts)

    @property
    def prefers_canonical(self) -> bool:
        if not self.version:
            return False
        return "".join(self.version.casefold().split()) in _CANONICAL_PREFERENCES

    @property
    def selector_description(self) -> str:
        if self.version:
            return f"{self.query}（版本偏好：{self.version}）"
        return self.query


@dataclass(slots=True)
class _SelectionWait:
    session_id: str
    snapshot: SearchSnapshot
    bot: Any
    source_event: Any
    expires_at: float
    timer_task: asyncio.Task[None] | None = None
    cancelled: bool = False


@dataclass(slots=True)
class _LlmSearchLease:
    session_id: str
    seq: int
    expires_at: float
    search_id: str | None = None
    delivered: bool = False


def _clean_field(value: object | None) -> str:
    return " ".join(("" if value is None else str(value)).replace("\x00", "").split())


def make_session_id(event: Any) -> str:
    """群聊按群与用户双维度隔离，私聊按用户隔离，防止群友串台或抢选。"""
    user_id = getattr(event, "user_id", None)
    if user_id is None:
        user_id = getattr(getattr(event, "sender", None), "user_id", None)
    group_id = getattr(event, "group_id", None)
    if group_id is not None:
        return f"group:{group_id}:{user_id}"
    return f"private:{user_id}"


def _match_music_command(text: str) -> tuple[str, str] | None:
    """识别显式点歌/搜歌/管理指令，返回 (cmd_type, arg) 或 None。"""
    stripped = text.strip()
    if not stripped:
        return None
    normalized = " ".join(stripped.split())
    if normalized in ("/听歌状态", "/听歌登录", "/听歌登出"):
        return ("admin", normalized)
    if stripped == "点歌" or stripped.startswith("点歌 ") or stripped.startswith("点歌\t"):
        return ("pick", stripped[2:].strip())
    for prefix in _SEARCH_COMMAND_PREFIXES:
        if stripped == prefix or stripped.startswith(prefix):
            return ("search", f"{prefix}\x00{stripped[len(prefix):].strip()}")
    return None


def _extract_event_text(event: Any) -> str:
    chain = getattr(event, "message_chain", None)
    if chain is not None and hasattr(chain, "has") and chain.has(Text):
        try:
            text = "".join(str(item.text) for item in chain.get(Text)).strip()
            if text:
                return text
        except Exception:
            pass
    return str(getattr(event, "pure_text", "") or "").strip()


def _is_master(user_id: Any, config: Any) -> bool:
    if user_id is None or config is None:
        return False
    try:
        common = config.get("common_config") if isinstance(config, Mapping) else getattr(config, "common_config", None)
        basic = common.get("basic_config") if isinstance(common, Mapping) else getattr(common, "basic_config", None)
        if not isinstance(basic, Mapping):
            return False
        master = basic.get("master", {})
        master_id = master.get("id") if isinstance(master, Mapping) else master
        if isinstance(master_id, (list, tuple, set)):
            return str(user_id) in {str(item) for item in master_id}
        return master_id is not None and str(user_id) == str(master_id)
    except Exception:
        return False


def _resolve_proxy(config: Any) -> str | None:
    lm_cfg = get_listen_music_config(config)
    if not lm_cfg.get("use_proxy", False):
        return None
    try:
        common = config.get("common_config") if isinstance(config, Mapping) else getattr(config, "common_config", None)
        basic = common.get("basic_config") if isinstance(common, Mapping) else getattr(common, "basic_config", None)
        if not isinstance(basic, Mapping):
            return None
        proxy = basic.get("proxy", {})
        if isinstance(proxy, Mapping):
            return str(proxy.get("http_proxy") or "").strip() or None
    except Exception:
        return None
    return None


def _is_send_failed(result: Any) -> bool:
    """OneBot 等适配器发送失败时常返回 None 或失败 dict 而非抛异常。"""
    if result is None:
        return True
    if isinstance(result, Mapping):
        if str(result.get("status", "")).strip().lower() == "failed":
            return True
        if "retcode" in result and result.get("retcode") not in (0, "0", None):
            return True
        if result.get("ok") is False:
            return True
    return False


def _extract_message_id(result: Any) -> int | str | None:
    if isinstance(result, Mapping):
        data = result.get("data")
        if isinstance(data, Mapping) and data.get("message_id") is not None:
            return data.get("message_id")
        if result.get("message_id") is not None:
            return result.get("message_id")
    return None


def _sanitize_note(note: object | None) -> str:
    text = _clean_field(note)[:MAX_DELIVERY_NOTE_LENGTH]
    if not text:
        return ""
    if any(marker in text for marker in _NOTE_REJECTED_MARKERS):
        return ""
    return text


def _delivery_preface(candidate: BilibiliCandidate, note: object | None = None) -> str:
    clean_note = _sanitize_note(note)
    if clean_note:
        return clean_note
    return f"《{candidate.display_title}》"


def _parse_position(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        pos = value
    elif isinstance(value, str) and value.strip().isdigit():
        pos = int(value.strip())
    else:
        raise ValueError("候选序号无效，请重新搜索")
    if not 1 <= pos <= SEARCH_LIMIT:
        raise ValueError("候选序号无效，请重新搜索")
    return pos


def _generate_qr_png(qr_url: str, output_dir: Path) -> Path:
    """将二维码链接渲染为临时 PNG，优先 qrcode，次选 segno。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix="listen_music_qr_", suffix=".png", dir=output_dir)
    os.close(fd)
    qr_path = Path(raw_path)
    try:
        try:
            import qrcode

            qrcode.make(qr_url).save(qr_path)
            return qr_path
        except ImportError:
            pass

        try:
            import segno

            segno.make(qr_url).save(str(qr_path), scale=6)
            return qr_path
        except ImportError as exc:
            raise RuntimeError(
                "宿主机未安装 qrcode 库，无法生成登录二维码；可安装 qrcode[pil] 或使用 /bili login 复用账号凭证"
            ) from exc
    except Exception:
        qr_path.unlink(missing_ok=True)
        raise


class ListenMusicRuntime:
    """承载点歌插件的会话状态、媒体生命周期、选曲器与登录任务。"""

    def __init__(
        self,
        config: Any,
        *,
        data_dir: Path = DATA_DIR,
        http_session: Any | None = None,
        accounts: AccountManager | None = None,
        bilibili: BilibiliClient | None = None,
        media: MediaStore | None = None,
        search: SearchService | None = None,
        delivery: DeliveryService | None = None,
        selector: FastMusicSelector | None = None,
    ) -> None:
        self._config = config
        self._data_dir = Path(data_dir)
        self._http = http_session
        self._owns_http = http_session is None
        self._accounts = accounts
        self._bilibili = bilibili
        self._media = media
        self._search = search
        self._delivery = delivery
        self._selector = selector

        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._closed = False

        self._selection_waits: dict[str, _SelectionWait] = {}
        self._consumed_events: dict[tuple[str, str], float] = {}
        self._llm_leases: dict[int, _LlmSearchLease] = {}
        self._llm_lease_seq = 0
        self._recent_delivered: dict[tuple[str, str, str], float] = {}
        self._login_task: asyncio.Task[None] | None = None

    @property
    def config(self) -> Any:
        return self._config

    @property
    def active_selection_count(self) -> int:
        now = time.monotonic()
        return sum(
            1
            for w in self._selection_waits.values()
            if not w.cancelled and w.expires_at > now
        )

    def voice_limits(self, config: Any = None) -> MediaLimits:
        cfg = get_listen_music_config(config or self._config)
        return build_voice_limits(
            max_duration_minutes=int(cfg.get("voice_max_duration_minutes", 15) or 15),
            max_size_mb=int(cfg.get("voice_max_size_mb", 25) or 25),
        )

    def download_limits(self, config: Any = None) -> MediaLimits:
        cfg = get_listen_music_config(config or self._config)
        return build_download_limits(
            max_size_mb=int(cfg.get("download_max_size_mb", 100) or 100),
        )

    def interaction_timeout(self, config: Any = None) -> float:
        cfg = get_listen_music_config(config or self._config)
        try:
            val = float(cfg.get("interaction_timeout_seconds", DEFAULT_INTERACTION_TIMEOUT))
            return val if val > 0 else DEFAULT_INTERACTION_TIMEOUT
        except (TypeError, ValueError):
            return DEFAULT_INTERACTION_TIMEOUT

    async def ensure_started(self, config: Any = None) -> None:
        if config is not None:
            self._config = config
        if self._initialized and not self._closed:
            return
        async with self._init_lock:
            if self._initialized and not self._closed:
                return
            if self._closed:
                raise RuntimeError("点歌运行态已关闭")

            lm_cfg = get_listen_music_config(self._config)
            proxy = _resolve_proxy(self._config)
            max_concurrent = max(
                1, int(lm_cfg.get("max_concurrent_deliveries", DEFAULT_MAX_CONCURRENT) or DEFAULT_MAX_CONCURRENT)
            )
            snapshot_ttl = max(
                10.0, float(lm_cfg.get("snapshot_ttl_seconds", DEFAULT_SNAPSHOT_TTL) or DEFAULT_SNAPSHOT_TTL)
            )

            created_http = None
            if self._http is None:
                connector = aiohttp.TCPConnector(limit=16, limit_per_host=8, ttl_dns_cache=300)
                created_http = aiohttp.ClientSession(
                    connector=connector,
                    timeout=aiohttp.ClientTimeout(total=180, connect=15, sock_read=90),
                )
                self._http = created_http
                self._owns_http = True

            try:
                if self._accounts is None:
                    self._accounts = AccountManager(
                        CredentialStore(self._data_dir / "accounts.json")
                    )
                if self._bilibili is None:
                    self._bilibili = BilibiliClient(
                        self._http,
                        credentials_getter=self._accounts.get_cookies,
                        proxy=proxy,
                    )
                if self._media is None:
                    self._media = MediaStore(
                        self._http,
                        self._data_dir / "media",
                        max_concurrent_deliveries=max_concurrent,
                        proxy=proxy,
                    )
                    await self._media.reclaim_stale()
                if self._search is None:
                    self._search = SearchService(
                        self._bilibili,
                        SearchSnapshotStore(
                            ttl_seconds=snapshot_ttl,
                            max_entries=SEARCH_SNAPSHOT_MAX_ENTRIES,
                        ),
                    )
                if self._delivery is None:
                    self._delivery = DeliveryService(
                        bilibili=self._bilibili,
                        media=self._media,
                    )
                if self._selector is None:
                    self._selector = FastMusicSelector(self._http, proxy=proxy)
                self._initialized = True
            except Exception:
                if created_http is not None and not created_http.closed:
                    await created_http.close()
                    self._http = None
                raise

    async def aclose(self) -> None:
        self._closed = True
        self._initialized = False

        waits = list(self._selection_waits.values())
        self._selection_waits.clear()
        self._llm_leases.clear()
        self._consumed_events.clear()
        for wait in waits:
            wait.cancelled = True
            if wait.timer_task is not None and not wait.timer_task.done():
                wait.timer_task.cancel()

        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
            try:
                await self._login_task
            except BaseException:
                pass
        self._login_task = None

        if self._media is not None:
            await self._media.aclose()
        if self._owns_http and self._http is not None and not self._http.closed:
            await self._http.close()

    # ── EventBus 防撞检查（纯同步，避免并发无序调度竞态） ──

    def _prune_consumed_events(self, now: float) -> None:
        expired = [k for k, ts in self._consumed_events.items() if ts <= now]
        for k in expired:
            self._consumed_events.pop(k, None)

    def mark_event_consumed(self, event: Any, session_id: str) -> None:
        """必须在首个 await 前同步调用，确保并发调度的 core_reply 立刻感知。"""
        try:
            setattr(event, "_listen_music_consumed", True)
        except Exception:
            pass
        msg_id = getattr(event, "message_id", None)
        if msg_id is not None:
            now = time.monotonic()
            self._prune_consumed_events(now)
            self._consumed_events[(session_id, str(msg_id))] = now + CONSUMED_EVENT_TTL_SECONDS

    def is_active_selection_message(self, event: Any, config: Any = None) -> bool:
        if getattr(event, "_listen_music_consumed", False):
            return True
        session_id = make_session_id(event)
        msg_id = getattr(event, "message_id", None)
        now = time.monotonic()
        if msg_id is not None:
            self._prune_consumed_events(now)
            if (session_id, str(msg_id)) in self._consumed_events:
                return True
        effective_cfg = config if config is not None else self._config
        if not listen_music_enabled(effective_cfg):
            return False
        wait = self._selection_waits.get(session_id)
        if wait is None or wait.cancelled or wait.expires_at <= now:
            return False
        text = _extract_event_text(event)
        return is_selection_reply(text)

    # ── 选歌等待状态机 ──

    def cancel_selection_wait_sync(self, session_id: str) -> None:
        wait = self._selection_waits.pop(session_id, None)
        if wait is not None:
            wait.cancelled = True
            if wait.timer_task is not None and not wait.timer_task.done():
                wait.timer_task.cancel()

    def start_selection_wait(
        self, bot: Any, event: Any, snapshot: SearchSnapshot, *, config: Any = None
    ) -> _SelectionWait:
        session_id = snapshot.session_id
        self.cancel_selection_wait_sync(session_id)
        timeout = self.interaction_timeout(config)
        wait = _SelectionWait(
            session_id=session_id,
            snapshot=snapshot,
            bot=bot,
            source_event=event,
            expires_at=time.monotonic() + timeout,
        )
        self._selection_waits[session_id] = wait
        wait.timer_task = asyncio.create_task(
            self._selection_timeout_task(wait, timeout),
            name=f"listen-music-wait-{snapshot.search_id}",
        )
        return wait

    async def _selection_timeout_task(self, wait: _SelectionWait, timeout: float) -> None:
        try:
            await asyncio.sleep(timeout)
            if wait.cancelled or self._closed:
                return
            if self._selection_waits.get(wait.session_id) is not wait:
                return
            self._selection_waits.pop(wait.session_id, None)
            try:
                await wait.bot.send(wait.source_event, "没有收到选歌回复，本次搜索已结束。")
            except Exception:
                logger.exception("发送选歌超时提示失败")
        except asyncio.CancelledError:
            return

    async def handle_message(self, bot: Any, event: Any, config: Any) -> bool:
        """处理所有群聊/私聊消息；返回 True 表示已由点歌插件消费。"""
        self._config = config
        if not listen_music_enabled(config):
            return False

        text = _extract_event_text(event)
        if not text:
            return False

        session_id = make_session_id(event)
        now = time.monotonic()

        # 1) 优先处理当前会话的活动选歌等待（首个 await 前完成同步状态更新）
        active_wait = self._selection_waits.get(session_id)
        if active_wait is not None and (active_wait.cancelled or active_wait.expires_at <= now):
            self.cancel_selection_wait_sync(session_id)
            active_wait = None

        if active_wait is not None:
            if is_selection_reply(text):
                self.mark_event_consumed(event, session_id)
                await self._handle_selection_reply(bot, event, active_wait, text, config)
                return True
            # 发起者发送非选歌消息时静默取消旧等待，并继续判断是否触发新指令
            self.cancel_selection_wait_sync(session_id)

        # 2) 主人管理与显式音乐指令（与 is_listen_music_command 共用单点判定）
        matched = _match_music_command(text)
        if matched is None:
            return False

        cmd_type, payload = matched
        if cmd_type == "admin":
            if not _is_master(getattr(event, "user_id", None), config):
                return False
            await self.ensure_started(config)
            if payload == "/听歌状态":
                await self._cmd_status(bot, event, config)
            elif payload == "/听歌登录":
                await self._cmd_login(bot, event)
            else:
                await self._cmd_logout(bot, event)
            return True

        if cmd_type == "pick":
            await self._cmd_pick_song(bot, event, config, payload)
            return True

        prefix, _, rest = payload.partition("\x00")
        await self._cmd_search_song(bot, event, config, prefix, rest)
        return True

    async def _handle_selection_reply(
        self,
        bot: Any,
        event: Any,
        wait: _SelectionWait,
        text: str,
        config: Any,
    ) -> None:
        normalized = " ".join(text.split())
        if normalized == "取消":
            self.cancel_selection_wait_sync(wait.session_id)
            await bot.send(event, "已取消选歌。")
            return

        parsed = parse_selection_reply(normalized)
        if parsed is None:
            await bot.send(event, "请回复“序号”或“序号 下载”。")
            return

        position, action = parsed
        await self.ensure_started(config)
        assert self._search is not None
        current = self._search.snapshot(
            search_id=wait.snapshot.search_id,
            session_id=wait.session_id,
        )
        candidate = current.candidate_at(position) if current is not None else None
        if candidate is None:
            self.cancel_selection_wait_sync(wait.session_id)
            await bot.send(event, "搜索结果已过期，请重新搜索。")
            return

        v_limits = self.voice_limits(config)
        if (
            action is DeliveryMode.VOICE
            and v_limits.max_duration_ms is not None
            and candidate.duration_ms > v_limits.max_duration_ms
        ):
            minutes = max(1, v_limits.max_duration_ms // 60_000)
            await bot.send(
                event,
                f"第 {position} 首时长超过 {minutes} 分钟，仅可下载；请回复“{position} 下载”。",
            )
            return

        self.cancel_selection_wait_sync(wait.session_id)
        limits = self.download_limits(config) if action is DeliveryMode.DOWNLOAD else v_limits
        try:
            assert self._delivery is not None
            result = await self._delivery.deliver(candidate, limits=limits)
            await self._send_delivery(bot, event, result, action)
        except (DeliveryError, FfmpegUnavailableError, MediaError) as exc:
            await bot.send(event, str(exc))
        except Exception:
            logger.exception("选歌交付失败")
            await bot.send(event, "歌曲发送失败，请稍后重试。")

    async def _cmd_pick_song(self, bot: Any, event: Any, config: Any, query: str) -> None:
        if not query:
            await bot.send(event, "用法：点歌 <歌名/歌手或 B 站视频链接>")
            return

        session_id = make_session_id(event)
        self._clear_finished_leases(session_id)
        self.cancel_selection_wait_sync(session_id)
        await self.ensure_started(config)
        assert self._search is not None

        video_ref = parse_bilibili_video_ref(query)
        if video_ref is not None:
            await self._present_search_list(bot, event, config, query=query, video_ref=video_ref)
            return

        v_limits = self.voice_limits(config)
        try:
            snapshot = await self._search.search(
                session_id=session_id,
                query=query,
                max_duration_ms=v_limits.max_duration_ms,
            )
        except MusicSearchError as exc:
            await bot.send(event, str(exc))
            return
        except Exception:
            logger.exception("点歌搜索异常")
            await bot.send(event, "搜索歌曲时发生错误，请稍后重试。")
            return

        assert self._selector is not None
        summaries = summarize_search_candidates(snapshot)[:SELECTOR_MAX_CANDIDATES]
        position = await self._selector.select_position(
            config=config,
            request_desc=query,
            candidates=summaries,
        )
        if position is None:
            await self._open_selection_list(bot, event, config, snapshot)
            return

        primary = snapshot.candidate_at(position)
        if primary is None:
            await self._open_selection_list(bot, event, config, snapshot)
            return

        delivered, err_msg, _ = await self._attempt_candidates_delivery(
            bot,
            event,
            config,
            snapshot=snapshot,
            summaries=summaries,
            primary_position=position,
        )
        if not delivered:
            await bot.send(event, err_msg or "歌曲发送失败，请稍后重试。")

    async def _cmd_search_song(
        self, bot: Any, event: Any, config: Any, prefix: str, query: str
    ) -> None:
        if not query:
            await bot.send(event, f"用法：{prefix} <歌名/歌手或 B 站视频链接>")
            return
        session_id = make_session_id(event)
        self._clear_finished_leases(session_id)
        self.cancel_selection_wait_sync(session_id)
        await self.ensure_started(config)
        await self._present_search_list(
            bot,
            event,
            config,
            query=query,
            video_ref=parse_bilibili_video_ref(query),
        )

    async def _present_search_list(
        self,
        bot: Any,
        event: Any,
        config: Any,
        *,
        query: str,
        song_title: str | None = None,
        video_ref: Any = None,
    ) -> SearchSnapshot | None:
        session_id = make_session_id(event)
        assert self._search is not None
        try:
            snapshot = await self._search.search(
                session_id=session_id,
                query=query,
                song_title=song_title,
                video_ref=video_ref,
            )
        except MusicSearchError as exc:
            await bot.send(event, str(exc))
            return None
        except Exception:
            logger.exception("搜索歌曲失败")
            await bot.send(event, "搜索歌曲时发生错误，请稍后重试。")
            return None

        await self._open_selection_list(bot, event, config, snapshot)
        return snapshot

    async def _open_selection_list(
        self, bot: Any, event: Any, config: Any, snapshot: SearchSnapshot
    ) -> None:
        self.start_selection_wait(bot, event, snapshot, config=config)
        try:
            text = format_search_results(snapshot, voice_limits=self.voice_limits(config))
            res = await bot.send(event, text)
            if _is_send_failed(res):
                self.cancel_selection_wait_sync(snapshot.session_id)
        except Exception:
            self.cancel_selection_wait_sync(snapshot.session_id)
            raise

    # ── LLM FC 工具方法 ──

    async def find_music_for_llm(
        self,
        bot: Any,
        event: Any,
        config: Any,
        title: object,
        *,
        artist: object | None = None,
        version: object | None = None,
    ) -> dict[str, Any]:
        if not listen_music_enabled(config):
            return {"status": "disabled", "message": "Bilibili 点歌功能未开启"}

        await self.ensure_started(config)
        session_id = make_session_id(event)
        now = time.time()
        self._prune_recent_delivered(now)

        msg_id = str(getattr(event, "message_id", "") or "").strip()
        title_norm = _clean_field(title).casefold()
        mid_key = (session_id, "mid", msg_id) if msg_id else None
        title_key = (session_id, "title", title_norm) if title_norm else None
        if (mid_key and mid_key in self._recent_delivered) or (
            title_key and title_key in self._recent_delivered
        ):
            return {
                "_terminal": True,
                "status": "delivered",
                "note": "刚刚已发送过",
            }

        lease = self._begin_lease(session_id)
        try:
            self.cancel_selection_wait_sync(session_id)
            music = _MusicRequest.from_fields(title, artist=artist, version=version)
            v_limits = self.voice_limits(config)
            assert self._search is not None
            snapshot = await self._search.search(
                session_id=session_id,
                query=music.query,
                song_title=music.title,
                max_duration_ms=v_limits.max_duration_ms,
            )
            if not self._complete_lease(lease, snapshot):
                return {"status": "error", "message": "歌曲请求已被新的消息替换"}

            assert self._selector is not None
            summaries = summarize_search_candidates(snapshot)[:SELECTOR_MAX_CANDIDATES]
            position = await self._selector.select_position(
                config=config,
                request_desc=music.selector_description,
                candidates=summaries,
            )
            if position is not None and snapshot.candidate_at(position) is not None:
                self._consume_lease(lease)
                delivered, err_msg, delivered_candidate = await self._attempt_candidates_delivery(
                    bot,
                    event,
                    config,
                    snapshot=snapshot,
                    summaries=summaries,
                    primary_position=position,
                )
                if delivered and delivered_candidate is not None:
                    lease.delivered = True
                    done_ts = time.time()
                    if mid_key:
                        self._recent_delivered[mid_key] = done_ts
                    if title_key:
                        self._recent_delivered[title_key] = done_ts
                    return {
                        "_terminal": True,
                        "status": "delivered",
                        "title": delivered_candidate.display_title,
                    }
                message = err_msg or "歌曲发送失败，请稍后重试。"
                await bot.send(event, message)
                return {
                    "_terminal": True,
                    "status": "failed",
                    "message": message,
                }

            return {
                "status": "candidates",
                "search_id": snapshot.search_id,
                "candidates": [
                    {
                        "position": item.position,
                        "title": item.title,
                        "duration": item.duration,
                        "search_title": item.search_title,
                        "page_title": item.page_title,
                    }
                    for item in summarize_search_candidates(snapshot)
                ],
            }
        except asyncio.CancelledError:
            self._discard_lease(lease)
            raise
        except (MusicSearchError, ValueError) as exc:
            self._discard_lease(lease)
            return {"status": "error", "message": str(exc)}
        except Exception:
            self._discard_lease(lease)
            logger.exception("find_music 执行异常")
            return {"status": "error", "message": "搜索歌曲时发生错误，请稍后重试。"}

    async def deliver_music_for_llm(
        self,
        bot: Any,
        event: Any,
        config: Any,
        search_id: object,
        position: object,
        *,
        note: object | None = None,
    ) -> dict[str, Any]:
        if not listen_music_enabled(config):
            return {"status": "disabled", "message": "Bilibili 点歌功能未开启"}

        await self.ensure_started(config)
        session_id = make_session_id(event)
        delivered = False
        try:
            normalized_id = str(search_id or "").strip()
            selected_pos = _parse_position(position)
            lease = self._active_lease(session_id, normalized_id)
            if lease is None:
                return {
                    "status": "error",
                    "message": "候选已失效，请重新调用 find_music 检索当前请求后再调用 deliver_music。",
                }

            assert self._search is not None
            snapshot = self._search.snapshot(search_id=normalized_id, session_id=session_id)
            if snapshot is None:
                self._discard_lease(lease)
                return {
                    "status": "error",
                    "message": "候选已过期，请重新调用 find_music 检索。",
                }
            candidate = snapshot.candidate_at(selected_pos)
            if candidate is None:
                return {
                    "status": "error",
                    "message": "候选序号超出范围，请重新调用 find_music 检索。",
                }
            if not self._consume_lease(lease):
                return {"status": "error", "message": "候选已失效，请重新检索。"}

            await self._deliver_with_preface(
                bot,
                event,
                config,
                candidate=candidate,
                action=DeliveryMode.VOICE,
                preface=_delivery_preface(candidate, note),
            )
            delivered = True
            lease.delivered = True
            now = time.time()
            msg_id = str(getattr(event, "message_id", "") or "").strip()
            if msg_id:
                self._recent_delivered[(session_id, "mid", msg_id)] = now
            self._recent_delivered[(session_id, "title", candidate.title.casefold())] = now
            return {
                "_terminal": True,
                "status": "delivered",
                "title": candidate.display_title,
            }
        except (ValueError, DeliveryError, FfmpegUnavailableError, MediaError) as exc:
            if not delivered:
                await bot.send(event, str(exc))
            return {"_terminal": True, "status": "failed", "message": str(exc)}
        except Exception:
            logger.exception("deliver_music 执行异常")
            if not delivered:
                await bot.send(event, "歌曲发送失败，请稍后重试。")
            return {
                "_terminal": True,
                "status": "failed",
                "message": "歌曲发送失败，请稍后重试。",
            }

    async def search_music_for_llm(
        self,
        bot: Any,
        event: Any,
        config: Any,
        title: object,
        *,
        artist: object | None = None,
        version: object | None = None,
    ) -> dict[str, Any]:
        if not listen_music_enabled(config):
            return {"status": "disabled", "message": "Bilibili 点歌功能未开启"}

        await self.ensure_started(config)
        session_id = make_session_id(event)
        self._clear_finished_leases(session_id)
        self.cancel_selection_wait_sync(session_id)
        try:
            raw_text = _extract_event_text(event)
            video_ref = parse_bilibili_video_ref(raw_text) or parse_bilibili_video_ref(
                str(title or "")
            )
            if video_ref is not None:
                query = video_ref.bvid or f"av{video_ref.aid}"
                song_title = None
            else:
                music = _MusicRequest.from_fields(title, artist=artist, version=version)
                query = music.query
                song_title = music.title

            snapshot = await self._present_search_list(
                bot,
                event,
                config,
                query=query,
                song_title=song_title,
                video_ref=video_ref,
            )
            if snapshot is None:
                return {"_terminal": True, "status": "failed"}
            return {
                "_terminal": True,
                "status": "selection_prompted",
                "count": len(snapshot.candidates),
            }
        except ValueError as exc:
            await bot.send(event, str(exc))
            return {"_terminal": True, "status": "failed", "message": str(exc)}
        except Exception:
            logger.exception("search_music 执行异常")
            await bot.send(event, "搜索歌曲时发生错误，请稍后重试。")
            return {
                "_terminal": True,
                "status": "failed",
                "message": "搜索歌曲时发生错误，请稍后重试。",
            }

    # ── 音频准备、语音回退与多候选重试 ──

    async def _attempt_candidates_delivery(
        self,
        bot: Any,
        event: Any,
        config: Any,
        *,
        snapshot: SearchSnapshot,
        summaries: tuple[Any, ...],
        primary_position: int,
    ) -> tuple[bool, str | None, BilibiliCandidate | None]:
        primary = snapshot.candidate_at(primary_position)
        if primary is None:
            return False, "候选无效", None

        attempts: list[BilibiliCandidate] = [primary]
        for item in summaries:
            if item.position == primary_position:
                continue
            alt = snapshot.candidate_at(item.position)
            if alt is not None and len(attempts) < 3:
                attempts.append(alt)

        last_err: str | None = None
        for candidate in attempts:
            try:
                await self._deliver_with_preface(
                    bot,
                    event,
                    config,
                    candidate=candidate,
                    action=DeliveryMode.VOICE,
                    preface=_delivery_preface(candidate),
                )
                return True, None, candidate
            except FfmpegUnavailableError as exc:
                return False, str(exc), None
            except (ValueError, DeliveryError, MediaError) as exc:
                last_err = str(exc)
                logger.warning("候选 %s 交付失败：%s", candidate.candidate_id, exc)
                continue
            except Exception:
                logger.exception("自动交付候选 %s 异常", candidate.candidate_id)
                last_err = "歌曲发送失败，请稍后重试。"
                break
        return False, last_err, None

    async def _deliver_with_preface(
        self,
        bot: Any,
        event: Any,
        config: Any,
        *,
        candidate: BilibiliCandidate,
        action: DeliveryMode,
        preface: str,
    ) -> None:
        assert self._delivery is not None
        limits = (
            self.download_limits(config)
            if action is DeliveryMode.DOWNLOAD
            else self.voice_limits(config)
        )
        prepared = await self._delivery.deliver(candidate, limits=limits)
        handed_off = False
        try:
            await bot.send(event, preface)
            handed_off = True
            await self._send_delivery(bot, event, prepared, action)
        except BaseException:
            if not handed_off and self._media is not None:
                await self._media.release(prepared.media)
            raise

    async def _send_delivery(
        self,
        bot: Any,
        event: Any,
        result: DeliveryResult,
        action: DeliveryMode,
    ) -> None:
        assert self._media is not None
        try:
            media_path = Path(result.media.path).resolve()
            sent = False
            if action is DeliveryMode.VOICE:
                try:
                    res = await asyncio.wait_for(
                        bot.send(event, Record(file=str(media_path))),
                        timeout=180,
                    )
                    if not _is_send_failed(res):
                        sent = True
                    else:
                        logger.warning("语音发送返回失败结果，自动回退文件发送")
                except Exception as exc:
                    logger.warning("语音发送异常，自动回退文件发送：%s", exc)

            if not sent:
                filename = result.media.filename or media_path.name
                res = await asyncio.wait_for(
                    bot.send(event, [File(file=str(media_path), name=filename)]),
                    timeout=180,
                )
                if _is_send_failed(res):
                    raise DeliveryError("音频文件发送失败，请稍后重试")
        finally:
            await self._media.release(result.media)

    # ── 主人管理指令 ──

    async def _cmd_status(self, bot: Any, event: Any, config: Any) -> None:
        assert self._accounts is not None
        assert self._bilibili is not None
        assert self._media is not None

        status = await self._accounts.get_status(
            profile_fetcher=self._bilibili.profile_from_cookies
        )
        source_labels = {
            "local": "插件独立登录",
            "bili_dynamic": "复用 bili_dynamic 凭证",
            "anonymous": "匿名模式",
        }
        account_line = source_labels[status.source]
        if status.display_name:
            account_line = f"{account_line}（{status.display_name}）"
        if status.storage_error:
            account_line = f"{account_line} [本地凭证读取失败]"

        ffmpeg_line = (
            f"可用（{self._media.ffmpeg_path}）"
            if self._media.ffmpeg_available
            else "未检测到（无法听歌或下载）"
        )
        lines = [
            f"点歌开关：{'开启' if listen_music_enabled(config) else '关闭'}",
            f"ffmpeg：{ffmpeg_line}",
            f"Bilibili 凭证：{account_line}",
            f"活跃选歌会话：{self.active_selection_count}",
            f"最大并发交付：{self._media.max_concurrent_deliveries}",
        ]
        await bot.send(event, "\n".join(lines))

    async def _cmd_login(self, bot: Any, event: Any) -> None:
        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
            try:
                await self._login_task
            except BaseException:
                pass

        self._login_task = asyncio.create_task(
            self._run_qr_login(bot, event),
            name="listen-music-qr-login",
        )

    async def _run_qr_login(self, bot: Any, event: Any) -> None:
        assert self._bilibili is not None
        assert self._accounts is not None
        qr_path: Path | None = None
        poll_token: str | None = None
        qr_msg_id: int | str | None = None
        try:
            qr_session = await self._bilibili.start_qr_login()
            poll_token = qr_session.poll_token
            qr_path = await asyncio.to_thread(
                _generate_qr_png, qr_session.qr_url, self._data_dir / "tmp"
            )
            send_res = await bot.send(
                event, ["请使用 Bilibili 扫码登录点歌账号（180 秒内有效）：", Image(file=str(qr_path))]
            )
            qr_msg_id = _extract_message_id(send_res)

            deadline = min(qr_session.expires_at, time.time() + 180.0)
            while time.time() < deadline:
                await asyncio.sleep(2.0)
                poll = await self._bilibili.poll_qr_login(poll_token)
                if poll.state == "confirmed":
                    profile = None
                    if poll.cookies:
                        try:
                            profile = await self._bilibili.profile_from_cookies(poll.cookies)
                        except Exception:
                            profile = None
                    display_name = profile.display_name if profile else None
                    await self._accounts.save_local_cookies(
                        poll.cookies or {}, display_name=display_name
                    )
                    poll_token = None
                    await self._try_recall(bot, qr_msg_id)
                    suffix = f"（{display_name}）" if display_name else ""
                    await bot.send(event, f"Bilibili 点歌账号登录成功{suffix}。")
                    return
                if poll.state == "expired":
                    poll_token = None
                    await self._try_recall(bot, qr_msg_id)
                    await bot.send(event, "登录二维码已过期，请重新发送 /听歌登录。")
                    return

            await self._try_recall(bot, qr_msg_id)
            await bot.send(event, "登录二维码已超时，请重新发送 /听歌登录。")
        except asyncio.CancelledError:
            if poll_token is not None:
                try:
                    await self._bilibili.cancel_qr_login(poll_token)
                except Exception:
                    pass
            raise
        except (AccountError, RuntimeError) as exc:
            await bot.send(event, str(exc))
        except Exception:
            logger.exception("Bilibili 扫码登录失败")
            await bot.send(event, "Bilibili 扫码登录失败，请稍后重试。")
        finally:
            if poll_token is not None:
                try:
                    await self._bilibili.cancel_qr_login(poll_token)
                except Exception:
                    pass
            if qr_path is not None:
                qr_path.unlink(missing_ok=True)

    async def _try_recall(self, bot: Any, message_id: int | str | None) -> None:
        if message_id is None or not hasattr(bot, "recall"):
            return
        try:
            await bot.recall(message_id)
        except Exception:
            pass

    async def _cmd_logout(self, bot: Any, event: Any) -> None:
        assert self._accounts is not None
        try:
            removed = await self._accounts.logout_local()
        except AccountError as exc:
            await bot.send(event, str(exc))
            return
        if removed:
            await bot.send(event, "已退出点歌插件独立登录（未影响 /bili login 凭证）。")
        else:
            await bot.send(event, "当前未保存点歌插件独立登录凭证。")

    # ── LLM 搜索租约与去重辅助 ──

    def _begin_lease(self, session_id: str) -> _LlmSearchLease:
        now = time.monotonic()
        expired = [k for k, v in self._llm_leases.items() if v.expires_at <= now]
        for k in expired:
            self._llm_leases.pop(k, None)
        if len(self._llm_leases) >= SEARCH_SNAPSHOT_MAX_ENTRIES:
            oldest = min(self._llm_leases, key=lambda k: self._llm_leases[k].expires_at)
            self._llm_leases.pop(oldest, None)
        self._llm_lease_seq += 1
        lease = _LlmSearchLease(
            session_id=session_id,
            seq=self._llm_lease_seq,
            expires_at=now + DEFAULT_SNAPSHOT_TTL,
        )
        self._llm_leases[lease.seq] = lease
        return lease

    def _complete_lease(self, lease: _LlmSearchLease, snapshot: SearchSnapshot) -> bool:
        if self._llm_leases.get(lease.seq) is not lease:
            return False
        lease.search_id = snapshot.search_id
        lease.expires_at = snapshot.expires_at
        return True

    def _active_lease(self, session_id: str, search_id: str) -> _LlmSearchLease | None:
        if not search_id:
            return None
        now = time.monotonic()
        for lease in list(self._llm_leases.values()):
            if lease.session_id != session_id or lease.search_id != search_id:
                continue
            if lease.expires_at <= now:
                self._discard_lease(lease)
                return None
            return lease
        return None

    def _consume_lease(self, lease: _LlmSearchLease) -> bool:
        if self._llm_leases.get(lease.seq) is not lease:
            return False
        self._llm_leases.pop(lease.seq, None)
        return True

    def _discard_lease(self, lease: _LlmSearchLease) -> None:
        if self._llm_leases.get(lease.seq) is lease:
            self._llm_leases.pop(lease.seq, None)

    def _clear_finished_leases(self, session_id: str) -> None:
        for seq in [
            k
            for k, lease in self._llm_leases.items()
            if lease.session_id == session_id and lease.search_id is not None
        ]:
            self._llm_leases.pop(seq, None)

    def _prune_recent_delivered(self, now: float) -> None:
        for key, ts in list(self._recent_delivered.items()):
            if now - ts >= DEDUP_WINDOW_SECONDS:
                self._recent_delivered.pop(key, None)


_runtime: ListenMusicRuntime | None = None


def get_runtime(config: Any = None) -> ListenMusicRuntime:
    global _runtime
    if _runtime is None or _runtime._closed:
        cfg = config if config is not None else _safe_global_config()
        _runtime = ListenMusicRuntime(cfg)
    elif config is not None:
        _runtime._config = config
    return _runtime


def set_runtime_for_testing(runtime: ListenMusicRuntime | None) -> None:
    global _runtime
    _runtime = runtime


def _safe_global_config() -> Any:
    try:
        return YAMLManager.get_instance()
    except Exception:
        return None


def is_active_selection_message(event: Any, config: Any = None) -> bool:
    """供 core_reply 入口调用，判断是否应将当前消息让渡给点歌选歌流程。"""
    if getattr(event, "_listen_music_consumed", False):
        return True
    if _runtime is None or _runtime._closed:
        return False
    return _runtime.is_active_selection_message(event, config=config)


def is_listen_music_command(event: Any, config: Any = None) -> bool:
    """判断消息是否为已启用的显式点歌/搜歌/管理指令，避免私聊或 @bot 触发 AI 双回复。"""
    effective_cfg = config if config is not None else (_runtime.config if _runtime is not None else _safe_global_config())
    if not listen_music_enabled(effective_cfg):
        return False
    matched = _match_music_command(_extract_event_text(event))
    if matched is None:
        return False
    cmd_type, _ = matched
    if cmd_type == "admin":
        return _is_master(getattr(event, "user_id", None), effective_cfg)
    return True


async def find_music(
    bot: Any,
    event: Any,
    config: Any,
    title: str,
    artist: str = "",
    version: str = "",
) -> dict[str, Any]:
    runtime = get_runtime(config)
    return await runtime.find_music_for_llm(
        bot, event, config, title, artist=artist or None, version=version or None
    )


async def deliver_music(
    bot: Any,
    event: Any,
    config: Any,
    search_id: str,
    position: int,
    note: str = "",
) -> dict[str, Any]:
    runtime = get_runtime(config)
    return await runtime.deliver_music_for_llm(
        bot, event, config, search_id, position, note=note or None
    )


async def search_music(
    bot: Any,
    event: Any,
    config: Any,
    title: str,
    artist: str = "",
    version: str = "",
) -> dict[str, Any]:
    runtime = get_runtime(config)
    return await runtime.search_music_for_llm(
        bot, event, config, title, artist=artist or None, version=version or None
    )


def _schedule_close(old_runtime: ListenMusicRuntime) -> None:
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(old_runtime.aclose(), name="listen-music-close-old")
    except RuntimeError:
        # 同步加载期无运行事件循环时同步标记关闭并取消定时句柄
        old_runtime._closed = True
        old_runtime._initialized = False
        for wait in old_runtime._selection_waits.values():
            wait.cancelled = True
            if wait.timer_task is not None and not wait.timer_task.done():
                wait.timer_task.cancel()
        old_runtime._selection_waits.clear()


def main(bot: Any, config: Any) -> None:
    global _runtime
    if _runtime is not None:
        _schedule_close(_runtime)
    runtime = ListenMusicRuntime(config)
    _runtime = runtime

    @bot.on(GroupMessageEvent)
    async def listen_music_group(event: GroupMessageEvent) -> None:
        await runtime.handle_message(bot, event, config)

    @bot.on(PrivateMessageEvent)
    async def listen_music_private(event: PrivateMessageEvent) -> None:
        await runtime.handle_message(bot, event, config)

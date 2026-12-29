# developTools/adapters/milky_adapter.py
# Milky Protocol 1.3 Adapter for Eridanus
import asyncio
import base64
import json
import os
import sys
import time
import uuid
import weakref
import sqlite3
import hashlib
import urllib.parse
from contextvars import ContextVar
from pathlib import Path
from typing import Type, Union, Dict, Optional, List, Any

from aiohttp import web
import httpx
import websockets

from developTools.adapters.protocol_utils import (
    build_ws_connect_kwargs,
    verify_token_auth,
)

from developTools.event.base import EventBase
from developTools.event.eventFactory import EventFactory
from developTools.event.events import (
    GroupMessageEvent,
    PrivateMessageEvent,
    is_self_message_event,
    LifecycleMetaEvent,
    NoticeEvent,
    GroupRecallNoticeEvent,
    FriendRecallNoticeEvent,
    PokeNotifyEvent,
    GroupIncreaseNoticeEvent,
    GroupDecreaseNoticeEvent,
    GroupBanNoticeEvent,
    GroupAdminNoticeEvent,
)
from developTools.message.message_chain import MessageChain
from developTools.message.message_components import MessageComponent, Text, Reply, Node, File, Image, Face, At
from developTools.utils.logger import get_logger
from framework_common.utils.utils import convert_list_to_type

_handler_peer = ContextVar("milky_handler_peer", default=None)


class EventBus:
    def __init__(self, handler_timeout_warning: float = 10.0, enable_monitoring: bool = True) -> None:
        self.handlers: dict[Type[EventBase], set] = {}
        self.handler_timeout_warning = handler_timeout_warning
        self.enable_monitoring = enable_monitoring
        self.logger = get_logger() if enable_monitoring else None
        self._handler_info_cache: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()

    def subscribe(self, event: Type[EventBase], handler):
        if event not in self.handlers:
            self.handlers[event] = set()
        self.handlers[event].add(handler)

    def on(self, event: Type[EventBase]):
        def decorator(func):
            self.subscribe(event, func)
            return func
        return decorator

    def set_handler_timeout_warning(self, timeout: float):
        self.handler_timeout_warning = timeout
        if self.logger:
            self.logger.info_msg(f"Handler超时警告阈值已设置为: {timeout}秒")

    def toggle_monitoring(self, enabled: bool):
        self.enable_monitoring = enabled
        if enabled and self.logger is None:
            self.logger = get_logger()

    async def emit(self, event_instance: EventBase) -> None:
        if is_self_message_event(event_instance):
            return
        event_type = type(event_instance)
        if handlers := self.handlers.get(event_type):
            from developTools.adapters.info_cache import enter_virtual_event_context, exit_virtual_event_context
            v_token = enter_virtual_event_context(event_instance)
            try:
                for handler in handlers:
                    async def invoke(callback=handler):
                        scene = "group" if getattr(event_instance, "group_id", None) else "friend"
                        peer = getattr(event_instance, "group_id", None) or getattr(event_instance, "user_id", None)
                        token = _handler_peer.set((scene, peer))
                        try:
                            await callback(event_instance)
                        finally:
                            _handler_peer.reset(token)
                    task = asyncio.create_task(invoke())
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            finally:
                exit_virtual_event_context(v_token)


class MilkyAdapter:
    def __init__(
        self,
        api_url: str = "http://127.0.0.1:3001",
        event_ws_url: str = "ws://127.0.0.1:3001/event",
        access_token: str = "",
        config = None,
        blocked_loggers = None,
        enable_monitoring: bool = True,
        handler_timeout_warning: float = 10.0,
        api_timeout: float = 60.0,
        message_cache_path: Optional[str] = None,
        client_enable: bool = True,
        api_enable: Optional[bool] = None,
        webhook_enable: bool = False,
        webhook_host: str = "0.0.0.0",
        webhook_port: int = 8082,
        **kwargs
    ):
        self.api_url = (api_url or "").strip().rstrip("/")
        self.event_ws_url = (event_ws_url or "").strip()
        self.access_token = (access_token or "").strip()
        self.client_enable = bool(client_enable)
        self.webhook_enable = bool(webhook_enable)
        self.webhook_host = (webhook_host or "0.0.0.0").strip() or "0.0.0.0"
        self.webhook_port = int(webhook_port)
        self.api_enable = (
            bool(api_enable)
            if api_enable is not None
            else bool(self.api_url and (self.client_enable or self.webhook_enable))
        )
        self._event_ws_enabled = bool(self.client_enable and self.event_ws_url)
        self.config = config
        self.id = 1000000
        self.is_secondary = False

        self.logger = get_logger(blocked_loggers=blocked_loggers)
        self.event_bus = EventBus(handler_timeout_warning=handler_timeout_warning, enable_monitoring=enable_monitoring)

        self.websocket: Optional[websockets.WebSocketClientProtocol] = None
        self._connected_at: Optional[float] = None
        self._last_event_at: Optional[float] = None
        self._last_api_rtt_ms: Optional[float] = None
        self._impl_info: Dict[str, Any] = {}
        self._login_nickname: str = ""
        self._message_queue = asyncio.Queue()
        self.receive_task: Optional[asyncio.Task] = None
        self._processing_task: Optional[asyncio.Task] = None
        self._running = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._webhook_runner: Optional[web.AppRunner] = None
        self._webhook_bound_port: Optional[int] = None
        self._webhook_error: str = ""
        self._recent_dual_events: Dict[tuple, float] = {}
        self._message_context = {}
        self._request_context = {}
        cache_path = Path(message_cache_path) if message_cache_path else Path("data/dataBase/milky_recent_messages.db")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._message_db = sqlite3.connect(str(cache_path))
        self._message_db.execute("PRAGMA journal_mode=WAL")
        self._message_db.execute("PRAGMA cache_size=-2000")
        self._message_db.execute("PRAGMA temp_store=FILE")
        self._message_db.execute("CREATE TABLE IF NOT EXISTS messages (account INTEGER, scene TEXT, peer INTEGER, seq INTEGER, body TEXT, saved REAL, PRIMARY KEY(account,scene,peer,seq))")
        self._message_db.execute("CREATE INDEX IF NOT EXISTS idx_messages_saved ON messages(saved)")
        self._message_db.execute("DELETE FROM messages WHERE saved < ?", (time.time() - 7 * 86400,))
        self._message_db.commit()
        self._cache_write_count = 0

        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        # 显式关闭环境变量代理，直连本机 localhost/127.0.0.1
        self._api_timeout = float(api_timeout)
        self._http_client = httpx.AsyncClient(
            headers=headers, timeout=httpx.Timeout(self._api_timeout, connect=10.0), trust_env=False
        )

    def get_endpoint_summary(self) -> str:
        """返回不包含鉴权密钥的已启用 Milky 通道摘要。"""
        parts = []
        if self.api_enable and self.api_url:
            parts.append(self.api_url)
        if self._event_ws_enabled and self.event_ws_url:
            parts.append(f"WS({self.event_ws_url})")
        if self.webhook_enable:
            port = self._webhook_bound_port if self._webhook_bound_port is not None else self.webhook_port
            parts.append(f"Webhook(http://{self.webhook_host}:{port})")
        return " + ".join(parts) if parts else "离线模式（未启用通道）"

    def get_transport_status(self) -> Dict[str, Any]:
        """返回当前 Milky 各传输通道状态（不含 access_token）。"""
        ws_connected = self.websocket is not None
        webhook_listening = self._webhook_runner is not None
        connected_at = self._connected_at
        connected_seconds = max(0, int(time.time() - connected_at)) if connected_at else 0
        return {
            "ws_connected": ws_connected,
            "webhook_listening": webhook_listening,
            "connected_at": connected_at,
            "connected_seconds": connected_seconds,
            "last_event_at": self._last_event_at,
            "last_api_rtt_ms": self._last_api_rtt_ms,
            "client": {
                "enable": self.client_enable,
                "api_enable": self.api_enable,
                "api_url": self.api_url if self.api_enable else "",
                "event_ws_url": self.event_ws_url if self._event_ws_enabled else "",
                "ws_connected": ws_connected,
            },
            "webhook_server": {
                "enable": self.webhook_enable,
                "host": self.webhook_host,
                "port": self._webhook_bound_port if self._webhook_bound_port is not None else self.webhook_port,
                "listening": webhook_listening,
                "error": self._webhook_error,
            },
        }

    @property
    def self_id(self):
        return self.id

    def on(self, event: Type[EventBase]):
        return self.event_bus.on(event)

    async def _call_api(self, action: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        if not self.api_enable or not self.api_url:
            self.logger.warning(f"Milky API [{action}] 未执行：client 未启用或未配置 api_url")
            return {"status": "failed", "retcode": -1, "data": None, "msg": "Milky HTTP API 未启用或未配置 api_url"}
        params = dict(params or {})
        endpoint = action
        if action == "send_group_msg":
            endpoint = "send_group_message"
            if "group_id" in params:
                params["group_id"] = int(params["group_id"])
        elif action == "send_private_msg":
            endpoint = "send_private_message"
            if "user_id" in params:
                params["user_id"] = int(params["user_id"])
        elif action == "delete_msg":
            if "group_id" in params:
                endpoint = "recall_group_message"
            elif "user_id" in params:
                endpoint = "recall_private_message"
            else:
                endpoint = "recall_group_message"
            if "message_id" in params and "message_seq" not in params:
                params["message_seq"] = int(params["message_id"])

        api_root = self.api_url if self.api_url.endswith("/api") else f"{self.api_url}/api"
        url = f"{api_root}/{endpoint}"
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"

        try:
            post_kwargs: Dict[str, Any] = {"json": params, "headers": headers}
            if timeout is not None:
                post_kwargs["timeout"] = httpx.Timeout(float(timeout), connect=10.0)
            t0 = time.perf_counter()
            resp = await self._http_client.post(url, **post_kwargs)
            if resp.status_code == 200:
                self._last_api_rtt_ms = round((time.perf_counter() - t0) * 1000, 1)
                data = resp.json()
                if data.get("retcode", 0) != 0 or data.get("status") == "failed":
                    self.logger.error(f"Milky API [{endpoint}] 失败: {data.get('message', data.get('msg', 'unknown error'))}")
                    data.setdefault("msg", data.get("message", ""))
                return data
            else:
                self.logger.error(f"Milky API [{endpoint}] HTTP 状态码: {resp.status_code}, 内容: {resp.text}")
                return {"status": "failed", "retcode": resp.status_code, "data": None, "msg": resp.text}
        except Exception as e:
            detail = f"{type(e).__name__}: {e}"
            self.logger.error(f"Milky API [{endpoint}] 调用失败: {detail}")
            # Never retry sends automatically: the server may already have sent it.
            return {"status": "failed", "retcode": -1, "data": None, "msg": detail}

    _FILE_BASE64_FALLBACK_MAX_BYTES = 50 * 1024 * 1024

    @staticmethod
    def _strip_win_leading_slash(path_str: str) -> str:
        if len(path_str) >= 3 and path_str[0] in ("/", "\\") and path_str[2] == ":" and path_str[1].isalpha():
            return path_str[1:]
        return path_str

    @classmethod
    def _extract_file_uri_raw_path(cls, value: str) -> str:
        """从 file:// URI 中提取本地路径，兼容 file://D:/、file:///D:/、file://localhost/... 及字面量 % 文件名。"""
        raw_literal = value[7:]
        if raw_literal.lower().startswith("localhost/"):
            raw_literal = raw_literal[9:]
        raw_literal = cls._strip_win_leading_slash(raw_literal)
        raw_unquoted = cls._strip_win_leading_slash(urllib.parse.unquote(raw_literal))
        # 若字面路径在磁盘上真实存在（例如 File.__init__ 未编码且文件名自带 %20 / %），优先按字面路径读取
        if raw_literal and os.path.exists(raw_literal):
            return raw_literal
        return raw_unquoted

    @classmethod
    def _resolve_local_file_path(cls, value) -> Optional[Path]:
        value = str(value or "").strip()
        if not value or value.startswith(("http://", "https://", "base64://")):
            return None
        raw = cls._extract_file_uri_raw_path(value) if value.startswith("file://") else value
        if not raw:
            return None
        try:
            p = Path(raw).resolve()
            if p.is_file():
                return p
        except OSError:
            return None
        return None

    @classmethod
    def _media_uri(cls, value):
        value = str(value or "").strip()
        if not value or value.startswith(("http://", "https://", "base64://")):
            return value
        if value.startswith("file://"):
            raw = cls._extract_file_uri_raw_path(value)
            # Windows 盘符路径：兼容 file://D:/... 与 file:///D:/...，统一输出 RFC 8089 的 file:///D:/...
            if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
                if os.name == "nt":
                    return Path(raw).resolve().as_uri()
                return "file:///" + urllib.parse.quote(raw.replace("\\", "/"), safe="/:")
            if raw.startswith("/"):
                if os.name != "nt":
                    return Path(raw).resolve().as_uri()
                return "file://" + urllib.parse.quote(raw, safe="/:")
            return Path(raw).resolve().as_uri()
        return Path(value).resolve().as_uri()

    def _is_local_api_host(self) -> bool:
        try:
            host = (urllib.parse.urlparse(self.api_url).hostname or "").lower()
            return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
        except Exception:
            return True

    @classmethod
    def _encode_local_file_base64_uri(cls, local_path: Path) -> Optional[str]:
        try:
            size = local_path.stat().st_size
            if size <= 0 or size > cls._FILE_BASE64_FALLBACK_MAX_BYTES:
                return None
            return "base64://" + base64.b64encode(local_path.read_bytes()).decode("ascii")
        except Exception:
            return None

    @staticmethod
    def _is_file_uri_read_error(result: Any) -> bool:
        """判断服务端错误是否发生在读取 file:// 本地路径阶段（尚未上传 QQ），以便安全降级到 base64://。"""
        if not isinstance(result, dict):
            return False
        if result.get("status") == "ok" and result.get("retcode", 0) == 0:
            return False
        if result.get("retcode") == -1:
            return False
        msg = str(result.get("message") or result.get("msg") or "").lower()
        if not msg:
            return False
        indicators = (
            "no such file",
            "not found",
            "file not exist",
            "does not exist",
            "cannot find",
            "cannot open",
            "failed to open",
            "failed to read",
            "invalid uri",
            "invalid file",
            "unsupported uri",
            "uri",
            "enoent",
            "filenotfound",
            "permission denied",
            "不存在",
            "找不到",
            "无法读取",
            "无法打开",
            "路径",
            "非法",
        )
        return any(k in msg for k in indicators)

    @classmethod
    def _file_name_from_ref(cls, file_ref: str) -> str:
        ref = str(file_ref or "").strip()
        if not ref or ref.startswith("base64://"):
            return "file"
        if ref.startswith(("http://", "https://")):
            path = urllib.parse.unquote(urllib.parse.urlparse(ref).path)
            return os.path.basename(path.rstrip("/")) or "file"
        if ref.startswith("file://"):
            raw = cls._extract_file_uri_raw_path(ref)
            return os.path.basename(raw.replace("\\", "/").rstrip("/")) or "file"
        return os.path.basename(ref.replace("\\", "/").rstrip("/")) or "file"

    @staticmethod
    def _is_file_component(comp) -> bool:
        return isinstance(comp, File) or (isinstance(comp, dict) and comp.get("type") == "file")

    @classmethod
    def _extract_file_info(cls, comp) -> tuple[str, str]:
        if isinstance(comp, File):
            file_ref = comp.file
            inferred = cls._file_name_from_ref(file_ref)
            raw_name = (comp.name or "").strip()
            # 若 comp.name 只是未解码/带 query 的 basename，则用规范化后的 inferred
            if not raw_name or (file_ref.startswith(("http://", "https://")) and ("?" in raw_name or "#" in raw_name)):
                file_name = inferred
            elif file_ref.startswith("file://") and raw_name == os.path.basename(file_ref.replace("\\", "/").rstrip("/")):
                file_name = inferred
            else:
                file_name = raw_name
            return file_ref, file_name or "file"
        data = comp.get("data", {}) if isinstance(comp, dict) else {}
        file_ref = str(data.get("file_uri") or data.get("file") or data.get("url") or "")
        file_name = str(data.get("file_name") or data.get("name") or "").strip() or cls._file_name_from_ref(file_ref)
        return file_ref, file_name or "file"

    @classmethod
    def _normalize_components(cls, components: Union[str, list, tuple, MessageChain, MessageComponent, dict]) -> list:
        if isinstance(components, str):
            return [Text(components)]
        if isinstance(components, (list, tuple)):
            return list(components)
        return [components]

    @classmethod
    def _extract_files_from_forward_components(cls, components: list) -> tuple[list, list]:
        """Milky OutgoingForwardedMessage 不支持 file 消息段：将 Node 内嵌的 File 拆出单独上传，节点内保留文本占位。"""
        cleaned = []
        extracted_files = []
        for comp in components:
            if isinstance(comp, Node):
                content = comp.content if isinstance(comp.content, list) else [comp.content]
                new_content, nested_files = cls._extract_files_from_forward_components(content)
                extracted_files.extend(nested_files)
                cleaned.append(Node(user_id=comp.user_id, nickname=comp.nickname, content=new_content))
            elif isinstance(comp, dict) and comp.get("type") == "node":
                data = dict(comp.get("data", {}))
                content = data.get("content", [])
                if not isinstance(content, list):
                    content = [content]
                new_content, nested_files = cls._extract_files_from_forward_components(content)
                extracted_files.extend(nested_files)
                data["content"] = new_content
                cleaned.append({"type": "node", "data": data})
            elif cls._is_file_component(comp):
                _, fname = cls._extract_file_info(comp)
                extracted_files.append(comp)
                cleaned.append(Text(f"[文件: {fname}]"))
            else:
                cleaned.append(comp)
        return cleaned, extracted_files

    @staticmethod
    def onebot_to_milky_segments(onebot_segments: list) -> list:
        milky_segs = []
        for seg in onebot_segments:
            if isinstance(seg, str):
                milky_segs.append({"type": "text", "data": {"text": seg}})
                continue
            if isinstance(seg, dict):
                stype = seg.get("type", "text")
                sdata = seg.get("data", {})
            elif hasattr(seg, "comp_type"):
                stype = seg.comp_type
                sdata = {}
                for k, v in seg:
                    if k not in ["comp_type"]:
                        sdata[k] = v
            else:
                stype = "text"
                sdata = {"text": str(seg)}

            if stype == "text":
                milky_segs.append({"type": "text", "data": {"text": str(sdata.get("text", ""))}})
            elif stype == "node":
                content = sdata.get("content", [])
                if not isinstance(content, list):
                    content = [content]
                node = {"user_id": MilkyAdapter._to_int_id(sdata.get("user_id"), 0),
                        "sender_name": str(sdata.get("nickname") or sdata.get("sender_name") or "bot"),
                        "segments": MilkyAdapter.onebot_to_milky_segments(content)}
                if milky_segs and milky_segs[-1]["type"] == "forward":
                    milky_segs[-1]["data"]["messages"].append(node)
                else:
                    milky_segs.append({"type": "forward", "data": {"messages": [node]}})
            elif stype in ["mention", "at"]:
                qq = str(sdata.get("qq", sdata.get("user_id", ""))).strip()
                if qq in ("all", "0"):
                    milky_segs.append({"type": "mention_all", "data": {}})
                elif qq:
                    uid = MilkyAdapter._to_int_id(qq, 0)
                    if uid:
                        milky_segs.append({"type": "mention", "data": {"user_id": uid}})
            elif stype == "face":
                face_id = sdata.get("face_id", sdata.get("id", 0))
                milky_segs.append({"type": "face", "data": {"face_id": str(face_id)}})
            elif stype in ["image", "mface", "video"]:
                uri = MilkyAdapter._media_uri(sdata.get("uri") or sdata.get("url") or sdata.get("file"))
                if not uri and stype == "mface":
                    fallback_summary = str(sdata.get("summary") or "").strip()
                    if fallback_summary:
                        milky_segs.append({"type": "text", "data": {"text": fallback_summary}})
                    continue
                if stype == "video":
                    seg_data = {"uri": uri}
                    if sdata.get("thumb_uri"):
                        seg_data["thumb_uri"] = MilkyAdapter._media_uri(sdata["thumb_uri"])
                    milky_segs.append({"type": "video", "data": seg_data})
                else:
                    seg_data = {"uri": uri}
                    sub_type = "sticker" if stype == "mface" else sdata.get("sub_type")
                    if sub_type in ("normal", "sticker"):
                        seg_data["sub_type"] = sub_type
                    if sdata.get("summary"):
                        seg_data["summary"] = str(sdata["summary"])
                    milky_segs.append({"type": "image", "data": seg_data})
            elif stype == "record":
                uri = MilkyAdapter._media_uri(sdata.get("uri") or sdata.get("url") or sdata.get("file"))
                milky_segs.append({"type": "record", "data": {"uri": uri}})
            elif stype == "reply":
                seq = sdata.get("message_seq", sdata.get("id", 0))
                milky_segs.append({"type": "reply", "data": {"message_seq": int(seq)}})
            elif stype in ("json", "light_app"):
                payload = sdata.get("json_payload")
                if payload is None:
                    payload = sdata.get("data", "")
                if not isinstance(payload, str):
                    payload = json.dumps(payload, ensure_ascii=False)
                milky_segs.append({"type": "light_app", "data": {"json_payload": payload}})
            elif stype == "file":
                # Milky 1.3 OutgoingSegment 不支持 file 段，文件必须通过 upload_group_file / upload_private_file 上传
                fname = str(sdata.get("file_name") or sdata.get("name") or "").strip() or MilkyAdapter._file_name_from_ref(
                    str(sdata.get("file_uri") or sdata.get("file") or sdata.get("url") or "")
                )
                milky_segs.append({"type": "text", "data": {"text": f"[文件: {fname}]"}})
            else:
                milky_segs.append({"type": stype, "data": sdata})
        return milky_segs

    @staticmethod
    def milky_to_onebot_segments(milky_segments: list) -> list:
        ob_segs = []
        for seg in milky_segments:
            stype = seg.get("type", "text")
            sdata = seg.get("data", {})
            if not isinstance(sdata, dict):
                sdata = {}
            if stype == "text":
                ob_segs.append({"type": "text", "data": {"text": str(sdata.get("text") or "")}})
            elif stype == "mention":
                at_data = {"qq": str(sdata.get("user_id", ""))}
                if sdata.get("name"):
                    at_data["name"] = str(sdata["name"])
                ob_segs.append({"type": "at", "data": at_data})
            elif stype == "mention_all":
                ob_segs.append({"type": "at", "data": {"qq": "all"}})
            elif stype == "face":
                ob_segs.append({"type": "face", "data": {"id": str(sdata.get("face_id", ""))}})
            elif stype == "image":
                uri = str(sdata.get("temp_url") or sdata.get("url") or sdata.get("uri") or "")
                ob_segs.append({
                    "type": "image",
                    "data": {
                        "file": uri,
                        "url": uri,
                        "summary": str(sdata.get("summary") or ""),
                        "sub_type": str(sdata.get("sub_type") or "normal")
                    }
                })
            elif stype == "record":
                uri = str(sdata.get("temp_url") or sdata.get("url") or sdata.get("uri") or "")
                ob_segs.append({"type": "record", "data": {"file": uri, "url": uri}})
            elif stype == "video":
                uri = str(sdata.get("temp_url") or sdata.get("url") or sdata.get("uri") or "")
                ob_segs.append({"type": "video", "data": {"file": uri, "url": uri}})
            elif stype == "reply":
                ob_segs.append({"type": "reply", "data": {"id": MilkyAdapter._to_int_id(sdata.get("message_seq"), 0)}})
            elif stype == "file":
                file_id = str(sdata.get("file_id") or "")
                file_data = {
                    "file": file_id,
                    "name": str(sdata.get("file_name") or ""),
                    "file_id": file_id,
                    "file_size": sdata.get("file_size", 0),
                }
                if sdata.get("file_hash"):
                    file_data["file_hash"] = str(sdata["file_hash"])
                ob_segs.append({"type": "file", "data": file_data})
            elif stype == "forward":
                ob_segs.append({
                    "type": "forward",
                    "data": {"id": str(sdata.get("forward_id") or sdata.get("id") or "")}
                })
            elif stype == "market_face":
                emoji_id = str(sdata.get("emoji_id") or sdata.get("face_id") or "")
                pkg_raw = sdata.get("emoji_package_id")
                if pkg_raw is None:
                    pkg_raw = sdata.get("package_id", "")
                url = str(sdata.get("url") or sdata.get("temp_url") or "")
                if not url and len(emoji_id) >= 2:
                    url = f"https://gxh.vip.qq.com/club/item/parcel/item/{emoji_id[:2]}/{emoji_id}/raw300.gif"
                ob_segs.append({
                    "type": "mface",
                    "data": {
                        "summary": str(sdata.get("summary") or sdata.get("face_name") or ""),
                        "url": url,
                        "emoji_id": emoji_id,
                        "emoji_package_id": str(pkg_raw),
                        "key": str(sdata.get("key") or ""),
                    }
                })
            elif stype == "light_app":
                payload = sdata.get("json_payload")
                if payload is None:
                    payload = sdata.get("data", "")
                if not isinstance(payload, str):
                    payload = json.dumps(payload, ensure_ascii=False)
                ob_segs.append({"type": "json", "data": {"data": payload}})
            elif stype == "xml":
                payload = sdata.get("xml_payload")
                if payload is None:
                    payload = sdata.get("data", "")
                ob_segs.append({"type": "xml", "data": {"data": str(payload)}})
            else:
                ob_segs.append({"type": stype, "data": sdata})
        return ob_segs

    async def _resolve_media_segments(self, segments, refresh=False):
        resolved = []
        for segment in segments:
            segment = {**segment, "data": dict(segment.get("data", {}))}
            media = segment["data"]
            if segment.get("type") in ("image", "record", "video") and media.get("resource_id") and (refresh or not media.get("temp_url")):
                result = await self._call_api("get_resource_temp_url", {"resource_id": media["resource_id"]})
                if result.get("status") == "ok":
                    media["temp_url"] = (result.get("data") or {}).get("url") or media.get("temp_url", "")
            resolved.append(segment)
        return resolved

    def _remember_message(self, sequence, scene, peer_id):
        contexts = self._message_context.setdefault(int(sequence), set())
        contexts.add((scene, int(peer_id)))
        if len(self._message_context) > 4096:
            self._message_context.pop(next(iter(self._message_context)))

    def _cache_message(self, message):
        scene, peer, seq = message["message_scene"], int(message["peer_id"]), int(message["message_seq"])
        self._remember_message(seq, scene, peer)
        self._message_db.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?)",
            (self.id, scene, peer, seq, json.dumps(message, ensure_ascii=False), time.time()))
        self._cache_write_count = getattr(self, "_cache_write_count", 0) + 1
        if self._cache_write_count >= 200:
            self._cache_write_count = 0
            self._message_db.execute(
                "DELETE FROM messages WHERE rowid IN (SELECT rowid FROM messages ORDER BY saved DESC LIMIT -1 OFFSET 10000)"
            )
        self._message_db.commit()

    def trim_memory(self) -> None:
        """定期裁剪 Milky 适配器内存缓存与 SQLite 页缓存。"""
        info_cache = getattr(self, "_info_ttl_cache", None)
        if info_cache is not None and hasattr(info_cache, "_entries"):
            now = time.monotonic()
            expired = [k for k, (exp, _) in list(info_cache._entries.items()) if exp <= now]
            for k in expired:
                info_cache._entries.pop(k, None)
        try:
            self._message_db.execute("PRAGMA shrink_memory")
        except Exception:
            pass

    def _cached_message(self, scene, peer, seq):
        row = self._message_db.execute("SELECT body FROM messages WHERE account=? AND scene=? AND peer=? AND seq=?",
            (self.id, scene, int(peer), int(seq))).fetchone()
        return json.loads(row[0]) if row else None

    def _find_quoted_original(self, scene, peer, quoted):
        # Yogurt private replies can expose seq=0 and flatten images to their summary.
        # Match only exact sender, timestamp and preview, and reject ambiguity.
        if not quoted.get("segments") or any(s.get("type") != "text" for s in quoted["segments"]):
            return None
        preview = "".join(s.get("data", {}).get("text", "") for s in quoted["segments"])
        matches = []
        rows = self._message_db.execute(
            "SELECT body FROM messages WHERE account=? AND scene=? AND peer=? ORDER BY saved DESC LIMIT 500",
            (self.id, scene, int(peer)))
        for (body,) in rows:
            message = json.loads(body)
            if (int(message.get("message_seq", 0)) <= 0 or
                    message.get("sender_id") != quoted.get("sender_id") or
                    message.get("time") != quoted.get("time")):
                continue
            segments = message.get("segments", [])
            if not segments or any(s.get("type") not in ("text", "image") for s in segments):
                continue
            summary = "".join(s.get("data", {}).get("text", "") if s.get("type") == "text"
                              else s.get("data", {}).get("summary") or "[图片]" for s in segments)
            if summary == preview:
                matches.append(message)
        return matches[0] if len(matches) == 1 else None

    def _cache_sent(self, scene, peer, result, segments):
        self._cache_message({"message_scene": scene, "peer_id": int(peer),
            "message_seq": result["message_seq"], "sender_id": self.id,
            "time": result.get("time", int(time.time())), "segments": segments})

    @staticmethod
    def _to_int_id(value: Any, default: int = 0) -> int:
        if value in (None, ""):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @classmethod
    def _build_nudge_event_dict(cls, event_type: str, event_data: dict, event_time: int, self_id: int) -> dict:
        """将 Milky 1.3 的 group_nudge / friend_nudge 准确转换为 OneBot v11 PokeNotifyEvent 字典。

        - group_nudge: sender_id 为发起者，receiver_id 为被戳者（严禁缺失时回退为 self_id）
        - friend_nudge: 依据 is_self_send / is_self_receive 结合 self_id 与好友 user_id 判定发起者与被戳者
        - 映射 display_action / display_suffix / display_action_img_url 到兼容 NapCat 的 raw_info 及原生字段
        """
        if event_type == "friend_nudge":
            peer_id = cls._to_int_id(event_data.get("user_id"), 0)
            if "is_self_send" in event_data or "is_self_receive" in event_data:
                sender_id = self_id if bool(event_data.get("is_self_send")) else peer_id
                target_id = self_id if bool(event_data.get("is_self_receive")) else peer_id
            else:
                raw_sender = event_data.get("sender_id")
                sender_id = cls._to_int_id(raw_sender, peer_id) if raw_sender is not None else peer_id
                raw_receiver = event_data.get("receiver_id")
                if raw_receiver is None:
                    raw_receiver = event_data.get("target_id")
                target_id = cls._to_int_id(raw_receiver, 0)
            group_id = None
        else:
            raw_sender = event_data.get("sender_id")
            if raw_sender is None:
                raw_sender = event_data.get("user_id")
            sender_id = cls._to_int_id(raw_sender, 0)
            raw_receiver = event_data.get("receiver_id")
            if raw_receiver is None:
                raw_receiver = event_data.get("target_id")
            target_id = cls._to_int_id(raw_receiver, 0)
            raw_gid = event_data.get("group_id")
            group_id = cls._to_int_id(raw_gid, 0) if raw_gid is not None else None

        display_action = str(event_data.get("display_action") or "").strip() or "戳了戳"
        display_suffix = str(event_data.get("display_suffix") or "")
        display_action_img_url = str(event_data.get("display_action_img_url") or "")
        raw_info = [
            {"type": "qq", "uid": str(sender_id)},
            {"type": "img", "src": display_action_img_url},
            {"type": "nor", "txt": display_action},
            {"type": "qq", "uid": str(target_id)},
            {"type": "nor", "txt": display_suffix},
        ]
        return {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "self_id": int(self_id),
            "sender_id": int(sender_id),
            "user_id": int(sender_id),
            "target_id": int(target_id),
            "group_id": group_id,
            "raw_info": raw_info,
            "display_action": display_action,
            "display_suffix": display_suffix,
            "display_action_img_url": display_action_img_url,
            "time": event_time,
            "adapter_source": "milky",
        }

    async def _dispatch_milky_event(self, data: dict):
        event_type = data.get("event_type", "")
        event_data = data.get("data", {})
        event_time = data.get("time", int(time.time()))
        raw_self_id = data.get("self_id")
        if raw_self_id not in (None, "", 0, "0"):
            try:
                self.id = int(raw_self_id)
            except (TypeError, ValueError):
                pass
        self_id = self.id

        ob_event_dict = None

        if event_type == "message_receive":
            event_data = {**event_data, "segments": [
                {**segment, "data": dict(segment.get("data", {}))}
                for segment in event_data.get("segments", [])]}
            self.id = int(data.get("self_id", self.id))
            scene = event_data.get("message_scene", "group" if "group_id" in event_data else "friend")
            peer = int(event_data.get("peer_id", event_data.get("group_id", event_data.get("sender_id", 0))))
            self._cache_message({**event_data, "message_scene": scene, "peer_id": peer})
            for segment in event_data.get("segments", []):
                if segment.get("type") == "reply":
                    quoted = segment.get("data", {})
                    if quoted.get("segments"):
                        native_seq = self._to_int_id(quoted.get("message_seq"), 0)
                        quoted["message_seq"] = native_seq
                        original = self._find_quoted_original(scene, peer, quoted) if native_seq == 0 else None
                        if native_seq == 0:
                            identity = json.dumps([self.id, scene, peer, quoted], sort_keys=True, ensure_ascii=False)
                            quoted["message_seq"] = -int(hashlib.sha256(identity.encode()).hexdigest()[:15], 16) - 1
                        # Reply payloads may contain only an abbreviated image/text preview.
                        # Keep the full original if it has already been received or fetched.
                        if self._cached_message(scene, peer, quoted["message_seq"]) is None:
                            self._cache_message({"message_scene": scene, "peer_id": peer,
                                "message_seq": quoted["message_seq"], "sender_id": quoted.get("sender_id", 0),
                                "native_message_seq": original["message_seq"] if original else native_seq,
                                "time": quoted.get("time", event_time),
                                "segments": original["segments"] if original else quoted["segments"],
                                "sender": {"user_id": quoted.get("sender_id", 0), "nickname": quoted.get("sender_name") or ""}})
            sender_info = event_data.get("group_member") or event_data.get("friend") or event_data.get("sender", {})
            self._seed_info_cache_from_event(event_data)
            milky_segments = await self._resolve_media_segments(event_data.get("segments", []))
            ob_message = self.milky_to_onebot_segments(milky_segments)

            # Let the existing OneBot event parse the structured message. A CQ
            # placeholder without id previously lost Reply.id in event.get().
            raw_msg = ""

            user_id = int(event_data.get("sender_id", sender_info.get("user_id", 0)))
            message_seq = int(event_data.get("message_seq", 0))

            sender_dict = {
                "user_id": user_id,
                "nickname": sender_info.get("nickname", ""),
                "card": sender_info.get("card", ""),
                "role": sender_info.get("role", "member"),
                "title": sender_info.get("title", ""),
            }

            if scene == "group":
                group_id = int(event_data.get("peer_id", event_data.get("group_id", 0)))
                ob_event_dict = {
                    "post_type": "message",
                    "message_type": "group",
                    "sub_type": "normal",
                    "message_id": message_seq,
                    "group_id": group_id,
                    "user_id": user_id,
                    "message": ob_message,
                    "raw_message": raw_msg,
                    "font": 0,
                    "sender": sender_dict,
                    "time": event_time,
                    "adapter_source": "milky",
                }
            else:
                ob_event_dict = {
                    "post_type": "message",
                    "message_type": "private",
                    "sub_type": "group" if scene == "temp" else "friend",
                    "message_id": message_seq,
                    "user_id": user_id,
                    "message": ob_message,
                    "raw_message": raw_msg,
                    "font": 0,
                    "sender": sender_dict,
                    "time": event_time,
                    "adapter_source": "milky",
                }

        elif event_type == "message_recall":
            recall_scene = event_data.get("message_scene", "group" if "group_id" in event_data else "friend")
            peer_id = self._to_int_id(event_data.get("peer_id") if event_data.get("peer_id") is not None else event_data.get("group_id"), 0)
            msg_seq = self._to_int_id(event_data.get("message_seq"), 0)
            if recall_scene == "group":
                ob_event_dict = {
                    "post_type": "notice",
                    "notice_type": "group_recall",
                    "group_id": peer_id,
                    "user_id": self._to_int_id(event_data.get("sender_id") if event_data.get("sender_id") is not None else event_data.get("author_id"), 0),
                    "operator_id": self._to_int_id(event_data.get("operator_id"), 0),
                    "message_id": msg_seq,
                    "time": event_time,
                    "adapter_source": "milky",
                }
            else:
                ob_event_dict = {
                    "post_type": "notice",
                    "notice_type": "friend_recall",
                    "user_id": self._to_int_id(event_data.get("sender_id") if event_data.get("sender_id") is not None else peer_id, 0),
                    "message_id": msg_seq,
                    "time": event_time,
                    "adapter_source": "milky",
                }

        elif event_type == "group_message_recall":
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "group_recall",
                "group_id": int(event_data.get("group_id", 0)),
                "user_id": int(event_data.get("author_id", 0)),
                "operator_id": int(event_data.get("operator_id", 0)),
                "message_id": int(event_data.get("message_seq", 0)),
                "time": event_time,
                "adapter_source": "milky",
            }

        elif event_type == "friend_message_recall":
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "user_id": int(event_data.get("user_id", 0)),
                "message_id": int(event_data.get("message_seq", 0)),
                "time": event_time,
                "adapter_source": "milky",
            }

        elif event_type in ["group_nudge", "friend_nudge"]:
            ob_event_dict = self._build_nudge_event_dict(event_type, event_data, event_time, self_id)

        elif event_type == "group_file_upload":
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "group_upload",
                "group_id": self._to_int_id(event_data.get("group_id"), 0),
                "user_id": self._to_int_id(event_data.get("user_id"), 0),
                "file": {
                    "id": str(event_data.get("file_id") or ""),
                    "name": str(event_data.get("file_name") or ""),
                    "size": self._to_int_id(event_data.get("file_size"), 0),
                    "busid": 0,
                },
                "time": event_time,
                "adapter_source": "milky",
            }

        elif event_type == "group_member_increase":
            invitor_id = self._to_int_id(event_data.get("invitor_id"), 0)
            operator_id = self._to_int_id(event_data.get("operator_id"), 0)
            is_invite = bool(invitor_id and not operator_id)
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "group_increase",
                "sub_type": "invite" if is_invite else "approve",
                "group_id": self._to_int_id(event_data.get("group_id"), 0),
                "user_id": self._to_int_id(event_data.get("user_id"), 0),
                "operator_id": invitor_id if is_invite else operator_id,
                "time": event_time,
                "adapter_source": "milky",
            }

        elif event_type == "group_member_decrease":
            dec_uid = self._to_int_id(event_data.get("user_id"), 0)
            dec_op = self._to_int_id(event_data.get("operator_id"), 0)
            if dec_op and dec_op != dec_uid:
                dec_sub = "kick_me" if dec_uid == self_id else "kick"
            else:
                dec_sub = "leave"
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "group_decrease",
                "sub_type": dec_sub,
                "group_id": self._to_int_id(event_data.get("group_id"), 0),
                "user_id": dec_uid,
                "operator_id": dec_op,
                "time": event_time,
                "adapter_source": "milky",
            }

        elif event_type in ("group_admin_change", "group_mute", "group_member_mute", "group_whole_mute"):
            is_admin = event_type == "group_admin_change"
            is_whole = event_type == "group_whole_mute"
            duration = self._to_int_id(event_data.get("duration"), 0)
            muted = bool(event_data.get("is_mute")) if is_whole else (bool(event_data.get("is_mute")) if "is_mute" in event_data else duration > 0)
            if is_whole:
                duration = -1 if muted else 0
            ob_event_dict = {
                "post_type": "notice",
                "notice_type": "group_admin" if is_admin else "group_ban",
                "sub_type": ("set" if event_data.get("is_set") else "unset") if is_admin else ("ban" if muted else "lift_ban"),
                "group_id": self._to_int_id(event_data.get("group_id"), 0),
                "user_id": 0 if is_whole else self._to_int_id(event_data.get("user_id"), 0),
                "operator_id": self._to_int_id(event_data.get("operator_id"), 0),
                "duration": duration,
                "time": event_time,
                "adapter_source": "milky",
            }
        elif event_type in ("friend_request", "group_join_request", "group_invited_join_request", "group_invitation"):
            flag = uuid.uuid4().hex
            self._request_context[flag] = (event_type, dict(event_data))
            if len(self._request_context) > 1024:
                self._request_context.pop(next(iter(self._request_context)))
            req_uid = (
                self._to_int_id(event_data.get("target_user_id"), 0) or self._to_int_id(event_data.get("initiator_id"), 0)
                if event_type == "group_invited_join_request"
                else self._to_int_id(event_data.get("initiator_id"), 0)
            )
            ob_event_dict = {"post_type": "request", "request_type": "friend" if event_type == "friend_request" else "group",
                             "user_id": req_uid, "flag": flag,
                             "comment": event_data.get("comment", ""), "time": event_time, "adapter_source": "milky"}
            if event_type != "friend_request":
                ob_event_dict.update(group_id=self._to_int_id(event_data.get("group_id"), 0),
                                     sub_type="invite" if event_type == "group_invitation" else "add")

        if not ob_event_dict:
            self.logger.debug(f"Milky 未处理事件类型: {event_type}")
            return
        if 'self_id' not in ob_event_dict:
            ob_event_dict['self_id'] = int(data.get("self_id", self.id))

        if event_type == "message_receive":
            self._remember_message(ob_event_dict["message_id"],
                                   "group" if ob_event_dict["message_type"] == "group" else "friend",
                                   ob_event_dict.get("group_id", event_data.get("peer_id", ob_event_dict["user_id"])))
            for segment in milky_segments:
                if segment.get("type") == "reply":
                    self._remember_message(segment["data"]["message_seq"], scene,
                                           event_data.get("peer_id", ob_event_dict.get("group_id", user_id)))


        event_obj = EventFactory.create_event(ob_event_dict)
        if not event_obj:
            self.logger.warning(f"无法解析事件类型: {ob_event_dict}")
            return

        if is_self_message_event(event_obj, bot_id=getattr(self, "id", None)):
            self.logger.debug(f"收到 Bot 自身发送的消息事件，已作废并跳过广播: {type(event_obj).__name__}")
            return

        if self.config and hasattr(self.config, "common_config"):
            cfg = self.config.common_config
            basic = cfg.basic_config
            if hasattr(event_obj, "group_id") and event_obj.group_id is not None:
                grp_logic = basic.get("group_handle_logic", "blacklist")
                censor_grp = convert_list_to_type(cfg.censor_group.get(grp_logic, []))
                if grp_logic == "blacklist" and event_obj.group_id in censor_grp:
                    self.logger.info(f"群 {event_obj.group_id} 在黑名单中，跳过处理。")
                    return
                elif grp_logic == "whitelist" and event_obj.group_id not in censor_grp:
                    self.logger.info(f"群 {event_obj.group_id} 不在白名单中，跳过处理。")
                    return

            if hasattr(event_obj, "user_id") and event_obj.user_id is not None:
                usr_logic = basic.get("user_handle_logic", "blacklist")
                censor_usr = convert_list_to_type(cfg.censor_user.get(usr_logic, []))
                if usr_logic == "blacklist" and event_obj.user_id in censor_usr:
                    self.logger.info(f"用户 {event_obj.user_id} 在黑名单中，跳过处理。")
                    return
                elif usr_logic == "whitelist" and event_obj.user_id not in censor_usr:
                    self.logger.info(f"用户 {event_obj.user_id} 不在白名单中，跳过处理。")
                    return

        asyncio.create_task(self.event_bus.emit(event_obj))

    def _is_duplicate_dual_event(self, data: dict) -> bool:
        """当 WS 事件流与 Webhook 同时开启时，对相同 message_seq 的重复推送进行短窗口去重。"""
        if not (self._event_ws_enabled and self.webhook_enable):
            return False
        event_type = data.get("event_type", "")
        if event_type not in ("message_receive", "message_recall", "group_message_recall", "friend_message_recall"):
            return False
        event_data = data.get("data") if isinstance(data.get("data"), dict) else {}
        seq = self._to_int_id(event_data.get("message_seq"), 0)
        if seq <= 0:
            return False
        scene = event_data.get("message_scene", "group" if "group_id" in event_data else "friend")
        peer = self._to_int_id(
            event_data.get("peer_id")
            if event_data.get("peer_id") is not None
            else event_data.get("group_id", event_data.get("sender_id", event_data.get("user_id"))),
            0,
        )
        key = (event_type, self._to_int_id(data.get("self_id"), self.id), str(scene), peer, seq)
        now = time.monotonic()
        if len(self._recent_dual_events) > 512:
            self._recent_dual_events = {k: ts for k, ts in self._recent_dual_events.items() if now - ts < 5.0}
        prev = self._recent_dual_events.get(key)
        if prev is not None and (now - prev) < 5.0:
            return True
        self._recent_dual_events[key] = now
        return False

    async def _receive(self):
        try:
            async for raw in self.websocket:
                self._last_event_at = time.time()
                await self._message_queue.put(raw)
        except websockets.exceptions.ConnectionClosed as e:
            self.logger.warning(f"Milky Event WebSocket 连接关闭: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.error(f"Milky Event WS 接收异常: {e}", exc_info=True)

    async def _process_messages(self):
        try:
            while self._running:
                try:
                    raw = await self._message_queue.get()
                    try:
                        data = raw if isinstance(raw, dict) else json.loads(raw)
                        if isinstance(data, dict):
                            if self._is_duplicate_dual_event(data):
                                continue
                            await self._dispatch_milky_event(data)
                    finally:
                        self._message_queue.task_done()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    self.logger.error(f"处理 Milky 事件发生异常: {e}", exc_info=True)
        except asyncio.CancelledError:
            pass
        finally:
            self._processing_task = None

    async def _webhook_get_handler(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "protocol": "milky", "mode": "webhook_server"})

    async def _webhook_post_handler(self, request: web.Request) -> web.Response:
        """Milky 1.3 Webhook HTTP 事件接收处理器（支持 Authorization: Bearer / ?access_token= 鉴权）。"""
        ok, status_code, reason = verify_token_auth(self.access_token, request.headers, request.query)
        if not ok:
            self.logger.warning(f"Milky Webhook 鉴权失败 ({request.remote} {request.path}): {reason}")
            return web.json_response({"status": "failed", "message": reason}, status=status_code)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"status": "failed", "message": "Invalid JSON body"}, status=400)

        if not isinstance(data, dict):
            return web.json_response({"status": "failed", "message": "Event payload must be a JSON object"}, status=400)

        if self._processing_task is not None and not self._processing_task.done():
            await self._message_queue.put(data)
        else:
            if not self._is_duplicate_dual_event(data):
                asyncio.create_task(self._dispatch_milky_event(data))
        return web.json_response({"status": "ok"}, status=200)

    async def _start_webhook_server(self) -> None:
        self._webhook_error = ""
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("GET", "/{tail:.*}", self._webhook_get_handler)
        app.router.add_route("POST", "/{tail:.*}", self._webhook_post_handler)
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(runner, self.webhook_host, self.webhook_port)
            await site.start()
            server = getattr(site, "_server", None)
            sockets = getattr(server, "sockets", None) if server is not None else None
            bound_port = int(sockets[0].getsockname()[1]) if sockets else self.webhook_port
            self._webhook_runner = runner
            self._webhook_bound_port = bound_port
            self.logger.info(
                f"🚀 Milky Webhook 服务端已启动，监听 http://{self.webhook_host}:{bound_port}/"
            )
        except Exception as e:
            self._webhook_error = f"{type(e).__name__}: {e}"
            self.logger.error(
                f"❌ Milky Webhook 服务端启动失败 ({self.webhook_host}:{self.webhook_port}): {e}"
            )
            try:
                await runner.cleanup()
            except Exception:
                pass

    async def _stop_webhook_server(self) -> None:
        runner = self._webhook_runner
        self._webhook_runner = None
        self._webhook_bound_port = None
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass

    async def _probe_login_info(self) -> None:
        if not (self.api_enable and self.api_url):
            return
        try:
            info = await self._call_api("get_login_info")
            if info.get("status") == "ok" and isinstance(info.get("data"), dict):
                self.id = int(info["data"].get("uin", self.id))
                self._login_nickname = str(info["data"].get("nickname") or self._login_nickname or "")
                if not self._event_ws_enabled and self._connected_at is None:
                    self._connected_at = time.time()
                self.logger.info(f"Milky 连接成功，当前登录 UIN: {self.id}, 昵称: {self._login_nickname}")
                meta_event = LifecycleMetaEvent(
                    time=int(time.time()),
                    self_id=self.id,
                    post_type="meta_event",
                    meta_event_type="lifecycle",
                    sub_type="connect"
                )
                asyncio.create_task(self.event_bus.emit(meta_event))
            try:
                imp = await self._call_api("get_impl_info")
                if isinstance(imp, dict) and imp.get("status") == "ok" and isinstance(imp.get("data"), dict):
                    d = imp["data"]
                    self._impl_info = {
                        "impl_name": str(d.get("impl_name") or d.get("name") or ""),
                        "impl_version": str(d.get("impl_version") or d.get("version") or ""),
                        "qq_protocol_version": str(d.get("qq_protocol_version") or d.get("milky_version") or ""),
                    }
            except Exception:
                pass
        except Exception as e:
            self.logger.warning(f"获取 Milky 登录信息失败: {e}")

    async def _connect(self):
        if not self._event_ws_enabled or not self.event_ws_url:
            self.websocket = None
            return
        try:
            conn_kwargs = build_ws_connect_kwargs(
                websockets.connect,
                access_token=self.access_token,
                disable_proxy=True,
            )
            self.websocket = await websockets.connect(
                self.event_ws_url,
                **conn_kwargs
            )
            self._connected_at = time.time()
            self.logger.info_msg("Milky Event WebSocket 连接已建立")
        except Exception as e:
            self.websocket = None
            self._connected_at = None
            self.logger.error(f"Milky Event WebSocket 连接错误: {e}")

    async def _wait_or_stop(self, seconds: float) -> None:
        if self._stop_event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _connect_and_run(self):
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._stop_event = asyncio.Event()

        if not (self._event_ws_enabled or self.webhook_enable or self.api_enable):
            self.logger.info("Milky 未启用任何通信通道（client / webhook_server），跳过连接（离线模式）。")
            self._running = False
            return

        if self._event_ws_enabled or self.webhook_enable:
            self._processing_task = asyncio.create_task(self._process_messages())

        try:
            if self.webhook_enable:
                await self._start_webhook_server()

            if self._event_ws_enabled:
                while self._running and not self._stop_event.is_set():
                    await self._run_connection()
                    if self._running and not self._stop_event.is_set():
                        await self._wait_or_stop(5)
            else:
                if self.api_enable:
                    await self._probe_login_info()
                await self._stop_event.wait()
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False
            if self._stop_event is not None:
                self._stop_event.set()
            await self._stop_webhook_server()
            if self._processing_task and not self._processing_task.done():
                self._processing_task.cancel()
                await asyncio.gather(self._processing_task, return_exceptions=True)
            self._processing_task = None
            if self.websocket:
                try:
                    await self.websocket.close()
                except Exception:
                    pass
                self.websocket = None
            self._connected_at = None

    async def _run_connection(self):
        await self._probe_login_info()

        await self._connect()
        if self.websocket:
            self.receive_task = asyncio.create_task(self._receive())
            created_local_processor = False
            if self._processing_task is None or self._processing_task.done():
                self._processing_task = asyncio.create_task(self._process_messages())
                created_local_processor = True
            try:
                await self.receive_task
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"Milky 接收任务退出: {e}")
            finally:
                self.receive_task = None
                if created_local_processor and self._processing_task and not self._processing_task.done():
                    self._processing_task.cancel()
                    await asyncio.gather(self._processing_task, return_exceptions=True)
                    self._processing_task = None
                if self.websocket:
                    try:
                        await self.websocket.close()
                    except Exception:
                        pass
                self.websocket = None
                self._connected_at = None

    async def send(self, event: EventBase, components: Union[str, list], Quote: bool = False):
        components = self._normalize_components(components)

        if Quote and getattr(event, "message_id", None) not in (None, 0, "0", 114514, "114514"):
            components = [Reply(id=str(event.message_id)), *components]

        if hasattr(event, "group_id") and event.group_id:
            return await self.send_group_message(event.group_id, components)
        elif hasattr(event, "user_id") and event.user_id:
            return await self.send_friend_message(event.user_id, components)
        else:
            self.logger.error(f"无法推断目标发送目标: {event}")

    async def send_group_message(self, group_id: int, components: Union[str, list]):
        components = self._normalize_components(components)

        if components and isinstance(components[0], Node):
            return await self.send_group_forward_msg(group_id, components)

        file_items = [c for c in components if self._is_file_component(c)]
        if file_items:
            other_items = [c for c in components if not self._is_file_component(c)]
            non_reply_others = [
                c for c in other_items
                if not isinstance(c, Reply) and not (isinstance(c, dict) and c.get("type") == "reply")
            ]
            res = None
            if non_reply_others:
                res = await self.send_group_message(group_id, other_items)
            for item in file_items:
                file_ref, file_name = self._extract_file_info(item)
                res = await self.upload_group_file(group_id, file_ref, name=file_name)
            return res

        milky_segs = self.onebot_to_milky_segments(components)
        self._restore_native_reply_ids(milky_segs, "group", group_id)
        params = {
            "group_id": int(group_id),
            "message": milky_segs
        }
        res = await self._call_api("send_group_message", params)
        if res.get("status") == "ok" and "data" in res:
            sequence = res["data"].get("message_seq", 0)
            self._remember_message(sequence, "group", group_id)
            self._cache_sent("group", group_id, res["data"], milky_segs)
            res["data"] = {**res["data"], "message_id": sequence}
        return res

    async def send_friend_message(self, user_id: int, components: Union[str, list]):
        components = self._normalize_components(components)

        if components and isinstance(components[0], Node):
            return await self.send_private_forward_msg(user_id, components)

        file_items = [c for c in components if self._is_file_component(c)]
        if file_items:
            other_items = [c for c in components if not self._is_file_component(c)]
            non_reply_others = [
                c for c in other_items
                if not isinstance(c, Reply) and not (isinstance(c, dict) and c.get("type") == "reply")
            ]
            res = None
            if non_reply_others:
                res = await self.send_friend_message(user_id, other_items)
            for item in file_items:
                file_ref, file_name = self._extract_file_info(item)
                res = await self.upload_private_file(user_id, file_ref, name=file_name)
            return res

        milky_segs = self.onebot_to_milky_segments(components)
        self._restore_native_reply_ids(milky_segs, "friend", user_id)
        params = {
            "user_id": int(user_id),
            "message": milky_segs
        }
        res = await self._call_api("send_private_message", params)
        if res.get("status") == "ok" and "data" in res:
            sequence = res["data"].get("message_seq", 0)
            self._remember_message(sequence, "friend", user_id)
            self._cache_sent("friend", user_id, res["data"], milky_segs)
            res["data"] = {**res["data"], "message_id": sequence}
        return res

    async def send_to_server(self, event: EventBase, message: Union[MessageChain, dict]):
        if isinstance(message, MessageChain):
            comps = list(message)
        elif isinstance(message, list):
            comps = message
        else:
            comps = [message]

        if hasattr(event, "group_id") and event.group_id:
            return await self.send_group_message(event.group_id, comps)
        elif hasattr(event, "user_id") and event.user_id:
            return await self.send_friend_message(event.user_id, comps)

    def _restore_native_reply_ids(self, segments, scene, peer):
        for segment in segments:
            if segment.get("type") == "reply":
                sequence = int(segment["data"]["message_seq"])
                if sequence < 0:
                    cached = self._cached_message(scene, peer, sequence)
                    if cached is None or "native_message_seq" not in cached:
                        raise ValueError("引用缓存不存在，不能把本地引用ID当作Milky序列号")
                    segment["data"]["message_seq"] = cached["native_message_seq"]

    async def recall(self, message_id: int, group_id: Optional[int] = None, user_id: Optional[int] = None):
        params = {"message_seq": int(message_id)}
        if group_id:
            params["group_id"] = int(group_id)
            return await self._call_api("recall_group_message", params)
        elif user_id:
            params["user_id"] = int(user_id)
            return await self._call_api("recall_private_message", params)
        else:
            contexts = self._message_context.get(int(message_id), set())
            if len(contexts) != 1:
                return {"status": "failed", "retcode": -1, "data": None,
                        "msg": "撤回需要明确 group_id/user_id；消息上下文缺失或序列号冲突"}
            scene, peer = next(iter(contexts))
            return await self.recall(message_id, group_id=peer if scene == "group" else None,
                                     user_id=peer if scene == "friend" else None)

    async def get_login_info(self):
        result = await self._call_api("get_login_info")
        if result.get("status") == "ok" and isinstance(result.get("data"), dict):
            result["data"]["user_id"] = result["data"].get("uin", self.id)
        return result

    def run(self):
        asyncio.run(self._connect_and_run())

    async def get_status(self):
        info = await self.get_login_info()
        is_ok = info.get("status") == "ok"
        return {
            "status": "ok",
            "retcode": 0,
            "data": {
                "online": is_ok,
                "good": is_ok,
                "user_id": self.id
            }
        }

    async def get_friend_list(self):
        res = await self._call_api("get_friend_list")
        if res.get("status") == "ok" and "data" in res:
            friends = res["data"].get("friends", [])
            return {"status": "ok", "retcode": 0, "data": friends}
        return res

    async def get_group_list(self):
        res = await self._call_api("get_group_list")
        if res.get("status") == "ok" and "data" in res:
            groups = res["data"].get("groups", [])
            return {"status": "ok", "retcode": 0, "data": groups}
        return res

    _INFO_CACHE_TTL = 600.0
    _MAX_INFO_CACHE = 1500

    def _get_info_cache(self):
        cache = getattr(self, "_info_ttl_cache", None)
        if cache is None:
            from developTools.adapters.info_cache import AsyncTTLCache
            cache = AsyncTTLCache(default_ttl=self._INFO_CACHE_TTL, max_size=self._MAX_INFO_CACHE)
            self._info_ttl_cache = cache
        return cache

    def _put_info_cache(self, cache_key: tuple, payload: dict) -> None:
        from developTools.adapters.info_cache import clone_api_dict, is_ok_api_response
        if is_ok_api_response(payload):
            self._get_info_cache().set(cache_key, clone_api_dict(payload))

    def _seed_info_cache_from_event(self, event_data: dict) -> None:
        if not isinstance(event_data, dict):
            return
        group_info = event_data.get("group")
        if isinstance(group_info, dict) and group_info.get("group_id") is not None:
            try:
                gid = int(group_info["group_id"])
                self._put_info_cache(("group_info", gid), {"status": "ok", "retcode": 0, "data": dict(group_info)})
            except (TypeError, ValueError):
                pass
        member_info = event_data.get("group_member")
        if isinstance(member_info, dict):
            gid_raw = member_info.get("group_id") or event_data.get("peer_id")
            uid_raw = member_info.get("user_id") or event_data.get("sender_id")
            if gid_raw is not None and uid_raw is not None:
                try:
                    gid, uid = int(gid_raw), int(uid_raw)
                    data = dict(member_info)
                    data.setdefault("group_id", gid)
                    data.setdefault("user_id", uid)
                    self._put_info_cache(("group_member_info", gid, uid), {"status": "ok", "retcode": 0, "data": data})
                except (TypeError, ValueError):
                    pass
        friend_info = event_data.get("friend")
        if isinstance(friend_info, dict):
            uid_raw = friend_info.get("user_id") or event_data.get("sender_id")
            if uid_raw is not None:
                try:
                    uid = int(uid_raw)
                    data = dict(friend_info)
                    data["user_id"] = uid
                    self._put_info_cache(("stranger_info", uid), {"status": "ok", "retcode": 0, "data": data})
                except (TypeError, ValueError):
                    pass

    async def _cached_info_lookup(self, cache_key: tuple, no_cache: bool, fetcher):
        from developTools.adapters.info_cache import clone_api_dict, is_ok_api_response
        return await self._get_info_cache().get_or_fetch(
            cache_key,
            fetcher,
            no_cache=no_cache,
            should_cache=is_ok_api_response,
            clone=clone_api_dict,
        )

    async def get_group_info(self, group_id: int, no_cache: bool = False):
        gid = int(group_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual chat skipped"}

        async def _fetch():
            res = await self._call_api("get_group_info", {"group_id": gid, "no_cache": no_cache})
            if res.get("status") == "ok" and "data" in res and "group" in res["data"]:
                return {"status": "ok", "retcode": 0, "data": res["data"]["group"]}
            return res

        return await self._cached_info_lookup(("group_info", gid), no_cache, _fetch)

    async def get_group_member_list(self, group_id: int):
        gid = int(group_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid):
            return {"status": "failed", "retcode": -1, "data": [], "msg": "virtual chat skipped"}
        res = await self._call_api("get_group_member_list", {"group_id": gid})
        if res.get("status") == "ok" and "data" in res and "members" in res["data"]:
            members = res["data"]["members"]
            if isinstance(members, list):
                for member in members:
                    if isinstance(member, dict) and member.get("user_id") is not None:
                        try:
                            uid = int(member["user_id"])
                            self._put_info_cache(("group_member_info", gid, uid), {"status": "ok", "retcode": 0, "data": dict(member)})
                        except (TypeError, ValueError):
                            pass
            return {"status": "ok", "retcode": 0, "data": members}
        return res

    async def get_group_member_info(self, group_id: int, user_id: int, no_cache: bool = False):
        gid, uid = int(group_id), int(user_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid, user_id=uid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual chat skipped"}

        async def _fetch():
            res = await self._call_api("get_group_member_info", {"group_id": gid, "user_id": uid, "no_cache": no_cache})
            if res.get("status") == "ok" and "data" in res and "member" in res["data"]:
                return {"status": "ok", "retcode": 0, "data": res["data"]["member"]}
            return res

        return await self._cached_info_lookup(("group_member_info", gid, uid), no_cache, _fetch)

    async def mute(self, group_id: int, user_id: int, duration: int = 1800):
        return await self._call_api("set_group_member_mute", {
            "group_id": int(group_id),
            "user_id": int(user_id),
            "duration": int(duration)
        })

    async def set_group_whole_ban(self, group_id: int, enable: bool = True):
        return await self._call_api("set_group_whole_mute", {
            "group_id": int(group_id),
            "is_mute": enable
        })

    async def set_group_card(self, group_id: int, user_id: int, card: str = ""):
        return await self._call_api("set_group_member_card", {
            "group_id": int(group_id),
            "user_id": int(user_id),
            "card": card
        })

    async def set_group_name(self, group_id: int, group_name: str):
        return await self._call_api("set_group_name", {
            "group_id": int(group_id),
            "new_group_name": group_name
        })

    async def set_group_kick(self, group_id: int, user_id: int, reject_add_request: bool = False):
        return await self._call_api("kick_group_member", {
            "group_id": int(group_id),
            "user_id": int(user_id),
            "reject_add_request": reject_add_request
        })

    async def quit(self, group_id: int):
        return await self._call_api("quit_group", {"group_id": int(group_id)})

    async def group_poke(self, group_id: int, user_id: int):
        return await self._call_api("send_group_nudge", {
            "group_id": int(group_id),
            "user_id": int(user_id)
        })

    async def friend_poke(self, user_id: int, is_self: bool = False):
        return await self._call_api("send_friend_nudge", {
            "user_id": int(user_id),
            "is_self": bool(is_self),
        })

    async def send_group_forward_msg(self, group_id: int, components: Union[str, list]):
        comps = self._normalize_components(components)
        cleaned_comps, extracted_files = self._extract_files_from_forward_components(comps)
        segments = self.onebot_to_milky_segments(cleaned_comps)
        result = await self._send_forward("group", group_id, segments)
        for file_comp in extracted_files:
            file_ref, file_name = self._extract_file_info(file_comp)
            await self.upload_group_file(group_id, file_ref, name=file_name)
        return result

    async def send_private_forward_msg(self, user_id: int, components: Union[str, list]):
        comps = self._normalize_components(components)
        cleaned_comps, extracted_files = self._extract_files_from_forward_components(comps)
        segments = self.onebot_to_milky_segments(cleaned_comps)
        result = await self._send_forward("friend", user_id, segments)
        for file_comp in extracted_files:
            file_ref, file_name = self._extract_file_info(file_comp)
            await self.upload_private_file(user_id, file_ref, name=file_name)
        return result

    async def _send_forward(self, scene, peer_id, segments):
        result = await self._call_api("send_group_message" if scene == "group" else "send_private_message",
                                      {"group_id" if scene == "group" else "user_id": int(peer_id), "message": segments})
        if result.get("status") == "ok" and isinstance(result.get("data"), dict):
            sequence = result["data"].get("message_seq", 0)
            self._remember_message(sequence, scene, peer_id)
            self._cache_sent(scene, peer_id, result["data"], segments)
            result["data"]["message_id"] = sequence
        return result

    async def get_msg(self, message_id: int, group_id=None, user_id=None):
        contexts = set(self._message_context.get(int(message_id), set()))
        contexts.update(self._message_db.execute("SELECT scene,peer FROM messages WHERE account=? AND seq=?",
                        (self.id, int(message_id))).fetchall())
        if group_id is not None:
            scene, peer = "group", int(group_id)
        elif user_id is not None:
            scene, peer = "friend", int(user_id)
        elif _handler_peer.get() is not None and _handler_peer.get()[1] is not None:
            scene, peer = _handler_peer.get()
        elif len(contexts) == 1:
            scene, peer = next(iter(contexts))
        else:
            self.logger.warning("Milky get_msg 缺少会话上下文或序列号冲突，请提供 group_id/user_id")
            return None
        cached = self._cached_message(scene, peer, message_id)
        result = {"status": "ok", "data": {"message": cached}} if cached else await self._call_api("get_message", {"message_scene": scene, "peer_id": peer, "message_seq": int(message_id)})
        if not cached and (result.get("status") != "ok" or not (result.get("data") or {}).get("message")) and int(message_id) > 0:
            history = await self._call_api("get_history_messages", {"message_scene": scene, "peer_id": peer,
                                          "start_message_seq": int(message_id), "limit": 5})
            if history.get("status") == "ok":
                for message in (history.get("data") or {}).get("messages", []):
                    self._cache_message({**message, "message_scene": scene, "peer_id": peer})
                    if int(message.get("message_seq", -1)) == int(message_id):
                        result = {"status": "ok", "data": {"message": message}}
        if result.get("status") == "ok":
            message = (result.get("data") or {}).get("message", {})
            if not message:
                return None
            self._cache_message({**message, "message_scene": scene, "peer_id": peer, "message_seq": int(message_id)})
            sender = dict(message.get("group_member") or message.get("friend") or message.get("sender") or {})
            if sender.get("level") is not None:
                sender["level"] = str(sender["level"])
            user_id = int(message.get("sender_id", sender.get("user_id", 0)))
            segments = self.milky_to_onebot_segments(await self._resolve_media_segments(message.get("segments", []), refresh=True))
            event = {"post_type": "message", "message_type": "group" if scene == "group" else "private",
                     "sub_type": "normal" if scene == "group" else "friend", "self_id": self.id,
                     "time": message.get("time", int(time.time())), "message_id": int(message_id),
                     "user_id": user_id, "sender": {**sender, "user_id": user_id},
                     "message": segments, "raw_message": "", "font": 0, "adapter_source": "milky"}
            if scene == "group":
                event["group_id"] = peer
            return EventFactory.create_event(event)
        return None

    async def get_forward_msg(self, message_id: str):
        result = await self._call_api("get_forwarded_messages", {"forward_id": str(message_id)})
        if result.get("status") == "ok":
            messages = []
            for message in (result.get("data") or {}).get("messages", []):
                ob_segs = self.milky_to_onebot_segments(await self._resolve_media_segments(message.get("segments", [])))
                messages.append({**message, "sender": {"nickname": message.get("sender_name", ""),
                                                       "user_id": message.get("user_id", 0)},
                                 "content": ob_segs,
                                 "message": ob_segs})
            result["data"] = {"messages": messages}
        return result

    async def send_like(self, user_id):
        return await self._call_api("send_profile_like", {"user_id": int(user_id), "count": 10})

    async def delete_friend(self, user_id):
        return await self._call_api("delete_friend", {"user_id": int(user_id)})

    async def get_stranger_info(self, user_id, no_cache: bool = False):
        uid = int(user_id)
        from developTools.adapters.info_cache import is_virtual_user_id
        if is_virtual_user_id(uid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual user skipped"}

        async def _fetch():
            result = await self._call_api("get_user_profile", {"user_id": uid})
            if isinstance(result, dict) and result.get("status") == "ok" and isinstance(result.get("data"), dict):
                result["data"]["user_id"] = uid
            return result

        return await self._cached_info_lookup(("stranger_info", uid), no_cache, _fetch)

    async def set_qq_avatar(self, file):
        return await self._call_api("set_avatar", {"uri": self._media_uri(file)})

    async def set_group_admin(self, group_id, user_id, enable):
        return await self._call_api("set_group_member_admin", {"group_id": int(group_id), "user_id": int(user_id), "is_set": bool(enable)})

    async def set_group_special_title(self, group_id, user_id, special_title):
        return await self._call_api("set_group_member_special_title", {"group_id": int(group_id), "user_id": int(user_id), "special_title": special_title})

    async def _upload_file(self, endpoint: str, base_params: dict, file, name=None):
        file_name = (str(name).strip() if name else "") or self._file_name_from_ref(file)
        local_path = self._resolve_local_file_path(file)
        file_uri = self._media_uri(file)

        # 若 Milky 服务端在远端主机，对方无法读取本机 file:// 路径，优先转 base64://
        if file_uri.startswith("file://") and local_path is not None and not self._is_local_api_host():
            b64_uri = self._encode_local_file_base64_uri(local_path)
            if b64_uri:
                file_uri = b64_uri

        upload_timeout = max(self._api_timeout, 300.0)
        params = {**base_params, "file_uri": file_uri, "file_name": file_name}
        uri_scheme = file_uri.split("://", 1)[0] if "://" in file_uri else "raw"
        self.logger.info(f"Milky 上传文件 [{endpoint}] file_name={file_name} scheme={uri_scheme}")
        res = await self._call_api(endpoint, params, timeout=upload_timeout)

        # 若本机/Docker 隔离导致服务端读取 file:// 路径失败（尚未开始上传 QQ），安全降级为 base64:// 重试一次
        if (
            file_uri.startswith("file://")
            and local_path is not None
            and self._is_file_uri_read_error(res)
        ):
            b64_uri = self._encode_local_file_base64_uri(local_path)
            if b64_uri:
                self.logger.warning(
                    f"Milky [{endpoint}] 无法读取本地 file:// 路径（可能跨容器/路径解析差异），降级使用 base64:// 重试: {file_name}"
                )
                params["file_uri"] = b64_uri
                res = await self._call_api(endpoint, params, timeout=upload_timeout)
        return res

    async def upload_private_file(self, user_id, file, name=None):
        return await self._upload_file(
            "upload_private_file",
            {"user_id": int(user_id)},
            file,
            name=name,
        )

    async def upload_group_file(self, group_id, file, name=None, parent_folder_id: str = "/", folder: Optional[str] = None):
        target_folder = folder or parent_folder_id or "/"
        return await self._upload_file(
            "upload_group_file",
            {"group_id": int(group_id), "parent_folder_id": target_folder},
            file,
            name=name,
        )

    async def get_group_root_files(self, group_id, parent_folder_id: str = "/"):
        return await self._call_api("get_group_files", {"group_id": int(group_id), "parent_folder_id": parent_folder_id or "/"})

    async def delete_group_file(self, group_id, file_id):
        return await self._call_api("delete_group_file", {"group_id": int(group_id), "file_id": file_id})

    async def create_group_file_folder(self, group_id, name):
        return await self._call_api("create_group_folder", {"group_id": int(group_id), "folder_name": name})

    async def delete_group_folder(self, group_id, folder_id):
        return await self._call_api("delete_group_folder", {"group_id": int(group_id), "folder_id": folder_id})

    async def _send_group_notice(self, group_id, content, image=None):
        params = {"group_id": int(group_id), "content": content}
        if image:
            params["image_uri"] = self._media_uri(image)
        return await self._call_api("send_group_announcement", params)

    async def _get_group_notice(self, group_id):
        return await self._call_api("get_group_announcements", {"group_id": int(group_id)})

    async def handle_friend_request(self, flag, approve, remark=""):
        context = self._request_context.get(str(flag))
        if not context or context[0] != "friend_request":
            return self._unsupported("好友请求 flag 未找到；需要适配器接收到的真实请求")
        payload = {"initiator_uid": context[1]["initiator_uid"], "is_filtered": context[1].get("is_filtered", False)}
        if not approve:
            payload["reason"] = remark
        return await self._call_api("accept_friend_request" if approve else "reject_friend_request", payload)

    async def set_group_add_request(self, flag, approve, reason=""):
        context = self._request_context.get(str(flag))
        if not context or context[0] == "friend_request":
            return self._unsupported("群请求 flag 未找到；需要适配器接收到的真实请求")
        kind, data = context
        if kind == "group_invitation":
            return await self._call_api("accept_group_invitation" if approve else "reject_group_invitation",
                                        {"group_id": data["group_id"], "invitation_seq": data["invitation_seq"]})
        payload = {"group_id": data["group_id"], "notification_seq": data["notification_seq"],
                   "notification_type": "join_request" if kind == "group_join_request" else "invited_join_request",
                   "is_filtered": data.get("is_filtered", False)}
        if not approve:
            payload["reason"] = reason
        return await self._call_api("accept_group_request" if approve else "reject_group_request", payload)

    @staticmethod
    def _unsupported(message):
        return {"status": "failed", "retcode": -1, "data": None, "msg": message}

    async def get_essence_msg_list(self, group_id):
        return await self._call_api("get_group_essence_messages", {"group_id": int(group_id), "page_index": 0, "page_size": 20})

    async def set_essence_msg(self, message_id):
        return await self._set_essence(message_id, True)

    async def delete_essence_msg(self, message_id):
        return await self._set_essence(message_id, False)

    async def _set_essence(self, message_id, setting):
        contexts = self._message_context.get(int(message_id), set())
        if len(contexts) != 1 or next(iter(contexts))[0] != "group":
            return self._unsupported("精华消息需要唯一群消息上下文")
        return await self._call_api("set_group_essence_message", {"group_id": next(iter(contexts))[1],
                                    "message_seq": int(message_id), "is_set": setting})

    async def get_group_file_url(self, file_id, group_id=None):
        if group_id is None:
            return self._unsupported("Milky 下载群文件需要额外提供 group_id")
        res = await self._call_api("get_group_file_download_url", {"group_id": int(group_id), "file_id": file_id})
        if isinstance(res, dict) and res.get("status") == "ok" and isinstance(res.get("data"), dict):
            res["data"].setdefault("url", res["data"].get("download_url", ""))
        return res

    async def get_group_ignore_add_request(self, group_id):
        result = await self._call_api("get_group_notifications", {"is_filtered": True})
        if result.get("status") == "ok":
            result["data"]["notifications"] = [item for item in result["data"].get("notifications", []) if item.get("group_id") == int(group_id)]
        return result

    async def set_friend_remark(self, user_id, remark):
        return self._unsupported("Milky 1.3 没有设置好友备注接口")

    async def set_friend_category(self, user_id, category_id):
        return self._unsupported("Milky 1.3 没有设置好友分组接口")

    async def get_group_honor_info(self, group_id):
        return self._unsupported("Milky 1.3 没有群荣誉接口")

    async def send_group_sign(self, group_id):
        return self._unsupported("Milky 1.3 没有群签到接口")

    async def get_record(self, file, out_format="mp3"):
        return self._unsupported("Milky 1.3 没有 OneBot 语音转码接口")

    async def get_video(self, url, path):
        return self._unsupported("Milky 1.3 没有 OneBot 视频下载扩展接口")

    async def get_ai_characters(self):
        return self._unsupported("Milky 1.3 没有 AI 语音角色接口")

    async def get_ai_record(self, group_id, character, text):
        return self._unsupported("Milky 1.3 没有 AI 语音合成接口")

    # Native Milky methods supplement the existing OneBot-compatible facade.
    # Availability is decided by the running server, never by prior test status.
    async def get_impl_info(self):
        return await self._call_api("get_impl_info")

    async def get_friend_info(self, user_id, no_cache=False):
        return await self._call_api("get_friend_info", {"user_id": int(user_id), "no_cache": no_cache})

    async def get_peer_pins(self):
        return await self._call_api("get_peer_pins")

    async def set_peer_pin(self, message_scene, peer_id, is_pinned=True):
        return await self._call_api("set_peer_pin", {"message_scene": message_scene, "peer_id": int(peer_id), "is_pinned": is_pinned})

    async def set_nickname(self, new_nickname):
        return await self._call_api("set_nickname", {"new_nickname": new_nickname})

    async def set_bio(self, new_bio):
        return await self._call_api("set_bio", {"new_bio": new_bio})

    async def get_custom_face_url_list(self):
        return await self._call_api("get_custom_face_url_list")

    async def get_cookies(self, domain):
        return await self._call_api("get_cookies", {"domain": domain})

    async def get_csrf_token(self):
        return await self._call_api("get_csrf_token")

    async def get_history_messages(self, message_scene, peer_id, limit=20, start_message_seq=None):
        params = {"message_scene": message_scene, "peer_id": int(peer_id), "limit": int(limit)}
        if start_message_seq is not None:
            params["start_message_seq"] = int(start_message_seq)
        return await self._call_api("get_history_messages", params)

    async def mark_message_as_read(self, message_scene, peer_id, message_seq):
        return await self._call_api("mark_message_as_read", {"message_scene": message_scene, "peer_id": int(peer_id), "message_seq": int(message_seq)})

    async def get_friend_requests(self, limit=20, is_filtered=False):
        return await self._call_api("get_friend_requests", {"limit": int(limit), "is_filtered": is_filtered})

    async def set_group_avatar(self, group_id, image_uri):
        return await self._call_api("set_group_avatar", {"group_id": int(group_id), "image_uri": self._media_uri(image_uri)})

    async def delete_group_announcement(self, group_id, announcement_id):
        return await self._call_api("delete_group_announcement", {"group_id": int(group_id), "announcement_id": announcement_id})

    async def send_group_message_reaction(self, group_id, message_seq, reaction, is_add=True, reaction_type="face"):
        return await self._call_api("send_group_message_reaction", {"group_id": int(group_id), "message_seq": int(message_seq), "reaction": str(reaction), "is_add": is_add, "reaction_type": reaction_type})

    async def get_private_file_download_url(self, user_id, file_id, file_hash, is_self_send=False):
        return await self._call_api("get_private_file_download_url", {"user_id": int(user_id), "file_id": file_id, "file_hash": file_hash, "is_self_send": is_self_send})

    async def move_group_file(self, group_id, file_id, parent_folder_id="/", target_folder_id="/"):
        return await self._call_api("move_group_file", {"group_id": int(group_id), "file_id": file_id, "parent_folder_id": parent_folder_id, "target_folder_id": target_folder_id})

    async def rename_group_file(self, group_id, file_id, new_file_name, parent_folder_id="/"):
        return await self._call_api("rename_group_file", {"group_id": int(group_id), "file_id": file_id, "new_file_name": new_file_name, "parent_folder_id": parent_folder_id})

    async def persist_group_file(self, group_id, file_id):
        return await self._call_api("persist_group_file", {"group_id": int(group_id), "file_id": file_id})

    async def rename_group_folder(self, group_id, folder_id, new_folder_name):
        return await self._call_api("rename_group_folder", {"group_id": int(group_id), "folder_id": folder_id, "new_folder_name": new_folder_name})

    async def close(self):
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        tasks = [task for task in (self.receive_task, self._processing_task)
                 if task and task is not asyncio.current_task() and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_webhook_server()
        if self.websocket:
            try:
                await self.websocket.close()
            except Exception:
                pass
            self.websocket = None
        if hasattr(self, '_http_client') and self._http_client:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
        if self._message_db is not None:
            self._message_db.close()
            self._message_db = None

    async def aclose(self):
        await self.close()

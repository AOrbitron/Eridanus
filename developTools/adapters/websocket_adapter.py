import asyncio
import contextvars
import os
import sys
import threading
import time
import uuid
import weakref

from asyncio import sleep
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Type, Union, Dict, Optional

import aiohttp
from aiohttp import web
import httpx
import websockets
import json
from collections.abc import Callable, Coroutine

from developTools.adapters.protocol_utils import (
    build_ws_connect_kwargs,
    is_event_only_ws_url,
    verify_onebot_http_post_auth,
    verify_token_auth,
)
from developTools.event.base import EventBase
from developTools.event.eventFactory import EventFactory
from developTools.event.events import LifecycleMetaEvent, is_self_message_event
from developTools.message.message_chain import MessageChain
from developTools.message.message_components import MessageComponent, Text, Reply, Node, File
from developTools.utils.cq_code_handler import parse_message_2processed_message
from developTools.utils.logger import get_logger

# 仅在副 Bot（DualBotManager -> WebSocketBot）发送动作时通过 ContextVar 传递来源平台（webui / android / telegram），
# 供 WebUI Hub / TelegramAdapter / Live2D 精准区分私聊回包归属；主 Bot 真实 QQ 协议不受影响。
_secondary_action_source: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_secondary_action_source", default=None
)


# 引入 EventBus
class EventBus:
    def __init__(self, handler_timeout_warning: float = 10.0, enable_monitoring: bool = True) -> None:
        self.handlers: dict[Type[EventBase], set] = {}
        self.handler_timeout_warning = handler_timeout_warning
        self.enable_monitoring = enable_monitoring  # 可以完全关闭监控
        self.logger = get_logger() if enable_monitoring else None
        self._handler_info_cache: "weakref.WeakKeyDictionary[Callable, str]" = weakref.WeakKeyDictionary()  # 弱引用缓存，不阻塞插件热重载回收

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
        """设置handler超时警告阈值"""
        self.handler_timeout_warning = timeout
        if self.logger:
            self.logger.info_msg(f"Handler超时警告阈值已设置为: {timeout}秒")

    def toggle_monitoring(self, enabled: bool):
        """动态开启/关闭监控"""
        self.enable_monitoring = enabled
        if enabled and self.logger is None:
            self.logger = get_logger()

    async def _execute_handler_with_monitoring(self, handler, event_instance: EventBase):
        """执行handler并监控其执行时间"""
        start_time = time.perf_counter()  # 使用更精确的计时器

        try:
            # 执行handler
            if asyncio.iscoroutinefunction(handler):
                await handler(event_instance)
            else:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, handler, event_instance)
        except Exception as e:
            handler_info = self._get_handler_info_cached(handler)
            self.logger.error(f"Handler执行出错 {handler_info}: {e}", exc_info=True)
        finally:
            execution_time = time.perf_counter() - start_time

            # 只有超时时才获取handler信息和记录日志
            if execution_time > self.handler_timeout_warning:
                handler_info = self._get_handler_info_cached(handler)
                self.logger.warning(
                    f"⚠️ Handler执行时间过长: {execution_time:.3f}s (阈值: {self.handler_timeout_warning}s)\n"
                    f"   Handler信息: {handler_info}\n"
                    f"   事件类型: {type(event_instance).__name__}\n"
                    f"   建议检查是否包含阻塞代码"
                )

    def _get_handler_info_cached(self, handler) -> str:
        """获取handler信息（带弱引用缓存，避免热重载后长期钉住旧处理器对象）"""
        try:
            cached = self._handler_info_cache.get(handler)
            if cached is not None:
                return cached
        except TypeError:
            pass

        try:
            if hasattr(handler, '__name__'):
                func_name = handler.__name__
            else:
                func_name = str(handler)

            # 获取源码文件信息
            if hasattr(handler, '__code__'):
                code = handler.__code__
                filename = code.co_filename
                lineno = code.co_firstlineno
                info = f"{func_name} at {filename}:{lineno}"
            elif hasattr(handler, '__call__') and hasattr(handler.__call__, '__code__'):
                code = handler.__call__.__code__
                filename = code.co_filename
                lineno = code.co_firstlineno
                info = f"{func_name} at {filename}:{lineno}"
            else:
                info = f"{func_name} (位置信息不可用)"

        except Exception as e:
            info = f"Unknown handler (获取信息失败: {e})"

        # 缓存结果（不可弱引用的对象跳过缓存）
        try:
            self._handler_info_cache[handler] = info
        except TypeError:
            pass
        return info

    async def emit(self, event_instance: EventBase) -> None:
        if is_self_message_event(event_instance):
            return
        event_type = type(event_instance)
        if handlers := self.handlers.get(event_type):
            from developTools.adapters.info_cache import enter_virtual_event_context, exit_virtual_event_context
            v_token = enter_virtual_event_context(event_instance)
            try:
                if self.enable_monitoring:
                    # 监控模式
                    for handler in handlers:
                        task = asyncio.create_task(
                            self._execute_handler_with_monitoring(handler, event_instance),
                            name=f"handler-{handler.__name__ if hasattr(handler, '__name__') else 'unknown'}"
                        )
                        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                else:
                    # 原版模式（零开销）
                    for handler in handlers:
                        task = asyncio.create_task(handler(event_instance))
                        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            finally:
                exit_virtual_event_context(v_token)
        else:
            pass



@dataclass(eq=False)
class _ReverseWSConn:
    ws: web.WebSocketResponse
    role: str = "universal"  # "universal" | "api" | "event"
    self_id: Optional[int] = None
    peer: str = ""
    path: str = "/"
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class WebSocketBot:
    def __init__(
        self,
        uri: str = "",
        blocked_loggers=None,
        enable_monitoring=True,
        handler_timeout_warning=10.0,
        *,
        access_token: str = "",
        adapter_name: str = "any",
        ws_client_enable: Optional[bool] = None,
        http_client_enable: bool = False,
        http_client_url: str = "",
        http_client_timeout: float = 30.0,
        ws_server_enable: bool = False,
        ws_server_host: str = "0.0.0.0",
        ws_server_port: int = 8080,
        http_server_enable: bool = False,
        http_server_host: str = "0.0.0.0",
        http_server_port: int = 8081,
    ):
        raw_uri = (uri or "").strip()
        self.ws_client_url = raw_uri
        self.ws_client_enable = bool(raw_uri) if ws_client_enable is None else bool(ws_client_enable and raw_uri)
        self.uri = raw_uri if self.ws_client_enable else ""

        self.access_token = (access_token or "").strip()
        self.adapter_name = (adapter_name or "any").strip() or "any"

        self.http_client_url = (http_client_url or "").strip().rstrip("/")
        self.http_client_enable = bool(http_client_enable and self.http_client_url)
        self.http_client_timeout = float(http_client_timeout) if http_client_timeout and float(http_client_timeout) > 0 else 30.0

        self.ws_server_enable = bool(ws_server_enable)
        self.ws_server_host = (ws_server_host or "0.0.0.0").strip() or "0.0.0.0"
        self.ws_server_port = int(ws_server_port)

        self.http_server_enable = bool(http_server_enable)
        self.http_server_host = (http_server_host or "0.0.0.0").strip() or "0.0.0.0"
        self.http_server_port = int(http_server_port)

        self.id = 1000000
        self.websocket: Optional[Any] = None
        self._ws_client_socket: Optional[Any] = None
        self._reverse_ws_conns: list[_ReverseWSConn] = []
        self._conn_pending_echos: Dict[Any, set[str]] = {}
        self._http_client: Optional[httpx.AsyncClient] = None

        self.logger = get_logger(blocked_loggers=blocked_loggers)
        self.event_bus = EventBus(handler_timeout_warning=handler_timeout_warning, enable_monitoring=enable_monitoring)
        self.response_callbacks: Dict[str, asyncio.Future] = {}
        self.receive_task: Optional[asyncio.Task] = None

        self._message_queue = asyncio.Queue()  # 统一事件消息队列（ws_client / ws_server / http_server 共享）
        self._processing_task: Optional[asyncio.Task] = None
        self._ws_client_task: Optional[asyncio.Task] = None
        self._ws_server_runner: Optional[web.AppRunner] = None
        self._http_server_runner: Optional[web.AppRunner] = None
        self._ws_server_bound_port: Optional[int] = None
        self._http_server_bound_port: Optional[int] = None
        self._server_errors: Dict[str, str] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running: bool = False
        self._stop_event: Optional[asyncio.Event] = None
        self._connected_at: Optional[float] = None
        self._last_event_at: Optional[float] = None
        self._last_api_rtt_ms: Optional[float] = None
        self._impl_info: Dict[str, Any] = {}
        self._login_nickname: str = ""

    def get_endpoint_summary(self) -> str:
        """返回不包含鉴权密钥的已启用传输通道摘要。"""
        parts = []
        if self.ws_client_enable and self.uri:
            parts.append(self.uri)
        if self.http_client_enable and self.http_client_url:
            parts.append(f"HTTP({self.http_client_url})")
        if self.ws_server_enable:
            port = self._ws_server_bound_port if self._ws_server_bound_port is not None else self.ws_server_port
            parts.append(f"ReverseWS(ws://{self.ws_server_host}:{port})")
        if self.http_server_enable:
            port = self._http_server_bound_port if self._http_server_bound_port is not None else self.http_server_port
            parts.append(f"HTTPServer(http://{self.http_server_host}:{port})")
        return " + ".join(parts) if parts else "离线模式（未启用通道）"

    def get_transport_status(self) -> Dict[str, Any]:
        """返回当前 OneBot v11 各传输通道状态（不含 access_token）。"""
        ws_connected = self._ws_client_socket is not None or bool(self._reverse_ws_conns)
        connected_at = self._connected_at
        connected_seconds = max(0, int(time.time() - connected_at)) if connected_at else 0
        return {
            "ws_connected": ws_connected,
            "connected_at": connected_at,
            "connected_seconds": connected_seconds,
            "last_event_at": self._last_event_at,
            "last_api_rtt_ms": self._last_api_rtt_ms,
            "ws_client": {
                "enable": self.ws_client_enable,
                "url": self.uri if self.ws_client_enable else "",
                "connected": self._ws_client_socket is not None,
            },
            "http_client": {
                "enable": self.http_client_enable,
                "url": self.http_client_url if self.http_client_enable else "",
            },
            "ws_server": {
                "enable": self.ws_server_enable,
                "host": self.ws_server_host,
                "port": self._ws_server_bound_port if self._ws_server_bound_port is not None else self.ws_server_port,
                "listening": self._ws_server_runner is not None,
                "clients": len(self._reverse_ws_conns),
                "error": self._server_errors.get("ws_server", ""),
            },
            "http_server": {
                "enable": self.http_server_enable,
                "host": self.http_server_host,
                "port": self._http_server_bound_port if self._http_server_bound_port is not None else self.http_server_port,
                "listening": self._http_server_runner is not None,
                "error": self._server_errors.get("http_server", ""),
            },
        }

    def _sync_primary_websocket(self) -> None:
        """同步 self.websocket 指向当前活跃的主 WS 连接，兼容外部代码检查。"""
        if self._ws_client_socket is not None:
            self.websocket = self._ws_client_socket
            return
        api_conn = self._select_reverse_ws_api_conn()
        if api_conn is not None:
            self.websocket = api_conn.ws
            return
        if self._reverse_ws_conns:
            self.websocket = self._reverse_ws_conns[-1].ws
            return
        self.websocket = None

    def _select_reverse_ws_api_conn(self) -> Optional[_ReverseWSConn]:
        """从反向 WS 连接中选择可用于调用 API 的连接（优先 API 角色，其次 Universal 角色）。"""
        for conn in reversed(self._reverse_ws_conns):
            if conn.role == "api" and not conn.ws.closed:
                return conn
        for conn in reversed(self._reverse_ws_conns):
            if conn.role == "universal" and not conn.ws.closed:
                return conn
        return None

    def _select_api_ws_target(self) -> Optional[Any]:
        """选择用于发送 OneBot WS API 请求的连接对象。"""
        ws_client = self._ws_client_socket
        ws_client_event_only = bool(ws_client is not None and is_event_only_ws_url(self.uri))

        if ws_client is not None and not ws_client_event_only:
            return ws_client

        rev_conn = self._select_reverse_ws_api_conn()
        if rev_conn is not None:
            return rev_conn

        if ws_client is not None:
            return ws_client

        # 兼容外部/测试直接挂载 self.websocket 的场景
        if self.websocket is not None and not isinstance(self.websocket, web.WebSocketResponse):
            return self.websocket

        return None

    def _has_api_channel(self) -> bool:
        """当前是否存在至少一条可用的 OneBot v11 API 发送通道。"""
        if self.http_client_enable and self.http_client_url:
            return True
        return self._select_api_ws_target() is not None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            headers = {"Content-Type": "application/json"}
            if self.access_token:
                headers["Authorization"] = f"Bearer {self.access_token}"
            self._http_client = httpx.AsyncClient(
                headers=headers,
                timeout=httpx.Timeout(self.http_client_timeout, connect=10.0),
                trust_env=False,
            )
        return self._http_client

    def _resolve_echo_response(self, data: dict) -> bool:
        if "status" in data and "echo" in data:
            echo = data["echo"]
            future = self.response_callbacks.pop(echo, None)
            if future and not future.done():
                future.set_result(data)
            return True
        return False

    def _cancel_pending_for_target(self, target: Any) -> None:
        echos = self._conn_pending_echos.pop(target, None)
        if not echos:
            return
        for echo in echos:
            future = self.response_callbacks.pop(echo, None)
            if future and not future.done():
                future.cancel()

    def _should_dispatch_event(self, event_obj: EventBase) -> bool:
        """子类（如 ExtendBot）可重写此方法实现黑白名单过滤。"""
        return True

    def _maybe_update_self_id(self, raw_self_id: Any, *, force: bool = False) -> None:
        if raw_self_id in (None, "", 0, "0"):
            return
        try:
            uid = int(raw_self_id)
        except (TypeError, ValueError):
            return
        if uid > 0 and (force or getattr(self, "id", 1000000) in (None, 0, 1000000)):
            self.id = uid
            self.logger.info_msg(f"Bot ID: {self.id}")

    async def _handle_incoming_payload(self, data: Any) -> None:
        if not isinstance(data, dict):
            self.logger.warning("收到非对象消息格式，已忽略。")
            return

        self.logger.info_msg(f"收到服务端响应: {data}")

        if self._resolve_echo_response(data):
            return

        if "post_type" in data:
            is_lifecycle = (
                data.get("post_type") == "meta_event"
                and data.get("meta_event_type") == "lifecycle"
            )
            self._maybe_update_self_id(data.get("self_id"), force=is_lifecycle)

            event_obj = EventFactory.create_event(data)
            if event_obj and not getattr(event_obj, "adapter_source", None):
                event_obj.adapter_source = data.get("adapter_source", "onebot_v11")
            if event_obj:
                if is_self_message_event(event_obj, bot_id=getattr(self, "id", None)):
                    self.logger.debug(f"收到 Bot 自身发送的消息事件，已作废并跳过广播: {type(event_obj).__name__}")
                elif self._should_dispatch_event(event_obj):
                    # 创建独立任务处理事件，避免阻塞消息处理
                    asyncio.create_task(self.event_bus.emit(event_obj))
            else:
                self.logger.warning("无法匹配事件类型，跳过处理。")
        else:
            self.logger.warning("收到未知消息格式，已忽略。")

    async def _receive(self):
        """
        接收正向 WebSocket 服务端消息并放入队列。
        """
        socket = self._ws_client_socket or self.websocket
        if socket is None:
            return
        try:
            async for response in socket:
                self._last_event_at = time.time()
                if isinstance(response, (bytes, bytearray)):
                    response = response.decode("utf-8", errors="replace")
                if isinstance(response, str) and '"echo"' in response and '"status"' in response:
                    try:
                        parsed = json.loads(response)
                        if isinstance(parsed, dict) and self._resolve_echo_response(parsed):
                            continue
                    except Exception:
                        pass
                await self._message_queue.put(response)
        except websockets.exceptions.ConnectionClosedError as e:
            self.logger.warning(f"WebSocket 连接关闭: {e}")
        except websockets.exceptions.ConnectionClosedOK:
            self.logger.info("WebSocket 连接已正常关闭")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.error(f"接收消息时发生错误: {e}", exc_info=True)
        finally:
            self._cancel_pending_for_target(socket)
            self.receive_task = None

    async def _process_messages(self):
        """
        从统一队列中处理所有通道（ws_client / ws_server / http_server）收到的事件。
        """
        try:
            while True:
                try:
                    response = await self._message_queue.get()
                    try:
                        data = response if isinstance(response, dict) else json.loads(response)
                        await self._handle_incoming_payload(data)
                    finally:
                        self._message_queue.task_done()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    self.logger.error(f"处理消息时发生错误: {e}", exc_info=True)
        except asyncio.CancelledError:
            pass
        finally:
            self._processing_task = None

    @staticmethod
    def _extract_bound_port(site: web.TCPSite, fallback_port: int) -> int:
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) if server is not None else None
        if sockets:
            try:
                return int(sockets[0].getsockname()[1])
            except Exception:
                pass
        return fallback_port

    async def _enqueue_or_handle(self, data: dict) -> None:
        if self._processing_task is not None and not self._processing_task.done():
            await self._message_queue.put(data)
        else:
            asyncio.create_task(self._handle_incoming_payload(data))

    async def _ws_server_handler(self, request: web.Request) -> web.StreamResponse:
        """OneBot v11 反向 WebSocket 服务端处理器（支持 Universal / API / Event 角色与鉴权）。"""
        ok, status_code, reason = verify_token_auth(self.access_token, request.headers, request.query)
        if not ok:
            self.logger.warning(f"OneBot v11 反向 WS 鉴权失败 ({request.remote} {request.path}): {reason}")
            return web.Response(status=status_code, text=reason)

        if request.headers.get("Upgrade", "").lower() != "websocket":
            if self._ws_server_runner is not None and self._ws_server_runner is self._http_server_runner:
                return web.json_response({"status": "ok", "protocol": "onebot_v11"})
            return web.Response(status=426, text="OneBot v11 Reverse WebSocket Server: WebSocket Upgrade Required")

        ws = web.WebSocketResponse(max_msg_size=0, heartbeat=20.0)
        await ws.prepare(request)

        raw_self_id = request.headers.get("X-Self-ID") or request.headers.get("x-self-id")
        conn_self_id: Optional[int] = None
        if raw_self_id:
            try:
                conn_self_id = int(str(raw_self_id).strip())
                self._maybe_update_self_id(conn_self_id, force=True)
            except (TypeError, ValueError):
                conn_self_id = None

        raw_role = (request.headers.get("X-Client-Role") or request.headers.get("x-client-role") or "").strip().lower()
        if raw_role in ("api", "event", "universal"):
            role = raw_role
        else:
            norm_path = (request.path or "").rstrip("/").lower()
            if norm_path.endswith("/api"):
                role = "api"
            elif norm_path.endswith("/event"):
                role = "event"
            else:
                role = "universal"

        conn = _ReverseWSConn(
            ws=ws,
            role=role,
            self_id=conn_self_id,
            peer=str(request.remote or ""),
            path=request.path or "/",
        )
        self._reverse_ws_conns.append(conn)
        if self._connected_at is None:
            self._connected_at = time.time()
        self._sync_primary_websocket()
        self.logger.info(
            f"🔗 OneBot v11 反向 WS 客户端已连接 | peer={conn.peer} path={conn.path} role={conn.role} self_id={conn.self_id}"
        )

        try:
            async for msg in ws:
                self._last_event_at = time.time()
                if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                    raw_text = msg.data if msg.type == aiohttp.WSMsgType.TEXT else msg.data.decode("utf-8", errors="replace")
                    try:
                        data = json.loads(raw_text)
                    except Exception:
                        self.logger.warning("OneBot v11 反向 WS 收到非法 JSON，已忽略。")
                        continue
                    if isinstance(data, dict) and self._resolve_echo_response(data):
                        continue
                    if isinstance(data, dict):
                        if conn.self_id and data.get("self_id") is None:
                            data["self_id"] = conn.self_id
                        await self._enqueue_or_handle(data)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    self.logger.warning(f"OneBot v11 反向 WS 连接错误: {ws.exception()}")
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.error(f"OneBot v11 反向 WS 处理异常: {e}", exc_info=True)
        finally:
            if conn in self._reverse_ws_conns:
                self._reverse_ws_conns.remove(conn)
            self._cancel_pending_for_target(conn)
            self._sync_primary_websocket()
            if self._ws_client_socket is None and not self._reverse_ws_conns:
                self._connected_at = None
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
            self.logger.info(f"🔌 OneBot v11 反向 WS 客户端已断开 | peer={conn.peer} role={conn.role}")
        return ws

    async def _http_server_get_handler(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "protocol": "onebot_v11", "mode": "http_server"})

    async def _http_server_post_handler(self, request: web.Request) -> web.Response:
        """OneBot v11 HTTP POST 事件接收服务端处理器（支持 X-Signature / Bearer / Query 鉴权）。"""
        raw_body = await request.read()
        ok, status_code, reason = verify_onebot_http_post_auth(
            self.access_token,
            request.headers,
            request.query,
            raw_body,
        )
        if not ok:
            self.logger.warning(f"OneBot v11 HTTP 服务端鉴权失败 ({request.remote} {request.path}): {reason}")
            return web.json_response({"status": "failed", "message": reason}, status=status_code)

        try:
            data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            return web.json_response({"status": "failed", "message": "Invalid JSON body"}, status=400)

        if not isinstance(data, dict):
            return web.json_response({"status": "failed", "message": "Event payload must be a JSON object"}, status=400)

        raw_self_id = request.headers.get("X-Self-ID") or request.headers.get("x-self-id")
        if raw_self_id and data.get("self_id") is None:
            try:
                data["self_id"] = int(str(raw_self_id).strip())
            except (TypeError, ValueError):
                pass
        self._maybe_update_self_id(data.get("self_id"))

        await self._enqueue_or_handle(data)
        return web.json_response({}, status=200)

    async def _start_servers(self) -> None:
        self._server_errors.clear()
        same_port = (
            self.ws_server_enable
            and self.http_server_enable
            and self.ws_server_host == self.http_server_host
            and self.ws_server_port == self.http_server_port
            and self.ws_server_port != 0
        )

        if same_port:
            app = web.Application(client_max_size=64 * 1024 * 1024)
            app.router.add_route("GET", "/{tail:.*}", self._ws_server_handler)
            app.router.add_route("POST", "/{tail:.*}", self._http_server_post_handler)
            runner = web.AppRunner(app, access_log=None)
            try:
                await runner.setup()
                site = web.TCPSite(runner, self.ws_server_host, self.ws_server_port)
                await site.start()
                bound_port = self._extract_bound_port(site, self.ws_server_port)
                self._ws_server_runner = runner
                self._http_server_runner = runner
                self._ws_server_bound_port = bound_port
                self._http_server_bound_port = bound_port
                self.logger.info(
                    f"🚀 OneBot v11 反向 WS + HTTP 服务端已启动，监听 {self.ws_server_host}:{bound_port}"
                )
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}"
                self._server_errors["ws_server"] = err_msg
                self._server_errors["http_server"] = err_msg
                self.logger.error(
                    f"❌ OneBot v11 反向 WS + HTTP 服务端启动失败 ({self.ws_server_host}:{self.ws_server_port}): {e}"
                )
                try:
                    await runner.cleanup()
                except Exception:
                    pass
            return

        if self.ws_server_enable:
            ws_app = web.Application(client_max_size=64 * 1024 * 1024)
            ws_app.router.add_route("GET", "/{tail:.*}", self._ws_server_handler)
            ws_runner = web.AppRunner(ws_app, access_log=None)
            try:
                await ws_runner.setup()
                ws_site = web.TCPSite(ws_runner, self.ws_server_host, self.ws_server_port)
                await ws_site.start()
                bound_port = self._extract_bound_port(ws_site, self.ws_server_port)
                self._ws_server_runner = ws_runner
                self._ws_server_bound_port = bound_port
                self.logger.info(
                    f"🚀 OneBot v11 反向 WS 服务端已启动，监听 ws://{self.ws_server_host}:{bound_port}/"
                )
            except Exception as e:
                self._server_errors["ws_server"] = f"{type(e).__name__}: {e}"
                self.logger.error(
                    f"❌ OneBot v11 反向 WS 服务端启动失败 ({self.ws_server_host}:{self.ws_server_port}): {e}"
                )
                try:
                    await ws_runner.cleanup()
                except Exception:
                    pass

        if self.http_server_enable:
            http_app = web.Application(client_max_size=64 * 1024 * 1024)
            http_app.router.add_route("GET", "/{tail:.*}", self._http_server_get_handler)
            http_app.router.add_route("POST", "/{tail:.*}", self._http_server_post_handler)
            http_runner = web.AppRunner(http_app, access_log=None)
            try:
                await http_runner.setup()
                http_site = web.TCPSite(http_runner, self.http_server_host, self.http_server_port)
                await http_site.start()
                bound_port = self._extract_bound_port(http_site, self.http_server_port)
                self._http_server_runner = http_runner
                self._http_server_bound_port = bound_port
                self.logger.info(
                    f"🚀 OneBot v11 HTTP 事件服务端已启动，监听 http://{self.http_server_host}:{bound_port}/"
                )
            except Exception as e:
                self._server_errors["http_server"] = f"{type(e).__name__}: {e}"
                self.logger.error(
                    f"❌ OneBot v11 HTTP 事件服务端启动失败 ({self.http_server_host}:{self.http_server_port}): {e}"
                )
                try:
                    await http_runner.cleanup()
                except Exception:
                    pass

    async def _stop_servers(self) -> None:
        for conn in list(self._reverse_ws_conns):
            self._cancel_pending_for_target(conn)
            if not conn.ws.closed:
                try:
                    await conn.ws.close()
                except Exception:
                    pass
        self._reverse_ws_conns.clear()
        self._sync_primary_websocket()

        runners = []
        if self._ws_server_runner is not None:
            runners.append(self._ws_server_runner)
        if self._http_server_runner is not None and self._http_server_runner is not self._ws_server_runner:
            runners.append(self._http_server_runner)
        self._ws_server_runner = None
        self._http_server_runner = None
        self._ws_server_bound_port = None
        self._http_server_bound_port = None
        for runner in runners:
            try:
                await runner.cleanup()
            except Exception:
                pass

    async def _probe_http_login_info(self) -> None:
        """在启用 http_client（且未依赖 ws_client 生命周期）时探测登录信息以补全 self.id。"""
        if not (self.http_client_enable and self.http_client_url):
            return
        try:
            info = await self.get_login_info()
            if isinstance(info, dict) and info.get("status") == "ok" and isinstance(info.get("data"), dict):
                uid = info["data"].get("user_id")
                if uid not in (None, "", 0, "0"):
                    self._maybe_update_self_id(uid, force=True)
                    self.logger.info(
                        f"OneBot v11 HTTP 客户端连接成功，当前登录 QQ: {self.id}, 昵称: {info['data'].get('nickname', '')}"
                    )
                    meta_event = LifecycleMetaEvent(
                        time=int(time.time()),
                        self_id=self.id,
                        post_type="meta_event",
                        meta_event_type="lifecycle",
                        sub_type="connect",
                    )
                    asyncio.create_task(self.event_bus.emit(meta_event))
        except Exception as e:
            self.logger.warning(f"探测 OneBot v11 HTTP 登录信息失败: {e}")

    async def _wait_or_stop(self, seconds: float) -> None:
        if self._stop_event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _run_ws_client_loop(self):
        """由单一循环管理正向 WS 客户端连接生命周期，长时间断线不会累积递归栈或接收任务。"""
        while self._running and not (self._stop_event and self._stop_event.is_set()):
            await self._connect()
            socket = self._ws_client_socket
            if socket is None:
                if not self._running or (self._stop_event and self._stop_event.is_set()):
                    break
                self.logger.warning("WebSocket 连接失败，5秒后尝试重连")
                await self._wait_or_stop(5)
                continue

            receive_task = asyncio.create_task(self._receive())
            self.receive_task = receive_task
            try:
                await receive_task
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"接收任务出错: {e}")
            finally:
                if not receive_task.done():
                    receive_task.cancel()
                    await asyncio.gather(receive_task, return_exceptions=True)
                self.receive_task = None
                if self._ws_client_socket is socket:
                    self._ws_client_socket = None
                if self._ws_client_socket is None and not self._reverse_ws_conns:
                    self._connected_at = None
                self._sync_primary_websocket()
                try:
                    await socket.close()
                except Exception:
                    pass

            if not self._running or (self._stop_event and self._stop_event.is_set()):
                break
            self.logger.warning("WebSocket 连接断开，5秒后尝试重连")
            await self._wait_or_stop(5)

    async def _connect_and_run(self):
        """统一管理 OneBot v11 全部启用通道（ws_client / http_client / ws_server / http_server）的生命周期。"""
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._stop_event = asyncio.Event()

        has_ws_client = bool(self.ws_client_enable and self.uri)
        has_ws_server = bool(self.ws_server_enable)
        has_http_server = bool(self.http_server_enable)
        has_http_client = bool(self.http_client_enable and self.http_client_url)

        if not (has_ws_client or has_ws_server or has_http_server or has_http_client):
            self.logger.info("OneBot v11 未启用任何通信通道，跳过连接（离线模式）。")
            self._running = False
            return

        if has_ws_client or has_ws_server or has_http_server:
            self._processing_task = asyncio.create_task(self._process_messages())

        try:
            if has_ws_server or has_http_server:
                await self._start_servers()

            if has_http_client and not has_ws_client:
                await self._probe_http_login_info()

            if has_ws_client:
                self._ws_client_task = asyncio.current_task()
                await self._run_ws_client_loop()
            else:
                await self._stop_event.wait()
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False
            if self._stop_event is not None:
                self._stop_event.set()
            self._ws_client_task = None
            await self._stop_servers()
            if self._processing_task and not self._processing_task.done():
                self._processing_task.cancel()
                await asyncio.gather(self._processing_task, return_exceptions=True)
            self._processing_task = None
            if self._ws_client_socket is not None:
                try:
                    await self._ws_client_socket.close()
                except Exception:
                    pass
                self._ws_client_socket = None
            self._sync_primary_websocket()
            if self._http_client is not None and not self._http_client.is_closed:
                try:
                    await self._http_client.aclose()
                except Exception:
                    pass
                self._http_client = None

    async def _connect(self):
        if not self.ws_client_enable or not self.uri:
            self._ws_client_socket = None
            self._sync_primary_websocket()
            return
        try:
            conn_kwargs = build_ws_connect_kwargs(
                websockets.connect,
                access_token=self.access_token,
                disable_proxy=True,
            )
            ws = await websockets.connect(self.uri, **conn_kwargs)
            self._ws_client_socket = ws
            self._connected_at = time.time()
            self._sync_primary_websocket()
            self.logger.info_msg("WebSocket 连接已建立")
        except Exception as e:
            self._ws_client_socket = None
            if not self._reverse_ws_conns:
                self._connected_at = None
            self._sync_primary_websocket()
            self.logger.error(f"WebSocket 连接出现错误: {e}")

    async def _call_api_http(self, action: str, params: dict, timeout: Optional[float] = None) -> dict:
        """通过 OneBot v11 HTTP 客户端调用 API。"""
        url = f"{self.http_client_url}/{action.lstrip('/')}"
        effective_timeout = float(timeout) if timeout is not None else self.http_client_timeout
        client = self._get_http_client()
        try:
            t0 = time.perf_counter()
            resp = await client.post(
                url,
                json=params or {},
                timeout=httpx.Timeout(effective_timeout, connect=10.0),
            )
            if resp.status_code == 200:
                self._last_api_rtt_ms = round((time.perf_counter() - t0) * 1000, 1)
                if not self.ws_client_enable and not self._reverse_ws_conns and self._connected_at is None:
                    self._connected_at = time.time()
                data = resp.json()
                if isinstance(data, dict):
                    return data
                return {"status": "ok", "retcode": 0, "data": data}
            if resp.status_code in (401, 403):
                self.logger.error(
                    f"OneBot HTTP API [{action}] 鉴权失败 (HTTP {resp.status_code})，请检查 protocol.onebot_v11.access_token"
                )
            else:
                self.logger.error(f"OneBot HTTP API [{action}] HTTP 状态码: {resp.status_code}, 内容: {resp.text}")
            return {"status": "failed", "retcode": resp.status_code, "data": None, "msg": resp.text}
        except httpx.TimeoutException:
            self.logger.error(f"OneBot HTTP API 调用超时: {action}")
            return {"status": "failed", "retcode": 98, "data": None, "msg": "API call timeout"}
        except Exception as e:
            detail = f"{type(e).__name__}: {e}"
            self.logger.error(f"OneBot HTTP API [{action}] 调用失败: {detail}")
            return {"status": "failed", "retcode": -1, "data": None, "msg": detail}

    async def _send_ws_text(self, target: Any, payload_text: str) -> None:
        if isinstance(target, _ReverseWSConn):
            async with target.send_lock:
                await target.ws.send_str(payload_text)
        elif isinstance(target, web.WebSocketResponse):
            await target.send_str(payload_text)
        else:
            await target.send(payload_text)

    async def _call_api(self, action: str, params: dict, timeout: float = 10) -> dict:
        if self.http_client_enable and self.http_client_url:
            return await self._call_api_http(action, params or {}, timeout=max(float(timeout), self.http_client_timeout) if timeout == 10 else float(timeout))

        target = self._select_api_ws_target()
        if target is None:
            if self.ws_server_enable:
                self.logger.warning("OneBot v11 反向 WebSocket 尚无已连接的 API/Universal 客户端，无法调用 API。")
            else:
                self.logger.warning("WebSocket 未连接且未启用 HTTP 客户端，无法调用 API。")
            return {"status": "failed", "retcode": -1, "data": None, "echo": str(uuid.uuid4())}

        echo = str(uuid.uuid4())
        message = {"action": action, "params": params or {}, "echo": echo}
        action_source = _secondary_action_source.get()
        if action_source:
            message["adapter_source"] = action_source

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.response_callbacks[echo] = future
        self._conn_pending_echos.setdefault(target, set()).add(echo)

        try:
            t0 = time.perf_counter()
            await self._send_ws_text(target, json.dumps(message))
            res = await asyncio.wait_for(future, timeout=timeout)
            if isinstance(res, dict) and (res.get("status") == "ok" or res.get("retcode") == 0):
                self._last_api_rtt_ms = round((time.perf_counter() - t0) * 1000, 1)
            return res
        except asyncio.TimeoutError:
            self.logger.error(f"调用 API 超时: {action}")
            return {"status": "failed", "retcode": 98, "data": None, "msg": "API call timeout", "echo": echo}
        except asyncio.CancelledError:
            if not self._running:
                return {"status": "failed", "retcode": -1, "data": None, "msg": "Connection closed", "echo": echo}
            raise
        except Exception as e:
            self.logger.error(f"调用 API [{action}] 失败: {e}")
            return {"status": "failed", "retcode": -1, "data": None, "msg": f"{type(e).__name__}: {e}", "echo": echo}
        finally:
            self.response_callbacks.pop(echo, None)
            pending = self._conn_pending_echos.get(target)
            if pending is not None:
                pending.discard(echo)
                if not pending:
                    self._conn_pending_echos.pop(target, None)

    async def close(self):
        """优雅关闭所有 OneBot v11 传输通道（WS 客户端、反向 WS 服务端、HTTP 服务端、HTTP 客户端）。"""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

        current = asyncio.current_task()
        tasks = [
            t for t in (self.receive_task, self._processing_task)
            if t is not None and t is not current and not t.done()
        ]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        if self._ws_client_socket is not None:
            try:
                await self._ws_client_socket.close()
            except Exception:
                pass
            self._ws_client_socket = None

        await self._stop_servers()

        for future in list(self.response_callbacks.values()):
            if not future.done():
                future.cancel()
        self.response_callbacks.clear()
        self._conn_pending_echos.clear()

        if self._http_client is not None and not self._http_client.is_closed:
            try:
                await self._http_client.aclose()
            except Exception:
                pass
            self._http_client = None

    async def aclose(self):
        await self.close()

    def run(self):
        if sys.platform == 'win32':  # asyncio 默认事件循环策略与 Playwright 的兼容性问题
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        asyncio.run(self._connect_and_run())

    def on(self, event: Type[EventBase]):
        """
        用于订阅事件的装饰器。
        """
        return self.event_bus.on(event)


    """
    以下为消息发送相关函数
    """
    async def send_to_server(self, event: EventBase, message: Union[MessageChain, dict]):
        """
        发送消息，可以接受 MessageChain 或原始字典格式的消息。

        Args:
            message (Union[MessageChain, dict]): 消息链或字典。
        """
        try:
            if self._has_api_channel():
                if hasattr(event, "group_id") and event.group_id is not None:
                    action = "send_group_msg"
                    params = {
                            "group_id": event.group_id,
                            "message": message.to_dict()
                        }

                    if len(message) > 0 and isinstance(message[0], Node):
                        r = await self.send_group_forward_msg(event.group_id, message)
                        return r
                    if len(message) > 0 and all(isinstance(item, File) for item in message):
                        r = None
                        for f in message:
                            r = await self.upload_group_file(event.group_id, f.file)
                        return r
                elif hasattr(event, "user_id") and event.user_id is not None:
                    action = "send_private_msg"
                    params = {
                            "user_id": event.user_id,
                            "message": message.to_dict()
                        }

                    if len(message) > 0 and isinstance(message[0], Node):
                        r = await self.send_private_forward_msg(event.user_id, message)
                        return r
                    if len(message) > 0 and all(isinstance(item, File) for item in message):
                        r = None
                        for f in message:
                            r = await self.upload_private_file(event.user_id, f.file)
                        return r
                else:
                    self.logger.error(f"无法推断发送目标: {event}")
                    return {"status": "failed", "retcode": -1, "data": None, "msg": "Missing target group_id/user_id"}
                self.logger.info_func(f"发送的消息: {message.to_dict()}")
                return await self._call_api(action, params)
            else:
                self.logger.warning("OneBot v11 无可用发送通道（WebSocket 未连接且未启用 HTTP 客户端），无法发送消息")
                return {"status": "failed", "retcode": -1, "data": None, "msg": "No available OneBot v11 API transport"}
        except Exception as e:
            self.logger.error(f"发送消息时出现错误: {e}", exc_info=True)

    async def send(self, event: EventBase, components: list[Union[MessageComponent, str]], Quote: bool = False):
        """
        构建并发送消息链。

        Args:
            components (list[Union[MessageComponent, str]]): 消息组件或字符串。
        """
        try:
            # 将字符串自动转换为 Text 对象
            if isinstance(components, str):
                components = [Text(components)]
            elif not isinstance(components, list):
                components = [components]
            else:
                components = [
                    Text(component) if isinstance(component, str) else component
                    for component in components
                ]
            if Quote:
                components = [Reply(id=event.message_id), *components]

            message_chain = MessageChain(components)
            return await self.send_to_server(event, message_chain)
        except Exception as e:
            self.logger.error(f"发送消息时出现错误: {e}", exc_info=True)
    async def send_friend_message(self, user_id: int, components: list[Union[MessageComponent, str]]):

        if isinstance(components, str):
            components = [Text(components)]
        if not isinstance(components, list):
            components = [components]
        else:
            # 将列表中的字符串转换为 Text 对象
            components = [
                Text(component) if isinstance(component, str) else component
                for component in components
            ]

        message = MessageChain(components)
        data = {
            "action": "send_private_msg",
            "params": {
                "user_id": user_id,
                "message": message.to_dict()
            }
        }
        if len(message) > 0 and isinstance(message[0], Node):
            r = await self.send_private_forward_msg(user_id, message)
            return r
        return await self._call_api(data["action"], data["params"])
    async def send_group_message(self, group_id: int, components: list[Union[MessageComponent, str]]):
        if isinstance(components, str):
            components = [Text(components)]
        if not isinstance(components, list):
            components = [components]
        else:
            # 将列表中的字符串转换为 Text 对象
            components = [
                Text(component) if isinstance(component, str) else component
                for component in components
            ]

        message = MessageChain(components)
        data = {
            "action": "send_group_msg",
            "params": {
                "group_id": group_id,
                "message": message.to_dict()
            }
        }
        if len(message) > 0 and isinstance(message[0], Node):
            r = await self.send_group_forward_msg(group_id, message)
            return r
        return await self._call_api(data["action"], data["params"])

    async def get_login_info(self):
        """
        获取登录号信息
        :return:
        """
        return await self._call_api("get_login_info", {})

    async def get_status(self):
        """
        获取服务状态
        :return:
        """
        return await self._call_api("get_status", {})

    """
    消息发送
    """

    async def send_group_forward_msg(self, group_id: int, components: Union[str, list[Union[MessageComponent, str]]]):
        """
        发送群消息
        :param group_id:
        :param components:
        :return:
        """
        # 如果是字符串，将其包装为 [Text(str)]
        if isinstance(components, str):
            components = [Text(components)]
        if not isinstance(components,list):
            components = [components]
        else:
            components = [
                Text(component) if isinstance(component, str) else component
                for component in components
            ]

        message = MessageChain(components)
        data = {
            "group_id": group_id,
            "messages": message.to_dict(),
        }
        self.logger.info_msg(f"发送消息: {data}")
        return await self._call_api("send_group_forward_msg", data)
    async def send_private_forward_msg(self,user_id: int, components: Union[str, list[Union[MessageComponent, str]]]):
        """
        发送私聊合并转发消息
        :param user_id:
        :param components:
        :return:
        """
        # 如果是字符串，将其包装为 [Text(str)]
        if isinstance(components, str):
            components = [Text(components)]
        if not isinstance(components,list):
            components = [components]
        else:
            components = [
                Text(component) if isinstance(component, str) else component
                for component in components
            ]

        message = MessageChain(components)
        data = {
            "user_id": user_id,
            "messages": message.to_dict(),
        }
        self.logger.info_msg(f"发送消息: {data}")
        return await self._call_api("send_private_forward_msg", data)

    async def get_msg(self, message_id: int):
        """
        获取历史消息，返回事件对象
        :param message_id:
        :return:
        """
        source_msg = await self._call_api("get_msg", {"message_id": message_id})
        if not isinstance(source_msg, dict) or not isinstance(source_msg.get("data"), dict):
            return None
        if source_msg["data"].get("post_type") is None:
            source_msg["data"]["post_type"] = "message"
        if source_msg["data"].get("sub_type") is None:
            source_msg["data"]["sub_type"] = "normal"
        if source_msg["data"].get("font") is None:
            source_msg["data"]["font"] = 0
        if source_msg["data"].get("user_id") is None:
            source_msg["data"]["user_id"] = source_msg["data"]["sender"]["user_id"]
        if source_msg["data"].get("group_id") is None:
            source_msg["data"]["group_id"] = 0
        event_obj = EventFactory.create_event(source_msg['data'])
        if hasattr(event_obj,"processed_message"):
            if event_obj.processed_message==[]:
                event_obj.processed_message=parse_message_2processed_message(event_obj.message)
        return event_obj
    async def get_forward_msg(self, message_id: str):
        source_msg = await self._call_api("get_forward_msg", {"id": message_id})
        return source_msg
    """
    撤回、禁言等群管类
    """
    async def recall(self, message_id: int):
        """
        撤回消息
        :param message_id:
        :return:
        """
        return await self._call_api("delete_msg", {"message_id": message_id})

    async def send_like(self,user_id):
        """
        发送点赞
        :param user_id:
        :return:
        """
        return await self._call_api("send_like", {"user_id": user_id,"times":10})

    """
    私聊相关
    """
    async def get_friend_list(self):
        """
        获取好友列表
        :return:
        """
        return await self._call_api("get_friend_list", {"no_cache": False})

    async def delete_friend(self,user_id):
        """
        删除好友
        :param user_id:
        :return:
        """
        #删好友
        return await self._call_api("delete_friend", {"user_id":user_id})
    async def handle_friend_request(self,flag: str,approve: bool,remark: str):
        """
        处理好友请求
        :param flag:
        :param approve:
        :param remark:
        :return:
        """
        return await self._call_api("set_friend_add_request", {"flag":flag,"approve":approve,"remark":remark})
    async def set_friend_remark(self,user_id: int,remark: str):
        """
        设置好友备注
        :param user_id:
        :param remark:
        :return:
        """
        return await self._call_api("set_friend_remark", {"user_id":user_id,"remark":remark})
    async def set_friend_category(self,user_id: int,category_id: int):
        """
        设置好友分组
        :param user_id:
        :param category_id:
        :return:
        """
        data={"user_id":user_id,"category_id":category_id}
        return await self._call_api("set_friend_category", data)


    def _get_info_cache(self):
        cache = getattr(self, "_info_ttl_cache", None)
        if cache is None:
            from developTools.adapters.info_cache import AsyncTTLCache
            cache = AsyncTTLCache(default_ttl=600.0, max_size=5000)
            self._info_ttl_cache = cache
        return cache

    async def _cached_info_lookup(self, cache_key: tuple, no_cache: bool, fetcher):
        from developTools.adapters.info_cache import clone_api_dict, is_ok_api_response
        return await self._get_info_cache().get_or_fetch(
            cache_key,
            fetcher,
            no_cache=no_cache,
            should_cache=is_ok_api_response,
            clone=clone_api_dict,
        )

    async def get_stranger_info(self,user_id: int, no_cache: bool = False):
        """
        获取陌生人信息
        :param user_id:
        :param no_cache:
        :return:
        """
        uid = int(user_id)
        from developTools.adapters.info_cache import is_virtual_user_id
        if is_virtual_user_id(uid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual user skipped"}
        data = {"user_id": uid, "no_cache": no_cache}
        return await self._cached_info_lookup(
            ("stranger_info", uid),
            no_cache,
            lambda: self._call_api("get_stranger_info", data),
        )

    async def set_qq_avatar(self,file: str):
        """
        设置QQ头像
        :param file:
        :return:
        """
        data={"file":file}
        return await self._call_api("set_qq_avatar", data)

    async def friend_poke(self,user_id: int):
        data={"user_id":user_id}
        return await self._call_api("friend_poke", data)

    async def upload_private_file(self,user_id: int,file: str,name: str=None):
        """
        上传私聊文件
        :param user_id:
        :param file:
               "file": "https://www.yujn.cn/api/heisis.php",
                // 本地文件
                // "file": "file://d:\\1.mp4"

                // base64文件
                // "file": "base64://xxxxxxxxxxxxx"
        :param name:
        :return:
        """
        if name is None:
            file_name = os.path.basename(file)
            name = file_name
        data={"user_id":user_id,"file":file,"name":name}
        return await self._call_api("upload_private_file", data)

    """
    群聊相关
    """
    async def get_group_list(self):
        """
        获取群列表
        :return:
        """
        data={"no_cache": False}
        return await self._call_api("get_group_list", data)

    async def get_group_info(self, group_id: int, no_cache: bool = False):
        """
        获取群信息
        :param group_id:
        :param no_cache:
        :return:
        """
        gid = int(group_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual chat skipped"}
        data = {"group_id": gid, "no_cache": no_cache}
        return await self._cached_info_lookup(
            ("group_info", gid),
            no_cache,
            lambda: self._call_api("get_group_info", data),
        )

    async def get_group_member_list(self, group_id: int):
        """
        获取群成员列表
        :param group_id:
        :return:
        """
        gid = int(group_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid):
            return {"status": "failed", "retcode": -1, "data": [], "msg": "virtual chat skipped"}
        data = {"group_id": gid, "no_cache": True}
        res = await self._call_api("get_group_member_list", data)
        if isinstance(res, dict) and res.get("status") == "ok" and isinstance(res.get("data"), list):
            from developTools.adapters.info_cache import clone_api_dict
            cache = self._get_info_cache()
            for member in res["data"]:
                if isinstance(member, dict) and member.get("user_id") is not None:
                    try:
                        uid = int(member["user_id"])
                        cache.set(("group_member_info", gid, uid), clone_api_dict({"status": "ok", "retcode": 0, "data": member}))
                    except (TypeError, ValueError):
                        pass
        return res

    async def get_group_member_info(self, group_id: int, user_id: int, no_cache: bool = False):
        """
        获取群成员信息
        :param group_id:
        :param user_id:
        :param no_cache:
        :return:
        """
        gid, uid = int(group_id), int(user_id)
        from developTools.adapters.info_cache import is_virtual_event
        if is_virtual_event(bot=self, group_id=gid, user_id=uid):
            return {"status": "failed", "retcode": -1, "data": None, "msg": "virtual chat skipped"}
        data = {"group_id": gid, "user_id": uid, "no_cache": no_cache}
        return await self._cached_info_lookup(
            ("group_member_info", gid, uid),
            no_cache,
            lambda: self._call_api("get_group_member_info", data),
        )

    async def group_poke(self,group_id: int,user_id: int):
        """
        群戳一戳
        :param group_id:
        :param user_id:
        :return:
        """
        data={"group_id":group_id,"user_id":user_id}
        return await self._call_api("group_poke", data)

    async def set_group_add_request(self,flag: str,approve: bool,reason: str):
        """
        处理加群请求
        :param flag: 请求id
        :param approve:
        :param reason:
        :return:
        """
        data={"flag":flag,"approve":approve,"reason":reason}
        return await self._call_api("set_group_add_request", data)

    async def quit(self,group_id: int):
        """
        退出群聊
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("set_group_leave", data)

    async def set_group_admin(self,group_id: int,user_id: int,enable: bool):
        """
        设置群管理员
        :param group_id:
        :param user_id:
        :param enable: 设置/取消
        :return:
        """
        data={"group_id":group_id,"user_id":user_id,"enable":enable}
        return await self._call_api("set_group_admin", data)

    async def set_group_card(self,group_id: int,user_id: int,card: str):
        """
        设置群名片
        :param group_id:
        :param user_id:
        :param card:
        :return:
        """
        data={"group_id":group_id,"user_id":user_id,"card":card}
        return await self._call_api("set_group_card", data)

    async def mute(self,group_id: int,user_id: int,duration: int):
        """
        禁言群成员
        :param group_id:
        :param user_id:
        :param duration: 秒，0为解除禁言
        :return:
        """
        data={"group_id":group_id,"user_id":user_id,"duration":duration}
        return await self._call_api("set_group_ban", data)

    async def set_group_whole_ban(self,group_id: int,enable: bool):
        """
        设置全员禁言
        :param group_id:
        :param enable:
        :return:
        """
        data={"group_id":group_id,"enable":enable}
        return await self._call_api("set_group_whole_ban", data)

    async def set_group_name(self,group_id: int,group_name: str):
        """
        设置群名称
        :param group_id:
        :param group_name:
        :return:
        """
        data={"group_id":group_id,"group_name":group_name}
        return await self._call_api("set_group_name", data)

    async def set_group_special_title(self,group_id: int,user_id: int,special_title: str):
        """
        设置群头衔
        :param group_id:
        :param user_id:
        :param special_title:
        :return:
        """
        data={"group_id":group_id,"user_id":user_id,"special_title":special_title}
        return await self._call_api("set_group_special_title", data)

    async def set_group_kick(self,group_id: int,user_id: int,reject_add_request: bool=True):
        """
        踢出群成员
        :param group_id:
        :param user_id:
        :param reject_add_request:
        :return:
        """
        data={"group_id":group_id,"user_id":user_id,"reject_add_request":reject_add_request}
        return await self._call_api("set_group_kick", data)

    async def get_group_honor_info(self,group_id: int):
        """
        获取群荣誉信息. 壁画王。
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("get_group_honor_info", data)

    async def get_essence_msg_list(self,group_id: int):
        """
        获取精华消息列表
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("get_essence_msg_list", data)

    async def set_essence_msg(self,message_id: int|str):
        """
        设置精华消息
        :param message_id:
        :return:
        """
        if isinstance(message_id,str):
            message_id=int(message_id)
        data={"message_id":message_id}
        return await self._call_api("set_essence_msg", data)

    async def delete_essence_msg(self,message_id: int):
        """
        删除精华消息
        :param message_id:
        :return:
        """
        data={"message_id":message_id}
        return await self._call_api("delete_essence_msg", data)

    async def get_group_root_files(self,group_id: int):
        """
        获取群根目录文件列表，暂时看不出来有啥用
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("get_group_root_files", data)
    async def upload_group_file(self,group_id: int,file: str,name: str=None):
        """
        上传群文件。传好东西
        :param group_id:
        :param file:
        :param name:
        :return:
        """
        if name is None:
            file_name = os.path.basename(file)
            name = file_name
        data={"group_id":group_id,"file":file,"name":name}
        return await self._call_api("upload_group_file", data)

    async def delete_group_file(self,group_id: int,file_id: str):
        """
        删除群文件。那个id是上传的时候给的
        :param group_id:
        :param file_id:
        :return:
        """
        data={"group_id":group_id,"file_id":file_id}
        return await self._call_api("delete_group_file", data)

    async def create_group_file_folder(self,group_id: int,name: str):
        """
        创建群文件夹
        :param group_id:
        :param name:
        :return:
        """
        data={"group_id":group_id,"name":name}
        return await self._call_api("create_group_file_folder", data)

    async def delete_group_folder(self,group_id: int,folder_id: str):
        """
        删除群文件夹
        :param group_id:
        :param folder_id:
        :return:
        """
        data={"group_id":group_id,"folder_id":folder_id}
        return await self._call_api("delete_group_folder", data)

    async def get_group_file_url(self,file_id: str):
        """
        获取群文件下载链接,估计不大好用
        :param file_id:
        :return:
        """
        data={"file_id":file_id}
        return await self._call_api("get_group_file_url", data)

    async def _send_group_notice(self,group_id: int,content: str,image: str):
        """
        发送群公告
        :param group_id:
        :param content:
        :param image:  支持http://, file://, base64://
        :return:
        """
        data={"group_id":group_id,"content":content,"image":image}
        return await self._call_api("_send_group_notice", data)

    async def _get_group_notice(self,group_id: int):
        """
        获取群公告
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("_get_group_notice", data)

    async def get_group_ignore_add_request(self,group_id: int):
        """
        获取群组忽略的加群请求
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("get_group_ignore_add_request", data)

    async def send_group_sign(self,group_id: int):
        """
        发送群签到
        :param group_id:
        :return:
        """
        data={"group_id":group_id}
        return await self._call_api("send_group_sign", data)


    async def get_record(self,file: str,out_format="mp3"):
        data={"file":file,"out_format":out_format}
        return await self._call_api("get_record", data)

    async def get_video(self,url:str,path:str):

        async with httpx.AsyncClient(timeout=200) as client:
            r=await client.get(url)
            with open(path,"wb") as f:
                f.write(r.content)
            return path
    """
    napcat专有接口实现
    """
    async def get_ai_characters(self):
        """
        获取ai声聊所有可用角色
        :return:
        """
        data={
            "group_id": 0,
            "chat_type": 1,
        }
        return await self._call_api("get_ai_characters", data)
    async def get_ai_record(self,group_id: int,character: str,text: str):
        """
        获取ai声音合成的语音
        :param character:
        :param text:
        :return:
        """
        data={
          "group_id": group_id,
          "character": character,
          "text": text,
        }
        return await self._call_api("get_ai_record", data)

# -*- coding: utf-8 -*-
"""
Codex CLI 后端适配层：
优先使用官方常驻双向 JSON-RPC 2.0 协议 `codex app-server --stdio`：
  - thread/start & thread/resume (excludeTurns=True)
  - turn/start（支持 text + localImage）
  - turn/steer（运行中途实时纠偏）
  - turn/interrupt（优雅打断并保留会话历史）
  - 双向 ServerRequest：命令审批、文件变更审批、权限审批、Agent 结构化追问 (requestUserInput)
  - 实时事件流：思考摘要、回复流式分片、命令输出流、文件变更/Diff、精确 Token 统计
若旧版 codex 不支持 app-server，自动降级至 `codex exec --json -`（通过 UTF-8 stdin 传参，避免 Windows 命令行截断与转义破坏）。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

from framework_common.utils.system_logger import get_logger

from ..models import (
    PermissionMode,
    TurnResult,
    canonical_cwd,
    find_executable,
    kill_process_tree,
)

logger = get_logger("cli_bridge.codex")

EventCallback = Callable[[str, Dict[str, Any]], None]
InteractionCallback = Callable[[str, str, Dict[str, Any]], Dict[str, Any]]
SessionIdCallback = Callable[[str, str], None]


class CodexAppServerError(RuntimeError):
    """Codex app-server 协议通信或 RPC 错误。"""


def _mode_to_codex_policy(mode: PermissionMode, full_auto_sandbox: str = "danger-full-access") -> Tuple[str, str]:
    """将统一权限档位映射到 Codex app-server 的 (approvalPolicy, sandbox)。"""
    if mode == "readonly":
        return ("never", "read-only")
    if mode == "ask":
        return ("untrusted", "workspace-write")
    sb = full_auto_sandbox if full_auto_sandbox in ("danger-full-access", "workspace-write") else "danger-full-access"
    return ("never", sb)


def _build_user_inputs(prompt: str, image_paths: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    inputs: List[Dict[str, Any]] = []
    text = (prompt or "").strip()
    if text:
        inputs.append({"type": "text", "text": text})
    for img in image_paths or []:
        if img and os.path.isfile(img):
            inputs.append({"type": "localImage", "path": os.path.abspath(img)})
    if not inputs:
        inputs.append({"type": "text", "text": "请继续。"})
    return inputs


def _is_transport_error(err_msg: str) -> bool:
    """识别 Codex app-server 子进程退出、管道断开或未运行的底层传输错误。"""
    low = (err_msg or "").lower()
    markers = (
        "codex app-server 未运行",
        "codex app-server 进程已退出",
        "codex app-server 连接中断",
        "codex app-server 管道写入失败",
        "broken pipe",
        "epipe",
        "closed file",
        "i/o operation on closed file",
        "errno 32",
        "errno 22",
        "invalid argument",
        "connection reset",
    )
    return any(m in low for m in markers)


def _is_thread_missing_error(err_msg: str) -> bool:
    if _is_transport_error(err_msg):
        return False
    low = (err_msg or "").lower()
    markers = (
        "not found",
        "no rollout",
        "no conversation",
        "unknown thread",
        "invalid thread",
        "does not exist",
        "session not found",
        "missing rollout",
        "provider mismatch",
        "unknown model provider",
        "different provider",
    )
    return any(m in low for m in markers)


def _is_active_writer_error(err_msg: str) -> bool:
    """识别 Codex Rollout 线程被其他进程（如 Codex Desktop / 其他 CLI 实例）占用写入锁的报错。"""
    if _is_transport_error(err_msg):
        return False
    low = (err_msg or "").lower()
    markers = (
        "already has an active writer",
        "active writer",
        "writer lock",
        "already being written",
        "thread is locked",
    )
    return any(m in low for m in markers)


class _TurnTracker:
    """追踪单个正在执行的 Codex app-server Turn 的状态与聚合结果。"""

    def __init__(
        self,
        session_id: str,
        thread_id: str,
        on_event: Optional[EventCallback],
        on_interaction: Optional[InteractionCallback],
    ):
        self.session_id = session_id
        self.thread_id = thread_id
        self.turn_id: str = ""
        self.on_event = on_event
        self.on_interaction = on_interaction
        self.done_event = threading.Event()
        self.start_time = time.time()

        self.status: str = "inProgress"
        self.error: str = ""
        self.model: str = ""
        self.message_chunks: List[str] = []
        self.final_agent_messages: List[str] = []
        self.reasoning_chunks: List[str] = []
        self.reasoning_summaries: List[str] = []
        self.commands_by_id: Dict[str, Dict[str, Any]] = {}
        self.command_order: List[str] = []
        self.files_changed: List[Dict[str, Any]] = []
        self.latest_diff: str = ""
        self.input_tokens: int = 0
        self.output_tokens: int = 0
        self.cached_tokens: int = 0
        self.reasoning_tokens: int = 0
        self.last_activity: float = time.time()

    def emit(self, kind: str, payload: Dict[str, Any]) -> None:
        self.last_activity = time.time()
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception as exc:
                logger.debug(f"[Codex] on_event({kind}) 回调异常: {exc}")


class CodexBackend:
    """
    线程安全的 Codex 后端管理器。
    维护单个常驻 `codex app-server --stdio` 守护进程，按 threadId 路由并发会话事件。
    """

    def __init__(self, executable: str = "codex", full_auto_sandbox: str = "danger-full-access"):
        self._executable_name = executable
        self._full_auto_sandbox = full_auto_sandbox
        self._proc: Optional[subprocess.Popen] = None
        self._proc_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._next_rpc_id = 0
        self._pending_rpcs: Dict[int, concurrent.futures.Future] = {}
        self._initialized = False
        self._app_server_supported: Optional[bool] = None
        self._codex_home: str = ""
        self._user_agent: str = ""
        self._stderr_tail: List[str] = []

        # thread_id -> active _TurnTracker
        self._active_turns_lock = threading.RLock()
        self._active_turns: Dict[str, _TurnTracker] = {}
        # thread_id -> active fallback subprocess (only when using exec --json fallback)
        self._fallback_procs: Dict[str, subprocess.Popen] = {}
        # Track active threads loaded in current app-server instance and their last applied config
        self._loaded_threads: set[str] = set()
        self._loaded_thread_configs: Dict[str, Tuple[Any, ...]] = {}
        self._config_fingerprint: Optional[Tuple[str, str, str]] = None
        self._last_cli_default_model: str = ""
        self._config_dirty: bool = False
        self._on_external_config_changed: Optional[Callable[[str, str], None]] = None
        self._closed = False

    def set_on_external_config_changed(self, cb: Optional[Callable[[str, str], None]]) -> None:
        """注册外部配置（config.toml / auth.json）变更回调，参数为 (old_default_model, new_default_model)。"""
        self._on_external_config_changed = cb

    def resolve_codex_home(self) -> str:
        """定位当前生效的 Codex 配置目录（CODEX_HOME 或 ~/.codex）。"""
        home = (self._codex_home or os.environ.get("CODEX_HOME") or "").strip()
        if home:
            return os.path.abspath(os.path.expanduser(home))
        return os.path.abspath(os.path.expanduser("~/.codex"))

    @staticmethod
    def _hash_file_digest(path: str) -> str:
        """计算配置文件的轻量内容哈希（不暴露密钥原文，且不受 mtime 粒度或原子替换影响）。"""
        if not path or not os.path.isfile(path):
            return ""
        try:
            h = hashlib.blake2b(digest_size=16)
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            return h.hexdigest()
        except OSError:
            return ""

    def _compute_config_fingerprint(self) -> Tuple[str, str, str]:
        home = self.resolve_codex_home()
        cfg_hash = self._hash_file_digest(os.path.join(home, "config.toml"))
        auth_hash = self._hash_file_digest(os.path.join(home, "auth.json"))
        return (home, cfg_hash, auth_hash)

    def get_cli_default_config(self) -> Dict[str, str]:
        """实时读取 ~/.codex/config.toml 中的非敏感默认模型与提供方信息（适配 CC Switch 外部热切）。"""
        home = self.resolve_codex_home()
        cfg_path = os.path.join(home, "config.toml")
        out = {
            "codex_home": home,
            "model": "",
            "model_provider": "",
            "model_reasoning_effort": "",
        }
        if not os.path.isfile(cfg_path):
            return out
        try:
            with open(cfg_path, "r", encoding="utf-8-sig", errors="replace") as f:
                raw = f.read()
        except OSError:
            return out

        data: Dict[str, Any] = {}
        if tomllib is not None:
            try:
                parsed = tomllib.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        if data:
            out["model"] = str(data.get("model") or "").strip()
            out["model_provider"] = str(data.get("model_provider") or "").strip()
            out["model_reasoning_effort"] = str(data.get("model_reasoning_effort") or "").strip()
            return out

        # 兜底正则：仅解析顶层（首个 [section] 之前）的 key = "value"
        top_section = re.split(r"(?m)^\s*\[", raw, maxsplit=1)[0]
        for key in ("model", "model_provider", "model_reasoning_effort"):
            m = re.search(rf'(?m)^\s*{key}\s*=\s*["\']([^"\']+)["\']', top_section)
            if m:
                out[key] = m.group(1).strip()
        return out

    def reload_if_config_changed(self, force: bool = False) -> Tuple[bool, str, str]:
        """
        检测 ~/.codex/config.toml 或 auth.json 是否被外部工具（如 CC Switch）修改。
        若已变更且当前无运行中的 Turn，自动重启常驻 codex app-server 以加载最新模型与凭据；
        若正有 Turn 运行中，则标记脏状态，待空闲后立即重载。
        返回 (reloaded, old_default_model, new_default_model)。
        """
        notify_args: Optional[Tuple[str, str]] = None
        cur_cfg = self.get_cli_default_config()
        new_model = cur_cfg.get("model", "")
        with self._proc_lock:
            cur_fp = self._compute_config_fingerprint()
            changed = bool(
                force
                or self._config_dirty
                or (self._config_fingerprint is not None and cur_fp != self._config_fingerprint)
            )
            if not changed:
                if self._config_fingerprint is None:
                    self._config_fingerprint = cur_fp
                    self._last_cli_default_model = new_model
                return False, self._last_cli_default_model, new_model

            with self._active_turns_lock:
                has_active = bool(self._active_turns)
            if has_active and not force:
                self._config_dirty = True
                return False, self._last_cli_default_model, new_model

            old_model = self._last_cli_default_model
            was_running = self._proc is not None and self._proc.poll() is None
            if was_running or force:
                logger.info(
                    f"[Codex] 检测到外部配置变更（{old_model or '默认'} -> {new_model or '默认'}），"
                    "正在自动重启常驻 app-server 以加载最新配置..."
                )
                self._teardown_proc_locked()
            self._config_fingerprint = cur_fp
            self._last_cli_default_model = new_model
            self._config_dirty = False
            if old_model != new_model or force:
                notify_args = (old_model, new_model)

        if notify_args and self._on_external_config_changed:
            try:
                self._on_external_config_changed(notify_args[0], notify_args[1])
            except Exception as exc:
                logger.debug(f"[Codex] on_external_config_changed 回调异常: {exc}")
        return True, (notify_args[0] if notify_args else new_model), new_model

    def resolve_binary(self) -> Optional[str]:
        return find_executable(self._executable_name)

    def probe_info(self) -> Dict[str, Any]:
        exe = self.resolve_binary()
        if not exe:
            return {"available": False, "executable": None, "version": "", "app_server_running": False}
        version = ""
        try:
            p = subprocess.run(
                [exe, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            version = (p.stdout or p.stderr or "").strip().splitlines()[0] if (p.stdout or p.stderr) else ""
        except Exception:
            pass
        running = bool(self._proc is not None and self._proc.poll() is None and self._initialized)
        return {
            "available": True,
            "executable": exe,
            "version": version,
            "app_server_running": running,
            "protocol": "app-server-jsonrpc" if self._app_server_supported is not False else "exec-json",
        }

    # ------------------------------------------------------------------
    # App-Server 生命周期管理
    # ------------------------------------------------------------------

    def _is_app_server_alive(self) -> bool:
        proc = self._proc
        if proc is None or not self._initialized:
            return False
        if proc.poll() is not None:
            return False
        if proc.stdin is None or getattr(proc.stdin, "closed", False):
            return False
        return True

    def _ensure_app_server(self) -> bool:
        """确保常驻 codex app-server --stdio 运行且已完成 initialize 握手；若外部配置变更则自动重启重载。"""
        # 每次使用前先检测 ~/.codex/config.toml 与 auth.json 是否被 CC Switch 等外部工具更新
        self.reload_if_config_changed(force=False)

        with self._proc_lock:
            if self._closed:
                self._closed = False
            if self._app_server_supported is False:
                return False
            if self._is_app_server_alive():
                return True

            self._teardown_proc_locked()
            exe = self.resolve_binary()
            if not exe:
                raise CodexAppServerError(f"未在系统 PATH 中找到 `{self._executable_name}` 可执行命令")

            kwargs: Dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
                "cwd": canonical_cwd(os.getcwd()),
            }
            if os.name != "nt":
                kwargs["start_new_session"] = True

            try:
                proc = subprocess.Popen([exe, "app-server", "--stdio"], **kwargs)
            except Exception as exc:
                logger.warning(f"[Codex] 启动 app-server 失败，将降级到 exec --json: {exc}")
                self._app_server_supported = False
                return False

            self._proc = proc
            self._initialized = False
            self._loaded_threads.clear()
            self._loaded_thread_configs.clear()
            self._stderr_tail.clear()

            threading.Thread(target=self._stdout_loop, args=(proc,), name="codex-app-stdout", daemon=True).start()
            threading.Thread(target=self._stderr_loop, args=(proc,), name="codex-app-stderr", daemon=True).start()

            try:
                init_res = self._rpc_call(
                    "initialize",
                    {
                        "clientInfo": {"name": "eridanus-cli-bridge", "version": "2.0.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                    timeout=20.0,
                )
                self._user_agent = str((init_res or {}).get("userAgent") or "")
                self._codex_home = str((init_res or {}).get("codexHome") or "")
                self._config_fingerprint = self._compute_config_fingerprint()
                self._last_cli_default_model = self.get_cli_default_config().get("model", "")
                self._config_dirty = False
                self._rpc_notify("initialized", {})
                self._initialized = True
                self._app_server_supported = True
                logger.info(f"[Codex] 常驻 app-server 就绪: {self._user_agent or 'codex app-server'}")
                return True
            except Exception as exc:
                tail = "\n".join(self._stderr_tail[-6:])
                logger.warning(f"[Codex] app-server 握手失败，将降级到 exec --json: {exc} | stderr={tail}")
                self._teardown_proc_locked()
                if "unrecognized subcommand" in tail.lower() or "unknown command" in tail.lower():
                    self._app_server_supported = False
                return False

    def _teardown_proc_locked(self) -> None:
        proc = self._proc
        was_initialized = self._initialized
        self._proc = None
        self._initialized = False
        self._loaded_threads.clear()
        self._loaded_thread_configs.clear()
        if proc is not None:
            rc = proc.poll()
            if was_initialized and not self._closed and rc is not None:
                tail = " | ".join(self._stderr_tail[-4:])
                logger.warning(f"[Codex] app-server 进程意外退出 (rc={rc}): {tail or '无 stderr 输出'}")
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            kill_process_tree(proc)

        # 失败所有挂起中的 RPC Future
        with self._rpc_lock:
            pending = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(CodexAppServerError("Codex app-server 进程已退出"))

        # 唤醒所有等待完成的 Turn
        with self._active_turns_lock:
            trackers = list(self._active_turns.values())
            self._active_turns.clear()
        for tr in trackers:
            if not tr.done_event.is_set():
                tr.status = "failed"
                tr.error = tr.error or "Codex app-server 连接中断"
                tr.done_event.set()

    def close(self) -> None:
        with self._proc_lock:
            self._closed = True
            self._teardown_proc_locked()
        with self._active_turns_lock:
            procs = list(self._fallback_procs.values())
            self._fallback_procs.clear()
        for p in procs:
            kill_process_tree(p)

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 底层传输
    # ------------------------------------------------------------------

    def _write_json(self, obj: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None or getattr(proc.stdin, "closed", False):
            if proc is not None:
                with self._proc_lock:
                    if self._proc is proc:
                        self._teardown_proc_locked()
            raise CodexAppServerError("Codex app-server 未运行")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        try:
            with self._write_lock:
                proc.stdin.write(line)
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            with self._proc_lock:
                if self._proc is proc:
                    self._teardown_proc_locked()
            raise CodexAppServerError(f"Codex app-server 管道写入失败: {exc}") from exc

    def _rpc_call(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Any:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._rpc_lock:
            self._next_rpc_id += 1
            rid = self._next_rpc_id
            self._pending_rpcs[rid] = fut
        try:
            self._write_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception as exc:
            with self._rpc_lock:
                self._pending_rpcs.pop(rid, None)
            raise CodexAppServerError(f"发送 RPC `{method}` 失败: {exc}") from exc

        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            with self._rpc_lock:
                self._pending_rpcs.pop(rid, None)
            raise CodexAppServerError(f"RPC `{method}` 超时 ({timeout}s)") from exc

    def _rpc_notify(self, method: str, params: Dict[str, Any]) -> None:
        self._write_json({"jsonrpc": "2.0", "method": method, "params": params})

    def _rpc_respond(self, request_id: Any, result: Optional[Dict[str, Any]] = None, error: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result if result is not None else {}
        self._write_json(payload)

    def _stderr_loop(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                s = line.rstrip()
                if s:
                    self._stderr_tail.append(s)
                    if len(self._stderr_tail) > 80:
                        self._stderr_tail = self._stderr_tail[-80:]
        except Exception:
            pass

    def _stdout_loop(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is None:
                return
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_message(msg)
        except Exception as exc:
            logger.debug(f"[Codex] stdout 读取循环退出: {exc}")
        finally:
            with self._proc_lock:
                if self._proc is proc:
                    self._teardown_proc_locked()

    def _dispatch_message(self, msg: Dict[str, Any]) -> None:
        has_method = "method" in msg
        has_id = "id" in msg and msg.get("id") is not None

        # 1. Response to our ClientRequest
        if not has_method and has_id:
            rid = msg["id"]
            with self._rpc_lock:
                fut = self._pending_rpcs.pop(rid, None)
            if fut and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_text = err.get("message") if isinstance(err, dict) else str(err)
                    fut.set_exception(CodexAppServerError(str(err_text or err)))
                else:
                    fut.set_result(msg.get("result"))
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. ServerRequest (requires response from us!) -> run in worker thread so stdout loop never blocks!
        if has_method and has_id:
            threading.Thread(
                target=self._handle_server_request,
                args=(msg["id"], method, params),
                daemon=True,
                name=f"codex-sreq-{msg['id']}",
            ).start()
            return

        # 3. ServerNotification
        if has_method:
            self._handle_notification(method, params)

    def _get_tracker(self, thread_id: Optional[str]) -> Optional[_TurnTracker]:
        if not thread_id:
            return None
        with self._active_turns_lock:
            return self._active_turns.get(str(thread_id))

    def _handle_server_request(self, rpc_id: Any, method: str, params: Dict[str, Any]) -> None:
        thread_id = str(params.get("threadId") or "")
        tracker = self._get_tracker(thread_id)
        try:
            if tracker and tracker.on_interaction:
                resp = tracker.on_interaction(str(rpc_id), method, params)
                self._rpc_respond(rpc_id, result=resp)
                return

            # 无交互回调时的安全默认响应
            if method in ("item/commandExecution/requestApproval", "execCommandApproval", "item/fileChange/requestApproval", "applyPatchApproval"):
                self._rpc_respond(rpc_id, result={"decision": "decline"})
            elif method == "item/permissions/requestApproval":
                self._rpc_respond(rpc_id, result={"permissions": {}, "scope": "turn"})
            elif method == "item/tool/requestUserInput":
                self._rpc_respond(rpc_id, result={"answers": {}})
            else:
                self._rpc_respond(rpc_id, error={"code": -32601, "message": f"Unsupported server request: {method}"})
        except Exception as exc:
            logger.warning(f"[Codex] 处理 ServerRequest `{method}` 失败: {exc}")
            try:
                if method in ("item/commandExecution/requestApproval", "execCommandApproval", "item/fileChange/requestApproval", "applyPatchApproval"):
                    self._rpc_respond(rpc_id, result={"decision": "cancel"})
                elif method == "item/tool/requestUserInput":
                    self._rpc_respond(rpc_id, result={"answers": {}})
                else:
                    self._rpc_respond(rpc_id, error={"code": -32000, "message": str(exc)})
            except Exception:
                pass

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        thread_id = str(params.get("threadId") or "")
        if not thread_id and isinstance(params.get("thread"), dict):
            thread_id = str(params["thread"].get("id") or "")
        tracker = self._get_tracker(thread_id)
        if not tracker:
            return

        if method == "turn/started":
            turn = params.get("turn") or {}
            tid = str(turn.get("id") or "")
            if tid:
                tracker.turn_id = tid
            tracker.emit("turn_started", {"thread_id": thread_id, "turn_id": tracker.turn_id})
            return

        if method == "thread/status/changed":
            st = params.get("status") or {}
            tracker.emit("status", {"status": st})
            return

        if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            delta = str(params.get("delta") or "")
            if delta:
                tracker.reasoning_chunks.append(delta)
                tracker.emit("reasoning_delta", {"delta": delta, "item_id": params.get("itemId", "")})
            return

        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                tracker.message_chunks.append(delta)
                tracker.emit("message_delta", {"delta": delta, "item_id": params.get("itemId", "")})
            return

        if method == "item/commandExecution/outputDelta":
            delta = str(params.get("delta") or "")
            item_id = str(params.get("itemId") or "")
            if delta:
                entry = tracker.commands_by_id.setdefault(item_id, {"id": item_id, "command": "", "output": "", "status": "running", "exit_code": None})
                entry["output"] = (entry.get("output", "") + delta)[-8000:]
                tracker.emit("command_output", {"item_id": item_id, "delta": delta})
            return

        if method in ("item/fileChange/outputDelta", "item/fileChange/patchUpdated"):
            tracker.emit("file_change", {
                "item_id": str(params.get("itemId") or ""),
                "delta": str(params.get("delta") or params.get("patch") or ""),
            })
            return

        if method == "turn/diff/updated":
            diff_text = str(params.get("diff") or "")
            if diff_text:
                tracker.latest_diff = diff_text
                tracker.emit("diff_updated", {"diff": diff_text[:30000]})
            return

        if method == "turn/plan/updated":
            tracker.emit("plan_updated", {
                "explanation": params.get("explanation") or "",
                "plan": params.get("plan") or [],
            })
            return

        if method == "item/started":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or "")
            if itype == "commandExecution":
                cmd = str(item.get("command") or "")
                cwd = str(item.get("cwd") or "")
                entry = {"id": iid, "command": cmd, "cwd": cwd, "output": "", "status": "running", "exit_code": None}
                tracker.commands_by_id[iid] = entry
                if iid and iid not in tracker.command_order:
                    tracker.command_order.append(iid)
                tracker.emit("command_start", {"item_id": iid, "command": cmd, "cwd": cwd})
            elif itype == "fileChange":
                changes = item.get("changes") or []
                tracker.emit("file_change", {"item_id": iid, "status": "started", "changes": changes})
            return

        if method == "item/completed":
            item = params.get("item") or {}
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or "")
            if itype == "reasoning":
                summary = item.get("summary") or []
                text = "\n".join(str(x) for x in summary if x).strip()
                if text:
                    tracker.reasoning_summaries.append(text)
                    tracker.emit("reasoning_done", {"item_id": iid, "text": text})
            elif itype == "agentMessage":
                text = str(item.get("text") or "").strip()
                if text:
                    tracker.final_agent_messages.append(text)
                    tracker.emit("message_done", {"item_id": iid, "text": text})
            elif itype == "commandExecution":
                cmd = str(item.get("command") or "")
                agg = str(item.get("aggregatedOutput") or "")
                exit_code = item.get("exitCode")
                status = str(item.get("status") or "completed")
                entry = tracker.commands_by_id.setdefault(iid, {"id": iid, "command": cmd, "output": "", "status": status, "exit_code": exit_code})
                if cmd:
                    entry["command"] = cmd
                if agg:
                    entry["output"] = agg[-8000:]
                entry["exit_code"] = exit_code
                entry["status"] = status
                if iid and iid not in tracker.command_order:
                    tracker.command_order.append(iid)
                tracker.emit("command_done", {
                    "item_id": iid,
                    "command": entry["command"],
                    "exit_code": exit_code,
                    "status": status,
                    "output_tail": entry["output"][-1200:],
                })
            elif itype == "fileChange":
                changes = item.get("changes") or []
                for ch in changes:
                    if isinstance(ch, dict):
                        tracker.files_changed.append({
                            "path": str(ch.get("path") or ""),
                            "kind": ch.get("kind") or "update",
                            "diff": str(ch.get("diff") or "")[:6000],
                        })
                tracker.emit("file_change", {"item_id": iid, "status": str(item.get("status") or "completed"), "changes": changes})
            return

        if method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage") or {}
            last = tu.get("last") or tu.get("total") or {}
            in_tok = int(last.get("inputTokens") or 0)
            out_tok = int(last.get("outputTokens") or 0)
            cached = int(last.get("cachedInputTokens") or 0)
            reasoning_tok = int(last.get("reasoningOutputTokens") or 0)
            if in_tok or out_tok:
                tracker.input_tokens = in_tok
                tracker.output_tokens = out_tok
                tracker.cached_tokens = cached
                tracker.reasoning_tokens = reasoning_tok
                tracker.emit("token_usage", {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cached_tokens": cached,
                    "reasoning_tokens": reasoning_tok,
                    "total_tokens": in_tok + out_tok,
                    "model_context_window": tu.get("modelContextWindow"),
                })
            return

        if method == "error":
            err = params.get("error") or {}
            err_msg = err.get("message") if isinstance(err, dict) else str(err or params)
            will_retry = bool(params.get("willRetry", False))
            if will_retry:
                tracker.emit("retry_warning", {"message": err_msg})
            else:
                tracker.error = err_msg
                tracker.emit("error", {"message": err_msg})
            return

        if method == "turn/completed":
            turn = params.get("turn") or {}
            tid = str(turn.get("id") or "")
            if tracker.turn_id and tid and tid != tracker.turn_id:
                return
            tracker.status = str(turn.get("status") or "completed")
            err = turn.get("error")
            if err:
                tracker.error = err.get("message") if isinstance(err, dict) else str(err)
            # 兜底提取 turn.items 中的最终 agentMessage
            if not tracker.final_agent_messages:
                for it in turn.get("items") or []:
                    if isinstance(it, dict) and it.get("type") == "agentMessage" and it.get("text"):
                        tracker.final_agent_messages.append(str(it["text"]).strip())
            tracker.done_event.set()
            return

    # ------------------------------------------------------------------
    # 对外高层接口：模型列表、执行轮次、运行中纠偏、优雅中断
    # ------------------------------------------------------------------

    def list_models(self) -> List[Dict[str, Any]]:
        if not self._ensure_app_server():
            cli_cfg = self.get_cli_default_config()
            cfg_model = cli_cfg.get("model", "")
            if cfg_model:
                return [{
                    "id": cfg_model,
                    "display_name": cfg_model,
                    "is_default": True,
                    "default_reasoning_effort": cli_cfg.get("model_reasoning_effort", ""),
                    "supported_reasoning_efforts": [],
                }]
            return []
        cli_cfg = self.get_cli_default_config()
        cfg_model = cli_cfg.get("model", "")
        cfg_effort = cli_cfg.get("model_reasoning_effort", "")
        try:
            res = self._rpc_call("model/list", {}, timeout=12.0)
            items = (res or {}).get("data") or (res or {}).get("models") or []
            out = []
            for m in items:
                if isinstance(m, dict):
                    raw_efforts = m.get("supportedReasoningEfforts") or []
                    supported_efforts: List[Dict[str, str]] = []
                    for ef in raw_efforts:
                        if isinstance(ef, dict):
                            val = str(ef.get("reasoningEffort") or ef.get("effort") or "").strip()
                            if val:
                                supported_efforts.append({
                                    "effort": val,
                                    "description": str(ef.get("description") or "").strip(),
                                })
                        elif isinstance(ef, str) and ef.strip():
                            supported_efforts.append({"effort": ef.strip(), "description": ""})
                    out.append({
                        "id": str(m.get("id") or m.get("model") or m.get("slug") or ""),
                        "display_name": str(m.get("displayName") or m.get("id") or m.get("model") or ""),
                        "is_default": bool(m.get("isDefault", False)),
                        "default_reasoning_effort": str(m.get("defaultReasoningEffort") or "").strip(),
                        "supported_reasoning_efforts": supported_efforts,
                    })
            out = [x for x in out if x["id"]]
            if cfg_model:
                matched = next((x for x in out if x["id"] == cfg_model), None)
                if matched:
                    for x in out:
                        x["is_default"] = (x["id"] == cfg_model)
                    out.sort(key=lambda x: 0 if x["id"] == cfg_model else 1)
                else:
                    for x in out:
                        x["is_default"] = False
                    out.insert(0, {
                        "id": cfg_model,
                        "display_name": cfg_model,
                        "is_default": True,
                        "default_reasoning_effort": cfg_effort,
                        "supported_reasoning_efforts": [],
                    })
            return out
        except Exception as exc:
            logger.debug(f"[Codex] model/list 失败: {exc}")
            if cfg_model:
                return [{
                    "id": cfg_model,
                    "display_name": cfg_model,
                    "is_default": True,
                    "default_reasoning_effort": cfg_effort,
                    "supported_reasoning_efforts": [],
                }]
            return []

    def steer_turn(
        self,
        thread_id: str,
        prompt: str,
        image_paths: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        """对正在运行中的 Codex Turn 实时注入纠偏指令（turn/steer）。"""
        tracker = self._get_tracker(thread_id)
        if not tracker or tracker.done_event.is_set():
            return False, "当前会话没有正在运行中的 Codex 任务"
        if not tracker.turn_id:
            # 等待最多 3 秒拿到 turn_id
            t0 = time.time()
            while not tracker.turn_id and time.time() - t0 < 3.0 and not tracker.done_event.is_set():
                time.sleep(0.05)
        if not tracker.turn_id:
            return False, "当前任务尚未初始化完成，请稍后再试"

        try:
            self._rpc_call(
                "turn/steer",
                {
                    "threadId": thread_id,
                    "expectedTurnId": tracker.turn_id,
                    "input": _build_user_inputs(prompt, image_paths),
                },
                timeout=15.0,
            )
            tracker.emit("steered", {"prompt": prompt, "turn_id": tracker.turn_id})
            return True, "已将补充指令实时注入当前执行中的 Codex 任务"
        except Exception as exc:
            return False, f"中途纠偏失败: {exc}"

    def interrupt_turn(self, thread_id: str) -> Tuple[bool, str]:
        """优雅中断当前运行中的 Codex Turn（保留线程记忆，不硬杀整个守护进程）。"""
        with self._active_turns_lock:
            tracker = self._active_turns.get(thread_id)
            fb_proc = self._fallback_procs.get(thread_id)

        if fb_proc is not None:
            kill_process_tree(fb_proc)
            return True, "已终止 Codex 执行进程"

        if not tracker or tracker.done_event.is_set():
            return False, "当前没有正在运行中的 Codex 任务"

        if tracker.turn_id and self._proc is not None and self._proc.poll() is None:
            try:
                self._rpc_call(
                    "turn/interrupt",
                    {"threadId": thread_id, "turnId": tracker.turn_id},
                    timeout=10.0,
                )
                return True, "已发送优雅中断信号，正在保存当前会话状态..."
            except Exception as exc:
                logger.warning(f"[Codex] turn/interrupt 失败: {exc}")

        tracker.status = "interrupted"
        tracker.error = "用户主动中断"
        tracker.done_event.set()
        return True, "已标记中断当前 Codex 任务"

    def run_turn(
        self,
        session_id: str,
        prompt: str,
        cwd: str,
        mode: PermissionMode = "full-auto",
        model: str = "",
        reasoning_effort: str = "",
        remote_thread_id: str = "",
        image_paths: Optional[List[str]] = None,
        developer_instructions: str = "",
        timeout: float = 900.0,
        auto_fallback_on_resume_error: bool = True,
        on_event: Optional[EventCallback] = None,
        on_interaction: Optional[InteractionCallback] = None,
        on_session_id: Optional[SessionIdCallback] = None,
    ) -> TurnResult:
        """执行一轮完整的 Codex 对话（优先 app-server，失败自动降级 exec --json）。"""
        norm_cwd = canonical_cwd(cwd)
        if not os.path.isdir(norm_cwd):
            norm_cwd = canonical_cwd(os.getcwd())
        effort_val = (reasoning_effort or "").strip().lower()

        if self._ensure_app_server():
            res = self._run_turn_app_server(
                session_id=session_id,
                prompt=prompt,
                cwd=norm_cwd,
                mode=mode,
                model=model,
                reasoning_effort=effort_val,
                remote_thread_id=remote_thread_id,
                image_paths=image_paths,
                developer_instructions=developer_instructions,
                timeout=timeout,
                auto_fallback_on_resume_error=auto_fallback_on_resume_error,
                on_event=on_event,
                on_interaction=on_interaction,
                on_session_id=on_session_id,
            )
            if not res.ok and _is_transport_error(res.error):
                # app-server 在执行期间崩溃或管道断开：强制重建常驻进程并重试一次
                tail = " | ".join(self._stderr_tail[-4:])
                logger.warning(f"[Codex] app-server 通信中断，正在重启并重试一次: {res.error} | stderr={tail}")
                with self._proc_lock:
                    self._teardown_proc_locked()
                if self._ensure_app_server():
                    res = self._run_turn_app_server(
                        session_id=session_id,
                        prompt=prompt,
                        cwd=norm_cwd,
                        mode=mode,
                        model=model,
                        reasoning_effort=effort_val,
                        remote_thread_id=remote_thread_id,
                        image_paths=image_paths,
                        developer_instructions=developer_instructions,
                        timeout=timeout,
                        auto_fallback_on_resume_error=auto_fallback_on_resume_error,
                        on_event=on_event,
                        on_interaction=on_interaction,
                        on_session_id=on_session_id,
                    )
            if not res.ok and _is_transport_error(res.error):
                # 重启后 app-server 仍通信异常：无感降级到独立子进程 `codex exec --json -` 兜底完成任务
                tail = " | ".join(self._stderr_tail[-4:])
                logger.warning(f"[Codex] app-server 重启后仍异常，自动降级至 `codex exec --json -`: {res.error} | stderr={tail}")
                return self._run_turn_exec_json_fallback(
                    session_id=session_id,
                    prompt=prompt,
                    cwd=norm_cwd,
                    mode=mode,
                    model=model,
                    reasoning_effort=effort_val,
                    remote_thread_id=remote_thread_id,
                    image_paths=image_paths,
                    timeout=timeout,
                    auto_fallback_on_resume_error=auto_fallback_on_resume_error,
                    on_event=on_event,
                    on_session_id=on_session_id,
                )
            return res

        return self._run_turn_exec_json_fallback(
            session_id=session_id,
            prompt=prompt,
            cwd=norm_cwd,
            mode=mode,
            model=model,
            reasoning_effort=effort_val,
            remote_thread_id=remote_thread_id,
            image_paths=image_paths,
            timeout=timeout,
            auto_fallback_on_resume_error=auto_fallback_on_resume_error,
            on_event=on_event,
            on_session_id=on_session_id,
        )

    def _run_turn_app_server(
        self,
        session_id: str,
        prompt: str,
        cwd: str,
        mode: PermissionMode,
        model: str,
        reasoning_effort: str,
        remote_thread_id: str,
        image_paths: Optional[List[str]],
        developer_instructions: str,
        timeout: float,
        auto_fallback_on_resume_error: bool,
        on_event: Optional[EventCallback],
        on_interaction: Optional[InteractionCallback],
        on_session_id: Optional[SessionIdCallback],
        _retrying_turn_start: bool = False,
    ) -> TurnResult:
        t0 = time.time()
        approval_policy, sandbox_mode = _mode_to_codex_policy(mode, self._full_auto_sandbox)
        thread_id = (remote_thread_id or "").strip()
        cli_default_model = self.get_cli_default_config().get("model", "")
        effective_model = (model or "").strip() or cli_default_model
        active_model = effective_model
        effort_val = (reasoning_effort or "").strip().lower()
        resumed_notice = ""
        desired_cfg = (cwd, approval_policy, sandbox_mode, effective_model, effort_val, self._config_fingerprint)
        skipped_resume = False

        # 1. Start or Resume Thread
        if thread_id:
            if thread_id in self._loaded_threads and self._loaded_thread_configs.get(thread_id) == desired_cfg:
                skipped_resume = True
            else:
                try:
                    resume_params: Dict[str, Any] = {
                        "threadId": thread_id,
                        "cwd": cwd,
                        "approvalPolicy": approval_policy,
                        "sandbox": sandbox_mode,
                        "excludeTurns": True,
                    }
                    if effective_model:
                        resume_params["model"] = effective_model
                    res = self._rpc_call("thread/resume", resume_params, timeout=25.0)
                    active_model = str((res or {}).get("model") or active_model)
                    self._loaded_threads.add(thread_id)
                    self._loaded_thread_configs[thread_id] = desired_cfg
                except Exception as exc:
                    err_str = str(exc)
                    if _is_active_writer_error(err_str):
                        # 原会话 Rollout 已被其他 Codex 进程（如 Codex Desktop / 外部 CLI）持有写入锁：
                        # 优先通过 thread/fork 无损分叉为全新可写线程，100% 保留历史对话上下文。
                        logger.info(f"[Codex] 会话 {thread_id} 存在跨进程写入锁占用，尝试通过 thread/fork 无损接管: {exc}")
                        fork_params: Dict[str, Any] = {
                            "threadId": thread_id,
                            "cwd": cwd,
                            "approvalPolicy": approval_policy,
                            "sandbox": sandbox_mode,
                        }
                        if effective_model:
                            fork_params["model"] = effective_model
                        try:
                            if not self._is_app_server_alive() and not self._ensure_app_server():
                                raise CodexAppServerError("Codex app-server 未运行")
                            fork_res = self._rpc_call("thread/fork", fork_params, timeout=25.0)
                            fork_thread = (fork_res or {}).get("thread") or {}
                            forked_id = str(fork_thread.get("id") or "")
                            if not forked_id:
                                raise CodexAppServerError("thread/fork 未返回有效 thread.id")
                            thread_id = forked_id
                            active_model = str((fork_res or {}).get("model") or fork_thread.get("model") or active_model)
                            self._loaded_threads.add(thread_id)
                            self._loaded_thread_configs[thread_id] = desired_cfg
                            logger.info(f"[Codex] 已无损分叉为可写会话 {thread_id}（保留原对话上下文）")
                        except Exception as fork_exc:
                            if _is_transport_error(str(fork_exc)):
                                # 若 thread/fork 触发 app-server 崩溃，先拉活 app-server 再走新建会话兜底
                                logger.warning(f"[Codex] thread/fork 期间 app-server 异常退出，尝试重启后新建会话: {fork_exc}")
                                with self._proc_lock:
                                    self._teardown_proc_locked()
                                if not self._ensure_app_server():
                                    return TurnResult(
                                        ok=False,
                                        session_id=session_id,
                                        provider="codex",
                                        remote_session_id=thread_id,
                                        status="failed",
                                        error=f"Codex app-server 未运行: {fork_exc}",
                                        duration_sec=time.time() - t0,
                                    )
                            if auto_fallback_on_resume_error:
                                logger.warning(f"[Codex] thread/fork 分叉失败，自动开启全新会话: {fork_exc}")
                                thread_id = ""
                                resumed_notice = "[提示：原 Codex 会话正被其他客户端占用写入锁且无法分叉，已自动开启全新会话]\n\n"
                            else:
                                return TurnResult(
                                    ok=False,
                                    session_id=session_id,
                                    provider="codex",
                                    remote_session_id=thread_id,
                                    status="failed",
                                    error=f"恢复 Codex 会话失败（写入锁冲突且分叉失败）: {fork_exc}",
                                    duration_sec=time.time() - t0,
                                )
                    elif auto_fallback_on_resume_error and _is_thread_missing_error(err_str):
                        logger.info(f"[Codex] 旧会话 {thread_id} 恢复失败，自动新建会话: {exc}")
                        thread_id = ""
                        resumed_notice = "[提示：旧 Codex 会话已过期，已自动开启全新会话]\n\n"
                    else:
                        return TurnResult(
                            ok=False,
                            session_id=session_id,
                            provider="codex",
                            remote_session_id=thread_id,
                            status="failed",
                            error=f"恢复 Codex 会话失败: {exc}",
                            duration_sec=time.time() - t0,
                        )

        if not thread_id:
            if not self._is_app_server_alive() and not self._ensure_app_server():
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="codex",
                    status="failed",
                    error="创建 Codex 会话失败: Codex app-server 未运行",
                    duration_sec=time.time() - t0,
                )
            start_params: Dict[str, Any] = {
                "cwd": cwd,
                "approvalPolicy": approval_policy,
                "sandbox": sandbox_mode,
            }
            if effective_model:
                start_params["model"] = effective_model
            if developer_instructions:
                start_params["developerInstructions"] = developer_instructions
            try:
                res = self._rpc_call("thread/start", start_params, timeout=25.0)
                thread_obj = (res or {}).get("thread") or {}
                thread_id = str(thread_obj.get("id") or "")
                active_model = str((res or {}).get("model") or thread_obj.get("model") or active_model)
                if not thread_id:
                    raise CodexAppServerError("thread/start 未返回有效 thread.id")
                self._loaded_threads.add(thread_id)
                self._loaded_thread_configs[thread_id] = desired_cfg
            except Exception as exc:
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="codex",
                    status="failed",
                    error=f"创建 Codex 会话失败: {exc}",
                    duration_sec=time.time() - t0,
                )

        # 立即持久化 thread_id，即使后续轮次被中断或超时也不会丢失会话上下文！
        if on_session_id:
            try:
                on_session_id(thread_id, active_model)
            except Exception:
                pass

        tracker = _TurnTracker(
            session_id=session_id,
            thread_id=thread_id,
            on_event=on_event,
            on_interaction=on_interaction,
        )
        tracker.model = active_model
        with self._active_turns_lock:
            self._active_turns[thread_id] = tracker

        try:
            turn_params: Dict[str, Any] = {
                "threadId": thread_id,
                "input": _build_user_inputs(prompt, image_paths),
                "cwd": cwd,
                "approvalPolicy": approval_policy,
            }
            if effective_model:
                turn_params["model"] = effective_model
            if effort_val:
                turn_params["effort"] = effort_val

            try:
                turn_resp = self._rpc_call("turn/start", turn_params, timeout=25.0)
            except Exception as start_exc:
                if skipped_resume and not _retrying_turn_start and (_is_thread_missing_error(str(start_exc)) or _is_active_writer_error(str(start_exc))):
                    # 缓存的 loaded_thread 在 app-server 侧已卸载或状态失效，清缓存后重试完整 resume/fork 流程
                    self._loaded_threads.discard(thread_id)
                    self._loaded_thread_configs.pop(thread_id, None)
                    with self._active_turns_lock:
                        if self._active_turns.get(thread_id) is tracker:
                            self._active_turns.pop(thread_id, None)
                    return self._run_turn_app_server(
                        session_id=session_id,
                        prompt=prompt,
                        cwd=cwd,
                        mode=mode,
                        model=model,
                        reasoning_effort=effort_val,
                        remote_thread_id=thread_id,
                        image_paths=image_paths,
                        developer_instructions=developer_instructions,
                        timeout=timeout,
                        auto_fallback_on_resume_error=auto_fallback_on_resume_error,
                        on_event=on_event,
                        on_interaction=on_interaction,
                        on_session_id=on_session_id,
                        _retrying_turn_start=True,
                    )
                raise
            turn_obj = (turn_resp or {}).get("turn") or {}
            if turn_obj.get("id"):
                tracker.turn_id = str(turn_obj["id"])

            finished = tracker.done_event.wait(timeout=max(5.0, float(timeout)))
            if not finished:
                # 优雅超时中断
                self.interrupt_turn(thread_id)
                tracker.done_event.wait(timeout=6.0)
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="codex",
                    remote_session_id=thread_id,
                    turn_id=tracker.turn_id,
                    status="timeout",
                    final_text="".join(tracker.message_chunks).strip(),
                    reasoning_summary="\n".join(tracker.reasoning_summaries),
                    commands_run=[tracker.commands_by_id[k] for k in tracker.command_order if k in tracker.commands_by_id],
                    files_changed=tracker.files_changed,
                    latest_diff=tracker.latest_diff,
                    model=tracker.model,
                    input_tokens=tracker.input_tokens,
                    output_tokens=tracker.output_tokens,
                    cached_tokens=tracker.cached_tokens,
                    reasoning_tokens=tracker.reasoning_tokens,
                    duration_sec=time.time() - t0,
                    error=f"执行超时（超过 {int(timeout)} 秒），已发送中断信号并保留当前会话进度。",
                )

            final_text = "\n\n".join(tracker.final_agent_messages).strip() or "".join(tracker.message_chunks).strip()
            if resumed_notice and final_text:
                final_text = resumed_notice + final_text
            ok = tracker.status == "completed" and not tracker.error
            return TurnResult(
                ok=ok,
                session_id=session_id,
                provider="codex",
                remote_session_id=thread_id,
                turn_id=tracker.turn_id,
                status=tracker.status,
                final_text=final_text,
                reasoning_summary="\n".join(tracker.reasoning_summaries) or "".join(tracker.reasoning_chunks),
                commands_run=[tracker.commands_by_id[k] for k in tracker.command_order if k in tracker.commands_by_id],
                files_changed=tracker.files_changed,
                latest_diff=tracker.latest_diff,
                model=tracker.model,
                input_tokens=tracker.input_tokens,
                output_tokens=tracker.output_tokens,
                cached_tokens=tracker.cached_tokens,
                reasoning_tokens=tracker.reasoning_tokens,
                duration_sec=time.time() - t0,
                error=tracker.error,
            )
        except Exception as exc:
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="codex",
                remote_session_id=thread_id,
                turn_id=tracker.turn_id,
                status="failed",
                error=f"Codex 执行异常: {exc}",
                duration_sec=time.time() - t0,
            )
        finally:
            with self._active_turns_lock:
                if self._active_turns.get(thread_id) is tracker:
                    self._active_turns.pop(thread_id, None)

    # ------------------------------------------------------------------
    # 降级通道：`codex exec --json -`（stdin 传参，零 cmd.exe 长度/转义破坏）
    # ------------------------------------------------------------------

    def _run_turn_exec_json_fallback(
        self,
        session_id: str,
        prompt: str,
        cwd: str,
        mode: PermissionMode,
        model: str,
        reasoning_effort: str,
        remote_thread_id: str,
        image_paths: Optional[List[str]],
        timeout: float,
        auto_fallback_on_resume_error: bool,
        on_event: Optional[EventCallback],
        on_session_id: Optional[SessionIdCallback],
    ) -> TurnResult:
        t0 = time.time()
        exe = self.resolve_binary()
        if not exe:
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="codex",
                status="failed",
                error=f"未找到可执行文件 `{self._executable_name}`",
            )

        is_resume = bool(remote_thread_id)
        effort_val = (reasoning_effort or "").strip().lower()
        cmd = [exe, "exec"]
        if is_resume:
            cmd.append("resume")
        cmd.extend(["--json", "--skip-git-repo-check"])
        if mode == "full-auto":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif mode == "readonly" and not is_resume:
            cmd.extend(["-s", "read-only"])
        elif not is_resume:
            cmd.extend(["-s", "workspace-write"])
        if not is_resume:
            cmd.extend(["-C", cwd])
        if model:
            cmd.extend(["-m", model])
        if effort_val:
            cmd.extend(["-c", f"model_reasoning_effort={effort_val}"])
        for img in image_paths or []:
            if img and os.path.isfile(img):
                cmd.extend(["-i", os.path.abspath(img)])
        if is_resume:
            cmd.append(remote_thread_id)
        cmd.append("-")  # 从 stdin 读取 prompt，彻底规避 Windows 命令行限制

        proc_key = remote_thread_id or f"fb-{uuid.uuid4().hex[:8]}"
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "cwd": cwd,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
        with self._active_turns_lock:
            self._fallback_procs[proc_key] = proc

        captured_tid = remote_thread_id
        agent_messages: List[str] = []
        reasoning_parts: List[str] = []
        commands_run: List[Dict[str, Any]] = []
        files_changed: List[Dict[str, Any]] = []
        event_errors: List[str] = []
        stderr_lines: List[str] = []
        in_tok = out_tok = cached_tok = reasoning_tok = 0

        def _read_err():
            if proc.stderr:
                for ln in proc.stderr:
                    stderr_lines.append(ln.rstrip())

        t_err = threading.Thread(target=_read_err, daemon=True)
        t_err.start()

        try:
            if proc.stdin:
                proc.stdin.write(prompt or "")
                proc.stdin.close()

            deadline = time.time() + max(5.0, float(timeout))
            if proc.stdout:
                for raw_line in proc.stdout:
                    if time.time() > deadline:
                        kill_process_tree(proc)
                        return TurnResult(
                            ok=False,
                            session_id=session_id,
                            provider="codex",
                            remote_session_id=captured_tid,
                            status="timeout",
                            error=f"执行超时（超过 {int(timeout)} 秒）",
                            duration_sec=time.time() - t0,
                        )
                    s = raw_line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    etype = str(ev.get("type") or "")
                    if etype == "thread.started":
                        tid = str(ev.get("thread_id") or "")
                        if tid:
                            captured_tid = tid
                            if on_session_id:
                                on_session_id(tid, model)
                    elif etype == "item.completed":
                        item = ev.get("item") or {}
                        it = str(item.get("type") or "")
                        if it == "agent_message" and item.get("text"):
                            txt = str(item["text"]).strip()
                            agent_messages.append(txt)
                            if on_event:
                                on_event("message_done", {"text": txt})
                        elif it == "reasoning" and item.get("text"):
                            rt = str(item["text"]).strip()
                            reasoning_parts.append(rt)
                            if on_event:
                                on_event("reasoning_done", {"text": rt})
                        elif it in ("command_execution", "commandExecution"):
                            cmd_txt = str(item.get("command") or "")
                            agg = str(item.get("aggregated_output") or item.get("aggregatedOutput") or "")
                            exit_c = item.get("exit_code") if "exit_code" in item else item.get("exitCode")
                            st = str(item.get("status") or "completed")
                            commands_run.append({
                                "id": str(item.get("id") or ""),
                                "command": cmd_txt,
                                "output": agg[-8000:],
                                "exit_code": exit_c,
                                "status": st,
                            })
                            if on_event:
                                on_event("command_done", {
                                    "command": cmd_txt,
                                    "exit_code": exit_c,
                                    "status": st,
                                    "output_tail": agg[-1200:],
                                })
                        elif it in ("file_change", "fileChange"):
                            for ch in item.get("changes") or []:
                                if isinstance(ch, dict):
                                    files_changed.append({
                                        "path": str(ch.get("path") or ""),
                                        "kind": ch.get("kind") or "update",
                                        "diff": str(ch.get("diff") or "")[:6000],
                                    })
                            if on_event:
                                on_event("file_change", {"status": str(item.get("status") or "completed"), "changes": item.get("changes") or []})
                    elif etype in ("error", "turn.failed"):
                        err_obj = ev.get("error") or ev.get("message") or ""
                        err_txt = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                        if err_txt:
                            event_errors.append(err_txt)
                    elif etype == "turn.completed":
                        usage = ev.get("usage") or {}
                        in_tok = int(usage.get("input_tokens") or 0)
                        out_tok = int(usage.get("output_tokens") or 0)
                        cached_tok = int(usage.get("cached_input_tokens") or 0)
                        reasoning_tok = int(usage.get("reasoning_output_tokens") or 0)
                        if on_event and (in_tok or out_tok):
                            on_event("token_usage", {
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "cached_tokens": cached_tok,
                                "reasoning_tokens": reasoning_tok,
                                "total_tokens": in_tok + out_tok,
                            })

            rc = proc.wait(timeout=max(1.0, deadline - time.time()))
            t_err.join(timeout=2.0)
            err_joined = "\n".join(event_errors + stderr_lines).strip()
            if is_resume and rc != 0 and auto_fallback_on_resume_error and (
                _is_thread_missing_error(err_joined) or _is_active_writer_error(err_joined)
            ):
                return self._run_turn_exec_json_fallback(
                    session_id=session_id,
                    prompt=prompt,
                    cwd=cwd,
                    mode=mode,
                    model=model,
                    reasoning_effort=effort_val,
                    remote_thread_id="",
                    image_paths=image_paths,
                    timeout=timeout,
                    auto_fallback_on_resume_error=False,
                    on_event=on_event,
                    on_session_id=on_session_id,
                )

            final_text = "\n\n".join(agent_messages).strip()
            return TurnResult(
                ok=(rc == 0),
                session_id=session_id,
                provider="codex",
                remote_session_id=captured_tid,
                status="completed" if rc == 0 else "failed",
                final_text=final_text,
                reasoning_summary="\n".join(reasoning_parts),
                commands_run=commands_run,
                files_changed=files_changed,
                model=model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cached_tok,
                reasoning_tokens=reasoning_tok,
                duration_sec=time.time() - t0,
                error="" if rc == 0 else (err_joined[:800] or f"Codex 异常退出 (code={rc})"),
            )
        except Exception as exc:
            kill_process_tree(proc)
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="codex",
                remote_session_id=captured_tid,
                status="failed",
                error=f"Codex exec 降级执行失败: {exc}",
                duration_sec=time.time() - t0,
            )
        finally:
            with self._active_turns_lock:
                self._fallback_procs.pop(proc_key, None)

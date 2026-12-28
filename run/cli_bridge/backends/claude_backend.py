# -*- coding: utf-8 -*-
"""
Claude Code CLI 后端适配层：
基于 `--output-format stream-json --verbose` + UTF-8 `stdin` 传参：
  - 首帧 `system/init` 即捕获精确 `session_id` 与模型信息（不再靠正则猜 UUID）
  - 实时捕获 `thinking`、`text`、`tool_use`（Bash / Edit / Write / Read）、`tool_result`
  - 实时监听 `system/api_retry`，遇到上游 5xx 无限重试时主动触发告警与快速熔断，避免假死 15 分钟
  - 解析 `result` 中的精确 Token 与费用信息
  - 完整进程树终止清理，零孤儿 node.exe 进程残留
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from framework_common.utils.system_logger import get_logger

from ..models import (
    CLAUDE_EFFORT_LEVELS,
    PermissionMode,
    TurnResult,
    canonical_cwd,
    find_executable,
    kill_process_tree,
)

logger = get_logger("cli_bridge.claude")

EventCallback = Callable[[str, Dict[str, Any]], None]
SessionIdCallback = Callable[[str, str], None]


def _is_claude_session_missing(text: str) -> bool:
    low = (text or "").lower()
    markers = (
        "no conversation found",
        "session not found",
        "invalid session",
        "could not find session",
        "does not match any session",
        "unknown session",
    )
    return any(m in low for m in markers)


class ClaudeBackend:
    """线程安全的 Claude Code CLI stream-json 执行后端。"""

    def __init__(self, executable: str = "claude", max_api_retries: int = 6):
        self._executable_name = executable
        self._max_api_retries = max(2, int(max_api_retries or 6))
        self._lock = threading.RLock()
        self._active_procs: Dict[str, subprocess.Popen] = {}
        self._interrupted_keys: set[str] = set()

    def resolve_binary(self) -> Optional[str]:
        return find_executable(self._executable_name)

    def probe_info(self) -> Dict[str, Any]:
        exe = self.resolve_binary()
        if not exe:
            return {"available": False, "executable": None, "version": "", "logged_in": False}
        version = ""
        logged_in = False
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
        try:
            pa = subprocess.run(
                [exe, "auth", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if pa.returncode == 0 and pa.stdout.strip().startswith("{"):
                info = json.loads(pa.stdout.strip())
                logged_in = bool(info.get("loggedIn", False))
        except Exception:
            pass
        return {
            "available": True,
            "executable": exe,
            "version": version,
            "logged_in": logged_in,
            "protocol": "stream-json",
        }

    def interrupt_turn(self, session_id: str) -> Tuple[bool, str]:
        with self._lock:
            proc = self._active_procs.get(session_id)
            if proc is None or proc.poll() is not None:
                return False, "当前没有正在运行中的 Claude 任务"
            self._interrupted_keys.add(session_id)
        kill_process_tree(proc)
        return True, "已终止当前运行中的 Claude 任务"

    def close(self) -> None:
        with self._lock:
            procs = list(self._active_procs.values())
            self._active_procs.clear()
        for p in procs:
            kill_process_tree(p)

    def run_turn(
        self,
        session_id: str,
        prompt: str,
        cwd: str,
        mode: PermissionMode = "full-auto",
        model: str = "",
        reasoning_effort: str = "",
        remote_session_id: str = "",
        image_paths: Optional[List[str]] = None,
        append_system_prompt: str = "",
        timeout: float = 900.0,
        max_api_retries: Optional[int] = None,
        auto_fallback_on_resume_error: bool = True,
        on_event: Optional[EventCallback] = None,
        on_session_id: Optional[SessionIdCallback] = None,
    ) -> TurnResult:
        t0 = time.time()
        exe = self.resolve_binary()
        if not exe:
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="claude",
                status="failed",
                error=f"未在系统 PATH 中找到 `{self._executable_name}` 可执行命令",
            )

        norm_cwd = canonical_cwd(cwd)
        if not os.path.isdir(norm_cwd):
            norm_cwd = canonical_cwd(os.getcwd())

        retry_limit = max(2, int(max_api_retries if max_api_retries is not None else self._max_api_retries))
        is_resume = bool((remote_session_id or "").strip())

        cmd = [
            exe,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if mode == "full-auto":
            cmd.append("--dangerously-skip-permissions")
        elif mode == "readonly":
            cmd.extend(["--permission-mode", "plan", "--tools", "Read,Glob,Grep,WebSearch,WebFetch"])
        else:
            # ask / safe headless mode: 允许编辑但在无法交互审批时自动拒绝危险命令而非无限阻塞
            cmd.extend(["--permission-mode", "acceptEdits", "--permission-prompts", "none"])

        if model:
            cmd.extend(["--model", model])
        effort_val = (reasoning_effort or "").strip().lower()
        if effort_val in CLAUDE_EFFORT_LEVELS:
            cmd.extend(["--effort", effort_val])
        if is_resume:
            cmd.extend(["--resume", remote_session_id.strip()])
        if append_system_prompt and not is_resume:
            cmd.extend(["--append-system-prompt", append_system_prompt])

        full_prompt = (prompt or "").strip()
        img_notes = []
        for img in image_paths or []:
            if img and os.path.isfile(img):
                img_notes.append(f"[附带本地图片，请使用 Read 工具查看: {os.path.abspath(img)}]")
        if img_notes:
            full_prompt = (full_prompt + "\n\n" + "\n".join(img_notes)).strip()
        if not full_prompt:
            full_prompt = "请继续。"

        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "cwd": norm_cwd,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True

        with self._lock:
            self._interrupted_keys.discard(session_id)

        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except Exception as exc:
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="claude",
                status="failed",
                error=f"启动 Claude CLI 失败: {exc}",
                duration_sec=time.time() - t0,
            )

        with self._lock:
            self._active_procs[session_id] = proc

        captured_sid = remote_session_id.strip()
        active_model = model or ""
        text_parts: List[str] = []
        result_text: str = ""
        reasoning_parts: List[str] = []
        commands_by_id: Dict[str, Dict[str, Any]] = {}
        command_order: List[str] = []
        files_changed: List[Dict[str, Any]] = []
        stderr_lines: List[str] = []
        in_tok = out_tok = cached_tok = 0
        cost_usd = 0.0
        is_error_result = False
        retry_aborted_msg = ""
        timed_out = False

        def emit(kind: str, payload: Dict[str, Any]) -> None:
            if on_event:
                try:
                    on_event(kind, payload)
                except Exception:
                    pass

        def _read_stderr() -> None:
            if proc.stderr:
                for ln in proc.stderr:
                    s = ln.rstrip()
                    if s:
                        stderr_lines.append(s)

        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_err.start()

        # 超时看门狗线程：即使 stdout 无输出阻塞在 readline，也能准点杀掉进程树
        watchdog_stop = threading.Event()

        def _watchdog() -> None:
            nonlocal timed_out
            if not watchdog_stop.wait(timeout=max(5.0, float(timeout))):
                timed_out = True
                kill_process_tree(proc)

        t_wd = threading.Thread(target=_watchdog, daemon=True)
        t_wd.start()

        try:
            emit("turn_started", {"provider": "claude", "cwd": norm_cwd})
            if proc.stdin:
                proc.stdin.write(full_prompt)
                proc.stdin.close()

            if proc.stdout:
                for raw_line in proc.stdout:
                    s = raw_line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    etype = str(ev.get("type") or "")
                    subtype = str(ev.get("subtype") or "")

                    sid = str(ev.get("session_id") or "")
                    if sid and sid != captured_sid:
                        captured_sid = sid
                        if ev.get("model"):
                            active_model = str(ev.get("model"))
                        if on_session_id:
                            try:
                                on_session_id(captured_sid, active_model)
                            except Exception:
                                pass

                    if etype == "system":
                        if subtype == "init":
                            if ev.get("model"):
                                active_model = str(ev["model"])
                            emit("status", {
                                "state": "initialized",
                                "model": active_model,
                                "session_id": captured_sid,
                            })
                        elif subtype == "api_retry":
                            attempt = int(ev.get("attempt") or 0)
                            err_status = ev.get("error_status")
                            err_name = str(ev.get("error") or "server_error")
                            delay_ms = int(ev.get("retry_delay_ms") or 0)
                            msg = f"Claude 上游接口异常 ({err_status or err_name})，第 {attempt} 次重试中..."
                            emit("retry_warning", {
                                "attempt": attempt,
                                "error_status": err_status,
                                "error": err_name,
                                "retry_delay_ms": delay_ms,
                                "message": msg,
                            })
                            if attempt >= retry_limit:
                                retry_aborted_msg = (
                                    f"Claude 上游接口连续返回 {err_status or err_name}（已重试 {attempt} 次），"
                                    f"已触发快速熔断以避免长时间假死，请稍后重试或检查 Claude API / 网络代理状态。"
                                )
                                emit("error", {"message": retry_aborted_msg})
                                kill_process_tree(proc)
                                break

                    elif etype == "assistant":
                        message = ev.get("message") or {}
                        if message.get("model"):
                            active_model = str(message["model"])
                        for block in message.get("content") or []:
                            if not isinstance(block, dict):
                                continue
                            btype = str(block.get("type") or "")
                            if btype == "thinking":
                                th = str(block.get("thinking") or "").strip()
                                if th:
                                    reasoning_parts.append(th)
                                    emit("reasoning_done", {"text": th[:4000]})
                            elif btype == "text":
                                txt = str(block.get("text") or "")
                                if txt:
                                    text_parts.append(txt)
                                    emit("message_delta", {"delta": txt})
                            elif btype == "tool_use":
                                tid = str(block.get("id") or "")
                                tname = str(block.get("name") or "")
                                tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                                if tname in ("Bash", "PowerShell", "bash", "shell"):
                                    cmd_txt = str(tinput.get("command") or "")
                                    entry = {"id": tid, "command": cmd_txt, "output": "", "status": "running", "exit_code": None}
                                    commands_by_id[tid] = entry
                                    if tid and tid not in command_order:
                                        command_order.append(tid)
                                    emit("command_start", {"item_id": tid, "command": cmd_txt, "tool": tname})
                                elif tname in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                                    fpath = str(tinput.get("file_path") or tinput.get("path") or "")
                                    fchange = {"path": fpath, "kind": tname.lower(), "diff": ""}
                                    files_changed.append(fchange)
                                    emit("file_change", {"item_id": tid, "status": "started", "changes": [fchange]})
                                else:
                                    emit("status", {"state": "tool_use", "tool": tname, "summary": str(tinput)[:180]})

                    elif etype == "user":
                        message = ev.get("message") or {}
                        for block in message.get("content") or []:
                            if not isinstance(block, dict) or block.get("type") != "tool_result":
                                continue
                            tid = str(block.get("tool_use_id") or "")
                            raw_content = block.get("content")
                            if isinstance(raw_content, list):
                                out_txt = "\n".join(str(x.get("text") or "") for x in raw_content if isinstance(x, dict))
                            else:
                                out_txt = str(raw_content or "")
                            is_err = bool(block.get("is_error", False))
                            if tid in commands_by_id:
                                commands_by_id[tid]["output"] = out_txt[-8000:]
                                commands_by_id[tid]["status"] = "failed" if is_err else "completed"
                                commands_by_id[tid]["exit_code"] = 1 if is_err else 0
                                emit("command_done", {
                                    "item_id": tid,
                                    "command": commands_by_id[tid]["command"],
                                    "exit_code": commands_by_id[tid]["exit_code"],
                                    "status": commands_by_id[tid]["status"],
                                    "output_tail": out_txt[-1200:],
                                })

                    elif etype == "result":
                        is_error_result = bool(ev.get("is_error", False))
                        if ev.get("result") is not None:
                            result_text = str(ev.get("result") or "").strip()
                        usage = ev.get("usage") or {}
                        in_tok = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                        cached_tok = int(usage.get("cache_read_input_tokens") or 0)
                        out_tok = int(usage.get("output_tokens") or 0)
                        cost_usd = float(ev.get("total_cost_usd") or 0.0)
                        if in_tok or out_tok:
                            emit("token_usage", {
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "cached_tokens": cached_tok,
                                "total_tokens": in_tok + out_tok,
                                "cost_usd": cost_usd,
                            })

            rc = proc.wait(timeout=8.0)
            watchdog_stop.set()
            t_err.join(timeout=2.0)

            with self._lock:
                was_interrupted = session_id in self._interrupted_keys
                self._interrupted_keys.discard(session_id)

            err_joined = "\n".join(stderr_lines).strip()
            final_text = result_text or "".join(text_parts).strip()

            if was_interrupted:
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="claude",
                    remote_session_id=captured_sid,
                    status="interrupted",
                    final_text=final_text,
                    reasoning_summary="\n".join(reasoning_parts),
                    commands_run=[commands_by_id[k] for k in command_order if k in commands_by_id],
                    files_changed=files_changed,
                    model=active_model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached_tok,
                    cost_usd=cost_usd,
                    duration_sec=time.time() - t0,
                    error="任务已被用户中止",
                )

            if timed_out:
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="claude",
                    remote_session_id=captured_sid,
                    status="timeout",
                    final_text=final_text,
                    model=active_model,
                    duration_sec=time.time() - t0,
                    error=f"执行超时（超过 {int(timeout)} 秒），已自动终止 Claude 进程。",
                )

            if retry_aborted_msg:
                return TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider="claude",
                    remote_session_id=captured_sid,
                    status="failed",
                    final_text=final_text,
                    model=active_model,
                    duration_sec=time.time() - t0,
                    error=retry_aborted_msg,
                )

            # 旧 session 失效自动重建重试
            if is_resume and auto_fallback_on_resume_error and (rc != 0 or is_error_result) and _is_claude_session_missing(err_joined + "\n" + final_text):
                logger.info(f"[Claude] 旧会话 {remote_session_id} 已失效，自动新建会话重试")
                retry_res = self.run_turn(
                    session_id=session_id,
                    prompt=prompt,
                    cwd=cwd,
                    mode=mode,
                    model=model,
                    reasoning_effort=effort_val,
                    remote_session_id="",
                    image_paths=image_paths,
                    append_system_prompt=append_system_prompt,
                    timeout=timeout,
                    max_api_retries=retry_limit,
                    auto_fallback_on_resume_error=False,
                    on_event=on_event,
                    on_session_id=on_session_id,
                )
                if retry_res.final_text:
                    retry_res.final_text = "[提示：旧 Claude 会话已过期，已自动开启全新会话]\n\n" + retry_res.final_text
                return retry_res

            ok = (rc == 0) and not is_error_result
            if final_text:
                emit("message_done", {"text": final_text})

            return TurnResult(
                ok=ok,
                session_id=session_id,
                provider="claude",
                remote_session_id=captured_sid,
                status="completed" if ok else "failed",
                final_text=final_text,
                reasoning_summary="\n".join(reasoning_parts),
                commands_run=[commands_by_id[k] for k in command_order if k in commands_by_id],
                files_changed=files_changed,
                model=active_model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_tokens=cached_tok,
                cost_usd=cost_usd,
                duration_sec=time.time() - t0,
                error="" if ok else (final_text[:500] if is_error_result else (err_joined[:800] or f"Claude 异常退出 (code={rc})")),
            )
        except Exception as exc:
            watchdog_stop.set()
            kill_process_tree(proc)
            return TurnResult(
                ok=False,
                session_id=session_id,
                provider="claude",
                remote_session_id=captured_sid,
                status="failed",
                error=f"Claude 执行异常: {exc}",
                duration_sec=time.time() - t0,
            )
        finally:
            watchdog_stop.set()
            with self._lock:
                if self._active_procs.get(session_id) is proc:
                    self._active_procs.pop(session_id, None)

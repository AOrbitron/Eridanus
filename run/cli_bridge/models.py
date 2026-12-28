# -*- coding: utf-8 -*-
"""CLI Bridge v2 共享数据模型与常量定义。"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import os
import pathlib
import shutil
import subprocess
import time
from typing import Any, Dict, List, Literal, Optional

ProviderType = Literal["codex", "claude"]
PermissionMode = Literal["full-auto", "ask", "readonly"]

VALID_PROVIDERS = ("codex", "claude")
VALID_MODES = ("full-auto", "ask", "readonly")
CODEX_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
ALL_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

EFFORT_ALIASES: Dict[str, str] = {
    "": "",
    "default": "",
    "auto": "",
    "reset": "",
    "默认": "",
    "跟随默认": "",
    "none": "none",
    "off": "none",
    "0": "none",
    "关闭": "none",
    "不思考": "none",
    "无": "none",
    "minimal": "minimal",
    "min": "minimal",
    "极低": "minimal",
    "最简": "minimal",
    "low": "low",
    "l": "low",
    "低": "low",
    "浅": "low",
    "medium": "medium",
    "med": "medium",
    "m": "medium",
    "中": "medium",
    "中等": "medium",
    "适中": "medium",
    "high": "high",
    "h": "high",
    "高": "high",
    "深": "high",
    "xhigh": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
    "extrahigh": "xhigh",
    "xh": "xhigh",
    "超高": "xhigh",
    "极高": "xhigh",
    "max": "max",
    "maximum": "max",
    "最大": "max",
    "极限": "max",
}


def allowed_efforts_for_provider(provider: Optional[str] = None) -> tuple:
    prov = (provider or "").strip().lower()
    if prov == "claude":
        return CLAUDE_EFFORT_LEVELS
    if prov == "codex":
        return CODEX_EFFORT_LEVELS
    return ALL_EFFORT_LEVELS


def parse_effort_input(raw: Optional[str], provider: Optional[str] = None) -> tuple:
    """
    校验并规范化思考深度输入。
    返回 (normalized_value, is_valid, error_message)。
    空字符串 "" 表示恢复/跟随底层 CLI 默认配置。
    """
    if raw is None:
        return "", True, ""
    key = str(raw).strip().lower()
    if key not in EFFORT_ALIASES:
        allowed = " / ".join(allowed_efforts_for_provider(provider))
        return "", False, f"不支持的思考深度 `{raw}`，可选值：{allowed}（或 default 恢复默认）"
    val = EFFORT_ALIASES[key]
    if not val:
        return "", True, ""
    allowed_set = allowed_efforts_for_provider(provider)
    if val not in allowed_set:
        # Codex 不支持 max 时自动提示可用档位；Claude 不支持 none/minimal 同理
        allowed_txt = " / ".join(allowed_set)
        prov_label = (provider or "当前引擎").capitalize()
        return "", False, f"{prov_label} 不支持思考深度 `{val}`，可选值：{allowed_txt}（或 default 恢复默认）"
    return val, True, ""


def normalize_effort(raw: Optional[str], provider: Optional[str] = None, default: str = "") -> str:
    if raw is None:
        return default
    val, ok, _ = parse_effort_input(raw, provider=provider)
    return val if ok else default

MODE_ALIASES: Dict[str, PermissionMode] = {
    "auto": "full-auto",
    "full": "full-auto",
    "full-auto": "full-auto",
    "full_auto": "full-auto",
    "yolo": "full-auto",
    "全自动": "full-auto",
    "ask": "ask",
    "approve": "ask",
    "interactive": "ask",
    "confirm": "ask",
    "审批": "ask",
    "交互审批": "ask",
    "readonly": "readonly",
    "read-only": "readonly",
    "read_only": "readonly",
    "ro": "readonly",
    "plan": "readonly",
    "只读": "readonly",
}


def normalize_mode(raw: Optional[str], default: PermissionMode = "full-auto") -> PermissionMode:
    if not raw:
        return default
    key = str(raw).strip().lower()
    return MODE_ALIASES.get(key, default)


def canonical_cwd(path: Optional[str]) -> str:
    """将工作目录规范化为长路径绝对路径（消除 Windows 8.3 短路径如 ADMINI~1 导致的沙箱路径不匹配）。"""
    target = (path or "").strip() or os.getcwd()
    try:
        expanded = os.path.expanduser(target)
        resolved = pathlib.Path(expanded).resolve()
        return str(resolved)
    except Exception:
        return os.path.abspath(target)


def find_executable(cmd_name: str) -> Optional[str]:
    """在 PATH 中定位可执行文件，兼容 Windows .cmd/.exe 包装脚本。"""
    if not cmd_name:
        return None
    direct = shutil.which(cmd_name)
    if direct:
        return direct
    if os.name == "nt":
        for ext in (".cmd", ".CMD", ".exe", ".EXE", ".bat", ".BAT"):
            cand = shutil.which(cmd_name + ext)
            if cand:
                return cand
    return None


def kill_process_tree(proc: Optional[subprocess.Popen]) -> None:
    """跨平台彻底终止子进程树，防止 Windows .CMD 包装层遗留孤儿子进程。"""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return

    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8,
            )
        else:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=4)
    except Exception:
        pass


@dataclass
class SessionRecord:
    session_id: str
    provider: ProviderType
    title: str
    cwd: str
    mode: PermissionMode = "full-auto"
    model: str = ""
    reasoning_effort: str = ""
    remote_session_id: str = ""
    channel_key: str = ""
    source: str = "webui"  # "qq" | "webui" | "fc"
    owner_user_id: Optional[str] = None
    group_id: Optional[str] = None
    status: str = "idle"  # "idle" | "running" | "waiting_interaction" | "error"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_prompt: str = ""
    turn_count: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_tokens: int = 0
    total_cost_usd: float = 0.0
    is_active_for_channel: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PendingInteraction:
    request_id: str
    session_id: str
    provider: ProviderType
    kind: Literal["command_approval", "file_approval", "permissions_approval", "user_input"]
    title: str
    summary: str
    command: str = ""
    cwd: str = ""
    reason: str = ""
    files: List[Dict[str, Any]] = field(default_factory=list)
    questions: List[Dict[str, Any]] = field(default_factory=list)
    raw_params: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    resolved: bool = False
    resolution: Optional[Dict[str, Any]] = None

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "provider": self.provider,
            "kind": self.kind,
            "title": self.title,
            "summary": self.summary,
            "command": self.command,
            "cwd": self.cwd,
            "reason": self.reason,
            "files": self.files,
            "questions": self.questions,
            "created_at": self.created_at,
            "resolved": self.resolved,
            "resolution": self.resolution,
        }


@dataclass
class CLIEvent:
    seq: int
    session_id: str
    kind: str
    payload: Dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "kind": self.kind,
            "payload": self.payload,
            "ts": self.ts,
        }


@dataclass
class TurnResult:
    ok: bool
    session_id: str
    provider: ProviderType
    remote_session_id: str = ""
    turn_id: str = ""
    status: str = "completed"  # completed | interrupted | failed | timeout
    final_text: str = ""
    reasoning_summary: str = ""
    commands_run: List[Dict[str, Any]] = field(default_factory=list)
    files_changed: List[Dict[str, Any]] = field(default_factory=list)
    latest_diff: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    duration_sec: float = 0.0
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

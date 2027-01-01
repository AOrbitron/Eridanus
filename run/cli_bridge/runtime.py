# -*- coding: utf-8 -*-
"""
CLI Bridge v2 统一实时会话总线（CLIBridgeRuntime）：
被 QQ 交互指令层、core_reply Function Calling、WebUI Next 工作台三端共同复用：
  - 统一事件广播总线（线程安全 Queue，支持全局与单会话 SSE 实时推流）
  - 统一后台任务调度（完全脱离 asyncio.Task 抢占取消，根治孤儿进程）
  - 统一运行中纠偏（Codex 原生 turn/steer，Claude 自动排队接力）与优雅打断
  - 统一双向交互审批/追问注册表（QQ 回复或 WebUI 点击均可实时响应同一个 Codex ServerRequest）
  - 统一 QQ 通道交互路由状态（待审批自动接管、引用 Bot 消息续聊、/codex chat 连续对话锁定）
  - 统一 Token 账本记账（写入 framework_common/database_util/token_usage.py）
"""

from __future__ import annotations

import atexit
from collections import deque
import concurrent.futures
import os
import queue
import re
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from framework_common.utils.system_logger import get_logger
from framework_common.database_util.token_usage import record_token_usage

from .backends.codex_backend import CodexBackend
from .backends.claude_backend import ClaudeBackend
from .models import (
    CLAUDE_EFFORT_LEVELS,
    CLIEvent,
    CODEX_EFFORT_LEVELS,
    PendingInteraction,
    PermissionMode,
    ProviderType,
    SessionRecord,
    TurnResult,
    canonical_cwd,
    normalize_effort,
    normalize_mode,
    parse_effort_input,
)
from .session_store import CLISessionStore, REPO_ROOT, get_session_store

logger = get_logger("cli_bridge.runtime")

CLI_PREFIXES = {
    "/codex": "codex",
    "/claude": "claude",
    "/cli": "codex",
}

EXIT_ATTACH_WORDS = {"/exit", "/quit", "/detach", "退出cli", "退出codex", "退出claude", "/codex exit", "/claude exit", "/cli exit"}


def make_channel_key(user_id: Any, group_id: Any = None) -> str:
    uid = str(user_id if user_id is not None else "0").strip()
    gid = "private" if group_id in (None, "", "None", 0, "0") else str(group_id).strip()
    return f"{uid}:{gid}"


def extract_reply_message_id(event: Any) -> Optional[str]:
    """从消息事件链中提取被引用的消息 ID（兼容 OneBot v11 / Milky）。"""
    chain = getattr(event, "message_chain", None)
    if not chain:
        return None
    for seg in chain:
        cls_name = type(seg).__name__
        if cls_name == "Reply":
            mid = getattr(seg, "id", None)
            if mid is not None and str(mid).strip():
                return str(mid).strip()
        elif isinstance(seg, dict) and seg.get("type") == "reply":
            data = seg.get("data") or {}
            mid = data.get("id") or data.get("message_id")
            if mid is not None and str(mid).strip():
                return str(mid).strip()
    return None


def parse_approval_reply(text: str) -> Optional[str]:
    """将用户自然语言/简写回复解析为 Codex 审批决策。"""
    s = (text or "").strip().lower()
    if not s:
        return None
    # 去掉可能的命令前缀
    for p in ("/codex ", "/claude ", "/cli "):
        if s.startswith(p):
            s = s[len(p):].strip()
    if s in ("y", "yes", "ok", "1", "accept", "allow", "approve", "同意", "允许", "确认", "批准", "执行", "行", "好"):
        return "accept"
    if s in ("always", "a", "2", "acceptforsession", "session", "总是", "全部允许", "本会话允许", "后续都允许", "自动允许"):
        return "acceptForSession"
    if s in ("n", "no", "3", "deny", "decline", "reject", "拒绝", "不同意", "不许", "别执行", "跳过"):
        return "decline"
    if s in ("c", "cancel", "stop", "4", "abort", "取消", "中止", "停止", "终止"):
        return "cancel"
    return None


def _summarize_interaction(method: str, params: Dict[str, Any]) -> Tuple[str, str, str, str, str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """将 Codex ServerRequest 规范化为 (kind, title, summary, command, cwd, files, questions)。"""
    if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
        cmd = str(params.get("command") or "")
        cwd = str(params.get("cwd") or "")
        reason = str(params.get("reason") or "")
        title = "请求执行终端命令"
        summary = f"命令：{cmd[:260]}" + (f"\n原因：{reason}" if reason else "")
        return ("command_approval", title, summary, cmd, cwd, [], [])

    if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
        reason = str(params.get("reason") or "")
        grant_root = str(params.get("grantRoot") or "")
        raw_changes = params.get("changes") or params.get("files") or []
        files: List[Dict[str, Any]] = []
        if isinstance(raw_changes, dict):
            for fp, info in raw_changes.items():
                files.append({"path": str(fp), "detail": str(info)[:400]})
        elif isinstance(raw_changes, list):
            for item in raw_changes:
                if isinstance(item, dict):
                    files.append(item)
                else:
                    files.append({"path": str(item)})
        title = "请求修改文件"
        summary = (f"原因：{reason}\n" if reason else "") + (f"目录：{grant_root}\n" if grant_root else "")
        if files:
            summary += "涉及文件：" + ", ".join(str(f.get("path") or f) for f in files[:6])
        summary = summary.strip() or "Agent 请求应用文件变更补丁"
        return ("file_approval", title, summary, "", grant_root, files, [])

    if method == "item/permissions/requestApproval":
        reason = str(params.get("reason") or "")
        perms = params.get("permissions") or {}
        title = "请求扩展权限"
        summary = reason or f"申请权限：{perms}"
        return ("permissions_approval", title, str(summary)[:400], "", "", [], [])

    if method == "item/tool/requestUserInput":
        raw_qs = params.get("questions") or []
        questions: List[Dict[str, Any]] = []
        lines: List[str] = []
        for idx, q in enumerate(raw_qs, 1):
            if not isinstance(q, dict):
                continue
            qid = str(q.get("id") or f"q{idx}")
            header = str(q.get("header") or "")
            qtext = str(q.get("question") or "")
            opts = q.get("options") or []
            norm_opts = []
            for oi, o in enumerate(opts, 1):
                if isinstance(o, dict):
                    norm_opts.append({
                        "index": oi,
                        "label": str(o.get("label") or ""),
                        "description": str(o.get("description") or ""),
                    })
                else:
                    norm_opts.append({"index": oi, "label": str(o), "description": ""})
            questions.append({
                "id": qid,
                "header": header,
                "question": qtext,
                "is_other": bool(q.get("isOther", True)),
                "options": norm_opts,
            })
            lines.append(f"{idx}. {qtext}")
            for o in norm_opts:
                desc = f" — {o['description']}" if o["description"] else ""
                lines.append(f"   [{o['index']}] {o['label']}{desc}")
        title = "Agent 需要你的决策输入"
        summary = "\n".join(lines).strip() or "Agent 正在等待你提供补充信息"
        return ("user_input", title, summary, "", "", [], questions)

    return ("command_approval", f"交互请求 ({method})", str(params)[:400], "", "", [], [])


class _ActiveRunState:
    """运行中任务的实时状态快照（供 QQ /status、心跳播报与 WebUI 断线重连拉取）。"""

    def __init__(self, session_id: str, provider: ProviderType, prompt: str):
        self.session_id = session_id
        self.provider = provider
        self.prompt = prompt
        self.started_at = time.time()
        self.last_activity_at = time.time()
        self.phase: str = "starting"  # starting | thinking | running_command | editing | responding | waiting_interaction
        self.current_action: str = "正在初始化任务..."
        self.streaming_text: str = ""
        self.streaming_reasoning: str = ""
        self.recent_steps: deque = deque(maxlen=25)
        self.commands: List[Dict[str, Any]] = []
        self.files_changed: List[Dict[str, Any]] = []
        self.latest_diff: str = ""
        self.retry_warning: str = ""
        self.token_usage: Dict[str, Any] = {}
        self.queued_steers: List[Tuple[str, List[str]]] = []
        self.future: Optional[concurrent.futures.Future] = None
        self.cancel_requested: bool = False

    def snapshot(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "provider": self.provider,
            "started_at": self.started_at,
            "elapsed_sec": round(time.time() - self.started_at, 1),
            "last_activity_at": self.last_activity_at,
            "phase": self.phase,
            "current_action": self.current_action,
            "streaming_text": self.streaming_text[-6000:],
            "streaming_reasoning": self.streaming_reasoning[-3000:],
            "recent_steps": list(self.recent_steps)[-12:],
            "commands": self.commands[-15:],
            "files_changed": self.files_changed[-20:],
            "latest_diff": self.latest_diff[:20000],
            "retry_warning": self.retry_warning,
            "token_usage": self.token_usage,
            "queued_steers_count": len(self.queued_steers),
        }


class CLIBridgeRuntime:
    def __init__(self, store: Optional[CLISessionStore] = None):
        self.store = store or get_session_store()
        cfg = self._get_cfg()
        cmds = cfg.get("commands") or {}
        codex_bin = self._extract_bin_name(cmds.get("codex"), "codex")
        claude_bin = self._extract_bin_name(cmds.get("claude"), "claude")
        max_claude_retries = int(cfg.get("claude_max_api_retries", 6) or 6)
        self.codex = CodexBackend(executable=codex_bin)
        self.codex.set_on_external_config_changed(self._handle_codex_config_reloaded)
        self.claude = ClaudeBackend(executable=claude_bin, max_api_retries=max_claude_retries)

        self._lock = threading.RLock()
        self._seq = 0
        self._global_subscribers: Set[queue.Queue] = set()
        self._session_subscribers: Dict[str, Set[queue.Queue]] = {}
        self._session_events: Dict[str, deque] = {}

        # 运行中任务：session_id -> _ActiveRunState
        self._active_runs: Dict[str, _ActiveRunState] = {}

        # 待确认交互：request_id -> (PendingInteraction, threading.Event, response_holder)
        self._interactions: Dict[str, Tuple[PendingInteraction, threading.Event, Dict[str, Any]]] = {}

        # 通道连续对话锁定态：channel_key -> session_id
        self._attached_channels: Dict[str, str] = {}

        # 通道事件通知回调（由 QQ 插件层注册，用于推送待审批卡片或后台任务结果）
        self._interaction_notifiers: Dict[str, Callable[[PendingInteraction], None]] = {}

        # 已由 cli_bridge 同步声明接管的事件标识（消除 cli_bridge 与 core_reply 并发处理时的毫秒级竞态）
        self._claimed_events: Dict[str, float] = {}

    @staticmethod
    def _extract_bin_name(raw_cmd: Any, fallback: str) -> str:
        s = str(raw_cmd or "").strip()
        if not s:
            return fallback
        parts = s.split()
        return parts[0] if parts else fallback

    # ------------------------------------------------------------------
    # 配置读取辅助（从 YAMLManager 实时读取）
    # ------------------------------------------------------------------

    @staticmethod
    def _get_cfg() -> Dict[str, Any]:
        try:
            from framework_common.framework_util.yamlLoader import YAMLManager
            ym = YAMLManager.get_instance()
            if ym and hasattr(ym, "cli_bridge") and hasattr(ym.cli_bridge, "config"):
                return dict(ym.cli_bridge.config or {})
        except Exception:
            pass
        return {}

    def get_default_mode(self) -> PermissionMode:
        cfg = self._get_cfg()
        return normalize_mode(cfg.get("default_mode", "full-auto"), "full-auto")

    def get_default_model(self, provider: ProviderType) -> str:
        """
        读取指定引擎的全局默认模型：
        1. 若 config.yaml 中存在 default_models.<provider>，以配置中心/config.yaml 为单一事实源（含显式清空 ""）；
        2. 兼容平铺键 default_<provider>_model / default_model；
        3. 未挂载 YAMLManager 或旧配置尚未写入该键时，回退读取 SQLite cli_meta 持久化值。
        """
        prov = "claude" if str(provider).strip().lower() == "claude" else "codex"
        cfg = self._get_cfg()
        if isinstance(cfg, dict) and cfg:
            dm = cfg.get("default_models")
            if isinstance(dm, dict) and prov in dm:
                return str(dm.get(prov) or "").strip()
            flat_key = f"default_{prov}_model"
            if flat_key in cfg:
                return str(cfg.get(flat_key) or "").strip()
            if prov == "codex" and "default_model" in cfg:
                return str(cfg.get("default_model") or "").strip()
        return str(self.store.get_meta(f"global_default_model:{prov}", "") or "").strip()

    def set_global_default_model(
        self,
        provider: ProviderType,
        model: str,
        *,
        clear_session_overrides: bool = True,
    ) -> Tuple[str, int]:
        """
        设置指定引擎的全局默认模型，并持久化至 cli_meta 与 run/cli_bridge/config.yaml。
        默认同时清除历史会话中遗留的单会话 model 覆盖，确保跨群/私聊/新旧会话立刻统一生效。
        返回 (clean_model, cleared_session_count)。
        """
        prov: ProviderType = "claude" if str(provider).strip().lower() == "claude" else "codex"
        clean_model = str(model or "").strip()

        # 1. 写入 SQLite cli_meta（无 YAMLManager 或单元测试环境亦可持久化）
        try:
            self.store.set_meta(f"global_default_model:{prov}", clean_model)
        except Exception as exc:
            logger.warning(f"[CLI] 写入全局默认模型 cli_meta 失败: {exc}")

        # 2. 同步写回 run/cli_bridge/config.yaml（保留注释，YAMLManager 内部防回环不触发插件重载）
        try:
            from framework_common.framework_util.yamlLoader import YAMLManager
            ym = YAMLManager._instance
            if ym is not None and hasattr(ym, "cli_bridge") and hasattr(ym.cli_bridge, "config"):
                cfg_obj = ym.cli_bridge.config
                if isinstance(cfg_obj, dict):
                    dm = cfg_obj.get("default_models")
                    if not isinstance(dm, dict):
                        dm = {"codex": "", "claude": ""}
                        cfg_obj["default_models"] = dm
                    dm[prov] = clean_model
                    ym.save_yaml("config", "cli_bridge")
        except Exception as exc:
            logger.warning(f"[CLI] 持久化全局默认模型到 config.yaml 失败（已回退 SQLite 保存）: {exc}")

        cleared = 0
        if clear_session_overrides:
            try:
                cleared = self.store.clear_all_session_models(prov)
            except Exception as exc:
                logger.warning(f"[CLI] 清理旧会话模型覆盖失败: {exc}")

        logger.info(
            f"[CLI] 已更新 {prov} 全局默认模型为 `{clean_model or '跟随 CLI 默认'}`"
            + (f"（已同步清理 {cleared} 个旧会话单独覆盖）" if cleared else "")
        )
        self.emit("global", "default_model_updated", {
            "provider": prov,
            "model": clean_model,
            "cleared_overrides": cleared,
        })
        return clean_model, cleared

    def resolve_effective_model(self, session: SessionRecord) -> str:
        """解析某会话本轮实际传入底层后端的模型（优先级：单会话覆盖 > 全局默认模型 > 空串跟随 CLI 原生默认）。"""
        return (session.model or "").strip() or self.get_default_model(session.provider)

    def get_default_reasoning_effort(self, provider: Optional[str] = None) -> str:
        cfg = self._get_cfg()
        return normalize_effort(cfg.get("default_reasoning_effort", ""), provider=provider, default="")

    def get_default_cwd(self) -> str:
        cfg = self._get_cfg()
        raw = str(cfg.get("default_cwd") or "").strip()
        if raw and os.path.isdir(os.path.expanduser(raw)):
            return canonical_cwd(raw)
        return canonical_cwd(REPO_ROOT)

    # ------------------------------------------------------------------
    # 事件总线（SSE / 回调）
    # ------------------------------------------------------------------

    def emit(self, session_id: str, kind: str, payload: Optional[Dict[str, Any]] = None) -> CLIEvent:
        with self._lock:
            self._seq += 1
            ev = CLIEvent(seq=self._seq, session_id=session_id, kind=kind, payload=payload or {})
            buf = self._session_events.setdefault(session_id, deque(maxlen=400))
            buf.append(ev)
            targets = list(self._global_subscribers) + list(self._session_subscribers.get(session_id, set()))

        for q in targets:
            try:
                q.put_nowait(ev)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except Exception:
                    pass
        return ev

    def subscribe(self, session_id: Optional[str] = None) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self._lock:
            if session_id:
                self._session_subscribers.setdefault(session_id, set()).add(q)
            else:
                self._global_subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue, session_id: Optional[str] = None) -> None:
        with self._lock:
            if session_id:
                s = self._session_subscribers.get(session_id)
                if s:
                    s.discard(q)
            else:
                self._global_subscribers.discard(q)

    def recent_events(self, session_id: str, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock:
            buf = self._session_events.get(session_id)
            if not buf:
                return []
            return [e.to_dict() for e in list(buf)[-limit:]]

    # ------------------------------------------------------------------
    # 通道状态 / 交互接管 / 引用续聊判定（供 core_reply 与 cli_bridge 共用）
    # ------------------------------------------------------------------

    def attach_channel(self, channel_key: str, session_id: str) -> None:
        with self._lock:
            self._attached_channels[channel_key] = session_id

    def detach_channel(self, channel_key: str) -> Optional[str]:
        with self._lock:
            return self._attached_channels.pop(channel_key, None)

    def get_attached_session_id(self, channel_key: str) -> Optional[str]:
        with self._lock:
            sid = self._attached_channels.get(channel_key)
        if sid and not self.store.get_session(sid):
            self.detach_channel(channel_key)
            return None
        return sid

    def register_interaction_notifier(self, session_id: str, fn: Optional[Callable[[PendingInteraction], None]]) -> None:
        with self._lock:
            if fn is None:
                self._interaction_notifiers.pop(session_id, None)
            else:
                self._interaction_notifiers[session_id] = fn

    def link_bot_message(self, bot_msg_id: Any, session_id: str, channel_key: str = "") -> None:
        if bot_msg_id is None:
            return
        mid = str(bot_msg_id).strip()
        if mid and mid not in ("0", "None"):
            self.store.link_bot_message(mid, session_id, channel_key)

    def resolve_quoted_session(self, event: Any) -> Optional[SessionRecord]:
        reply_id = extract_reply_message_id(event)
        if not reply_id:
            return None
        link = self.store.resolve_bot_message_link(reply_id)
        if not link:
            return None
        sid, linked_channel_key = link
        sess = self.store.get_session(sid)
        if not sess:
            return None
        user_id = getattr(event, "user_id", None)
        group_id = getattr(event, "group_id", None)
        if user_id is not None:
            cur_channel_key = make_channel_key(user_id, group_id)
            expected_key = (linked_channel_key or sess.channel_key or "").strip()
            if expected_key and cur_channel_key != expected_key:
                return None
            if not expected_key and sess.owner_user_id and str(sess.owner_user_id).strip() != str(user_id).strip():
                return None
        return sess

    def get_pending_interactions(self, session_id: Optional[str] = None, channel_key: Optional[str] = None) -> List[PendingInteraction]:
        out: List[PendingInteraction] = []
        with self._lock:
            items = list(self._interactions.values())
        for inter, _, _ in items:
            if inter.resolved:
                continue
            if session_id and inter.session_id != session_id:
                continue
            if channel_key:
                sess = self.store.get_session(inter.session_id)
                if not sess or sess.channel_key != channel_key:
                    continue
            out.append(inter)
        out.sort(key=lambda x: x.created_at)
        return out

    @staticmethod
    def _event_fingerprint(event: Any) -> str:
        mid = getattr(event, "message_id", None)
        if mid is not None and str(mid).strip() not in ("", "0", "None"):
            return f"mid:{mid}"
        return f"obj:{id(event)}"

    def mark_event_claimed(self, event: Any) -> None:
        fp = self._event_fingerprint(event)
        now = time.time()
        with self._lock:
            self._claimed_events[fp] = now
            if len(self._claimed_events) > 256:
                cutoff = now - 30.0
                self._claimed_events = {k: v for k, v in self._claimed_events.items() if v >= cutoff}

    def is_event_claimed(self, event: Any) -> bool:
        fp = self._event_fingerprint(event)
        with self._lock:
            ts = self._claimed_events.get(fp)
            if ts is None:
                return False
            if time.time() - ts > 30.0:
                self._claimed_events.pop(fp, None)
                return False
            return True

    def should_claim_event(self, event: Any) -> bool:
        """
        供 run/core_reply/main.py 在群聊与私聊处理前快速调用：
        判断该消息是否归属 cli_bridge（显式指令 / 待审批答复 / 连续对话锁定态 / 引用 CLI 消息续聊）。
        """
        if self.is_event_claimed(event):
            return True
        cfg = self._get_cfg()
        if cfg and not cfg.get("enable", True):
            return False

        text = (getattr(event, "pure_text", None) or "").strip()
        low = text.lower()

        # 1. 显式 CLI 前缀指令
        for p in CLI_PREFIXES:
            if low == p or low.startswith(p + " ") or low.startswith(p + "\n"):
                return True

        user_id = getattr(event, "user_id", None)
        group_id = getattr(event, "group_id", None)
        if user_id is None:
            return False
        ch_key = make_channel_key(user_id, group_id)

        # 2. 存在待确认交互（命令审批 / 文件修改审批 / Agent 追问）
        if self.get_pending_interactions(channel_key=ch_key):
            return True

        # 3. 通道处于 /codex chat 或 /claude chat 连续对话接管态
        if self.get_attached_session_id(ch_key):
            return True

        # 4. 引用回复了 Bot 发出的 CLI 消息
        if self.resolve_quoted_session(event) is not None:
            return True

        return False

    # ------------------------------------------------------------------
    # 会话管理高层接口（QQ / WebUI / FC 共用）
    # ------------------------------------------------------------------

    def get_or_create_channel_session(
        self,
        channel_key: str,
        provider: ProviderType,
        owner_user_id: Optional[str] = None,
        group_id: Optional[str] = None,
        source: str = "qq",
        reset: bool = False,
        cwd: Optional[str] = None,
        mode: Optional[str] = None,
        model: str = "",
        reasoning_effort: Optional[str] = None,
    ) -> SessionRecord:
        if not reset:
            existing = self.store.get_active_session(channel_key, provider)
            if existing:
                patch: Dict[str, Any] = {}
                if cwd and os.path.isdir(os.path.expanduser(cwd)):
                    patch["cwd"] = canonical_cwd(cwd)
                if mode:
                    patch["mode"] = normalize_mode(mode, existing.mode)
                if model:
                    patch["model"] = model
                if reasoning_effort is not None:
                    eff_val, eff_ok, _ = parse_effort_input(reasoning_effort, provider=provider)
                    if eff_ok:
                        patch["reasoning_effort"] = eff_val
                if patch:
                    existing = self.store.update_session(existing.session_id, **patch) or existing
                return existing

        init_effort = (
            normalize_effort(reasoning_effort, provider=provider, default="")
            if reasoning_effort is not None
            else self.get_default_reasoning_effort(provider)
        )
        rec = self.store.create_session(
            provider=provider,
            cwd=cwd or self.get_default_cwd(),
            mode=normalize_mode(mode, self.get_default_mode()),
            model=model or "",
            reasoning_effort=init_effort,
            channel_key=channel_key,
            source=source,
            owner_user_id=owner_user_id,
            group_id=group_id,
            activate=True,
        )
        self.emit(rec.session_id, "session_updated", {"session": rec.to_dict()})
        return rec

    def create_session(
        self,
        provider: ProviderType = "codex",
        cwd: Optional[str] = None,
        mode: Optional[str] = None,
        model: str = "",
        reasoning_effort: Optional[str] = None,
        title: str = "",
        channel_key: str = "",
        source: str = "webui",
        owner_user_id: Optional[str] = None,
        group_id: Optional[str] = None,
    ) -> SessionRecord:
        init_effort = (
            normalize_effort(reasoning_effort, provider=provider, default="")
            if reasoning_effort is not None
            else self.get_default_reasoning_effort(provider)
        )
        rec = self.store.create_session(
            provider=provider,
            cwd=cwd or self.get_default_cwd(),
            mode=normalize_mode(mode, self.get_default_mode()),
            model=model or "",
            reasoning_effort=init_effort,
            title=title or "",
            channel_key=channel_key,
            source=source,
            owner_user_id=owner_user_id,
            group_id=group_id,
            activate=bool(channel_key),
        )
        self.emit(rec.session_id, "session_updated", {"session": rec.to_dict()})
        return rec

    def update_session_settings(
        self,
        session_id: str,
        cwd: Optional[str] = None,
        mode: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Tuple[Optional[SessionRecord], str]:
        rec = self.store.get_session(session_id)
        if not rec:
            return None, "会话不存在"
        patch: Dict[str, Any] = {}
        if cwd is not None:
            resolved = canonical_cwd(cwd)
            if not os.path.isdir(resolved):
                return None, f"工作目录不存在：{resolved}"
            patch["cwd"] = resolved
        if mode is not None:
            patch["mode"] = normalize_mode(mode, rec.mode)
        if model is not None:
            patch["model"] = str(model).strip()
        if reasoning_effort is not None:
            eff_val, eff_ok, eff_err = parse_effort_input(reasoning_effort, provider=rec.provider)
            if not eff_ok:
                return None, eff_err
            patch["reasoning_effort"] = eff_val
        if title is not None and str(title).strip():
            patch["title"] = str(title).strip()[:80]
        updated = self.store.update_session(session_id, **patch) or rec
        self.emit(session_id, "session_updated", {"session": updated.to_dict()})
        return updated, "已更新会话设置"

    def is_running(self, session_id: str) -> bool:
        with self._lock:
            run = self._active_runs.get(session_id)
            return bool(run and run.future and not run.future.done())

    def get_active_run_snapshot(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self._active_runs.get(session_id)
            return run.snapshot() if run else None

    def get_session_detail(self, session_id: str) -> Optional[Dict[str, Any]]:
        rec = self.store.get_session(session_id)
        if not rec:
            return None
        messages = self.store.list_messages(session_id, limit=120)
        pending = [p.to_public_dict() for p in self.get_pending_interactions(session_id=session_id)]
        active_run = self.get_active_run_snapshot(session_id)
        latest_diff = ""
        if active_run and active_run.get("latest_diff"):
            latest_diff = active_run["latest_diff"]
        else:
            for m in reversed(messages):
                if m.get("diff_text"):
                    latest_diff = m["diff_text"]
                    break
        return {
            "session": rec.to_dict(),
            "messages": messages,
            "pending_interactions": pending,
            "active_run": active_run,
            "latest_diff": latest_diff,
            "recent_events": self.recent_events(session_id, limit=60),
        }

    def list_sessions_summary(self, channel_key: Optional[str] = None, provider: Optional[str] = None, limit: int = 80) -> List[Dict[str, Any]]:
        sessions = self.store.list_sessions(channel_key=channel_key, provider=provider, limit=limit)
        out = []
        for s in sessions:
            d = s.to_dict()
            d["is_running"] = self.is_running(s.session_id)
            pending = self.get_pending_interactions(session_id=s.session_id)
            d["pending_count"] = len(pending)
            run_snap = self.get_active_run_snapshot(s.session_id)
            if run_snap:
                d["current_action"] = run_snap.get("current_action", "")
                d["phase"] = run_snap.get("phase", "")
            out.append(d)
        return out

    def _handle_codex_config_reloaded(self, old_model: str, new_model: str) -> None:
        """当 Codex 外部配置（如 CC Switch）变更触发 app-server 自动重启时，清理曾被旧默认模型锁死的会话。"""
        cleared = 0
        if old_model and old_model != new_model:
            try:
                cleared = self.store.reset_stale_models("codex", old_model)
            except Exception as exc:
                logger.debug(f"[CLI] 清理旧默认模型会话失败: {exc}")
            # 若 Eridanus 全局默认模型恰好也是被替换掉的旧模型，一并清除以跟随新外部配置
            if self.get_default_model("codex") == old_model:
                self.set_global_default_model("codex", "", clear_session_overrides=False)
        logger.info(
            f"[CLI] Codex 外部配置已热重载（{old_model or '默认'} -> {new_model or '默认'}），"
            f"已复位 {cleared} 个旧默认模型会话"
        )
        self.emit("global", "backend_reloaded", {
            "provider": "codex",
            "old_model": old_model,
            "new_model": new_model,
            "cleared_sessions": cleared,
        })

    def reload_backend(self, provider: ProviderType, session_id: Optional[str] = None, reset_session_model: bool = True) -> Tuple[bool, str]:
        """手动重载后端配置（无需重启 Eridanus，常用于 CC Switch 切换后立即同步）。"""
        if provider == "codex":
            with self._lock:
                running_codex = [
                    sid for sid, r in self._active_runs.items()
                    if r.provider == "codex" and r.future and not r.future.done()
                ]
            if running_codex:
                return False, "当前有正在运行中的 Codex 任务，请等待完成或先 `/codex stop` 后再重载配置。"
            _, old_m, new_m = self.codex.reload_if_config_changed(force=True)
            models = self.codex.list_models()
            cli_cfg = self.codex.get_cli_default_config()
            eff_default = cli_cfg.get("model") or next((m["id"] for m in models if m.get("is_default")), "")
            prev_global = self.get_default_model("codex")
            if reset_session_model:
                self.set_global_default_model("codex", "", clear_session_overrides=True)
                if session_id:
                    self.update_session_settings(session_id, model="")
            prov_tag = f"（提供方：{cli_cfg['model_provider']}）" if cli_cfg.get("model_provider") else ""
            avail = ", ".join(m["id"] for m in models[:8]) if models else (eff_default or "无")
            cleared_note = f"（已清除原全局覆盖 `{prev_global}`，同步跟随 CLI 默认）" if (reset_session_model and prev_global) else "（全部会话已同步为跟随 CLI 默认）"
            return (
                True,
                f"🔄 已热重载 Codex 配置并重启常驻进程{prov_tag}\n"
                f"• 当前默认模型：`{eff_default or '跟随 CLI 默认'}`{cleared_note}\n"
                f"• 可用模型：{avail}",
            )
        prev_global = self.get_default_model("claude")
        if reset_session_model:
            self.set_global_default_model("claude", "", clear_session_overrides=True)
            if session_id:
                self.update_session_settings(session_id, model="")
        cleared_note = f"（已清除原全局覆盖 `{prev_global}`）" if (reset_session_model and prev_global) else ""
        return True, f"🔄 Claude 每次执行均即时读取最新配置，已将全部会话复位为跟随 CLI 默认模型{cleared_note}。"

    def probe_backends(self) -> Dict[str, Any]:
        codex_info = self.codex.probe_info()
        claude_info = self.claude.probe_info()
        codex_models = self.codex.list_models() if codex_info.get("available") else []
        codex_cli_cfg = self.codex.get_cli_default_config() if codex_info.get("available") else {}
        global_codex_model = self.get_default_model("codex")
        global_claude_model = self.get_default_model("claude")
        cli_codex_default = codex_cli_cfg.get("model", "")
        with self._lock:
            active_count = sum(1 for r in self._active_runs.values() if r.future and not r.future.done())
            pending_count = sum(1 for inter, _, _ in self._interactions.values() if not inter.resolved)
        return {
            "codex": {
                **codex_info,
                "models": codex_models,
                "default_model": global_codex_model or cli_codex_default,
                "global_default_model": global_codex_model,
                "cli_default_model": cli_codex_default,
                "model_provider": codex_cli_cfg.get("model_provider", ""),
                "default_reasoning_effort": codex_cli_cfg.get("model_reasoning_effort", ""),
                "effort_levels": list(CODEX_EFFORT_LEVELS),
            },
            "claude": {
                **claude_info,
                "default_model": global_claude_model,
                "global_default_model": global_claude_model,
                "effort_levels": list(CLAUDE_EFFORT_LEVELS),
            },
            "default_cwd": self.get_default_cwd(),
            "default_mode": self.get_default_mode(),
            "default_models": {
                "codex": global_codex_model,
                "claude": global_claude_model,
            },
            "default_reasoning_effort": self.get_default_reasoning_effort(),
            "active_runs": active_count,
            "pending_interactions": pending_count,
        }

    # ------------------------------------------------------------------
    # 双向交互审批 / 追问响应（QQ 与 WebUI 均可调用）
    # ------------------------------------------------------------------

    def _wait_for_interaction(self, session_id: str, provider: ProviderType, rpc_id: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        kind, title, summary, command, cwd, files, questions = _summarize_interaction(method, params)
        req_id = f"req_{uuid.uuid4().hex[:8]}"
        inter = PendingInteraction(
            request_id=req_id,
            session_id=session_id,
            provider=provider,
            kind=kind,  # type: ignore[arg-type]
            title=title,
            summary=summary,
            command=command,
            cwd=cwd,
            reason=str(params.get("reason") or ""),
            files=files,
            questions=questions,
            raw_params=params,
        )
        ev_gate = threading.Event()
        holder: Dict[str, Any] = {}

        with self._lock:
            self._interactions[req_id] = (inter, ev_gate, holder)
            run = self._active_runs.get(session_id)
            if run:
                run.phase = "waiting_interaction"
                run.current_action = f"等待用户确认：{title}"
                run.recent_steps.append(f"[待确认] {title}: {summary[:100]}")
            notifier = self._interaction_notifiers.get(session_id)

        self.store.update_session(session_id, status="waiting_interaction")
        ev_kind = "user_input_required" if kind == "user_input" else "approval_required"
        self.emit(session_id, ev_kind, inter.to_public_dict())

        if notifier:
            try:
                notifier(inter)
            except Exception as exc:
                logger.warning(f"[CLI] 交互通知回调异常: {exc}")

        cfg = self._get_cfg()
        wait_timeout = float(cfg.get("interaction_timeout", 300))
        resolved_in_time = ev_gate.wait(timeout=max(30.0, wait_timeout))

        with self._lock:
            self._interactions.pop(req_id, None)
            run = self._active_runs.get(session_id)
            if run and run.phase == "waiting_interaction":
                run.phase = "thinking"
                run.current_action = "已收到用户确认，继续执行..."

        self.store.update_session(session_id, status="running")

        if not resolved_in_time:
            inter.resolved = True
            inter.resolution = {"timeout": True}
            self.emit(session_id, "interaction_resolved", {"request_id": req_id, "timeout": True})
            if kind == "user_input":
                return {"answers": {}}
            if kind == "permissions_approval":
                return {"permissions": {}, "scope": "turn"}
            return {"decision": "decline"}

        return holder.get("response") or ({"answers": {}} if kind == "user_input" else {"decision": "decline"})

    def resolve_interaction(
        self,
        request_id: str,
        decision: Optional[str] = None,
        answers: Optional[Dict[str, Any]] = None,
        free_text: Optional[str] = None,
        resolved_by: str = "webui",
    ) -> Tuple[bool, str]:
        with self._lock:
            entry = self._interactions.get(request_id)
            if not entry:
                return False, "该确认请求已过期或已被处理"
            inter, ev_gate, holder = entry
            if inter.resolved:
                return False, "该确认请求已被处理"

        if inter.kind == "user_input":
            resp_answers: Dict[str, Dict[str, List[str]]] = {}
            if isinstance(answers, dict) and answers:
                for qid, val in answers.items():
                    if isinstance(val, list):
                        resp_answers[str(qid)] = {"answers": [str(v) for v in val]}
                    elif isinstance(val, dict) and "answers" in val:
                        resp_answers[str(qid)] = {"answers": [str(v) for v in (val["answers"] or [])]}
                    else:
                        resp_answers[str(qid)] = {"answers": [str(val)]}
            else:
                # 便捷单条文本/选项编号映射（适配 QQ 快捷回复如 "1" 或 "用方案A"）
                raw_txt = (free_text or decision or "").strip()
                for q in inter.questions:
                    qid = q["id"]
                    chosen = raw_txt
                    if raw_txt.isdigit():
                        idx = int(raw_txt)
                        for opt in q.get("options") or []:
                            if int(opt.get("index", -1)) == idx:
                                chosen = opt.get("label") or raw_txt
                                break
                    resp_answers[qid] = {"answers": [chosen]}
            holder["response"] = {"answers": resp_answers}
            inter.resolution = {"answers": resp_answers, "by": resolved_by}
            msg = "已将你的答复提交给 Agent"
        elif inter.kind == "permissions_approval":
            norm = parse_approval_reply(decision or free_text or "") or "decline"
            if norm in ("accept", "acceptForSession"):
                holder["response"] = {
                    "permissions": inter.raw_params.get("permissions") or {},
                    "scope": "session" if norm == "acceptForSession" else "turn",
                }
                msg = "已批准权限请求"
            else:
                holder["response"] = {"permissions": {}, "scope": "turn"}
                msg = "已拒绝权限请求"
            inter.resolution = {"decision": norm, "by": resolved_by}
        else:
            norm = decision if decision in ("accept", "acceptForSession", "decline", "cancel") else (
                parse_approval_reply(decision or free_text or "") or "decline"
            )
            holder["response"] = {"decision": norm}
            inter.resolution = {"decision": norm, "by": resolved_by}
            labels = {
                "accept": "已允许本次执行",
                "acceptForSession": "已设为本会话自动允许",
                "decline": "已拒绝该操作，Agent 将尝试其他方式",
                "cancel": "已拒绝并中止本轮任务",
            }
            msg = labels.get(norm, "已提交审批结果")

        inter.resolved = True
        ev_gate.set()
        self.emit(inter.session_id, "interaction_resolved", {
            "request_id": request_id,
            "resolution": inter.resolution,
            "message": msg,
        })
        return True, msg

    # ------------------------------------------------------------------
    # 核心调度：提交执行 / 运行中纠偏 / 优雅中止
    # ------------------------------------------------------------------

    def submit_turn(
        self,
        session_id: str,
        prompt: str,
        image_paths: Optional[List[str]] = None,
        developer_instructions: str = "",
        timeout: Optional[float] = None,
        allow_steer_if_running: bool = True,
        on_complete: Optional[Callable[[TurnResult], None]] = None,
    ) -> Tuple[str, Optional[concurrent.futures.Future], str]:
        """
        向指定会话提交一轮指令。
        返回 `(action, future, notice)`：
          - `action == "started"`: 新启动了一轮后台执行，返回 `Future[TurnResult]`
          - `action == "steered"`: 会话正在运行中，已实时纠偏（Codex turn/steer）或排入后续队列（Claude）
          - `action == "busy"`: 会话正忙且不允许纠偏
          - `action == "error"`: 参数或会话无效
        """
        rec = self.store.get_session(session_id)
        if not rec:
            return "error", None, "会话不存在"

        clean_prompt = (prompt or "").strip()
        imgs = [os.path.abspath(p) for p in (image_paths or []) if p and os.path.isfile(p)]
        if not clean_prompt and imgs:
            clean_prompt = "请分析附带的图片内容并处理相关需求。"
        if not clean_prompt and not imgs:
            return "error", None, "指令内容不能为空"

        with self._lock:
            existing_run = self._active_runs.get(session_id)
            if existing_run and existing_run.future and not existing_run.future.done():
                if not allow_steer_if_running:
                    return "busy", None, f"当前 {rec.provider.capitalize()} 会话正在执行中"
                if rec.provider == "codex" and rec.remote_session_id:
                    ok, msg = self.codex.steer_turn(rec.remote_session_id, clean_prompt, imgs)
                    if ok:
                        self.store.append_message(session_id, role="steer", content=clean_prompt)
                        existing_run.recent_steps.append(f"[中途纠偏] {clean_prompt[:80]}")
                        self.emit(session_id, "steered", {"prompt": clean_prompt})
                        return "steered", existing_run.future, msg
                    # 纠偏失败（比如刚初始化还没 turn_id），降级为排队
                existing_run.queued_steers.append((clean_prompt, imgs))
                self.store.append_message(session_id, role="steer", content=f"[排队补充] {clean_prompt}")
                existing_run.recent_steps.append(f"[排队补充] {clean_prompt[:80]}")
                self.emit(session_id, "steered", {"prompt": clean_prompt, "queued": True})
                return "steered", existing_run.future, "任务执行中，已将你的补充要求加入队列，本轮结束后将自动衔接执行"

            run_state = _ActiveRunState(session_id=session_id, provider=rec.provider, prompt=clean_prompt)
            fut: concurrent.futures.Future = concurrent.futures.Future()
            run_state.future = fut
            self._active_runs[session_id] = run_state

        # 自动命名首轮标题
        new_title = rec.title
        if rec.turn_count == 0 and clean_prompt:
            first_line = clean_prompt.splitlines()[0].strip()
            if first_line:
                new_title = first_line[:36] + ("…" if len(first_line) > 36 else "")

        self.store.update_session(
            session_id,
            title=new_title,
            status="running",
            last_prompt=clean_prompt[:200],
        )
        self.store.append_message(session_id, role="user", content=clean_prompt)
        self.emit(session_id, "user_message", {"content": clean_prompt, "images": imgs})

        cfg = self._get_cfg()
        eff_timeout = float(timeout if timeout is not None else cfg.get("timeout", 900))
        auto_fallback = bool(cfg.get("auto_fallback_on_resume_error", True))
        max_claude_retries = int(cfg.get("claude_max_api_retries", 6))

        def _worker() -> None:
            nonlocal rec
            current_prompt = clean_prompt
            current_imgs = imgs
            current_dev_inst = developer_instructions
            last_result: Optional[TurnResult] = None

            try:
                while True:
                    rec = self.store.get_session(session_id) or rec

                    def _on_event(kind: str, payload: Dict[str, Any]) -> None:
                        run_state.last_activity_at = time.time()
                        if kind == "turn_started":
                            run_state.phase = "thinking"
                            run_state.current_action = "模型正在分析上下文..."
                        elif kind == "reasoning_delta":
                            run_state.phase = "thinking"
                            run_state.streaming_reasoning += str(payload.get("delta") or "")
                        elif kind == "reasoning_done":
                            txt = str(payload.get("text") or "").strip()
                            if txt:
                                run_state.current_action = txt.splitlines()[0][:100]
                                run_state.recent_steps.append(f"思考: {txt.splitlines()[0][:90]}")
                        elif kind == "command_start":
                            cmd_txt = str(payload.get("command") or "")
                            run_state.phase = "running_command"
                            run_state.current_action = f"执行命令: {cmd_txt[:90]}"
                            run_state.recent_steps.append(f"$ {cmd_txt[:100]}")
                            run_state.commands.append({
                                "id": payload.get("item_id", ""),
                                "command": cmd_txt,
                                "status": "running",
                                "output": "",
                                "exit_code": None,
                            })
                        elif kind == "command_output":
                            iid = payload.get("item_id", "")
                            delta = str(payload.get("delta") or "")
                            for c in reversed(run_state.commands):
                                if c.get("id") == iid:
                                    c["output"] = (c.get("output", "") + delta)[-6000:]
                                    break
                        elif kind == "command_done":
                            iid = payload.get("item_id", "")
                            for c in reversed(run_state.commands):
                                if c.get("id") == iid:
                                    c["status"] = payload.get("status", "completed")
                                    c["exit_code"] = payload.get("exit_code")
                                    if payload.get("output_tail"):
                                        c["output"] = payload["output_tail"]
                                    break
                        elif kind == "file_change":
                            run_state.phase = "editing"
                            changes = payload.get("changes") or []
                            for ch in changes:
                                if isinstance(ch, dict) and ch.get("path"):
                                    run_state.files_changed.append(ch)
                                    run_state.current_action = f"修改文件: {os.path.basename(str(ch['path']))}"
                                    run_state.recent_steps.append(f"编辑: {ch['path']}")
                        elif kind == "diff_updated":
                            run_state.latest_diff = str(payload.get("diff") or "")
                        elif kind == "message_delta":
                            run_state.phase = "responding"
                            run_state.streaming_text += str(payload.get("delta") or "")
                            run_state.current_action = "正在生成回复..."
                        elif kind == "retry_warning":
                            run_state.retry_warning = str(payload.get("message") or "")
                            run_state.recent_steps.append(f"[重试] {run_state.retry_warning}")
                        elif kind == "token_usage":
                            run_state.token_usage = payload
                        self.emit(session_id, kind, payload)

                    def _on_session_id(remote_id: str, model_name: str) -> None:
                        # 仅持久化远端 thread/session ID；严禁把底层默认模型自动写死进 session.model，
                        # 否则用户在 CC Switch 切换模型后会因 session.model 被锁死而无法跟随新默认配置！
                        self.store.update_session(session_id, remote_session_id=remote_id)
                        updated = self.store.get_session(session_id)
                        if updated:
                            self.emit(session_id, "session_updated", {"session": updated.to_dict()})

                    effective_model = self.resolve_effective_model(rec)
                    if rec.provider == "codex":
                        res = self.codex.run_turn(
                            session_id=session_id,
                            prompt=current_prompt,
                            cwd=rec.cwd,
                            mode=rec.mode,
                            model=effective_model,
                            reasoning_effort=rec.reasoning_effort,
                            remote_thread_id=rec.remote_session_id,
                            image_paths=current_imgs,
                            developer_instructions=current_dev_inst,
                            timeout=eff_timeout,
                            auto_fallback_on_resume_error=auto_fallback,
                            on_event=_on_event,
                            on_interaction=lambda rid, m, p: self._wait_for_interaction(session_id, "codex", rid, m, p),
                            on_session_id=_on_session_id,
                        )
                    else:
                        res = self.claude.run_turn(
                            session_id=session_id,
                            prompt=current_prompt,
                            cwd=rec.cwd,
                            mode=rec.mode,
                            model=effective_model,
                            reasoning_effort=rec.reasoning_effort,
                            remote_session_id=rec.remote_session_id,
                            image_paths=current_imgs,
                            append_system_prompt=current_dev_inst,
                            timeout=eff_timeout,
                            max_api_retries=max_claude_retries,
                            auto_fallback_on_resume_error=auto_fallback,
                            on_event=_on_event,
                            on_session_id=_on_session_id,
                        )

                    last_result = res
                    # 持久化远端会话 ID（保持 session.model 语义为“用户显式覆盖”，不回填覆盖空值）
                    if res.remote_session_id:
                        self.store.update_session(
                            session_id,
                            remote_session_id=res.remote_session_id,
                        )
                    self.store.add_usage(
                        session_id,
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        cached_tokens=res.cached_tokens,
                        cost_usd=res.cost_usd,
                        increment_turn=True,
                    )
                    # 同步写入公共 Token 账本
                    if res.input_tokens > 0 or res.output_tokens > 0:
                        try:
                            record_token_usage(
                                module=f"cli_{rec.provider}",
                                provider=rec.provider,
                                model=res.model or rec.model or rec.provider,
                                user_id=rec.owner_user_id,
                                group_id=rec.group_id,
                                prompt_tokens=res.input_tokens,
                                completion_tokens=res.output_tokens,
                                total_tokens=res.input_tokens + res.output_tokens,
                                source="api",
                            )
                        except Exception as exc:
                            logger.debug(f"[CLI] 写入 Token 账本忽略: {exc}")

                    body = res.final_text or (f"[错误] {res.error}" if res.error else "(执行完成，无文本输出)")
                    self.store.append_message(
                        session_id=session_id,
                        role="assistant",
                        content=body,
                        reasoning=res.reasoning_summary,
                        commands=res.commands_run,
                        files=res.files_changed,
                        diff_text=res.latest_diff,
                        model=res.model or rec.model,
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        cost_usd=res.cost_usd,
                        duration_sec=res.duration_sec,
                        status=res.status,
                    )

                    # 如果运行期间修改了 run/ 下插件代码，自动刷新工具映射
                    if any("run" in str(f.get("path", "")).replace("\\", "/") for f in (res.files_changed or [])):
                        try:
                            from run.core_reply.service.reply_engine import refresh_tools
                            refresh_tools()
                        except Exception:
                            pass

                    # 检查是否有排队中的补充指令（例如 Claude 执行期间收到的纠偏）
                    with self._lock:
                        if run_state.queued_steers and not run_state.cancel_requested and res.status == "completed":
                            next_prompt, next_imgs = run_state.queued_steers.pop(0)
                        else:
                            next_prompt, next_imgs = "", []

                    if next_prompt:
                        current_prompt = next_prompt
                        current_imgs = next_imgs
                        current_dev_inst = ""
                        run_state.streaming_text = ""
                        run_state.streaming_reasoning = ""
                        run_state.current_action = "正在衔接执行排队补充指令..."
                        continue
                    break

                final_status = "idle" if (last_result and last_result.ok) else ("idle" if (last_result and last_result.status == "interrupted") else "error")
                self.store.update_session(session_id, status=final_status)
                updated_sess = self.store.get_session(session_id)
                self.emit(
                    session_id,
                    "turn_interrupted" if (last_result and last_result.status == "interrupted") else "turn_completed",
                    {
                        "result": last_result.to_dict() if last_result else {},
                        "session": updated_sess.to_dict() if updated_sess else {},
                    },
                )
                if not fut.done():
                    fut.set_result(last_result)
                if on_complete and last_result is not None:
                    try:
                        on_complete(last_result)
                    except Exception as cb_exc:
                        logger.warning(f"[CLI] on_complete 回调异常: {cb_exc}")
            except Exception as exc:
                logger.error(f"[CLI] 会话 {session_id} 后台执行异常: {exc}", exc_info=True)
                self.store.update_session(session_id, status="error")
                err_res = TurnResult(
                    ok=False,
                    session_id=session_id,
                    provider=rec.provider,
                    remote_session_id=rec.remote_session_id,
                    status="failed",
                    error=f"内部执行异常: {exc}",
                )
                self.emit(session_id, "error", {"message": err_res.error})
                if not fut.done():
                    fut.set_result(err_res)
                if on_complete:
                    try:
                        on_complete(err_res)
                    except Exception:
                        pass
            finally:
                with self._lock:
                    if self._active_runs.get(session_id) is run_state:
                        self._active_runs.pop(session_id, None)

        threading.Thread(target=_worker, name=f"cli-turn-{session_id}", daemon=True).start()
        return "started", fut, "任务已启动"

    def interrupt_session(self, session_id: str) -> Tuple[bool, str]:
        rec = self.store.get_session(session_id)
        if not rec:
            return False, "会话不存在"

        with self._lock:
            run = self._active_runs.get(session_id)
            if run:
                run.cancel_requested = True
                run.queued_steers.clear()

        # 先解除所有挂起中的交互确认（以 cancel 放行阻塞线程）
        for inter in self.get_pending_interactions(session_id=session_id):
            self.resolve_interaction(inter.request_id, decision="cancel", resolved_by="interrupt")

        if rec.provider == "codex":
            if rec.remote_session_id:
                return self.codex.interrupt_turn(rec.remote_session_id)
            return False, "当前没有可中断的 Codex 任务"
        return self.claude.interrupt_turn(session_id)

    def shutdown(self) -> None:
        with self._lock:
            sids = list(self._active_runs.keys())
        for sid in sids:
            try:
                self.interrupt_session(sid)
            except Exception:
                pass
        self.codex.close()
        self.claude.close()
        slot = _get_global_runtime_slot()
        with slot["lock"]:
            if slot.get("instance") is self:
                slot["instance"] = None


_GLOBAL_RUNTIME_ATTR = "_eridanus_cli_bridge_runtime_slot"


def _compute_module_code_stamp() -> Tuple[float, ...]:
    """在模块加载时固化 cli_bridge 核心源码 mtime 元组，用于严格单调判定是否发生真实代码更新。"""
    base = os.path.dirname(os.path.abspath(__file__))
    files = (
        os.path.join(base, "runtime.py"),
        os.path.join(base, "backends", "codex_backend.py"),
        os.path.join(base, "backends", "claude_backend.py"),
    )
    stamps: List[float] = []
    for fp in files:
        try:
            stamps.append(round(os.path.getmtime(fp), 3))
        except OSError:
            stamps.append(0.0)
    return tuple(stamps)


_MODULE_CODE_STAMP: Tuple[float, ...] = _compute_module_code_stamp()


def _get_global_runtime_slot() -> Dict[str, Any]:
    """
    将全局单例槽位挂载到 sys 上，跨越双适配器/插件管理器对 sys.modules 的重复加载边界：
    - 同一版本源码被主/副 Bot、core_reply、WebUI 多次加载时，严格共享同一个 CLIBridgeRuntime 实例，
      彻底杜绝多份 codex app-server 互抢写入锁或乒乓互杀。
    - 仅当磁盘源码 mtime 严格递增（真实代码热更新）且当前无运行中任务时，才单向升级替换旧实例。
    """
    slot = getattr(sys, _GLOBAL_RUNTIME_ATTR, None)
    if not isinstance(slot, dict) or "lock" not in slot:
        slot = {
            "lock": threading.RLock(),
            "instance": None,
            "code_stamp": None,
            "atexit_registered": False,
        }
        setattr(sys, _GLOBAL_RUNTIME_ATTR, slot)
    if not slot.get("atexit_registered"):
        def _cleanup_on_exit() -> None:
            inst = slot.get("instance")
            if inst is not None:
                try:
                    inst.shutdown()
                except Exception:
                    pass
        atexit.register(_cleanup_on_exit)
        slot["atexit_registered"] = True
    return slot


_runtime_singleton: Optional[CLIBridgeRuntime] = None


def get_cli_runtime() -> CLIBridgeRuntime:
    global _runtime_singleton
    slot = _get_global_runtime_slot()
    with slot["lock"]:
        existing = slot.get("instance")
        if existing is not None:
            old_stamp = slot.get("code_stamp")
            if old_stamp is None:
                slot["code_stamp"] = _MODULE_CODE_STAMP
                _runtime_singleton = existing
                return existing
            # 仅当本模块源码时间戳严格大于当前运行实例，且当前无正在执行的 CLI 任务时，才单向升级
            if _MODULE_CODE_STAMP > old_stamp and not getattr(existing, "_active_runs", None):
                logger.info("CLI bridge: 检测到源码更新热重载，先释放旧 Runtime 及 Codex app-server 写入锁...")
                try:
                    existing.shutdown()
                except Exception as exc:
                    logger.warning(f"CLI bridge: 释放旧 Runtime 异常: {exc}")
                slot["instance"] = None
            else:
                _runtime_singleton = existing
                return existing
        inst = CLIBridgeRuntime()
        slot["instance"] = inst
        slot["code_stamp"] = _MODULE_CODE_STAMP
        _runtime_singleton = inst
        return inst

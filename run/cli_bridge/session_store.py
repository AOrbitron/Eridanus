# -*- coding: utf-8 -*-
"""
CLI Bridge v2 持久化存储（SQLite WAL 模式）：
- cli_sessions：多会话元数据、工作目录、权限档位、模型、Token/费用累计、通道默认激活标记
- cli_messages：结构化多轮消息记录（用户指令、纠偏指令、回复正文、思考摘要、执行命令、修改文件、Diff）
- cli_bot_msg_links：Bot 发出的 CLI 消息 ID -> session_id 映射，支持 QQ 引用回复自动续聊
启动时自动兼容迁移旧版 data/cli_bridge_sessions.json，零数据丢失。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    PermissionMode,
    ProviderType,
    SessionRecord,
    canonical_cwd,
    normalize_effort,
    normalize_mode,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_DB_PATH = os.path.join(REPO_ROOT, "data", "dataBase", "cli_bridge.db")
LEGACY_JSON_PATH = os.path.join(REPO_ROOT, "data", "cli_bridge_sessions.json")


class CLISessionStore:
    def __init__(self, db_path: str = DEFAULT_DB_PATH, legacy_json_path: str = LEGACY_JSON_PATH):
        self.db_path = db_path
        self.legacy_json_path = legacy_json_path
        self._lock = threading.RLock()
        self._ensure_schema()
        self._migrate_legacy_json_if_needed()

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=8.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS cli_sessions (
                        session_id TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        cwd TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'full-auto',
                        model TEXT NOT NULL DEFAULT '',
                        reasoning_effort TEXT NOT NULL DEFAULT '',
                        remote_session_id TEXT NOT NULL DEFAULT '',
                        channel_key TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT 'webui',
                        owner_user_id TEXT,
                        group_id TEXT,
                        status TEXT NOT NULL DEFAULT 'idle',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_prompt TEXT NOT NULL DEFAULT '',
                        turn_count INTEGER NOT NULL DEFAULT 0,
                        total_input_tokens INTEGER NOT NULL DEFAULT 0,
                        total_output_tokens INTEGER NOT NULL DEFAULT 0,
                        total_cached_tokens INTEGER NOT NULL DEFAULT 0,
                        total_cost_usd REAL NOT NULL DEFAULT 0.0,
                        is_active_for_channel INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_cli_sessions_channel
                        ON cli_sessions(channel_key, provider, is_active_for_channel, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_cli_sessions_updated
                        ON cli_sessions(updated_at DESC);

                    CREATE TABLE IF NOT EXISTS cli_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL DEFAULT '',
                        reasoning TEXT NOT NULL DEFAULT '',
                        commands_json TEXT NOT NULL DEFAULT '[]',
                        files_json TEXT NOT NULL DEFAULT '[]',
                        diff_text TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        cost_usd REAL NOT NULL DEFAULT 0.0,
                        duration_sec REAL NOT NULL DEFAULT 0.0,
                        status TEXT NOT NULL DEFAULT 'completed',
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_cli_messages_session
                        ON cli_messages(session_id, id ASC);

                    CREATE TABLE IF NOT EXISTS cli_bot_msg_links (
                        bot_msg_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        channel_key TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_cli_bot_msg_created
                        ON cli_bot_msg_links(created_at DESC);

                    CREATE TABLE IF NOT EXISTS cli_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                # 兼容旧版数据库：自动补充 reasoning_effort 字段
                cols = {r[1] for r in conn.execute("PRAGMA table_info(cli_sessions)").fetchall()}
                if "reasoning_effort" not in cols:
                    conn.execute("ALTER TABLE cli_sessions ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
                # 服务重启后，将遗留的 running / waiting_interaction 状态复位为 idle
                conn.execute(
                    "UPDATE cli_sessions SET status='idle' WHERE status IN ('running', 'waiting_interaction')"
                )
                # 自愈历史会话 updated_at：以 cli_messages 中最后一条消息的真实时间为准，
                # 修正此前批量清理旧模型时误刷 updated_at 导致的左侧会话列表乱序问题
                conn.execute(
                    """
                    UPDATE cli_sessions
                    SET updated_at = (
                        SELECT MAX(m.created_at) FROM cli_messages m WHERE m.session_id = cli_sessions.session_id
                    )
                    WHERE EXISTS (
                        SELECT 1 FROM cli_messages m WHERE m.session_id = cli_sessions.session_id
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _migrate_legacy_json_if_needed(self) -> None:
        if not self.legacy_json_path or not os.path.isfile(self.legacy_json_path):
            return
        with self._lock:
            conn = self._connect()
            try:
                migrated = conn.execute(
                    "SELECT value FROM cli_meta WHERE key='legacy_json_migrated'"
                ).fetchone()
                if migrated:
                    return
                with open(self.legacy_json_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    default_cwd = canonical_cwd(REPO_ROOT)
                    for legacy_key, item in raw.items():
                        parts = str(legacy_key).split(":")
                        if len(parts) < 3:
                            continue
                        uid_str, gid_str, provider = parts[0], parts[1], parts[2].lower()
                        if provider not in ("codex", "claude"):
                            continue
                        remote_id = item if isinstance(item, str) else str((item or {}).get("session_id") or "")
                        if not remote_id:
                            continue
                        created = float((item or {}).get("created_at") or time.time()) if isinstance(item, dict) else time.time()
                        updated = float((item or {}).get("updated_at") or created) if isinstance(item, dict) else created
                        last_prompt = str((item or {}).get("last_prompt") or "") if isinstance(item, dict) else ""
                        # 跳过测试残留 key
                        if uid_str.startswith("test_"):
                            continue
                        gid = None if gid_str in ("", "None", "null") else gid_str
                        ch_key = f"{uid_str}:{gid or 'private'}"
                        sid = f"cli_{uuid.uuid4().hex[:10]}"
                        title = (last_prompt.splitlines()[0][:28] if last_prompt else f"迁移会话 ({provider})")
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO cli_sessions(
                                session_id, provider, title, cwd, mode, model, remote_session_id,
                                channel_key, source, owner_user_id, group_id, status,
                                created_at, updated_at, last_prompt, turn_count, is_active_for_channel
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                sid, provider, title, default_cwd, "full-auto", "", remote_id,
                                ch_key, "qq", uid_str, gid, "idle",
                                created, updated, last_prompt[:200], 1, 1,
                            ),
                        )
                conn.execute(
                    "INSERT OR REPLACE INTO cli_meta(key, value) VALUES('legacy_json_migrated', ?)",
                    (str(int(time.time())),),
                )
                conn.commit()
            except Exception:
                pass
            finally:
                conn.close()

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> SessionRecord:
        keys = row.keys()
        eff_updated = (
            float(row["last_active_at"] or 0)
            if "last_active_at" in keys and row["last_active_at"] is not None
            else float(row["updated_at"] or 0)
        )
        return SessionRecord(
            session_id=row["session_id"],
            provider=row["provider"],
            title=row["title"] or "",
            cwd=row["cwd"] or canonical_cwd(REPO_ROOT),
            mode=normalize_mode(row["mode"], "full-auto"),
            model=row["model"] or "",
            reasoning_effort=(row["reasoning_effort"] or "") if "reasoning_effort" in keys else "",
            remote_session_id=row["remote_session_id"] or "",
            channel_key=row["channel_key"] or "",
            source=row["source"] or "webui",
            owner_user_id=row["owner_user_id"],
            group_id=row["group_id"],
            status=row["status"] or "idle",
            created_at=float(row["created_at"] or 0),
            updated_at=eff_updated,
            last_prompt=row["last_prompt"] or "",
            turn_count=int(row["turn_count"] or 0),
            total_input_tokens=int(row["total_input_tokens"] or 0),
            total_output_tokens=int(row["total_output_tokens"] or 0),
            total_cached_tokens=int(row["total_cached_tokens"] or 0),
            total_cost_usd=float(row["total_cost_usd"] or 0.0),
            is_active_for_channel=bool(row["is_active_for_channel"]),
        )

    def create_session(
        self,
        provider: ProviderType,
        cwd: Optional[str] = None,
        mode: PermissionMode = "full-auto",
        model: str = "",
        reasoning_effort: str = "",
        title: str = "",
        channel_key: str = "",
        source: str = "webui",
        owner_user_id: Optional[str] = None,
        group_id: Optional[str] = None,
        activate: bool = True,
    ) -> SessionRecord:
        now = time.time()
        sid = f"cli_{uuid.uuid4().hex[:10]}"
        norm_cwd = canonical_cwd(cwd or REPO_ROOT)
        norm_mode = normalize_mode(mode, "full-auto")
        norm_effort = normalize_effort(reasoning_effort, provider=provider, default="")
        clean_title = (title or "").strip() or f"{provider.capitalize()} · {os.path.basename(norm_cwd) or norm_cwd}"

        with self._lock:
            conn = self._connect()
            try:
                if activate and channel_key:
                    conn.execute(
                        "UPDATE cli_sessions SET is_active_for_channel=0 WHERE channel_key=? AND provider=?",
                        (channel_key, provider),
                    )
                conn.execute(
                    """
                    INSERT INTO cli_sessions(
                        session_id, provider, title, cwd, mode, model, reasoning_effort, remote_session_id,
                        channel_key, source, owner_user_id, group_id, status,
                        created_at, updated_at, last_prompt, turn_count, is_active_for_channel
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        sid, provider, clean_title, norm_cwd, norm_mode, model or "", norm_effort, "",
                        channel_key or "", source or "webui",
                        str(owner_user_id) if owner_user_id is not None else None,
                        str(group_id) if group_id is not None else None,
                        "idle", now, now, "", 0, 1 if (activate and channel_key) else 0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        rec = self.get_session(sid)
        assert rec is not None
        return rec

    def get_session(self, session_id: str) -> Optional[SessionRecord]:
        if not session_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM cli_sessions WHERE session_id=?", (session_id,)).fetchone()
                return self._row_to_session(row) if row else None
            finally:
                conn.close()

    def get_active_session(self, channel_key: str, provider: ProviderType) -> Optional[SessionRecord]:
        if not channel_key:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM cli_sessions
                    WHERE channel_key=? AND provider=?
                    ORDER BY is_active_for_channel DESC, updated_at DESC
                    LIMIT 1
                    """,
                    (channel_key, provider),
                ).fetchone()
                return self._row_to_session(row) if row else None
            finally:
                conn.close()

    def set_active_session(self, channel_key: str, session_id: str) -> Optional[SessionRecord]:
        rec = self.get_session(session_id)
        if not rec:
            return None
        with self._lock:
            conn = self._connect()
            try:
                if channel_key:
                    conn.execute(
                        "UPDATE cli_sessions SET is_active_for_channel=0 WHERE channel_key=? AND provider=?",
                        (channel_key, rec.provider),
                    )
                    conn.execute(
                        "UPDATE cli_sessions SET is_active_for_channel=1, channel_key=? WHERE session_id=?",
                        (channel_key, session_id),
                    )
                conn.commit()
            finally:
                conn.close()
        return self.get_session(session_id)

    def list_sessions(
        self,
        channel_key: Optional[str] = None,
        provider: Optional[str] = None,
        limit: int = 80,
    ) -> List[SessionRecord]:
        clauses = []
        params: List[Any] = []
        if channel_key:
            clauses.append("channel_key=?")
            params.append(channel_key)
        if provider:
            clauses.append("provider=?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT s.*,
                   COALESCE(
                       (SELECT MAX(m.created_at) FROM cli_messages m WHERE m.session_id = s.session_id),
                       s.updated_at,
                       s.created_at
                   ) AS last_active_at
            FROM cli_sessions s
            {where}
            ORDER BY last_active_at DESC, s.created_at DESC, s.session_id DESC
            LIMIT ?
        """
        params.append(max(1, min(int(limit or 80), 300)))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_session(r) for r in rows]
            finally:
                conn.close()

    def update_session(self, session_id: str, *, touch_updated_at: bool = False, **fields: Any) -> Optional[SessionRecord]:
        allowed = {
            "title", "cwd", "mode", "model", "reasoning_effort", "remote_session_id", "status",
            "last_prompt", "turn_count", "total_input_tokens", "total_output_tokens",
            "total_cached_tokens", "total_cost_usd", "updated_at", "channel_key",
            "is_active_for_channel",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_session(session_id)
        if "cwd" in updates and updates["cwd"]:
            updates["cwd"] = canonical_cwd(updates["cwd"])
        if "mode" in updates:
            updates["mode"] = normalize_mode(updates["mode"], "full-auto")
        if "reasoning_effort" in updates:
            updates["reasoning_effort"] = normalize_effort(updates["reasoning_effort"], default="")
        # 仅在显式要求或提交新指令（last_prompt）时刷新 updated_at，
        # 避免改配置/状态复位/回写 remote_session_id 时打乱会话时间排序
        if "updated_at" not in updates and (touch_updated_at or "last_prompt" in updates):
            updates["updated_at"] = time.time()

        cols = ", ".join(f"{k}=?" for k in updates.keys())
        vals = list(updates.values()) + [session_id]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE cli_sessions SET {cols} WHERE session_id=?", vals)
                conn.commit()
            finally:
                conn.close()
        return self.get_session(session_id)

    def add_usage(
        self,
        session_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        cost_usd: float = 0.0,
        increment_turn: bool = True,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE cli_sessions
                    SET total_input_tokens = total_input_tokens + ?,
                        total_output_tokens = total_output_tokens + ?,
                        total_cached_tokens = total_cached_tokens + ?,
                        total_cost_usd = total_cost_usd + ?,
                        turn_count = turn_count + ?,
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        max(0, int(input_tokens or 0)),
                        max(0, int(output_tokens or 0)),
                        max(0, int(cached_tokens or 0)),
                        max(0.0, float(cost_usd or 0.0)),
                        1 if increment_turn else 0,
                        time.time(),
                        session_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM cli_sessions WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM cli_messages WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM cli_bot_msg_links WHERE session_id=?", (session_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def clear_channel_active(self, channel_key: str, provider: ProviderType) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE cli_sessions SET is_active_for_channel=0 WHERE channel_key=? AND provider=? AND is_active_for_channel=1",
                    (channel_key, provider),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        """读取持久化元数据键值（cli_meta 表）。"""
        k = str(key or "").strip()
        if not k:
            return default
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM cli_meta WHERE key=?", (k,)).fetchone()
                return str(row["value"]) if row is not None else default
            finally:
                conn.close()

    def set_meta(self, key: str, value: str) -> None:
        """写入持久化元数据键值（cli_meta 表）。"""
        k = str(key or "").strip()
        if not k:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO cli_meta(key, value) VALUES (?, ?)",
                    (k, str(value if value is not None else "")),
                )
                conn.commit()
            finally:
                conn.close()

    def clear_all_session_models(self, provider: ProviderType) -> int:
        """清除指定引擎所有会话的独立模型覆盖（不改动 updated_at，保持历史会话按真实对话时间排序）。"""
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE cli_sessions SET model='' WHERE provider=? AND model!=''",
                    (provider,),
                )
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def reset_stale_models(self, provider: ProviderType, stale_model: str) -> int:
        """当外部 CLI 默认配置切换（如 CC Switch）时，将旧默认模型会话复位为跟随默认（不改动 updated_at）。"""
        target = (stale_model or "").strip()
        if not target:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE cli_sessions SET model='' WHERE provider=? AND model=?",
                    (provider, target),
                )
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        reasoning: str = "",
        commands: Optional[List[Dict[str, Any]]] = None,
        files: Optional[List[Dict[str, Any]]] = None,
        diff_text: str = "",
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        duration_sec: float = 0.0,
        status: str = "completed",
    ) -> int:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO cli_messages(
                        session_id, role, content, reasoning, commands_json, files_json,
                        diff_text, model, input_tokens, output_tokens, cost_usd,
                        duration_sec, status, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        session_id,
                        role,
                        content or "",
                        (reasoning or "")[:12000],
                        json.dumps(commands or [], ensure_ascii=False)[:32000],
                        json.dumps(files or [], ensure_ascii=False)[:32000],
                        (diff_text or "")[:60000],
                        model or "",
                        int(input_tokens or 0),
                        int(output_tokens or 0),
                        float(cost_usd or 0.0),
                        float(duration_sec or 0.0),
                        status or "completed",
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE cli_sessions SET updated_at=? WHERE session_id=?",
                    (now, session_id),
                )
                conn.commit()
                return int(cur.lastrowid or 0)
            finally:
                conn.close()

    def list_messages(self, session_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        lim = max(1, min(int(limit or 100), 300))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM cli_messages WHERE session_id=? ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (session_id, lim),
                ).fetchall()
                out: List[Dict[str, Any]] = []
                for r in rows:
                    try:
                        cmds = json.loads(r["commands_json"] or "[]")
                    except Exception:
                        cmds = []
                    try:
                        files = json.loads(r["files_json"] or "[]")
                    except Exception:
                        files = []
                    out.append({
                        "id": int(r["id"]),
                        "session_id": r["session_id"],
                        "role": r["role"],
                        "content": r["content"] or "",
                        "reasoning": r["reasoning"] or "",
                        "commands": cmds,
                        "files": files,
                        "diff_text": r["diff_text"] or "",
                        "model": r["model"] or "",
                        "input_tokens": int(r["input_tokens"] or 0),
                        "output_tokens": int(r["output_tokens"] or 0),
                        "cost_usd": float(r["cost_usd"] or 0.0),
                        "duration_sec": float(r["duration_sec"] or 0.0),
                        "status": r["status"] or "completed",
                        "created_at": float(r["created_at"] or 0.0),
                    })
                return out
            finally:
                conn.close()

    def link_bot_message(self, bot_msg_id: str, session_id: str, channel_key: str = "") -> None:
        mid = str(bot_msg_id or "").strip()
        if not mid or not session_id:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO cli_bot_msg_links(bot_msg_id, session_id, channel_key, created_at) VALUES (?,?,?,?)",
                    (mid, session_id, channel_key or "", time.time()),
                )
                conn.execute(
                    """
                    DELETE FROM cli_bot_msg_links WHERE bot_msg_id NOT IN (
                        SELECT bot_msg_id FROM cli_bot_msg_links ORDER BY created_at DESC LIMIT 2000
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def resolve_bot_message_link(self, bot_msg_id: str) -> Optional[Tuple[str, str]]:
        """返回 (session_id, channel_key)，用于校验引用回复者通道归属。"""
        mid = str(bot_msg_id or "").strip()
        if not mid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT session_id, channel_key FROM cli_bot_msg_links WHERE bot_msg_id=?",
                    (mid,),
                ).fetchone()
                if not row:
                    return None
                return (str(row["session_id"]), str(row["channel_key"] or ""))
            finally:
                conn.close()

    def resolve_bot_message(self, bot_msg_id: str) -> Optional[str]:
        link = self.resolve_bot_message_link(bot_msg_id)
        return link[0] if link else None


_store_singleton: Optional[CLISessionStore] = None
_store_lock = threading.Lock()


def get_session_store() -> CLISessionStore:
    global _store_singleton
    with _store_lock:
        if _store_singleton is None:
            _store_singleton = CLISessionStore()
        return _store_singleton

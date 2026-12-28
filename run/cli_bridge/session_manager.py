# -*- coding: utf-8 -*-
"""兼容层：保留旧版 session_manager 导入签名，底层统一委托给 SQLite CLISessionStore。"""

from __future__ import annotations

from typing import Optional, Dict, Any

from .session_store import get_session_store


def _split_legacy_key(key: str):
    parts = str(key or "").split(":")
    if len(parts) >= 3:
        uid, gid, provider = parts[0], parts[1], parts[2].lower()
        ch = f"{uid}:{'private' if gid in ('', 'None', 'null') else gid}"
        return ch, provider if provider in ("codex", "claude") else "codex"
    return str(key or ""), "codex"


def get_session_id(key: str) -> Optional[str]:
    ch, provider = _split_legacy_key(key)
    rec = get_session_store().get_active_session(ch, provider)
    return rec.remote_session_id if (rec and rec.remote_session_id) else None


def get_session_info(key: str) -> Optional[Dict[str, Any]]:
    ch, provider = _split_legacy_key(key)
    rec = get_session_store().get_active_session(ch, provider)
    if not rec:
        return None
    return {
        "session_id": rec.remote_session_id or rec.session_id,
        "local_session_id": rec.session_id,
        "cwd": rec.cwd,
        "mode": rec.mode,
        "model": rec.model,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "last_prompt": rec.last_prompt,
    }


def save_session(key: str, session_id: str, prompt: str = "") -> None:
    ch, provider = _split_legacy_key(key)
    store = get_session_store()
    rec = store.get_active_session(ch, provider)
    if rec is None:
        rec = store.create_session(provider=provider, channel_key=ch, source="qq")
    store.update_session(rec.session_id, remote_session_id=session_id, last_prompt=(prompt or "")[:200])


def clear_session(key: str) -> bool:
    ch, provider = _split_legacy_key(key)
    return get_session_store().clear_channel_active(ch, provider)


def clear_all_sessions_for_user(user_id: int) -> int:
    store = get_session_store()
    prefix = f"{user_id}:"
    count = 0
    for rec in store.list_sessions(limit=200):
        if rec.channel_key.startswith(prefix):
            if store.delete_session(rec.session_id):
                count += 1
    return count

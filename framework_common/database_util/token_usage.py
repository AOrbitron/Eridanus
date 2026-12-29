# -*- coding: utf-8 -*-
"""
token_usage.py
公共层 LLM Token 统计与持久化账本（完全独立于 run/ai_llm，零外部依赖）。

核心策略：
1. 优先采用上游接口返回的精确 usage（兼容 OpenAI `usage` 与 Gemini `usageMetadata`）；
2. 若上游未返回或返回全 0，自动降级到本地轻量 BPE 近似估算器（支持中英混合、代码、多模态图片、工具定义与工具调用、思考链输出），并明确标记 source="estimated"；
3. 持久化写入 data/dataBase/token_usage.db（全局总账 + 单用户总账 + 明细流水，支持今日/24小时/模块/模型/单用户统计）。
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TOKEN_DB_PATH = os.path.join(_REPO_ROOT, "data", "dataBase", "token_usage.db")

_DB_LOCK = threading.Lock()
_DB_INITIALIZED = False

# Regex buckets for fast, zero-dependency BPE-like local estimation
_RE_CJK = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef\uac00-\ud7af]")
_RE_ASCII_WORD = re.compile(r"[A-Za-z0-9_]+")
_RE_EMOJI_NON_BMP = re.compile(r"[\U00010000-\U0010ffff]")
_RE_PUNCT = re.compile(r"[^\sA-Za-z0-9_\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef\uac00-\ud7af\U00010000-\U0010ffff]")

# Conservative per-image token estimate (Gemini tile = 258, OpenAI medium ~ 255-340)
IMAGE_ESTIMATE_TOKENS = 258
MESSAGE_OVERHEAD_TOKENS = 4
REPLY_PRIMER_TOKENS = 3


def estimate_text_tokens(text: Optional[str]) -> int:
    """
    零外部依赖的本地轻量 Token 估算器（逼近主流现代 BPE：o200k / cl100k / Gemini）。
    - CJK 字符（中/日/韩及全角标点）：约 0.78 token/字
    - 英文/数字/标识符片段：每 ~3.8 字符 1 token（至少 1）
    - 非 BMP Emoji：约 1.5 token/个
    - 其余半角符号：约 0.55 token/个
    """
    if not text:
        return 0
    s = str(text)
    if not s.strip():
        return max(1, len(s) // 8) if s else 0

    cjk_count = len(_RE_CJK.findall(s))
    emoji_count = len(_RE_EMOJI_NON_BMP.findall(s))
    punct_count = len(_RE_PUNCT.findall(s))

    word_tokens = 0.0
    for m in _RE_ASCII_WORD.finditer(s):
        seg_len = m.end() - m.start()
        if seg_len <= 4:
            word_tokens += 1.0
        else:
            word_tokens += math.ceil(seg_len / 3.8)

    total = cjk_count * 0.78 + word_tokens + emoji_count * 1.5 + punct_count * 0.55
    return max(1, int(round(total)))


def _estimate_content_obj(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return estimate_text_tokens(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += estimate_text_tokens(part)
            elif isinstance(part, dict):
                ptype = part.get("type", "")
                if ptype == "text" or "text" in part:
                    total += estimate_text_tokens(part.get("text", ""))
                elif ptype == "image_url" or "inlineData" in part or "fileData" in part:
                    total += IMAGE_ESTIMATE_TOKENS
                elif "functionCall" in part or "functionResponse" in part:
                    try:
                        total += estimate_text_tokens(json.dumps(part, ensure_ascii=False, separators=(",", ":")))
                    except Exception:
                        total += 16
                else:
                    try:
                        total += estimate_text_tokens(json.dumps(part, ensure_ascii=False, separators=(",", ":")))
                    except Exception:
                        pass
        return total
    if isinstance(content, dict):
        try:
            return estimate_text_tokens(json.dumps(content, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            return estimate_text_tokens(str(content))
    return estimate_text_tokens(str(content))


def estimate_messages_tokens(
    messages: Optional[List[Dict[str, Any]]] = None,
    system_prompt: str = "",
    tools: Any = None,
) -> int:
    """估算单次 LLM 请求的输入 Prompt Token 数（含 system_prompt、历史消息、多模态图片、工具声明）。"""
    total = REPLY_PRIMER_TOKENS
    if system_prompt:
        total += MESSAGE_OVERHEAD_TOKENS + estimate_text_tokens(system_prompt)
    if messages:
        for msg in messages:
            total += MESSAGE_OVERHEAD_TOKENS
            if isinstance(msg, dict):
                if "parts" in msg:
                    # Gemini contents 结构
                    total += _estimate_content_obj(msg.get("parts"))
                else:
                    total += _estimate_content_obj(msg.get("content"))
                if msg.get("tool_calls"):
                    try:
                        total += estimate_text_tokens(
                            json.dumps(msg["tool_calls"], ensure_ascii=False, separators=(",", ":"))
                        )
                    except Exception:
                        pass
            else:
                total += estimate_text_tokens(str(msg))
    if tools:
        try:
            total += estimate_text_tokens(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            pass
    return max(1, total)


def estimate_output_tokens(
    output_text: str = "",
    reasoning_text: str = "",
    tool_calls: Any = None,
) -> int:
    """估算单次 LLM 响应的输出 Completion Token 数（含正文、思考链、工具调用 JSON）。"""
    total = 0
    if output_text:
        total += estimate_text_tokens(output_text)
    if reasoning_text:
        total += estimate_text_tokens(reasoning_text)
    if tool_calls:
        try:
            total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            pass
    return max(0, total)


def extract_api_usage(payload: Any) -> Optional[Tuple[int, int, int]]:
    """
    从上游响应 dict 中提取精确的 (prompt_tokens, completion_tokens, total_tokens)。
    支持 OpenAI `usage` 与 Gemini `usageMetadata`。若不存在或全为 0 则返回 None。
    """
    if not isinstance(payload, dict):
        return None

    # 1. OpenAI 兼容格式
    usage = payload.get("usage")
    if isinstance(usage, dict):
        p = max(0, int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0))
        c = max(0, int(usage.get("completion_tokens") or usage.get("output_tokens") or 0))
        t = max(0, int(usage.get("total_tokens") or 0))
        if t < p + c:
            t = p + c
        if t > 0:
            return (p, c, t)

    # 2. Gemini usageMetadata 格式
    meta = payload.get("usageMetadata")
    if isinstance(meta, dict):
        p = max(0, int(meta.get("promptTokenCount") or 0))
        cand = max(0, int(meta.get("candidatesTokenCount") or 0))
        thoughts = max(0, int(meta.get("thoughtsTokenCount") or 0))
        c = cand + thoughts
        t = max(0, int(meta.get("totalTokenCount") or 0))
        if c <= 0 and t > p:
            c = t - p
        if t < p + c:
            t = p + c
        if t > 0:
            return (p, c, t)

    return None


def _ensure_db(conn: sqlite3.Connection) -> None:
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS token_usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            date TEXT NOT NULL,
            hour INTEGER NOT NULL,
            user_id TEXT DEFAULT '',
            group_id TEXT DEFAULT '',
            module TEXT NOT NULL DEFAULT 'core_reply',
            provider TEXT DEFAULT '',
            model TEXT DEFAULT '',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'estimated'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_token_logs_date_hour ON token_usage_logs(date, hour)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_token_logs_user ON token_usage_logs(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_token_logs_module ON token_usage_logs(module)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS token_user_totals (
            user_id TEXT PRIMARY KEY,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            api_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_tokens INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0,
            last_model TEXT DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS token_global_totals (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            api_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_tokens INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO token_global_totals
            (id, prompt_tokens, completion_tokens, total_tokens, api_tokens, estimated_tokens, call_count, updated_at)
        VALUES (1, 0, 0, 0, 0, 0, 0, 0)
        """
    )
    conn.commit()
    _DB_INITIALIZED = True


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    target = db_path or TOKEN_DB_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    conn = sqlite3.connect(target, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _norm_id(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("", "none", "null", "0"):
        return ""
    return s


def record_token_usage(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: Optional[int] = None,
    source: str = "estimated",
    module: str = "core_reply",
    provider: str = "",
    model: str = "",
    user_id: Any = None,
    group_id: Any = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """将一次 LLM 调用的 Token 消耗原子写入 token_usage.db（全局总账 + 单用户总账 + 流水）。"""
    p = max(0, int(prompt_tokens or 0))
    c = max(0, int(completion_tokens or 0))
    raw_t = int(total_tokens) if total_tokens is not None else (p + c)
    t = max(p + c, raw_t)
    if t <= 0:
        return {"total_tokens": 0, "source": source}

    src = "api" if source == "api" else "estimated"
    api_inc = t if src == "api" else 0
    est_inc = t if src == "estimated" else 0
    uid = _norm_id(user_id)
    gid = _norm_id(group_id)
    now_ts = time.time()
    dt_now = datetime.datetime.fromtimestamp(now_ts)
    day_str = dt_now.strftime("%Y-%m-%d")
    hr = dt_now.hour

    try:
        with _DB_LOCK:
            conn = _connect(db_path)
            try:
                if db_path and db_path != TOKEN_DB_PATH:
                    # 单元测试使用自定义临时路径时每次确保建表
                    global _DB_INITIALIZED
                    prev = _DB_INITIALIZED
                    _DB_INITIALIZED = False
                    _ensure_db(conn)
                    _DB_INITIALIZED = prev
                else:
                    _ensure_db(conn)

                conn.execute(
                    """
                    INSERT INTO token_usage_logs
                        (ts, date, hour, user_id, group_id, module, provider, model,
                         prompt_tokens, completion_tokens, total_tokens, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (now_ts, day_str, hr, uid, gid, str(module or "core_reply"), str(provider or ""), str(model or ""), p, c, t, src),
                )
                conn.execute(
                    """
                    UPDATE token_global_totals
                    SET prompt_tokens = prompt_tokens + ?,
                        completion_tokens = completion_tokens + ?,
                        total_tokens = total_tokens + ?,
                        api_tokens = api_tokens + ?,
                        estimated_tokens = estimated_tokens + ?,
                        call_count = call_count + 1,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (p, c, t, api_inc, est_inc, now_ts),
                )
                if uid:
                    conn.execute(
                        """
                        INSERT INTO token_user_totals
                            (user_id, prompt_tokens, completion_tokens, total_tokens,
                             api_tokens, estimated_tokens, call_count, last_model, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                            completion_tokens = completion_tokens + excluded.completion_tokens,
                            total_tokens = total_tokens + excluded.total_tokens,
                            api_tokens = api_tokens + excluded.api_tokens,
                            estimated_tokens = estimated_tokens + excluded.estimated_tokens,
                            call_count = call_count + 1,
                            last_model = CASE WHEN excluded.last_model != '' THEN excluded.last_model ELSE last_model END,
                            updated_at = excluded.updated_at
                        """,
                        (uid, p, c, t, api_inc, est_inc, str(model or ""), now_ts),
                    )
                conn.commit()
            finally:
                conn.close()
    except Exception:
        # Token 记账绝不阻断主对话流程
        pass

    return {
        "prompt_tokens": p,
        "completion_tokens": c,
        "total_tokens": t,
        "source": src,
    }


def resolve_and_record_usage(
    *,
    api_usage: Optional[Tuple[int, int, int]] = None,
    messages: Optional[List[Dict[str, Any]]] = None,
    system_prompt: str = "",
    tools: Any = None,
    output_text: str = "",
    reasoning_text: str = "",
    tool_calls: Any = None,
    module: str = "core_reply",
    provider: str = "",
    model: str = "",
    user_id: Any = None,
    group_id: Any = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    统一记录入口：
    - 若上游接口已返回有效 api_usage (p, c, t)，优先按精确值入账（source="api"）；
    - 否则自动使用本地近似算法计算输入与输出 Token（source="estimated"）。
    """
    if api_usage is not None:
        p, c, t = api_usage
        if t > 0:
            # 某些中转只回传 total_tokens 而不拆分 prompt/completion，按本地估算比例拆回以便图表展示
            if p <= 0 and c <= 0:
                ep = estimate_messages_tokens(messages, system_prompt, tools)
                ec = estimate_output_tokens(output_text, reasoning_text, tool_calls)
                denom = max(1, ep + ec)
                p = int(round(t * (ep / denom)))
                c = max(0, t - p)
            return record_token_usage(
                prompt_tokens=p,
                completion_tokens=c,
                total_tokens=t,
                source="api",
                module=module,
                provider=provider,
                model=model,
                user_id=user_id,
                group_id=group_id,
                db_path=db_path,
            )

    est_p = estimate_messages_tokens(messages, system_prompt, tools)
    est_c = estimate_output_tokens(output_text, reasoning_text, tool_calls)
    return record_token_usage(
        prompt_tokens=est_p,
        completion_tokens=est_c,
        total_tokens=est_p + est_c,
        source="estimated",
        module=module,
        provider=provider,
        model=model,
        user_id=user_id,
        group_id=group_id,
        db_path=db_path,
    )


def get_token_summary(day_str: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """给 WebUI 总览 / 趋势图 / 模块分布提供的快速汇总查询。"""
    target_day = day_str or datetime.date.today().isoformat()
    empty = {
        "date": target_day,
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "api_tokens": 0,
        "estimated_tokens": 0,
        "call_count": 0,
        "tracked_users": 0,
        "today_total": 0,
        "today_prompt": 0,
        "today_completion": 0,
        "today_api": 0,
        "today_estimated": 0,
        "today_calls": 0,
        "hourly": [
            {"hour": f"{i:02d}:00", "prompt": 0, "completion": 0, "total": 0, "api": 0, "estimated": 0}
            for i in range(24)
        ],
        "by_module": [],
        "by_model": [],
        "top_users": [],
    }
    target = db_path or TOKEN_DB_PATH
    if not os.path.isfile(target):
        return empty

    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            g = conn.execute("SELECT * FROM token_global_totals WHERE id = 1").fetchone()
            if g:
                gp = int(g["prompt_tokens"] or 0)
                gc = int(g["completion_tokens"] or 0)
                gt = max(int(g["total_tokens"] or 0), gp + gc)
                empty["total_tokens"] = gt
                empty["prompt_tokens"] = gp
                empty["completion_tokens"] = gc
                empty["api_tokens"] = int(g["api_tokens"] or 0)
                empty["estimated_tokens"] = int(g["estimated_tokens"] or 0)
                empty["call_count"] = int(g["call_count"] or 0)

            u_cnt = conn.execute("SELECT COUNT(*) FROM token_user_totals WHERE total_tokens > 0").fetchone()
            if u_cnt:
                empty["tracked_users"] = int(u_cnt[0] or 0)

            td = conn.execute(
                """
                SELECT
                    COALESCE(SUM(prompt_tokens), 0) AS p,
                    COALESCE(SUM(completion_tokens), 0) AS c,
                    COALESCE(SUM(total_tokens), 0) AS t,
                    COALESCE(SUM(CASE WHEN source = 'api' THEN total_tokens ELSE 0 END), 0) AS api_t,
                    COALESCE(SUM(CASE WHEN source != 'api' THEN total_tokens ELSE 0 END), 0) AS est_t,
                    COUNT(*) AS cnt
                FROM token_usage_logs
                WHERE date = ?
                """,
                (target_day,),
            ).fetchone()
            if td:
                tp = int(td["p"] or 0)
                tc = int(td["c"] or 0)
                tt = max(int(td["t"] or 0), tp + tc)
                empty["today_prompt"] = tp
                empty["today_completion"] = tc
                empty["today_total"] = tt
                empty["today_api"] = int(td["api_t"] or 0)
                empty["today_estimated"] = int(td["est_t"] or 0)
                empty["today_calls"] = int(td["cnt"] or 0)

            for r in conn.execute(
                """
                SELECT
                    hour,
                    COALESCE(SUM(prompt_tokens), 0) AS p,
                    COALESCE(SUM(completion_tokens), 0) AS c,
                    COALESCE(SUM(total_tokens), 0) AS t,
                    COALESCE(SUM(CASE WHEN source = 'api' THEN total_tokens ELSE 0 END), 0) AS api_t,
                    COALESCE(SUM(CASE WHEN source != 'api' THEN total_tokens ELSE 0 END), 0) AS est_t
                FROM token_usage_logs
                WHERE date = ?
                GROUP BY hour
                """,
                (target_day,),
            ).fetchall():
                hi = int(r["hour"])
                if 0 <= hi < 24:
                    empty["hourly"][hi] = {
                        "hour": f"{hi:02d}:00",
                        "prompt": int(r["p"] or 0),
                        "completion": int(r["c"] or 0),
                        "total": int(r["t"] or 0),
                        "api": int(r["api_t"] or 0),
                        "estimated": int(r["est_t"] or 0),
                    }

            empty["by_module"] = [
                {
                    "module": r["module"],
                    "prompt_tokens": int(r["p"] or 0),
                    "completion_tokens": int(r["c"] or 0),
                    "total_tokens": int(r["t"] or 0),
                    "calls": int(r["cnt"] or 0),
                }
                for r in conn.execute(
                    """
                    SELECT module, SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c,
                           SUM(total_tokens) AS t, COUNT(*) AS cnt
                    FROM token_usage_logs
                    GROUP BY module
                    ORDER BY t DESC
                    LIMIT 10
                    """
                ).fetchall()
            ]

            empty["by_model"] = [
                {
                    "model": r["model"] or "unknown",
                    "prompt_tokens": int(r["p"] or 0),
                    "completion_tokens": int(r["c"] or 0),
                    "total_tokens": int(r["t"] or 0),
                    "calls": int(r["cnt"] or 0),
                }
                for r in conn.execute(
                    """
                    SELECT model, SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c,
                           SUM(total_tokens) AS t, COUNT(*) AS cnt
                    FROM token_usage_logs
                    GROUP BY model
                    ORDER BY t DESC
                    LIMIT 10
                    """
                ).fetchall()
            ]

            empty["top_users"] = [
                {
                    "user_id": r["user_id"],
                    "prompt_tokens": int(r["prompt_tokens"] or 0),
                    "completion_tokens": int(r["completion_tokens"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "api_tokens": int(r["api_tokens"] or 0),
                    "estimated_tokens": int(r["estimated_tokens"] or 0),
                    "call_count": int(r["call_count"] or 0),
                    "last_model": r["last_model"] or "",
                }
                for r in conn.execute(
                    """
                    SELECT * FROM token_user_totals
                    ORDER BY total_tokens DESC
                    LIMIT 10
                    """
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:
        pass
    return empty


def get_user_token_map(db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """一次性加载所有用户的累计 Token 汇总，供用户档案列表高效合并排序。"""
    target = db_path or TOKEN_DB_PATH
    if not os.path.isfile(target):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            for r in conn.execute("SELECT * FROM token_user_totals").fetchall():
                result[str(r["user_id"])] = {
                    "prompt_tokens": int(r["prompt_tokens"] or 0),
                    "completion_tokens": int(r["completion_tokens"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "api_tokens": int(r["api_tokens"] or 0),
                    "estimated_tokens": int(r["estimated_tokens"] or 0),
                    "call_count": int(r["call_count"] or 0),
                    "last_model": r["last_model"] or "",
                    "updated_at": float(r["updated_at"] or 0),
                }
        finally:
            conn.close()
    except Exception:
        pass
    return result


def get_user_token_detail(user_id: Any, db_path: Optional[str] = None) -> Dict[str, Any]:
    """获取单个用户的 Token 消耗明细（含总计、今日、API/估算来源、按模块分布）。"""
    uid = _norm_id(user_id)
    base: Dict[str, Any] = {
        "user_id": uid,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "api_tokens": 0,
        "estimated_tokens": 0,
        "call_count": 0,
        "today_tokens": 0,
        "last_model": "",
        "by_module": [],
    }
    target = db_path or TOKEN_DB_PATH
    if not uid or not os.path.isfile(target):
        return base
    today_str = datetime.date.today().isoformat()
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            r = conn.execute("SELECT * FROM token_user_totals WHERE user_id = ?", (uid,)).fetchone()
            if r:
                base.update(
                    {
                        "prompt_tokens": int(r["prompt_tokens"] or 0),
                        "completion_tokens": int(r["completion_tokens"] or 0),
                        "total_tokens": int(r["total_tokens"] or 0),
                        "api_tokens": int(r["api_tokens"] or 0),
                        "estimated_tokens": int(r["estimated_tokens"] or 0),
                        "call_count": int(r["call_count"] or 0),
                        "last_model": r["last_model"] or "",
                    }
                )
            td = conn.execute(
                "SELECT COALESCE(SUM(total_tokens), 0) FROM token_usage_logs WHERE user_id = ? AND date = ?",
                (uid, today_str),
            ).fetchone()
            if td:
                base["today_tokens"] = int(td[0] or 0)
            base["by_module"] = [
                {
                    "module": row["module"],
                    "total_tokens": int(row["t"] or 0),
                    "calls": int(row["cnt"] or 0),
                }
                for row in conn.execute(
                    """
                    SELECT module, SUM(total_tokens) AS t, COUNT(*) AS cnt
                    FROM token_usage_logs
                    WHERE user_id = ?
                    GROUP BY module
                    ORDER BY t DESC
                    LIMIT 8
                    """,
                    (uid,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:
        pass
    return base

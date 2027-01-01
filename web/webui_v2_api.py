# encoding: utf-8
"""
webui_v2_api.py — Eridanus WebUI v2 扩展后端路由与实时桥接层

提供：
1. 动态协议端信息（自动适配 Milky / OneBot v11 及各种实现端，零硬编码）
2. WebQQ 实时会话 + SQLite 消息缓存 + group_messages 历史融合 + 协议端历史回溯 + SSE 实时流
3. 动态 /models 接口代理与热切换（API Key 仅驻留后端，绝不下发前端）
4. 人设与 PNG Chara V2/V3 角色卡仓库及热切换
5. 真正实时的日志流（RingBuffer + SSE）与吞吐统计（收发/调用量/Token）
6. 数据库实时容量监控与安全可视化 CRUD 编辑器 / SQL 控制台 / 在线热备份
7. QQ 空间状态管理与手动发布
8. 定时任务计划表（静态 YAML + 动态 SQLite 任务）
9. 批量 Mface 表情包工坊（多图/ZIP/自动命名/MD5去重）
10. 隔离的功能测试沙箱（群聊/私聊，拦截回包不发真 QQ、不污染历史库）
11. 解耦的后端运维控制（仅重启 / 插件热重载 / 选择镜像源智能拉取更新）
12. Raw YAML 源码校验保存、增强跨文件搜索（键/注释/值）、补齐用户增删接口
"""

import asyncio
import base64
from collections import deque
import contextvars
import datetime
import hashlib
import io
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
import zipfile
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import httpx
import psutil
from flask import Response, jsonify, request, send_file, stream_with_context
from ruamel.yaml import YAML

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WEB_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.path.join(REPO_ROOT, "data")
DB_DIR = os.path.join(DATA_DIR, "dataBase")
CHARA_DIR = os.path.join(DATA_DIR, "system", "chara")
MFACE_DIR = os.path.join(DATA_DIR, "pictures", "Mface")
LOG_DIR = os.path.join(REPO_ROOT, "log")
WEBQQ_CACHE_DB = os.path.join(DB_DIR, "webqq_cache.db")
GROUP_MSG_DB = os.path.join(DB_DIR, "group_messages.db")
MILKY_RECENT_DB = os.path.join(DB_DIR, "milky_recent_messages.db")
TELEMETRY_DB = os.path.join(DB_DIR, "webui_telemetry.db")
DYNAMIC_SCHEDULES_DB = os.path.join(DB_DIR, "dynamic_schedules.db")
USER_MGMT_DB = os.path.join(DB_DIR, "user_management.db")
IMPRESSION_DB = os.path.join(DB_DIR, "impression_store.db")
RAG_MEMORY_DB = os.path.join(DB_DIR, "mai_rag_memory.db")
REPO_FONT_DIR = os.path.join(REPO_ROOT, "framework_common", "manshuo_draw", "data", "fort")
ALLOWED_REPO_FONTS = {
    "LXGWWenKai-Regular.ttf",
    "LXGWWenKai-Medium.ttf",
    "LXGWWenKai-Bold.ttf",
    "LXGWWenKaiMono-Medium.ttf",
}

VIRTUAL_GROUP_IDS = {879886836, 222222, 111111}
ALLOWED_MFACE_EXTS = {".gif", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _make_yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    return y


# ==============================================================================
# 1. Real-Time Log RingBuffer + SSE Broadcaster
# ==============================================================================

class RealtimeLogHub:
    def __init__(self, maxlen: int = 2500):
        self._lock = threading.Lock()
        self._seq = 0
        self._buffer: deque = deque(maxlen=maxlen)
        self._subscribers: Set[queue.Queue] = set()
        self._attached = False
        self._handler: Optional[logging.Handler] = None
        self._func_call_hooks: List[Callable[[str], None]] = []

    def add_func_hook(self, fn: Callable[[str], None]):
        self._func_call_hooks.append(fn)

    def push(self, level: str, module: str, message: str, category: str = "default", ts: Optional[str] = None):
        now_dt = datetime.datetime.now()
        timestamp = ts or now_dt.strftime("%Y-%m-%d %H:%M:%S")
        short_time = timestamp.split(" ")[-1] if " " in timestamp else timestamp
        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "timestamp": timestamp,
                "time": short_time,
                "level": str(level or "INFO").upper(),
                "module": str(module or "Eridanus"),
                "category": str(category or "default"),
                "message": str(message or ""),
            }
            self._buffer.append(entry)
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(entry)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(entry)
                except Exception:
                    pass
        if category == "func" or "[FUNC]" in entry["message"] or "调用函数" in entry["message"] or "tool_call" in entry["message"].lower():
            for hook in self._func_call_hooks:
                try:
                    hook(entry["message"])
                except Exception:
                    pass

    def recent(self, limit: int = 300) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 300), 1500))
        with self._lock:
            items = list(self._buffer)
        return items[-limit:]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def seed_from_today_log(self, max_lines: int = 200):
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        path = os.path.join(LOG_DIR, f"{today}.log")
        if not os.path.isfile(path):
            return
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 128 * 1024))
                tail = f.read().decode("utf-8", errors="replace")
            lines = [ln.strip() for ln in tail.splitlines() if ln.strip()][-max_lines:]
            for ln in lines:
                parts = ln.split(" - ", 3)
                if len(parts) >= 4:
                    self.push(parts[2].strip(), parts[1].strip(), parts[3].strip(), ts=parts[0].strip())
                else:
                    self.push("INFO", "Eridanus", ln)
        except Exception:
            pass

    def _ensure_handler_installed(self):
        """确保 _WebUILogHandler 始终挂载在主 logger、根 logger 及所有非传播活跃 logger 上（自愈防丢失）。"""
        if self._handler is None:
            return
        ignored_prefixes = ("httpx", "httpcore", "apscheduler", "werkzeug", "urllib3", "asyncio", "watchdog")
        target_loggers: List[logging.Logger] = [logging.getLogger("Eridanus"), logging.getLogger("")]
        try:
            for name, obj in list(logging.Logger.manager.loggerDict.items()):
                if not isinstance(obj, logging.Logger):
                    continue
                if obj.propagate:
                    continue
                lname = str(name or "").lower()
                if any(lname == p or lname.startswith(p + ".") for p in ignored_prefixes):
                    continue
                if obj.handlers and all(isinstance(h, logging.NullHandler) for h in obj.handlers):
                    continue
                target_loggers.append(obj)
        except Exception:
            pass

        for lg in target_loggers:
            if not any(h is self._handler or type(h).__name__ == "_WebUILogHandler" for h in lg.handlers):
                lg.addHandler(self._handler)

    def attach(self):
        if self._attached:
            self._ensure_handler_installed()
            return
        self._attached = True
        self.seed_from_today_log(max_lines=300)

        hub = self

        class _WebUILogHandler(logging.Handler):
            _preserve_on_reinit = True

            def emit(self, record: logging.LogRecord):
                try:
                    # 单条 LogRecord 仅入队一次，避免同时挂载多级 logger 时重复推送
                    if getattr(record, "_webui_logged", False):
                        return
                    setattr(record, "_webui_logged", True)
                    msg = record.getMessage()
                    if record.exc_info:
                        msg = msg + "\n" + "".join(traceback.format_exception(*record.exc_info))
                    cat = getattr(record, "category", "default")
                    hub.push(record.levelname, record.name, msg, category=cat)
                except Exception:
                    pass

        handler = _WebUILogHandler()
        handler.setLevel(logging.DEBUG)
        self._handler = handler
        self._ensure_handler_installed()


log_hub = RealtimeLogHub()


# ==============================================================================
# 2. Telemetry & Message / Function / Token Tracker
# ==============================================================================

class TelemetryTracker:
    def __init__(self, db_path: str = TELEMETRY_DB):
        self._lock = threading.Lock()
        self._db_path = db_path
        self._day = datetime.date.today().isoformat()
        self._recv_hourly = [0] * 24
        self._sent_hourly = [0] * 24
        self._func_hourly = [0] * 24
        self._func_counts: Dict[str, int] = {}
        self._started_at = time.time()
        # 后台历史兜底缓存（避免每次前端轮询都全表扫描 group_messages / milky_recent_messages）
        self._floor_day: str = ""
        self._floor_recv_hourly: List[int] = [0] * 24
        self._floor_sent_hourly: List[int] = [0] * 24
        self._floor_updated_at: float = 0.0
        self._floor_refreshing: bool = False
        # Token 汇总与旧版用户统计短 TTL 缓存
        self._legacy_cache_ts: float = 0.0
        self._legacy_tokens_cache: int = 0
        self._total_users_cache: int = 0
        self._token_summary_ts: float = 0.0
        self._token_summary_day: str = ""
        self._token_summary_cache: Optional[Dict[str, Any]] = None
        self._init_db()
        self._load_day(self._day)

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        try:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    PRAGMA journal_mode=WAL;
                    PRAGMA synchronous=NORMAL;
                    CREATE TABLE IF NOT EXISTS telemetry_hourly (
                        date TEXT NOT NULL,
                        hour INTEGER NOT NULL,
                        recv_count INTEGER NOT NULL DEFAULT 0,
                        sent_count INTEGER NOT NULL DEFAULT 0,
                        func_count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (date, hour)
                    );
                    CREATE TABLE IF NOT EXISTS telemetry_func_counts (
                        date TEXT NOT NULL,
                        func_name TEXT NOT NULL,
                        count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (date, func_name)
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _load_day(self, day: str):
        try:
            conn = self._connect()
            try:
                for row in conn.execute(
                    "SELECT hour, recv_count, sent_count, func_count FROM telemetry_hourly WHERE date = ?",
                    (day,),
                ).fetchall():
                    hi = int(row["hour"])
                    if 0 <= hi < 24:
                        self._recv_hourly[hi] = max(self._recv_hourly[hi], int(row["recv_count"] or 0))
                        self._sent_hourly[hi] = max(self._sent_hourly[hi], int(row["sent_count"] or 0))
                        self._func_hourly[hi] = max(self._func_hourly[hi], int(row["func_count"] or 0))
                for row in conn.execute(
                    "SELECT func_name, count FROM telemetry_func_counts WHERE date = ?",
                    (day,),
                ).fetchall():
                    fname = str(row["func_name"] or "")
                    if fname:
                        self._func_counts[fname] = max(self._func_counts.get(fname, 0), int(row["count"] or 0))
            finally:
                conn.close()
        except Exception:
            pass

    def _persist_hourly(self, day: str, hour: int, recv_inc: int = 0, sent_inc: int = 0, func_inc: int = 0, func_name: str = ""):
        try:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO telemetry_hourly (date, hour, recv_count, sent_count, func_count)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(date, hour) DO UPDATE SET
                        recv_count = recv_count + excluded.recv_count,
                        sent_count = sent_count + excluded.sent_count,
                        func_count = func_count + excluded.func_count
                    """,
                    (day, hour, recv_inc, sent_inc, func_inc),
                )
                if func_name and func_inc > 0:
                    conn.execute(
                        """
                        INSERT INTO telemetry_func_counts (date, func_name, count)
                        VALUES (?, ?, ?)
                        ON CONFLICT(date, func_name) DO UPDATE SET
                            count = count + excluded.count
                        """,
                        (day, func_name, func_inc),
                    )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _rollover_if_needed(self):
        today = datetime.date.today().isoformat()
        if today != self._day:
            self._day = today
            self._recv_hourly = [0] * 24
            self._sent_hourly = [0] * 24
            self._func_hourly = [0] * 24
            self._func_counts.clear()
            self._load_day(today)

    def record_recv(self):
        h = datetime.datetime.now().hour
        with self._lock:
            self._rollover_if_needed()
            day = self._day
            self._recv_hourly[h] += 1
        self._persist_hourly(day, h, recv_inc=1)

    def record_sent(self):
        h = datetime.datetime.now().hour
        with self._lock:
            self._rollover_if_needed()
            day = self._day
            self._sent_hourly[h] += 1
        self._persist_hourly(day, h, sent_inc=1)

    def record_func(self, raw_msg: str = ""):
        h = datetime.datetime.now().hour
        m = re.search(r"(?:调用函数|call_|tool[:=]\s*)([A-Za-z0-9_\-\u4e00-\u9fa5]+)", raw_msg or "")
        name = m.group(1) if m else "tool_call"
        with self._lock:
            self._rollover_if_needed()
            day = self._day
            self._func_hourly[h] += 1
            self._func_counts[name] = self._func_counts.get(name, 0) + 1
        self._persist_hourly(day, h, func_inc=1, func_name=name)

    def _scan_db_floors(self, bot_self_id: Any = None) -> Tuple[str, List[int], List[int]]:
        """扫描历史数据库作为当日收发下限兜底（放在后台线程执行，绝不阻塞前端接口）。"""
        today_date = datetime.date.today()
        today_prefix = today_date.isoformat()
        day_start_ts = datetime.datetime(today_date.year, today_date.month, today_date.day).timestamp()
        day_end_ts = day_start_ts + 86400.0
        self_id_str = ""
        if bot_self_id is not None:
            s = str(bot_self_id).strip()
            if s and s not in ("0", "1000000", "None"):
                self_id_str = s

        # 1. 结合 group_messages.db 中今日群消息，排除 Bot 自身发送（若存在则归入 sent）
        db_recv_hourly = [0] * 24
        db_sent_hourly = [0] * 24
        if os.path.isfile(GROUP_MSG_DB):
            try:
                conn = sqlite3.connect(f"file:{GROUP_MSG_DB}?mode=ro", uri=True, timeout=2.0)
                if self_id_str and self_id_str.isdigit():
                    cur = conn.execute(
                        "SELECT substr(timestamp, 12, 2) AS hr, "
                        "SUM(CASE WHEN CAST(user_id AS TEXT) = ? THEN 1 ELSE 0 END) AS s_cnt, "
                        "SUM(CASE WHEN CAST(user_id AS TEXT) != ? THEN 1 ELSE 0 END) AS r_cnt "
                        "FROM group_messages WHERE timestamp LIKE ? GROUP BY hr",
                        (self_id_str, self_id_str, f"{today_prefix}%"),
                    )
                    for hr_str, s_cnt, r_cnt in cur.fetchall():
                        if hr_str and hr_str.isdigit():
                            hi = int(hr_str)
                            if 0 <= hi < 24:
                                db_sent_hourly[hi] = int(s_cnt or 0)
                                db_recv_hourly[hi] = int(r_cnt or 0)
                else:
                    cur = conn.execute(
                        "SELECT substr(timestamp, 12, 2) AS hr, COUNT(*) FROM group_messages "
                        "WHERE timestamp LIKE ? GROUP BY hr",
                        (f"{today_prefix}%",),
                    )
                    for hr_str, cnt in cur.fetchall():
                        if hr_str and hr_str.isdigit():
                            hi = int(hr_str)
                            if 0 <= hi < 24:
                                db_recv_hourly[hi] = int(cnt or 0)
                conn.close()
            except Exception:
                pass

        # 2. 结合 webqq_cache.db 中今日 Bot 已发消息（is_self = 1）作为发送量兜底
        webqq_sent_hourly = [0] * 24
        if os.path.isfile(WEBQQ_CACHE_DB):
            try:
                conn = sqlite3.connect(f"file:{WEBQQ_CACHE_DB}?mode=ro", uri=True, timeout=2.0)
                cur = conn.execute(
                    "SELECT timestamp FROM webqq_messages WHERE is_self = 1 AND timestamp >= ? AND timestamp < ?",
                    (day_start_ts, day_end_ts),
                )
                for (ts_val,) in cur.fetchall():
                    try:
                        hi = datetime.datetime.fromtimestamp(float(ts_val)).hour
                        if 0 <= hi < 24:
                            webqq_sent_hourly[hi] += 1
                    except Exception:
                        pass
                conn.close()
            except Exception:
                pass

        # 3. 结合 Milky 适配器近期消息库（milky_recent_messages.db）中今日自身发送记录
        # 优先使用 SQLite 原生 json_extract 过滤，避免在 Python 层对上万条接收消息逐条 json.loads
        milky_sent_hourly = [0] * 24
        if os.path.isfile(MILKY_RECENT_DB):
            try:
                conn = sqlite3.connect(f"file:{MILKY_RECENT_DB}?mode=ro", uri=True, timeout=2.0)
                try:
                    if self_id_str:
                        cur = conn.execute(
                            "SELECT COALESCE(CAST(json_extract(body, '$.time') AS REAL), saved) AS msg_ts "
                            "FROM messages WHERE saved >= ? AND saved < ? "
                            "AND (CAST(json_extract(body, '$.sender_id') AS TEXT) = CAST(account AS TEXT) "
                            "     OR CAST(json_extract(body, '$.sender_id') AS TEXT) = ?)",
                            (day_start_ts - 60.0, day_end_ts + 60.0, self_id_str),
                        )
                    else:
                        cur = conn.execute(
                            "SELECT COALESCE(CAST(json_extract(body, '$.time') AS REAL), saved) AS msg_ts "
                            "FROM messages WHERE saved >= ? AND saved < ? "
                            "AND CAST(json_extract(body, '$.sender_id') AS TEXT) = CAST(account AS TEXT)",
                            (day_start_ts - 60.0, day_end_ts + 60.0),
                        )
                    for (msg_ts,) in cur.fetchall():
                        try:
                            ts_f = float(msg_ts or 0)
                            if day_start_ts <= ts_f < day_end_ts:
                                hi = datetime.datetime.fromtimestamp(ts_f).hour
                                if 0 <= hi < 24:
                                    milky_sent_hourly[hi] += 1
                        except Exception:
                            pass
                except sqlite3.OperationalError:
                    # 兼容无 JSON1 扩展的极老 SQLite 环境
                    cur = conn.execute(
                        "SELECT account, body, saved FROM messages WHERE saved >= ? AND saved < ?",
                        (day_start_ts - 60.0, day_end_ts + 60.0),
                    )
                    for acct, body_raw, saved_ts in cur.fetchall():
                        try:
                            body = json.loads(body_raw) if body_raw else None
                            if not isinstance(body, dict):
                                continue
                            sender_s = str(body.get("sender_id") or "")
                            acct_s = str(acct or "")
                            is_bot_sent = bool(sender_s and (sender_s == acct_s or (self_id_str and sender_s == self_id_str)))
                            if not is_bot_sent:
                                continue
                            msg_ts = float(body.get("time") or saved_ts or 0)
                            if day_start_ts <= msg_ts < day_end_ts:
                                hi = datetime.datetime.fromtimestamp(msg_ts).hour
                                if 0 <= hi < 24:
                                    milky_sent_hourly[hi] += 1
                        except Exception:
                            pass
                conn.close()
            except Exception:
                pass

        floor_recv = db_recv_hourly
        floor_sent = [max(db_sent_hourly[i], webqq_sent_hourly[i], milky_sent_hourly[i]) for i in range(24)]
        return today_prefix, floor_recv, floor_sent

    def refresh_db_floors(self, bot_self_id: Any = None, sync: bool = False) -> None:
        """同步或后台刷新当日历史兜底数据（默认 120s 节流，不阻塞主请求）。"""
        if sync:
            day_str, fr, fs = self._scan_db_floors(bot_self_id)
            with self._lock:
                self._floor_day = day_str
                self._floor_recv_hourly = fr
                self._floor_sent_hourly = fs
                self._floor_updated_at = time.monotonic()
                self._floor_refreshing = False
            return

        with self._lock:
            if self._floor_refreshing:
                return
            self._floor_refreshing = True

        def _bg():
            try:
                day_str, fr, fs = self._scan_db_floors(bot_self_id)
                with self._lock:
                    self._floor_day = day_str
                    self._floor_recv_hourly = fr
                    self._floor_sent_hourly = fs
                    self._floor_updated_at = time.monotonic()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._floor_refreshing = False

        threading.Thread(target=_bg, daemon=True, name="TelemetryFloorRefresh").start()

    def snapshot(self, bot_self_id: Any = None, sync_floors: bool = False) -> Dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            self._rollover_if_needed()
            day = self._day
            recv_h = list(self._recv_hourly)
            sent_h = list(self._sent_hourly)
            func_h = list(self._func_hourly)
            top_funcs = sorted(self._func_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]
            need_floor = (self._floor_day != day) or ((now_mono - self._floor_updated_at) >= 120.0)
            floor_recv = list(self._floor_recv_hourly) if self._floor_day == day else [0] * 24
            floor_sent = list(self._floor_sent_hourly) if self._floor_day == day else [0] * 24

        if need_floor:
            self.refresh_db_floors(bot_self_id=bot_self_id, sync=sync_floors)
            if sync_floors:
                with self._lock:
                    floor_recv = list(self._floor_recv_hourly) if self._floor_day == day else [0] * 24
                    floor_sent = list(self._floor_sent_hourly) if self._floor_day == day else [0] * 24

        merged_recv = [max(recv_h[i], floor_recv[i]) for i in range(24)]
        merged_sent = [max(sent_h[i], floor_sent[i]) for i in range(24)]

        # 旧版用户数与 ai_token_record（60s 缓存，避免高频重复扫表）
        if (now_mono - self._legacy_cache_ts) >= 60.0 or sync_floors:
            legacy_tokens = 0
            total_users = 0
            if os.path.isfile(USER_MGMT_DB):
                try:
                    conn = sqlite3.connect(f"file:{USER_MGMT_DB}?mode=ro", uri=True, timeout=2.0)
                    row = conn.execute("SELECT COUNT(*), COALESCE(SUM(ai_token_record), 0) FROM users").fetchone()
                    if row:
                        total_users = int(row[0] or 0)
                        legacy_tokens = int(row[1] or 0)
                    conn.close()
                except Exception:
                    pass
            self._legacy_tokens_cache = legacy_tokens
            self._total_users_cache = total_users
            self._legacy_cache_ts = now_mono
        legacy_tokens = self._legacy_tokens_cache
        total_users = self._total_users_cache

        # Token 账本汇总（8s 缓存，兼顾实时性与低延迟）
        if (
            self._token_summary_cache is not None
            and self._token_summary_day == day
            and (now_mono - self._token_summary_ts) < 8.0
            and not sync_floors
        ):
            token_summary = self._token_summary_cache
        else:
            token_summary = {
                "date": day,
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
            try:
                from framework_common.database_util.token_usage import get_token_summary
                token_summary = get_token_summary(day)
                top_u = token_summary.get("top_users") or []
                if top_u and os.path.isfile(USER_MGMT_DB):
                    try:
                        conn = sqlite3.connect(f"file:{USER_MGMT_DB}?mode=ro", uri=True, timeout=2.0)
                        ids = [int(u["user_id"]) for u in top_u if str(u.get("user_id", "")).isdigit()]
                        if ids:
                            ph = ",".join("?" for _ in ids)
                            nmap = {
                                str(r[0]): str(r[1] or r[2] or "")
                                for r in conn.execute(
                                    f"SELECT user_id, nickname, card FROM users WHERE user_id IN ({ph})",
                                    ids,
                                ).fetchall()
                            }
                            for u in top_u:
                                u["nickname"] = nmap.get(str(u.get("user_id")), "")
                        conn.close()
                    except Exception:
                        pass
            except Exception:
                pass
            self._token_summary_cache = token_summary
            self._token_summary_day = day
            self._token_summary_ts = now_mono

        tok_hourly = token_summary.get("hourly") or []

        return {
            "date": self._day,
            "uptime_seconds": int(time.time() - self._started_at),
            "today_received": sum(merged_recv),
            "today_sent": sum(merged_sent),
            "today_func_calls": sum(func_h),
            "total_tokens": int(token_summary.get("total_tokens", 0)),
            "legacy_tokens": legacy_tokens,
            "token_usage": {k: v for k, v in token_summary.items() if k != "hourly"},
            "total_users": total_users,
            "hourly": [
                {
                    "hour": f"{i:02d}:00",
                    "received": merged_recv[i],
                    "sent": merged_sent[i],
                    "func_calls": func_h[i],
                    "token_prompt": int(tok_hourly[i].get("prompt", 0)) if i < len(tok_hourly) else 0,
                    "token_completion": int(tok_hourly[i].get("completion", 0)) if i < len(tok_hourly) else 0,
                    "token_total": int(tok_hourly[i].get("total", 0)) if i < len(tok_hourly) else 0,
                }
                for i in range(24)
            ],
            "top_functions": [{"name": k, "count": v} for k, v in top_funcs],
        }


telemetry = TelemetryTracker()
log_hub.add_func_hook(telemetry.record_func)


# ==============================================================================
# 3. WebQQ Persistent Cache + Real-Time Event Broadcaster
# ==============================================================================

class WebQQStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._subscribers: Set[queue.Queue] = set()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS webqq_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        peer_type TEXT NOT NULL,
                        peer_id TEXT NOT NULL,
                        message_id TEXT DEFAULT '',
                        sender_id TEXT DEFAULT '',
                        sender_name TEXT DEFAULT '',
                        sender_role TEXT DEFAULT '',
                        is_self INTEGER DEFAULT 0,
                        raw_text TEXT DEFAULT '',
                        segments_json TEXT DEFAULT '[]',
                        timestamp REAL NOT NULL,
                        recalled INTEGER DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_webqq_peer_ts
                        ON webqq_messages(peer_type, peer_id, timestamp);
                    CREATE INDEX IF NOT EXISTS idx_webqq_msgid
                        ON webqq_messages(peer_type, peer_id, message_id);
                    CREATE TABLE IF NOT EXISTS webqq_read_state (
                        peer_type TEXT NOT NULL,
                        peer_id TEXT NOT NULL,
                        last_read_ts REAL DEFAULT 0,
                        PRIMARY KEY (peer_type, peer_id)
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def broadcast(self, event_payload: Dict[str, Any]):
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event_payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event_payload)
                except Exception:
                    pass

    def save_message(
        self,
        peer_type: str,
        peer_id: str,
        sender_id: str,
        sender_name: str,
        segments: List[Dict[str, Any]],
        raw_text: str,
        is_self: bool = False,
        message_id: str = "",
        sender_role: str = "",
        timestamp: Optional[float] = None,
        emit_sse: bool = True,
    ) -> Dict[str, Any]:
        ts = float(timestamp if timestamp is not None else time.time())
        peer_type = "group" if peer_type == "group" else "private"
        peer_id = str(peer_id)
        message_id = str(message_id or "")
        seg_json = json.dumps(segments or [], ensure_ascii=False)

        with self._lock:
            conn = self._connect()
            try:
                if message_id:
                    existing = conn.execute(
                        "SELECT id FROM webqq_messages WHERE peer_type=? AND peer_id=? AND message_id=? LIMIT 1",
                        (peer_type, peer_id, message_id),
                    ).fetchone()
                    if existing:
                        row = conn.execute("SELECT * FROM webqq_messages WHERE id=?", (existing["id"],)).fetchone()
                        return self._row_to_dict(row)
                cur = conn.execute(
                    """
                    INSERT INTO webqq_messages
                    (peer_type, peer_id, message_id, sender_id, sender_name, sender_role, is_self, raw_text, segments_json, timestamp, recalled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        peer_type,
                        peer_id,
                        message_id,
                        str(sender_id or ""),
                        str(sender_name or ""),
                        str(sender_role or ""),
                        1 if is_self else 0,
                        str(raw_text or ""),
                        seg_json,
                        ts,
                    ),
                )
                row_id = cur.lastrowid
                conn.commit()
                row = conn.execute("SELECT * FROM webqq_messages WHERE id=?", (row_id,)).fetchone()
                msg_dict = self._row_to_dict(row)
            finally:
                conn.close()

        if emit_sse:
            self.broadcast({"event": "message", "data": msg_dict})
        return msg_dict

    def mark_recalled(self, peer_type: str, peer_id: str, message_id: str):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE webqq_messages SET recalled=1 WHERE peer_type=? AND peer_id=? AND message_id=?",
                    (peer_type, str(peer_id), str(message_id)),
                )
                conn.commit()
            finally:
                conn.close()
        self.broadcast({"event": "recall", "data": {"peer_type": peer_type, "peer_id": str(peer_id), "message_id": str(message_id)}})

    def mark_read(self, peer_type: str, peer_id: str):
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO webqq_read_state(peer_type, peer_id, last_read_ts) VALUES(?,?,?) "
                    "ON CONFLICT(peer_type, peer_id) DO UPDATE SET last_read_ts=excluded.last_read_ts",
                    (peer_type, str(peer_id), now),
                )
                conn.commit()
            finally:
                conn.close()

    def get_peer_summaries(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        summaries: Dict[Tuple[str, str], Dict[str, Any]] = {}
        with self._lock:
            conn = self._connect()
            try:
                read_map: Dict[Tuple[str, str], float] = {}
                for r in conn.execute("SELECT peer_type, peer_id, last_read_ts FROM webqq_read_state"):
                    read_map[(r["peer_type"], r["peer_id"])] = float(r["last_read_ts"] or 0.0)

                rows = conn.execute(
                    """
                    SELECT m.* FROM webqq_messages m
                    INNER JOIN (
                        SELECT peer_type, peer_id, MAX(id) AS max_id
                        FROM webqq_messages
                        GROUP BY peer_type, peer_id
                    ) latest ON m.id = latest.max_id
                    """
                ).fetchall()
                for r in rows:
                    key = (r["peer_type"], r["peer_id"])
                    last_read = read_map.get(key, 0.0)
                    unread = conn.execute(
                        "SELECT COUNT(*) FROM webqq_messages WHERE peer_type=? AND peer_id=? AND is_self=0 AND timestamp>?",
                        (r["peer_type"], r["peer_id"], last_read),
                    ).fetchone()[0]
                    summaries[key] = {
                        "last_message": r["raw_text"] or self._summarize_segments_json(r["segments_json"]),
                        "last_sender": r["sender_name"] or r["sender_id"],
                        "last_timestamp": float(r["timestamp"]),
                        "unread": int(unread),
                    }
            finally:
                conn.close()

        # 补充 group_messages.db 中已有历史摘要，让未收到新消息的群也能立刻展示最近摘要
        if os.path.isfile(GROUP_MSG_DB):
            try:
                conn = sqlite3.connect(f"file:{GROUP_MSG_DB}?mode=ro", uri=True, timeout=2.0)
                cur = conn.execute(
                    """
                    SELECT g.group_id, g.user_name, g.message, g.created_at
                    FROM group_messages g
                    INNER JOIN (
                        SELECT group_id, MAX(id) AS max_id FROM group_messages GROUP BY group_id
                    ) x ON g.id = x.max_id
                    """
                )
                for gid, uname, msg, created_at in cur.fetchall():
                    gid_str = str(gid)
                    # 排除虚拟频道（WebUI 879886836 等）与极小测试群号
                    if gid_str.isdigit():
                        gi = int(gid_str)
                        if gi < 100000 or gi in VIRTUAL_GROUP_IDS or gid_str.startswith(("11111", "99000")):
                            continue
                    key = ("group", gid_str)
                    if key not in summaries:
                        _, clean_txt = self._parse_archive_message(msg)
                        summaries[key] = {
                            "last_message": clean_txt[:80],
                            "last_sender": str(uname or ""),
                            "last_timestamp": float(created_at or 0.0),
                            "unread": 0,
                        }
                conn.close()
            except Exception:
                pass
        return summaries

    def get_messages(
        self, peer_type: str, peer_id: str, limit: int = 60, before_ts: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 60), 200))
        peer_type = "group" if peer_type == "group" else "private"
        peer_id = str(peer_id)

        with self._lock:
            conn = self._connect()
            try:
                if before_ts is not None:
                    rows = conn.execute(
                        "SELECT * FROM webqq_messages WHERE peer_type=? AND peer_id=? AND timestamp < ? "
                        "ORDER BY timestamp DESC, id DESC LIMIT ?",
                        (peer_type, peer_id, float(before_ts), limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM webqq_messages WHERE peer_type=? AND peer_id=? "
                        "ORDER BY timestamp DESC, id DESC LIMIT ?",
                        (peer_type, peer_id, limit),
                    ).fetchall()
                cached = [self._row_to_dict(r) for r in reversed(rows)]
            finally:
                conn.close()

        # 若为群聊且本地 webqq_cache 数量不足，补充 group_messages.db 历史缓存
        if peer_type == "group" and len(cached) < limit and os.path.isfile(GROUP_MSG_DB):
            need = limit - len(cached)
            cutoff = cached[0]["timestamp"] if cached else (float(before_ts) if before_ts is not None else time.time() + 1)
            try:
                conn = sqlite3.connect(f"file:{GROUP_MSG_DB}?mode=ro", uri=True, timeout=2.0)
                cur = conn.execute(
                    "SELECT id, user_id, user_name, message, timestamp, created_at FROM group_messages "
                    "WHERE group_id=? AND created_at < ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (int(peer_id) if peer_id.isdigit() else peer_id, cutoff, need),
                )
                hist_items = []
                for rid, uid, uname, msg, ts_str, created_at in reversed(cur.fetchall()):
                    segs, clean_txt = self._parse_archive_message(msg)
                    hist_items.append(
                        {
                            "id": f"hist_{rid}",
                            "peer_type": "group",
                            "peer_id": peer_id,
                            "message_id": "",
                            "sender_id": str(uid or ""),
                            "sender_name": str(uname or uid or "群成员"),
                            "sender_role": "",
                            "is_self": False,
                            "raw_text": clean_txt,
                            "segments": segs,
                            "timestamp": float(created_at or 0.0),
                            "recalled": False,
                            "source": "group_messages_archive",
                        }
                    )
                conn.close()
                cached = hist_items + cached
            except Exception:
                pass
        return cached

    @staticmethod
    def _parse_archive_message(raw_msg: Any) -> Tuple[List[Dict[str, Any]], str]:
        """解析 group_messages.db 中紧凑 JSON 消息段（如 [{"text": "..."}, {"image": {"file": "..."}}]）。"""
        s = str(raw_msg or "").strip()
        if not s:
            return [], ""
        if s.startswith("["):
            try:
                arr = json.loads(s)
                if isinstance(arr, list):
                    segs: List[Dict[str, Any]] = []
                    parts: List[str] = []
                    for item in arr:
                        if not isinstance(item, dict):
                            continue
                        if "type" in item and "data" in item:
                            segs.append(item)
                            t = item["type"]
                            d = item.get("data") or {}
                        elif len(item) == 1:
                            t, val = next(iter(item.items()))
                            if t == "text":
                                d = {"text": val if isinstance(val, str) else str((val or {}).get("text", ""))}
                            elif isinstance(val, dict):
                                d = val
                            else:
                                d = {"value": val}
                            segs.append({"type": t, "data": d})
                        else:
                            continue
                        if t == "text":
                            parts.append(str(d.get("text", "")))
                        elif t == "image":
                            parts.append("[图片]")
                        elif t == "mface":
                            parts.append(str(d.get("summary") or "[表情]"))
                        elif t == "at":
                            parts.append(f"@{d.get('name') or d.get('qq', '')}")
                        elif t == "reply":
                            parts.append("[引用]")
                        elif t == "face":
                            parts.append("[表情]")
                        elif t in ("record", "voice"):
                            parts.append("[语音]")
                        elif t == "video":
                            parts.append("[视频]")
                        elif t == "file":
                            parts.append("[文件]")
                    return segs, "".join(parts).strip()
            except Exception:
                pass
        return [{"type": "text", "data": {"text": s}}], s

    @staticmethod
    def _summarize_segments_json(seg_json: str) -> str:
        try:
            segs = json.loads(seg_json or "[]")
        except Exception:
            return ""
        parts = []
        for s in segs:
            if not isinstance(s, dict):
                continue
            t = s.get("type")
            d = s.get("data") or {}
            if t == "text":
                parts.append(str(d.get("text", "")))
            elif t == "image":
                parts.append("[图片]")
            elif t == "mface":
                parts.append(d.get("summary") or "[表情]")
            elif t == "at":
                parts.append(f"@{d.get('name') or d.get('qq', '')}")
            elif t == "reply":
                parts.append("[引用]")
            elif t == "record":
                parts.append("[语音]")
            elif t == "video":
                parts.append("[视频]")
            elif t == "file":
                parts.append("[文件]")
            elif t == "forward":
                parts.append("[合并转发]")
        return "".join(parts).strip()[:100]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            segs = json.loads(row["segments_json"] or "[]")
        except Exception:
            segs = []
        return {
            "id": row["id"],
            "peer_type": row["peer_type"],
            "peer_id": row["peer_id"],
            "message_id": row["message_id"] or "",
            "sender_id": row["sender_id"] or "",
            "sender_name": row["sender_name"] or "",
            "sender_role": row["sender_role"] or "",
            "is_self": bool(row["is_self"]),
            "raw_text": row["raw_text"] or "",
            "segments": segs,
            "timestamp": float(row["timestamp"]),
            "recalled": bool(row["recalled"]),
            "source": "webqq_cache",
        }


webqq_store = WebQQStore(WEBQQ_CACHE_DB)


# ==============================================================================
# 4. Sandbox Reply Interceptor (100% Isolated from Real QQ & /chat DB)
# ==============================================================================

class SandboxCollector:
    def __init__(self):
        self._lock = threading.Lock()
        self._queues: Dict[str, List[Dict[str, Any]]] = {}
        self._events: Dict[str, threading.Event] = {}

    def open_session(self, session_id: str) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._queues[session_id] = []
            self._events[session_id] = ev
        return ev

    def push_reply(self, session_id: str, payload: Dict[str, Any]):
        with self._lock:
            if session_id in self._queues:
                self._queues[session_id].append(payload)
                ev = self._events.get(session_id)
                if ev:
                    ev.set()

    def collect_and_close(self, session_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            items = self._queues.pop(session_id, [])
            self._events.pop(session_id, None)
        return items


sandbox_collector = SandboxCollector()


# ==============================================================================
# 5. Helper Utilities (Bot Loop Dispatch, Segment Normalization, Chara Cards)
# ==============================================================================

def _get_bot_loop(primary_bot, secondary_bot=None) -> Optional[asyncio.AbstractEventLoop]:
    for bot in (primary_bot, secondary_bot):
        if bot is None:
            continue
        for attr in ("receive_task", "_receive_task", "_task", "task"):
            t = getattr(bot, attr, None)
            if t is not None and hasattr(t, "get_loop"):
                try:
                    lp = t.get_loop()
                    if lp and lp.is_running():
                        return lp
                except Exception:
                    pass
        lp = getattr(bot, "_loop", None) or getattr(bot, "loop", None)
        if lp and lp.is_running():
            return lp
    return None


def _run_on_bot_loop(app, coro, timeout: float = 15.0):
    bot1 = app.config.get("PRIMARY_BOT")
    bot2 = app.config.get("WEBUI_BOT")
    loop = _get_bot_loop(bot1, bot2)
    if loop is None:
        raise RuntimeError("Bot 事件循环尚未就绪，请等待协议端连接完成")
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def _is_milky_bot(bot) -> bool:
    if bot is None:
        return False
    return "milky" in type(bot).__name__.lower()


def _serialize_components_to_segments(components: Any) -> Tuple[List[Dict[str, Any]], str]:
    segs: List[Dict[str, Any]] = []
    texts: List[str] = []
    if isinstance(components, str):
        return [{"type": "text", "data": {"text": components}}], components
    if not isinstance(components, (list, tuple)):
        components = [components]
    for item in components:
        if isinstance(item, str):
            segs.append({"type": "text", "data": {"text": item}})
            texts.append(item)
        elif isinstance(item, dict):
            segs.append(item)
            if item.get("type") == "text":
                texts.append(str((item.get("data") or {}).get("text", "")))
            elif item.get("type") == "image":
                texts.append("[图片]")
            elif item.get("type") == "mface":
                texts.append(str((item.get("data") or {}).get("summary") or "[表情]"))
            elif item.get("type") == "at":
                d = item.get("data") or {}
                texts.append(f"@{d.get('name') or d.get('qq', '')}")
        else:
            cls_name = type(item).__name__.lower()
            if cls_name == "text":
                txt = str(getattr(item, "text", ""))
                segs.append({"type": "text", "data": {"text": txt}})
                texts.append(txt)
            elif cls_name == "image":
                url = getattr(item, "url", None) or getattr(item, "file", None) or ""
                segs.append({"type": "image", "data": {"file": str(url), "url": str(url)}})
                texts.append("[图片]")
            elif cls_name == "mface":
                url = getattr(item, "url", None) or getattr(item, "file", None) or ""
                summary = getattr(item, "summary", "[表情]")
                segs.append({"type": "mface", "data": {"url": str(url), "summary": str(summary)}})
                texts.append(str(summary))
            elif cls_name == "at":
                qq = str(getattr(item, "qq", ""))
                name = str(getattr(item, "name", "") or qq)
                segs.append({"type": "at", "data": {"qq": qq, "name": name}})
                texts.append(f"@{name}")
            elif cls_name == "reply":
                rid = str(getattr(item, "id", ""))
                segs.append({"type": "reply", "data": {"id": rid}})
            elif cls_name in ("record", "voice"):
                f = str(getattr(item, "url", None) or getattr(item, "file", None) or "")
                segs.append({"type": "record", "data": {"file": f}})
                texts.append("[语音]")
            elif cls_name == "video":
                f = str(getattr(item, "url", None) or getattr(item, "file", None) or "")
                segs.append({"type": "video", "data": {"file": f}})
                texts.append("[视频]")
            elif cls_name == "face":
                fid = str(getattr(item, "id", ""))
                segs.append({"type": "face", "data": {"id": fid}})
                texts.append("[QQ表情]")
            elif hasattr(item, "to_dict"):
                d = item.to_dict()
                segs.append(d)
                texts.append(f"[{d.get('type', cls_name)}]")
            else:
                s = str(item)
                segs.append({"type": "text", "data": {"text": s}})
                texts.append(s)
    return segs, "".join(texts).strip()


def _extract_png_chara_meta(path: str) -> Dict[str, Any]:
    """解析 PNG 角色卡中嵌入的 chara / ccv3 元数据（支持 tEXt / zTXt / iTXt 压缩与未压缩块）。"""
    import zlib
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return {}
            found: Dict[str, str] = {}
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                length, ctype = struct.unpack(">I4s", hdr)
                data = f.read(length)
                f.read(4)
                if ctype == b"tEXt":
                    sep = data.find(b"\x00")
                    if sep != -1:
                        k = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in k or k == "ccv3":
                            found[k] = data[sep + 1:].decode("latin1", errors="ignore")
                elif ctype == b"zTXt":
                    sep = data.find(b"\x00")
                    if sep != -1 and len(data) > sep + 2:
                        k = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in k or k == "ccv3":
                            try:
                                found[k] = zlib.decompress(data[sep + 2:]).decode("utf-8", errors="ignore")
                            except Exception:
                                pass
                elif ctype == b"iTXt":
                    sep = data.find(b"\x00")
                    if sep != -1:
                        k = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in k or k == "ccv3":
                            rest = data[sep + 1:]
                            if len(rest) >= 2:
                                comp_flag = rest[0]
                                parts = rest[2:].split(b"\x00", 2)
                                if len(parts) == 3:
                                    raw_b = parts[2]
                                    if comp_flag == 1:
                                        try:
                                            raw_b = zlib.decompress(raw_b)
                                        except Exception:
                                            continue
                                    found[k] = raw_b.decode("utf-8", errors="ignore")
                elif ctype == b"IEND":
                    break
            raw = (found.get("ccv3") or found.get("chara") or next(iter(found.values()), "")).strip()
            if not raw:
                return {}
            pad = (-len(raw)) % 4
            if pad:
                raw += "=" * pad
            obj = json.loads(base64.b64decode(raw).decode("utf-8", errors="replace"))
            inner = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            return {
                "card_name": str(inner.get("name") or ""),
                "creator": str(inner.get("creator") or ""),
                "description": str(inner.get("description") or inner.get("personality") or "")[:400],
                "first_mes": str(inner.get("first_mes") or "")[:240],
                "tags": inner.get("tags") if isinstance(inner.get("tags"), list) else [],
                "spec": str(obj.get("spec") or ("chara_card_v3" if "ccv3" in found else "chara_card_v2")),
            }
    except Exception:
        return {}


def _is_virtual_event(event) -> bool:
    src = str(getattr(event, "adapter_source", "") or "").lower()
    if src in ("webui", "telegram", "android", "sandbox"):
        return True
    gid = getattr(event, "group_id", None)
    if gid is not None:
        try:
            gi = int(gid)
            if gi in VIRTUAL_GROUP_IDS or str(gi).startswith("11111") or str(gi).startswith("99000"):
                return True
        except Exception:
            pass
    return False


_SEND_API_ACTIONS = {
    "send_group_msg",
    "send_private_msg",
    "send_group_message",
    "send_private_message",
    "send_group_forward_msg",
    "send_private_forward_msg",
    "send_msg",
}
_skip_auto_webqq_save: contextvars.ContextVar[bool] = contextvars.ContextVar("_skip_auto_webqq_save", default=False)


def _summarize_api_send_params(action: str, params: dict) -> Tuple[str, str, List[Dict[str, Any]], str]:
    """从 _call_api 的发送参数提取 (peer_type, peer_id, segments, raw_text)，供直调接口补写 WebQQ 缓存。"""
    if not isinstance(params, dict):
        return ("", "", [], "")
    gid = params.get("group_id")
    uid = params.get("user_id")
    if gid is not None and str(gid).strip():
        peer_type, peer_id = "group", str(gid).strip()
    elif uid is not None and str(uid).strip():
        peer_type, peer_id = "private", str(uid).strip()
    else:
        return ("", "", [], "")

    if "forward" in action:
        return (peer_type, peer_id, [{"type": "text", "text": "[合并转发消息]"}], "[合并转发消息]")

    msg_raw = params.get("message")
    segs: List[Dict[str, Any]] = []
    parts: List[str] = []
    if isinstance(msg_raw, str):
        segs.append({"type": "text", "text": msg_raw})
        parts.append(msg_raw)
    elif isinstance(msg_raw, list):
        for seg in msg_raw:
            if not isinstance(seg, dict):
                continue
            st = str(seg.get("type") or "")
            sd = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if st == "text":
                t = str(sd.get("text") or "")
                segs.append({"type": "text", "text": t})
                parts.append(t)
            elif st in ("at", "mention"):
                qq = str(sd.get("qq") or sd.get("user_id") or "")
                segs.append({"type": "at", "qq": qq})
                parts.append(f"@{qq}")
            elif st == "image":
                url = str(sd.get("url") or sd.get("uri") or sd.get("file") or "")
                segs.append({"type": "image", "url": url})
                parts.append("[图片]")
            elif st == "record":
                segs.append({"type": "record", "url": str(sd.get("url") or sd.get("uri") or sd.get("file") or "")})
                parts.append("[语音]")
            elif st == "forward":
                segs.append({"type": "text", "text": "[合并转发消息]"})
                parts.append("[合并转发消息]")
            elif st == "reply":
                segs.append({"type": "reply", "id": str(sd.get("id") or sd.get("message_seq") or "")})
            else:
                segs.append({"type": st or "unknown", "text": f"[{st}]"})
                parts.append(f"[{st}]")
    txt = "".join(parts).strip()
    return (peer_type, peer_id, segs, txt)


def _attach_bot_hooks(app):
    """在主 Bot 上安装非侵入式事件监听（全通道实时统计 + WebQQ 缓存 + 沙箱拦截）。"""
    bot1 = app.config.get("PRIMARY_BOT")
    if bot1 is None or getattr(bot1, "_webui_v2_hooks_installed", False):
        return
    bot1._webui_v2_hooks_installed = True

    from developTools.event.events import GroupMessageEvent, PrivateMessageEvent

    @bot1.on(GroupMessageEvent)
    async def _v2_tap_group(event: GroupMessageEvent):
        try:
            if getattr(event, "adapter_source", None) == "sandbox" or _is_virtual_event(event):
                return
            self_id = getattr(bot1, "id", None)
            is_self = bool(self_id and str(getattr(event, "user_id", "")) == str(self_id))
            if not is_self:
                telemetry.record_recv()
            segs, txt = _serialize_components_to_segments(getattr(event, "message", None) or getattr(event, "message_chain", []))
            sender = getattr(event, "sender", None)
            if isinstance(sender, dict):
                sname = sender.get("card") or sender.get("nickname") or str(event.user_id)
                srole = sender.get("role", "")
            else:
                sname = getattr(sender, "card", None) or getattr(sender, "nickname", None) or str(getattr(event, "user_id", ""))
                srole = getattr(sender, "role", "")
            webqq_store.save_message(
                peer_type="group",
                peer_id=str(event.group_id),
                sender_id=str(getattr(event, "user_id", "")),
                sender_name=str(sname),
                sender_role=str(srole or ""),
                segments=segs,
                raw_text=txt or getattr(event, "pure_text", "") or getattr(event, "raw_message", ""),
                is_self=is_self,
                message_id=str(getattr(event, "message_id", "")),
                timestamp=float(getattr(event, "time", None) or time.time()),
            )
        except Exception:
            pass

    @bot1.on(PrivateMessageEvent)
    async def _v2_tap_private(event: PrivateMessageEvent):
        try:
            if getattr(event, "adapter_source", None) == "sandbox" or _is_virtual_event(event):
                return
            self_id = getattr(bot1, "id", None)
            is_self = bool(self_id and str(getattr(event, "user_id", "")) == str(self_id))
            if not is_self:
                telemetry.record_recv()
            segs, txt = _serialize_components_to_segments(getattr(event, "message", None) or getattr(event, "message_chain", []))
            sender = getattr(event, "sender", None)
            if isinstance(sender, dict):
                sname = sender.get("nickname") or str(event.user_id)
            else:
                sname = getattr(sender, "nickname", None) or str(getattr(event, "user_id", ""))
            webqq_store.save_message(
                peer_type="private",
                peer_id=str(event.user_id),
                sender_id=str(getattr(event, "user_id", "")),
                sender_name=str(sname),
                segments=segs,
                raw_text=txt or getattr(event, "pure_text", "") or getattr(event, "raw_message", ""),
                is_self=is_self,
                message_id=str(getattr(event, "message_id", "")),
                timestamp=float(getattr(event, "time", None) or time.time()),
            )
        except Exception:
            pass

    # 1) 在最底层协议发包入口 _call_api 拦截全通道外发消息（覆盖 send / send_group_message / send_friend_message / forward / 主动消息 / 定时任务 / WebQQ）
    # 不受 DualBotManager 覆盖 bot1.send 的时机影响，且确保每条真实外发消息仅计数一次。
    if hasattr(bot1, "_call_api") and not getattr(bot1, "_webui_v2_call_api_wrapped", False):
        bot1._webui_v2_call_api_wrapped = True
        orig_call_api = bot1._call_api

        async def _wrapped_call_api(action, *args, **kwargs):
            res = await orig_call_api(action, *args, **kwargs)
            try:
                act_name = str(action or "").strip()
                if act_name in _SEND_API_ACTIONS and isinstance(res, dict):
                    ok = (res.get("status") == "ok") or (res.get("retcode") == 0)
                    if ok:
                        telemetry.record_sent()
                        if not _skip_auto_webqq_save.get():
                            call_params = args[0] if args else kwargs.get("params")
                            peer_type, peer_id, segs, txt = _summarize_api_send_params(act_name, call_params or {})
                            if peer_type and peer_id and (segs or txt):
                                d = res.get("data") if isinstance(res.get("data"), dict) else {}
                                msg_id = str(d.get("message_id") or d.get("message_seq") or "")
                                webqq_store.save_message(
                                    peer_type=peer_type,
                                    peer_id=peer_id,
                                    sender_id=str(getattr(bot1, "id", "") or "bot"),
                                    sender_name="Bot",
                                    sender_role="bot",
                                    segments=segs,
                                    raw_text=txt,
                                    is_self=True,
                                    message_id=msg_id,
                                )
            except Exception:
                pass
            return res

        bot1._call_api = _wrapped_call_api

    # 2) 立即包装 bot1.send：拦截沙箱事件不外发真 QQ，并在发送常规消息时将完整富媒体组件回写 WebQQ 缓存
    # 立即安装（不依赖延迟线程）：即使后续 DualBotManager 覆盖 bot1.send，非虚拟事件（含 sandbox）仍会透传到此处。
    if hasattr(bot1, "send") and not getattr(bot1, "_webui_v2_send_wrapped", False):
        bot1._webui_v2_send_wrapped = True
        orig_send = bot1.send

        async def _wrapped_send(event, components, Quote=False):
            if getattr(event, "adapter_source", None) == "sandbox":
                sid = getattr(event, "_sandbox_session_id", "")
                segs, txt = _serialize_components_to_segments(components)
                action_name = "send_group_msg" if hasattr(event, "group_id") and getattr(event, "group_id", None) else "send_private_msg"
                sandbox_collector.push_reply(
                    sid,
                    {
                        "action": action_name,
                        "quote": bool(Quote),
                        "text": txt,
                        "segments": segs,
                        "timestamp": time.time(),
                    },
                )
                return {"status": "ok", "retcode": 0, "data": {"message_id": int(time.time() * 1000)}}

            tok = _skip_auto_webqq_save.set(True)
            try:
                res = await orig_send(event, components, Quote)
            finally:
                _skip_auto_webqq_save.reset(tok)
            try:
                if not _is_virtual_event(event):
                    segs, txt = _serialize_components_to_segments(components)
                    msg_id = ""
                    if isinstance(res, dict):
                        d = res.get("data") if isinstance(res.get("data"), dict) else {}
                        msg_id = str(d.get("message_id") or d.get("message_seq") or "")
                    if hasattr(event, "group_id") and getattr(event, "group_id", None):
                        webqq_store.save_message(
                            peer_type="group",
                            peer_id=str(event.group_id),
                            sender_id=str(getattr(bot1, "id", "") or "bot"),
                            sender_name="Bot",
                            sender_role="bot",
                            segments=segs,
                            raw_text=txt,
                            is_self=True,
                            message_id=msg_id,
                        )
                    elif hasattr(event, "user_id") and getattr(event, "user_id", None):
                        webqq_store.save_message(
                            peer_type="private",
                            peer_id=str(event.user_id),
                            sender_id=str(getattr(bot1, "id", "") or "bot"),
                            sender_name="Bot",
                            sender_role="bot",
                            segments=segs,
                            raw_text=txt,
                            is_self=True,
                            message_id=msg_id,
                        )
            except Exception:
                pass
            return res

        bot1.send = _wrapped_send


# ==============================================================================
# 6. Background Git Update Runner
# ==============================================================================

_update_state_lock = threading.Lock()
_update_state: Dict[str, Any] = {
    "running": False,
    "status": "idle",  # idle | running | success | failed
    "logs": [],
    "started_at": None,
    "finished_at": None,
    "detail": "",
}


# ==============================================================================
# 7. Safe Database Discovery & Validation
# ==============================================================================

def _discover_databases() -> Dict[str, str]:
    """发现 data/dataBase 与 web 下所有合法 SQLite 数据库，防止路径穿越。"""
    dbs: Dict[str, str] = {}
    scan_roots = [
        (DB_DIR, ""),
        (WEB_DIR, "web/"),
    ]
    for root_dir, prefix in scan_roots:
        if not os.path.isdir(root_dir):
            continue
        for fname in sorted(os.listdir(root_dir)):
            if fname.endswith((".db", ".sqlite", ".sqlite3")):
                fpath = os.path.join(root_dir, fname)
                if os.path.isfile(fpath):
                    key = f"{prefix}{fname}"
                    dbs[key] = os.path.abspath(fpath)
    return dbs


def _resolve_db_path(db_name: str) -> Optional[str]:
    dbs = _discover_databases()
    return dbs.get(str(db_name or ""))


def _valid_sql_ident(name: str, allowed: Set[str]) -> Optional[str]:
    if name in allowed:
        return '"' + name.replace('"', '""') + '"'
    return None


# ==============================================================================
# 8. Register All Routes onto Flask App
# ==============================================================================

def register_webui_v2_routes(
    app,
    auth_decorator,
    yaml_files_map: Dict[str, str],
    yaml_save_lock: threading.Lock,
    extract_comments_fn,
    upload_folder: str,
    repo_sources: List[str],
):
    log_hub.attach()

    # ==========================================
    # A. Dynamic Protocol Telemetry (Zero Hardcoding!)
    # ==========================================
    _proto_cache_lock = threading.Lock()
    _proto_cache: Dict[str, Any] = {
        "snapshot": None,
        "snapshot_at": 0.0,
        "meta": None,
        "meta_at": 0.0,
    }
    _PROTO_STATUS_TTL = 60.0
    _PROTO_META_TTL = 300.0

    @app.route("/api/protocol/info", methods=["GET"])
    @auth_decorator
    def api_protocol_info():
        bot1 = app.config.get("PRIMARY_BOT")
        bot2 = app.config.get("WEBUI_BOT")
        config = app.config.get("WEBUI_CONFIG")
        force_refresh = request.args.get("refresh") in ("1", "true", "yes")

        # 读取配置文件中声明的协议类型与端点（绝不返回 access_token）
        cfg_proto = "onebot_v11"
        cfg_endpoint = ""
        try:
            bc = config.common_config.basic_config if config else None
            if not bc:
                bc_path = os.path.join(REPO_ROOT, "run", "common_config", "basic_config.yaml")
                if os.path.isfile(bc_path):
                    with open(bc_path, "r", encoding="utf-8") as f:
                        bc = _make_yaml().load(f) or {}
                else:
                    bc = {}
            from developTools.adapters.protocol_utils import normalize_protocol_type, summarize_config_endpoint
            pcfg = bc.get("protocol", {}) or {}
            cfg_proto, _ = normalize_protocol_type(pcfg.get("type", "onebot_v11"))
            cfg_endpoint = summarize_config_endpoint(bc)
        except Exception:
            pass

        bot_endpoint = (
            bot1.get_endpoint_summary()
            if (bot1 is not None and hasattr(bot1, "get_endpoint_summary"))
            else (getattr(bot1, "api_url", None) or getattr(bot1, "uri", None) or getattr(bot1, "ws_url", None) or cfg_endpoint)
        )
        bot_transports = (
            bot1.get_transport_status()
            if (bot1 is not None and hasattr(bot1, "get_transport_status"))
            else {}
        )
        is_milky = _is_milky_bot(bot1)
        ws_live = bool(
            bot_transports.get("ws_connected")
            or (bot1 is not None and getattr(bot1, "websocket", None) is not None)
            or (bot1 is not None and getattr(bot1, "ws", None) is not None)
        )
        webhook_live = bool(bot_transports.get("webhook_listening") or (bot1 is not None and getattr(bot1, "_webhook_bound_port", None)))
        transport_mode = "WS 长连接" if ws_live else ("Webhook" if webhook_live else "HTTP API")
        secondary_ok = bool(bot2 and getattr(bot2, "receive_task", None) and not bot2.receive_task.done())
        connected_at = bot_transports.get("connected_at") or (getattr(bot1, "_connected_at", None) if bot1 is not None else None)
        connected_seconds = max(0, int(time.time() - float(connected_at))) if connected_at else 0
        last_event_at = bot_transports.get("last_event_at") or (getattr(bot1, "_last_event_at", None) if bot1 is not None else None)
        passive_rtt_ms = (
            bot_transports.get("last_api_rtt_ms")
            if bot_transports.get("last_api_rtt_ms") is not None
            else (getattr(bot1, "_last_api_rtt_ms", None) if bot1 is not None else None)
        )
        adapter_impl = (getattr(bot1, "_impl_info", None) or {}) if bot1 is not None else {}
        adapter_nick = str(getattr(bot1, "_login_nickname", "") or "") if bot1 is not None else ""

        if bot1 is None:
            return jsonify({
                "protocol_type": cfg_proto,
                "protocol_label": "Milky" if cfg_proto == "milky" else "OneBot v11",
                "impl_name": "",
                "impl_version": "",
                "qq_protocol_version": "",
                "endpoint": bot_endpoint or cfg_endpoint,
                "transports": bot_transports,
                "transport_mode": "未挂载",
                "ws_connected": False,
                "connected": False,
                "online": False,
                "connected_at": None,
                "connected_seconds": 0,
                "last_event_at": None,
                "rtt_ms": None,
                "uin": "",
                "nickname": "",
                "group_count": 0,
                "friend_count": 0,
                "secondary_connected": secondary_ok,
                "hub_clients": 0,
                "cached": False,
                "error": "主 Bot 实例尚未挂载",
            })

        now_mono = time.monotonic()
        with _proto_cache_lock:
            cached_snap = _proto_cache["snapshot"]
            snap_age = now_mono - float(_proto_cache["snapshot_at"] or 0.0)
            cached_meta = _proto_cache["meta"]
            meta_age = now_mono - float(_proto_cache["meta_at"] or 0.0)

        # 默认仅读取适配器内存中真实长连接状态与已缓存元数据，不因前端打开页面主动向协议端发起额外探测请求！
        if not force_refresh and cached_snap is not None and (ws_live and cached_meta is not None and meta_age < _PROTO_META_TTL or snap_age < _PROTO_STATUS_TTL):
            out = dict(cached_snap)
            out["transports"] = bot_transports
            out["ws_connected"] = ws_live
            out["connected"] = bool(ws_live or out.get("connected"))
            out["online"] = out["connected"]
            out["transport_mode"] = transport_mode
            out["connected_at"] = connected_at
            out["connected_seconds"] = connected_seconds
            out["last_event_at"] = last_event_at
            out["rtt_ms"] = passive_rtt_ms
            out["secondary_connected"] = secondary_ok
            out["cached"] = True
            return jsonify(out)

        need_meta = force_refresh or cached_meta is None or meta_age >= _PROTO_META_TTL
        meta_base = dict(cached_meta or {})

        result: Dict[str, Any] = {
            "protocol_type": "milky" if is_milky else cfg_proto,
            "protocol_label": "Milky" if (is_milky or cfg_proto == "milky") else "OneBot v11",
            "impl_name": meta_base.get("impl_name") or adapter_impl.get("impl_name", ""),
            "impl_version": meta_base.get("impl_version") or adapter_impl.get("impl_version", ""),
            "qq_protocol_version": meta_base.get("qq_protocol_version") or adapter_impl.get("qq_protocol_version", ""),
            "endpoint": bot_endpoint or cfg_endpoint,
            "transports": bot_transports,
            "transport_mode": transport_mode,
            "ws_connected": ws_live,
            "connected": ws_live,
            "online": ws_live,
            "connected_at": connected_at,
            "connected_seconds": connected_seconds,
            "last_event_at": last_event_at,
            "rtt_ms": passive_rtt_ms,
            "uin": str(meta_base.get("uin") or getattr(bot1, "id", "") or ""),
            "nickname": meta_base.get("nickname") or adapter_nick,
            "group_count": int(meta_base.get("group_count") or 0),
            "friend_count": int(meta_base.get("friend_count") or 0),
            "secondary_connected": secondary_ok,
            "hub_clients": 0,
            "cached": False,
            "error": "",
        }

        async def _probe():
            # 仅在首次缺少元数据、超过 5 分钟刷新窗口或用户手动点击刷新时拉取元信息；
            # 严禁把“前端请求触发探测”的时间当作协议端连接时间或延迟。
            ping_ok = bool(ws_live)
            impl_name = meta_base.get("impl_name") or adapter_impl.get("impl_name", "")
            impl_version = meta_base.get("impl_version") or adapter_impl.get("impl_version", "")
            qq_ver = meta_base.get("qq_protocol_version") or adapter_impl.get("qq_protocol_version", "")
            uin = str(meta_base.get("uin") or getattr(bot1, "id", "") or "")
            nickname = meta_base.get("nickname") or adapter_nick
            groups_count = int(meta_base.get("group_count") or 0)
            friends_count = int(meta_base.get("friend_count") or 0)

            if is_milky:
                if force_refresh or not impl_name or not ws_live:
                    try:
                        imp = await bot1._call_api("get_impl_info")
                        if isinstance(imp, dict) and imp.get("status") == "ok":
                            ping_ok = True
                            d = imp.get("data") if isinstance(imp.get("data"), dict) else {}
                            impl_name = str(d.get("impl_name") or d.get("name") or impl_name)
                            impl_version = str(d.get("impl_version") or d.get("version") or impl_version)
                            qq_ver = str(d.get("qq_protocol_version") or d.get("milky_version") or qq_ver)
                    except Exception:
                        pass
                if force_refresh or not nickname:
                    try:
                        login_res = await bot1.get_login_info()
                        if isinstance(login_res, dict) and login_res.get("status") == "ok":
                            ping_ok = True
                            ld = login_res.get("data") if isinstance(login_res.get("data"), dict) else {}
                            uin = str(ld.get("user_id") or ld.get("uin") or uin)
                            nickname = str(ld.get("nickname") or nickname)
                    except Exception:
                        pass
            else:
                if not ws_live or force_refresh:
                    try:
                        st_res = await bot1._call_api("get_status", {})
                        if isinstance(st_res, dict) and st_res.get("status") == "ok":
                            ping_ok = True
                    except Exception:
                        pass
                if need_meta or not nickname:
                    try:
                        login_res = await (bot1.get_login_info() if hasattr(bot1, "get_login_info") else bot1._call_api("get_login_info", {}))
                        if isinstance(login_res, dict) and login_res.get("status") == "ok":
                            ping_ok = True
                            ld = login_res.get("data") if isinstance(login_res.get("data"), dict) else {}
                            uin = str(ld.get("user_id") or ld.get("uin") or uin)
                            nickname = str(ld.get("nickname") or nickname)
                    except Exception:
                        pass
                if need_meta or not impl_name:
                    try:
                        ver = await bot1._call_api("get_version_info", {})
                        if isinstance(ver, dict) and ver.get("status") == "ok" and isinstance(ver.get("data"), dict):
                            d = ver["data"]
                            impl_name = str(d.get("app_name") or impl_name)
                            impl_version = str(d.get("app_version") or impl_version)
                            qq_ver = str(d.get("protocol_version") or qq_ver)
                    except Exception:
                        pass

            # 群数量与好友数量每 5 分钟或手动刷新时拉取一次，避免高频轮询压垮协议端
            if need_meta and (ping_ok or ws_live):
                try:
                    gl = await bot1.get_group_list()
                    if isinstance(gl, dict) and isinstance(gl.get("data"), list):
                        groups_count = len(gl["data"])
                except Exception:
                    pass
                try:
                    fl = await bot1.get_friend_list()
                    if isinstance(fl, dict) and isinstance(fl.get("data"), list):
                        friends_count = len(fl["data"])
                except Exception:
                    pass

            return ping_ok, impl_name, impl_version, qq_ver, uin, nickname, groups_count, friends_count

        try:
            ping_ok, impl_name, impl_ver, qq_ver, uin, nickname, g_cnt, f_cnt = _run_on_bot_loop(app, _probe(), timeout=8.0)
            ok = bool(ping_ok or ws_live)
            latest_connected_at = getattr(bot1, "_connected_at", None) or connected_at
            latest_connected_sec = max(0, int(time.time() - float(latest_connected_at))) if latest_connected_at else 0
            latest_rtt = getattr(bot1, "_last_api_rtt_ms", None)
            if latest_rtt is None:
                latest_rtt = passive_rtt_ms
            result.update(
                {
                    "connected": ok,
                    "online": ok,
                    "connected_at": latest_connected_at,
                    "connected_seconds": latest_connected_sec,
                    "last_event_at": getattr(bot1, "_last_event_at", None) or last_event_at,
                    "rtt_ms": latest_rtt,
                    "impl_name": impl_name or ("Milky 协议端" if is_milky else "OneBot v11 协议端"),
                    "impl_version": impl_ver,
                    "qq_protocol_version": qq_ver,
                    "uin": uin,
                    "nickname": nickname,
                    "group_count": g_cnt,
                    "friend_count": f_cnt,
                }
            )
            with _proto_cache_lock:
                _proto_cache["snapshot"] = dict(result)
                _proto_cache["snapshot_at"] = time.monotonic()
                if need_meta and ok:
                    _proto_cache["meta"] = {
                        "impl_name": result["impl_name"],
                        "impl_version": impl_ver,
                        "qq_protocol_version": qq_ver,
                        "uin": uin,
                        "nickname": nickname,
                        "group_count": g_cnt,
                        "friend_count": f_cnt,
                    }
                    _proto_cache["meta_at"] = time.monotonic()
        except Exception as e:
            result["error"] = str(e)
            if not ws_live:
                result["impl_name"] = "未连接"

        return jsonify(result)

    # ==========================================
    # B. Telemetry & Stats (Messages / Tool Calls / Tokens / System)
    # ==========================================
    try:
        psutil.cpu_percent(interval=None)
    except Exception:
        pass

    @app.route("/api/stats/telemetry", methods=["GET"])
    @auth_decorator
    def api_stats_telemetry():
        bot1 = app.config.get("PRIMARY_BOT")
        snap = telemetry.snapshot(bot_self_id=getattr(bot1, "id", None) if bot1 is not None else None)
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage(REPO_ROOT)
        pm_getter = app.config.get("PLUGIN_MANAGER_GETTER")
        loaded_plugins = []
        if callable(pm_getter):
            pm = pm_getter()
            if pm and hasattr(pm, "get_loaded_plugins"):
                try:
                    loaded_plugins = list(pm.get_loaded_plugins())
                except Exception:
                    pass
        snap["system"] = {
            "cpu_percent": cpu,
            "memory_used": mem.used,
            "memory_total": mem.total,
            "memory_percent": mem.percent,
            "disk_used": disk.used,
            "disk_total": disk.total,
            "disk_percent": disk.percent,
            "process_rss": psutil.Process(os.getpid()).memory_info().rss,
        }
        snap["loaded_plugins_count"] = len(loaded_plugins)
        return jsonify(snap)

    # ==========================================
    # C. Dynamic /models Proxy & Hot-Switch (Zero API Key Exposure)
    # ==========================================
    _models_cache: Dict[str, Dict[str, Any]] = {}

    @app.route("/api/models/list", methods=["GET"])
    @auth_decorator
    def api_models_list():
        core_cfg_path = os.path.join(REPO_ROOT, "run", "core_reply", "config.yaml")
        if not os.path.isfile(core_cfg_path):
            return jsonify({"error": "未找到 run/core_reply/config.yaml"}), 404

        try:
            with open(core_cfg_path, "r", encoding="utf-8") as f:
                cfg_data = _make_yaml().load(f) or {}
        except Exception as e:
            return jsonify({"error": f"读取 core_reply 配置失败: {e}"}), 500

        llm_cfg = cfg_data.get("llm") or {}
        trig_cfg = cfg_data.get("trigger_llm") or {}
        active_provider = str(llm_cfg.get("provider") or "openai").lower()
        req_provider = str(request.args.get("provider") or active_provider).lower()
        force_refresh = request.args.get("refresh") in ("1", "true", "yes")

        oa_cfg = llm_cfg.get("openai") or {}
        gm_cfg = llm_cfg.get("gemini") or {}

        main_model = str(gm_cfg.get("model", "") if active_provider == "gemini" else oa_cfg.get("model", ""))
        trigger_model = str(trig_cfg.get("model", ""))

        if req_provider == "gemini":
            raw_keys = gm_cfg.get("api_keys") or []
            if isinstance(raw_keys, str):
                raw_keys = [raw_keys]
            api_key = next((str(k).strip() for k in raw_keys if str(k).strip()), "")
            base_url = str(gm_cfg.get("base_url") or "https://generativelanguage.googleapis.com").rstrip("/")
        else:
            raw_keys = oa_cfg.get("api_keys") or []
            if isinstance(raw_keys, str):
                raw_keys = [raw_keys]
            api_key = next((str(k).strip() for k in raw_keys if str(k).strip()), "")
            base_url = str(oa_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")

        parsed_host = urllib.parse.urlsplit(base_url).netloc if base_url else ""
        cache_key = f"{req_provider}:{base_url}"
        cached = _models_cache.get(cache_key)
        local_only = request.args.get("local_only") in ("1", "true", "yes")
        if local_only:
            return jsonify(
                {
                    "provider": req_provider,
                    "active_provider": active_provider,
                    "main_model": main_model,
                    "openai_model": str(oa_cfg.get("model", "")),
                    "gemini_model": str(gm_cfg.get("model", "")),
                    "trigger_model": trigger_model,
                    "trigger_enabled": bool(trig_cfg.get("enable", False)),
                    "base_host": parsed_host,
                    "models": cached["models"] if cached else [],
                    "fetched_at": cached["fetched_at"] if cached else None,
                    "from_cache": True,
                    "local_only": True,
                }
            )
        if not force_refresh and cached and (time.time() - cached["ts"] < 120):
            return jsonify(
                {
                    "provider": req_provider,
                    "active_provider": active_provider,
                    "main_model": main_model,
                    "openai_model": str(oa_cfg.get("model", "")),
                    "gemini_model": str(gm_cfg.get("model", "")),
                    "trigger_model": trigger_model,
                    "trigger_enabled": bool(trig_cfg.get("enable", False)),
                    "base_host": parsed_host,
                    "models": cached["models"],
                    "fetched_at": cached["fetched_at"],
                    "from_cache": True,
                }
            )

        if not api_key:
            return jsonify(
                {
                    "provider": req_provider,
                    "active_provider": active_provider,
                    "main_model": main_model,
                    "openai_model": str(oa_cfg.get("model", "")),
                    "gemini_model": str(gm_cfg.get("model", "")),
                    "trigger_model": trigger_model,
                    "trigger_enabled": bool(trig_cfg.get("enable", False)),
                    "base_host": parsed_host,
                    "models": [],
                    "error": f"当前 {req_provider} 未配置有效 api_keys，请在配置中心填写后再拉取 /models",
                }
            )

        models_out: List[Dict[str, Any]] = []
        err_msg = ""
        try:
            with httpx.Client(timeout=8.0, follow_redirects=True) as client:
                if req_provider == "gemini":
                    cand_urls = [
                        f"{base_url}/v1beta/models" if "/v1" not in base_url else f"{base_url}/models",
                    ]
                    resp = None
                    for u in cand_urls:
                        r = client.get(u, params={"key": api_key})
                        resp = r
                        if r.status_code == 200:
                            break
                    if resp is not None and resp.status_code == 200:
                        j = resp.json()
                        for item in j.get("models", []):
                            raw_name = str(item.get("name") or "")
                            mid = raw_name.replace("models/", "", 1) if raw_name.startswith("models/") else raw_name
                            if mid:
                                models_out.append(
                                    {
                                        "id": mid,
                                        "display_name": str(item.get("displayName") or mid),
                                        "owned_by": "google",
                                        "context_length": item.get("inputTokenLimit"),
                                    }
                                )
                    else:
                        err_msg = f"上游 /models 返回 HTTP {resp.status_code if resp else 'N/A'}"
                else:
                    # 兼容 base_url 已带 /v1 或未带 /v1 的两种常见写法
                    cand_urls = [f"{base_url}/models"]
                    if not base_url.endswith("/v1"):
                        cand_urls.append(f"{base_url}/v1/models")
                    headers = {"Authorization": f"Bearer {api_key}"}
                    resp = None
                    for u in cand_urls:
                        r = client.get(u, headers=headers)
                        resp = r
                        if r.status_code == 200:
                            break
                    if resp is not None and resp.status_code == 200:
                        j = resp.json()
                        raw_list = j.get("data") if isinstance(j, dict) else (j if isinstance(j, list) else [])
                        for item in raw_list:
                            if isinstance(item, dict) and item.get("id"):
                                models_out.append(
                                    {
                                        "id": str(item["id"]),
                                        "display_name": str(item.get("name") or item["id"]),
                                        "owned_by": str(item.get("owned_by") or req_provider),
                                        "context_length": item.get("context_length") or item.get("max_context_length"),
                                    }
                                )
                            elif isinstance(item, str):
                                models_out.append({"id": item, "display_name": item, "owned_by": req_provider})
                    else:
                        err_msg = f"上游 /models 返回 HTTP {resp.status_code if resp else 'N/A'}"
        except Exception as e:
            err_msg = f"请求上游 /models 失败: {e}"

        models_out.sort(key=lambda x: x["id"].lower())
        fetched_at = datetime.datetime.now().strftime("%H:%M:%S")
        if models_out:
            _models_cache[cache_key] = {"ts": time.time(), "models": models_out, "fetched_at": fetched_at}

        return jsonify(
            {
                "provider": req_provider,
                "active_provider": active_provider,
                "main_model": main_model,
                "openai_model": str(oa_cfg.get("model", "")),
                "gemini_model": str(gm_cfg.get("model", "")),
                "trigger_model": trigger_model,
                "trigger_enabled": bool(trig_cfg.get("enable", False)),
                "base_host": parsed_host,
                "models": models_out,
                "fetched_at": fetched_at,
                "from_cache": False,
                "error": err_msg,
            }
        )

    @app.route("/api/models/switch", methods=["POST"])
    @auth_decorator
    def api_models_switch():
        body = request.get_json(silent=True) or {}
        target = str(body.get("target") or "main").lower()  # main | trigger
        provider = str(body.get("provider") or "").lower()
        model = str(body.get("model") or "").strip()
        if not model:
            return jsonify({"error": "模型名称不能为空"}), 400

        core_cfg_path = os.path.join(REPO_ROOT, "run", "core_reply", "config.yaml")
        if not os.path.isfile(core_cfg_path):
            return jsonify({"error": "未找到 core_reply/config.yaml"}), 404

        with yaml_save_lock:
            try:
                y = _make_yaml()
                with open(core_cfg_path, "r", encoding="utf-8") as f:
                    data = y.load(f) or {}

                if target == "trigger":
                    if "trigger_llm" not in data or not isinstance(data["trigger_llm"], dict):
                        data["trigger_llm"] = {}
                    data["trigger_llm"]["model"] = model
                else:
                    if "llm" not in data or not isinstance(data["llm"], dict):
                        data["llm"] = {}
                    active_p = provider if provider in ("openai", "gemini") else str(data["llm"].get("provider") or "openai").lower()
                    data["llm"]["provider"] = active_p
                    if active_p not in data["llm"] or not isinstance(data["llm"][active_p], dict):
                        data["llm"][active_p] = {}
                    data["llm"][active_p]["model"] = model

                with open(core_cfg_path, "w", encoding="utf-8") as f:
                    y.dump(data, f)

                # 立即同步内存 config 对象，免重启生效
                cfg = app.config.get("WEBUI_CONFIG")
                if cfg and hasattr(cfg, "core_reply") and hasattr(cfg.core_reply, "config"):
                    if target == "trigger":
                        cfg.core_reply.config.setdefault("trigger_llm", {})["model"] = model
                    else:
                        active_p = provider if provider in ("openai", "gemini") else str(cfg.core_reply.config.get("llm", {}).get("provider") or "openai").lower()
                        cfg.core_reply.config.setdefault("llm", {})["provider"] = active_p
                        cfg.core_reply.config["llm"].setdefault(active_p, {})["model"] = model

                return jsonify({"message": f"已热切换{'触发模型' if target == 'trigger' else '主对话模型'}为 {model}"})
            except Exception as e:
                return jsonify({"error": f"切换模型失败: {e}"}), 500

    # ==========================================
    # D. Persona & PNG Character Cards
    # ==========================================
    def _safe_chara_path(name: str) -> Optional[str]:
        base = os.path.basename(str(name or "").strip())
        if not base or base in (".", ".."):
            return None
        cand = os.path.abspath(os.path.join(CHARA_DIR, base))
        if os.path.commonpath([cand, os.path.abspath(CHARA_DIR)]) != os.path.abspath(CHARA_DIR):
            return None
        return cand

    @app.route("/api/personas/list", methods=["GET"])
    @auth_decorator
    def api_personas_list():
        os.makedirs(CHARA_DIR, exist_ok=True)
        active_file = ""
        persona_name = ""
        core_cfg_path = os.path.join(REPO_ROOT, "run", "core_reply", "config.yaml")
        if os.path.isfile(core_cfg_path):
            try:
                with open(core_cfg_path, "r", encoding="utf-8") as f:
                    d = _make_yaml().load(f) or {}
                pcfg = d.get("persona") or {}
                active_file = str(pcfg.get("chara_file") or "").strip()
                persona_name = str(pcfg.get("name") or "").strip()
            except Exception:
                pass

        items = []
        for fname in sorted(os.listdir(CHARA_DIR)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in (".txt", ".json", ".png"):
                continue
            fpath = os.path.join(CHARA_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            st = os.stat(fpath)
            item: Dict[str, Any] = {
                "filename": fname,
                "kind": "png_card" if ext == ".png" else ("json_card" if ext == ".json" else "text"),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "active": fname == active_file,
                "preview": "",
                "card_meta": {},
            }
            if ext == ".png":
                item["image_url"] = f"/api/personas/image/{urllib.parse.quote(fname)}"
                meta = _extract_png_chara_meta(fpath)
                item["card_meta"] = meta
                item["preview"] = meta.get("description") or meta.get("card_name") or "PNG 角色卡"
            elif ext == ".txt":
                try:
                    with open(fpath, "r", encoding="utf-8", errors="replace") as rf:
                        item["preview"] = rf.read(220).strip()
                except Exception:
                    pass
            elif ext == ".json":
                try:
                    with open(fpath, "r", encoding="utf-8", errors="replace") as rf:
                        jd = json.load(rf)
                    inner = jd.get("data") if isinstance(jd, dict) and isinstance(jd.get("data"), dict) else jd
                    if isinstance(inner, dict):
                        item["preview"] = str(inner.get("description") or inner.get("personality") or inner.get("name") or "")[:220]
                except Exception:
                    pass
            items.append(item)

        return jsonify({"active_file": active_file, "persona_name": persona_name, "items": items})

    @app.route("/api/personas/image/<path:filename>", methods=["GET"])
    @auth_decorator
    def api_personas_image(filename):
        p = _safe_chara_path(filename)
        if not p or not os.path.isfile(p):
            return jsonify({"error": "角色卡图片不存在"}), 404
        return send_file(p)

    @app.route("/api/personas/content", methods=["GET"])
    @auth_decorator
    def api_personas_content():
        fname = request.args.get("name", "")
        p = _safe_chara_path(fname)
        if not p or not os.path.isfile(p):
            return jsonify({"error": "人设文件不存在"}), 404
        ext = os.path.splitext(p)[1].lower()
        if ext == ".png":
            return jsonify({"filename": os.path.basename(p), "kind": "png_card", "card_meta": _extract_png_chara_meta(p), "editable": False})
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return jsonify({"filename": os.path.basename(p), "kind": "json_card" if ext == ".json" else "text", "content": content, "editable": True})

    @app.route("/api/personas/switch", methods=["POST"])
    @auth_decorator
    def api_personas_switch():
        body = request.get_json(silent=True) or {}
        fname = str(body.get("filename") or "").strip()
        persona_name = body.get("persona_name")
        p = _safe_chara_path(fname)
        if not p or not os.path.isfile(p):
            return jsonify({"error": "目标人设文件不存在"}), 404

        core_cfg_path = os.path.join(REPO_ROOT, "run", "core_reply", "config.yaml")
        with yaml_save_lock:
            try:
                y = _make_yaml()
                with open(core_cfg_path, "r", encoding="utf-8") as f:
                    data = y.load(f) or {}
                data.setdefault("persona", {})["chara_file"] = os.path.basename(p)
                if persona_name is not None:
                    data["persona"]["name"] = str(persona_name)
                with open(core_cfg_path, "w", encoding="utf-8") as f:
                    y.dump(data, f)

                cfg = app.config.get("WEBUI_CONFIG")
                if cfg and hasattr(cfg, "core_reply") and hasattr(cfg.core_reply, "config"):
                    cfg.core_reply.config.setdefault("persona", {})["chara_file"] = os.path.basename(p)
                    if persona_name is not None:
                        cfg.core_reply.config["persona"]["name"] = str(persona_name)

                return jsonify({"message": f"已热切换人设为 {os.path.basename(p)}"})
            except Exception as e:
                return jsonify({"error": f"切换人设失败: {e}"}), 500

    @app.route("/api/personas/save", methods=["POST"])
    @auth_decorator
    def api_personas_save():
        body = request.get_json(silent=True) or {}
        fname = str(body.get("filename") or "").strip()
        content = str(body.get("content") or "")
        if not fname:
            return jsonify({"error": "文件名不能为空"}), 400
        if not fname.lower().endswith((".txt", ".json")):
            fname = fname + ".txt"
        p = _safe_chara_path(fname)
        if not p:
            return jsonify({"error": "非法文件名"}), 400
        if fname.lower().endswith(".json"):
            try:
                json.loads(content)
            except Exception as e:
                return jsonify({"error": f"JSON 格式错误: {e}"}), 400
        os.makedirs(CHARA_DIR, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return jsonify({"message": f"已保存人设 {os.path.basename(p)}", "filename": os.path.basename(p)})

    @app.route("/api/personas/upload", methods=["POST"])
    @auth_decorator
    def api_personas_upload():
        os.makedirs(CHARA_DIR, exist_ok=True)
        files = request.files.getlist("files") or request.files.getlist("file")
        if not files:
            return jsonify({"error": "未收到上传文件"}), 400
        saved = []
        for f in files:
            base = os.path.basename(f.filename or "").strip()
            ext = os.path.splitext(base)[1].lower()
            if not base or ext not in (".png", ".txt", ".json"):
                continue
            p = _safe_chara_path(base)
            if p:
                f.save(p)
                saved.append(base)
        return jsonify({"message": f"已导入 {len(saved)} 个人设文件", "saved": saved})

    @app.route("/api/personas/delete", methods=["POST"])
    @auth_decorator
    def api_personas_delete():
        body = request.get_json(silent=True) or {}
        fname = str(body.get("filename") or "").strip()
        p = _safe_chara_path(fname)
        if not p or not os.path.isfile(p):
            return jsonify({"error": "文件不存在"}), 404
        os.remove(p)
        return jsonify({"message": f"已删除 {os.path.basename(p)}"})

    # ==========================================
    # E. Real-Time Log Stream (SSE + Recent Buffer)
    # ==========================================
    @app.route("/api/logs/recent", methods=["GET"])
    @auth_decorator
    def api_logs_recent():
        log_hub.attach()
        limit = int(request.args.get("limit", 300))
        return jsonify({"logs": log_hub.recent(limit)})

    @app.route("/api/logs/stream", methods=["GET"])
    @auth_decorator
    def api_logs_stream():
        log_hub.attach()
        q = log_hub.subscribe()

        @stream_with_context
        def _gen():
            try:
                # 先发最近 300 条快照
                init_items = log_hub.recent(300)
                yield f"event: snapshot\ndata: {json.dumps(init_items, ensure_ascii=False)}\n\n"
                while True:
                    try:
                        item = q.get(timeout=15.0)
                        yield f"event: log\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                log_hub.unsubscribe(q)

        return Response(_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ==========================================
    # F. Database Telemetry & Visual CRUD Editor
    # ==========================================
    _db_ov_lock = threading.Lock()
    _db_ov_per_file: Dict[str, Dict[str, Any]] = {}
    _db_ov_cache: Dict[str, Any] = {
        "payload": None,
        "ts": 0.0,
        "refreshing": False,
    }
    _DB_OVERVIEW_TTL = 30.0
    _DB_LARGE_RECOUNT_TTL = 60.0

    def _file_sig(fpath: str) -> Tuple[int, float, int, float]:
        try:
            st = os.stat(fpath)
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size, mtime = 0, 0.0
        wal_path = fpath + "-wal"
        try:
            wst = os.stat(wal_path)
            wsize, wmtime = wst.st_size, wst.st_mtime
        except OSError:
            wsize, wmtime = 0, 0.0
        return (size, mtime, wsize, wmtime)

    def _compute_db_overview(force_refresh: bool = False) -> Dict[str, Any]:
        dbs = _discover_databases()
        result = []
        total_size = 0
        total_rows_all = 0
        now_mono = time.monotonic()

        for db_name, fpath in dbs.items():
            sig = _file_sig(fpath)
            size, mtime = sig[0], sig[1]
            total_size += size
            with _db_ov_lock:
                prev = _db_ov_per_file.get(db_name)

            # 文件及 WAL 未变化时 0 次 SQLite 查询；>10MB 的大库在 60s 内也复用缓存行数，避免 1GB+ 全盘 COUNT(*)
            reuse = False
            if not force_refresh and prev is not None:
                if prev.get("sig") == sig:
                    reuse = True
                elif size >= 10 * 1024 * 1024 and (now_mono - float(prev.get("counted_at") or 0.0)) < _DB_LARGE_RECOUNT_TTL:
                    reuse = True

            if reuse and prev is not None:
                tables_info = prev["tables"]
                db_rows = prev["rows"]
                err = prev["error"]
            else:
                tables_info = []
                db_rows = 0
                err = ""
                if size > 0:
                    try:
                        conn = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=2.0)
                        trows = conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                        ).fetchall()
                        for (tname,) in trows:
                            safe_t = '"' + tname.replace('"', '""') + '"'
                            try:
                                cnt = int(conn.execute(f"SELECT COUNT(*) FROM {safe_t}").fetchone()[0])
                            except Exception:
                                cnt = 0
                            tables_info.append({"name": tname, "rows": cnt})
                            db_rows += cnt
                        conn.close()
                    except Exception as e:
                        err = str(e)
                with _db_ov_lock:
                    _db_ov_per_file[db_name] = {
                        "sig": sig,
                        "tables": tables_info,
                        "rows": db_rows,
                        "error": err,
                        "counted_at": now_mono,
                    }

            total_rows_all += db_rows
            result.append(
                {
                    "name": db_name,
                    "size": size,
                    "mtime": mtime,
                    "table_count": len(tables_info),
                    "total_rows": db_rows,
                    "tables": tables_info,
                    "error": err,
                }
            )
        result.sort(key=lambda x: x["size"], reverse=True)
        payload = {"databases": result, "total_size": total_size, "total_rows": total_rows_all}
        with _db_ov_lock:
            _db_ov_cache["payload"] = payload
            _db_ov_cache["ts"] = time.monotonic()
        return payload

    def _refresh_db_overview_bg():
        with _db_ov_lock:
            if _db_ov_cache["refreshing"]:
                return
            _db_ov_cache["refreshing"] = True

        def _bg():
            try:
                _compute_db_overview(force_refresh=False)
            except Exception:
                pass
            finally:
                with _db_ov_lock:
                    _db_ov_cache["refreshing"] = False

        threading.Thread(target=_bg, daemon=True, name="DbOverviewRefresh").start()

    # 启动后异步预热数据库总览与历史收发兜底缓存，确保首次打开总览页即毫秒级直出
    def _startup_prewarm():
        time.sleep(0.5)
        try:
            bot1 = app.config.get("PRIMARY_BOT")
            telemetry.refresh_db_floors(bot_self_id=getattr(bot1, "id", None) if bot1 is not None else None, sync=False)
        except Exception:
            pass
        try:
            _refresh_db_overview_bg()
        except Exception:
            pass

    threading.Thread(target=_startup_prewarm, daemon=True, name="WebUIV2Prewarm").start()

    @app.route("/api/db/overview", methods=["GET"])
    @auth_decorator
    def api_db_overview():
        force_refresh = request.args.get("refresh") in ("1", "true", "yes")
        now_mono = time.monotonic()
        with _db_ov_lock:
            cached = _db_ov_cache["payload"]
            age = now_mono - float(_db_ov_cache["ts"] or 0.0)

        if not force_refresh and cached is not None:
            if age >= _DB_OVERVIEW_TTL:
                _refresh_db_overview_bg()
            return jsonify(cached)

        return jsonify(_compute_db_overview(force_refresh=force_refresh))

    @app.route("/api/db/tables", methods=["GET"])
    @auth_decorator
    def api_db_tables():
        db_name = request.args.get("db", "")
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库名称"}), 404
        try:
            conn = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=3.0)
            tables = []
            for (tname,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall():
                safe_t = '"' + tname.replace('"', '""') + '"'
                cols = []
                pks = []
                for cid, cname, ctype, notnull, dflt, pk in conn.execute(f"PRAGMA table_info({safe_t})").fetchall():
                    cols.append(
                        {
                            "name": cname,
                            "type": ctype or "TEXT",
                            "notnull": bool(notnull),
                            "default": dflt,
                            "pk": bool(pk),
                        }
                    )
                    if pk:
                        pks.append(cname)
                cnt = int(conn.execute(f"SELECT COUNT(*) FROM {safe_t}").fetchone()[0])
                tables.append({"name": tname, "rows": cnt, "columns": cols, "primary_keys": pks})
            conn.close()
            return jsonify({"db": db_name, "tables": tables})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/db/rows", methods=["GET"])
    @auth_decorator
    def api_db_rows():
        db_name = request.args.get("db", "")
        table = request.args.get("table", "")
        page = max(1, int(request.args.get("page", 1)))
        page_size = max(1, min(int(request.args.get("pageSize", 30)), 200))
        search = str(request.args.get("search", "")).strip()
        sort_by = str(request.args.get("sortBy", "")).strip()
        sort_order = "DESC" if str(request.args.get("sortOrder", "")).lower() == "desc" else "ASC"

        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            conn = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=3.0)
            valid_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            safe_t = _valid_sql_ident(table, valid_tables)
            if not safe_t:
                conn.close()
                return jsonify({"error": "数据表不存在"}), 404

            col_info = conn.execute(f"PRAGMA table_info({safe_t})").fetchall()
            col_names = [r[1] for r in col_info]
            columns = [{"name": r[1], "type": r[2] or "TEXT", "notnull": bool(r[3]), "default": r[4], "pk": bool(r[5])} for r in col_info]

            # 判断表是否支持 rowid（WITHOUT ROWID 表无 rowid）
            has_rowid = True
            try:
                conn.execute(f"SELECT rowid FROM {safe_t} LIMIT 1").fetchall()
            except Exception:
                has_rowid = False

            where_sql = ""
            params: List[Any] = []
            if search and col_names:
                like_exprs = [f'CAST("{c.replace(chr(34), chr(34)*2)}" AS TEXT) LIKE ?' for c in col_names]
                where_sql = " WHERE " + " OR ".join(like_exprs)
                params = [f"%{search}%"] * len(col_names)

            total = int(conn.execute(f"SELECT COUNT(*) FROM {safe_t}{where_sql}", params).fetchone()[0])

            order_sql = ""
            if sort_by in col_names:
                order_sql = f' ORDER BY "{sort_by.replace(chr(34), chr(34)*2)}" {sort_order}'
            elif has_rowid:
                order_sql = " ORDER BY rowid DESC"

            select_cols = ("rowid AS _rowid_, " if has_rowid else "") + ", ".join(
                f'"{c.replace(chr(34), chr(34)*2)}"' for c in col_names
            )
            offset = (page - 1) * page_size
            raw_rows = conn.execute(
                f"SELECT {select_cols} FROM {safe_t}{where_sql}{order_sql} LIMIT ? OFFSET ?",
                params + [page_size, offset],
            ).fetchall()
            conn.close()

            rows_out = []
            for r in raw_rows:
                obj: Dict[str, Any] = {}
                idx_offset = 1 if has_rowid else 0
                if has_rowid:
                    obj["_rowid_"] = r[0]
                for i, cname in enumerate(col_names):
                    val = r[i + idx_offset]
                    if isinstance(val, bytes):
                        obj[cname] = f"<BLOB {len(val)} bytes>"
                    else:
                        obj[cname] = val
                rows_out.append(obj)

            return jsonify(
                {
                    "db": db_name,
                    "table": table,
                    "has_rowid": has_rowid,
                    "columns": columns,
                    "rows": rows_out,
                    "total": total,
                    "page": page,
                    "pageSize": page_size,
                }
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/db/row/insert", methods=["POST"])
    @auth_decorator
    def api_db_row_insert():
        body = request.get_json(silent=True) or {}
        db_name = str(body.get("db") or "")
        table = str(body.get("table") or "")
        values = body.get("values") or {}
        if not isinstance(values, dict) or not values:
            return jsonify({"error": "插入数据不能为空"}), 400
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            conn = sqlite3.connect(fpath, timeout=5.0)
            valid_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            safe_t = _valid_sql_ident(table, valid_tables)
            if not safe_t:
                conn.close()
                return jsonify({"error": "数据表不存在"}), 404
            col_names = {r[1] for r in conn.execute(f"PRAGMA table_info({safe_t})").fetchall()}
            cols = []
            vals = []
            for k, v in values.items():
                if k in col_names:
                    cols.append('"' + k.replace('"', '""') + '"')
                    vals.append(v)
            if not cols:
                conn.close()
                return jsonify({"error": "没有有效的字段名"}), 400
            placeholders = ", ".join(["?"] * len(cols))
            cur = conn.execute(f"INSERT INTO {safe_t} ({', '.join(cols)}) VALUES ({placeholders})", vals)
            conn.commit()
            rid = cur.lastrowid
            conn.close()
            return jsonify({"message": "新增记录成功", "rowid": rid})
        except Exception as e:
            return jsonify({"error": f"新增失败: {e}"}), 400

    @app.route("/api/db/row/update", methods=["POST"])
    @auth_decorator
    def api_db_row_update():
        body = request.get_json(silent=True) or {}
        db_name = str(body.get("db") or "")
        table = str(body.get("table") or "")
        rowid = body.get("rowid")
        pk_match = body.get("pk") or {}
        values = body.get("values") or {}
        if not isinstance(values, dict) or not values:
            return jsonify({"error": "更新字段不能为空"}), 400
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            conn = sqlite3.connect(fpath, timeout=5.0)
            valid_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            safe_t = _valid_sql_ident(table, valid_tables)
            if not safe_t:
                conn.close()
                return jsonify({"error": "数据表不存在"}), 404
            col_names = {r[1] for r in conn.execute(f"PRAGMA table_info({safe_t})").fetchall()}
            sets = []
            params = []
            for k, v in values.items():
                if k in col_names and k != "_rowid_":
                    sets.append(f'"{k.replace(chr(34), chr(34)*2)}" = ?')
                    params.append(v)
            if not sets:
                conn.close()
                return jsonify({"error": "没有可更新的有效字段"}), 400
            if rowid is not None:
                where_sql = "rowid = ?"
                params.append(rowid)
            elif isinstance(pk_match, dict) and pk_match:
                clauses = []
                for k, v in pk_match.items():
                    if k in col_names:
                        clauses.append(f'"{k.replace(chr(34), chr(34)*2)}" = ?')
                        params.append(v)
                if not clauses:
                    conn.close()
                    return jsonify({"error": "缺少有效定位主键"}), 400
                where_sql = " AND ".join(clauses)
            else:
                conn.close()
                return jsonify({"error": "缺少 rowid 或主键定位条件"}), 400

            cur = conn.execute(f"UPDATE {safe_t} SET {', '.join(sets)} WHERE {where_sql}", params)
            conn.commit()
            affected = cur.rowcount
            conn.close()
            return jsonify({"message": f"已更新 {affected} 条记录", "affected": affected})
        except Exception as e:
            return jsonify({"error": f"更新失败: {e}"}), 400

    @app.route("/api/db/row/delete", methods=["POST"])
    @auth_decorator
    def api_db_row_delete():
        body = request.get_json(silent=True) or {}
        db_name = str(body.get("db") or "")
        table = str(body.get("table") or "")
        rowids = body.get("rowids") or []
        pk_match = body.get("pk") or {}
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            conn = sqlite3.connect(fpath, timeout=5.0)
            valid_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            safe_t = _valid_sql_ident(table, valid_tables)
            if not safe_t:
                conn.close()
                return jsonify({"error": "数据表不存在"}), 404
            col_names = {r[1] for r in conn.execute(f"PRAGMA table_info({safe_t})").fetchall()}
            if isinstance(rowids, list) and rowids:
                ph = ", ".join(["?"] * len(rowids))
                cur = conn.execute(f"DELETE FROM {safe_t} WHERE rowid IN ({ph})", rowids)
            elif isinstance(pk_match, dict) and pk_match:
                clauses = []
                params = []
                for k, v in pk_match.items():
                    if k in col_names:
                        clauses.append(f'"{k.replace(chr(34), chr(34)*2)}" = ?')
                        params.append(v)
                if not clauses:
                    conn.close()
                    return jsonify({"error": "无效主键条件"}), 400
                cur = conn.execute(f"DELETE FROM {safe_t} WHERE {' AND '.join(clauses)}", params)
            else:
                conn.close()
                return jsonify({"error": "请指定要删除的记录"}), 400
            conn.commit()
            affected = cur.rowcount
            conn.close()
            return jsonify({"message": f"已删除 {affected} 条记录", "affected": affected})
        except Exception as e:
            return jsonify({"error": f"删除失败: {e}"}), 400

    @app.route("/api/db/query", methods=["POST"])
    @auth_decorator
    def api_db_query():
        body = request.get_json(silent=True) or {}
        db_name = str(body.get("db") or "")
        sql = str(body.get("sql") or "").strip()
        allow_write = bool(body.get("allow_write", False))
        if not sql:
            return jsonify({"error": "SQL 语句不能为空"}), 400
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        first_kw = sql.lstrip(" (").split(None, 1)[0].upper() if sql.lstrip(" (") else ""
        is_read = first_kw in ("SELECT", "PRAGMA", "EXPLAIN", "WITH")
        if not is_read and not allow_write:
            return jsonify({"error": "当前为只读模式，如需执行写操作请勾选「允许写入 SQL」"}), 403
        try:
            conn = sqlite3.connect(f"file:{fpath}?mode=ro", uri=True, timeout=5.0) if (is_read and not allow_write) else sqlite3.connect(fpath, timeout=5.0)
            cur = conn.execute(sql)
            if cur.description:
                cols = [d[0] for d in cur.description]
                raw = cur.fetchmany(500)
                rows = [{cols[i]: (f"<BLOB {len(r[i])}B>" if isinstance(r[i], bytes) else r[i]) for i in range(len(cols))} for r in raw]
                conn.close()
                return jsonify({"columns": cols, "rows": rows, "rowcount": len(rows)})
            else:
                conn.commit()
                rc = cur.rowcount
                conn.close()
                return jsonify({"columns": [], "rows": [], "rowcount": rc, "message": f"执行成功，影响 {rc} 行"})
        except Exception as e:
            return jsonify({"error": f"SQL 执行错误: {e}"}), 400

    @app.route("/api/db/vacuum", methods=["POST"])
    @auth_decorator
    def api_db_vacuum():
        body = request.get_json(silent=True) or {}
        db_name = str(body.get("db") or "")
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            before = os.path.getsize(fpath)
            conn = sqlite3.connect(fpath, timeout=10.0)
            conn.execute("VACUUM")
            conn.close()
            after = os.path.getsize(fpath)
            return jsonify({"message": f"空间整理完成：{before // 1024} KB → {after // 1024} KB", "before": before, "after": after})
        except Exception as e:
            return jsonify({"error": f"VACUUM 失败: {e}"}), 500

    @app.route("/api/db/backup", methods=["GET"])
    @auth_decorator
    def api_db_backup():
        db_name = request.args.get("db", "")
        fpath = _resolve_db_path(db_name)
        if not fpath:
            return jsonify({"error": "无效数据库"}), 404
        try:
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
            tmp_path = tmp.name
            tmp.close()
            src = sqlite3.connect(fpath, timeout=5.0)
            dst = sqlite3.connect(tmp_path)
            src.backup(dst)
            dst.close()
            src.close()
            base = os.path.basename(fpath)
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            return send_file(tmp_path, as_attachment=True, download_name=f"{os.path.splitext(base)[0]}_{ts}.db")
        except Exception as e:
            return jsonify({"error": f"备份失败: {e}"}), 500

    # ==========================================
    # G. QQ Zone (QZone) Management
    # ==========================================
    @app.route("/api/qzone/overview", methods=["GET"])
    @auth_decorator
    def api_qzone_overview():
        qz_dir = os.path.join(REPO_ROOT, "run", "qq_zone")
        cfg_path = os.path.join(qz_dir, "config.yaml")
        data_dir = os.path.join(qz_dir, "data")
        cookie_path = os.path.join(data_dir, "qzone_cookie.json")
        post_hist_path = os.path.join(data_dir, "qzone_post_history.json")
        reply_hist_path = os.path.join(data_dir, "qzone_replied_comments.json")
        task_hist_path = os.path.join(data_dir, "qzone_task_history.json")

        cfg_data = {}
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_data = _make_yaml().load(f) or {}
            except Exception:
                pass

        cookie_status: Dict[str, Any] = {"exists": False, "updated_at": None, "has_p_skey": False, "uin_hint": ""}
        if os.path.isfile(cookie_path):
            try:
                st = os.stat(cookie_path)
                with open(cookie_path, "r", encoding="utf-8") as f:
                    ck = json.load(f)
                cookie_status["exists"] = True
                cookie_status["updated_at"] = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(ck, dict):
                    cookie_status["has_p_skey"] = bool(ck.get("p_skey") or (ck.get("cookies") or {}).get("p_skey"))
                    raw_uin = str(ck.get("uin") or ck.get("qq") or "")
                    if raw_uin:
                        cookie_status["uin_hint"] = raw_uin[:3] + "****" + raw_uin[-2:] if len(raw_uin) > 5 else raw_uin
            except Exception:
                pass

        def _load_json_safe(p):
            if not os.path.isfile(p):
                return []
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return []

        posts = _load_json_safe(post_hist_path)
        replies = _load_json_safe(reply_hist_path)
        tasks = _load_json_safe(task_hist_path)

        return jsonify(
            {
                "config": cfg_data,
                "cookie": cookie_status,
                "posts": posts if isinstance(posts, list) else (list(posts.values()) if isinstance(posts, dict) else []),
                "replied_count": len(replies) if isinstance(replies, (list, dict)) else 0,
                "tasks": tasks if isinstance(tasks, list) else (list(tasks.values()) if isinstance(tasks, dict) else []),
            }
        )

    @app.route("/api/qzone/config", methods=["POST"])
    @auth_decorator
    def api_qzone_config():
        body = request.get_json(silent=True) or {}
        cfg_path = os.path.join(REPO_ROOT, "run", "qq_zone", "config.yaml")
        if not os.path.isfile(cfg_path):
            return jsonify({"error": "未找到 qq_zone/config.yaml"}), 404
        with yaml_save_lock:
            try:
                y = _make_yaml()
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cur = y.load(f) or {}

                def _deep_update(dst, src):
                    for k, v in src.items():
                        if isinstance(v, dict) and isinstance(dst.get(k), dict):
                            _deep_update(dst[k], v)
                        else:
                            dst[k] = v

                _deep_update(cur, body)
                with open(cfg_path, "w", encoding="utf-8") as f:
                    y.dump(cur, f)
                return jsonify({"message": "QQ 空间配置已保存"})
            except Exception as e:
                return jsonify({"error": f"保存失败: {e}"}), 500

    @app.route("/api/qzone/publish", methods=["POST"])
    @auth_decorator
    def api_qzone_publish():
        body = request.get_json(silent=True) or {}
        content = str(body.get("content") or "").strip()
        if not content:
            return jsonify({"error": "说说内容不能为空"}), 400
        cookie_path = os.path.join(REPO_ROOT, "run", "qq_zone", "data", "qzone_cookie.json")
        if not os.path.isfile(cookie_path):
            return jsonify({"error": "未检测到 qzone_cookie.json，请先完成 QQ 空间登录"}), 400
        try:
            with open(cookie_path, "r", encoding="utf-8") as f:
                ck = json.load(f)
            cookies_dict = ck.get("cookies") if isinstance(ck.get("cookies"), dict) else ck
            from run.qq_zone.service.QzoneApiFixed import QzoneAPI

            async def _do_pub():
                api = QzoneAPI(cookies_dict)
                return await api.publish_emotion(content)

            res = _run_on_bot_loop(app, _do_pub(), timeout=20.0) if _get_bot_loop(app.config.get("PRIMARY_BOT")) else asyncio.run(_do_pub())
            # 写入历史记录
            hist_path = os.path.join(REPO_ROOT, "run", "qq_zone", "data", "qzone_post_history.json")
            try:
                hist = []
                if os.path.isfile(hist_path):
                    with open(hist_path, "r", encoding="utf-8") as hf:
                        loaded = json.load(hf)
                        if isinstance(loaded, list):
                            hist = loaded
                hist.insert(0, {"time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "content": content, "source": "webui"})
                with open(hist_path, "w", encoding="utf-8") as hf:
                    json.dump(hist[:200], hf, ensure_ascii=False, indent=2)
            except Exception:
                pass
            return jsonify({"message": "说说已提交发布", "result": str(res)[:300]})
        except Exception as e:
            return jsonify({"error": f"发布说说失败: {e}"}), 500

    # ==========================================
    # H. Scheduled Tasks (Static YAML + Dynamic SQLite)
    # ==========================================
    @app.route("/api/schedules/list", methods=["GET"])
    @auth_decorator
    def api_schedules_list():
        static_tasks = []
        sched_yaml = os.path.join(REPO_ROOT, "run", "scheduled_tasks", "config.yaml")
        if os.path.isfile(sched_yaml):
            try:
                with open(sched_yaml, "r", encoding="utf-8") as f:
                    yd = _make_yaml().load(f) or {}
                st_map = yd.get("scheduledTasks") or {}
                for name, cfg in st_map.items():
                    if isinstance(cfg, dict):
                        raw_time = str(cfg.get("time", ""))
                        fmt_time = raw_time.replace("/", ":")
                        parts = fmt_time.split(":")
                        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                            fmt_time = f"{int(parts[0]):02d}:{int(parts[1]):02d}"
                        static_tasks.append(
                            {
                                "name": str(name),
                                "enable": bool(cfg.get("enable", False)),
                                "time": raw_time,
                                "display_time": fmt_time,
                                "text": str(cfg.get("text", "")),
                                "onlyTrustUser": bool(cfg.get("onlyTrustUser", False)),
                                "trustThreshold": cfg.get("trustThreshold"),
                            }
                        )
            except Exception:
                pass

        dynamic_tasks = []
        if os.path.isfile(DYNAMIC_SCHEDULES_DB):
            try:
                conn = sqlite3.connect(f"file:{DYNAMIC_SCHEDULES_DB}?mode=ro", uri=True, timeout=3.0)
                conn.row_factory = sqlite3.Row
                for r in conn.execute(
                    "SELECT * FROM dynamic_tasks ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, next_run_timestamp ASC"
                ).fetchall():
                    n_ts = float(r["next_run_timestamp"] or 0.0)
                    next_str = datetime.datetime.fromtimestamp(n_ts).strftime("%Y-%m-%d %H:%M:%S") if n_ts > 0 else "—"
                    dynamic_tasks.append(
                        {
                            "task_id": r["task_id"],
                            "creator_id": r["creator_id"],
                            "target_type": r["target_type"],
                            "target_id": r["target_id"],
                            "task_type": r["task_type"],
                            "recur_type": r["recur_type"],
                            "weekdays": r["weekdays"],
                            "time_str": r["time_str"],
                            "target_city": r["target_city"],
                            "action_type": r["action_type"],
                            "action_payload": r["action_payload"],
                            "description": r["description"],
                            "status": r["status"],
                            "next_run_timestamp": n_ts,
                            "next_run_str": next_str,
                            "created_at": r["created_at"],
                            "last_run_at": r["last_run_at"],
                        }
                    )
                conn.close()
            except Exception:
                pass

        counts = {
            "total": len(dynamic_tasks),
            "active": sum(1 for t in dynamic_tasks if t.get("status") == "active"),
            "paused": sum(1 for t in dynamic_tasks if t.get("status") != "active"),
            "recurring": sum(1 for t in dynamic_tasks if t.get("recur_type") and t.get("recur_type") != "once"),
            "once": sum(1 for t in dynamic_tasks if (t.get("recur_type") or "once") == "once"),
            "paused_once": sum(1 for t in dynamic_tasks if t.get("status") != "active" and (t.get("recur_type") or "once") == "once"),
            "group": sum(1 for t in dynamic_tasks if t.get("target_type") == "group"),
            "private": sum(1 for t in dynamic_tasks if t.get("target_type") != "group"),
        }
        return jsonify({"static_tasks": static_tasks, "dynamic_tasks": dynamic_tasks, "counts": counts})

    @app.route("/api/schedules/static/update", methods=["POST"])
    @auth_decorator
    def api_schedules_static_update():
        body = request.get_json(silent=True) or {}
        name = str(body.get("name") or "").strip()
        sched_yaml = os.path.join(REPO_ROOT, "run", "scheduled_tasks", "config.yaml")
        if not name or not os.path.isfile(sched_yaml):
            return jsonify({"error": "无效静态任务"}), 400
        with yaml_save_lock:
            try:
                y = _make_yaml()
                with open(sched_yaml, "r", encoding="utf-8") as f:
                    yd = y.load(f) or {}
                st_map = yd.get("scheduledTasks") or {}
                if name not in st_map or not isinstance(st_map[name], dict):
                    return jsonify({"error": "任务不存在"}), 404
                if "enable" in body:
                    st_map[name]["enable"] = bool(body["enable"])
                if "time" in body and str(body["time"]).strip():
                    st_map[name]["time"] = str(body["time"]).strip().replace(":", "/")
                if "text" in body:
                    st_map[name]["text"] = str(body["text"])
                with open(sched_yaml, "w", encoding="utf-8") as f:
                    y.dump(yd, f)
                return jsonify({"message": f"静态计划「{name}」已更新"})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

    @app.route("/api/schedules/dynamic/create", methods=["POST"])
    @auth_decorator
    def api_schedules_dynamic_create():
        body = request.get_json(silent=True) or {}
        desc = str(body.get("description") or "").strip()
        time_str = str(body.get("time_str") or "").strip()
        target_type = "group" if body.get("target_type") == "group" else "private"
        target_id = int(body.get("target_id") or 0)
        recur_type = str(body.get("recur_type") or "once")
        weekdays = str(body.get("weekdays") or "")
        prompt_text = str(body.get("prompt") or desc).strip()
        city = str(body.get("city") or "").strip()

        if not desc or not time_str or not target_id:
            return jsonify({"error": "描述、时间、目标 ID 均为必填项"}), 400
        try:
            from framework_common.schedule_service import get_scheduler

            bot1 = app.config.get("PRIMARY_BOT")
            cfg = app.config.get("WEBUI_CONFIG")
            master_id = int(((cfg.common_config.basic_config.get("master") or {}).get("id") if cfg else 0) or 0)

            async def _add():
                sched = get_scheduler(bot=bot1, config=cfg)
                return await sched.add_task(
                    creator_id=master_id,
                    target_type=target_type,
                    target_id=target_id,
                    task_type="reminder",
                    time_str=time_str,
                    recur_type=recur_type,
                    weekdays=weekdays,
                    city=city,
                    action_type="message",
                    action_payload={"prompt": prompt_text},
                    description=desc,
                )

            task = _run_on_bot_loop(app, _add(), timeout=10.0) if _get_bot_loop(bot1) else asyncio.run(_add())
            return jsonify({"message": "动态计划已创建", "task_id": getattr(task, "task_id", "")})
        except Exception as e:
            return jsonify({"error": f"创建动态任务失败: {e}"}), 500

    @app.route("/api/schedules/dynamic/toggle", methods=["POST"])
    @auth_decorator
    def api_schedules_dynamic_toggle():
        body = request.get_json(silent=True) or {}
        task_id = str(body.get("task_id") or "").strip()
        status = "active" if body.get("active") else "paused"
        if not task_id or not os.path.isfile(DYNAMIC_SCHEDULES_DB):
            return jsonify({"error": "任务不存在"}), 404
        conn = sqlite3.connect(DYNAMIC_SCHEDULES_DB, timeout=5.0)
        conn.execute("UPDATE dynamic_tasks SET status=? WHERE task_id=?", (status, task_id))
        conn.commit()
        conn.close()
        return jsonify({"message": f"任务状态已切换为 {status}"})

    @app.route("/api/schedules/dynamic/delete", methods=["POST"])
    @auth_decorator
    def api_schedules_dynamic_delete():
        body = request.get_json(silent=True) or {}
        task_id = str(body.get("task_id") or "").strip()
        if not task_id or not os.path.isfile(DYNAMIC_SCHEDULES_DB):
            return jsonify({"error": "任务不存在"}), 404
        conn = sqlite3.connect(DYNAMIC_SCHEDULES_DB, timeout=5.0)
        conn.execute("DELETE FROM dynamic_tasks WHERE task_id=?", (task_id,))
        conn.commit()
        conn.close()
        return jsonify({"message": "动态任务已删除"})

    @app.route("/api/schedules/dynamic/batch_toggle", methods=["POST"])
    @auth_decorator
    def api_schedules_dynamic_batch_toggle():
        body = request.get_json(silent=True) or {}
        task_ids = [str(x).strip() for x in (body.get("task_ids") or []) if str(x).strip()]
        status = "active" if body.get("active") else "paused"
        if not task_ids or not os.path.isfile(DYNAMIC_SCHEDULES_DB):
            return jsonify({"error": "未提供有效任务 ID"}), 400
        conn = sqlite3.connect(DYNAMIC_SCHEDULES_DB, timeout=5.0)
        placeholders = ",".join("?" for _ in task_ids)
        cur = conn.execute(f"UPDATE dynamic_tasks SET status=? WHERE task_id IN ({placeholders})", [status] + task_ids)
        affected = cur.rowcount
        conn.commit()
        conn.close()
        return jsonify({"message": f"已将 {affected} 项任务切换为 {'运行中' if status == 'active' else '已暂停'}", "affected": affected})

    @app.route("/api/schedules/dynamic/batch_delete", methods=["POST"])
    @auth_decorator
    def api_schedules_dynamic_batch_delete():
        body = request.get_json(silent=True) or {}
        preset = str(body.get("preset") or "").strip()
        task_ids = [str(x).strip() for x in (body.get("task_ids") or []) if str(x).strip()]
        if not os.path.isfile(DYNAMIC_SCHEDULES_DB):
            return jsonify({"error": "数据库不存在"}), 404
        conn = sqlite3.connect(DYNAMIC_SCHEDULES_DB, timeout=5.0)
        try:
            if preset == "paused_once":
                cur = conn.execute("DELETE FROM dynamic_tasks WHERE status != 'active' AND (recur_type = 'once' OR recur_type IS NULL OR recur_type = '')")
            elif preset == "all_paused":
                cur = conn.execute("DELETE FROM dynamic_tasks WHERE status != 'active'")
            elif task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                cur = conn.execute(f"DELETE FROM dynamic_tasks WHERE task_id IN ({placeholders})", task_ids)
            else:
                return jsonify({"error": "请指定 task_ids 或清理预设"}), 400
            deleted = cur.rowcount
            conn.commit()
            return jsonify({"message": f"已批量清理 {deleted} 项动态定时任务", "deleted": deleted})
        finally:
            conn.close()

    # ==========================================
    # I. WebQQ (Real QQ Groups / Friends + Cache + Cloud Pull + SSE)
    # ==========================================
    @app.route("/api/webqq/conversations", methods=["GET"])
    @auth_decorator
    def api_webqq_conversations():
        bot1 = app.config.get("PRIMARY_BOT")
        summaries = webqq_store.get_peer_summaries()
        groups_out = []
        friends_out = []
        err = ""

        if bot1 is not None:
            async def _fetch():
                gl = await bot1.get_group_list()
                fl = await bot1.get_friend_list()
                return gl, fl

            try:
                gl, fl = _run_on_bot_loop(app, _fetch(), timeout=10.0)
                raw_groups = gl.get("data") if isinstance(gl, dict) and isinstance(gl.get("data"), list) else []
                raw_friends = fl.get("data") if isinstance(fl, dict) and isinstance(fl.get("data"), list) else []
                for g in raw_groups:
                    gid = str(g.get("group_id") or g.get("id") or "")
                    if not gid:
                        continue
                    summ = summaries.get(("group", gid), {})
                    groups_out.append(
                        {
                            "peer_type": "group",
                            "peer_id": gid,
                            "name": str(g.get("group_name") or g.get("name") or f"群 {gid}"),
                            "member_count": int(g.get("member_count") or 0),
                            "max_member_count": int(g.get("max_member_count") or 0),
                            "avatar": f"https://p.qlogo.cn/gh/{gid}/{gid}/100",
                            "last_message": summ.get("last_message", ""),
                            "last_sender": summ.get("last_sender", ""),
                            "last_timestamp": summ.get("last_timestamp", 0),
                            "unread": summ.get("unread", 0),
                        }
                    )
                for fr in raw_friends:
                    uid = str(fr.get("user_id") or fr.get("uin") or "")
                    if not uid:
                        continue
                    summ = summaries.get(("private", uid), {})
                    friends_out.append(
                        {
                            "peer_type": "private",
                            "peer_id": uid,
                            "name": str(fr.get("remark") or fr.get("nickname") or uid),
                            "nickname": str(fr.get("nickname") or ""),
                            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                            "last_message": summ.get("last_message", ""),
                            "last_sender": summ.get("last_sender", ""),
                            "last_timestamp": summ.get("last_timestamp", 0),
                            "unread": summ.get("unread", 0),
                        }
                    )
            except Exception as e:
                err = str(e)

        # 若协议端暂未连上，仍展示本地缓存中已有的会话，保证缓存历史可随时查阅！
        known_keys = {("group", g["peer_id"]) for g in groups_out} | {("private", f["peer_id"]) for f in friends_out}
        for (ptype, pid), summ in summaries.items():
            if (ptype, pid) not in known_keys:
                target = groups_out if ptype == "group" else friends_out
                target.append(
                    {
                        "peer_type": ptype,
                        "peer_id": pid,
                        "name": f"群 {pid}" if ptype == "group" else f"QQ {pid}",
                        "member_count": 0,
                        "avatar": f"https://p.qlogo.cn/gh/{pid}/{pid}/100" if ptype == "group" else f"https://q1.qlogo.cn/g?b=qq&nk={pid}&s=100",
                        "last_message": summ.get("last_message", ""),
                        "last_sender": summ.get("last_sender", ""),
                        "last_timestamp": summ.get("last_timestamp", 0),
                        "unread": summ.get("unread", 0),
                        "cached_only": True,
                    }
                )

        groups_out.sort(key=lambda x: (-x["last_timestamp"], x["name"]))
        friends_out.sort(key=lambda x: (-x["last_timestamp"], x["name"]))
        return jsonify({"groups": groups_out, "friends": friends_out, "error": err})

    @app.route("/api/webqq/messages", methods=["GET"])
    @auth_decorator
    def api_webqq_messages():
        peer_type = "group" if request.args.get("type") == "group" else "private"
        peer_id = str(request.args.get("id") or "").strip()
        limit = int(request.args.get("limit", 60))
        before_raw = request.args.get("before_ts")
        before_ts = float(before_raw) if before_raw else None
        pull_remote = request.args.get("pull_remote") in ("1", "true", "yes")

        if not peer_id:
            return jsonify({"error": "缺少会话 id"}), 400

        remote_pulled = 0
        remote_err = ""
        bot1 = app.config.get("PRIMARY_BOT")
        if pull_remote and bot1 is not None:
            async def _pull():
                pid_int = int(peer_id) if peer_id.isdigit() else peer_id
                if _is_milky_bot(bot1):
                    scene = "group" if peer_type == "group" else "friend"
                    res = await bot1._call_api(
                        "get_history_messages",
                        {"message_scene": scene, "peer_id": pid_int, "limit": min(limit, 30)},
                    )
                    if isinstance(res, dict) and res.get("status") == "ok":
                        msgs = (res.get("data") or {}).get("messages") or []
                        out = []
                        for m in msgs:
                            segs = bot1.milky_to_onebot_segments(m.get("segments") or [])
                            if hasattr(bot1, "_resolve_media_segments"):
                                try:
                                    await bot1._resolve_media_segments(segs)
                                except Exception:
                                    pass
                            _, txt = _serialize_components_to_segments(segs)
                            sid = str(m.get("sender_id") or "")
                            sname = ""
                            if isinstance(m.get("group_member"), dict):
                                sname = m["group_member"].get("card") or m["group_member"].get("nickname") or sid
                            elif isinstance(m.get("friend"), dict):
                                sname = m["friend"].get("remark") or m["friend"].get("nickname") or sid
                            out.append(
                                (
                                    sid,
                                    sname or sid,
                                    segs,
                                    txt,
                                    str(m.get("message_seq") or ""),
                                    float(m.get("time") or time.time()),
                                    bool(getattr(bot1, "id", None) and str(bot1.id) == sid),
                                )
                            )
                        return out
                else:
                    if peer_type == "group":
                        res = await bot1._call_api("get_group_msg_history", {"group_id": pid_int, "count": min(limit, 30)})
                    else:
                        res = await bot1._call_api("get_friend_msg_history", {"user_id": pid_int, "count": min(limit, 30)})
                    msgs = (res.get("data") or {}).get("messages") if isinstance(res, dict) and isinstance(res.get("data"), dict) else []
                    out = []
                    for m in msgs or []:
                        segs, txt = _serialize_components_to_segments(m.get("message") or [])
                        sender = m.get("sender") or {}
                        sid = str(m.get("user_id") or sender.get("user_id") or "")
                        sname = str(sender.get("card") or sender.get("nickname") or sid)
                        out.append(
                            (
                                sid,
                                sname,
                                segs,
                                txt,
                                str(m.get("message_id") or ""),
                                float(m.get("time") or time.time()),
                                bool(getattr(bot1, "id", None) and str(bot1.id) == sid),
                            )
                        )
                    return out
                return []

            try:
                pulled = _run_on_bot_loop(app, _pull(), timeout=12.0)
                for sid, sname, segs, txt, mid, ts, is_self in pulled:
                    webqq_store.save_message(
                        peer_type=peer_type,
                        peer_id=peer_id,
                        sender_id=sid,
                        sender_name=sname,
                        segments=segs,
                        raw_text=txt,
                        is_self=is_self,
                        message_id=mid,
                        timestamp=ts,
                        emit_sse=False,
                    )
                    remote_pulled += 1
            except Exception as e:
                remote_err = str(e)

        msgs = webqq_store.get_messages(peer_type, peer_id, limit=limit, before_ts=before_ts)
        return jsonify({"messages": msgs, "remote_pulled": remote_pulled, "remote_error": remote_err})

    @app.route("/api/webqq/mark_read", methods=["POST"])
    @auth_decorator
    def api_webqq_mark_read():
        body = request.get_json(silent=True) or {}
        webqq_store.mark_read("group" if body.get("type") == "group" else "private", str(body.get("id") or ""))
        return jsonify({"ok": True})

    @app.route("/api/webqq/group_detail", methods=["GET"])
    @auth_decorator
    def api_webqq_group_detail():
        gid_str = str(request.args.get("group_id") or "").strip()
        if not gid_str:
            return jsonify({"error": "缺少 group_id"}), 400
        bot1 = app.config.get("PRIMARY_BOT")
        if bot1 is None:
            return jsonify({"members": [], "announcements": [], "error": "主 Bot 未连接"})

        async def _detail():
            gid = int(gid_str) if gid_str.isdigit() else gid_str
            members_res = await bot1.get_group_member_list(gid)
            ann = []
            if _is_milky_bot(bot1):
                try:
                    ares = await bot1._call_api("get_group_announcements", {"group_id": gid})
                    if isinstance(ares, dict) and ares.get("status") == "ok":
                        ann = (ares.get("data") or {}).get("announcements") or []
                except Exception:
                    pass
            return members_res, ann

        try:
            mres, ann = _run_on_bot_loop(app, _detail(), timeout=12.0)
            raw_members = mres.get("data") if isinstance(mres, dict) and isinstance(mres.get("data"), list) else []
            role_rank = {"owner": 0, "admin": 1, "member": 2}
            members = []
            for mb in raw_members:
                uid = str(mb.get("user_id") or mb.get("uin") or "")
                role = str(mb.get("role") or "member").lower()
                members.append(
                    {
                        "user_id": uid,
                        "nickname": str(mb.get("nickname") or uid),
                        "card": str(mb.get("card") or ""),
                        "role": role,
                        "title": str(mb.get("title") or ""),
                        "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=40",
                    }
                )
            members.sort(key=lambda m: (role_rank.get(m["role"], 9), (m["card"] or m["nickname"]).lower()))
            announcements = [
                {
                    "id": str(a.get("announcement_id") or i),
                    "content": str(a.get("content") or ""),
                    "time": a.get("time"),
                }
                for i, a in enumerate(ann)
                if isinstance(a, dict)
            ]
            return jsonify({"members": members, "announcements": announcements})
        except Exception as e:
            return jsonify({"members": [], "announcements": [], "error": str(e)})

    @app.route("/api/webqq/send", methods=["POST"])
    @auth_decorator
    def api_webqq_send():
        body = request.get_json(silent=True) or {}
        peer_type = "group" if body.get("type") == "group" else "private"
        peer_id = str(body.get("id") or "").strip()
        text = str(body.get("text") or "")
        reply_id = str(body.get("reply_id") or "").strip()
        at_list = body.get("at_list") or []
        image_path = str(body.get("image_path") or "").strip()
        mface_name = str(body.get("mface_name") or "").strip()

        if not peer_id:
            return jsonify({"error": "缺少目标会话 ID"}), 400
        bot1 = app.config.get("PRIMARY_BOT")
        if bot1 is None:
            return jsonify({"error": "主 Bot 未连接，无法发送 QQ 消息"}), 503

        from developTools.message.message_components import At, Image, Reply, Text

        components = []
        if reply_id:
            components.append(Reply(id=reply_id))
        if peer_type == "group" and isinstance(at_list, list):
            for uid in at_list:
                components.append(At(qq=str(uid)))
        if text:
            components.append(Text(text))
        if image_path:
            components.append(Image(file=image_path))
        if mface_name:
            mf_path = os.path.abspath(os.path.join(MFACE_DIR, os.path.basename(mface_name)))
            if os.path.isfile(mf_path):
                components.append(Image(file=mf_path))

        if not components:
            return jsonify({"error": "发送内容不能为空"}), 400

        async def _send():
            pid = int(peer_id) if peer_id.isdigit() else peer_id
            tok = _skip_auto_webqq_save.set(True)
            try:
                if peer_type == "group":
                    return await bot1.send_group_message(pid, components)
                return await bot1.send_friend_message(pid, components)
            finally:
                _skip_auto_webqq_save.reset(tok)

        try:
            res = _run_on_bot_loop(app, _send(), timeout=15.0)
            segs, txt = _serialize_components_to_segments(components)
            msg_id = ""
            if isinstance(res, dict):
                d = res.get("data") or {}
                msg_id = str(d.get("message_id") or d.get("message_seq") or "")
            saved = webqq_store.save_message(
                peer_type=peer_type,
                peer_id=peer_id,
                sender_id=str(getattr(bot1, "id", "") or "bot"),
                sender_name="Bot",
                sender_role="bot",
                segments=segs,
                raw_text=txt,
                is_self=True,
                message_id=msg_id,
            )
            return jsonify({"message": "发送成功", "data": saved, "raw": res})
        except Exception as e:
            return jsonify({"error": f"发送失败: {e}"}), 500

    @app.route("/api/webqq/recall", methods=["POST"])
    @auth_decorator
    def api_webqq_recall():
        body = request.get_json(silent=True) or {}
        peer_type = "group" if body.get("type") == "group" else "private"
        peer_id = str(body.get("id") or "").strip()
        message_id = str(body.get("message_id") or "").strip()
        if not peer_id or not message_id:
            return jsonify({"error": "缺少消息 ID"}), 400
        bot1 = app.config.get("PRIMARY_BOT")
        if bot1 is None:
            return jsonify({"error": "主 Bot 未连接"}), 503

        async def _recall():
            mid = int(message_id) if message_id.isdigit() else message_id
            pid = int(peer_id) if peer_id.isdigit() else peer_id
            if _is_milky_bot(bot1):
                return await bot1.recall(mid, group_id=pid if peer_type == "group" else None, user_id=pid if peer_type == "private" else None)
            return await bot1.recall(mid)

        try:
            res = _run_on_bot_loop(app, _recall(), timeout=10.0)
            webqq_store.mark_recalled(peer_type, peer_id, message_id)
            return jsonify({"message": "撤回指令已发送", "raw": res})
        except Exception as e:
            return jsonify({"error": f"撤回失败: {e}"}), 500

    @app.route("/api/webqq/stream", methods=["GET"])
    @auth_decorator
    def api_webqq_stream():
        q = webqq_store.subscribe()

        @stream_with_context
        def _gen():
            try:
                yield "event: ready\ndata: {\"ok\": true}\n\n"
                while True:
                    try:
                        ev = q.get(timeout=15.0)
                        yield f"event: {ev['event']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                webqq_store.unsubscribe(q)

        return Response(_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ==========================================
    # J. Batch Mface Workshop
    # ==========================================
    def _safe_mface_path(name: str) -> Optional[str]:
        base = os.path.basename(str(name or "").strip())
        if not base or base in (".", ".."):
            return None
        cand = os.path.abspath(os.path.join(MFACE_DIR, base))
        if os.path.commonpath([cand, os.path.abspath(MFACE_DIR)]) != os.path.abspath(MFACE_DIR):
            return None
        return cand

    def _normalize_mface_filename(raw_name: str, wrap_brackets: bool = True) -> str:
        base = os.path.basename(raw_name or "").strip()
        stem, ext = os.path.splitext(base)
        ext = ext.lower() if ext else ".gif"
        stem = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip() or f"emoji_{int(time.time())}"
        if wrap_brackets and not (stem.startswith("[") and stem.endswith("]")):
            stem = f"[{stem}]"
        return f"{stem}{ext}"

    @app.route("/api/mface/list", methods=["GET"])
    @auth_decorator
    def api_mface_list():
        os.makedirs(MFACE_DIR, exist_ok=True)
        items = []
        for fname in sorted(os.listdir(MFACE_DIR)):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in ALLOWED_MFACE_EXTS:
                continue
            fpath = os.path.join(MFACE_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            st = os.stat(fpath)
            stem = os.path.splitext(fname)[0]
            items.append(
                {
                    "filename": fname,
                    "label": stem.strip("[]"),
                    "ext": ext,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "url": f"/api/mface/file/{urllib.parse.quote(fname)}",
                }
            )
        return jsonify({"items": items, "total": len(items)})

    @app.route("/api/mface/file/<path:filename>", methods=["GET"])
    @auth_decorator
    def api_mface_file(filename):
        p = _safe_mface_path(filename)
        if not p or not os.path.isfile(p):
            return jsonify({"error": "表情不存在"}), 404
        return send_file(p)

    @app.route("/api/mface/batch_upload", methods=["POST"])
    @auth_decorator
    def api_mface_batch_upload():
        os.makedirs(MFACE_DIR, exist_ok=True)
        wrap_brackets = str(request.form.get("wrap_brackets", "true")).lower() in ("1", "true", "yes")
        dedupe = str(request.form.get("dedupe", "true")).lower() in ("1", "true", "yes")
        prefix = str(request.form.get("prefix", "")).strip()

        existing_md5: Set[str] = set()
        if dedupe:
            for fn in os.listdir(MFACE_DIR):
                fp = os.path.join(MFACE_DIR, fn)
                if os.path.isfile(fp) and os.path.splitext(fn)[1].lower() in ALLOWED_MFACE_EXTS:
                    try:
                        with open(fp, "rb") as rf:
                            existing_md5.add(hashlib.md5(rf.read()).hexdigest())
                    except Exception:
                        pass

        uploaded = request.files.getlist("files") or request.files.getlist("file")
        if not uploaded:
            return jsonify({"error": "未选择任何文件"}), 400

        added = []
        skipped_dup = []
        skipped_invalid = []

        def _save_bytes(raw_fname: str, raw_bytes: bytes):
            ext = os.path.splitext(raw_fname)[1].lower()
            if ext not in ALLOWED_MFACE_EXTS:
                skipped_invalid.append(raw_fname)
                return
            digest = hashlib.md5(raw_bytes).hexdigest()
            if dedupe and digest in existing_md5:
                skipped_dup.append(raw_fname)
                return
            stem, e = os.path.splitext(os.path.basename(raw_fname))
            if prefix:
                stem = f"{prefix}{stem}"
            final_name = _normalize_mface_filename(f"{stem}{e}", wrap_brackets=wrap_brackets)
            dest = _safe_mface_path(final_name)
            if not dest:
                skipped_invalid.append(raw_fname)
                return
            idx = 1
            while os.path.exists(dest):
                st2, e2 = os.path.splitext(final_name)
                cand_name = f"{st2.rstrip(']')}_{idx}]{e2}" if wrap_brackets else f"{st2}_{idx}{e2}"
                dest = _safe_mface_path(cand_name)
                final_name = cand_name
                idx += 1
            with open(dest, "wb") as wf:
                wf.write(raw_bytes)
            existing_md5.add(digest)
            added.append(final_name)

        for f in uploaded:
            fname = f.filename or ""
            raw = f.read()
            if fname.lower().endswith(".zip"):
                try:
                    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            inner_name = os.path.basename(info.filename)
                            if not inner_name or inner_name.startswith("."):
                                continue
                            _save_bytes(inner_name, zf.read(info))
                except Exception:
                    skipped_invalid.append(fname)
            else:
                _save_bytes(fname, raw)

        return jsonify(
            {
                "message": f"成功导入 {len(added)} 枚表情（去重跳过 {len(skipped_dup)}，无效跳过 {len(skipped_invalid)}）",
                "added": added,
                "skipped_dup": skipped_dup,
                "skipped_invalid": skipped_invalid,
            }
        )

    @app.route("/api/mface/rename", methods=["POST"])
    @auth_decorator
    def api_mface_rename():
        body = request.get_json(silent=True) or {}
        old_name = str(body.get("old_name") or "").strip()
        new_name = str(body.get("new_name") or "").strip()
        wrap = bool(body.get("wrap_brackets", True))
        old_p = _safe_mface_path(old_name)
        if not old_p or not os.path.isfile(old_p):
            return jsonify({"error": "原表情不存在"}), 404
        old_ext = os.path.splitext(old_p)[1].lower()
        if not os.path.splitext(new_name)[1]:
            new_name = new_name + old_ext
        norm_new = _normalize_mface_filename(new_name, wrap_brackets=wrap)
        new_p = _safe_mface_path(norm_new)
        if not new_p:
            return jsonify({"error": "新名称不合法"}), 400
        if os.path.exists(new_p) and os.path.abspath(new_p) != os.path.abspath(old_p):
            return jsonify({"error": "目标名称已存在"}), 409
        os.rename(old_p, new_p)
        return jsonify({"message": f"已重命名为 {norm_new}", "filename": norm_new})

    @app.route("/api/mface/batch_delete", methods=["POST"])
    @auth_decorator
    def api_mface_batch_delete():
        body = request.get_json(silent=True) or {}
        names = body.get("names") or []
        deleted = 0
        for n in names:
            p = _safe_mface_path(str(n))
            if p and os.path.isfile(p):
                os.remove(p)
                deleted += 1
        return jsonify({"message": f"已删除 {deleted} 枚表情", "deleted": deleted})

    # ==========================================
    # K. Isolated Testing Sandbox (Group / Private)
    # ==========================================
    @app.route("/api/sandbox/send", methods=["POST"])
    @auth_decorator
    def api_sandbox_send():
        body = request.get_json(silent=True) or {}
        mode = "private" if body.get("mode") == "private" else "group"
        text = str(body.get("text") or "").strip()
        user_id = int(body.get("user_id") or 10001)
        group_id = int(body.get("group_id") or 990001)
        nickname = str(body.get("nickname") or f"测试用户{user_id}")
        role = str(body.get("role") or "member")
        at_bot = bool(body.get("at_bot", mode == "group"))
        timeout_sec = max(3.0, min(float(body.get("timeout", 25.0)), 60.0))

        if not text:
            return jsonify({"error": "测试内容不能为空"}), 400

        bot1 = app.config.get("PRIMARY_BOT")
        if bot1 is None:
            return jsonify({"error": "主 Bot 未就绪，无法执行沙箱测试"}), 503

        from developTools.event.events import GroupMessageEvent, PrivateMessageEvent

        self_id = int(getattr(bot1, "id", 1000000) or 1000000)
        msg_segs: List[Dict[str, Any]] = []
        if mode == "group" and at_bot:
            msg_segs.append({"type": "at", "data": {"qq": str(self_id), "name": "Eridanus"}})
        msg_segs.append({"type": "text", "data": {"text": text}})

        now_s = int(time.time())
        msg_id = int(time.time() * 1000) % 2147483647
        session_id = uuid.uuid4().hex
        raw_event: Dict[str, Any] = {
            "post_type": "message",
            "message_type": mode,
            "sub_type": "normal" if mode == "group" else "friend",
            "self_id": self_id,
            "user_id": user_id,
            "message_id": msg_id,
            "time": now_s,
            "font": 14,
            "raw_message": text,
            "message": msg_segs,
            "sender": {"user_id": user_id, "nickname": nickname, "card": nickname, "role": role},
            "adapter_source": "sandbox",
        }
        if mode == "group":
            raw_event["group_id"] = group_id
            ev_obj = GroupMessageEvent(**raw_event)
        else:
            ev_obj = PrivateMessageEvent(**raw_event)

        ev_obj.adapter_source = "sandbox"
        ev_obj.from_secondary = True
        ev_obj._sandbox_session_id = session_id

        wait_ev = sandbox_collector.open_session(session_id)
        t0 = time.perf_counter()

        async def _emit():
            await bot1.event_bus.emit(ev_obj)

        try:
            loop = _get_bot_loop(bot1, app.config.get("WEBUI_BOT"))
            if loop is None:
                sandbox_collector.collect_and_close(session_id)
                return jsonify({"error": "Bot 事件循环未运行"}), 503
            fut = asyncio.run_coroutine_threadsafe(_emit(), loop)
            # 等待首包或 emit 结束
            got_first = wait_ev.wait(timeout=timeout_sec)
            if got_first:
                # 稍微多等 0.6s 收集分段连发回复
                time.sleep(0.6)
            else:
                try:
                    fut.result(timeout=0.5)
                except Exception:
                    pass
            replies = sandbox_collector.collect_and_close(session_id)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            return jsonify(
                {
                    "ok": True,
                    "latency_ms": latency_ms,
                    "event": raw_event,
                    "replies": replies,
                    "timed_out": len(replies) == 0,
                }
            )
        except Exception as e:
            sandbox_collector.collect_and_close(session_id)
            return jsonify({"error": f"沙箱注入失败: {e}"}), 500

    # ==========================================
    # L. Decoupled Backend Ops (Status / Hot-Reload / Restart / Git Update)
    # ==========================================
    @app.route("/api/ops/status", methods=["GET"])
    @auth_decorator
    def api_ops_status():
        git_info = {"branch": "", "commit": "", "subject": "", "date": ""}
        try:
            out = subprocess.check_output(
                ["git", "log", "-1", "--format=%h%n%s%n%ci"],
                cwd=REPO_ROOT,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).decode("utf-8", errors="replace").splitlines()
            if len(out) >= 3:
                git_info["commit"], git_info["subject"], git_info["date"] = out[0], out[1], out[2]
            br = subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=REPO_ROOT,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).decode("utf-8", errors="replace").strip()
            git_info["branch"] = br
        except Exception:
            pass

        pm_getter = app.config.get("PLUGIN_MANAGER_GETTER")
        plugins = []
        mem_report = {}
        if callable(pm_getter):
            pm = pm_getter()
            if pm:
                try:
                    plugins = list(pm.get_loaded_plugins())
                except Exception:
                    pass
                try:
                    mem_report = pm.get_memory_usage_report()
                except Exception:
                    pass

        with _update_state_lock:
            upd = dict(_update_state)

        return jsonify(
            {
                "git": git_info,
                "sources": list(repo_sources),
                "loaded_plugins": plugins,
                "memory_report": mem_report,
                "update_state": upd,
                "python_version": sys.version.split()[0],
                "pid": os.getpid(),
            }
        )

    @app.route("/api/ops/reload_plugins", methods=["POST"])
    @auth_decorator
    def api_ops_reload_plugins():
        reload_fn = app.config.get("RELOAD_PLUGINS_FN")
        if not callable(reload_fn):
            return jsonify({"error": "插件热重载钩子未就绪"}), 503
        try:
            _run_on_bot_loop(app, reload_fn(), timeout=45.0)
            return jsonify({"message": "全部插件已热重载完成（协议端保持在线）"})
        except Exception as e:
            return jsonify({"error": f"热重载失败: {e}"}), 500

    @app.route("/api/ops/restart", methods=["POST"])
    @auth_decorator
    def api_ops_restart():
        """仅重启后端进程，不执行 Git 拉取。"""
        def _delayed_restart():
            time.sleep(1.5)
            try:
                sys.path.insert(0, REPO_ROOT)
                from tool import restart_bot_process
                restart_bot_process()
            except Exception:
                os.execv(sys.executable, [sys.executable] + sys.argv)

        threading.Thread(target=_delayed_restart, daemon=True, name="WebUIPureRestart").start()
        return jsonify({"message": "已触发后端进程重启，约 3–8 秒后恢复连接"})

    @app.route("/api/ops/update", methods=["POST"])
    @auth_decorator
    def api_ops_update():
        body = request.get_json(silent=True) or {}
        source_idx = int(body.get("source_idx", 0))
        if source_idx < 0 or source_idx >= len(repo_sources):
            source_idx = 0
        source_url = repo_sources[source_idx] if repo_sources else ""
        auto_restart = bool(body.get("auto_restart", False))

        with _update_state_lock:
            if _update_state["running"]:
                return jsonify({"error": "已有更新任务正在执行中"}), 409
            _update_state.update(
                {
                    "running": True,
                    "status": "running",
                    "logs": [
                        f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 开始智能拉取更新（源 #{source_idx + 1} · {source_url}）..."
                    ],
                    "started_at": time.time(),
                    "finished_at": None,
                    "detail": "",
                }
            )

        def _worker():
            try:
                sys.path.insert(0, REPO_ROOT)
                from tool import execute_smart_update

                status_code, detail = execute_smart_update(source_idx=source_idx, non_interactive=True)
                ok = str(status_code).upper() in ("SUCCESS", "UP_TO_DATE", "TRUE")
                with _update_state_lock:
                    _update_state["logs"].append(
                        f"[{datetime.datetime.now().strftime('%H:%M:%S')}] [{status_code}] {detail}"
                    )
                    _update_state["running"] = False
                    _update_state["status"] = "success" if ok else "failed"
                    _update_state["finished_at"] = time.time()
                    _update_state["detail"] = str(detail)
                if str(status_code).upper() == "SUCCESS" and auto_restart:
                    time.sleep(2.0)
                    from tool import restart_bot_process
                    restart_bot_process()
            except Exception as e:
                with _update_state_lock:
                    _update_state["logs"].append(f"[ERROR] {e}")
                    _update_state["running"] = False
                    _update_state["status"] = "failed"
                    _update_state["finished_at"] = time.time()
                    _update_state["detail"] = str(e)

        threading.Thread(target=_worker, daemon=True, name="WebUISmartUpdate").start()
        return jsonify({"message": "已启动智能拉取更新（已自动保护 YAML 配置文件）"})

    @app.route("/api/ops/update/status", methods=["GET"])
    @auth_decorator
    def api_ops_update_status():
        with _update_state_lock:
            return jsonify(dict(_update_state))

    # ==========================================
    # M. Raw YAML Editor + Enhanced Cross-File Search (Keys + Comments + Values)
    # ==========================================
    @app.route("/api/yaml_raw/<path:filename>", methods=["GET"])
    @auth_decorator
    def api_yaml_raw_get(filename):
        if filename not in yaml_files_map:
            return jsonify({"error": "文件名错误"}), 404
        fpath = yaml_files_map[filename]
        if not os.path.isfile(fpath):
            return jsonify({"error": "文件不存在"}), 404
        with open(fpath, "r", encoding="utf-8") as f:
            raw = f.read()
        return jsonify({"filename": filename, "content": raw})

    @app.route("/api/yaml_raw/<path:filename>", methods=["POST"])
    @auth_decorator
    def api_yaml_raw_save(filename):
        if filename not in yaml_files_map:
            return jsonify({"error": "文件名错误"}), 404
        fpath = yaml_files_map[filename]
        body = request.get_json(silent=True) or {}
        content = body.get("content")
        if not isinstance(content, str):
            return jsonify({"error": "无效的 YAML 文本"}), 400
        # 严格校验 YAML 语法
        try:
            parsed = _make_yaml().load(content)
            if parsed is not None and not isinstance(parsed, dict):
                return jsonify({"error": "根节点必须是 YAML 映射对象 (dict)"}), 400
        except Exception as e:
            return jsonify({"error": f"YAML 语法校验失败: {e}"}), 400

        with yaml_save_lock:
            try:
                tmp = fpath + ".tmp"
                with open(tmp, "w", encoding="utf-8") as wf:
                    wf.write(content)
                os.replace(tmp, fpath)
                return jsonify({"message": "YAML 源码校验通过并已保存"})
            except Exception as e:
                return jsonify({"error": f"保存失败: {e}"}), 500

    @app.route("/api/search_yaml_full", methods=["POST"])
    @auth_decorator
    def api_search_yaml_full():
        body = request.get_json(silent=True) or {}
        kw = str(body.get("search") or "").strip().lower()
        if not kw:
            return jsonify({"results": []})
        results = []
        for fname, fpath in yaml_files_map.items():
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    ydata = _make_yaml().load(f)
                comments_map = extract_comments_fn(ydata) if ydata is not None else {}

                def _walk(node, path=""):
                    if isinstance(node, dict):
                        for k, v in node.items():
                            cpath = f"{path}.{k}" if path else str(k)
                            cmt = str(comments_map.get(cpath, ""))
                            matched_in = []
                            if kw in str(k).lower():
                                matched_in.append("key")
                            if cmt and kw in cmt.lower():
                                matched_in.append("comment")
                            if not isinstance(v, (dict, list)) and kw in str(v).lower():
                                # 防止把敏感 api_key 值直接命中回显，做掩码脱敏
                                matched_in.append("value")
                            if matched_in:
                                is_secret_key = any(s in str(k).lower() for s in ("key", "token", "secret", "password", "cookie"))
                                safe_val = "******" if (is_secret_key and not isinstance(v, (dict, list)) and str(v)) else v
                                results.append(
                                    {
                                        "file": fname,
                                        "path": cpath,
                                        "value": safe_val if not isinstance(safe_val, (dict, list)) else f"<{type(safe_val).__name__}>",
                                        "comment": cmt,
                                        "match_in": matched_in,
                                    }
                                )
                            if isinstance(v, dict):
                                _walk(v, cpath)

                _walk(ydata)
            except Exception:
                continue
        return jsonify({"results": results[:200]})

    # ==========================================
    # N. Complete Missing User Manager CRUD (addUser / delUser / batchModUser)
    # ==========================================
    @app.route("/api/usermgr/addUser", methods=["POST"])
    @auth_decorator
    def api_usermgr_add():
        body = request.get_json(silent=True) or {}
        uid = body.get("user_id")
        if not uid:
            return jsonify({"error": "user_id 不能为空"}), 400
        try:
            conn = sqlite3.connect(USER_MGMT_DB, timeout=5.0)
            conn.execute(
                """
                INSERT OR REPLACE INTO users
                (user_id, nickname, card, sex, age, city, permission, registration_date, ai_token_record, user_portrait)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(uid),
                    str(body.get("nickname") or ""),
                    str(body.get("card") or ""),
                    str(body.get("sex") or "0"),
                    int(body.get("age") or 0),
                    str(body.get("city") or ""),
                    int(body.get("permission") or 0),
                    datetime.datetime.now().strftime("%Y-%m-%d"),
                    int(body.get("ai_token_record") or 0),
                    str(body.get("user_portrait") or ""),
                ),
            )
            conn.commit()
            conn.close()
            return jsonify({"message": "用户已添加"})
        except Exception as e:
            return jsonify({"error": f"添加用户失败: {e}"}), 500

    @app.route("/api/usermgr/delUser", methods=["POST"])
    @auth_decorator
    def api_usermgr_del():
        body = request.get_json(silent=True)
        ids = body if isinstance(body, list) else (body.get("user_ids") if isinstance(body, dict) else [])
        if not ids:
            return jsonify({"error": "请选择要删除的用户"}), 400
        try:
            conn = sqlite3.connect(USER_MGMT_DB, timeout=5.0)
            ph = ", ".join(["?"] * len(ids))
            conn.execute(f"DELETE FROM users WHERE user_id IN ({ph})", [int(x) for x in ids])
            conn.commit()
            conn.close()
            return jsonify({"message": f"已删除 {len(ids)} 个用户"})
        except Exception as e:
            return jsonify({"error": f"删除失败: {e}"}), 500

    @app.route("/api/usermgr/batchModUser", methods=["POST"])
    @auth_decorator
    def api_usermgr_batch_mod():
        body = request.get_json(silent=True) or {}
        ids = body.get("user_ids") or []
        permission = body.get("permission")
        if not ids or permission is None:
            return jsonify({"error": "缺少用户列表或权限值"}), 400
        try:
            conn = sqlite3.connect(USER_MGMT_DB, timeout=5.0)
            ph = ", ".join(["?"] * len(ids))
            conn.execute(f"UPDATE users SET permission=? WHERE user_id IN ({ph})", [int(permission)] + [int(x) for x in ids])
            conn.commit()
            conn.close()
            return jsonify({"message": f"已批量更新 {len(ids)} 位用户的权限等级为 {permission}"})
        except Exception as e:
            return jsonify({"error": f"批量修改失败: {e}"}), 500

    # ==========================================
    # O. Repository Font Serving (LXGW WenKai — Zero Auth, Long Browser Cache)
    # ==========================================
    @app.route("/api/fonts/<path:filename>", methods=["GET"])
    def api_repo_font(filename):
        base = os.path.basename(str(filename or "").strip())
        if base not in ALLOWED_REPO_FONTS:
            return jsonify({"error": "Font not found"}), 404
        fpath = os.path.join(REPO_FONT_DIR, base)
        if not os.path.isfile(fpath):
            return jsonify({"error": "Font file missing"}), 404
        resp = send_file(fpath, mimetype="font/ttf")
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    # ==========================================
    # P. Core Reply User Profile ("我的信息": Slots + Impression + RAG Facts)
    # ==========================================
    def _read_core_profile_flags() -> Dict[str, bool]:
        flags = {"core_enabled": True, "enable_memory_slots": True, "enable_impression": True, "enable_rag": True}
        try:
            core_path = os.path.join(REPO_ROOT, "run", "core_reply", "config.yaml")
            if os.path.isfile(core_path):
                with open(core_path, "r", encoding="utf-8") as f:
                    cc = _make_yaml().load(f) or {}
                flags["core_enabled"] = bool(cc.get("enable", True))
                ctx = cc.get("context") or {}
                flags["enable_memory_slots"] = bool(ctx.get("enable_memory_slots", True))
                flags["enable_impression"] = bool(ctx.get("enable_impression", True))
            rag_path = os.path.join(REPO_ROOT, "run", "core_reply", "rag.yaml")
            if os.path.isfile(rag_path):
                with open(rag_path, "r", encoding="utf-8") as f:
                    rc = _make_yaml().load(f) or {}
                flags["enable_rag"] = bool((rc.get("rag") or rc).get("enable", True))
        except Exception:
            pass
        return flags

    @app.route("/api/usermgr/core_list", methods=["GET"])
    @auth_decorator
    def api_usermgr_core_list():
        current = max(1, int(request.args.get("current", 1)))
        page_size = max(1, min(int(request.args.get("pageSize", 20)), 100))
        q = str(request.args.get("q") or request.args.get("user_id") or "").strip().lower()
        sort_by = str(request.args.get("sortBy") or "permission")
        sort_order = "asc" if str(request.args.get("sortOrder") or "desc").lower() == "asc" else "desc"

        users_map: Dict[str, Dict[str, Any]] = {}
        # 1. 基础档案（user_management.db）
        if os.path.isfile(USER_MGMT_DB):
            try:
                conn = sqlite3.connect(f"file:{USER_MGMT_DB}?mode=ro", uri=True, timeout=3.0)
                conn.row_factory = sqlite3.Row
                for r in conn.execute("SELECT * FROM users").fetchall():
                    uid = str(r["user_id"])
                    signed_raw = r["signed_days"] or "[]"
                    try:
                        s_arr = json.loads(signed_raw) if isinstance(signed_raw, str) else []
                        signed_cnt = len(s_arr) if isinstance(s_arr, list) else 0
                    except Exception:
                        signed_cnt = 0
                    users_map[uid] = {
                        "user_id": int(r["user_id"]),
                        "nickname": str(r["nickname"] or ""),
                        "card": str(r["card"] or ""),
                        "sex": str(r["sex"] or "0"),
                        "age": int(r["age"] or 0),
                        "city": str(r["city"] or ""),
                        "permission": int(r["permission"] or 0),
                        "signed_days_count": signed_cnt,
                        "registration_date": str(r["registration_date"] or ""),
                        "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                        "slots_count": 0,
                        "has_impression": False,
                        "impression_preview": "",
                        "rag_facts_count": 0,
                        "token_total": 0,
                        "token_prompt": 0,
                        "token_completion": 0,
                        "token_api": 0,
                        "token_estimated": 0,
                        "token_calls": 0,
                        "legacy_token_record": int(r["ai_token_record"] or 0),
                        "in_user_db": True,
                    }
                conn.close()
            except Exception:
                pass

        # 2. Slots 记忆槽位 + Impression 用户印象（impression_store.db）
        if os.path.isfile(IMPRESSION_DB):
            try:
                conn = sqlite3.connect(f"file:{IMPRESSION_DB}?mode=ro", uri=True, timeout=3.0)
                for owner_id, cnt in conn.execute(
                    "SELECT owner_id, COUNT(*) FROM memory_slots WHERE owner_type='user' AND TRIM(content) != '' GROUP BY owner_id"
                ).fetchall():
                    uid = str(owner_id)
                    if not uid.isdigit():
                        continue
                    if uid not in users_map:
                        users_map[uid] = {
                            "user_id": int(uid),
                            "nickname": f"用户{uid}",
                            "card": "",
                            "sex": "0",
                            "age": 0,
                            "city": "",
                            "permission": 0,
                            "signed_days_count": 0,
                            "registration_date": "",
                            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                            "slots_count": 0,
                            "has_impression": False,
                            "impression_preview": "",
                            "rag_facts_count": 0,
                            "in_user_db": False,
                        }
                    users_map[uid]["slots_count"] = int(cnt or 0)

                for k, v in conn.execute("SELECT key, value FROM kv_store WHERE key LIKE 'imp:%' AND key NOT LIKE 'imp:group:%'").fetchall():
                    uid = str(k)[4:].strip()
                    val = str(v or "").strip()
                    if not uid.isdigit() or not val:
                        continue
                    if uid not in users_map:
                        users_map[uid] = {
                            "user_id": int(uid),
                            "nickname": f"用户{uid}",
                            "card": "",
                            "sex": "0",
                            "age": 0,
                            "city": "",
                            "permission": 0,
                            "signed_days_count": 0,
                            "registration_date": "",
                            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                            "slots_count": 0,
                            "has_impression": False,
                            "impression_preview": "",
                            "rag_facts_count": 0,
                            "in_user_db": False,
                        }
                    users_map[uid]["has_impression"] = True
                    users_map[uid]["impression_preview"] = val[:80]
                conn.close()
            except Exception:
                pass

        # 3. RAG 活跃用户事实计数（mai_rag_memory.db）
        if os.path.isfile(RAG_MEMORY_DB):
            try:
                conn = sqlite3.connect(f"file:{RAG_MEMORY_DB}?mode=ro", uri=True, timeout=3.0)
                for tid, cnt in conn.execute(
                    "SELECT target_id, COUNT(*) FROM memories WHERE fact_type='fact' AND ended IS NULL AND target_id IS NOT NULL AND TRIM(target_id) != '' GROUP BY target_id"
                ).fetchall():
                    uid = str(tid).strip()
                    if not uid.isdigit():
                        continue
                    if uid not in users_map:
                        users_map[uid] = {
                            "user_id": int(uid),
                            "nickname": f"用户{uid}",
                            "card": "",
                            "sex": "0",
                            "age": 0,
                            "city": "",
                            "permission": 0,
                            "signed_days_count": 0,
                            "registration_date": "",
                            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                            "slots_count": 0,
                            "has_impression": False,
                            "impression_preview": "",
                            "rag_facts_count": 0,
                            "in_user_db": False,
                        }
                    users_map[uid]["rag_facts_count"] = int(cnt or 0)
                conn.close()
            except Exception:
                pass

        # 4. 新版独立 Token 消耗账本（token_usage.db，与 ai_llm 解耦）
        try:
            from framework_common.database_util.token_usage import get_user_token_map
            tok_map = get_user_token_map()
            for uid, td in tok_map.items():
                if not uid.isdigit():
                    continue
                if uid not in users_map:
                    users_map[uid] = {
                        "user_id": int(uid),
                        "nickname": f"用户{uid}",
                        "card": "",
                        "sex": "0",
                        "age": 0,
                        "city": "",
                        "permission": 0,
                        "signed_days_count": 0,
                        "registration_date": "",
                        "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
                        "slots_count": 0,
                        "has_impression": False,
                        "impression_preview": "",
                        "rag_facts_count": 0,
                        "token_total": 0,
                        "token_prompt": 0,
                        "token_completion": 0,
                        "token_api": 0,
                        "token_estimated": 0,
                        "token_calls": 0,
                        "legacy_token_record": 0,
                        "in_user_db": False,
                    }
                users_map[uid]["token_total"] = int(td.get("total_tokens", 0))
                users_map[uid]["token_prompt"] = int(td.get("prompt_tokens", 0))
                users_map[uid]["token_completion"] = int(td.get("completion_tokens", 0))
                users_map[uid]["token_api"] = int(td.get("api_tokens", 0))
                users_map[uid]["token_estimated"] = int(td.get("estimated_tokens", 0))
                users_map[uid]["token_calls"] = int(td.get("call_count", 0))
        except Exception:
            pass

        for u in users_map.values():
            u.setdefault("token_total", 0)
            u.setdefault("token_prompt", 0)
            u.setdefault("token_completion", 0)
            u.setdefault("token_api", 0)
            u.setdefault("token_estimated", 0)
            u.setdefault("token_calls", 0)
            u.setdefault("legacy_token_record", 0)

        items = list(users_map.values())
        if q:
            items = [
                u for u in items
                if q in str(u["user_id"])
                or q in u["nickname"].lower()
                or q in u["card"].lower()
                or q in u["city"].lower()
                or q in u["impression_preview"].lower()
            ]

        key_map = {
            "permission": lambda u: (u["permission"], u["token_total"], u["slots_count"] + u["rag_facts_count"]),
            "tokens": lambda u: (u["token_total"], u["legacy_token_record"], u["permission"]),
            "signed_days": lambda u: (u["signed_days_count"], u["permission"]),
            "slots_count": lambda u: (u["slots_count"], 1 if u["has_impression"] else 0, u["rag_facts_count"]),
            "rag_facts_count": lambda u: (u["rag_facts_count"], u["slots_count"]),
            "user_id": lambda u: u["user_id"],
        }
        sort_fn = key_map.get(sort_by, key_map["permission"])
        items.sort(key=sort_fn, reverse=(sort_order == "desc"))

        total = len(items)
        start = (current - 1) * page_size
        page_items = items[start:start + page_size]

        return jsonify({
            "data": page_items,
            "total": total,
            "current": current,
            "pageSize": page_size,
            "core_flags": _read_core_profile_flags(),
            "stats": {
                "total_users": total,
                "with_slots": sum(1 for u in users_map.values() if u["slots_count"] > 0),
                "with_impression": sum(1 for u in users_map.values() if u["has_impression"]),
                "with_rag": sum(1 for u in users_map.values() if u["rag_facts_count"] > 0),
                "with_tokens": sum(1 for u in users_map.values() if u["token_total"] > 0),
                "total_core_tokens": sum(u["token_total"] for u in users_map.values()),
            },
        })

    @app.route("/api/usermgr/profile_detail", methods=["GET"])
    @auth_decorator
    def api_usermgr_profile_detail():
        uid_str = str(request.args.get("user_id") or "").strip()
        if not uid_str.isdigit():
            return jsonify({"error": "无效的 user_id"}), 400
        uid_int = int(uid_str)

        basic: Dict[str, Any] = {
            "user_id": uid_int,
            "nickname": f"用户{uid_str}",
            "card": "",
            "sex": "0",
            "age": 0,
            "city": "",
            "permission": 0,
            "signed_days_count": 0,
            "registration_date": "",
            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid_str}&s=100",
            "legacy_portrait": "",
            "legacy_portrait_time": "",
            "legacy_token_record": 0,
            "in_user_db": False,
        }
        if os.path.isfile(USER_MGMT_DB):
            try:
                conn = sqlite3.connect(f"file:{USER_MGMT_DB}?mode=ro", uri=True, timeout=3.0)
                conn.row_factory = sqlite3.Row
                r = conn.execute("SELECT * FROM users WHERE user_id=?", (uid_int,)).fetchone()
                if r:
                    try:
                        s_arr = json.loads(r["signed_days"] or "[]")
                        s_cnt = len(s_arr) if isinstance(s_arr, list) else 0
                    except Exception:
                        s_cnt = 0
                    basic.update({
                        "nickname": str(r["nickname"] or ""),
                        "card": str(r["card"] or ""),
                        "sex": str(r["sex"] or "0"),
                        "age": int(r["age"] or 0),
                        "city": str(r["city"] or ""),
                        "permission": int(r["permission"] or 0),
                        "signed_days_count": s_cnt,
                        "registration_date": str(r["registration_date"] or ""),
                        "legacy_portrait": str(r["user_portrait"] or ""),
                        "legacy_portrait_time": str(r["portrait_update_time"] or ""),
                        "legacy_token_record": int(r["ai_token_record"] or 0),
                        "in_user_db": True,
                    })
                conn.close()
            except Exception:
                pass

        slots: List[Dict[str, Any]] = []
        impression = {"content": "", "updated_at": 0}
        if os.path.isfile(IMPRESSION_DB):
            try:
                conn = sqlite3.connect(f"file:{IMPRESSION_DB}?mode=ro", uri=True, timeout=3.0)
                conn.row_factory = sqlite3.Row
                for r in conn.execute(
                    "SELECT slot_id, category, content, updated_at FROM memory_slots WHERE owner_type='user' AND owner_id=? ORDER BY slot_id ASC",
                    (uid_str,),
                ).fetchall():
                    if str(r["content"] or "").strip():
                        slots.append({
                            "slot_id": int(r["slot_id"]),
                            "category": str(r["category"] or ""),
                            "content": str(r["content"] or ""),
                            "updated_at": int(r["updated_at"] or 0),
                        })
                ir = conn.execute("SELECT value, updated_at FROM kv_store WHERE key=?", (f"imp:{uid_str}",)).fetchone()
                if ir:
                    impression = {"content": str(ir["value"] or ""), "updated_at": int(ir["updated_at"] or 0)}
                conn.close()
            except Exception:
                pass

        rag_facts: List[Dict[str, Any]] = []
        if os.path.isfile(RAG_MEMORY_DB):
            try:
                conn = sqlite3.connect(f"file:{RAG_MEMORY_DB}?mode=ro", uri=True, timeout=3.0)
                conn.row_factory = sqlite3.Row
                seen_texts: Set[str] = set()
                for r in conn.execute(
                    """
                    SELECT id, scope, category, text, created, target_name
                    FROM memories
                    WHERE fact_type='fact' AND ended IS NULL AND (target_id=? OR user_id=?)
                    ORDER BY created DESC LIMIT 200
                    """,
                    (uid_str, uid_str),
                ).fetchall():
                    txt = str(r["text"] or "").strip()
                    if not txt or txt in seen_texts:
                        continue
                    seen_texts.add(txt)
                    rag_facts.append({
                        "id": int(r["id"]),
                        "scope": str(r["scope"] or ""),
                        "category": str(r["category"] or ""),
                        "text": txt,
                        "created": float(r["created"] or 0.0),
                        "target_name": str(r["target_name"] or ""),
                    })
                conn.close()
            except Exception:
                pass

        token_detail: Dict[str, Any] = {
            "user_id": uid_str,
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
        try:
            from framework_common.database_util.token_usage import get_user_token_detail
            token_detail = get_user_token_detail(uid_str)
        except Exception:
            pass

        return jsonify({
            "basic": basic,
            "core_flags": _read_core_profile_flags(),
            "slots": slots,
            "impression": impression,
            "rag_facts": rag_facts,
            "token_usage": token_detail,
        })

    @app.route("/api/usermgr/impression/save", methods=["POST"])
    @auth_decorator
    def api_usermgr_impression_save():
        body = request.get_json(silent=True) or {}
        uid = str(body.get("user_id") or "").strip()
        content = str(body.get("content") or "").strip()
        if not uid.isdigit():
            return jsonify({"error": "无效的 user_id"}), 400
        try:
            conn = sqlite3.connect(IMPRESSION_DB, timeout=5.0)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kv_store (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL)"
            )
            key = f"imp:{uid}"
            if content:
                conn.execute(
                    "INSERT INTO kv_store(key, value, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, content, int(time.time())),
                )
            else:
                conn.execute("DELETE FROM kv_store WHERE key=?", (key,))
            conn.commit()
            conn.close()
            return jsonify({"message": "用户印象已保存" if content else "用户印象已清空"})
        except Exception as e:
            return jsonify({"error": f"保存印象失败: {e}"}), 500

    @app.route("/api/usermgr/slot/save", methods=["POST"])
    @auth_decorator
    def api_usermgr_slot_save():
        body = request.get_json(silent=True) or {}
        uid = str(body.get("user_id") or "").strip()
        slot_id = body.get("slot_id")
        category = str(body.get("category") or "").strip()
        content = str(body.get("content") or "").strip()
        if not uid.isdigit() or slot_id is None:
            return jsonify({"error": "参数不完整"}), 400
        try:
            conn = sqlite3.connect(IMPRESSION_DB, timeout=5.0)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_slots (
                    owner_type TEXT NOT NULL, owner_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
                    category TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (owner_type, owner_id, slot_id)
                )
                """
            )
            if content:
                conn.execute(
                    """
                    INSERT INTO memory_slots(owner_type, owner_id, slot_id, category, content, updated_at)
                    VALUES('user', ?, ?, ?, ?, ?)
                    ON CONFLICT(owner_type, owner_id, slot_id)
                    DO UPDATE SET category=excluded.category, content=excluded.content, updated_at=excluded.updated_at
                    """,
                    (uid, int(slot_id), category, content, int(time.time())),
                )
            else:
                conn.execute("DELETE FROM memory_slots WHERE owner_type='user' AND owner_id=? AND slot_id=?", (uid, int(slot_id)))
            conn.commit()
            conn.close()
            return jsonify({"message": f"记忆槽位 #{slot_id} 已更新"})
        except Exception as e:
            return jsonify({"error": f"保存槽位失败: {e}"}), 500

    @app.route("/api/usermgr/slot/delete", methods=["POST"])
    @auth_decorator
    def api_usermgr_slot_delete():
        body = request.get_json(silent=True) or {}
        uid = str(body.get("user_id") or "").strip()
        slot_id = body.get("slot_id")
        if not uid.isdigit() or slot_id is None:
            return jsonify({"error": "参数不完整"}), 400
        try:
            conn = sqlite3.connect(IMPRESSION_DB, timeout=5.0)
            conn.execute("DELETE FROM memory_slots WHERE owner_type='user' AND owner_id=? AND slot_id=?", (uid, int(slot_id)))
            conn.commit()
            conn.close()
            return jsonify({"message": f"记忆槽位 #{slot_id} 已删除"})
        except Exception as e:
            return jsonify({"error": f"删除槽位失败: {e}"}), 500

    @app.route("/api/usermgr/rag_fact/delete", methods=["POST"])
    @auth_decorator
    def api_usermgr_rag_fact_delete():
        body = request.get_json(silent=True) or {}
        fact_id = body.get("id")
        if fact_id is None:
            return jsonify({"error": "缺少记忆条目 ID"}), 400
        try:
            conn = sqlite3.connect(RAG_MEMORY_DB, timeout=5.0)
            conn.execute("UPDATE memories SET ended=? WHERE id=?", (time.time(), int(fact_id)))
            conn.commit()
            conn.close()
            return jsonify({"message": "该条 RAG 记忆事实已移除"})
        except Exception as e:
            return jsonify({"error": f"移除失败: {e}"}), 500

    # ==========================================================================
    # 13. Interactive CLI Workbench API (Codex app-server / Claude stream-json)
    # ==========================================================================

    def _get_cli_rt():
        from run.cli_bridge.runtime import get_cli_runtime
        return get_cli_runtime()

    @app.route("/api/cli/status", methods=["GET"])
    @auth_decorator
    def api_cli_status():
        try:
            rt = _get_cli_rt()
            return jsonify(rt.probe_backends())
        except Exception as e:
            return jsonify({"error": f"获取 CLI 状态失败: {e}"}), 500

    @app.route("/api/cli/default-model", methods=["POST"])
    @auth_decorator
    def api_cli_set_default_model():
        body = request.get_json(silent=True) or {}
        provider = str(body.get("provider") or "codex").strip().lower()
        if provider not in ("codex", "claude"):
            return jsonify({"error": "provider 仅支持 codex 或 claude"}), 400
        model = str(body.get("model") or "").strip()
        clear_overrides = bool(body.get("clear_session_overrides", True))
        try:
            rt = _get_cli_rt()
            saved, cleared = rt.set_global_default_model(
                provider,  # type: ignore[arg-type]
                model,
                clear_session_overrides=clear_overrides,
            )
            return jsonify({
                "provider": provider,
                "model": saved,
                "cleared_overrides": cleared,
                "message": f"已全局切换 {provider} 默认模型为 {saved or '跟随 CLI 默认'}",
            })
        except Exception as e:
            return jsonify({"error": f"设置全局默认模型失败: {e}"}), 500

    @app.route("/api/cli/sessions", methods=["GET"])
    @auth_decorator
    def api_cli_sessions_list():
        provider = (request.args.get("provider") or "").strip().lower() or None
        limit = int(request.args.get("limit", 80) or 80)
        try:
            rt = _get_cli_rt()
            sessions = rt.list_sessions_summary(provider=provider, limit=limit)
            pending = [p.to_public_dict() for p in rt.get_pending_interactions()]
            return jsonify({"sessions": sessions, "pending_interactions": pending})
        except Exception as e:
            return jsonify({"error": f"读取 CLI 会话失败: {e}"}), 500

    @app.route("/api/cli/sessions", methods=["POST"])
    @auth_decorator
    def api_cli_sessions_create():
        body = request.get_json(silent=True) or {}
        provider = str(body.get("provider") or "codex").strip().lower()
        if provider not in ("codex", "claude"):
            return jsonify({"error": "provider 仅支持 codex 或 claude"}), 400
        cwd = str(body.get("cwd") or "").strip() or None
        if cwd and not os.path.isdir(os.path.expanduser(cwd)):
            return jsonify({"error": f"工作目录不存在: {cwd}"}), 400
        mode = str(body.get("mode") or "").strip() or None
        model = str(body.get("model") or "").strip()
        reasoning_effort = body.get("reasoning_effort") if "reasoning_effort" in body else None
        if reasoning_effort is not None:
            from run.cli_bridge.models import parse_effort_input
            eff_val, eff_ok, eff_err = parse_effort_input(str(reasoning_effort), provider=provider)
            if not eff_ok:
                return jsonify({"error": eff_err}), 400
            reasoning_effort = eff_val
        title = str(body.get("title") or "").strip()
        try:
            rt = _get_cli_rt()
            rec = rt.create_session(
                provider=provider,  # type: ignore[arg-type]
                cwd=cwd,
                mode=mode,
                model=model,
                reasoning_effort=reasoning_effort,
                title=title,
                source="webui",
            )
            return jsonify({"session": rec.to_dict()})
        except Exception as e:
            return jsonify({"error": f"创建 CLI 会话失败: {e}"}), 500

    @app.route("/api/cli/sessions/<session_id>", methods=["PATCH"])
    @auth_decorator
    def api_cli_sessions_update(session_id: str):
        body = request.get_json(silent=True) or {}
        try:
            rt = _get_cli_rt()
            updated, msg = rt.update_session_settings(
                session_id=session_id,
                cwd=body.get("cwd") if "cwd" in body else None,
                mode=body.get("mode") if "mode" in body else None,
                model=body.get("model") if "model" in body else None,
                reasoning_effort=body.get("reasoning_effort") if "reasoning_effort" in body else None,
                title=body.get("title") if "title" in body else None,
            )
            if not updated:
                return jsonify({"error": msg}), 400
            return jsonify({"session": updated.to_dict(), "message": msg})
        except Exception as e:
            return jsonify({"error": f"更新会话配置失败: {e}"}), 500

    @app.route("/api/cli/sessions/<session_id>", methods=["DELETE"])
    @auth_decorator
    def api_cli_sessions_delete(session_id: str):
        try:
            rt = _get_cli_rt()
            if rt.is_running(session_id):
                rt.interrupt_session(session_id)
            deleted = rt.store.delete_session(session_id)
            if not deleted:
                return jsonify({"error": "会话不存在"}), 404
            return jsonify({"message": "会话已删除", "session_id": session_id})
        except Exception as e:
            return jsonify({"error": f"删除会话失败: {e}"}), 500

    @app.route("/api/cli/sessions/<session_id>/detail", methods=["GET"])
    @auth_decorator
    def api_cli_session_detail(session_id: str):
        try:
            rt = _get_cli_rt()
            detail = rt.get_session_detail(session_id)
            if not detail:
                return jsonify({"error": "会话不存在"}), 404
            return jsonify(detail)
        except Exception as e:
            return jsonify({"error": f"获取会话详情失败: {e}"}), 500

    @app.route("/api/cli/sessions/<session_id>/send", methods=["POST"])
    @auth_decorator
    def api_cli_session_send(session_id: str):
        image_paths: List[str] = []
        if request.content_type and "multipart/form-data" in request.content_type:
            prompt = str(request.form.get("prompt") or "").strip()
            upload_dir = os.path.join(DATA_DIR, "pictures", "cache", "cli_uploads")
            os.makedirs(upload_dir, exist_ok=True)
            for f in request.files.getlist("images"):
                if not f or not f.filename:
                    continue
                ext = os.path.splitext(f.filename)[1].lower()
                if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
                    continue
                target = os.path.join(upload_dir, f"{uuid.uuid4().hex}{ext}")
                f.save(target)
                image_paths.append(os.path.abspath(target))
        else:
            body = request.get_json(silent=True) or {}
            prompt = str(body.get("prompt") or "").strip()
            raw_imgs = body.get("image_paths") or []
            if isinstance(raw_imgs, list):
                for p in raw_imgs:
                    if isinstance(p, str) and os.path.isfile(p):
                        image_paths.append(os.path.abspath(p))

        if not prompt and not image_paths:
            return jsonify({"error": "请输入指令内容或附带图片"}), 400
        try:
            rt = _get_cli_rt()
            action, _, notice = rt.submit_turn(
                session_id=session_id,
                prompt=prompt,
                image_paths=image_paths,
                allow_steer_if_running=True,
            )
            if action == "error":
                return jsonify({"error": notice}), 400
            return jsonify({
                "action": action,
                "message": notice,
                "session_id": session_id,
            }), 202
        except Exception as e:
            return jsonify({"error": f"发送 CLI 指令失败: {e}"}), 500

    @app.route("/api/cli/sessions/<session_id>/interrupt", methods=["POST"])
    @auth_decorator
    def api_cli_session_interrupt(session_id: str):
        try:
            rt = _get_cli_rt()
            ok, msg = rt.interrupt_session(session_id)
            return jsonify({"ok": ok, "message": msg})
        except Exception as e:
            return jsonify({"error": f"中止任务失败: {e}"}), 500

    @app.route("/api/cli/interactions/<request_id>/respond", methods=["POST"])
    @auth_decorator
    def api_cli_interaction_respond(request_id: str):
        body = request.get_json(silent=True) or {}
        try:
            rt = _get_cli_rt()
            ok, msg = rt.resolve_interaction(
                request_id=request_id,
                decision=body.get("decision"),
                answers=body.get("answers"),
                free_text=body.get("free_text"),
                resolved_by="webui",
            )
            if not ok:
                return jsonify({"error": msg}), 400
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": f"提交交互结果失败: {e}"}), 500

    @app.route("/api/cli/stream", methods=["GET"])
    @auth_decorator
    def api_cli_stream():
        session_id = (request.args.get("session_id") or "").strip() or None
        rt = _get_cli_rt()

        def _gen():
            q = rt.subscribe(session_id=session_id)
            try:
                yield f"event: ready\ndata: {json.dumps({'session_id': session_id, 'ts': time.time()}, ensure_ascii=False)}\n\n"
                while True:
                    try:
                        ev = q.get(timeout=15.0)
                        yield f"event: cli\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            except GeneratorExit:
                pass
            finally:
                rt.unsubscribe(q, session_id=session_id)

        return Response(
            stream_with_context(_gen()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/api/cli/fs/browse", methods=["GET"])
    @auth_decorator
    def api_cli_fs_browse():
        raw_path = (request.args.get("path") or "").strip()
        try:
            if not raw_path:
                raw_path = _get_cli_rt().get_default_cwd()
            if raw_path == "__drives__" and os.name == "nt":
                drives = []
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    dp = f"{letter}:\\"
                    if os.path.isdir(dp):
                        drives.append({"name": dp, "path": dp})
                return jsonify({"current": "", "parent": "", "dirs": drives})

            target = os.path.abspath(os.path.expanduser(raw_path))
            if not os.path.isdir(target):
                return jsonify({"error": f"目录不存在: {target}"}), 400

            dirs = []
            try:
                with os.scandir(target) as it:
                    for entry in it:
                        try:
                            if entry.is_dir() and not entry.name.startswith("."):
                                dirs.append({"name": entry.name, "path": entry.path})
                        except OSError:
                            continue
            except PermissionError:
                return jsonify({"error": "无权限读取该目录"}), 403
            dirs.sort(key=lambda x: x["name"].lower())
            parent = os.path.dirname(target)
            if parent == target:
                parent = "__drives__" if os.name == "nt" else ""
            return jsonify({"current": target, "parent": parent, "dirs": dirs[:200]})
        except Exception as e:
            return jsonify({"error": f"浏览目录失败: {e}"}), 500

    return _attach_bot_hooks

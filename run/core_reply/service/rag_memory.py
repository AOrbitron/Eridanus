# -*- coding: utf-8 -*-
"""Scoped conversation episodes, provider adapters, Mem0 integration and quota-conscious retrieval."""
import asyncio
import hashlib
import json
import re
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import Mapping
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any, Union

import httpx
import numpy as np

from framework_common.utils.system_logger import get_logger
from run.core_reply.service.memory_guard import (
    get_configured_master_ids,
    is_bot_attributed_alias_fact,
    is_bot_refusal_fact,
)
from run.core_reply.service.rag_archive import EpisodeArchive
from run.core_reply.service.rag_retrieval import EpisodeRetrieval, RAG_PREFIX, extract_aliases_from_text

logger = get_logger(__name__)


def trim_tokens(text: str, budget: int) -> str:
    """UTF-8 byte length upper-bounds tokens for the supported byte tokenizers."""
    return text.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore")


def _get_singleton_lock() -> threading.RLock:
    return sys.__dict__.setdefault("_mai_rag_memory_singleton_lock", threading.RLock())


def _get_process_in_flight():
    ids = sys.__dict__.setdefault("_mai_rag_in_flight_ids", set())
    lock = sys.__dict__.setdefault("_mai_rag_in_flight_lock", threading.Lock())
    return ids, lock


class _RAGSingletonMeta(type):
    """进程级线程安全单例元类：避免插件并发启动或热重载期间竞争初始化同一 RAGMemory 实例。"""

    def __call__(cls, *args, **kwargs):
        with _get_singleton_lock():
            existing = getattr(sys, "_mai_rag_memory_singleton", None)
            if existing is not None and not getattr(existing, "_closed", False):
                if getattr(existing, "_initialized", False):
                    if args:
                        existing.config = args[0]
                    elif "config" in kwargs:
                        existing.config = kwargs["config"]
                    return existing
                existing.__init__(*args, **kwargs)
                return existing

            obj = cls.__new__(cls, *args, **kwargs)
            if isinstance(obj, cls):
                obj.__init__(*args, **kwargs)
            cls._instance = obj
            sys._mai_rag_memory_singleton = obj
            return obj


class RAGMemory(EpisodeArchive, EpisodeRetrieval, metaclass=_RAGSingletonMeta):
    _instance = None
    _initialized = False

    def __new__(cls, config=None, *args, **kwargs):
        with _get_singleton_lock():
            existing = getattr(sys, "_mai_rag_memory_singleton", None)
            if existing is not None and not getattr(existing, "_closed", False):
                return existing
            return super(RAGMemory, cls).__new__(cls)
    """
    MaiReply 核心长期记忆系统 (Mem0 + RAG 架构)
    - 支持多范围隔离与跨会话贯通 (user:{id}, group:{id}, agent:global, private:{id})
    - 结合 LLM 原子事实抽取 (ADD / UPDATE / DELETE 状态机) 与历史片段归档
    - 兼容本地与远程 OpenAI 格式 Embedding 服务 (如 qwen3-embedding-4b)
    - 数据库自动拓展与热迁移
    """

    def __init__(self, config):
        with _get_singleton_lock():
            self.config = config
            if getattr(self, "_initialized", False) and not getattr(self, "_closed", False):
                return
            self.cfg = dict(getattr(config.core_reply, "rag", None) or {})
            self.enable = bool(self.cfg.get("enable", False))
            self._log_enabled = bool(self.cfg.get("logging", {}).get("enable", True))
            if getattr(self, "_lock", None) is None:
                self._lock = threading.RLock()
            self._db: Optional[sqlite3.Connection] = None
            self._worker: Optional[threading.Thread] = None
            self._client: Optional[httpx.Client] = None
            self._closed = False
            self.knowledge = None
            self._cooldown = 0.0
            self._embedding_http_state = threading.local()
            self._loop_http_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
            self._embedding_batch_limit = 0
            self._generation = 0
            self._bot_self_ids = set()
            self.last_init_error: Optional[str] = None

            self._init_retrieval()
            self._init_archive(config)

            self._embedding_cfg = self.cfg.get("embedding", {})
            e = self._embedding_cfg
            self._provider = str(e.get("provider", "openai")).strip().lower()
            self._cloudflare_cfg = e.get("cloudflare", {})

            # 命名空间隔离：基于模型、维度、端点哈希
            identity = [
                self._provider,
                e.get("base_url"),
                e.get("endpoint", "embeddings"),
                e.get("model"),
                e.get("dimensions"),
            ]
            if self._provider != "openai":
                cf = self._cloudflare_cfg
                identity = [self._provider, cf.get("account_id"), cf.get("model", "@cf/baai/bge-m3")]
            self._namespace = hashlib.sha256(json.dumps(identity).encode()).hexdigest()

            if self.enable:
                conn: Optional[sqlite3.Connection] = None
                try:
                    self._db_path = Path(self.cfg.get("db_path") or "data/dataBase/mai_rag_memory.db")
                    self._db_path.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(
                        str(self._db_path),
                        check_same_thread=False,
                        timeout=30.0,
                        isolation_level=None
                    )
                    conn.execute("PRAGMA busy_timeout=30000")
                    conn.execute("PRAGMA cache_size=-4000")
                    conn.execute("PRAGMA temp_store=FILE")
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        conn.execute("PRAGMA synchronous=NORMAL")
                    except sqlite3.OperationalError as wal_exc:
                        logger.warning("[MaiReply RAG] 启用 WAL 模式失败，将回退默认日志模式继续启动: %s", wal_exc)

                    with self._lock:
                        self._db = conn
                        # 初始化或迁移表结构
                        self._init_db_schema(conn)

                    # 切换向量模型/服务商后的自动命名空间平滑迁移（仅当前命名空间为空且存在旧数据时触发一次）
                    if (self.cfg.get("index") or {}).get("auto_migrate_namespace", True):
                        try:
                            status = self.get_namespace_status()
                            if status["current_total"] == 0 and status["other_active_total"] > 0:
                                mig = self.migrate_from_other_namespaces(mode="copy", dry_run=False, auto_start=False)
                                if mig["migrated"] > 0:
                                    logger.info(
                                        "[MaiReply RAG] 检测到向量模型/命名空间切换（发现 %d 个旧命名空间共 %d 条有效记忆），"
                                        "已自动无损迁移 %d 条至当前命名空间 %s（去重跳过 %d 条），后台队列将自动重建向量。",
                                        mig["source_namespaces"],
                                        status["other_active_total"],
                                        mig["migrated"],
                                        self._namespace[:12],
                                        mig["skipped_duplicates"],
                                    )
                        except Exception as mig_exc:
                            logger.warning("[MaiReply RAG] 自动命名空间迁移失败（不影响启动）: %s", mig_exc)

                    pending_count = self._run_db(
                        lambda db: db.execute(
                            "SELECT COUNT(*) FROM memories WHERE vector IS NULL AND namespace=?",
                            (self._namespace,)
                        ).fetchone()[0]
                    )
                    self._log(
                        "[MaiReply RAG] 索引队列就绪 provider=%s namespace=%s 待索引=%d "
                        "（已有向量不重算；队列清空后仅本地轮询）",
                        self._provider, self._namespace[:12], pending_count)
                    self.start()
                except Exception as exc:
                    with self._lock:
                        if self._db is conn:
                            self._db = None
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    self.enable = False
                    self.last_init_error = f"{type(exc).__name__}: {exc}"
                    logger.error("[MaiReply RAG] 数据库初始化失败 (%s: %s)，已禁用 RAG", type(exc).__name__, exc, exc_info=True)

            knowledge_cfg = self.cfg.get("knowledge_base")
            if self.enable and isinstance(knowledge_cfg, Mapping) and knowledge_cfg.get("enable") is True:
                try:
                    from run.core_reply.service.rag_knowledge import RAGKnowledge

                    knowledge = RAGKnowledge(self, knowledge_cfg)
                    knowledge.init_schema()
                    self.knowledge = knowledge
                    knowledge.start()
                except Exception as exc:
                    self.knowledge = None
                    self._warn("[MaiReply 知识库] 初始化失败，已禁用知识库 (%s): %s", type(exc).__name__, exc)

            group = self.cfg.get("group", {})
            wl_enabled = bool(group.get("whitelist_enabled", False))
            wl = group.get("whitelist", [])
            if wl_enabled:
                wl_desc = ("白名单(%d个)" % len(wl)) if wl else "白名单(回退trigger_llm)"
            else:
                wl_desc = "全开"

            logger.info(
                "[MaiReply RAG] 就绪 | 状态=%s | 模式=%s | 库=%s | 私聊=%s | 群聊=%s | 模型=%s/%s",
                "启用" if self.enable else "禁用",
                self.cfg.get("integration_mode", "replace"),
                self.cfg.get("db_path", "(内存)"),
                "开启" if self.cfg.get("private", {}).get("enable", True) else "关闭",
                wl_desc,
                self._provider,
                (self._cloudflare_cfg if self._provider == "cloudflare" else e).get("model", "默认"),
            )

            self._initialized = True

    def _init_db_schema(self, db: Optional[sqlite3.Connection] = None):
        """自动迁移表结构，兼容旧版本与 Mem0 扩展字段"""
        with self._lock:
            conn = db if db is not None else self._db
            if conn is None:
                raise RuntimeError("RAG SQLite connection is not initialized")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    text TEXT NOT NULL,
                    vector BLOB,
                    created REAL NOT NULL,
                    ended REAL,
                    user_id TEXT,
                    message_id TEXT,
                    namespace TEXT NOT NULL,
                    fact_type TEXT DEFAULT 'episode',
                    category TEXT DEFAULT 'conversation',
                    target_id TEXT,
                    target_name TEXT,
                    updated_at REAL,
                    participants TEXT
                )
            """)
            # 检查已有表的字段并进行自动补全拓展
            cursor = conn.execute("PRAGMA table_info(memories)")
            existing_cols = {row[1] for row in cursor.fetchall()}
            needed_cols = [
                ("fact_type", "TEXT DEFAULT 'episode'"),
                ("category", "TEXT DEFAULT 'conversation'"),
                ("target_id", "TEXT"),
                ("target_name", "TEXT"),
                ("updated_at", "REAL"),
                ("ended", "REAL"),
                ("user_id", "TEXT"),
                ("message_id", "TEXT"),
                ("participants", "TEXT"),
            ]
            for col_name, col_def in needed_cols:
                if col_name not in existing_cols:
                    try:
                        conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
                    except Exception as e:
                        logger.warning(f"[MaiReply RAG] ALTER TABLE 添加列 {col_name} 警告: {e}")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_scope_ns ON memories (scope, namespace)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_ns_time ON memories (namespace, COALESCE(ended, created))")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_target ON memories (target_id, fact_type)")

    def get_namespace_status(self) -> Dict[str, Any]:
        """统计当前命名空间与库中其他历史命名空间的记忆与索引状态"""
        model_name = (
            self._cloudflare_cfg if self._provider == "cloudflare" else self._embedding_cfg
        ).get("model", "默认")
        if self._db is None:
            return {
                "provider": self._provider,
                "model": model_name,
                "namespace": self._namespace,
                "current_total": 0,
                "current_indexed": 0,
                "current_pending": 0,
                "other_namespaces": [],
                "other_total": 0,
                "other_active_total": 0,
            }

        def _query(db):
            cur_total = db.execute(
                "SELECT COUNT(*) FROM memories WHERE namespace=?",
                (self._namespace,),
            ).fetchone()[0]
            cur_indexed = db.execute(
                "SELECT COUNT(*) FROM memories WHERE namespace=? AND vector IS NOT NULL",
                (self._namespace,),
            ).fetchone()[0]
            cur_pending = db.execute(
                "SELECT COUNT(*) FROM memories WHERE namespace=? AND vector IS NULL",
                (self._namespace,),
            ).fetchone()[0]
            other_rows = db.execute(
                """
                SELECT namespace,
                       COUNT(*) AS total,
                       SUM(CASE WHEN fact_type != 'fact' OR ended IS NULL THEN 1 ELSE 0 END) AS active_cnt
                FROM memories
                WHERE namespace != ?
                GROUP BY namespace
                ORDER BY total DESC
                """,
                (self._namespace,),
            ).fetchall()
            others = [
                {"namespace": r[0], "total": int(r[1] or 0), "active": int(r[2] or 0)}
                for r in other_rows
            ]
            return {
                "provider": self._provider,
                "model": model_name,
                "namespace": self._namespace,
                "current_total": int(cur_total or 0),
                "current_indexed": int(cur_indexed or 0),
                "current_pending": int(cur_pending or 0),
                "other_namespaces": others,
                "other_total": sum(x["total"] for x in others),
                "other_active_total": sum(x["active"] for x in others),
            }

        return self._run_db(_query)

    def migrate_from_other_namespaces(
        self,
        mode: str = "copy",
        dry_run: bool = False,
        auto_start: bool = True,
    ) -> Dict[str, Any]:
        """
        通用向量模型命名空间迁移：将库中所有其他命名空间的有效记忆（episode 与未失效 fact）
        按 (scope, fact_type, target_id, text) 去重后迁入当前命名空间并置 vector=NULL，
        交由后台 _index_worker 用新模型自动重建向量。
        支持任意切换路径（如 openai -> cloudflare/bge-m3 -> cloudflare/qwen3 -> openai）。
        mode="copy"（默认）：无损复制，保留旧命名空间以便随时回滚。
        mode="move"：原地迁移并清理其他命名空间的重复副本。
        """
        mode = (mode or "copy").strip().lower()
        if mode not in ("copy", "move"):
            raise ValueError(f"Unsupported migrate mode: {mode}")
        if self._db is None:
            return {
                "migrated": 0,
                "skipped_duplicates": 0,
                "source_namespaces": 0,
                "pending": 0,
                "mode": mode,
                "dry_run": dry_run,
            }

        def _migrate(db):
            # 1. 收集当前命名空间已有有效记录的逻辑去重键
            existing_keys = set()
            for row in db.execute(
                """
                SELECT scope, COALESCE(fact_type, 'episode'), COALESCE(target_id, ''), text
                FROM memories
                WHERE namespace=? AND (fact_type != 'fact' OR ended IS NULL)
                """,
                (self._namespace,),
            ).fetchall():
                existing_keys.add((row[0], row[1], row[2], row[3]))

            # 2. 按最新时间优先读取所有其他命名空间的有效记忆，跨多跳命名空间自动去重
            rows = db.execute(
                """
                SELECT id, scope, text, created, ended, user_id, message_id,
                       COALESCE(fact_type, 'episode'), COALESCE(category, 'conversation'),
                       target_id, target_name, updated_at, participants, namespace
                FROM memories
                WHERE namespace != ? AND (fact_type != 'fact' OR ended IS NULL)
                ORDER BY COALESCE(updated_at, ended, created) DESC, id DESC
                """,
                (self._namespace,),
            ).fetchall()

            source_ns = set()
            to_migrate = []
            redundant_ids = []
            seen_keys = set(existing_keys)
            skipped = 0

            for r in rows:
                source_ns.add(r[13])
                key = (r[1], r[7], r[9] or "", r[2])
                if key in seen_keys:
                    skipped += 1
                    redundant_ids.append(r[0])
                    continue
                seen_keys.add(key)
                to_migrate.append(r)

            if not dry_run and (to_migrate or (mode == "move" and redundant_ids)):
                db.execute("BEGIN IMMEDIATE")
                try:
                    if to_migrate:
                        if mode == "copy":
                            db.executemany(
                                """
                                INSERT INTO memories (
                                    scope, text, vector, created, ended, user_id, message_id,
                                    namespace, fact_type, category, target_id, target_name,
                                    updated_at, participants
                                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                [
                                    (
                                        r[1], r[2], r[3], r[4], r[5], r[6],
                                        self._namespace, r[7], r[8], r[9], r[10], r[11], r[12],
                                    )
                                    for r in to_migrate
                                ],
                            )
                        else:  # move
                            db.executemany(
                                "UPDATE memories SET namespace=?, vector=NULL WHERE id=?",
                                [(self._namespace, r[0]) for r in to_migrate],
                            )
                            if redundant_ids:
                                db.executemany(
                                    "DELETE FROM memories WHERE id=?",
                                    [(rid,) for rid in redundant_ids],
                                )
                    elif mode == "move" and redundant_ids:
                        db.executemany(
                            "DELETE FROM memories WHERE id=?",
                            [(rid,) for rid in redundant_ids],
                        )
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise

            pending = db.execute(
                "SELECT COUNT(*) FROM memories WHERE namespace=? AND vector IS NULL",
                (self._namespace,),
            ).fetchone()[0]
            return {
                "migrated": len(to_migrate),
                "skipped_duplicates": skipped,
                "source_namespaces": len(source_ns),
                "pending": int(pending or 0),
                "mode": mode,
                "dry_run": dry_run,
            }

        result = self._run_db(_migrate)
        if auto_start and not dry_run and result["migrated"] > 0 and self.enable:
            self.start()
        return result

    def cleanup_other_namespaces(self, force: bool = False) -> Dict[str, Any]:
        """清理其他历史命名空间的旧记录（默认要求当前命名空间已索引且无待索引队列）"""
        if self._db is None:
            return {"ok": False, "reason": "RAG 数据库未初始化", "deleted": 0}
        status = self.get_namespace_status()
        if not force:
            if status["current_pending"] > 0:
                return {
                    "ok": False,
                    "reason": f"当前命名空间仍有 {status['current_pending']} 条待向量化，请等索引完成后再清理（或使用强制清理）",
                    "deleted": 0,
                }
            if status["current_indexed"] == 0 and status["other_active_total"] > 0:
                return {
                    "ok": False,
                    "reason": "当前命名空间尚未建立任何向量索引，为防止误删已拦截；请先执行 /rag migrate",
                    "deleted": 0,
                }

        def _delete(db):
            cur = db.execute(
                "DELETE FROM memories WHERE namespace != ?",
                (self._namespace,),
            )
            return int(cur.rowcount or 0)

        deleted = self._run_db(_delete)
        return {"ok": True, "deleted": deleted, "current_indexed": status["current_indexed"]}

    def _log(self, msg: str, *args):
        if self._log_enabled:
            logger.info(msg, *args)

    def _warn(self, msg: str, *args):
        logger.warning(msg, *args)

    def scope_for(self, group_id: Optional[str], user_id: Any) -> str:
        return f"group:{group_id}" if group_id is not None else f"private:{user_id}"

    def register_bot_self_id(self, bot_self_id: Any) -> None:
        if bot_self_id is None:
            return
        ids = bot_self_id if isinstance(bot_self_id, (set, frozenset, list, tuple)) else (bot_self_id,)
        store = getattr(self, "_bot_self_ids", None)
        if store is None:
            store = set()
            self._bot_self_ids = store
        for item in ids:
            s = str(item).strip()
            if s and s not in ("0", "None"):
                store.add(s)

    def _known_bot_ids(self, extra: Any = None) -> set:
        if extra is not None:
            self.register_bot_self_id(extra)
        return set(getattr(self, "_bot_self_ids", None) or ())

    def _get_master_ids(self) -> set:
        return get_configured_master_ids(getattr(self, "config", None))

    def _get_master_aliases(self, db) -> set:
        """Collect active aliases explicitly owned by configured master ID(s)."""
        master_ids = self._get_master_ids()
        if not master_ids:
            return set()
        marks = ",".join("?" for _ in master_ids)
        rows = db.execute(
            f"""
            SELECT text, target_name FROM memories
            WHERE namespace=? AND fact_type='fact' AND ended IS NULL
              AND target_id IN ({marks})
              AND category IN ('alias', 'nickname', 'profile', 'identity')
            """,
            [self._namespace, *sorted(master_ids)],
        ).fetchall()
        aliases = set()
        for text, tname in rows:
            for a in extract_aliases_from_text(text or ""):
                aliases.add(a.casefold())
            tname_s = str(tname or "").strip()
            if tname_s and 2 <= len(tname_s) <= 12:
                aliases.add(tname_s.casefold())
        return aliases

    def record_bot_experience(self, content: str, category: str = "qzone_daily") -> bool:
        """Store a Bot-owned experience independently of user/group conversation archives."""
        text = " ".join((content or "").split())[:160]
        if not self.enable or not text or self._db is None:
            return False
        now = time.time()

        def save(db):
            self._apply_mem0_fact(db, {
                "action": "ADD", "target_type": "bot", "target_id": "global",
                "target_name": "Bot", "category": category, "content": text,
            }, "agent:global", now)
            if category == "qzone_daily":
                db.execute("""
                    UPDATE memories SET ended=? WHERE id IN (
                        SELECT id FROM memories
                        WHERE scope='agent:global' AND namespace=? AND fact_type='fact'
                          AND category='qzone_daily' AND target_id='global' AND ended IS NULL
                        ORDER BY updated_at DESC, id DESC LIMIT -1 OFFSET 4
                    )
                """, (now, self._namespace))

        self._run_db(save)
        return True

    @property
    def replaces_legacy(self) -> bool:
        mode = str(self.cfg.get("integration_mode", "replace")).strip().lower()
        return mode == "replace"

    def allowed(self, group_id: Optional[Union[str, int]] = None) -> bool:
        if not self.enable:
            return False
        if group_id is None:
            return bool(self.cfg.get("private", {}).get("enable", True))
        gcfg = self.cfg.get("group", {})
        if not gcfg.get("enable", True):
            return False
        if not gcfg.get("whitelist_enabled", False):
            return True
        wl = [str(x) for x in gcfg.get("whitelist", []) if str(x).strip()]
        if wl:
            return str(group_id) in wl

        # 当开启白名单模式，且whitelist为空列表时，自动使用run/core_reply/config.yaml中trigger_llm的whitelist
        trig_cfg = {}
        cfg_obj = getattr(self, "config", None)
        if cfg_obj is not None:
            core_reply_obj = getattr(cfg_obj, "core_reply", None)
            if core_reply_obj is not None and hasattr(core_reply_obj, "config"):
                trig_cfg = core_reply_obj.config.get("trigger_llm", {}) or {}
            elif isinstance(cfg_obj, dict):
                trig_cfg = cfg_obj.get("trigger_llm", {}) or cfg_obj.get("config", {}).get("trigger_llm", {}) or {}
        trig_wl = [str(x) for x in trig_cfg.get("whitelist", []) if str(x).strip()]
        return str(group_id) in trig_wl

    def _run_db(self, fn, *args, **kwargs):
        with self._lock:
            if self._db is None:
                raise RuntimeError("Database connection closed")
            return fn(self._db, *args, **kwargs)

    async def _get_http_client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        """按事件循环复用有界 httpx.AsyncClient，避免每次请求重建 SSLContext 造成 C 堆膨胀。"""
        loop = asyncio.get_running_loop()
        clients = getattr(self, "_loop_http_clients", None)
        if clients is None:
            clients = weakref.WeakKeyDictionary()
            self._loop_http_clients = clients
        client = clients.get(loop)
        if client is None or client.is_closed:
            limits = httpx.Limits(
                max_keepalive_connections=8,
                max_connections=16,
                keepalive_expiry=30.0,
            )
            client = httpx.AsyncClient(
                timeout=timeout,
                limits=limits,
                trust_env=False,
            )
            clients[loop] = client
        return client

    async def _close_loop_http_client(self) -> None:
        clients = getattr(self, "_loop_http_clients", None)
        if not clients:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = clients.pop(loop, None)
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass

    def trim_memory(self) -> None:
        """释放 RAG SQLite 页缓存、过期查询向量缓存与陈旧归档缓冲区。"""
        if hasattr(self, "_prune_query_cache"):
            try:
                self._prune_query_cache()
            except Exception:
                pass
        if hasattr(self, "_prune_stale_buffers"):
            try:
                self._prune_stale_buffers()
            except Exception:
                pass
        with self._lock:
            if self._db is not None:
                try:
                    self._db.execute("PRAGMA shrink_memory")
                except Exception:
                    pass

    async def _embed(self, texts: List[str], is_query: bool = False) -> List[np.ndarray]:
        if not texts:
            return []
        provider = self._provider
        if provider not in ('openai', 'cloudflare'):
            raise ValueError(f'Unsupported embedding provider: {provider}')
        cfg = self._cloudflare_cfg if provider == 'cloudflare' else self._embedding_cfg
        model = str(cfg.get('model') or ('@cf/baai/bge-m3' if provider == 'cloudflare' else 'qwen3-embedding-4b')).strip()
        instruction = str(cfg.get('query_instruction') or '').strip()
        if is_query and instruction:
            texts = [f'{instruction}: {text}' for text in texts]
        timeout = float(cfg.get('timeout_seconds', 30.0 if provider == 'cloudflare' else 15.0))
        headers = {'Content-Type': 'application/json'}

        # Only the wire format differs. Indexing, recall and prompt injection
        # always use this same adapter and the same normalized vector result.
        if provider == 'cloudflare':
            account = str(cfg.get('account_id') or '').strip()
            key = str(cfg.get('api_token') or '').strip()
            if not account or not key:
                raise ValueError('Cloudflare embedding requires account_id and api_token in rag.yaml')
            url = f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}'
            payload = {'text': texts}
        else:
            key = str(cfg.get('api_key') or '').strip()
            base = str(cfg.get('base_url', 'http://api.apollodorus.xyz/v1')).rstrip('/')
            endpoint = str(cfg.get('endpoint', 'embeddings')).strip('/')
            url = f'{base}/{endpoint}'
            payload = {'model': model, 'input': texts}
        if key:
            headers['Authorization'] = f'Bearer {key}'

        # One request path for both providers. A context-length rejection is
        # deterministic: split the batch now instead of retrying it unchanged.
        request_count = 0
        state = getattr(self, '_embedding_http_state', None)
        if state is not None:
            state.count = 0

        client = await self._get_http_client(timeout=timeout)
        _seq_len_re = re.compile(r"sequence too long[:\s]*(\d+)\s*>\s*(\d+)", re.IGNORECASE)

        def _is_context_length_error(status_code: int, body_text: str) -> bool:
            if status_code not in (400, 413):
                return False
            err = (body_text or "").lower()
            return any(
                marker in err for marker in (
                    'max context reached', 'maximum context length',
                    'context length exceeded', 'too many tokens',
                    'maximum number of tokens', 'input is too long',
                    'sequence too long', 'exceeds maximum',
                    'exceeds the maximum', 'token limit',
                    '"code":8007', '"code": 8007',
                )
            )

        def _shrink_single_text(text_val: str, body_text: str) -> str:
            cur_len = len(text_val)
            if cur_len <= 128:
                return text_val
            m = _seq_len_re.search(body_text or "")
            if m:
                actual_tok, max_tok = int(m.group(1)), int(m.group(2))
                if actual_tok > max_tok > 0:
                    ratio = max(0.25, min(0.85, (max_tok / actual_tok) * 0.85))
                else:
                    ratio = 0.65
            else:
                ratio = 0.65
            new_len = max(128, min(cur_len - 1, int(cur_len * ratio)))
            return text_val[:new_len]

        async def request_batch(batch, single_shrink_retries=4):
            nonlocal request_count
            limit = getattr(self, '_embedding_batch_limit', 0)
            if limit and len(batch) > limit:
                result = []
                for offset in range(0, len(batch), limit):
                    result.extend(await request_batch(batch[offset:offset + limit], single_shrink_retries))
                return result

            wire = dict(payload)
            wire['text' if provider == 'cloudflare' else 'input'] = batch
            request_count += 1
            if state is not None:
                state.count = request_count
            response = await client.post(url, headers=headers, json=wire, timeout=timeout)
            if response.status_code != 200:
                context_error = _is_context_length_error(response.status_code, response.text)
                if context_error and len(batch) > 1:
                    middle = len(batch) // 2
                    self._warn(
                        "[MaiReply RAG] Embedding输入超限，二分拆批 %d -> %d+%d 以隔离超长条目",
                        len(batch), middle, len(batch) - middle)
                    return (
                        await request_batch(batch[:middle], single_shrink_retries)
                        + await request_batch(batch[middle:], single_shrink_retries)
                    )
                if context_error and len(batch) == 1 and single_shrink_retries > 0:
                    shrunk = _shrink_single_text(batch[0], response.text)
                    if len(shrunk) < len(batch[0]):
                        self._warn(
                            "[MaiReply RAG] 单条记忆超出向量模型上下文上限，自动缩减向量化输入 %d -> %d 字符（原文不变，剩余重试 %d 次）",
                            len(batch[0]), len(shrunk), single_shrink_retries - 1)
                        return await request_batch([shrunk], single_shrink_retries - 1)
                detail = (' (single text exceeds model context after shrink retries)' if len(batch) == 1
                          else ' (context fallback exhausted; no further immediate retry)') if context_error else ''
                raise RuntimeError(
                    f'Embedding API HTTP {response.status_code}{detail}: {response.text[:200]}')
            body = response.json()

            if provider == 'cloudflare':
                if body.get('success') is False:
                    raise RuntimeError('Embedding API returned success=false')
                values = body.get('result', {}).get('data', [])
            else:
                items = sorted(body.get('data', []), key=lambda item: item.get('index', 0))
                values = [item.get('embedding', []) for item in items]

            if len(values) != len(batch):
                raise RuntimeError(f'Expected {len(batch)} embeddings, got {len(values)}')
            vectors = []
            for value in values:
                vector = np.asarray(value, dtype=np.float32)
                norm = np.linalg.norm(vector)
                if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all() or not np.isfinite(norm) or norm <= 1e-12:
                    raise RuntimeError('Embedding API returned an invalid vector')
                if vectors and vector.size != vectors[0].size:
                    raise RuntimeError('Embedding API returned inconsistent vector dimensions')
                vectors.append(vector / norm)
            return vectors

        vectors = await request_batch(texts)
        if vectors and any(v.size != vectors[0].size for v in vectors):
            raise RuntimeError('Embedding API returned inconsistent vector dimensions across batches')
        return vectors


    def _index_worker(self):
        """后台守护线程：复用单一事件循环与 HTTP 连接池，消费未向量化记忆并批量调用 Embedding API"""
        index_cfg = self.cfg.get("index") or {}
        batch_size = max(1, int(index_cfg.get("batch_size", 16)))
        retry_seconds = max(5.0, float(index_cfg.get("retry_seconds", 60.0)))
        in_flight_ids, in_flight_lock = _get_process_in_flight()
        worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(worker_loop)
        try:
            while not self._closed:
                claimed_ids = set()
                try:
                    if self._cooldown > time.monotonic():
                        time.sleep(1.0)
                        continue

                    with in_flight_lock:
                        exclude = set(in_flight_ids)

                    pending = self._run_db(lambda db: self._pending(db, batch_size, exclude_ids=exclude))
                    if not pending:
                        time.sleep(2.0)
                        continue

                    # 每次最多处理 batch_size 条，避免阻塞与长时间并发；短轮询等待 1.0 秒以聚拢并发写入
                    if len(pending) < batch_size:
                        time.sleep(1.0)
                        with in_flight_lock:
                            exclude = set(in_flight_ids)
                        pending = self._run_db(lambda db: self._pending(db, batch_size, exclude_ids=exclude))
                        if not pending:
                            continue

                    # 立即认领本次待处理的所有 row_id，防止其他并发工作线程或重载实例重复抓取
                    with in_flight_lock:
                        claimed = [r for r in pending if r[0] not in in_flight_ids]
                        if not claimed:
                            continue
                        for r in claimed:
                            in_flight_ids.add(r[0])
                            claimed_ids.add(r[0])
                        pending = claimed

                    # 1. 整理待处理条目
                    row_items = []
                    for r in pending:
                        row_id = r[0]
                        raw_text = r[1]
                        ft = r[3] if len(r) > 3 else "episode"
                        t = self._embedding_text(raw_text, ft)
                        row_items.append((row_id, raw_text, ft, t))

                    # 2. 优先检查本地数据库中是否已存在相同文本的向量，避免重复调用远程 API
                    text_to_vec: Dict[str, np.ndarray] = {}
                    def check_existing(db):
                        found = {}
                        for _, raw_text, _, t in row_items:
                            if t in text_to_vec or t in found:
                                continue
                            row = db.execute(
                                "SELECT vector FROM memories WHERE (text=? OR text=?) AND namespace=? AND vector IS NOT NULL LIMIT 1",
                                (t, raw_text, self._namespace)
                            ).fetchone()
                            if row and row[0]:
                                v = np.frombuffer(row[0], dtype=np.float32)
                                found[t] = v
                        return found

                    existing_map = self._run_db(check_existing)
                    text_to_vec.update(existing_map)

                    # 3. 仅对本地未曾计算过向量的唯一文本发起远程 Embedding 请求
                    unembedded_unique = []
                    for _, _, _, t in row_items:
                        if t not in text_to_vec and t not in unembedded_unique:
                            unembedded_unique.append(t)

                    if unembedded_unique:
                        new_vecs = worker_loop.run_until_complete(
                            self._embed(unembedded_unique, is_query=False)
                        )
                        for t, v in zip(unembedded_unique, new_vecs):
                            text_to_vec[t] = v

                    # 4. 批量写回数据库更新向量
                    updates = []
                    for row_id, _, _, t in row_items:
                        vec = text_to_vec.get(t)
                        if vec is not None:
                            updates.append((vec.tobytes(), self._namespace, row_id))

                    if updates:
                        def save(db):
                            return db.executemany(
                                "UPDATE memories SET vector=?, namespace=? WHERE id=?",
                                updates
                            ).rowcount
                        saved = self._run_db(save)
                        remaining = self._run_db(lambda db: db.execute(
                            "SELECT COUNT(*) FROM memories WHERE vector IS NULL AND namespace=?",
                            (self._namespace,)
                        ).fetchone()[0])
                        self._log(
                            "[MaiReply RAG] 索引进度 namespace=%s 本批ID=%s 写入=%d "
                            "HTTP请求=%d 请求文本=%d 复用=%d 待索引=%d",
                            self._namespace[:12], [r[0] for r in pending], saved,
                            getattr(self._embedding_http_state, "count", 0) if unembedded_unique else 0, len(unembedded_unique),
                            len(updates) - len(unembedded_unique), remaining)
                        if remaining == 0:
                            self._log(
                                "[MaiReply RAG] 索引队列已清空 namespace=%s；"
                                "无待索引记录时不发起索引API请求（聊天检索请求另计）",
                                self._namespace[:12])
                            self.trim_memory()
                except Exception as exc:
                    if self._closed:
                        break
                    self._cooldown = time.monotonic() + retry_seconds
                    self._warn("[MaiReply RAG] 向量化索引发生异常 (%s)，冷却等待 %.0fs: %s", type(exc).__name__, retry_seconds, exc)
                    time.sleep(2.0)
                finally:
                    if claimed_ids:
                        with in_flight_lock:
                            in_flight_ids.difference_update(claimed_ids)
        finally:
            try:
                worker_loop.run_until_complete(self._close_loop_http_client())
            except Exception:
                pass
            try:
                worker_loop.close()
            except Exception:
                pass
            asyncio.set_event_loop(None)
    def start(self):
        with self._lock:
            if self.enable and not self._closed and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(target=self._index_worker, name="rag_index_worker", daemon=True)
                self._worker.start()
            if self.knowledge is not None:
                self.knowledge.start()

    def close(self):
        if self.knowledge is not None:
            self.knowledge.stop()
        with _get_singleton_lock():
            self._closed = True
            self._initialized = False
            with self._lock:
                if self._db is not None:
                    try:
                        self._db.close()
                    except Exception:
                        pass
                    self._db = None
                self._worker = None
            if getattr(sys, "_mai_rag_memory_singleton", None) is self:
                sys._mai_rag_memory_singleton = None
            if getattr(type(self), "_instance", None) is self:
                type(self)._instance = None
    async def aclose(self):
        if self.knowledge is not None:
            self.knowledge.stop()
            await self.knowledge.wait_stopped()
        await self._close_loop_http_client()
        # SQLite shares a threading lock with workers: never wait for it on the Bot loop.
        await asyncio.to_thread(self.close)

    async def wait_indexing(self, timeout: float = 30.0) -> bool:
        """等待所有待索引的记忆完成向量化入库"""
        start_t = time.time()
        while time.time() - start_t < timeout:
            pending = self._run_db(lambda db: db.execute(
                "SELECT COUNT(*) FROM memories WHERE vector IS NULL AND namespace=?",
                (self._namespace,)
            ).fetchone()[0])
            if pending == 0:
                return True
            await asyncio.sleep(0.5)
        return False

    async def query_user_facts(self, group_id, user_id) -> str:
        """List this user's active facts only; no semantic search or embedding API."""
        if not self.allowed(group_id) or self._db is None:
            return ""
        uid = str(user_id)
        if uid in self._known_bot_ids():
            return ""
        scope = self.scope_for(group_id, user_id)
        def fetch(db):
            return db.execute("""
                SELECT text, category FROM memories
                WHERE scope IN (?, ?) AND namespace=? AND target_id=?
                  AND fact_type='fact' AND ended IS NULL
                ORDER BY created DESC, text
            """, (scope, f"user:{uid}", self._namespace, uid)).fetchall()
        rows = await asyncio.to_thread(self._run_db, fetch)
        cleaned = []
        for text, category in rows:
            t = (text or "").strip()
            if not t or is_bot_refusal_fact(t) or is_bot_attributed_alias_fact(t, category or ""):
                continue
            cleaned.append(t)
        return "\n".join(dict.fromkeys(cleaned))

    async def clear(self, group_id: Optional[str] = None, user_id: Any = None) -> int:
        """清除指定群或指定用户的 RAG 记忆（含未归档缓冲与 SQLite memories 记录）。"""
        if not self.enable:
            return 0

        if group_id is not None:
            target_scope = f"group:{group_id}"
            with self._buffer_lock:
                self._buffers.pop(target_scope, None)
            if self._db is None:
                return 0
            return await asyncio.to_thread(
                self._run_db,
                lambda db: db.execute("DELETE FROM memories WHERE scope=?", (target_scope,)).rowcount,
            )

        if user_id is None:
            return 0
        uid = str(user_id)
        scopes = (f"private:{uid}", f"user:{uid}")
        with self._buffer_lock:
            for sc in scopes:
                self._buffers.pop(sc, None)
        if self._db is None:
            return 0
        return await asyncio.to_thread(
            self._run_db,
            lambda db: db.execute(
                "DELETE FROM memories WHERE scope IN (?, ?) OR target_id=?",
                (*scopes, uid),
            ).rowcount,
        )

    async def recall(
        self,
        group_id: Optional[str],
        user_id: Any,
        query: str,
        recent_context=None,
        now=None,
        bot_self_id: Any = None,
    ) -> str:
        if not self.allowed(group_id):
            return ""
        if bot_self_id is not None:
            self.register_bot_self_id(bot_self_id)
        return await self._recall(
            group_id, user_id, query,
            recent_context=recent_context, now=now, bot_self_id=bot_self_id,
        )

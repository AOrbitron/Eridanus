# -*- coding: utf-8 -*-
"""Greedy-packed, multi-scope retrieval supporting:
1. Group multi-speaker concise recognition
2. Universal user nickname & alias dynamic resolution (identifying who everyone is talking about)
3. Speaker profile/background knowledge unconditional injection (like memory slots)
4. Zero-truncation greedy item-by-item prompt packing
"""
import asyncio
import hashlib
import heapq
import json
import math
import re
import time
from collections import Counter
from typing import List, Dict, Optional, Tuple, Any, Set

import numpy as np

from framework_common.utils.system_logger import get_logger
from run.core_reply.service.memory_guard import (
    GENERIC_NON_ALIAS_WORDS,
    extract_bot_self_ids_from_text,
    extract_denied_aliases,
    is_bot_attributed_alias_fact,
    is_bot_refusal_fact,
    is_conflict_refusal_episode,
    is_contaminated_slot_identity,
    is_generic_non_alias,
    strip_bot_self_mentions,
)
from run.core_reply.service.rag_query import build_query, terms as query_terms

logger = get_logger(__name__)

RAG_PREFIX = "\n\n【长期记忆检索 (RAG Memory)】："

ALIAS_PATTERNS = [
    re.compile(r'(?:外号|别名|绰号|自称|别称|简称|又叫|也叫|人称|被称作|被称为|被叫作|被称呼为|称呼为|大家都叫[我TA他她]?)[：:\s是为叫]*[“"\'‘「]([^’”"\'」\s,，。；;\n\r]{1,16})[’”"\'’」]'),
    re.compile(r'被[^，。；;\n\r]{0,20}?(?:称为|称作|称呼为|叫作|叫做|昵称为)\s*[“"\'‘「]([^’”"\'」\s,，。；;\n\r]{1,16})[’”"\'’」]'),
    re.compile(r'(?:称呼|称作|称为|称|叫作|叫做|叫)[^，。；;\n\r]{1,30}?为\s*[“"\'‘「]([^’”"\'」\s,，。；;\n\r]{1,16})[’”"\'’」]'),
    re.compile(r'(?:外号|别名|绰号|自称|别称|简称|又叫|也叫|人称|大家都叫[我TA他她]?)[：:\s是为叫]+([^’”"\'\s,，。；;\n\r]{1,16})'),
    re.compile(r'[“"\'‘「]([^’”"\'」\s,，。；;\n\r]{1,16})[’”"\'’」]\s*(?:这一特定称号|这一外号|这一称号|这个外号|这个别名|这一别称)'),
]

EXCLUDE_ALIAS_WORDS = set(GENERIC_NON_ALIAS_WORDS)


def extract_aliases_from_text(text: str) -> List[str]:
    """从文本中抽取可能的用户外号、别名与称谓（自动排除泛称与被否认的外号）。"""
    if not text:
        return []
    denied = {a.casefold() for a in extract_denied_aliases(text)}
    found = set()
    for p in ALIAS_PATTERNS:
        for m in p.finditer(text):
            val = m.group(1).strip()
            val = re.sub(r'^[，。、“”"\'‘「]+|[，。、“”"\'’」]+$', '', val).strip()
            if val and not is_generic_non_alias(val) and val.casefold() not in denied:
                found.add(val)
    return list(found)


def _legacy_group_alias(scope, category, text):
    return scope.startswith("user:") and (
        category in ("alias", "nickname") or
        any(word in text for word in ("外号", "别名", "绰号", "昵称", "称呼", "被称为", "称作", "叫作", "戏称为")))


def _tokenize_bm25(text: str) -> List[str]:
    """抽取用于 BM25 的精确词条：英文/数字/ID词元与中文二元/三元切片。"""
    if not text:
        return []
    low = str(text).lower()
    tokens: List[str] = []
    tokens.extend(re.findall(r"[a-z0-9][a-z0-9_.:-]{1,}", low))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        if len(run) >= 3:
            tokens.extend(run[i:i + 3] for i in range(len(run) - 2))
    return tokens


def _compute_bm25_scores(
    query_tokens: List[str],
    docs_tokens: List[List[str]],
    k1: float = 1.5,
    b: float = 0.75,
    k_norm: float = 3.0,
) -> List[float]:
    """计算轻量级 Okapi BM25 得分，并平滑归一化到 [0, 1)。"""
    n_docs = len(docs_tokens)
    if not query_tokens or n_docs == 0:
        return [0.0] * n_docs

    q_unique = list(dict.fromkeys(query_tokens))
    doc_lens = [len(d) for d in docs_tokens]
    avgdl = sum(doc_lens) / max(1, n_docs)

    df: Dict[str, int] = {}
    doc_counters: List[Counter] = []
    for d in docs_tokens:
        c = Counter(d)
        doc_counters.append(c)
        for qt in q_unique:
            if qt in c:
                df[qt] = df.get(qt, 0) + 1

    idf = {
        qt: math.log(1.0 + (n_docs - df.get(qt, 0) + 0.5) / (df.get(qt, 0) + 0.5))
        for qt in q_unique
    }

    scores: List[float] = []
    for c, dl in zip(doc_counters, doc_lens):
        if dl == 0:
            scores.append(0.0)
            continue
        s = 0.0
        norm_len = 1.0 - b + b * (dl / max(1e-9, avgdl))
        for qt in q_unique:
            tf = c.get(qt, 0)
            if tf <= 0:
                continue
            s += idf[qt] * (tf * (k1 + 1.0)) / (tf + k1 * norm_len)
        scores.append(s / (s + k_norm) if s > 0 else 0.0)
    return scores


def _recency_score(row_ts: Optional[float], now: float, half_life_days: float = 30.0) -> float:
    """轻量级时间衰减：当天为 1.0，每经过 half_life_days 衰减一半。"""
    if not row_ts:
        return 0.5
    age_days = max(0.0, (now - float(row_ts)) / 86400.0)
    return math.exp(-0.693147 * age_days / max(1.0, half_life_days))


class EpisodeRetrieval:
    """负责跨会话多作用域隔离召回、群聊多成员感知、用户外号识别与背景事实注入"""

    def _init_retrieval(self):
        self._query_cache: Dict[str, Tuple[float, np.ndarray]] = {}

    def _prune_query_cache(self, now: Optional[float] = None, cache_ttl: Optional[float] = None) -> int:
        """清理过期的 Query Embedding 缓存条目，避免长期驻留内存。"""
        cache = getattr(self, "_query_cache", None)
        if not cache:
            return 0
        now_ts = time.time() if now is None else now
        if cache_ttl is None:
            cfg = getattr(self, "cfg", None) or {}
            cache_ttl = float((cfg.get("retrieval") or {}).get("query_cache_seconds", 300.0))
        expired = [k for k, (ts, _) in list(cache.items()) if (now_ts - ts) >= cache_ttl]
        for k in expired:
            cache.pop(k, None)
        return len(expired)

    async def _get_query_vectors(
        self,
        texts: List[str],
        timeout: float,
        cache_ttl: float,
        max_cache_size: int,
        now: float,
    ) -> List[Optional[np.ndarray]]:
        """批量获取并缓存多路 Query Embedding（单次 HTTP 请求合并发送）。"""
        results: List[Optional[np.ndarray]] = [None] * len(texts)
        missing_indices: List[int] = []
        missing_texts: List[str] = []

        if len(self._query_cache) > max_cache_size // 2:
            self._prune_query_cache(now=now, cache_ttl=cache_ttl)

        for idx, text in enumerate(texts):
            if not text:
                continue
            cached = self._query_cache.get(text)
            if cached and (now - cached[0]) < cache_ttl:
                results[idx] = cached[1]
            else:
                if cached is not None:
                    self._query_cache.pop(text, None)
                missing_indices.append(idx)
                missing_texts.append(text)

        if not missing_texts:
            return results

        try:
            vectors = await asyncio.wait_for(self._embed(missing_texts, is_query=True), timeout=timeout)
            for idx, text, vec in zip(missing_indices, missing_texts, vectors):
                results[idx] = vec
                if len(self._query_cache) >= max_cache_size:
                    self._prune_query_cache(now=now, cache_ttl=cache_ttl)
                if len(self._query_cache) >= max_cache_size:
                    oldest_k = min(self._query_cache.keys(), key=lambda k: self._query_cache[k][0])
                    self._query_cache.pop(oldest_k, None)
                self._query_cache[text] = (now, vec)
        except Exception as exc:
            self._warn(f"[MaiReply RAG] 生成 Query Embedding 超时或失败: {exc}")
        return results

    async def _recall(
        self,
        group_id: Optional[str],
        user_id: Any,
        query: str,
        recent_context=None,
        now: Optional[float] = None,
        bot_self_id: Any = None,
    ) -> str:
        now = time.time() if now is None else now
        is_group = group_id is not None
        gid_str = str(group_id) if is_group else ""
        current_scope = self.scope_for(group_id, user_id)
        user_id_str = str(user_id) if user_id is not None else ""
        query_text = (query or "").strip()

        bot_ids = set(self._known_bot_ids(bot_self_id)) if hasattr(self, "_known_bot_ids") else set()
        bot_ids |= extract_bot_self_ids_from_text(query_text)
        if isinstance(recent_context, list):
            for item in recent_context:
                if isinstance(item, dict):
                    bot_ids |= extract_bot_self_ids_from_text(item.get("text") or item.get("content") or "")
        if bot_ids and hasattr(self, "register_bot_self_id"):
            self.register_bot_self_id(bot_ids)

        clean_query_text = strip_bot_self_mentions(query_text, bot_self_ids=bot_ids).strip()
        master_ids = self._get_master_ids() if hasattr(self, "_get_master_ids") else set()
        try:
            master_aliases = (
                self._run_db(self._get_master_aliases)
                if (master_ids and hasattr(self, "_get_master_aliases"))
                else set()
            )
        except Exception:
            master_aliases = set()

        def _violates_master_alias(target_uid: str, fact_text: str, fact_cat: str) -> bool:
            if not master_ids or not master_aliases or not target_uid or target_uid in master_ids:
                return False
            cat_l = str(fact_cat or "").lower()
            if cat_l not in ("alias", "nickname", "profile", "identity", "relationship"):
                return False
            return any(a.casefold() in master_aliases for a in extract_aliases_from_text(fact_text))

        # -------------------------------------------------------------
        # 1. 作用域解析与群聊多发言人（Multi-Speaker）感知
        # -------------------------------------------------------------
        other_members: Dict[str, str] = {}  # other_uid -> name

        if not is_group:
            # 私聊环境：自身私聊范围 + 该用户档案 + Bot全局自我记忆
            target_scopes = [current_scope, f"user:{user_id_str}", "agent:global"]
        else:
            # 群聊环境：
            # (1) 解析近期群聊滑动窗口中的在场其他活跃群友
            if isinstance(recent_context, list):
                for item in reversed(recent_context):
                    if isinstance(item, dict):
                        uid = str(item.get("user_id") or "").strip()
                        name = str(item.get("sender") or "").strip()
                        if (
                            uid
                            and uid != user_id_str
                            and uid != gid_str
                            and uid not in bot_ids
                            and uid not in ("bot", "global", "unknown")
                            and name != "Bot"
                        ):
                            if uid not in other_members:
                                other_members[uid] = name

            # (2) 从当前 query（已剥离 @机器人自身 标签）中提取被 @ 或被提及的非机器人群成员
            for m in re.finditer(r"\[@([^\]，,]{1,40})[，,]\s*QQ[:：\s]*(\d{5,12})(?:[，,]\s*非机器人)?\]", clean_query_text):
                m_name, at_uid = m.group(1).strip(), m.group(2).strip()
                if at_uid not in ("0", user_id_str, gid_str) and at_uid not in bot_ids:
                    other_members.setdefault(at_uid, m_name if m_name and not m_name.startswith("未知用户") else f"群友{at_uid}")
            for at_uid in re.findall(r"(?:qq=|@)(\d{5,12})", clean_query_text, flags=re.IGNORECASE):
                if at_uid not in ("0", user_id_str, gid_str) and at_uid not in bot_ids:
                    other_members.setdefault(at_uid, f"群友{at_uid}")

            # (3) 补充拉取本群沉淀过事实的知名活跃群成员（排除群自身、Bot自身与非法ID）
            def fetch_known_members(db):
                return db.execute("""
                    SELECT DISTINCT target_id, target_name FROM memories
                    WHERE scope=? AND namespace=? AND ended IS NULL AND fact_type='fact'
                      AND target_id IS NOT NULL AND target_id != ''
                      AND target_id != ? AND target_id != ?
                      AND target_id NOT IN ('global', 'bot', 'unknown')
                      AND category != 'slang'
                    LIMIT 12
                """, (current_scope, self._namespace, user_id_str, gid_str)).fetchall()

            try:
                db_members = self._run_db(fetch_known_members)
                added = 0
                for mid, mname in db_members:
                    mid_s = str(mid).strip()
                    if (
                        mid_s
                        and mid_s.isdigit()
                        and mid_s != user_id_str
                        and mid_s != gid_str
                        and mid_s not in bot_ids
                    ):
                        clean_mname = str(mname or "").strip()
                        if not clean_mname or clean_mname in GENERIC_NON_ALIAS_WORDS:
                            clean_mname = f"群友{mid_s}"
                        other_members.setdefault(mid_s, clean_mname)
                        added += 1
                        if added >= 6:
                            break
            except Exception:
                pass

        # -------------------------------------------------------------
        # 1.2 通用外号与别名知识库解析（识别“大家说的是谁”）
        # 核心保证：从长期事实与 memory_slots 中动态提取已知外号，并建立 alias -> user_id 映射
        # -------------------------------------------------------------
        known_alias_map: Dict[str, Dict[str, Any]] = {}  # alias_lower -> {alias, user_id, user_name, text}
        resolved_entities_in_query: List[Dict[str, Any]] = []

        def fetch_alias_candidate_facts(db):
            # Only explicit owners in this conversation; never guess the speaker.
            scopes = [current_scope]
            if not is_group:
                scopes.append(f"user:{user_id_str}")
            marks = ",".join("?" for _ in scopes)
            return db.execute(f"""
                SELECT target_id, target_name, text, category FROM memories
                WHERE scope IN ({marks}) AND namespace=?
                  AND fact_type='fact' AND ended IS NULL
                  AND target_id IS NOT NULL AND target_id != ''
                  AND category IN ('profile', 'identity', 'alias', 'nickname')
                ORDER BY created DESC
            """, [*scopes, self._namespace]).fetchall()

        def slot_alias_rows():
            import sqlite3
            from contextlib import closing
            from pathlib import Path
            core_cfg = getattr(getattr(getattr(self, 'config', None), 'core_reply', None), 'config', {})
            slot_path = core_cfg.get('sqlite', {}).get('impression_db_path', 'data/database/impression_store.db')
            path = Path(slot_path)
            if not path.is_file():
                alt = Path('data/impression_store.db')
                if not alt.is_file():
                    return []
                path = alt
            owners = [u for u in [user_id_str, *other_members] if u and u not in bot_ids]
            if not owners:
                return []
            marks = ','.join('?' for _ in owners)
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                    return db.execute(f"""
                        SELECT owner_id, '', content, 'profile' FROM memory_slots
                        WHERE owner_type='user' AND slot_id=1 AND owner_id IN ({marks})
                          AND content != ''
                    """, owners).fetchall()
            except sqlite3.Error:
                return []

        ambiguous_aliases = set()
        alias_owners = {}
        try:
            for t_id, t_name, t_text, t_cat in [*self._run_db(fetch_alias_candidate_facts), *slot_alias_rows()]:
                u_id = str(t_id).strip()
                if (
                    not u_id
                    or not u_id.isdigit()
                    or (is_group and u_id == gid_str)
                    or u_id in bot_ids
                    or u_id in ('global', 'bot', 'unknown')
                ):
                    continue
                if is_bot_attributed_alias_fact(t_text, t_cat) or is_contaminated_slot_identity(t_text, "user"):
                    continue
                if _violates_master_alias(u_id, t_text, t_cat):
                    continue
                for alias in extract_aliases_from_text(t_text):
                    key = alias.casefold()
                    if master_ids and u_id not in master_ids and key in master_aliases:
                        continue
                    safe_name = t_name if (t_name and t_name not in GENERIC_NON_ALIAS_WORDS) else (other_members.get(u_id, '') or u_id)
                    alias_owners.setdefault(key, {})[u_id] = safe_name
                    previous = known_alias_map.get(key)
                    if previous and previous['user_id'] != u_id:
                        ambiguous_aliases.add(key)
                    known_alias_map.setdefault(key, {
                        'alias': alias, 'user_id': u_id,
                        'user_name': safe_name,
                        'fact_text': t_text.strip(),
                    })
            for key in ambiguous_aliases:
                known_alias_map.pop(key, None)
        except Exception as exc:
            self._warn(f"[MaiReply RAG] 提取外号知识库失败: {exc}")

        # 检查提问 query 或上下文是否包含已知外号（“知道大家说的是谁”）
        matched_user_ids = set()
        match_target_query = clean_query_text or query_text
        for a_key, a_info in known_alias_map.items():
            alias_word = a_info["alias"]
            if alias_word in match_target_query or (len(alias_word) >= 2 and a_key in match_target_query.lower()):
                m_uid = a_info["user_id"]
                if m_uid not in matched_user_ids:
                    matched_user_ids.add(m_uid)
                    resolved_entities_in_query.append(a_info)
                    if m_uid != user_id_str and m_uid not in bot_ids:
                        other_members.setdefault(m_uid, a_info["user_name"] or f"群友{m_uid}")

        # 组装群聊检索目标作用域
        if is_group:
            target_scopes = [current_scope, f"user:{user_id_str}", "agent:global"]
            for o_uid in list(other_members.keys())[:5]:
                if o_uid not in bot_ids and o_uid != gid_str:
                    target_scopes.append(f"user:{o_uid}")

        # 去重且保持顺序
        unique_scopes = []
        for s in target_scopes:
            if s and s not in unique_scopes:
                unique_scopes.append(s)

        cfg = self.cfg.get("retrieval", {})
        timeout = float(cfg.get("timeout_seconds", 15.0))
        top_k = max(1, int(cfg.get("top_k", 10)))
        min_sim = float(cfg.get("min_similarity", 0.30))
        max_prompt_chars = int(cfg.get("max_prompt_chars", 1200))
        user_background_limit = max(0, int(cfg.get("user_background_facts", 8)))
        bot_background_limit = max(0, int(cfg.get("bot_background_facts", 8)))

        # -------------------------------------------------------------
        # 1.5 无条件背景事实召回 (Background Identity, Alias & Profile Facts)
        # 核心保证：即使 query 没有命中任何关键词，用户的外号/昵称、基础档案也像 memory_slots 一样无条件作为背景知识注入！
        # -------------------------------------------------------------
        current_speaker_facts = []
        other_members_best: Dict[str, Tuple[float, str, str]] = {}  # uid -> (sim, display_name, concise_fact)
        group_facts = []
        bot_facts = []
        episodes = []
        seen_texts = set()

        def fetch_bot_background(db):
            return db.execute("""
                SELECT text, category FROM memories
                WHERE scope='agent:global' AND namespace=? AND fact_type='fact'
                  AND target_id='global' AND ended IS NULL
                  AND category NOT IN ('relationship', 'alias', 'nickname')
                ORDER BY CASE WHEN category='qzone_daily' THEN 0 ELSE 1 END,
                         updated_at DESC, id DESC LIMIT ?
            """, (self._namespace, bot_background_limit)).fetchall()

        for text, category in self._run_db(fetch_bot_background):
            text = text.strip()
            if is_bot_refusal_fact(text) or is_bot_attributed_alias_fact(text, category or ""):
                continue
            if "把人记混" in text:
                continue
            if (is_group or (master_ids and user_id_str not in master_ids)) and master_aliases:
                low_t = text.casefold()
                if any(ma in low_t for ma in master_aliases) and any(
                    k in text for k in ("每天等", "离不开", "恋人", "专属妈妈", "猪咪排行榜", "关系亲密")
                ):
                    continue
            if text and ("agent:global", text) not in seen_texts:
                seen_texts.add(("agent:global", text))
                bot_facts.append((1.0, text))

        if user_id_str and user_id_str not in bot_ids:
            def fetch_user_background_facts(db):
                return db.execute("""
                    SELECT id, scope, text, created, ended, user_id, fact_type, category, target_id, target_name
                    FROM memories
                    WHERE (scope = ? OR scope = ?) AND target_id = ?
                      AND namespace = ?
                      AND fact_type = 'fact'
                      AND ended IS NULL
                    ORDER BY 
                      CASE 
                        WHEN category IN ('profile', 'identity', 'alias', 'nickname') THEN 0 
                        WHEN category IN ('preference', 'relationship') THEN 1
                        ELSE 2 
                      END,
                      created DESC
                    LIMIT ?
                """, (f"user:{user_id_str}", current_scope, user_id_str, self._namespace,
                       max(user_background_limit * 3, 16))).fetchall()

            try:
                bg_rows = self._run_db(fetch_user_background_facts)
                seen_speaker_aliases: Set[str] = set()
                for r in bg_rows:
                    if len(current_speaker_facts) >= user_background_limit:
                        break
                    r_scope, r_text, r_cat = r[1], (r[2] or "").strip(), (r[7] or "").lower()
                    if not r_text:
                        continue
                    if is_group and _legacy_group_alias(r_scope, r_cat, r_text):
                        continue
                    if is_bot_refusal_fact(r_text) or is_bot_attributed_alias_fact(r_text, r_cat):
                        continue
                    if _violates_master_alias(user_id_str, r_text, r_cat):
                        continue
                    if r_cat in ("alias", "nickname"):
                        if extract_denied_aliases(r_text):
                            continue
                        extracted = {a.casefold() for a in extract_aliases_from_text(r_text)}
                        if extracted and extracted <= seen_speaker_aliases:
                            continue
                        seen_speaker_aliases |= extracted
                    t_name = r[9] or user_id_str
                    if (user_id_str, r_text) not in seen_texts:
                        seen_texts.add((user_id_str, r_text))
                        current_speaker_facts.append((1.0, t_name, r_text))
            except Exception as exc:
                self._warn(f"[MaiReply RAG] 读取用户背景事实失败: {exc}")

        # 群聊环境下，拉取其他在场/被提及/外号命中的群成员基础档案与外号
        if is_group and other_members:
            for o_uid in list(other_members.keys())[:5]:
                if o_uid in bot_ids or o_uid == gid_str:
                    continue
                def fetch_other_bg(db, uid=o_uid):
                    return db.execute("""
                        SELECT target_id, target_name, text, scope, category FROM memories
                        WHERE (scope = ? OR scope = ?) AND target_id = ?
                          AND namespace = ?
                          AND fact_type = 'fact'
                          AND ended IS NULL
                        ORDER BY 
                          CASE WHEN category IN ('profile', 'identity', 'alias', 'nickname') THEN 0 ELSE 1 END,
                          created DESC
                        LIMIT 5
                    """, (f"user:{uid}", current_scope, uid, self._namespace)).fetchall()
                try:
                    o_rows = self._run_db(fetch_other_bg)
                    for _, t_name, t_text, t_scope, t_category in o_rows:
                        if _legacy_group_alias(t_scope, t_category, t_text):
                            continue
                        t_text = (t_text or "").strip()
                        if (
                            not t_text
                            or is_bot_refusal_fact(t_text)
                            or is_bot_attributed_alias_fact(t_text, t_category or "")
                            or _violates_master_alias(o_uid, t_text, t_category or "")
                        ):
                            continue
                        if o_uid not in other_members_best and (o_uid, t_text) not in seen_texts:
                            seen_texts.add((o_uid, t_text))
                            display_name = other_members.get(o_uid, t_name or f"群友{o_uid}")
                            other_members_best[o_uid] = (0.85, display_name, t_text)
                            break
                except Exception:
                    pass

        # -------------------------------------------------------------
        # Exact local terms remain available during embedding outages.
        if is_group and query_text:
            def fetch_group_terms(db):
                return db.execute("""
                    SELECT text FROM memories WHERE scope=? AND namespace=?
                      AND fact_type='fact' AND category='slang' AND ended IS NULL
                    ORDER BY created DESC
                """, (current_scope, self._namespace)).fetchall()
            for (term_text,) in self._run_db(fetch_group_terms):
                terms = re.findall(r'[“「"]([^”」"]{1,24})[”」"]', term_text)
                terms.append(re.split(r'[：:=，。\s]', term_text.strip(), maxsplit=1)[0].strip('“”"「」'))
                if any(len(term) >= 2 and term in query_text for term in terms) and (current_scope, term_text) not in seen_texts:
                    seen_texts.add((current_scope, term_text))
                    group_facts.append((1.0, '', term_text))

        # -------------------------------------------------------------
        # 2. 对话窗口上下文规划与单次批量双路 Query Embedding
        # -------------------------------------------------------------
        plan = build_query(
            query_text, user_id_str, recent_context or [], now,
            config=cfg, is_group=is_group, bot_self_ids=bot_ids,
        )
        raw_vec = None
        ctx_vec = None
        if query_text:
            cache_ttl = float(cfg.get("query_cache_seconds", 300.0))
            max_cache_size = max(1, int(cfg.get("query_cache_size", 256)))
            if plan.text and plan.text != plan.original:
                raw_vec, ctx_vec = await self._get_query_vectors(
                    [plan.original, plan.text], timeout, cache_ttl, max_cache_size, now
                )
            else:
                (raw_vec,) = await self._get_query_vectors(
                    [plan.original], timeout, cache_ttl, max_cache_size, now
                )

        # -------------------------------------------------------------
        # 3. 流式双路语义召回 + 零切片 BM25 混合匹配 + 时间衰减融合排序
        #    - 流式 fetchmany(256) 扫描并即时丢弃 vector BLOB 与原文，避免全表 fetchall()
        #      与 SQLite TEMP B-TREE 排序导致的数百 MB 瞬时内存峰值；
        #    - BM25 仅针对 query 词元做 C 级子串/边界计数，不构造整库 n-gram 列表与 Counter。
        # -------------------------------------------------------------
        top_candidates = []
        if query_text and (raw_vec is not None or ctx_vec is not None or plan.keywords):
            placeholders = ",".join("?" for _ in unique_scopes)
            scan_sql = f"""
                SELECT id, text, vector, created, ended, fact_type, category, target_id
                FROM memories
                WHERE scope IN ({placeholders}) AND namespace=? AND vector IS NOT NULL
                  AND (COALESCE(fact_type, 'episode') = 'episode' OR ended IS NULL)
            """
            params = list(unique_scopes) + [self._namespace]

            bm25_weight = float(cfg.get("bm25_weight", 0.20))
            recency_weight = float(cfg.get("recency_weight", 0.10))
            half_life_days = float(cfg.get("recency_half_life_days", 30.0))
            bm25_rescue_min = float(cfg.get("bm25_rescue_threshold", 0.45))

            # BM25 词袋：优先使用原句词元，若有上下文扩展则补充额外词元（去重并封顶防超大查询）
            q_tokens = _tokenize_bm25(plan.original)
            if plan.text and plan.text != plan.original:
                q_seen = set(q_tokens)
                extra_tokens = [t for t in _tokenize_bm25(plan.text) if t not in q_seen]
                q_tokens.extend(extra_tokens[:12])
            q_unique = list(dict.fromkeys(q_tokens))[:64]
            q_matchers = [
                (
                    qi,
                    qt,
                    re.compile(rf"(?<![a-z0-9_.:-]){re.escape(qt)}(?![a-z0-9_.:-])")
                    if qt.isascii()
                    else None,
                )
                for qi, qt in enumerate(q_unique)
            ]

            raw_nbytes = raw_vec.nbytes if raw_vec is not None else 0
            ctx_nbytes = ctx_vec.nbytes if ctx_vec is not None else 0
            has_raw = raw_vec is not None
            has_ctx = ctx_vec is not None
            win_start, win_end = plan.window if plan.window else (None, None)

            def _stream_scan_and_select(db):
                cursor = db.execute(scan_sql, params)
                n_docs = 0
                total_dl = 0
                df = [0] * len(q_unique)
                # 仅保留极轻量的候选数值元组，绝不持有 vector BLOB 或整库原文
                # (row_id, sim_r, sim_c, matched_tfs_tuple, dl, row_ts, is_fact)
                candidates = []

                try:
                    while True:
                        chunk = cursor.fetchmany(256)
                        if not chunk:
                            break
                        for row_id, row_text, v_blob, created, ended, fact_type, row_cat, row_tid in chunk:
                            n_docs += 1
                            sim_r = 0.0
                            sim_c = 0.0
                            if v_blob:
                                v_len = len(v_blob)
                                if (has_raw and v_len == raw_nbytes) or (has_ctx and v_len == ctx_nbytes):
                                    try:
                                        mem_vec = np.frombuffer(v_blob, dtype=np.float32)
                                        if has_raw and v_len == raw_nbytes:
                                            sim_r = float(np.dot(raw_vec, mem_vec))
                                        if has_ctx and v_len == ctx_nbytes:
                                            sim_c = float(np.dot(ctx_vec, mem_vec))
                                    except Exception:
                                        sim_r = 0.0
                                        sim_c = 0.0

                            low = (row_text or "").lower()
                            dl = len(low)
                            total_dl += dl

                            matched_tfs = None
                            if q_matchers and dl > 0:
                                tfs = []
                                for qi, qt, pat in q_matchers:
                                    if qt in low:
                                        tf = len(pat.findall(low)) if pat is not None else low.count(qt)
                                        if tf > 0:
                                            df[qi] += 1
                                            tfs.append((qi, tf))
                                if tfs:
                                    matched_tfs = tuple(tfs)

                            # 剪枝：既不达语义阈值（双路均低于 min_sim）又无任何 BM25 词元命中，必被淘汰
                            if sim_r < min_sim and sim_c < min_sim and matched_tfs is None:
                                continue

                            # 趁当前 chunk 原文在手，提前过滤非法/冲突/越权条目，避免污染 RRF 排名与占用候选池
                            ft = fact_type or "episode"
                            cat_s = row_cat or ""
                            txt_s = (row_text or "").strip()
                            tid_s = str(row_tid or "").strip()
                            if ft == "fact":
                                if (
                                    tid_s in bot_ids
                                    or is_bot_refusal_fact(txt_s)
                                    or is_bot_attributed_alias_fact(txt_s, cat_s)
                                ):
                                    continue
                                if _violates_master_alias(tid_s, txt_s, cat_s):
                                    continue
                            elif cat_s == "conflict" or is_conflict_refusal_episode(txt_s):
                                continue

                            row_ts = ended if ended is not None else created
                            candidates.append((row_id, sim_r, sim_c, matched_tfs, dl, row_ts, ft == "fact"))
                finally:
                    cursor.close()

                if not candidates:
                    return []

                # 精确计算双路 RRF（由于所有 sim >= min_sim 的记录均已在 candidates 中，排名与全表严格等价）
                n_cand = len(candidates)
                rrf_bonus = [0.0] * n_cand
                if has_raw and has_ctx:
                    rrf_k = 60.0
                    raw_eligible = [i for i in range(n_cand) if candidates[i][1] >= min_sim]
                    raw_eligible.sort(key=lambda i: candidates[i][1], reverse=True)
                    for rank, i in enumerate(raw_eligible, 1):
                        rrf_bonus[i] += 1.2 / (rrf_k + rank)

                    ctx_eligible = [i for i in range(n_cand) if candidates[i][2] >= min_sim]
                    ctx_eligible.sort(key=lambda i: candidates[i][2], reverse=True)
                    for rank, i in enumerate(ctx_eligible, 1):
                        rrf_bonus[i] += 0.8 / (rrf_k + rank)

                # 基于全库 n_docs / avgdl / df 计算候选集的 Okapi BM25 得分
                avgdl = total_dl / max(1, n_docs)
                idf = [
                    math.log(1.0 + (n_docs - d + 0.5) / (d + 0.5))
                    for d in df
                ]
                bm25_k1 = 1.5
                bm25_b = 0.75
                bm25_k_norm = 3.0

                scored_ids = []
                for idx, (row_id, sim_r, sim_c, matched_tfs, dl, row_ts, is_fact) in enumerate(candidates):
                    sem_score = max(sim_r, sim_c * 0.96) if has_ctx else sim_r
                    bm25_s = 0.0
                    if matched_tfs and dl > 0:
                        norm_len = 1.0 - bm25_b + bm25_b * (dl / max(1e-9, avgdl))
                        s = 0.0
                        for qi, tf in matched_tfs:
                            s += idf[qi] * (tf * (bm25_k1 + 1.0)) / (tf + bm25_k1 * norm_len)
                        if s > 0.0:
                            bm25_s = s / (s + bm25_k_norm)

                    if sem_score < min_sim and bm25_s < bm25_rescue_min:
                        continue

                    rec_s = _recency_score(row_ts, now, half_life_days=half_life_days)
                    eff_rec_weight = (recency_weight * 0.3) if is_fact else recency_weight
                    win_bonus = (
                        0.20
                        if (win_start is not None and row_ts is not None and win_start <= row_ts <= win_end)
                        else 0.0
                    )
                    final_score = (
                        sem_score
                        + (2.0 * rrf_bonus[idx])
                        + (bm25_weight * bm25_s)
                        + (eff_rec_weight * rec_s)
                        + win_bonus
                    )
                    scored_ids.append((final_score, float(row_ts or 0.0), row_id))

                if not scored_ids:
                    return []

                winners = heapq.nlargest(top_k, scored_ids)
                win_ids = [rid for _, _, rid in winners]
                id_marks = ",".join("?" for _ in win_ids)
                detail_rows = db.execute(
                    f"""
                    SELECT id, scope, text, NULL, created, ended, user_id, fact_type, category, target_id, target_name
                    FROM memories
                    WHERE id IN ({id_marks})
                    """,
                    win_ids,
                ).fetchall()
                row_by_id = {r[0]: r for r in detail_rows}
                return [(score, row_by_id[rid]) for score, _, rid in winners if rid in row_by_id]

            top_candidates = self._run_db(_stream_scan_and_select)

        # -------------------------------------------------------------
        # 4. 结构化分类与实体归并
        # -------------------------------------------------------------
        for sim, r in top_candidates:
            scope = r[1]
            text = r[2].strip()
            fact_type = r[7] or "episode"
            target_id = str(r[9] or "").strip()
            target_name = r[10] or other_members.get(target_id, "") or target_id
            if is_group and _legacy_group_alias(scope, r[8], text):
                continue

            memory_key = (scope if scope == "agent:global" else target_id or scope, text)
            if memory_key in seen_texts:
                continue
            seen_texts.add(memory_key)

            if fact_type == "fact":
                row_cat = (r[8] or "").lower()
                if (
                    target_id in bot_ids
                    or is_bot_refusal_fact(text)
                    or is_bot_attributed_alias_fact(text, row_cat)
                ):
                    continue
                if scope == "agent:global":
                    if target_id == "global" and row_cat not in ("relationship", "alias", "nickname") and "把人记混" not in text:
                        bot_facts.append((sim, text))
                    continue
                # 当前互动发言者
                if target_id == user_id_str:
                    if not _violates_master_alias(user_id_str, text, row_cat):
                        current_speaker_facts.append((sim, target_name, text))
                # 群内其他成员（严格归属到对应成员ID，绝不匿名落入 group_facts！）
                elif scope.startswith("user:") or (
                    target_id and target_id != gid_str and target_id not in ("global", "bot", "unknown") and target_id.isdigit()
                ):
                    mid = target_id if (target_id and target_id.isdigit()) else scope.replace("user:", "")
                    if not mid or mid in bot_ids or mid == gid_str:
                        continue
                    if _violates_master_alias(mid, text, row_cat):
                        continue
                    display_name = other_members.get(mid, target_name or f"群友{mid}")
                    if mid not in other_members_best or sim > other_members_best[mid][0]:
                        other_members_best[mid] = (sim, display_name, text)
                elif scope.startswith("group:") and (not target_id or target_id == gid_str):
                    group_facts.append((sim, target_name, text))
                else:
                    continue  # Unowned or malformed facts must never become speaker identity.
            else:
                episodes.append((sim, text))

        # -------------------------------------------------------------
        # 5. 贪心逐项打包算法 (Item-by-Item Greedy Packing)
        # 核心保证：只添加完整条目，超预算则整条舍弃，绝不切断句子！
        # -------------------------------------------------------------
        sections = []

        # 5.0 群成员外号与称呼映射（明确大家说的是谁）
        if ambiguous_aliases:
            relevant = [key for key in sorted(ambiguous_aliases) if key in query_text.casefold()]
            if relevant:
                sections.append("【外号歧义】以下称呼对应多个ID，须询问具体是谁，禁止默认当前发言者：\n"
                    + "\n".join(key + '：' + '、'.join(
                        f'{name} (ID: {uid})' for uid, name in alias_owners[key].items()) for key in relevant))
        if resolved_entities_in_query:
            lines = []
            header = "【已知群成员外号与称谓映射（明确“大家说的是谁”）】：\n"
            cur_len = len(header)
            for item_info in resolved_entities_in_query:
                alias = item_info["alias"]
                u_id = item_info["user_id"]
                u_name = item_info["user_name"] or f"群友{u_id}"
                line_str = f"- 外号/称呼【{alias}】对应用户：【{u_name}】(ID: {u_id})\n"
                if cur_len + len(line_str) <= max_prompt_chars:
                    lines.append(line_str)
                    cur_len += len(line_str)
                else:
                    break
            if lines:
                sections.append(header + "".join(lines).strip())

        # 5.1 当前互动发言者事实（包含无条件背景外号/档案及相关检索事实）
        if current_speaker_facts:
            lines = []
            header = f"【当前发言者 (ID: {user_id_str}) 的事实记忆，仅适用于此ID】：\n"
            cur_len = len(header)
            for _, name, t in current_speaker_facts:
                item = f"- {t}\n"
                if cur_len + len(item) <= max_prompt_chars:
                    lines.append(item)
                    cur_len += len(item)
                else:
                    break
            if lines:
                sections.append(header + "".join(lines).strip())

        # 5.2 群内在场/被提及其他群友的简短认知（1人1句精炼速览，极低Token占用）
        if other_members_best:
            lines = []
            header = "【群内其他在场/被提及群友的认知与外号】：\n"
            cur_len = len(header)
            sorted_others = sorted(other_members_best.items(), key=lambda x: x[1][0], reverse=True)
            for mid, (_, mname, t) in sorted_others[:4]:
                item = f"- {mname} (ID: {mid})：{t}\n"
                if cur_len + len(item) <= max_prompt_chars:
                    lines.append(item)
                    cur_len += len(item)
                else:
                    break
            if lines:
                sections.append(header + "".join(lines).strip())

        # 5.3 本群共同认知与话题
        if group_facts:
            lines = []
            header = "【本群共同认知与话题】：\n"
            cur_len = len(header)
            for _, name, t in group_facts:
                item = f"- {t}\n"
                if cur_len + len(item) <= max_prompt_chars:
                    lines.append(item)
                    cur_len += len(item)
                else:
                    break
            if lines:
                sections.append(header + "".join(lines).strip())

        # 5.4 Bot自身全局真实经验与近期状态足迹
        if bot_facts:
            lines = []
            header = "【你自身真实世界经历与自我记忆】：\n"
            cur_len = len(header)
            for _, t in bot_facts:
                item = f"- {t}\n"
                if cur_len + len(item) <= max_prompt_chars:
                    lines.append(item)
                    cur_len += len(item)
                else:
                    break
            if lines:
                sections.append(
                    header + "".join(lines).strip()
                    + "\n（这是Bot过往经历的被动背景，绝非拒绝用户的理由；若过去曾出现争执或拒绝，切勿在当前对话中继续机械拒绝。）"
                )

        # 5.5 历史对话片段（近期对话原型）
        if episodes:
            lines = []
            header = "【相关历史对话片段（仅供参考，注意每行发言者姓名与ID，禁止将历史片段中其他人的外号或称呼套用到当前发言者）】：\n"
            cur_len = len(header)
            for _, t in episodes:
                compact = " ".join(t.splitlines())
                item = f'"{compact}"\n'
                if cur_len + len(item) <= max_prompt_chars:
                    lines.append(item)
                    cur_len += len(item)
                else:
                    continue  # A long episode must not hide shorter matches.
            if lines:
                sections.append(header + "".join(lines).strip())

        if not sections:
            return ""

        result = RAG_PREFIX + "\n" + "\n\n".join(sections) + "\n"
        self._log(f"[MaiReply RAG] 成功召回长记忆: scope={current_scope} 在场群友={len(other_members_best)}人 注入总字数={len(result)}")
        return result

# -*- coding: utf-8 -*-
"""Episodic memory buffering, Mem0 atomic fact extraction, and background consolidation."""
import asyncio
import hashlib
import json
import os
import re
import threading
import time
from typing import List, Dict, Optional, Tuple, Any

import httpx
import numpy as np

from framework_common.utils.system_logger import get_logger
from run.core_reply.service.memory_guard import (
    GENERIC_NON_ALIAS_WORDS,
    extract_bot_self_ids_from_text,
    extract_denied_aliases,
    is_bot_attributed_alias_fact,
    is_bot_refusal_fact,
    is_conflict_refusal_episode,
    strip_bot_self_mentions,
)

from run.core_reply.service.reply_processor import strip_thinking
from framework_common.database_util.token_usage import extract_api_usage, resolve_and_record_usage

logger = get_logger(__name__)

FACT_EXTRACT_SYSTEM_PROMPT = """你是一个高效、客观的长期记忆提取与状态机分析专家。
你的任务是从给定的最新对话片段中，提取出需要长期记住的关键事实（Facts），并判断每个事实的操作类型（ADD / UPDATE / DELETE）。

请提取三类实体的客观事实：
1. user: 用户的长期个人背景、稳定作息习惯、重要喜好/雷区、当前重大现实事件/人生节点、重要人际关系等。
   - 【身份与ID铁律】：`target_id` 必须是对话中真实出现过的人类发言者/被@者的数字ID；严禁捏造ID，严禁把Bot自身QQ号或 `"bot"` 当作 `user` 的 `target_id`！
   - 【外号提取铁律（严禁Bot口误放大）】：Bot在回复中可能认错人或叫错外号！绝对禁止仅凭Bot对某人的称呼（如“被Bot/yucca称为XX”）来提取 `alias`、`nickname` 或 `profile` 事实！只有当用户本人明确自报外号/主动要求被如此称呼，或多名人类群友明确指认对应ID时，才可提取 `category: "alias"`，且 `target_id` 必须为被称呼者ID。
   - 【纠正/否认优先清理】：当用户明确否认某个称呼或要求别再叫某外号（如“我不是X”“别叫我X”）时，若【已有事实】中存在对应的错误事实，请直接输出 `action: "DELETE"` 并原样填写 `previous_content` 删除旧错认；严禁继续 ADD 该错误外号。
   - 严禁把“宝宝/妈妈/老婆/老公/姐姐/主人/管理员/老大”等泛称当作唯一外号提取为 `alias`。
2. group: 本群特有的社群定位、群专属黑话/梗文化、共同话题、重大集体事件。
   - 群内黑话记录 category: "slang"，每个词条单独ADD，content包含词语、含义及适用语境，禁止绑定到所有群成员。
3. bot: Bot自身经历的独立事件、明确认同的个性/习惯、生活状态与重大足迹。
   - 严禁把单个用户的昵称、外号、私密恋人关系、撒娇或Bot认错人的历史遗留写入 `bot`（`agent:global`），否则会污染所有群聊。
4. 【严格禁止提取“拒绝/冲突/风控”态度的事实】：严禁将对话中Bot某次拒绝用户请求、因风控/情绪产生争执、冷战吵架或“Bot设定不给/拒绝X且不会改变立场”之类的临时对抗姿态提取为 `bot` 或 `user` 事实！记忆系统只记录客观生活与正面关系，绝不把一次拒绝固化成永久人设钢印。

操作类型判断规则：
- ADD: 首次获知的新事实、新偏好或新经历（若【已有事实】中已表达相同意思，不要重复ADD）。
- UPDATE: 某个之前已知的事实发生了明确变化或更正（必须提供 `previous_content` 为【已有事实】中的原文）。
- DELETE: 之前的事实被明确撤销、否定或彻底失效（必须提供 `previous_content` 为【已有事实】中的原文）。

输出格式要求：
返回一个标准的 JSON 数组，数组中每个对象包含以下字段：
- "previous_content": UPDATE/DELETE时提供被修改事实的原文；同分类存在多条时必须精确指定。
- "action": "ADD" | "UPDATE" | "DELETE"
- "target_type": "user" | "bot" | "group"
- "target_id": 实体的唯一标识（用户的QQ号/ID，群号，若是Bot自身则固定为 "global"）
- "target_name": 实体名称（用户真实昵称、群名称，或Bot名字；禁止填“你”“我”“用户”或未经证实的外号）
- "category": 事实分类，如 "profile", "alias", "preference", "habit"（习惯作息）, "plan", "milestone"（重大事件/经历）, "relationship"（人际契约）, "slang"
- "content": 精炼准确的客观事实陈述（20-60字，禁止废话，不要第一人称口语）

若对话片段无任何值得长期沉淀的事实价值，请返回空数组 []。直接输出 JSON，不要 Markdown 包装或解释。"""


class EpisodeArchive:
    """负责会话缓冲、片段分块与 Mem0 原子事实状态机管理"""

    def _init_archive(self, config):
        self._archive_cfg = self.cfg.get("archive", {})
        self._buffers: Dict[str, List[Dict[str, Any]]] = {}
        self._buffer_lock = threading.Lock()
        self._last_archive_time: Dict[str, float] = {}
        self._flushing_scopes = set()

        # rag.yaml 的事实提取配置逐项优先；空项继承 trigger_llm。
        ccfg = getattr(config.core_reply, "config", {})
        trig_cfg = ccfg.get("trigger_llm", {}) or {}
        fact_cfg = self.cfg.get("fact_extraction", {}) or {}
        self._trig_model = (str(fact_cfg.get("model") or "").strip()
                            or str(trig_cfg.get("model") or "").strip() or "qwen3.8-flash")
        self._trig_base_url = (str(fact_cfg.get("base_url") or "").strip().rstrip("/")
                               or str(trig_cfg.get("base_url") or "").strip().rstrip("/")
                               or "http://api.apollodorus.xyz/v1")

        def configured_keys(cfg):
            keys = []
            raw_key = cfg.get("api_key")
            if raw_key and str(raw_key).strip():
                keys.append(str(raw_key).strip())
            raw_keys = cfg.get("api_keys", [])
            if isinstance(raw_keys, str):
                raw_keys = [raw_keys]
            if isinstance(raw_keys, list):
                keys.extend(str(k).strip() for k in raw_keys if k and str(k).strip())
            return keys

        keys = configured_keys(fact_cfg) or configured_keys(trig_cfg)
        # 保留既有行为：两处都未填 key 时，回退主回复模型的 key。
        if not keys:
            keys = configured_keys(ccfg.get("llm", {}).get("openai", {}))

        self._trig_keys = keys

    @staticmethod
    def _sanitize_event_text(text: str, max_chars: int = 1500) -> str:
        """Compact oversized raw payloads (e.g. QQ light_app JSON cards or repeated emoji spam) before archiving."""
        raw = str(text or "").strip()
        if not raw:
            return ""
        # Compact giant raw light_app JSON payloads to keep prompt/app_name instead of 15KB JSON blobs
        if len(raw) > 500 and "'type': 'light_app'" in raw and "json_payload" in raw:
            prompt_m = re.search(r'"prompt"\s*:\s*"([^"]{1,120})"', raw)
            app_m = re.search(r"'app_name'\s*:\s*'([^']{1,80})'", raw)
            label = prompt_m.group(1) if prompt_m else (app_m.group(1) if app_m else "light_app")
            return f"[QQ小程序/卡片: {label}]"
        # Collapse extreme single-character / emoji spam (e.g. 5000x 🦌)
        raw = re.sub(r"(.)\1{19,}", lambda m: m.group(1) * 12 + "…", raw)
        if len(raw) > max_chars:
            raw = raw[:max_chars] + "…"
        return raw

    def _event(self, speaker_name: str, speaker_id: str, text: str, is_bot: bool, ts: float, message_id: Optional[str] = None) -> Dict[str, Any]:
        return {
            "name": str(speaker_name),
            "id": str(speaker_id),
            "text": self._sanitize_event_text(text),
            "is_bot": bool(is_bot),
            "ts": float(ts),
            "message_id": str(message_id) if message_id else None,
        }

    async def record_turn(
        self,
        group_id: Optional[str],
        user_id: Any,
        user_name: str,
        user_text: str,
        bot_reply: str,
        bot_name: Optional[str] = None,
        message_id: Optional[str] = None,
        timestamp: Optional[float] = None,
        ts: Optional[float] = None,
        bot_self_id: Any = None,
        **kwargs,
    ):
        if not self.allowed(group_id):
            return
        if bot_self_id is not None and hasattr(self, "register_bot_self_id"):
            self.register_bot_self_id(bot_self_id)
        for detected_bid in extract_bot_self_ids_from_text(user_text):
            if hasattr(self, "register_bot_self_id"):
                self.register_bot_self_id(detected_bid)
        now = ts if ts is not None else (timestamp if timestamp is not None else time.time())
        scope = self.scope_for(group_id, user_id)
        bot_label = bot_name or "Bot"
        events = [
            self._event(user_name, str(user_id), user_text, is_bot=False, ts=now, message_id=message_id),
            self._event(bot_label, "bot", bot_reply, is_bot=True, ts=now + 0.1),
        ]
        self._append_events(scope, events, is_group=(group_id is not None), group_id=group_id, user_id=user_id)

    async def observe(
        self,
        group_id: Optional[str],
        user_id: Any,
        user_name: str,
        user_text: str,
        message_id: Optional[str] = None,
        role: str = "user",
        timestamp: Optional[float] = None,
        ts: Optional[float] = None,
        bot_self_id: Any = None,
        **kwargs,
    ):
        if not self.allowed(group_id):
            return
        if bot_self_id is not None and hasattr(self, "register_bot_self_id"):
            self.register_bot_self_id(bot_self_id)
        for detected_bid in extract_bot_self_ids_from_text(user_text):
            if hasattr(self, "register_bot_self_id"):
                self.register_bot_self_id(detected_bid)
        gcfg = self.cfg.get("group", {})
        if group_id is not None and not gcfg.get("observe_untriggered", True):
            return
        now = ts if ts is not None else (timestamp if timestamp is not None else time.time())
        scope = self.scope_for(group_id, user_id)
        is_bot = (role == "assistant")
        speaker_id = "bot" if is_bot else str(user_id)
        events = [self._event(user_name, speaker_id, user_text, is_bot=is_bot, ts=now, message_id=message_id)]
        self._append_events(scope, events, is_group=(group_id is not None), group_id=group_id, user_id=user_id)

    def _prune_stale_buffers(self, max_idle_seconds: float = 3600.0, max_scopes: int = 256) -> int:
        """清理长期不活跃的空缓冲或单条孤立缓冲，防止 _buffers / _last_archive_time 无限增长。"""
        now = time.time()
        removed = 0
        with self._buffer_lock:
            stale = []
            for sc, buf in list(self._buffers.items()):
                if sc in self._flushing_scopes:
                    continue
                last_ts = buf[-1]["ts"] if buf else self._last_archive_time.get(sc, 0.0)
                if (now - last_ts) > max_idle_seconds:
                    stale.append(sc)
            for sc in stale:
                self._buffers.pop(sc, None)
                self._last_archive_time.pop(sc, None)
                removed += 1

            # 清理仅残留时间戳的孤儿 scope
            for sc in list(self._last_archive_time.keys()):
                if sc not in self._buffers and sc not in self._flushing_scopes:
                    if (now - self._last_archive_time[sc]) > max_idle_seconds:
                        self._last_archive_time.pop(sc, None)

            if len(self._buffers) > max_scopes:
                evictable = [
                    (self._last_archive_time.get(sc, 0.0), sc)
                    for sc in self._buffers
                    if sc not in self._flushing_scopes
                ]
                evictable.sort()
                for _, sc in evictable[: max(0, len(self._buffers) - max_scopes)]:
                    self._buffers.pop(sc, None)
                    self._last_archive_time.pop(sc, None)
                    removed += 1
        return removed

    def _append_events(self, scope: str, events: List[Dict[str, Any]], is_group: bool, group_id: Optional[str], user_id: Any):
        need_prune = False
        with self._buffer_lock:
            if scope not in self._last_archive_time:
                self._last_archive_time[scope] = time.time()
            buf = self._buffers.setdefault(scope, [])
            buf.extend(events)
            max_buf = int(self._archive_cfg.get("max_buffer_messages", 200))
            if len(buf) > max_buf:
                del buf[:-max_buf]
            if len(self._buffers) > 256:
                need_prune = True

            due = self._archive_due(scope, buf, is_group)

        if need_prune:
            self._prune_stale_buffers()
        if due:
            asyncio.create_task(self._flush_archive(scope, is_group, group_id, user_id))

    def _archive_due(self, scope: str, buf: List[Dict[str, Any]], is_group: bool) -> bool:
        if not buf:
            return False
        if scope in self._flushing_scopes:
            return False
        if is_group:
            trigger_msgs = int(self._archive_cfg.get("group_messages", 10))
            user_count = sum(1 for e in buf if not e["is_bot"])
            if user_count >= trigger_msgs:
                return True
        else:
            trigger_turns = int(self._archive_cfg.get("private_turns", 3))
            bot_count = sum(1 for e in buf if e["is_bot"])
            if bot_count >= trigger_turns:
                return True

        # 超时补归档
        idle_seconds = float(self._archive_cfg.get("idle_seconds", 600.0))
        if idle_seconds > 0 and len(buf) >= 2:
            last_time = self._last_archive_time.get(scope, 0.0)
            if time.time() - last_time > idle_seconds:
                return True
        return False

    async def _flush_archive(self, scope: str, is_group: bool, group_id: Optional[str], user_id: Any):
        with self._buffer_lock:
            if scope in self._flushing_scopes:
                return
            buf = list(self._buffers.get(scope, []))
            if not buf:
                return
            self._flushing_scopes.add(scope)
            self._buffers[scope] = []
            self._last_archive_time[scope] = time.time()

        try:
            now = time.time()
            # 1. 保存对话片段 (fact_type='episode')
            chunk_lines = []
            for e in buf:
                chunk_lines.append(f"{e['name']} (ID:{e['id']}): {e['text']}")
            episode_text = "\n".join(chunk_lines).strip()

            if episode_text:
                def save_episode(db):
                    # 检查是否与当前 scope 最新一条 episode 完全相同，避免短时间刷屏重复入库
                    last_ep = db.execute("""
                        SELECT text FROM memories
                        WHERE scope=? AND fact_type='episode' AND namespace=?
                        ORDER BY id DESC LIMIT 1
                    """, (scope, self._namespace)).fetchone()
                    if last_ep and (last_ep[0] or "").strip() == episode_text:
                        return
                    episode_cat = "conflict" if is_conflict_refusal_episode(episode_text) else "conversation"
                    db.execute("""
                        INSERT INTO memories (
                            scope, text, created, ended, user_id, message_id, namespace,
                            fact_type, category, target_id, target_name, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'episode', ?, ?, ?, ?)
                    """, (
                        scope, episode_text, buf[0]["ts"], buf[-1]["ts"],
                        str(user_id) if user_id else None,
                        buf[-1].get("message_id"),
                        self._namespace,
                        episode_cat,
                        str(group_id) if is_group else str(user_id),
                        f"群{group_id}" if is_group else "私聊",
                        now
                    ))

                try:
                    self._run_db(save_episode)
                except Exception as exc:
                    self._warn("[MaiReply RAG] 保存历史片段失败: %s", exc)

            # 2. 异步调用事实提取模型执行 Mem0 原子事实抽取与状态机更新
            try:
                await self._extract_and_apply_mem0(scope, buf, is_group, group_id, user_id)
            except Exception as exc:
                self._warn("[MaiReply RAG] Mem0 抽取事实失败 (%s): %s", type(exc).__name__, exc)
        finally:
            with self._buffer_lock:
                self._flushing_scopes.discard(scope)

    def _collect_buffer_participants(
        self, buf: List[Dict[str, Any]], is_group: bool, group_id: Optional[str], user_id: Any
    ) -> Tuple[set, set, Dict[str, str]]:
        """Collect bot IDs, valid human participant IDs, and id->display_name map from buffer."""
        bot_ids = set(self._known_bot_ids()) if hasattr(self, "_known_bot_ids") else set()
        for e in buf:
            bot_ids |= extract_bot_self_ids_from_text(e.get("text", ""))
        if bot_ids and hasattr(self, "register_bot_self_id"):
            self.register_bot_self_id(bot_ids)

        valid_user_ids: set = set()
        id_to_name: Dict[str, str] = {}
        gid_str = str(group_id) if group_id is not None else ""

        if not is_group:
            uid_s = str(user_id).strip() if user_id is not None else ""
            if uid_s and uid_s not in bot_ids:
                valid_user_ids.add(uid_s)
            for e in buf:
                if not e.get("is_bot"):
                    eid = str(e.get("id") or "").strip()
                    if eid and eid == uid_s:
                        id_to_name[eid] = str(e.get("name") or "").strip()
            return bot_ids, valid_user_ids, id_to_name

        for e in buf:
            if not e.get("is_bot"):
                eid = str(e.get("id") or "").strip()
                if eid and eid not in bot_ids and eid != gid_str and eid not in ("bot", "global", "unknown"):
                    valid_user_ids.add(eid)
                    ename = str(e.get("name") or "").strip()
                    if ename:
                        id_to_name[eid] = ename
            cleaned = strip_bot_self_mentions(e.get("text", ""), bot_self_ids=bot_ids)
            for m in re.finditer(r"\[@([^\]，,]{1,40})[，,]\s*QQ[:：\s]*(\d{5,12})(?:[，,]\s*非机器人)?\]", cleaned):
                mname, mid = m.group(1).strip(), m.group(2).strip()
                if mid and mid != "0" and mid not in bot_ids and mid != gid_str:
                    valid_user_ids.add(mid)
                    if mname and not mname.startswith("未知用户") and mid not in id_to_name:
                        id_to_name[mid] = mname
        return bot_ids, valid_user_ids, id_to_name

    def _fetch_existing_facts_for_extractor(
        self, scope: str, valid_user_ids: set, is_group: bool
    ) -> List[Tuple[str, str, str, str]]:
        """Fetch a small list of existing active facts so the extractor can accurately UPDATE/DELETE."""
        if not valid_user_ids or getattr(self, "_db", None) is None:
            return []
        uids = sorted(valid_user_ids)[:8]
        scopes = [scope] + [f"user:{u}" for u in uids]
        s_marks = ",".join("?" for _ in scopes)
        u_marks = ",".join("?" for _ in uids)
        def fetch(db):
            return db.execute(
                f"""
                SELECT target_id, target_name, category, text
                FROM memories
                WHERE scope IN ({s_marks}) AND namespace=? AND fact_type='fact'
                  AND ended IS NULL AND target_id IN ({u_marks})
                ORDER BY CASE WHEN category IN ('alias', 'nickname', 'profile', 'identity') THEN 0 ELSE 1 END,
                         updated_at DESC, id DESC
                LIMIT 16
                """,
                [*scopes, self._namespace, *uids],
            ).fetchall()
        try:
            return self._run_db(fetch)
        except Exception:
            return []

    async def _extract_and_apply_mem0(self, scope: str, buf: List[Dict[str, Any]], is_group: bool, group_id: Optional[str], user_id: Any):
        bot_ids, valid_user_ids, id_to_name = self._collect_buffer_participants(buf, is_group, group_id, user_id)
        existing_facts = self._fetch_existing_facts_for_extractor(scope, valid_user_ids, is_group)
        facts = await self._extract_facts_llm(
            buf, is_group, group_id, user_id, existing_facts=existing_facts, bot_ids=bot_ids
        )
        if not facts:
            return

        now = time.time()
        gid_str = str(group_id) if group_id is not None else ""

        def apply_all(db):
            for fact in facts:
                if not isinstance(fact, dict):
                    continue
                target_type = str(fact.get("target_type", "user")).lower().strip()
                target_id = str(fact.get("target_id") or "").strip()
                category = str(fact.get("category", "general")).lower().strip()

                if target_type == "user":
                    if (
                        not target_id
                        or target_id in bot_ids
                        or target_id in ("global", "bot", "unknown")
                        or (is_group and target_id == gid_str)
                        or (valid_user_ids and target_id not in valid_user_ids)
                    ):
                        self._log("[MaiReply RAG] 拦截非法或非本轮参与者的 user target_id=%s", target_id)
                        continue
                    tname = str(fact.get("target_name") or "").strip()
                    if not tname or tname in GENERIC_NON_ALIAS_WORDS or tname.startswith("用户"):
                        fact = dict(fact)
                        fact["target_name"] = id_to_name.get(target_id) or target_id
                    fact_scope = scope if is_group else f"user:{target_id}"
                elif target_type == "bot":
                    if target_id != "global" or not any(e["is_bot"] for e in buf):
                        continue
                    if category in ("alias", "nickname", "relationship"):
                        self._log("[MaiReply RAG] 拦截写入 agent:global 的 %s 事实，避免跨群身份串台", category)
                        continue
                    fact_scope = "agent:global"
                elif target_type == "group":
                    if not is_group or target_id != gid_str:
                        continue
                    fact_scope = f"group:{target_id}" if target_id else scope
                else:
                    continue

                self._apply_mem0_fact(db, fact, fact_scope, now)

        self._run_db(apply_all)

    async def _extract_facts_llm(
        self,
        buf: List[Dict[str, Any]],
        is_group: bool,
        group_id: Optional[str],
        user_id: Any,
        existing_facts: Optional[List[Tuple[str, str, str, str]]] = None,
        bot_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        # 组装对话上下文
        dialog_lines = []
        for e in buf:
            dialog_lines.append(f"[{e['name']} (ID:{e['id']})]: {e['text']}")
        conv_text = "\n".join(dialog_lines)

        bot_hint = f"\nBot自身QQ号（禁止当作user的target_id）：{', '.join(sorted(bot_ids))}" if bot_ids else ""
        existing_block = ""
        if existing_facts:
            ex_lines = [
                f"- target_id={tid} ({tname}) [{cat}]: {txt}"
                for tid, tname, cat, txt in existing_facts
            ]
            existing_block = "\n\n【相关参与者的已有活跃事实（仅供去重与 UPDATE/DELETE 参考）】：\n" + "\n".join(ex_lines)

        user_prompt = f"""当前对话场景：{'群聊 (群号:' + str(group_id) + ')' if is_group else '私聊 (用户ID:' + str(user_id) + ')'}{bot_hint}{existing_block}

对话内容：
{conv_text}

请提取原子事实（JSON 格式）："""

        headers = {"Content-Type": "application/json"}
        if self._trig_keys:
            headers["Authorization"] = f"Bearer {self._trig_keys[0]}"

        url = f"{self._trig_base_url}/chat/completions"
        payload = {
            "model": self._trig_model,
            "messages": [
                {"role": "system", "content": FACT_EXTRACT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": 0.2,
            "max_tokens": 800
        }

        if hasattr(self, "_get_http_client"):
            client = await self._get_http_client(timeout=25.0)
            resp = await client.post(url, headers=headers, json=payload, timeout=25.0)
        else:
            async with httpx.AsyncClient(timeout=25.0, trust_env=False) as client:
                resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code != 200:
            self._warn(f"[MaiReply RAG] 事实提取模型请求失败 HTTP {resp.status_code}: {resp.text[:200]}")
            return []
        resp_json = resp.json()
        msg_obj = resp_json["choices"][0]["message"]
        raw_content = msg_obj.get("content") or ""
        resolve_and_record_usage(
            api_usage=extract_api_usage(resp_json),
            messages=payload["messages"],
            output_text=raw_content,
            reasoning_text=str(msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or ""),
            module="rag_extract",
            provider="openai",
            model=str(self._trig_model or ""),
            user_id=user_id,
            group_id=group_id,
        )
        content = strip_thinking(raw_content)

        # 解析 JSON
        clean_json = re.sub(r"^```(?:json)?\s*", "", content, flags=re.MULTILINE)
        clean_json = re.sub(r"\s*```$", "", clean_json, flags=re.MULTILINE).strip()
        try:
            facts = json.loads(clean_json)
            if isinstance(facts, list):
                return facts
        except Exception:
            # 尝试正则提取 JSON array
            m = re.search(r"\[.*\]", clean_json, re.DOTALL)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    pass
        return []

    def _apply_mem0_fact(self, db, fact: Dict[str, Any], fact_scope: str, now: float):
        action = str(fact.get("action", "ADD")).upper().strip()
        content = str(fact.get("content", "")).strip()
        if not content:
            return

        target_id = str(fact.get("target_id", "")).strip()
        target_name = str(fact.get("target_name", "")).strip()
        category = str(fact.get("category", "general")).strip().lower()
        target_type = str(fact.get("target_type", "user")).strip().lower()

        if action in ("ADD", "UPDATE"):
            if is_bot_refusal_fact(content):
                self._log("[MaiReply RAG] 拦截拒绝锁死类事实写入: %s", content)
                return

            # 当用户明确否认某个外号（如“我不是X”“别叫我X”）时，主动软删该用户对应的旧错误外号事实
            denied_aliases = extract_denied_aliases(content)
            if denied_aliases and target_type == "user" and target_id:
                existing_rows = db.execute(
                    """
                    SELECT id, text FROM memories
                    WHERE scope IN (?, ?) AND namespace=? AND target_id=?
                      AND fact_type='fact' AND ended IS NULL
                      AND category IN ('alias', 'nickname', 'profile', 'identity', 'relationship')
                    """,
                    (fact_scope, f"user:{target_id}", self._namespace, target_id),
                ).fetchall()
                ended_cnt = 0
                for rid, rtext in existing_rows:
                    rtxt = rtext or ""
                    if any(da in rtxt for da in denied_aliases) and not extract_denied_aliases(rtxt):
                        db.execute("UPDATE memories SET ended=? WHERE id=?", (now, rid))
                        ended_cnt += 1
                if ended_cnt:
                    self._log(
                        "[MaiReply RAG] 根据用户否认自动下线错误外号事实 target_id=%s denied=%s count=%d",
                        target_id, denied_aliases, ended_cnt,
                    )
                if category in ("alias", "nickname"):
                    return

            if is_bot_attributed_alias_fact(content, category):
                self._log("[MaiReply RAG] 拦截仅基于Bot称呼的外号事实写入 target_id=%s: %s", target_id, content)
                return

            # 跨用户主别名冲突防护与同外号去重
            if target_type == "user" and target_id and category in ("alias", "nickname", "profile", "identity", "relationship"):
                from run.core_reply.service.rag_retrieval import extract_aliases_from_text
                claimed_aliases = {a.casefold() for a in extract_aliases_from_text(content)}
                if claimed_aliases:
                    master_ids = self._get_master_ids() if hasattr(self, "_get_master_ids") else set()
                    if master_ids and target_id not in master_ids and hasattr(self, "_get_master_aliases"):
                        master_aliases = self._get_master_aliases(db)
                        conflict = claimed_aliases & master_aliases
                        if conflict:
                            self._log(
                                "[MaiReply RAG] 拦截将管理员专属外号 %s 误绑定到普通用户 target_id=%s: %s",
                                sorted(conflict), target_id, content,
                            )
                            return

                    if action == "ADD" and category in ("alias", "nickname"):
                        dup_rows = db.execute(
                            """
                            SELECT id, text FROM memories
                            WHERE scope=? AND namespace=? AND target_id=?
                              AND fact_type='fact' AND ended IS NULL
                              AND category IN ('alias', 'nickname')
                            """,
                            (fact_scope, self._namespace, target_id),
                        ).fetchall()
                        for rid, rtext in dup_rows:
                            existing_aliases = {a.casefold() for a in extract_aliases_from_text(rtext or "")}
                            if existing_aliases and claimed_aliases <= existing_aliases:
                                db.execute("UPDATE memories SET updated_at=? WHERE id=?", (now, rid))
                                self._log(
                                    "[MaiReply RAG] Mem0 同外号事实已存在，跳过重复写入 scope=%s target=%s: %s",
                                    fact_scope, target_name, content,
                                )
                                return

        # 1. 严格内容去重：检查该 scope 与 target 下是否已有完全相同文本的活跃事实
        # 若已有完全一致的有效事实，仅刷新 updated_at，保留已有 vector 不重置，彻底防止重复调用 Embedding
        exact_row = db.execute("""
            SELECT id, text FROM memories
            WHERE scope=? AND namespace=? AND target_id=? AND text=? AND fact_type='fact' AND ended IS NULL
            LIMIT 1
        """, (fact_scope, self._namespace, target_id, content)).fetchone()

        if exact_row and action == "ADD":
            db.execute("UPDATE memories SET updated_at=? WHERE id=?", (now, exact_row[0]))
            self._log("[MaiReply RAG] Mem0 事实无变化，保留已有向量不重算 scope=%s target=%s: %s", fact_scope, target_name, content)
            return

        if action == "ADD":
            db.execute("""
                INSERT INTO memories (
                    scope, text, created, ended, user_id, namespace,
                    fact_type, category, target_id, target_name, updated_at
                ) VALUES (?, ?, ?, NULL, ?, ?, 'fact', ?, ?, ?, ?)
            """, (fact_scope, content, now, target_id, self._namespace, category, target_id, target_name, now))
            self._log("[MaiReply RAG] Mem0 新增事实 scope=%s target=%s: %s", fact_scope, target_name, content)

        elif action == "UPDATE":
            rows = db.execute("""
                SELECT id, text FROM memories
                WHERE scope=? AND namespace=? AND target_id=? AND category=?
                  AND fact_type='fact' AND ended IS NULL
            """, (fact_scope, self._namespace, target_id, category)).fetchall()
            previous = str(fact.get('previous_content') or (content if action == 'DELETE' else '')).strip()
            selected = [r for r in rows if r[1] == previous] if previous else rows
            if len(selected) > 1 or (previous and not selected):
                return  # Refuse an ambiguous mutation.
            row = selected[0] if selected else None

            if row:
                old_text = (row[1] or "").strip()
                if old_text == content:
                    db.execute("UPDATE memories SET updated_at=? WHERE id=?", (now, row[0]))
                    self._log("[MaiReply RAG] Mem0 事实无变化，保留已有向量 scope=%s target=%s: %s", fact_scope, target_name, content)
                else:
                    db.execute("""
                        UPDATE memories SET text=?, updated_at=?, vector=NULL
                        WHERE id=?
                    """, (content, now, row[0]))
                    self._log("[MaiReply RAG] Mem0 更新事实 scope=%s target=%s: %s", fact_scope, target_name, content)
            else:
                db.execute("""
                    INSERT INTO memories (
                        scope, text, created, ended, user_id, namespace,
                        fact_type, category, target_id, target_name, updated_at
                    ) VALUES (?, ?, ?, NULL, ?, ?, 'fact', ?, ?, ?, ?)
                """, (fact_scope, content, now, target_id, self._namespace, category, target_id, target_name, now))
                self._log("[MaiReply RAG] Mem0 新增事实 scope=%s target=%s: %s", fact_scope, target_name, content)

        elif action == "DELETE":
            rows = db.execute("""
                SELECT id, text FROM memories
                WHERE scope=? AND namespace=? AND target_id=? AND category=?
                  AND fact_type='fact' AND ended IS NULL
            """, (fact_scope, self._namespace, target_id, category)).fetchall()
            previous = str(fact.get('previous_content') or (content if action == 'DELETE' else '')).strip()
            selected = [r for r in rows if r[1] == previous] if previous else rows
            if len(selected) > 1 or (previous and not selected):
                return  # Refuse an ambiguous mutation.
            row = selected[0] if selected else None

            if row:
                db.execute("UPDATE memories SET ended=? WHERE id=?", (now, row[0]))

    def _pending(self, db, limit: int = 16, exclude_ids: Optional[set] = None):
        if exclude_ids:
            placeholders = ",".join("?" for _ in exclude_ids)
            return db.execute(f"""
                SELECT id, text, scope, fact_type FROM memories
                WHERE vector IS NULL AND namespace=? AND id NOT IN ({placeholders})
                ORDER BY id ASC LIMIT ?
            """, [self._namespace, *exclude_ids, limit]).fetchall()
        return db.execute("""
            SELECT id, text, scope, fact_type FROM memories
            WHERE vector IS NULL AND namespace=?
            ORDER BY id ASC LIMIT ?
        """, (self._namespace, limit)).fetchall()

    def _embedding_text(self, text: str, fact_type: str = "episode") -> str:
        t = str(text or "")
        # Collapse extreme repeated-character spam (e.g. legacy 9000+ emoji episodes) before embedding
        if len(t) > 500:
            t = re.sub(r"(.)\1{19,}", lambda m: m.group(1) * 12 + "…", t)
        max_chars = int(self.cfg.get("index", {}).get("max_message_chars", 16000) or 16000)
        if getattr(self, "_provider", "") == "cloudflare":
            # @cf/baai/bge-m3 has an 8192-token ceiling; keep pre-trim generous and let _embed shrink if needed
            max_chars = min(max_chars, 10000)
        if max_chars > 0 and len(t) > max_chars:
            t = t[:max_chars]
        if fact_type == "fact":
            return f"事实记忆: {t}"
        return t

    def _recent_events(self, db, scope: str, limit: int = 6):
        return db.execute("""
            SELECT text, created FROM memories
            WHERE scope=? AND namespace=?
            ORDER BY COALESCE(ended, created) DESC, id DESC LIMIT ?
        """, (scope, self._namespace, limit)).fetchall()

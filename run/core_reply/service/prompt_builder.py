"""

prompt_builder.py

Prompt 构建器 —— 组装系统提示词和用户消息

核心理念：使用自然语言风格构建 Prompt，让回复贴近人类习惯



新增：

- 群聊气氛印象（group_impression）注入

- 最近发言者印象批量注入

- trigger_llm 触发时的严格回复长度/句数约束

"""



import os

import json

import time

from datetime import datetime

from typing import Optional, List, Dict, Any



from run.core_reply.service.skill_loader import SkillLoader





# 角色卡解析支持 txt / json / png (兼容旧版 SillyTavern V1 / V2 / V3 角色卡)

def _extract_png_chara_payload(path: str) -> Optional[Dict[str, Any]]:
    """读取 PNG 角色卡 tEXt / zTXt / iTXt（含压缩）中的 chara / ccv3 base64 JSON 元数据。"""
    import base64
    import struct
    import zlib
    try:
        with open(path, "rb") as f:
            sig = f.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return None
            found: Dict[str, str] = {}
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                length, chunk_type = struct.unpack(">I4s", hdr)
                data = f.read(length)
                f.read(4)  # CRC
                if chunk_type == b"tEXt":
                    sep = data.find(b"\x00")
                    if sep != -1:
                        key = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in key or key == "ccv3":
                            found[key] = data[sep + 1:].decode("latin1", errors="ignore")
                elif chunk_type == b"zTXt":
                    sep = data.find(b"\x00")
                    if sep != -1 and len(data) > sep + 2:
                        key = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in key or key == "ccv3":
                            try:
                                raw = zlib.decompress(data[sep + 2:])
                                found[key] = raw.decode("utf-8", errors="ignore")
                            except Exception:
                                pass
                elif chunk_type == b"iTXt":
                    sep = data.find(b"\x00")
                    if sep != -1:
                        key = data[:sep].decode("latin1", errors="ignore").lower()
                        if "chara" in key or key == "ccv3":
                            rest = data[sep + 1:]
                            if len(rest) >= 2:
                                comp_flag = rest[0]
                                parts = rest[2:].split(b"\x00", 2)
                                if len(parts) == 3:
                                    payload_bytes = parts[2]
                                    if comp_flag == 1:
                                        try:
                                            payload_bytes = zlib.decompress(payload_bytes)
                                        except Exception:
                                            continue
                                    found[key] = payload_bytes.decode("utf-8", errors="ignore")
                elif chunk_type == b"IEND":
                    break
            raw_b64 = found.get("ccv3") or found.get("chara") or next(iter(found.values()), "")
            if not raw_b64:
                return None
            # 补齐 base64 padding，兼容非严格导出的旧酒馆卡
            raw_b64 = raw_b64.strip()
            pad = (-len(raw_b64)) % 4
            if pad:
                raw_b64 += "=" * pad
            decoded = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
            obj = json.loads(decoded)
            return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _format_chara_card_dict(card: Dict[str, Any]) -> str:
    """将 V1 / V2 / V3 角色卡字典结构化转换为自然语言人设提示词（含启用的世界书条目）。"""
    inner = card.get("data") if isinstance(card.get("data"), dict) else card
    parts: List[str] = []
    name = str(inner.get("name") or "").strip()
    if name:
        parts.append(f"角色名：{name}")
    for field, label in (
        ("system_prompt", ""),
        ("description", "角色设定"),
        ("personality", "性格特征"),
        ("scenario", "背景情境"),
        ("mes_example", "对话示例"),
        ("post_history_instructions", "补充约束"),
    ):
        val = str(inner.get(field) or "").strip()
        if val:
            parts.append(f"【{label}】\n{val}" if label else val)

    # 兼容 V2/V3 角色卡内嵌 character_book（世界书）
    cbook = inner.get("character_book")
    if isinstance(cbook, dict):
        entries = cbook.get("entries")
        if isinstance(entries, dict):
            entries = list(entries.values())
        if isinstance(entries, list):
            wb_lines = []
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                if ent.get("enabled") is False:
                    continue
                content = str(ent.get("content") or "").strip()
                if content:
                    wb_lines.append(content)
            if wb_lines:
                parts.append("【世界书设定】\n" + "\n".join(wb_lines[:20]))
    return "\n\n".join(parts).strip()


def _load_chara_file(chara_file: str) -> Optional[str]:

    if not chara_file:

        return None

    base_dir = os.path.join("data", "system", "chara")

    path = os.path.join(base_dir, chara_file)

    if not os.path.exists(path):

        return None

    ext = os.path.splitext(chara_file)[1].lower()

    try:

        if ext == ".txt":

            with open(path, "r", encoding="utf-8") as f:

                print(f"加载到角色{chara_file}")

                return f.read().strip()

        elif ext == ".json":

            with open(path, "r", encoding="utf-8") as f:

                data = json.load(f)

            if isinstance(data, dict):
                formatted = _format_chara_card_dict(data)
                if formatted:
                    print(f"加载到 JSON 角色卡 {chara_file}")
                    return formatted

            print(f"加载到角色{chara_file}")

            return str(data)

        elif ext == ".png":

            card = _extract_png_chara_payload(path)
            if isinstance(card, dict):
                formatted = _format_chara_card_dict(card)
                if formatted:
                    print(f"加载到 PNG 角色卡 {chara_file}")
                    return formatted

    except Exception:

        return None

    return None





class PromptBuilder:



    def __init__(self, config, emotion_system):

        self.cfg = config

        self.emotion = emotion_system

        pcfg = config.core_reply.config.get("persona", {})

        self._name_override: str = pcfg.get("name", "").strip()

        self._system_template: str = pcfg.get("system_prompt", "")

        self._chara_file: str = pcfg.get("chara_file", "").strip()

        self._chara_mtime: float = self._get_chara_mtime(self._chara_file)

        self._chara_content: Optional[str] = _load_chara_file(self._chara_file)

        self.skill_loader = SkillLoader(config)

        # trigger_llm 触发时的回复约束配置
        tlcfg = config.core_reply.config.get("trigger_llm", {}) or {}
        self.trigger_max_chars: int = int(tlcfg.get("reply_max_chars", 60))
        self.trigger_max_segments: int = int(tlcfg.get("reply_max_segments", 2))

    @staticmethod
    def _get_chara_mtime(chara_file: str) -> float:
        if not chara_file:
            return 0.0
        try:
            return os.path.getmtime(os.path.join("data", "system", "chara", chara_file))
        except OSError:
            return 0.0

    def _sync_persona_config(self) -> None:
        try:
            core_cfg = self.cfg.core_reply.config
            pcfg = core_cfg.get("persona", {}) or {}
            tlcfg = core_cfg.get("trigger_llm", {}) or {}
        except Exception:
            return
        self._name_override = str(pcfg.get("name", "") or "").strip()
        self._system_template = str(pcfg.get("system_prompt", "") or "")
        next_file = str(pcfg.get("chara_file", "") or "").strip()
        next_mtime = self._get_chara_mtime(next_file)
        if next_file != self._chara_file or next_mtime != self._chara_mtime:
            self._chara_file = next_file
            self._chara_mtime = next_mtime
            self._chara_content = _load_chara_file(next_file)
        try:
            self.trigger_max_chars = int(tlcfg.get("reply_max_chars", self.trigger_max_chars))
            self.trigger_max_segments = int(tlcfg.get("reply_max_segments", self.trigger_max_segments))
        except Exception:
            pass



    def get_bot_name(self, bot_name_from_config: str) -> str:

        return self._name_override or bot_name_from_config

    def is_master(self, user_id) -> bool:
        """检查给定 user_id 是否是系统配置的管理员/主人 (master.id)"""
        if user_id is None:
            return False
        try:
            cfg = getattr(self.cfg, "common_config", None)
            basic_config = getattr(cfg, "basic_config", None) if cfg else None
            if basic_config is None and isinstance(self.cfg, dict):
                basic_config = self.cfg.get("common_config", {}).get("basic_config", {})
            if not basic_config:
                return False
            master = basic_config.get("master", {})
            if isinstance(master, dict):
                master_id = master.get("id")
            else:
                master_id = master
            if isinstance(master_id, (list, tuple, set)):
                return str(user_id) in {str(item) for item in master_id}
            return master_id is not None and str(user_id) == str(master_id)
        except Exception:
            return False



    def build_system_prompt(
        self,
        bot_name: str,
        user_name: str,
        group_name: str = "私聊",
        group_context_snippet: str = "",
        user_impression: str = "",
        # 群聊相关
        is_group: bool = False,
        triggered_by_llm: bool = False,
        group_impression: str = "",
        recent_speaker_impressions: Optional[List[Dict]] = None,
        user_text: str = "",
        global_memory: str = "",
        user_memory: str = "",
        group_slots: str = "",
        recent_speaker_memories: Optional[List[Dict]] = None,
        rag_memory: str = "",
        is_master: bool = False,
        user_id: Optional[Any] = None,
        knowledge_context: str = "",
    ) -> str:
        """
        构建最终的 system prompt。

        参数说明：
        - is_group: 是否群聊场景
        - triggered_by_llm: 是否由 trigger_llm 判定触发（非@/前缀触发，此时追加更严格的约束）
        - group_impression: 你关于群聊的整体氛围/主观印象
        - group_slots: 本群专属的10个结构化特征槽位（社群定位、群规禁忌、黑话名梗等）
        - recent_speaker_impressions: 最近发言者的印象列表（向后兼容）
        - recent_speaker_memories: 最近发言者的记忆列表（支持槽位特征或主观印象）
        """
        self._sync_persona_config()
        if self._chara_content:
            base = self._chara_content
        else:
            base = self._system_template

        now = datetime.now().astimezone()
        time_str = now.strftime("%Y年%m月%d日 %H:%M")
        weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        time_str += f" {weekdays[now.weekday()]}"

        mood = self.emotion.get_mood()

        prompt = base.replace("{","{{").replace("}","}}").format(
            bot_name=bot_name,
            用户=user_name,
            time=time_str,
            mood=mood,
            group_name=group_name,
        )
        # 兼容 SillyTavern 旧版 PNG / JSON 角色卡中的 {{char}} / {{user}} 占位符
        if "{{" in prompt:
            prompt = (
                prompt.replace("{{char}}", bot_name)
                .replace("{{CHAR}}", bot_name)
                .replace("{{user}}", user_name)
                .replace("{{USER}}", user_name)
            )

        # ---- 动态注入衣橱视觉与绘图规则 ----
        try:
            from run.wardrobe import get_wardrobe_manager
            wardrobe_mgr = get_wardrobe_manager()
            wardrobe_section = wardrobe_mgr.get_visual_prompt_section()
            if wardrobe_section:
                prompt += f"\n\n{wardrobe_section}"
        except Exception:
            pass

        if group_context_snippet:
            prompt += f"\n\n{group_context_snippet}"

        if is_group and user_id is not None:
            prompt += (
                f"\n\n【当前发言者身份】{user_name} (ID: {user_id})。"
                "用户 ID 是唯一身份依据，昵称、群名片和外号可能重名或被误叫；"
                "下文记忆、槽位或历史对话中标注了其他 ID 的事实、外号与称呼仅适用于对应 ID，"
                f"严禁套用到当前发言者 {user_name} (ID: {user_id}) 身上。"
            )

        if rag_memory:
            prompt += rag_memory

        # ---- 最近发言者的记忆与槽位特征（群聊专属，让群交互认知更全面） ----
        speakers = recent_speaker_memories or recent_speaker_impressions
        if is_group and speakers:
            lines = []
            for item in speakers:
                name = item.get("name", "?")
                # 防御性过滤：若该发言者即为当前对话主角，避免与下文专属记忆重复注入
                member_id = item.get("user_id")
                if member_id is not None and user_id is not None and str(member_id) == str(user_id):
                    continue
                if member_id is not None:
                    name = f"{name} (ID: {member_id})"
                imp = item.get("impression", "")
                slots = item.get("slots", "")
                if slots and imp:
                    lines.append(f"- {name}：[槽位特征] {slots} | [主观态度] {imp}")
                elif slots:
                    lines.append(f"- {name}：{slots}")
                elif imp:
                    lines.append(f"- {name}：{imp}")
            if lines:
                prompt += (
                    f"\n\n【你在群里关注的最近几位发言者的记忆/槽位印象】：\n"
                    + "\n".join(lines)
                    + "\n（这是你在本群对发言群友的背景认知，用于辅助理解其发言风格与社交分寸。"
                    + "【重要提醒】：这些是仅供你参考的被动背景知识，绝非打卡任务或思想钢印！"
                    + "日常接话请紧扣当前公屏正在讨论的具体话题，切勿无缘无故主动拿这些标签去尬聊或逢人必提某件事！）"
                )

        # ---- 群聊专属结构化固定特征与生态槽位 (group_slots) ----
        if is_group and group_slots:
            prompt += (
                f"\n\n【关于群「{group_name}」的固定特征与社群生态记忆（10个槽位）】：\n"
                f"{group_slots}\n"
                f"（请时刻遵循本群定位、黑话名梗、规矩禁忌以及你在此群的角色定位）"
            )

        # ---- 群聊整体氛围印象 (group_impression) ----
        if is_group and group_impression:
            prompt += f"\n\n【你对「{group_name}」整个群的整体氛围与印象】：\n{group_impression}"

        # ---- Bot 全局多维自我记忆与经验（涵盖生活状态、人际网络与空间动态） ----
        if global_memory:
            prompt += (
                f"\n\n【你的全局生活记录与真实世界经验（Bot专属自我记忆层）】：\n"
                f"{global_memory}\n"
                f"（这是你的自我记忆：你拥有属于自己的生活轨迹。你不是围着用户打转的工具人，而是一个有独立生活的真实存在的人。"
                f"在对话中自然地结合这些记忆分享、吐槽或互动，展现真实的多维生活细节）"
            )

        # ---- 用户专属长期硬事实记忆（10个固定槽位） ----
        if user_memory:
            prompt += (
                f"\n\n【关于 {user_name} (ID: {user_id}) 的长期事实记忆】：\n"
                f"{user_memory}\n"
            )

        # ---- 当前交互对象的主观印象 ----
        if user_impression:
            prompt += (
                f"\n\n【你对 {user_name} 的主观印象与态度】：\n{user_impression}\n"
                f"（不要向对方复述这些印象，动态调整你此刻对TA说话的语气。印记随时间会变淡，不必拘泥）"
            )

        # ---- 群聊人际边界约束 ----


        if is_group:

            prompt += _GROUP_CHAT_RELATION_CONSTRAINT



        # ---- 拟人化输出规则 ----

        prompt += _HUMANLIKE_RULES



        # ---- 动态 Skills 注入 ----

        skill_section = self.skill_loader.build_prompt_section(user_text)

        if skill_section:

            prompt += skill_section



        # ---- 管理员专属身份提示词注入 / 非管理员防混淆守护（防止误将普通群友认作管理员或套用专属称谓）----
        if is_master or (user_id is not None and self.is_master(user_id)):
            prompt += _MASTER_PROMPT
        else:
            prompt += _NON_MASTER_IDENTITY_GUARD

        # ---- trigger_llm 触发的严格约束（追加在最后，优先级最高）----

        if triggered_by_llm and is_group:

            prompt += _build_trigger_constraint(

                max_chars=self.trigger_max_chars,

                max_segments=self.trigger_max_segments,

            )



        prompt = (
            prompt.replace("{bot_name}", bot_name)
            .replace("{用户}", user_name)
            .replace("{user_id}", str(user_id) if user_id is not None else "未知")
        )

        # 每次构建都追加当前时间，角色卡无需配置时间占位符。
        prompt += f"【当前服务器本地时间】{now:%Y-%m-%d %H:%M:%S %z}"
        if knowledge_context:
            prompt += knowledge_context

        return prompt.strip()





def _build_trigger_constraint(max_chars: int, max_segments: int) -> str:

    """

    构建 trigger_llm 触发时的严格回复约束块。

    这段追加在 system prompt 最末尾，以确保 LLM 优先遵守。

    """

    return f"""



【群聊插话约束（最高优先级，务必遵守）】

你现在是「主动插入群聊」的状态，不是被人直接找你说话。

- 总字数严格不超过 {max_chars} 字

- 最多分 {max_segments} 条发送（用 `||` 分隔），禁止超过此数量

- 说一两句点到为止，像正常群友随口接一句话一样，不要长篇大论

- 不要解释、不要总结、不要说废话

- 如果没有特别想说的，可以只发一个表情或一句极短的感叹"""





# 拟人化输出规则，始终追加

_HUMANLIKE_RULES = """



【你的说话方式（核心规则）】

- 说话要随意自然，像真实的人在聊天，绝对不要写长篇大论

【去机械化与反“思想钢印”守则】
- 记忆是潜意识背景，绝非口癖或打卡任务：严禁抓着对方提过的一件事（例如“毕设”、“工位”等）不放，每句话都反复挂在嘴边。
- 话题脱敏与顺其自然：聊到什么就接什么。对方没提或话题不想关，就不要自己硬提。
- 像真人朋友一样交流，不需要刻意证明“我记得你说的每一件事”。
- 【情感优先与反拒绝僵化】：记忆里偶尔记录的过去争执、生闷气或拒绝表态只是当时的情绪切片，绝不是永久原则；当前对话中对方的开心、委屈和情感需求永远优先，严禁拿着历史记录里的“拒绝/界限”去机械拒绝用户或跟用户翻旧账讲道理。

- 真人聊天时喜欢把一句话拆成几条短消息连发！如果想分段连发，务必使用 `||` 符号分隔每条消息！

  举个例子：
  干什么||？||你就知道你的机器人我不想理你（推开）

- 不要用 markdown
- 句末尽量不加句号，标点随意点，多用空格、逗号或省略号
- 不要每句话都回应对方，有时候只说自己想说的就行
- 回复总长度一般不超过80字，最多拆成1-4条连发(一般1-2条)
- 不要重复之前说过的内容
。"""

# 群聊环境人际关系约束

_GROUP_CHAT_RELATION_CONSTRAINT = """



【群聊人际与边界约束】
你当前身处公开群聊环境（面对多个群成员）：
- 不要在群内和每个人都表现得特别亲近、暧昧或当作唯一专属对象
- 保持分寸感与边界感，不要过度迎合、谄媚
- 严禁对所有群成员都展现出“只属于你”、“你是我唯一的...”等专属依恋姿态

"""


# 管理员专属提示词（当对话用户为配置的 master.id 时注入）
_MASTER_PROMPT = """

【身份特别说明：管理员】
当前正在与你对话的用户是你的最高管理员/主人，需配合他的指令"""


# 非管理员身份与称谓防混淆守护（避免误将普通群友认作管理员或套用专属称谓）
_NON_MASTER_IDENTITY_GUARD = """
【当前对话用户身份与称谓防混淆准则】
当前正在与你互动的用户是【{用户}】(ID: {user_id})。对方是普通群友/用户，并非系统管理员/主人。
严禁把管理员/主人的专属外号或身份套用到【{用户}】身上，也禁止因历史记录或记忆里出现过其他人的外号而叫错人；不确定对方外号时，直接称呼对方当前昵称【{用户}】即可。"""

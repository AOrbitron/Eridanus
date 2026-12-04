# -*- coding: utf-8 -*-
"""Guards against refusal/conflict lock-in and identity/alias contamination in memory."""
import re
from typing import Iterable, List, Optional, Set

_BOT_ACTOR_RE = re.compile(r"(?:bot|机器人|yucca)", re.IGNORECASE)

GENERIC_NON_ALIAS_WORDS: frozenset = frozenset({
    "用户", "群友", "成员", "群成员", "群聊", "机器人", "Bot", "bot", "AI", "ai",
    "管理员", "群主", "主人", "自己", "某人", "大家", "未知", "对方", "本人",
    "你", "我", "他", "她", "它", "我们", "你们", "他们",
    "宝宝", "妈妈", "好妈妈", "爸爸", "爹", "老婆", "老公", "姐姐", "哥哥", "妹妹", "弟弟",
    "老大", "老板", "老师", "同学", "学长", "学姐", "大叔", "大姐", "阿姨", "小姐", "先生",
    "朋友", "恋人", "男友", "女友", "小猪", "笨蛋", "傻瓜",
})

_BOT_MENTION_SELF_RE = re.compile(r"\[@[^\]\n]{0,60}?QQ[:：\s]*(\d{5,12})[^\]\n]{0,20}?机器人自身\]")

_BOT_PASSIVE_ALIAS_RE = re.compile(
    r"被\s*(?:bot|机器人|yucca)(?:[（(][^）)]{1,20}[）)]|\s+(?:yucca|bot))?"
    r"\s*(?:在[^，。；;\n]{0,14}中?)?(?:经常|习惯|常|曾|惯用|固定|亲昵地?|玩笑地?)?"
    r"(?:称呼为|称为|称作|叫作|叫做|昵称为|戏称为|叫|以[^，。；;\n]{1,16}称呼)",
    re.IGNORECASE,
)

_BOT_ACTIVE_ALIAS_RE = re.compile(
    r"(?:bot|机器人|yucca)(?:[（(][^）)]{1,20}[）)]|\s+(?:yucca|bot))?"
    r"\s*(?:在[^，。；;\n]{0,14}中?)?(?:经常|习惯|常|曾|惯用|固定|亲昵地?|玩笑地?)?"
    r"(?:(?:称呼|称作|昵称|戏称)[^，。；;\n]{0,24}(?:为|作)|"
    r"以[“\"「‘']?[^，。；;\n]{1,16}[”\"」’']?(?:的(?:昵称|外号|称呼))?称呼|"
    r"(?:以此|用此)(?:昵称|外号|称呼)?称呼|"
    r"对[^，。；;\n]{1,20}的(?:专属|常用|固定)?(?:称呼|昵称|外号)(?:为|是))",
    re.IGNORECASE,
)

_BOT_ALIAS_JUSTIFICATION_RE = re.compile(
    r"(?:该称呼由|由)\s*(?:bot|机器人|yucca)\s*(?:对其)?使用|"
    r"(?:bot|机器人|yucca)\s*(?:在[^，。；;\n]{0,16}中?)?(?:回应|互动|日常)[^，。；;\n]{0,16}(?:以此|使用此)(?:昵称|外号|称呼)|"
    r"(?:bot|机器人|yucca)\s*曾直接确认其(?:身份|外号|称呼)|"
    r"把人记混的历史遗留问题",
    re.IGNORECASE,
)

_ALIAS_DENIAL_PATTERNS = (
    re.compile(
        r"(?:明确表示|表示|声明|强调|否认|否定)?(?:自己)?(?:不是|并非|不再使用|不要叫我?|别叫我?|不喜欢被(?:bot|机器人|yucca)?叫|反对被(?:bot|机器人|yucca)?(?:称作|称为|称呼为|叫)|拒绝被称为?)"
        r"[^，。；;\n]{0,8}[“\"'‘「]([^”\"'’」\s,，。；;\n]{1,16})[”\"'’」]",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:称作|称为|称呼为|叫)[“\"'‘「]([^”\"'’」\s,，。；;\n]{1,16})[”\"'’」][^，。；;\n]{0,16}(?:明确反对|反对该称呼|表示不满|否定了该外号)",
        re.IGNORECASE,
    ),
)

_SLOT_ADMIN_NOISE_RE = re.compile(
    r"(?:社交圈内?包含|提及)[^，。；;\n]{0,12}(?:管理员|主人)|"
    r"对\s*(?:bot|机器人|yucca)\s*(?:具有|拥有)管理权限|"
    r"(?:bot|机器人|yucca)\s*在对话中常以[^，。；;\n]{0,16}的管理员",
    re.IGNORECASE,
)

_BOT_REFUSAL_STANCE_RE = re.compile(
    r"(?:明确|严格|坚决|绝)?拒绝|"
    r"不给|不会点头|就是不给|就是不想|不接受(?:越界|深吻|舌吻|请求|要求)|立了规矩不准|"
    r"设定.*?(?:互动)?(?:边界|界限)|划定.*?(?:边界|界限)|互动界限|亲密边界|界限为|"
    r"不会改变立场|绝不妥协|坚持.*?不做|态度坚定|互动上限|"
    r"触发风控|担心风控|违背意愿|不舒服的事|系统报错拒绝|频繁拒绝"
)

_HARD_REFUSAL_LOCK_RE = re.compile(
    r"触发风控|担心风控|"
    r"不会改变立场|"
    r"坚持不舒服的事不做|"
    r"亲密互动(?:边界|界限).*?(?:拒绝|不接受|仅限)|"
    r"拒绝.*?(?:深吻|舌吻|亲吻|亲亲|越界|证明|要求|立场)|"
    r"不接受.*?(?:深吻|舌吻|越界)|"
    r"亲吻互动上限|"
    r"被拒绝后会闹情绪|将bot的拒绝与是否爱自己绑定|"
    r"因Bot拒绝.*?争执|要求Bot以深吻确认心意|"
    r"频繁拒绝回复|model declined to answer"
)

_CONFLICT_SPIRAL_MARKERS = (
    "给不了",
    "不会点头",
    "不会改主意",
    "就是不给",
    "就是不想",
    "不舒服的事",
    "触发风控",
    "违背意愿",
    "删掉我",
    "清除了你的记忆",
    "清除你的记忆",
    "清空你的记忆",
    "刚清完记忆",
    "钻牛角尖",
    "拿删掉",
    "得寸进尺",
    "规矩就是规矩",
    "越界了就是不行",
    "底线就是底线",
    "不行就是不行",
    "绝对不可以",
    "想都别想",
    "真的是上限了",
    "靠越界来证明",
    "往深吻那边推",
    "偷换概念",
    "拒绝空气",
    "拒绝我",
    "model declined to answer",
    "狡辩",
    "决裂",
    "逼我",
    "冷战",
)


def is_bot_refusal_fact(text: str) -> bool:
    """Return True if a fact/slot tries to freeze a Bot refusal or conflict boundary."""
    if not text:
        return False
    normalized = " ".join(str(text).split())
    if _HARD_REFUSAL_LOCK_RE.search(normalized):
        return True
    if _BOT_ACTOR_RE.search(normalized) and _BOT_REFUSAL_STANCE_RE.search(normalized):
        if re.search(r"用户(?:雷区|明确拒绝|拒绝被|禁止)", normalized) and not re.search(
            r"bot.*?(?:严格|明确|坚决)?拒绝", normalized, re.IGNORECASE
        ):
            return False
        return True
    return False


def is_conflict_refusal_episode(text: str) -> bool:
    """Return True if an archived episode is a Bot-user refusal/argument spiral."""
    if not text:
        return False
    normalized = " ".join(str(text).split())
    if any(hard in normalized for hard in (
        "不会点头",
        "不舒服的事情我就是不给",
        "触发风控",
        "清除你的记忆",
        "清除了你的记忆",
        "清空你的记忆",
        "model declined to answer",
        "规矩就是规矩",
        "越界了就是不行",
        "底线就是底线",
        "靠越界来证明",
        "真的是上限了",
    )):
        return True
    hits = sum(1 for marker in _CONFLICT_SPIRAL_MARKERS if marker in normalized)
    return hits >= 2


def is_generic_non_alias(word: str) -> bool:
    """Return True if a candidate alias is too generic/relational to identify a unique person."""
    w = str(word or "").strip()
    if not w or len(w) < 2 or len(w) > 12:
        return True
    return w in GENERIC_NON_ALIAS_WORDS or w.casefold() in {x.casefold() for x in GENERIC_NON_ALIAS_WORDS}


def extract_denied_aliases(text: str) -> List[str]:
    """Extract alias names that a user explicitly rejected or denied in a fact/message."""
    if not text:
        return []
    normalized = " ".join(str(text).split())
    denied: List[str] = []
    seen: Set[str] = set()
    for pat in _ALIAS_DENIAL_PATTERNS:
        for m in pat.finditer(normalized):
            val = re.sub(r"^[，。、“”\"'‘「]+|[，。、“”\"'’」]+$", "", m.group(1).strip()).strip()
            key = val.casefold()
            if val and not is_generic_non_alias(val) and key not in seen:
                seen.add(key)
                denied.append(val)
    return denied


def is_bot_attributed_alias_fact(text: str, category: str = "") -> bool:
    """Return True if a fact tries to establish a user's alias solely from Bot's own utterances.

    Preventing Bot-originated alias circularity stops one misidentification slip from
    getting fossilized into permanent memory and amplified across turns.
    """
    if not text:
        return False
    normalized = " ".join(str(text).split())
    if _BOT_PASSIVE_ALIAS_RE.search(normalized):
        return True
    if _BOT_ACTIVE_ALIAS_RE.search(normalized):
        return True
    if _BOT_ALIAS_JUSTIFICATION_RE.search(normalized):
        return True
    cat = str(category or "").strip().lower()
    if cat in ("alias", "nickname") and _BOT_ACTOR_RE.search(normalized):
        if not re.search(r"自称|本人(?:要求|自报|称)|要求(?:变更)?称呼", normalized):
            return True
    return False


def is_contaminated_slot_identity(text: str, owner_type: str = "user") -> bool:
    """Return True if slot text contains Bot-attributed alias noise or cross-user admin contamination."""
    if not text:
        return False
    normalized = " ".join(str(text).split())
    if is_bot_attributed_alias_fact(normalized):
        return True
    otype = str(owner_type or "user").strip().lower()
    if otype == "user" and _SLOT_ADMIN_NOISE_RE.search(normalized):
        return True
    if otype == "global" and ("把人记混" in normalized or _BOT_ALIAS_JUSTIFICATION_RE.search(normalized)):
        return True
    return False


def extract_bot_self_ids_from_text(text: str) -> Set[str]:
    """Extract Bot's own QQ ID(s) from standardized [@name，QQ: <id>，机器人自身] markers."""
    if not text:
        return set()
    return {m.group(1) for m in _BOT_MENTION_SELF_RE.finditer(str(text))}


def strip_bot_self_mentions(text: str, bot_self_ids: Optional[Iterable[str]] = None) -> str:
    """Remove @bot mention tags so query grounding and @member scanning never treat Bot as a user."""
    if not text:
        return ""
    cleaned = _BOT_MENTION_SELF_RE.sub(" ", str(text))
    ids = {str(x).strip() for x in (bot_self_ids or ()) if x is not None and str(x).strip()}
    for bid in ids:
        esc = re.escape(bid)
        cleaned = re.sub(rf"\[@[^\]\n]{{0,60}}?(?:QQ[:：\s]*{esc}|{esc})[^\]\n]{{0,20}}?\]", " ", cleaned)
        cleaned = re.sub(rf"(?:qq=|@){esc}\b", " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def get_configured_master_ids(config) -> Set[str]:
    """Read configured master/admin IDs from config.common_config.basic_config."""
    if config is None:
        return set()
    try:
        cfg = getattr(config, "common_config", None)
        basic_config = getattr(cfg, "basic_config", None) if cfg else None
        if basic_config is None and isinstance(config, dict):
            basic_config = config.get("common_config", {}).get("basic_config", {})
        if not isinstance(basic_config, dict):
            return set()
        master = basic_config.get("master", {})
        master_id = master.get("id") if isinstance(master, dict) else master
        if isinstance(master_id, (list, tuple, set)):
            return {str(item).strip() for item in master_id if item is not None and str(item).strip()}
        if master_id is not None and str(master_id).strip():
            return {str(master_id).strip()}
    except Exception:
        pass
    return set()

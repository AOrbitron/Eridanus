import contextvars
import json
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from run.ai_generated_art.service.config_helper import (
    get_ai_art_root_config,
    get_sd_default_resolution,
    get_sd_resolution_bounds,
)

logger = logging.getLogger("prompt_optimizer")

# ---------------------------------------------------------------------------
# 异步上下文透传：把用户原始要求 + Bot 伴随回复 + 近期对话上下文透传到生图优化器
# ---------------------------------------------------------------------------
_CURRENT_DRAW_CONTEXT: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "ai_art_draw_context",
    default=None,
)


def set_draw_context(ctx: Optional[Dict[str, Any]]) -> contextvars.Token:
    """在执行工具调用前设置当前生图对话上下文（协程安全，自动继承到 asyncio.create_task）。"""
    return _CURRENT_DRAW_CONTEXT.set(ctx)


def reset_draw_context(token: contextvars.Token) -> None:
    try:
        _CURRENT_DRAW_CONTEXT.reset(token)
    except Exception:
        pass


def get_draw_context() -> Dict[str, Any]:
    val = _CURRENT_DRAW_CONTEXT.get()
    return dict(val) if isinstance(val, dict) else {}


def _clean_chat_text(raw: Any, max_len: int = 500) -> str:
    """提取干净对话文本，去除冗余图片 URL 标注与多余空白。"""
    if raw is None:
        return ""
    if isinstance(raw, list):
        parts: List[str] = []
        for item in raw:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    parts.append(str(item["text"]))
                elif "text" in item and item["text"]:
                    parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        text = " ".join(parts)
    else:
        text = str(raw)

    # 剥离系统注入的长图片 URL，保留语义提示
    text = re.sub(r"\[(?:引用)?图片[^\]]*https?://[^\]]+\]", "[图片]", text)
    text = re.sub(r"https?://\S{40,}", "[链接]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def build_draw_context_from_messages(
    messages: Optional[List[Dict[str, Any]]] = None,
    assistant_text: str = "",
    event: Any = None,
) -> Dict[str, Any]:
    """
    从核心对话引擎的 messages 历史和本轮伴随回复中提取精简生图语境：
    - user_request: 本轮用户原始消息（含合并消息与引用文本）
    - bot_reply: Bot 本轮在工具调用同时生成的文本回复（确定场景/服装/情绪/视角方向）
    - recent_dialogue: 最近 1~2 轮简短对话摘要（承接“换个角度/再来一张/就穿刚说那件”等上下文）
    """
    user_request = ""
    recent_lines: List[str] = []

    if isinstance(messages, list) and messages:
        # 收集文本消息（兼容 OpenAI role=user/assistant 与 Gemini role=user/model）
        text_turns: List[Tuple[str, str]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").lower()
            if role not in ("user", "assistant", "model"):
                continue
            content = msg.get("content")
            if content is None and isinstance(msg.get("parts"), list):
                content = msg.get("parts")
            cleaned = _clean_chat_text(content, max_len=320)
            if not cleaned:
                continue
            norm_role = "user" if role == "user" else "assistant"
            text_turns.append((norm_role, cleaned))

        # 找最后一条用户发言作为本轮原始要求
        last_user_idx = -1
        for idx in range(len(text_turns) - 1, -1, -1):
            if text_turns[idx][0] == "user":
                user_request = text_turns[idx][1]
                last_user_idx = idx
                break

        # 提取该条之前最多 4 条历史发言（2 轮对话）作为简短上下文
        if last_user_idx > 0:
            prev_slice = text_turns[max(0, last_user_idx - 4) : last_user_idx]
            total_chars = 0
            for r, t in prev_slice:
                prefix = "用户" if r == "user" else "Bot"
                line = f"{prefix}: {t[:140]}"
                if total_chars + len(line) > 480:
                    break
                recent_lines.append(line)
                total_chars += len(line)

    if not user_request and event is not None:
        user_request = _clean_chat_text(getattr(event, "pure_text", ""), max_len=500)

    bot_reply = _clean_chat_text(assistant_text, max_len=360)

    return {
        "user_request": user_request,
        "bot_reply": bot_reply,
        "recent_dialogue": "\n".join(recent_lines),
    }


def resolve_draw_context(
    event: Any = None,
    explicit: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """合并 ContextVar、显式传入的 draw_context 与 event.pure_text 兜底。"""
    base = get_draw_context()
    if isinstance(explicit, dict):
        for k, v in explicit.items():
            if v:
                base[k] = v

    if not base.get("user_request") and event is not None:
        event_text = _clean_chat_text(getattr(event, "pure_text", ""), max_len=500)
        if event_text:
            base["user_request"] = event_text

    return {
        "user_request": str(base.get("user_request") or "").strip(),
        "bot_reply": str(base.get("bot_reply") or "").strip(),
        "recent_dialogue": str(base.get("recent_dialogue") or "").strip(),
    }


def build_intent_text(draw_context: Optional[Dict[str, Any]], user_prompt: str = "") -> str:
    """
    构造用于判断“是否涉及换装/特定服装”的意图文本：
    优先使用用户原始要求 + Bot 伴随回复（避免仅因 Function Calling 初稿复制了当前穿搭而误触发目录检索）；
    若无对话上下文（纯指令调用），再回退到 user_prompt。
    """
    parts: List[str] = []
    if isinstance(draw_context, dict):
        ur = str(draw_context.get("user_request") or "").strip()
        br = str(draw_context.get("bot_reply") or "").strip()
        if ur:
            parts.append(ur)
        if br:
            parts.append(br)
    if parts:
        return "\n".join(parts)
    return str(user_prompt or "").strip()


def format_draw_context_block(
    user_prompt: str,
    draw_context: Optional[Dict[str, Any]] = None,
    draft_label: str = "Function Calling 初稿提示词",
) -> str:
    """把用户原始要求、Bot 伴随回复、近期对话和工具初稿组装为清晰的优化输入，指明优化方向。"""
    sections: List[str] = []
    ur = ""
    br = ""
    recent = ""
    if isinstance(draw_context, dict):
        ur = str(draw_context.get("user_request") or "").strip()
        br = str(draw_context.get("bot_reply") or "").strip()
        recent = str(draw_context.get("recent_dialogue") or "").strip()

    prompt_clean = str(user_prompt or "").strip()
    if ur and ur != prompt_clean:
        sections.append(f"【用户原始要求】：{ur}")
    if br:
        sections.append(f"【Bot 伴随回复（语气/动作/场景/着装意图参考）】：{br}")
    if recent:
        sections.append(f"【最近对话上下文】：\n{recent}")

    if ur and ur != prompt_clean:
        sections.append(f"【{draft_label}】：{prompt_clean}")
    else:
        sections.append(f"【用户绘图需求】：{prompt_clean}")

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# LLM 配置读取
# ---------------------------------------------------------------------------

def get_llm_config(config: Any) -> Dict[str, Any]:
    """
    统一获取生图提示词优化与参数控制的 LLM 配置。
    优先读取根级 `llm_config`，其次兼容 `comfyui.llm_config`，若均未填写则回退到 `core_reply` 主回复模型配置。
    严禁在源码中硬编码任何 API Key 或服务端点。
    """
    cfg_dict = get_ai_art_root_config(config)

    llm_cfg = cfg_dict.get("llm_config")
    if not llm_cfg or not isinstance(llm_cfg, dict):
        llm_cfg = cfg_dict.get("comfyui", {}).get("llm_config", {})
    if not isinstance(llm_cfg, dict):
        llm_cfg = {}

    base_url = (llm_cfg.get("base_url") or "").strip().strip('"\'“”‘’`').rstrip("/")
    apikey = (llm_cfg.get("apikey") or "").strip().strip('"\'“”‘’`')
    if apikey.lower().startswith("bearer "):
        apikey = apikey[7:].strip().strip('"\'“”‘’`')
    model = (llm_cfg.get("model") or "").strip()
    temperature = llm_cfg.get("temperature", 0.7)

    # 若 ai_generated_art 未单独配置，尝试回退读取主回复模型配置 (core_reply / ai_llm -> llm.openai)
    if not base_url or not apikey or not model:
        try:
            from framework_common.framework_util.reply_config import active_llm_config
            active_llm = active_llm_config(config) or {}
            openai_cfg = active_llm.get("openai") if isinstance(active_llm, dict) else {}
            if isinstance(openai_cfg, dict) and openai_cfg:
                base_url = base_url or str(openai_cfg.get("base_url") or openai_cfg.get("api_base") or "").strip().strip('"\'“”‘’`').rstrip("/")
                raw_keys = openai_cfg.get("api_keys")
                first_key = ""
                if isinstance(raw_keys, list) and raw_keys:
                    first_key = str(raw_keys[0] or "").strip().strip('"\'“”‘’`')
                elif isinstance(raw_keys, str):
                    first_key = raw_keys.strip().strip('"\'“”‘’`')
                if not first_key:
                    first_key = str(openai_cfg.get("apikey") or openai_cfg.get("api_key") or "").strip().strip('"\'“”‘’`')
                if first_key.lower().startswith("bearer "):
                    first_key = first_key[7:].strip().strip('"\'“”‘’`')
                if first_key and first_key != "xxx":
                    apikey = apikey or first_key
                model = model or str(openai_cfg.get("model") or "").strip()
        except Exception:
            pass

    if (not base_url or not apikey or not model) and hasattr(config, "core_reply"):
        try:
            cr_cfg = getattr(config.core_reply, "config", {}) or {}
            cr_llm = cr_cfg.get("llm_config") or cr_cfg.get("api") or {}
            if isinstance(cr_llm, dict):
                base_url = base_url or (cr_llm.get("base_url") or cr_llm.get("api_base") or "").strip().strip('"\'“”‘’`').rstrip("/")
                raw_cr_key = (cr_llm.get("apikey") or cr_llm.get("api_key") or "").strip().strip('"\'“”‘’`')
                if raw_cr_key.lower().startswith("bearer "):
                    raw_cr_key = raw_cr_key[7:].strip().strip('"\'“”‘’`')
                apikey = apikey or raw_cr_key
                model = model or (cr_llm.get("model") or "").strip()
        except Exception:
            pass

    return {
        "enable": llm_cfg.get("enable"),
        "base_url": base_url,
        "apikey": apikey,
        "model": model,
        "temperature": float(temperature),
    }


_THINK_TAG_RE = re.compile(r"<(?:think|thought|reasoning)\b[^>]*>.*?</(?:think|thought|reasoning)>", re.IGNORECASE | re.DOTALL)
_WRAPPER_TAG_RE = re.compile(r"</?(?:escape|output|json|answer|response|result)\b[^>]*>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


def parse_llm_json_object(text: str, preferred_keys: Tuple[str, ...] = ("positive_prompt", "prompt")) -> Dict[str, Any]:
    """
    从 LLM 返回文本中健壮提取 JSON 对象：
    - 自动剥离 <think>/<thought>/<reasoning> 思考段；
    - 自动剥离部分中转/模型（如 gptfree-pool）包裹的 <escape>...</escape> 等 XML 外壳标签；
    - 兼容 Markdown ```json``` 代码块及前后解释文字。
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("LLM 返回内容为空")

    cleaned = _THINK_TAG_RE.sub("", raw)
    cleaned = _WRAPPER_TAG_RE.sub("", cleaned).strip()

    candidates_text: List[str] = [cleaned]
    for m in _CODE_FENCE_RE.finditer(cleaned):
        inner = m.group(1).strip()
        if inner:
            candidates_text.insert(0, inner)

    for cand in candidates_text:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    found_dicts: List[Dict[str, Any]] = []
    for cand in candidates_text:
        idx = 0
        while idx < len(cand):
            pos = cand.find("{", idx)
            if pos == -1:
                break
            try:
                obj, end_idx = decoder.raw_decode(cand, pos)
                if isinstance(obj, dict):
                    if preferred_keys and any(k in obj for k in preferred_keys):
                        return obj
                    found_dicts.append(obj)
                idx = max(pos + 1, end_idx)
            except json.JSONDecodeError:
                idx = pos + 1

    if found_dicts:
        return found_dicts[0]

    preview = cleaned[:160].replace("\n", " ")
    raise ValueError(f"LLM 返回中未解析到合法 JSON 对象，原始预览: {preview!r}")


def _extract_chat_message_text(data: Any) -> str:
    if not isinstance(data, dict):
        raise ValueError(f"LLM 响应非 JSON 对象: {type(data).__name__}")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError(f"LLM 响应缺少 choices: {str(data)[:200]}")
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts).strip()
    return str(content or "").strip()


async def request_optimizer_chat_json(
    llm: Dict[str, Any],
    messages: List[Dict[str, Any]],
    timeout: float = 60.0,
    preferred_keys: Tuple[str, ...] = ("positive_prompt", "prompt"),
) -> Dict[str, Any]:
    """
    统一调用生图提示词优化 LLM 并解析 JSON：
    - 自动兼容 base_url 未带 /v1 的情况（遇到 404/405 自动补 /v1 重试）；
    - 自动处理 <escape>/<think>/```json``` 等模型外壳包裹；
    - 失败时抛出可读错误信息（含 HTTP 状态码与响应片段）。
    """
    base_url = str(llm.get("base_url") or "").strip().rstrip("/")
    api_key = str(llm.get("apikey") or "").strip()
    model = str(llm.get("model") or "").strip()
    temperature = float(llm.get("temperature", 0.7))

    if not (base_url and api_key and model):
        raise ValueError("未配置生图 LLM base_url/apikey/model")

    urls = [f"{base_url}/chat/completions"]
    if not base_url.lower().endswith("/v1") and "/v1/" not in base_url.lower():
        urls.append(f"{base_url}/v1/chat/completions")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }

    last_resp = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        for idx, url in enumerate(urls):
            resp = await client.post(url, headers=headers, json=payload)
            last_resp = resp
            if resp.status_code == 200:
                break
            if resp.status_code in (404, 405) and idx + 1 < len(urls):
                continue
            break

    if last_resp is None:
        raise RuntimeError("未收到 LLM 响应")
    if last_resp.status_code != 200:
        snippet = str(getattr(last_resp, "text", "") or "")[:240].replace("\n", " ")
        raise RuntimeError(f"LLM 接口返回 HTTP {last_resp.status_code}: {snippet}")

    try:
        data = last_resp.json()
    except Exception as je:
        snippet = str(getattr(last_resp, "text", "") or "")[:200].replace("\n", " ")
        raise ValueError(f"LLM 响应不是有效 JSON ({je}), 响应预览: {snippet!r}") from je

    content = _extract_chat_message_text(data)
    return parse_llm_json_object(content, preferred_keys=preferred_keys)


# ---------------------------------------------------------------------------
# 分辨率与画幅比例映射（保比例，不把 16:9 / 9:16 挤压变形为 4:3 / 3:4）
# ---------------------------------------------------------------------------

_ASPECT_RATIO_ALIASES: Dict[str, Tuple[float, float]] = {
    "横": (16.0, 9.0),
    "横屏": (16.0, 9.0),
    "横图": (16.0, 9.0),
    "宽屏": (16.0, 9.0),
    "landscape": (16.0, 9.0),
    "竖": (3.0, 4.0),
    "竖屏": (3.0, 4.0),
    "竖图": (3.0, 4.0),
    "portrait": (3.0, 4.0),
    "方": (1.0, 1.0),
    "方图": (1.0, 1.0),
    "正方形": (1.0, 1.0),
    "square": (1.0, 1.0),
}


def parse_aspect_ratio(ar: Any) -> Optional[Tuple[float, float]]:
    """解析常见画幅比例表达，如 '16:9', '9:16', '3:4', '4/3', '横屏', '方图'。"""
    if not ar:
        return None
    s = str(ar).strip().lower()
    if not s:
        return None
    if s in _ASPECT_RATIO_ALIASES:
        return _ASPECT_RATIO_ALIASES[s]
    s = s.replace("：", ":").replace("×", "x")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[:/x]\s*(\d+(?:\.\d+)?)$", s)
    if m:
        rw, rh = float(m.group(1)), float(m.group(2))
        if rw > 0 and rh > 0:
            return (rw, rh)
    return None


def normalize_resolution_bounds(
    min_dim: int = 1100,
    max_dim: int = 1600
) -> Tuple[int, int]:
    """将配置的最小/最大边长对齐到 64 的整数倍，并保证 min_aligned <= max_aligned。"""
    lo = max(256, int(min_dim))
    hi = max(lo, int(max_dim))
    min_aligned = int(math.ceil(lo / 64) * 64)
    max_aligned = int(math.floor(hi / 64) * 64)
    if max_aligned < 256:
        max_aligned = int(round(hi / 64) * 64)
    if min_aligned > max_aligned:
        min_aligned = max_aligned
    return (min_aligned, max_aligned)


def clamp_resolution_to_bounds(
    width: int,
    height: int,
    min_dim: int = 1100,
    max_dim: int = 1600
) -> Tuple[int, int]:
    """将宽高对齐 64 倍数并限制在配置的映射区间内。"""
    min_aligned, max_aligned = normalize_resolution_bounds(min_dim, max_dim)
    w = max(min_aligned, min(max_aligned, int(round(int(width) / 64) * 64)))
    h = max(min_aligned, min(max_aligned, int(round(int(height) / 64) * 64)))
    return (w, h)


def map_aspect_ratio_to_resolution(
    ar: Any,
    default_w: int = 1152,
    default_h: int = 1536,
    min_dim: int = 1100,
    max_dim: int = 1600
) -> Tuple[int, int]:
    """
    将宽高比 (aspect_ratio) 自适应映射到分辨率。
    根据 min_dim ~ max_dim 区间按目标像素面积自适应计算宽高，并对齐 64 的整数倍。
    """
    min_aligned, max_aligned = normalize_resolution_bounds(min_dim, max_dim)
    if not ar:
        return clamp_resolution_to_bounds(default_w, default_h, min_dim, max_dim)

    ar_str = str(ar).strip().lower()
    if ":" in ar_str:
        try:
            parts = ar_str.split(":", 1)
            rw, rh = float(parts[0]), float(parts[1])
            if rw > 0 and rh > 0:
                mid = (min_aligned + max_aligned) / 2.0
                base_pixels = mid * mid
                calc_w = int(round((base_pixels * (rw / rh)) ** 0.5 / 64) * 64)
                calc_h = int(round((base_pixels * (rh / rw)) ** 0.5 / 64) * 64)
                return clamp_resolution_to_bounds(calc_w, calc_h, min_dim, max_dim)
        except Exception:
            pass

    return clamp_resolution_to_bounds(default_w, default_h, min_dim, max_dim)


# ---------------------------------------------------------------------------
# 精简衣橱按需匹配（彻底避免把 70 套全量衣橱塞进每次 LLM 请求浪费 Token）
# ---------------------------------------------------------------------------

DEFAULT_NEGATIVE_PROMPT_FALLBACK = (
    "lowres, bad anatomy, bad proportions, bad hands, poorly drawn hands, mutated hands, malformed hands, "
    "extra fingers, too many fingers, extra digit, fewer digits, missing fingers, fused fingers, "
    "extra arms, extra legs, extra limbs, missing arms, missing legs, fused limbs, malformed limbs, "
    "disconnected limbs, floating limbs, long neck, poorly drawn face, asymmetric eyes, cross-eyed, "
    "duplicate, clone, multiple views, text, error, cropped, worst quality, low quality, normal quality, "
    "jpeg artifacts, scan artifacts, film grain, chromatic aberration, signature, watermark, username, "
    "logo, dated, blurry, out of focus"
)

_CLOTHING_INTENT_KEYWORDS: Tuple[str, ...] = (
    # 中文换装/服饰线索词
    "换装", "换衣", "换件", "换套", "穿上", "穿着", "穿件", "穿套", "穿个", "穿成", "穿搭", "衣服", "服装", "套装", "衣橱",
    "裙", "睡衣", "睡裙", "泳装", "泳衣", "比基尼", "礼服", "花嫁", "婚纱", "女仆", "洛丽塔", "lo裙",
    "水手服", "制服", "jk", "旗袍", "汉服", "和服", "毛衣", "针织", "卫衣", "外套", "风衣", "大衣", "夹克",
    "吊带", "短裤", "热裤", "丝袜", "过膝袜", "黑丝", "白丝", "芭蕾", "雨衣", "围裙", "斗篷", "羽绒服",
    "衬衫", "西装", "校服", "运动服", "马甲", "小恶魔", "猫耳", "兔耳", "圣诞", "万圣", "常服", "私服",
    "荷叶边", "蕾丝", "哥特", "田园", "碎花", "露肩", "露背", "一字领", "半透明", "轻纱", "抹胸", "jk裙",
    # 英文换装/服饰线索词
    "outfit", "clothes", "clothing", "wear", "wearing", "change into", "dress", "skirt", "nightgown",
    "nightdress", "pajama", "sleepwear", "swimsuit", "bikini", "maid", "lolita", "uniform", "sailor",
    "hoodie", "coat", "trench", "sweater", "cardigan", "qipao", "hanfu", "kimono", "bridal", "wedding",
    "gothic", "ballet", "raincoat", "apron", "camisole", "shorts", "stockings", "cosplay", "lingerie",
    "shirt dress", "jacket", "turtleneck", "down jacket", "cape",
)

_CATEGORY_HINTS: Dict[str, Tuple[str, ...]] = {
    "sleepwear": ("睡裙", "睡衣", "睡觉", "床", "晚安", "卧室", "nightgown", "nightdress", "sleepwear", "pajama", "bedtime"),
    "daily": ("日常", "常服", "私服", "出门", "逛街", "咖啡", "散步", "daily", "casual"),
    "seasonal": ("春", "夏", "秋", "冬", "海边", "海滩", "泳装", "比基尼", "雪", "雨", "羽绒", "风衣", "大衣", "毛衣", "winter", "summer"),
    "special": ("礼服", "晚礼服", "女仆", "芭蕾", "美术", "宴会", "舞台", "maid", "gown", "ballet"),
    "festival": ("圣诞", "万圣", "小恶魔", "节日", "christmas", "halloween"),
}


def _clean_sd_weights_brief(text: str) -> str:
    cleaned = re.sub(r"\(([^():]+):\s*[0-9.]+\)", r"\1", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_query_terms(text: str) -> List[str]:
    """提取用于轻量级衣橱检索的中文 2~4 字词片与英文词元。"""
    s = str(text or "").casefold()
    terms: List[str] = []
    # 英文词元（>=3 字符）
    for w in re.findall(r"[a-z]{3,}", s):
        if w not in ("the", "and", "with", "for", "from", "girl", "solo", "selfie", "photo", "view", "looking"):
            terms.append(w)
    # 中文连续片段切 2-gram 与原词
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", s):
        terms.append(seg)
        if len(seg) >= 2:
            for i in range(len(seg) - 1):
                terms.append(seg[i : i + 2])
    return list(dict.fromkeys(terms))


def select_relevant_outfits(
    outfits: Dict[str, Any],
    intent_text: str,
    current_outfit_name: str = "",
    max_candidates: int = 5,
) -> List[Tuple[str, Dict[str, Any]]]:
    """
    按需检索与当前绘图意图高度相关的衣橱候选套装（默认最多 5 套）：
    - 未提及任何服装名或换装/服饰词时，直接返回空列表（0 候选，节省数千 Token）；
    - 提及服装或换装时，按名称精确命中 > 描述/标签关键词重合 > 分类语境加权排序，返回 Top-K。
    """
    if not outfits or not isinstance(outfits, dict) or not intent_text or max_candidates <= 0:
        return []

    intent_cf = intent_text.casefold()
    cur_cf = (current_outfit_name or "").casefold()

    # 检查是否直接命中套装名或包含服饰/换装线索词
    direct_name_hits: List[str] = []
    for key in outfits.keys():
        if key and key.casefold() in intent_cf:
            direct_name_hits.append(key)

    has_clothing_cue = bool(direct_name_hits) or any(kw in intent_cf for kw in _CLOTHING_INTENT_KEYWORDS)
    if not has_clothing_cue:
        return []

    terms = _extract_query_terms(intent_cf)
    # 判断是否偏向特定分类（例如严格区分日常裙装 vs 睡裙）
    active_cats = {
        cat for cat, kws in _CATEGORY_HINTS.items() if any(k in intent_cf for k in kws)
    }

    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for key, obj in outfits.items():
        if not isinstance(obj, dict):
            continue
        tags = str(obj.get("clothing_tags") or "").strip()
        desc = str(obj.get("description") or "").strip()
        cat = str(obj.get("category") or "").strip().lower()
        if not tags and not desc:
            continue

        key_cf = str(key).casefold()
        if cur_cf and key_cf == cur_cf:
            # 当前着装已单独展示，无需在候选中重复列出
            continue

        score = 0.0
        if key in direct_name_hits:
            score += 100.0

        desc_cf = desc.casefold()
        tags_cf = tags.casefold()
        haystack_name_desc = f"{key_cf} {desc_cf}"

        matched_terms = 0
        for term in terms:
            if len(term) < 2:
                continue
            if term in key_cf:
                score += 10.0 if len(term) >= 3 else 5.0
                matched_terms += 1
            elif term in desc_cf:
                score += 6.0 if len(term) >= 3 else 3.0
                matched_terms += 1
            elif term in tags_cf:
                score += 4.0
                matched_terms += 1

        if active_cats and cat in active_cats and matched_terms > 0:
            score += 4.0
        # 严格防止未提睡衣时把睡裙排到前面
        if "sleepwear" not in active_cats and cat == "sleepwear" and "睡" not in intent_cf:
            score -= 5.0

        if score >= 4.0 and (key in direct_name_hits or matched_terms > 0):
            scored.append((score, key, obj))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [(k, o) for _, k, o in scored[:max_candidates]]


def build_wardrobe_context(
    wm: Any,
    is_about_bot: bool = False,
    intent_text: str = "",
    max_candidates: int = 5,
    natural_language: bool = False,
) -> Dict[str, str]:
    """
    提取衣橱锚点、当前着装与【按需精简匹配的】可选套装摘要（最多 max_candidates 套）。
    未提及换装/服饰时 `wardrobe_catalog` 为空字符串，彻底避免全量倾倒几十套服装浪费 Token。
    """
    ctx = {
        "char_anchor": "",
        "art_anchor": "",
        "negative_prompt": DEFAULT_NEGATIVE_PROMPT_FALLBACK,
        "current_outfit_name": "",
        "current_outfit_desc": "",
        "current_outfit_tags": "",
        "wardrobe_catalog": "",
    }
    if not wm:
        return ctx

    ctx["negative_prompt"] = wm.get_negative_prompt() or DEFAULT_NEGATIVE_PROMPT_FALLBACK
    if not is_about_bot:
        return ctx

    ctx["char_anchor"] = wm.get_character_anchor() or ""
    ctx["art_anchor"] = wm.get_art_anchor() or ""
    outfit_info = wm.get_current_outfit() or {}
    ctx["current_outfit_name"] = str(outfit_info.get("name") or "").strip()
    ctx["current_outfit_desc"] = str(outfit_info.get("description") or "").strip()
    ctx["current_outfit_tags"] = str(outfit_info.get("clothing_tags") or "").strip()

    outfits = wm.get_outfits() if hasattr(wm, "get_outfits") else {}
    if not ctx["current_outfit_desc"] and ctx["current_outfit_name"] and isinstance(outfits, dict):
        cur_entry = outfits.get(ctx["current_outfit_name"])
        if isinstance(cur_entry, dict):
            ctx["current_outfit_desc"] = str(cur_entry.get("description") or "").strip()

    matched = select_relevant_outfits(
        outfits=outfits or {},
        intent_text=intent_text,
        current_outfit_name=ctx["current_outfit_name"],
        max_candidates=max_candidates,
    )
    catalog_lines: List[str] = []
    for key, obj in matched:
        cat = str(obj.get("category") or "").strip()
        desc = str(obj.get("description") or "").strip()
        tags = str(obj.get("clothing_tags") or "").strip()
        if natural_language:
            clean_tags = _clean_sd_weights_brief(tags)
            summary = desc or clean_tags
            if desc and clean_tags:
                catalog_lines.append(f"- {key} [{cat}]: {desc}（细节：{clean_tags}）")
            elif summary:
                catalog_lines.append(f"- {key} [{cat}]: {summary}")
        else:
            if tags:
                short_desc = desc[:60] + ("…" if len(desc) > 60 else "")
                catalog_lines.append(f"- {key} [{cat}]: {short_desc} | tags: {tags}")

    ctx["wardrobe_catalog"] = "\n".join(catalog_lines)
    return ctx


# ---------------------------------------------------------------------------
# Stable Diffusion 专用 Danbooru 提示词优化器
# ---------------------------------------------------------------------------

async def optimize_prompt_for_sd(
    user_prompt: str,
    config: Any,
    is_about_bot: bool = False,
    aspect_ratio: Optional[str] = None,
    draw_context: Optional[Dict[str, Any]] = None,
    **kwargs
) -> Dict[str, Any]:
    """
    针对 Stable Diffusion (SD/SDXL/Illustrious) 后端的提示词优化器：
    1. 结合用户原始要求、Bot 伴随回复、最近对话与工具初稿，输出纯英文逗号分隔的 Danbooru tag 词条；
    2. 按需载入衣橱当前穿搭（仅在用户提及换装/服饰时附带 Top-5 候选，避免全量衣橱 Token 浪费）；
    3. 保比例映射宽高比（支持 16:9 / 9:16 / 3:4 / 4:3 / 1:1），显式指定 aspect_ratio 时严格锁定比例；
    4. 调用统一的顶层 `llm_config` 执行模型转换，附带完备的离线规则兜底。
    """
    resolved_ctx = resolve_draw_context(explicit=draw_context)
    intent_text = build_intent_text(resolved_ctx, user_prompt)

    wm_ctx = {
        "char_anchor": "",
        "art_anchor": "",
        "negative_prompt": DEFAULT_NEGATIVE_PROMPT_FALLBACK,
        "current_outfit_name": "",
        "current_outfit_desc": "",
        "current_outfit_tags": "",
        "wardrobe_catalog": "",
    }
    try:
        from run.wardrobe.wardrobe_manager import get_wardrobe_manager
        wm = get_wardrobe_manager() if get_wardrobe_manager else None
        wm_ctx = build_wardrobe_context(
            wm,
            is_about_bot=is_about_bot,
            intent_text=intent_text,
            max_candidates=5,
            natural_language=False,
        )
    except Exception as e:
        logger.debug(f"[SD Optimizer] 读取衣橱系统异常: {e}")

    char_anchor = wm_ctx["char_anchor"]
    outfit_tags = wm_ctx["current_outfit_tags"]
    current_outfit_name = wm_ctx["current_outfit_name"]
    wardrobe_catalog = wm_ctx["wardrobe_catalog"]
    negative_prompt = wm_ctx["negative_prompt"]

    min_dim, max_dim = get_sd_resolution_bounds(config)
    default_w, default_h = get_sd_default_resolution(config, fallback=(1152, 1536))
    min_aligned, max_aligned = normalize_resolution_bounds(min_dim, max_dim)
    has_explicit_ar = bool(parse_aspect_ratio(aspect_ratio))
    width, height = map_aspect_ratio_to_resolution(
        aspect_ratio,
        default_w=default_w,
        default_h=default_h,
        min_dim=min_dim,
        max_dim=max_dim,
    )

    rec_v_w, rec_v_h = map_aspect_ratio_to_resolution("3:4", min_dim=min_dim, max_dim=max_dim)
    rec_t_w, rec_t_h = map_aspect_ratio_to_resolution("9:16", min_dim=min_dim, max_dim=max_dim)
    rec_h_w, rec_h_h = map_aspect_ratio_to_resolution("16:9", min_dim=min_dim, max_dim=max_dim)
    rec_s_w, rec_s_h = map_aspect_ratio_to_resolution("1:1", min_dim=min_dim, max_dim=max_dim)

    llm = get_llm_config(config)

    wardrobe_rule = ""
    if is_about_bot:
        if wardrobe_catalog:
            wardrobe_rule = f"""
   - 当前衣橱着装（{current_outfit_name or '默认'}）："{outfit_tags}"
   - 语义匹配到的衣橱候选套装：
{wardrobe_catalog}
   - 【着装选择规则】：
     1) 若用户与 Bot 回复均未要求换装或新服装，请完整保留当前衣橱着装 tags；
     2) 若上方候选套装符合用户要求，优先直接选用最贴合候选的 tags（严格区分 [daily] 日常装 与 [sleepwear] 睡裙）；
     3) 若用户明确指定了全新服装（如泳装、宇航服、特定颜色款式），请忽略当前着装并输出精准的英文 Danbooru 服装 tags，切勿与旧衣服混拼冲突。"""
        else:
            wardrobe_rule = f"""
   - 当前衣橱着装（{current_outfit_name or '默认'}）："{outfit_tags}"
   - 【着装选择规则】：未要求换装时保留当前衣橱着装 tags；若用户或 Bot 明确指定了全新服装，请忽略当前着装并按要求输出精准的英文 Danbooru 服装 tags，切勿混拼冲突服饰。"""

    ratio_rule = (
        f"- 画幅尺寸已按调用方指定比例 ({aspect_ratio}) 锁定为 width={width}, height={height}，请原样保持。"
        if has_explicit_ar
        else (
            f"- 根据用户需求与画面构图自主选择最佳画幅（64 的倍数，长边在 {min_aligned}~{max_aligned}）："
            f"默认竖图 {width}x{height}，常规立绘 {rec_v_w}x{rec_v_h}，修长竖屏/全身 {rec_t_w}x{rec_t_h}，"
            f"横屏/风景/壁纸 {rec_h_w}x{rec_h_h}，方图/头像 {rec_s_w}x{rec_s_h}。"
        )
    )

    system_instruction = f"""你是一个专精于 Stable Diffusion (SDXL / Illustrious / NoobAI) 的二次元提示词优化专家。
【极端重要规则】：
1. SD 模型仅识别 **纯英文逗号分隔的 Danbooru tag 词条**（例如: masterpiece, best quality, 1girl, solo, looking at viewer, soft lighting）。严禁输出任何中文字符或自然语言句子！
2. 你会同时看到【用户原始要求】、【Bot 伴随回复】、【最近对话上下文】以及【Function Calling 初稿提示词】。请以用户原始要求与 Bot 伴随回复为真正的优化方向，补全初稿遗漏的表情、动作、机位视角、场景与光影细节，去除多余或矛盾标签。
3. 【角色与设定保护】：
   - 角色核心外貌锚点（若有）："{char_anchor}"。若为绘制 Bot 本人，必须原样保留在最前面！{wardrobe_rule}
4. 【参数规范】：
   {ratio_rule}
   - 采样步数 steps 选在 28~60（推荐 28~36），cfg 推荐 4.5~7.0。
   - negative_prompt 输出纯英文 Danbooru 负面 tags（包含多指/肢体畸形/低画质过滤）。

仅输出合法 JSON 对象，不要输出 markdown 代码块外的任何说明：
{{
  "positive_prompt": "masterpiece, best quality, aesthetic, 1girl, solo, ...",
  "negative_prompt": "lowres, bad anatomy, bad hands, extra fingers, extra arms, extra legs, text, error, ...",
  "width": {width},
  "height": {height},
  "steps": 32,
  "cfg": 5.5
}}"""

    ctx_block = format_draw_context_block(user_prompt, resolved_ctx, draft_label="Function Calling 初稿提示词")
    user_msg = (
        f"{ctx_block}\n"
        f"是否绘制 Bot 本人：{is_about_bot}\n"
        f"指定画幅比例：{aspect_ratio or '未指定（请结合语境自动选择最合适的横/竖/方比例）'}"
    )

    try:
        parsed = await request_optimizer_chat_json(
            llm,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_msg},
            ],
            timeout=60.0,
            preferred_keys=("positive_prompt",),
        )

        if has_explicit_ar:
            res_w, res_h = width, height
        else:
            res_w, res_h = clamp_resolution_to_bounds(
                int(parsed.get("width", width)),
                int(parsed.get("height", height)),
                min_dim=min_dim,
                max_dim=max_dim,
            )

        res_steps = max(28, min(60, int(parsed.get("steps", 32))))

        pos = parsed.get("positive_prompt", "")
        opt_neg = parsed.get("negative_prompt", "")
        if opt_neg and negative_prompt:
            existing = {t.strip().casefold() for t in negative_prompt.split(",") if t.strip()}
            extra_neg = [t.strip() for t in opt_neg.split(",") if t.strip() and t.strip().casefold() not in existing]
            neg = f"{negative_prompt}, {', '.join(extra_neg)}" if extra_neg else negative_prompt
        else:
            neg = opt_neg or negative_prompt

        # 确保无中文遗留
        pos_cleaned = re.sub(r"[\u4e00-\u9fff]+", "", pos)
        pos_cleaned = re.sub(r",\s*,+", ",", pos_cleaned).strip(" ,")

        return {
            "positive_prompt": pos_cleaned or pos,
            "negative_prompt": neg,
            "width": res_w,
            "height": res_h,
            "steps": res_steps,
            "cfg": float(parsed.get("cfg", 5.5))
        }
    except Exception as e:
        logger.warning(f"[SD Optimizer] LLM 提示词优化失败，执行规则兜底: {e}")

    # 离线/故障规则兜底（纯 Danbooru 英文 tags）
    fallback_tags = ["masterpiece", "best quality", "aesthetic", "highly detailed"]
    if char_anchor:
        fallback_tags.append(char_anchor)
    combined_lower = f"{intent_text} {user_prompt}".lower()
    has_custom_clothing = any(
        kw in combined_lower
        for kw in (
            "睡裙", "睡衣", "nightgown", "pajama", "sleepwear", "泳装", "比基尼", "swimsuit",
            "bikini", "礼服", "旗袍", "汉服", "制服", "uniform", "cosplay", "lo裙", "lolita",
        )
    )
    if outfit_tags and not has_custom_clothing:
        fallback_tags.append(outfit_tags)

    # 若原 prompt 本身含英文 Danbooru tags，尽量保留英文部分
    eng_part = re.sub(r"[\u4e00-\u9fff]+", "", str(user_prompt or ""))
    eng_part = re.sub(r",\s*,+", ",", eng_part).strip(" ,")
    if eng_part:
        fallback_tags.append(eng_part)

    if any(k in combined_lower for k in ("睡裙", "nightgown")):
        fallback_tags.append("pure white ruffled nightgown, thin shoulder straps, delicate frills")
    if any(k in combined_lower for k in ("床", "bed", "bedroom")):
        fallback_tags.append("sitting on bed, cozy bedroom, soft moonlight, indoor")
    if any(k in combined_lower for k in ("笑", "smile")):
        fallback_tags.append("gentle smile, looking at viewer")
    if any(k in combined_lower for k in ("熊", "bear")):
        fallback_tags.append("holding teddy bear")

    return {
        "positive_prompt": ", ".join(t.strip(" ,") for t in fallback_tags if t and t.strip(" ,")),
        "negative_prompt": negative_prompt,
        "width": width,
        "height": height,
        "steps": 32,
        "cfg": 5.5
    }


async def optimize_prompt_for_img2img(
    user_prompt: str,
    config: Any,
    is_about_bot: bool = False,
    denoise: float = 0.65,
    draw_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    针对 ComfyUI / SD 以图生图 (img2img) 的专门提示词指导优化器（纯英文 Danbooru tags）。
    """
    llm = get_llm_config(config)
    resolved_ctx = resolve_draw_context(explicit=draw_context)

    char_anchor = ""
    try:
        from run.wardrobe.wardrobe_manager import get_wardrobe_manager
        wm = get_wardrobe_manager() if get_wardrobe_manager else None
        if wm and is_about_bot:
            char_anchor = wm.get_character_anchor() or ""
    except Exception:
        pass

    system_instruction = f"""你是一个二次元以图生图 (Image-to-Image / img2img) 提示词指导专家。
用户提供了一张参考图片，并提出了针对该图片的重绘或编辑要求。
你的任务是将用户的修改要求转化为最适合以图生图的纯英文 Danbooru 提示词：
1. 聚焦于用户想要修改或新增的元素（例如服装变更、发色调整、表情、背景光影等）。
2. 若涉及角色外观锚点，保留基础特征："{char_anchor}"。
3. 推荐合理的重绘幅度 denoise：
   - 微调细节/高清平滑/仅微调表情：denoise 选在 0.35 ~ 0.45；
   - 换装/更改背景/中度重绘：denoise 选在 0.55 ~ 0.68；
   - 彻底大重绘/姿态改变：denoise 选在 0.70 ~ 0.82。
4. 步数 steps 建议在 28 到 50 之间。

输出必须为合法的 JSON 格式：
{{
  "positive_prompt": "masterpiece, best quality, aesthetic, ...",
  "negative_prompt": "lowres, bad anatomy, bad hands, blurry, messy hair, ...",
  "denoise": 0.65,
  "steps": 32,
  "cfg": 5.5
}}"""

    user_content = format_draw_context_block(user_prompt, resolved_ctx, draft_label="以图生图修改需求")

    try:
        parsed = await request_optimizer_chat_json(
            llm,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ],
            timeout=60.0,
            preferred_keys=("positive_prompt",),
        )
        parsed_denoise = float(parsed.get("denoise", denoise))
        parsed_steps = int(parsed.get("steps", 32))
        return {
            "positive_prompt": parsed.get("positive_prompt", user_prompt),
            "negative_prompt": parsed.get(
                "negative_prompt",
                "lowres, bad anatomy, bad hands, extra fingers, extra arms, extra legs, extra limbs, fused fingers, blurry, messy hair"
            ),
            "denoise": max(0.2, min(0.85, parsed_denoise)),
            "steps": max(28, min(60, parsed_steps)),
            "cfg": float(parsed.get("cfg", 5.5))
        }
    except Exception as e:
        logger.warning(f"[Img2Img Optimizer] LLM 提示词指导失败，使用默认规则: {e}")

    return {
        "positive_prompt": f"masterpiece, best quality, aesthetic, {user_prompt}",
        "negative_prompt": "lowres, bad anatomy, bad hands, extra fingers, extra arms, extra legs, extra limbs, fused fingers, blurry, messy hair",
        "denoise": denoise,
        "steps": 32,
        "cfg": 5.5
    }

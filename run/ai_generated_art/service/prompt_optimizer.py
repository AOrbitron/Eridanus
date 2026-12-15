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
# LLM 配置读取与健壮 JSON 响应解析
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
    - 自动剥离部分中转/模型包裹的 <escape>...</escape> 等 XML 外壳标签；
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
# 分辨率与画幅比例映射
# ---------------------------------------------------------------------------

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
# 当前衣橱着装上下文（仅提供角色锚点与当前着装，换装由主回复模型负责）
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


def build_wardrobe_context(
    wm: Any,
    is_about_bot: bool = False,
) -> Dict[str, str]:
    """
    提取角色外貌锚点、画风锚点、负面提示词与当前衣橱着装（不传入候选套装目录，换装由主回复模型负责）。
    """
    ctx = {
        "char_anchor": "",
        "art_anchor": "",
        "negative_prompt": DEFAULT_NEGATIVE_PROMPT_FALLBACK,
        "current_outfit_name": "",
        "current_outfit_desc": "",
        "current_outfit_tags": "",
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

    if not ctx["current_outfit_desc"] and ctx["current_outfit_name"] and hasattr(wm, "get_outfits"):
        outfits = wm.get_outfits() or {}
        if isinstance(outfits, dict):
            cur_entry = outfits.get(ctx["current_outfit_name"])
            if isinstance(cur_entry, dict):
                ctx["current_outfit_desc"] = str(cur_entry.get("description") or "").strip()

    return ctx


# ---------------------------------------------------------------------------
# Stable Diffusion 专用 Danbooru 提示词优化器
# ---------------------------------------------------------------------------

async def optimize_prompt_for_sd(
    user_prompt: str,
    config: Any,
    is_about_bot: bool = False,
    aspect_ratio: Optional[str] = None,
    **kwargs
) -> Dict[str, Any]:
    """
    针对 Stable Diffusion (SD/SDXL/Illustrious) 后端的提示词优化器：
    1. SD 无法识别中文或自然语言句子，转换为纯英文逗号分隔的 Danbooru tag 词条；
    2. 仅载入角色锚点与当前衣橱着装（不传入候选套装目录，换装由主回复模型负责）；
    3. 严格将分辨率约束在配置区间；
    4. 调用统一的顶层 `llm_config` 执行模型转换，附带完备的离线规则兜底。
    """
    wm_ctx = {
        "char_anchor": "",
        "art_anchor": "",
        "negative_prompt": DEFAULT_NEGATIVE_PROMPT_FALLBACK,
        "current_outfit_name": "",
        "current_outfit_desc": "",
        "current_outfit_tags": "",
    }
    try:
        from run.wardrobe.wardrobe_manager import get_wardrobe_manager
        wm = get_wardrobe_manager() if get_wardrobe_manager else None
        wm_ctx = build_wardrobe_context(wm, is_about_bot=is_about_bot)
    except Exception as e:
        logger.debug(f"[SD Optimizer] 读取衣橱系统异常: {e}")

    char_anchor = wm_ctx["char_anchor"]
    outfit_tags = wm_ctx["current_outfit_tags"]
    current_outfit_name = wm_ctx["current_outfit_name"]
    negative_prompt = wm_ctx["negative_prompt"]

    min_dim, max_dim = get_sd_resolution_bounds(config)
    default_w, default_h = get_sd_default_resolution(config, fallback=(1152, 1536))
    min_aligned, max_aligned = normalize_resolution_bounds(min_dim, max_dim)
    width, height = map_aspect_ratio_to_resolution(
        aspect_ratio,
        default_w=default_w,
        default_h=default_h,
        min_dim=min_dim,
        max_dim=max_dim,
    )

    llm = get_llm_config(config)

    wardrobe_rule = ""
    if is_about_bot:
        wardrobe_rule = f"""
   - 当前衣橱着装（{current_outfit_name or '默认'}）："{outfit_tags}"
   - 【着装规则】：若请求未指定其他服装，完整保留当前衣橱着装 tags；若请求已明确指定了其他服装，请直接按请求中的服装输出精准的英文 Danbooru 服装 tags，切勿混拼当前着装。"""

    system_instruction = f"""你是一个专精于 Stable Diffusion (SD/SDXL) 的动漫提示词优化专家。
【极端重要规则】：
1. SD 模型（如 SDXL、WaiIllustrious、NoobAI）无法识别中文，也无法理解自然语言完整句子。
2. 你必须将用户的绘图要求完全转换为【纯英文逗号分隔的 Danbooru tag 词条】（例如: masterpiece, best quality, 1girl, solo, nightgown, frills, sitting, on bed, looking at viewer）。
3. 严禁输出任何中文字符！严禁输出自然语言段落！
4. 【角色与设定保护】：
   - 角色核心外貌锚点（若有）："{char_anchor}"。若绘制 Bot 本人，必须原样保留在最前面并保持英文 tag 格式！{wardrobe_rule}
5. 【参数规范】：
   - width 与 height 必须在 {min_aligned} 到 {max_aligned} 之间（已预设为 width={width}, height={height}，可根据构图微调至 {min_aligned}~{max_aligned} 内 64 的倍数）。
   - 采样步数 steps 必须自主选在 28 到 60 之间（默认推荐 30~45）。
   - cfg 推荐 4.5 到 7.0。
   - negative_prompt 输出纯英文 Danbooru 负面 tags（需包含多指/多手/多腿/肢体畸形及低画质过滤，如 extra fingers, too many fingers, extra arms, extra legs, bad anatomy, bad hands）。

你必须仅输出合法的 JSON 格式，不要包含任何 markdown 代码块以外的解释：
{{
  "positive_prompt": "masterpiece, best quality, aesthetic, 1girl, solo, ...",
  "negative_prompt": "lowres, bad anatomy, bad hands, extra fingers, extra arms, extra legs, text, error, ...",
  "width": {width},
  "height": {height},
  "steps": 32,
  "cfg": 5.5
}}"""

    user_msg = f"用户原始绘图需求：{user_prompt}\n是否绘制Bot本人肖像：{is_about_bot}"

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
    prompt_lower = str(user_prompt or "").lower()
    has_custom_clothing = any(
        kw in prompt_lower
        for kw in (
            "睡裙", "睡衣", "nightgown", "pajama", "sleepwear", "泳装", "比基尼", "swimsuit",
            "bikini", "礼服", "旗袍", "汉服", "制服", "uniform", "cosplay", "lo裙", "lolita",
        )
    )
    if outfit_tags and not has_custom_clothing:
        fallback_tags.append(outfit_tags)

    eng_part = re.sub(r"[\u4e00-\u9fff]+", "", str(user_prompt or ""))
    eng_part = re.sub(r",\s*,+", ",", eng_part).strip(" ,")
    if eng_part:
        fallback_tags.append(eng_part)

    if any(k in prompt_lower for k in ("睡裙", "nightgown")):
        fallback_tags.append("pure white ruffled nightgown, thin shoulder straps, delicate frills")
    if any(k in prompt_lower for k in ("床", "bed", "bedroom")):
        fallback_tags.append("sitting on bed, cozy bedroom, soft moonlight, indoor")
    if any(k in prompt_lower for k in ("笑", "smile")):
        fallback_tags.append("gentle smile, looking at viewer")
    if any(k in prompt_lower for k in ("熊", "bear")):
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
) -> Dict[str, Any]:
    """
    针对 ComfyUI / SD 以图生图 (img2img) 的专门提示词指导优化器（纯英文 Danbooru tags）。
    """
    llm = get_llm_config(config)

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

    try:
        parsed = await request_optimizer_chat_json(
            llm,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": f"以图生图用户修改需求：{user_prompt}"},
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

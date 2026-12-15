# -*- coding: utf-8 -*-
"""
GPTImage2 专用自然语言提示词构建与优化器

设计目标：
1. 与 SD/ComfyUI 的 Danbooru tag 链路完全隔离，不影响原有 SD 工作逻辑；
2. 针对 GPTImage2（OpenAI Images API）强自然语言理解与参考图编辑特性，构建结构化、专业级提示词；
3. 自动联动 `data/system/oc.jpg` 角色设定图、`WardrobeManager` 衣橱系统与 QQ 空间动态上下文，
   智能区分「第一人称 POV 摄影 / 随手 iPhone 快照 / 真人 Cosplay 摄影 / 二次元插画」，
   避免硬编码「赛璐璐」「no blur」等与写实抓拍冲突的模板词。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import httpx

from run.ai_generated_art.service.config_helper import (
    get_ai_art_root_config,
    get_nano_banana_config,
    is_prompt_optimize_enabled,
)
from run.ai_generated_art.service.prompt_optimizer import (
    build_intent_text,
    format_draw_context_block,
    get_llm_config,
    parse_llm_json_object,
    resolve_draw_context,
    select_relevant_outfits,
)

try:
    from run.wardrobe.wardrobe_manager import get_wardrobe_manager
except Exception:
    get_wardrobe_manager = None

logger = logging.getLogger("gptimage2_prompt_optimizer")

DEFAULT_OC_PATH = "data/system/oc.jpg"

_ANTI_FISHSCALE_ANIME_CLAUSE = (
    "【二次元角色去鱼鳞纹与净面规范（极端重要）】：角色主体采用清晰均匀、干净利落的动漫描线，"
    "搭配极其平滑纯净的赛璐璐色块与柔和渐变（ultra-smooth cel-shading，颜色过渡干净通透）；"
    "主动简化参考图中的细碎素描排线与毛绒笔触，严禁出现任何鱼鳞纹、网格纹、网点、颗粒噪点、水彩晕染或高光杂色。"
)

_STYLE_HYBRID_KEYWORDS = (
    "虚实结合", "实景融合", "真实背景", "外景", "vrchat", "vrc", "三次元背景", "二次元角色",
    "ar", "真实环境", "实景",
)
_STYLE_ANIME_KEYWORDS = (
    "纯二次元", "动漫", "赛璐璐", "插画", "立绘", "手绘", "漫画", "Q版", "q版",
    "厚涂", "水彩", "像素", "anime", "illustration", "cel-shading", "chibi",
)
_STYLE_POV_KEYWORDS = (
    "第一人称", "pov", "俯拍", "低头看", "拍自己", "自己的腿", "自己的脚",
    "双腿", "视角向下", "腿部", "脚部",
)
_STYLE_SNAPSHOT_KEYWORDS = (
    "随手拍", "随手自拍", "快照", "iphone", "手机拍", "凌乱", "不小心",
    "遮挡镜头", "运动模糊", "抓拍", "对镜", "生活照", "日常照", "私拍", "自拍",
)
_STYLE_PHOTO_KEYWORDS = (
    "真人", "cos", "cosplay", "摄影", "写真", "照片", "写实", "胶片", "拍立得",
)


def resolve_bot_oc_path(cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """解析 Bot 角色参考图路径，优先配置项，其次默认使用 data/system/oc.jpg。"""
    candidates: List[str] = []
    if isinstance(cfg, dict):
        configured = str(cfg.get("bot_oc") or "").strip()
        if configured:
            candidates.append(configured)
    candidates.extend([DEFAULT_OC_PATH, "data/system/oc.png", "data/system/bot.jpg"])
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def detect_gptimage2_style_mode(
    prompt: str,
    qzone_context: Optional[Dict[str, Any]] = None,
) -> str:
    """识别倾向风格（仅作软提示，不限制自由发挥）：hybrid_real_anime / pov_photo / casual_snapshot / cosplay_photo / anime_illustration / auto。"""
    text = str(prompt or "").lower()
    if any(k in text for k in _STYLE_HYBRID_KEYWORDS):
        return "hybrid_real_anime"
    if any(k in text for k in _STYLE_POV_KEYWORDS):
        return "pov_photo"
    if any(k in text for k in _STYLE_PHOTO_KEYWORDS):
        return "cosplay_photo"
    if any(k in text for k in _STYLE_ANIME_KEYWORDS):
        return "anime_illustration"
    if any(k in text for k in _STYLE_SNAPSHOT_KEYWORDS):
        return "casual_snapshot"
    return "auto"


def build_gptimage2_wardrobe_context(
    is_about_bot: bool,
    outfit_override: Optional[Dict[str, Any]] = None,
    intent_text: str = "",
    max_candidates: int = 5,
) -> Dict[str, Any]:
    """提取衣橱当前着装、按需精简匹配的可选服装候选（最多 max_candidates 套）或 QQ 空间当次选定穿搭。"""
    ctx: Dict[str, Any] = {
        "outfit_name": "",
        "outfit_desc": "",
        "outfit_tags": "",
        "no_hat": False,
        "scene_tags": "",
        "native_hint_tags": "",
        "catalog_summary": "",
        "has_override": False,
    }
    if not is_about_bot:
        return ctx

    wm = None
    try:
        wm = get_wardrobe_manager() if get_wardrobe_manager else None
    except Exception as e:
        logger.debug(f"[GPTImage2 Optimizer] 读取 WardrobeManager 失败: {e}")

    if isinstance(outfit_override, dict) and (
        outfit_override.get("name") or outfit_override.get("clothing_tags")
    ):
        o_name = str(outfit_override.get("name") or "").strip()
        o_tags = str(outfit_override.get("clothing_tags") or "").strip()
        o_desc = str(outfit_override.get("description") or "").strip()
        if not o_desc and wm and o_name:
            try:
                outfits = wm.get_outfits() if hasattr(wm, "get_outfits") else {}
                if o_name in (outfits or {}):
                    o_desc = str(outfits[o_name].get("description") or "").strip()
            except Exception:
                pass
        ctx.update(
            outfit_name=o_name,
            outfit_desc=o_desc,
            outfit_tags=o_tags,
            no_hat=bool(outfit_override.get("no_hat", False)),
            scene_tags=str(outfit_override.get("scene_tags") or "").strip(),
            native_hint_tags=str(outfit_override.get("native_hint_tags") or "").strip(),
            has_override=True,
        )
        return ctx

    if wm:
        try:
            cur = wm.get_current_outfit() or {}
            ctx["outfit_name"] = str(cur.get("name") or "").strip()
            ctx["outfit_desc"] = str(cur.get("description") or "").strip()
            ctx["outfit_tags"] = str(cur.get("clothing_tags") or "").strip()
            ctx["no_hat"] = bool(cur.get("no_hat", False))

            outfits = wm.get_outfits() if hasattr(wm, "get_outfits") else {}
            if not ctx["outfit_desc"] and ctx["outfit_name"] and isinstance(outfits, dict):
                cur_entry = outfits.get(ctx["outfit_name"])
                if isinstance(cur_entry, dict):
                    ctx["outfit_desc"] = str(cur_entry.get("description") or "").strip()

            matched = select_relevant_outfits(
                outfits=outfits or {},
                intent_text=intent_text,
                current_outfit_name=ctx["outfit_name"],
                max_candidates=max_candidates,
            )
            lines: List[str] = []
            for key, obj in matched:
                desc = str(obj.get("description") or "").strip()
                tags = _clean_sd_weights(str(obj.get("clothing_tags") or "").strip())
                cat = str(obj.get("category") or "").strip()
                if desc and tags:
                    lines.append(f"- {key} [{cat}]: {desc}（细节：{tags}）")
                elif desc or tags:
                    lines.append(f"- {key} [{cat}]: {desc or tags}")
            ctx["catalog_summary"] = "\n".join(lines)
        except Exception as e:
            logger.debug(f"[GPTImage2 Optimizer] 读取当前衣橱穿搭异常: {e}")

    return ctx


def _clean_sd_weights(text: str) -> str:
    """去除 SD 专属权重语法如 (tag:1.1) -> tag，避免污染 GPTImage2 自然语言提示词。"""
    cleaned = re.sub(r"\(([^():]+):\s*[0-9.]+\)", r"\1", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _format_outfit_text(w_ctx: Dict[str, Any]) -> str:
    parts: List[str] = []
    if w_ctx.get("outfit_name"):
        parts.append(f"套装名称：{w_ctx['outfit_name']}")
    if w_ctx.get("outfit_desc"):
        parts.append(f"中文款式说明：{w_ctx['outfit_desc']}")
    if w_ctx.get("outfit_tags"):
        parts.append(f"服饰细节元素：{_clean_sd_weights(w_ctx['outfit_tags'])}")
    if w_ctx.get("no_hat"):
        parts.append("佩戴约束：本次不戴帽子/贝雷帽，保持自然露发与发饰")
    return "；".join(parts)


def build_fallback_gptimage2_prompt(
    user_prompt: str,
    cfg: Dict[str, Any],
    bot_display_name: str,
    is_about_bot: bool,
    has_ref_image: bool,
    w_ctx: Dict[str, Any],
    style_mode: str,
    qzone_context: Optional[Dict[str, Any]] = None,
) -> str:
    """无 LLM 或 LLM 调用失败时的结构化本地提示词兜底（无 SD 冲突词）。"""
    if not is_about_bot:
        return user_prompt

    char_anchor = str(cfg.get("character_anchor") or "").strip()
    outfit_text = _format_outfit_text(w_ctx)

    if has_ref_image:
        base_req = (
            f"**基础要求：**\n"
            f"根据参考图一生成{bot_display_name}的画面。参考图一仅锁定角色身份、脸型五官、银白带淡蓝挑染/渐变长发、"
            f"头顶呆毛、蓝瞳及标志性星形/樱花发饰等整体外貌设定；不要机械照搬参考图一的站姿、纯白棚拍背景或原图裙装，"
            f"服装与场景完全按以下要求重新绘制。"
        )
    else:
        base_req = f"**基础要求：**\n绘制{bot_display_name}（{char_anchor}）。"

    outfit_block = (
        f"\n\n**着装设定：**\n严格穿着以下服装与配饰：{outfit_text}。"
        if outfit_text
        else ""
    )

    extra_scene = ""
    if qzone_context:
        post_text = str(qzone_context.get("post_content") or "").strip()
        task_name = str(qzone_context.get("task_name") or "").strip()
        if post_text or task_name:
            extra_scene = f"\n动态语境（{task_name or '日常'}）：{post_text}"
    if w_ctx.get("native_hint_tags") or w_ctx.get("scene_tags"):
        extra_scene += f"\n场景与动作要素参考：{w_ctx.get('native_hint_tags', '')} {w_ctx.get('scene_tags', '')}".strip()

    if style_mode == "pov_photo":
        style_block = (
            "**构图与镜头：**\n"
            "第一人称 POV 视角手机拍摄，强调真实的近大远小透视关系与自然身体边界；环境边缘仅保留少量真实生活物件。\n\n"
            "**画面风格：**\n"
            "真人 cosplay 日常私拍、iPhone 随手拍质感。真实皮肤、布料纹理与环境光影漫反射，自然干净通透，"
            "不过度磨皮，不使用厚重滤镜，避免商业棚拍感与 AI 塑料感。"
        )
    elif style_mode == "casual_snapshot":
        style_block = (
            "**构图与镜头：**\n"
            "iPhone 随手自拍或生活快照感，允许角度略微歪斜、构图不刻意居中或略带生活感裁剪，"
            "呈现出真实的「随手掏出手机按下快门」的临场感。\n\n"
            "**画面风格：**\n"
            "真人 cosplay 日常手机快照质感，真实自然的环境光（可有轻微不均或局部高光），保留真实肌肤与衣物布料纹理，"
            "拒绝僵硬摆拍、过度磨皮和塑料感。"
        )
    elif style_mode == "cosplay_photo":
        style_block = (
            "**画面风格与遮面原则：**\n"
            "真人 cosplay 日常摄影质感，自然真实的环境光线与布料材质；为避免三次元人脸出戏，**务必自然遮挡或裁切面部**"
            "（如对镜用手机挡脸、低头俯拍仅露下巴或双腿、戴口罩、用手/饮品/发丝遮挡或取侧后背影），避免直接露出完整真人正脸。"
        )
    elif style_mode in ("hybrid_real_anime", "auto"):
        style_block = (
            "**画面风格（实景与二次元虚实融合）：**\n"
            "真实感实景外景/生活空间摄影背景（具备真实物理光影、景深虚化与环境材质），搭配保留参考图一精致二次元/3D虚拟形象画风的角色主体；"
            "角色皮肤与服饰需真实受环境光、逆光轮廓光和阴影投射影响，呈现类似 VRChat 实景摄影或 AR 虚实融合自拍的自然沉浸感。\n"
            f"{_ANTI_FISHSCALE_ANIME_CLAUSE}"
        )
    else:
        extra_prompt = str(cfg.get("extra_prompt") or "").strip()
        style_block = (
            "**画面风格：**\n"
            f"高水准二次元插画质感，人物比例自然、表情生动、服装与环境光影和谐统一。{extra_prompt}\n"
            f"{_ANTI_FISHSCALE_ANIME_CLAUSE}"
        )

    return (
        f"{base_req}{outfit_block}\n\n"
        f"**核心画面内容：**\n{user_prompt}{extra_scene}\n\n"
        f"{style_block}"
    )


def _parse_json_object(text: str) -> Dict[str, Any]:
    return parse_llm_json_object(text, preferred_keys=("prompt",))


async def optimize_prompt_for_gptimage2(
    user_prompt: str,
    config: Any,
    is_about_bot: bool = False,
    has_ref_image: bool = False,
    outfit_override: Optional[Dict[str, Any]] = None,
    qzone_context: Optional[Dict[str, Any]] = None,
    aspect_ratio: Optional[str] = None,
    draw_context: Optional[Dict[str, Any]] = None,
    backend: str = "gptimage2",
) -> Dict[str, Any]:
    """
    为自然语言图像生成后端（GPTImage2 / Nano Banana）构建结构化、专业级自然语言提示词。
    - 统一由顶层 `llm_config.enable` 控制是否调用 LLM 扩写优化（兼容旧配置回退）；
    - 接收用户原始要求、Bot 伴随回复与近期对话上下文，确保优化有明确方向；
    - 衣橱信息按需精简匹配（仅当前穿搭；提及服装/换装时最多附带 Top-5 候选）。
    返回 {"prompt": str, "aspect_ratio": Optional[str], "style_mode": str, "used_llm": bool}。
    """
    ai_cfg = get_ai_art_root_config(config)
    gpt_cfg = ai_cfg.get("gptimage2") if isinstance(ai_cfg.get("gptimage2"), dict) else {}
    if backend == "nano_banana":
        nb_cfg = get_nano_banana_config(config)
        cfg = dict(gpt_cfg)
        for k in ("bot_oc", "character_anchor", "extra_prompt"):
            if nb_cfg.get(k):
                cfg[k] = nb_cfg[k]
        engine_label = "Nano Banana（Google Gemini / 多模态自然语言图像生成模型）"
    else:
        cfg = gpt_cfg
        engine_label = "GPTImage2（OpenAI 新一代强自然语言理解图像生成/编辑模型）"

    bot_display_name = getattr(getattr(config, "common_config", None), "basic_config", {}).get("bot", "Bot")
    resolved_ctx = resolve_draw_context(explicit=draw_context)
    intent_text = build_intent_text(resolved_ctx, user_prompt)

    style_mode = detect_gptimage2_style_mode(f"{intent_text} {user_prompt}", qzone_context=qzone_context)
    w_ctx = build_gptimage2_wardrobe_context(
        is_about_bot=is_about_bot,
        outfit_override=outfit_override,
        intent_text=intent_text,
        max_candidates=5,
    )

    # 若未开启统一 llm_config.enable，直接走高质量结构化本地自然语言兜底
    if not is_prompt_optimize_enabled(config, backend=backend):
        return {
            "prompt": build_fallback_gptimage2_prompt(
                user_prompt, cfg, bot_display_name, is_about_bot, has_ref_image, w_ctx, style_mode, qzone_context
            ),
            "aspect_ratio": aspect_ratio,
            "style_mode": style_mode,
            "used_llm": False,
        }

    llm = get_llm_config(config)
    if not (llm.get("base_url") and llm.get("apikey") and llm.get("model")):
        return {
            "prompt": build_fallback_gptimage2_prompt(
                user_prompt, cfg, bot_display_name, is_about_bot, has_ref_image, w_ctx, style_mode, qzone_context
            ),
            "aspect_ratio": aspect_ratio,
            "style_mode": style_mode,
            "used_llm": False,
        }

    char_anchor = str(cfg.get("character_anchor") or "").strip()
    outfit_text = _format_outfit_text(w_ctx)

    ref_rule = ""
    if is_about_bot:
        if has_ref_image:
            ref_rule = (
                "1. 本次任务会附带【参考图一】（Bot 角色设定图）。你必须在提示词开头明确：**参考图一仅锁定角色身份、脸型五官、发型、发色（银白带淡蓝挑染/渐变）、呆毛、瞳色与标志性发饰；"
                "参考图一的服装、站姿与纯白背景不要照搬**（除非用户明确要求穿原设服装）。\n"
            )
        else:
            ref_rule = f"1. 本次无参考图，请在提示词中完整保留角色外貌特征：{char_anchor}。\n"

        if w_ctx.get("has_override"):
            ref_rule += (
                f"2. 【本次已选定穿搭（必须严格执行）】：{outfit_text}。\n"
                "   请把这些服饰细节自然融合成一段具体、有材质感的中文着装描述（不要出现生硬英文 tag 拼接）。\n"
            )
        else:
            if w_ctx.get("catalog_summary"):
                ref_rule += (
                    f"2. 【当前衣橱着装】：{outfit_text or '未指定'}\n"
                    f"   【语义匹配到的衣橱候选套装】：\n{w_ctx['catalog_summary']}\n"
                    "   - 若用户原始要求与 Bot 伴随回复均未指定新服装，沿用当前衣橱着装并转为自然中文材质/剪裁描述；\n"
                    "   - 若上方候选或用户明确要求新服装，优先匹配对应服装或按要求设计，严禁与旧衣服混穿冲突。\n"
                )
            else:
                ref_rule += (
                    f"2. 【当前衣橱着装】：{outfit_text or '未指定'}\n"
                    "   - 未要求换装时沿用当前衣橱着装并转为自然中文材质/剪裁描述；若用户或 Bot 明确指定全新服装，按新服装描写且不要与旧衣服混穿。\n"
                )
    else:
        ref_rule = "1. 本次为通用画面创作（非固定 Bot 角色），请忠实并极大丰富用户的画面构想。\n"

    qzone_info = ""
    if qzone_context:
        qzone_info = (
            f"\n【QQ 空间动态上下文】\n"
            f"- 动态类型：{qzone_context.get('task_name', '日常')}\n"
            f"- 配文内容：{qzone_context.get('post_content', '')}\n"
            f"- 场景元素参考：{w_ctx.get('native_hint_tags', '')} {w_ctx.get('scene_tags', '')}\n"
            "注意：空间配图需要强烈的「真实少女小号随手发的生活感/活人感」，不要千篇一律的第三人称标准站桩照；"
            "可灵活采用「真实外景/生活场景摄影 + 二次元/3D角色渲染融合（VRChat/AR虚实融合感）」、「第一人称POV」、"
            "「遮挡面部的真人cosplay对镜/随手拍」或「略带不完美构图的手机自拍」等丰富形式。"
        )

    system_prompt = f"""你是专精于 {engine_label} 的顶级摄影与画面提示词导演。
你的任务是结合【用户原始要求】、【Bot 伴随回复】、【最近对话上下文】与初稿描述，扩写为结构清晰、细节极度饱满、可直接驱动自然语言生图模型出惊艳成片的中文自然语言提示词。

【必须遵守的核心原则】：
{ref_rule}
3. 【优化方向与自然语言铁律（严禁 SD 八股词污染）】：
   - 以【用户原始要求】和【Bot 伴随回复】作为最高优先级的优化方向，补全初稿中遗漏的情绪、动作、镜头机位、光照氛围与道具细节。
   - **绝对禁止**输出 `masterpiece, best quality, absurdres, ultra detailed` 或 `(tag:1.2)` 这类 SD Danbooru 标签堆砌！全程使用流畅具体的自然语言。
   - 根据用户需求与语境灵活选择最出彩的视觉表现形式，**不要局限于某几种固定模式**：
     a) **实景背景 + 二次元/3D角色渲染融合（VRChat / 实景虚实融合风，强烈推荐用于外景与日常动态）**：
        * 背景、天空、水面、街道、室内环境、景深与镜头光斑采用**高度真实的实景摄影质感**；
        * 角色保留参考图一的**精致二次元/3D虚拟形象建模与柔和赛璐璐渲染质感**（不要强行转成三次元真人脸），但角色身上的环境光、夕阳/路灯逆光轮廓光（rim light）、阴影遮蔽与色调必须与真实背景完美融合，像角色真实生活在现实世界里拍的自拍或抓拍。
        * **【二次元去鱼鳞纹铁律】**：在描述二次元角色画面质感时，务必明确要求「采用清晰均匀的动漫描线与极其平滑纯净的赛璐璐色块（ultra-smooth cel-shading），去除素描排线与毛绒笔触，严禁出现任何鱼鳞纹、网格纹、网点、颗粒噪点或高光杂色」。
     b) **真人 Cosplay 摄影 / 手机随手拍（含 POV、对镜拍、凌乱快照）**：
        * **【真人 Cosplay 遮面铁律（极重要）】**：只要选择真人 cosplay 写实风格，**必须想办法自然遮挡或避开完整正脸，以免真人五官导致“出戏”**！常用自然遮面手法包括：对镜自拍时用手机挡住大半张脸、第一人称 POV 俯拍只拍双腿/身体不露脸、佩戴口罩/围巾/大帽檐遮挡下半张脸、用手/袖子/咖啡杯/花束遮挡面部，或采用背影/低头侧影。
        * 写清机位角度（如俯拍 55°—70°、低角度、手臂伸出斜角自拍）、近大远小透视、真实皮肤/布料/地板/杂物细节、真实物理光线。
        * **不要**出现「no blur」「完美构图」等冲突词；如果用户要“随手按到的凌乱自拍/失败快照”，主动保留“轻微运动模糊、光线不均、角度尴尬、构图混乱、手指轻微遮挡镜头边缘”等真实摄影瑕疵。
     c) **纯二次元 / 动漫插画 / 特殊艺术风格**：
        * 当用户明确要求纯二次元、手绘、漫画、Q版或特殊题材时，使用流畅自然的中文描述构图、光影与氛围，同样不拘泥于单一模板；同时遵循【二次元去鱼鳞纹铁律】，强调极净平滑的赛璐璐色块与干净描线，严禁鱼鳞纹、网点、噪点与杂乱排线。
4. 【专业结构化输出】：
   扩写后的 `prompt` 建议包含以下层次（根据画面需要灵活增减，重点突出）：
   - **基础要求：**（参考图锁定规则 + 总体拍摄/渲染风格 + 着装设定）
   - **人物姿势与神态/遮面方式：**（身体姿态、四肢与手部位置、视线方向；若为真人cos写明如何自然遮挡面部）
   - **构图与镜头：**（画幅比例、机位高度、角度、透视、主体占比与画面边界）
   - **场景环境：**（真实外景/室内空间材质、前景/边缘少量真实生活道具）
   - **光线与虚实融合：**（主光源方向、环境反光、角色与背景一致的轮廓光/阴影）
   - **画面风格：**（实景+二次元融合 / 手机随手拍 / 遮面cos / 插画等具体质感要求）
   - **重点保留：**（3~5 个绝对不能画偏的核心特征）
{qzone_info}

你必须仅输出一个合法 JSON 对象，不要包含额外解释：
{{
  "prompt": "完整的结构化中文自然语言提示词",
  "suggested_aspect_ratio": "1:1 或 3:4 或 4:3 或 9:16 或 16:9（根据最合适的构图选择）"
}}"""

    ctx_block = format_draw_context_block(user_prompt, resolved_ctx, draft_label="主模型初稿描述")
    user_msg = (
        f"{ctx_block}\n"
        f"识别风格模式：{style_mode}\n"
        f"是否绘制 Bot 本人：{is_about_bot}\n"
        f"调用方指定宽高比：{aspect_ratio or '未指定（请自主推荐最佳构图比例）'}"
    )

    try:
        base_u = str(llm["base_url"]).rstrip("/")
        req_urls = [f"{base_u}/chat/completions"]
        if not base_u.lower().endswith("/v1") and "/v1/" not in base_u.lower():
            req_urls.append(f"{base_u}/v1/chat/completions")
        resp = None
        async with httpx.AsyncClient(timeout=60.0) as client:
            for idx, req_url in enumerate(req_urls):
                resp = await client.post(
                    req_url,
                    headers={
                        "Authorization": f"Bearer {llm['apikey']}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": llm["model"],
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_msg},
                        ],
                        "temperature": float(llm.get("temperature", 0.7)),
                    },
                )
                if resp.status_code == 200:
                    break
                if resp.status_code in (404, 405) and idx + 1 < len(req_urls):
                    continue
                break
        if resp is not None and resp.status_code == 200:
            resp_data = resp.json()
            raw_content = ((resp_data.get("choices") or [{}])[0].get("message") or {}).get("content")
            if isinstance(raw_content, list):
                raw = "".join(
                    str(item.get("text", "")) if isinstance(item, dict) else str(item)
                    for item in raw_content
                ).strip()
            else:
                raw = str(raw_content or "").strip()
            parsed = _parse_json_object(raw)
            final_prompt = str(parsed.get("prompt") or "").strip()
            suggested_ar = str(parsed.get("suggested_aspect_ratio") or "").strip()
            if suggested_ar not in ("1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9"):
                suggested_ar = None
            if final_prompt:
                return {
                    "prompt": final_prompt,
                    "aspect_ratio": aspect_ratio or suggested_ar,
                    "style_mode": style_mode,
                    "used_llm": True,
                }
        else:
            logger.warning(f"[{backend} Optimizer] LLM 返回非 200 状态码 ({resp.status_code})，回退本地结构化构建")
    except Exception as e:
        logger.warning(f"[{backend} Optimizer] LLM 提示词优化异常，回退本地结构化构建: {type(e).__name__}: {e}")

    return {
        "prompt": build_fallback_gptimage2_prompt(
            user_prompt, cfg, bot_display_name, is_about_bot, has_ref_image, w_ctx, style_mode, qzone_context
        ),
        "aspect_ratio": aspect_ratio,
        "style_mode": style_mode,
        "used_llm": False,
    }


async def optimize_prompt_for_nano_banana(
    user_prompt: str,
    config: Any,
    is_about_bot: bool = False,
    has_ref_image: bool = False,
    aspect_ratio: Optional[str] = None,
    draw_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """为 Nano Banana (Gemini / OpenRouter) 构建自然语言提示词（共用统一 llm_config.enable 与自然语言链路）。"""
    return await optimize_prompt_for_gptimage2(
        user_prompt=user_prompt,
        config=config,
        is_about_bot=is_about_bot,
        has_ref_image=has_ref_image,
        aspect_ratio=aspect_ratio,
        draw_context=draw_context,
        backend="nano_banana",
    )

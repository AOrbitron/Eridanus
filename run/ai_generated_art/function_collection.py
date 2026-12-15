import asyncio
import base64
import inspect
import os
import re
import traceback
from typing import List, Optional

import aiofiles
import httpx
from PIL import Image as PILImage

from developTools.message.message_components import Image, Mface, Reply, Text
from framework_common.database_util.User import get_user
from framework_common.utils.utils import delay_recall, get_img
from run.auto_reply.main import bot_name


def get_best_aspect_ratio(image_path: str) -> str:
    SUPPORTED_RATIOS = {
        "1:1":  (1, 1),
        "16:9": (16, 9),
        "9:16": (9, 16),
        "4:3":  (4, 3),
        "3:4":  (3, 4),
        "3:2":  (3, 2),
        "2:3":  (2, 3),
        "2:1":  (2, 1),
        "1:2":  (1, 2),
        "21:9": (21, 9),
        "9:21": (9, 21),
    }
    with PILImage.open(image_path) as img:
        w, h = img.size
    actual_ratio = w / h
    return min(SUPPORTED_RATIOS, key=lambda k: abs(SUPPORTED_RATIOS[k][0] / SUPPORTED_RATIOS[k][1] - actual_ratio))


_PLACEHOLDER_IMG_VALUES = frozenset({
    "", "none", "null", "undefined", "image", "image_url", "img_url", "url",
    "引用图片", "原图", "图片", "[图片]", "参考图",
})


def _extract_images_from_chain(chain) -> List[str]:
    """从 MessageChain 或消息段列表中按顺序提取所有 Image / Mface 的 url 或 file（去重）。"""
    if not chain:
        return []
    found: List[str] = []
    seen = set()

    def _add(val):
        u = str(val or "").strip()
        if u and u not in seen:
            seen.add(u)
            found.append(u)

    if hasattr(chain, "__iter__"):
        for seg in chain:
            if isinstance(seg, (Image, Mface)):
                _add(getattr(seg, "url", None) or getattr(seg, "file", None))
            elif isinstance(seg, dict) and seg.get("type") in ("image", "mface"):
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                _add(data.get("url") or data.get("file") or seg.get("url") or seg.get("file"))
    return found


async def _extract_event_images(event, bot) -> List[str]:
    """
    提取当前事件中的真实参考图片（优先拉取被引用消息中的最新直链，兼容 OneBot v11 与 Milky，
    并合并当前消息附带图片；全部去重保序）。
    """
    chain = getattr(event, "message_chain", None)
    quoted_imgs: List[str] = []
    current_imgs: List[str] = []

    if chain and hasattr(chain, "has") and chain.has(Reply):
        reply_segs = chain.get(Reply)
        get_msg_fn = getattr(bot, "get_msg", None)
        if reply_segs and callable(get_msg_fn):
            reply_id = reply_segs[0].id
            try:
                try:
                    msg_id_arg = int(reply_id)
                except (TypeError, ValueError):
                    msg_id_arg = reply_id
                kwargs = {}
                try:
                    params = inspect.signature(get_msg_fn).parameters
                    if "group_id" in params and getattr(event, "group_id", None) is not None:
                        kwargs["group_id"] = event.group_id
                    if (
                        "user_id" in params
                        and getattr(event, "group_id", None) is None
                        and getattr(event, "user_id", None) is not None
                    ):
                        kwargs["user_id"] = event.user_id
                except (TypeError, ValueError):
                    pass
                quoted_msg = await get_msg_fn(msg_id_arg, **kwargs)
                if quoted_msg is not None:
                    quoted_chain = None
                    if isinstance(quoted_msg, dict):
                        data = quoted_msg.get("data") if isinstance(quoted_msg.get("data"), dict) else quoted_msg
                        quoted_chain = data.get("message") or quoted_msg.get("message")
                    elif hasattr(quoted_msg, "message_chain"):
                        quoted_chain = quoted_msg.message_chain
                    elif hasattr(quoted_msg, "message"):
                        quoted_chain = quoted_msg.message
                    quoted_imgs = _extract_images_from_chain(quoted_chain)
            except Exception as exc:
                if hasattr(bot, "logger"):
                    bot.logger.warning(f"[image_edit] 拉取引用消息 get_msg({reply_id}) 失败: {exc}")

    if chain:
        current_imgs = _extract_images_from_chain(chain)

    merged: List[str] = []
    seen = set()
    for u in quoted_imgs + current_imgs:
        if u and u not in seen:
            seen.add(u)
            merged.append(u)

    if not merged:
        try:
            fallback_img = await get_img(event, bot)
            if isinstance(fallback_img, str) and fallback_img.strip():
                merged.append(fallback_img.strip())
        except Exception:
            pass
    return merged


def _normalize_llm_img_sources(raw_img_url, sanitize_fn) -> List[str]:
    if not raw_img_url:
        return []
    raw_items = list(raw_img_url) if isinstance(raw_img_url, (list, tuple)) else [raw_img_url]
    cleaned: List[str] = []
    seen = set()
    for item in raw_items:
        val = sanitize_fn(item)
        if not val or val.lower() in _PLACEHOLDER_IMG_VALUES:
            continue
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


async def image_edit(bot, event, config, img_url: str = "", prompt: str = ""):
    """基于 gptimage2 (OpenAI Images API 标准) 的统一图像编辑工具（自动兼容引用图片与当前消息图片）。"""
    from run.ai_generated_art.service.gptimage2_client import sanitize_image_source

    event_imgs = await _extract_event_images(event, bot)
    llm_imgs = _normalize_llm_img_sources(img_url, sanitize_image_source)

    pure_text = str(getattr(event, "pure_text", "") or "")
    llm_explicit_in_text = bool(
        llm_imgs and any(u.startswith(("http://", "https://")) and u in pure_text for u in llm_imgs)
    )

    candidates = []
    if llm_explicit_in_text:
        candidates.append(llm_imgs[0] if len(llm_imgs) == 1 else llm_imgs)
        if event_imgs:
            candidates.append(event_imgs[0] if len(event_imgs) == 1 else event_imgs)
    else:
        if event_imgs:
            candidates.append(event_imgs[0] if len(event_imgs) == 1 else event_imgs)
        if llm_imgs:
            llm_cand = llm_imgs[0] if len(llm_imgs) == 1 else llm_imgs
            if llm_cand not in candidates:
                candidates.append(llm_cand)

    if not candidates:
        await bot.send(event, "未检测到要编辑的原图，请引用包含图片的消息或随消息附带图片后再试~", True)
        return {"status": "failed", "message": "未检测到要编辑的原图"}

    async def _image_edit_task(bot, event, config, cand_list, prompt_text):
        user = await get_user(event.user_id)
        permission_need = config.ai_generated_art.config.get("gptimage2", {}).get("权限要求", 0)
        if user.permission < permission_need:
            return

        try:
            msg = await bot.send(event, "正在使用 GPTImage2 编辑图片，请稍候...")
            await delay_recall(bot, msg)
        except Exception as e:
            bot.logger.error(e)

        try:
            from run.ai_generated_art.service.gptimage2_client import gptimage2_edit

            res_path = None
            last_err = None
            for idx, img_input in enumerate(cand_list):
                try:
                    bot.logger.info(
                        f"[image_edit] 使用第 {idx + 1}/{len(cand_list)} 组参考图源: "
                        f"{img_input if isinstance(img_input, str) else f'{len(img_input)}张图片'}"
                    )
                    res_path = await gptimage2_edit(img_input, prompt_text, config)
                    break
                except ValueError as ve:
                    last_err = ve
                    if idx + 1 < len(cand_list):
                        bot.logger.warning(f"[image_edit] 主参考图加载失败，切换备用图源重试: {ve}")
                        continue
                    raise
            if not res_path:
                raise last_err or RuntimeError("未生成编辑结果")
            await bot.send(event, [Image(file=res_path)], True)
        except Exception as e:
            bot.logger.error(f"GPTImage2 图片编辑失败: {e}\n{traceback.format_exc()}")
            await bot.send(event, f"图片编辑失败：{e}")

    asyncio.create_task(
        _image_edit_task(bot, event, config, candidates, prompt)
    )


async def _call_gptimage2(bot, event, config, prompt, is_about_bot=False, draw_context=None, **kwargs):
    """统一调用符合 OpenAI Images API 标准的 gptimage2 后端（已合并原 gpt_official 与 gptimage2）"""
    from run.ai_generated_art.service.gptimage2_client import gptimage2_draw
    res_path = await gptimage2_draw(
        prompt=prompt,
        config=config,
        is_about_bot=is_about_bot,
        aspect_ratio=kwargs.get("aspect_ratio") or kwargs.get("ar"),
        args=kwargs,
        draw_context=draw_context,
    )
    await bot.send(event, [Image(file=res_path)], True)


async def _call_nano_banana(bot, event, config, prompt, is_about_bot=False, draw_context=None, **kwargs):
    """调用 Google 官方/第三方 nano_banana (Imagen / Gemini preview)，采用自然语言提示词并支持 Bot 参考图与画幅比例"""
    from run.ai_generated_art.service.config_helper import get_nano_banana_config
    from run.ai_generated_art.service.gptimage2_prompt_optimizer import (
        optimize_prompt_for_nano_banana,
        resolve_bot_oc_path,
    )

    nano_cfg = get_nano_banana_config(config)
    gpt_cfg = config.ai_generated_art.config.get("gptimage2", {})
    is_native = bool(nano_cfg.get("原生gemini接口", False))
    ar = kwargs.get("aspect_ratio") or kwargs.get("ar")

    merged_oc_cfg = dict(gpt_cfg) if isinstance(gpt_cfg, dict) else {}
    if nano_cfg.get("bot_oc"):
        merged_oc_cfg["bot_oc"] = nano_cfg["bot_oc"]
    bot_oc = resolve_bot_oc_path(merged_oc_cfg) if is_about_bot else None
    has_oc = bool(bot_oc and os.path.exists(bot_oc))

    opt = await optimize_prompt_for_nano_banana(
        user_prompt=prompt,
        config=config,
        is_about_bot=is_about_bot,
        has_ref_image=has_oc,
        aspect_ratio=ar,
        draw_context=draw_context,
    )
    final_prompt = opt.get("prompt") or prompt
    effective_ar = ar or opt.get("aspect_ratio")
    if effective_ar and not is_native and str(effective_ar) not in final_prompt:
        final_prompt = f"{final_prompt}\n画面比例：{effective_ar}"

    contents = [{"text": final_prompt}]
    if is_about_bot and has_oc and bot_oc:
        try:
            async with aiofiles.open(bot_oc, "rb") as f:
                raw_oc = await f.read()
            ext = os.path.splitext(bot_oc)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            contents.append({
                "inlineData": {
                    "mime_type": mime,
                    "data": base64.b64encode(raw_oc).decode("ascii"),
                }
            })
        except Exception as e:
            bot.logger.warning(f"[nano_banana] 读取 Bot 参考图 {bot_oc} 失败，跳过附带参考图: {e}")

    if not is_native:
        from run.ai_generated_art.service.nano_banana.unofficial_banana import call_openrouter_api
        api_result = await call_openrouter_api(contents, config)
    else:
        from run.ai_generated_art.service.nano_banana.gemini_official_banana import call_gemini_api
        api_result = await call_gemini_api(contents, config, aspect_ratio=effective_ar)

    if not api_result.get("success"):
        raise RuntimeError(f"nano_banana生图失败: {api_result.get('error', '未知错误')}")

    result_path = api_result.get("result_path")
    if result_path and os.path.exists(result_path):
        await bot.send(event, [Image(file=result_path)], True)
    elif api_result.get("b64_url"):
        await bot.send(event, [Image(file=api_result["b64_url"])], True)
    elif api_result.get("text"):
        img_match = re.search(r'!\[.*?\]\((.*?)\)', api_result["text"])
        if img_match:
            img_url = img_match.group(1)
            await bot.send(event, [Image(file=img_url)], True)
        else:
            await bot.send(event, [Text(api_result["text"])], True)


async def _call_comfyui(bot, event, config, prompt, is_about_bot=False, draw_context=None, **kwargs):
    """调用 ComfyUI 后端生图"""
    from run.ai_generated_art.service.comfyui_drawer import comfyui_draw
    group_id = getattr(event, "group_id", getattr(event, "user_id", None))
    img_path = await comfyui_draw(
        prompt,
        config,
        groupid=group_id,
        args=kwargs,
        is_about_bot=is_about_bot,
        draw_context=draw_context,
    )
    if img_path:
        if img_path.startswith("审核api"):
            msg = await bot.send(event, img_path, True)
            await delay_recall(bot, msg)
        else:
            await bot.send(event, [Image(file=img_path)], True)
    else:
        raise RuntimeError("ComfyUI 未生成有效图像")


async def _call_sd(bot, event, config, prompt, is_about_bot=False, draw_context=None, **kwargs):
    """调用 Stable Diffusion WebUI 后端生图（遵循统一 llm_config.enable 提示词优化开关，输出纯英文 Danbooru tags）"""
    from run.ai_generated_art.service.config_helper import (
        get_sd_default_resolution,
        get_sd_resolution_bounds,
        is_prompt_optimize_enabled,
    )
    from run.ai_generated_art.service.prompt_optimizer import (
        DEFAULT_NEGATIVE_PROMPT_FALLBACK,
        build_intent_text,
        map_aspect_ratio_to_resolution,
        optimize_prompt_for_sd,
    )
    from run.ai_generated_art.service.aiDraw import SdDraw0
    from framework_common.utils.random_str import random_str

    group_id = getattr(event, "group_id", getattr(event, "user_id", None))
    path = f"data/pictures/cache/{random_str()}.png"

    ar = kwargs.get("aspect_ratio") or kwargs.get("ar")
    opt_enabled = is_prompt_optimize_enabled(config, backend="sd")

    has_chinese = bool(re.search(r"[\u4e00-\u9fff]", re.sub(r"<wd[^>]*>", "", prompt or "")))
    if opt_enabled or has_chinese:
        if has_chinese and not opt_enabled:
            bot.logger.warning(f"[SD] 检测到 prompt 包含中文，自动转为英文 Danbooru tags: {prompt[:80]}")
        optimized = await optimize_prompt_for_sd(
            user_prompt=prompt,
            config=config,
            is_about_bot=is_about_bot,
            aspect_ratio=ar,
            draw_context=draw_context,
        )
        opt_prompt = optimized.get("positive_prompt") or prompt
        sd_args = {
            "w": optimized.get("width", 1152),
            "h": optimized.get("height", 1536),
            "steps": optimized.get("steps", 32),
            "cfg": optimized.get("cfg", 5.5),
            "n": optimized.get("negative_prompt", DEFAULT_NEGATIVE_PROMPT_FALLBACK),
        }
    else:
        min_dim, max_dim = get_sd_resolution_bounds(config)
        default_w, default_h = get_sd_default_resolution(config, fallback=(1152, 1536))
        w, h = map_aspect_ratio_to_resolution(
            ar, default_w=default_w, default_h=default_h, min_dim=min_dim, max_dim=max_dim
        )

        opt_prompt = prompt
        neg_prompt = DEFAULT_NEGATIVE_PROMPT_FALLBACK
        intent_text = build_intent_text(draw_context, prompt)
        try:
            from run.wardrobe.wardrobe_manager import get_wardrobe_manager
            wm = get_wardrobe_manager() if get_wardrobe_manager else None
            if wm:
                neg_prompt = wm.get_negative_prompt() or neg_prompt
                if is_about_bot:
                    char_anchor = wm.get_character_anchor() or ""
                    outfit_info = wm.get_current_outfit() or {}
                    outfit_tags = outfit_info.get("clothing_tags", "") or ""
                    intent_cf = f"{intent_text} {prompt}".casefold()
                    # 若用户指定了衣橱套装名，直接切换为该套装；若指定了新服饰词，避免强拼当前服装冲突
                    matched_tags = ""
                    if hasattr(wm, "get_outfits"):
                        for o_key, o_obj in (wm.get_outfits() or {}).items():
                            if o_key and o_key.casefold() in intent_cf and isinstance(o_obj, dict) and o_obj.get("clothing_tags"):
                                matched_tags = o_obj["clothing_tags"]
                                break
                    if matched_tags:
                        outfit_tags = matched_tags
                    elif any(
                        kw in intent_cf
                        for kw in (
                            "睡裙", "睡衣", "nightgown", "pajama", "sleepwear", "泳装", "比基尼", "swimsuit",
                            "bikini", "礼服", "旗袍", "汉服", "制服", "uniform", "cosplay", "lo裙", "lolita",
                            "女仆", "maid", "水手服", "sailor",
                        )
                    ):
                        outfit_tags = ""

                    parts = []
                    if char_anchor and char_anchor[:25].lower() not in prompt.lower():
                        parts.append(char_anchor)
                    if outfit_tags and outfit_tags[:25].lower() not in prompt.lower():
                        parts.append(outfit_tags)
                    parts.append(prompt)
                    opt_prompt = ", ".join(p.strip(" ,") for p in parts if p and p.strip(" ,"))
        except Exception as e:
            bot.logger.debug(f"[SD] 读取衣橱系统异常: {e}")

        sd_args = {
            "w": w,
            "h": h,
            "steps": 28,
            "cfg": 5.5,
            "n": neg_prompt,
        }
    if "steps" in kwargs:
        sd_args["steps"] = kwargs["steps"]
    if "width" in kwargs:
        sd_args["w"] = kwargs["width"]
    if "height" in kwargs:
        sd_args["h"] = kwargs["height"]
    if "cfg" in kwargs:
        sd_args["cfg"] = kwargs["cfg"]

    p = await SdDraw0(opt_prompt, path, config, group_id, sd_args)
    if p:
        if p.startswith("审核api"):
            msg = await bot.send(event, p, True)
            await delay_recall(bot, msg)
        else:
            await bot.send(event, [Image(file=p)], True)
    else:
        raise RuntimeError("SD 绘图未返回有效图像或已被审核屏蔽")


async def _call_novelai(bot, event, config, prompt):
    """调用 NovelAI (nai4) 后端生图"""
    from run.ai_generated_art.service.aiDraw import n4
    from framework_common.utils.random_str import random_str
    group_id = getattr(event, "group_id", getattr(event, "user_id", None))
    path = f"data/pictures/cache/{random_str()}.png"
    p = await n4(prompt, path, group_id, config, {})
    if p:
        if p.startswith("审核api"):
            msg = await bot.send(event, p, True)
            await delay_recall(bot, msg)
        else:
            await bot.send(event, [Image(file=p)], True)
    else:
        raise RuntimeError("NovelAI 绘图未返回有效图像或已被屏蔽")


async def text2img(bot, event, config, prompt: str, is_about_bot: bool = False, **kwargs):
    """
    统一文生图 Function Calling 核心入口：
    自动根据配置文件中的 `文生图function_calling后端` 选择对应后端：
    - comfyui: 本地/远程 ComfyUI 节点绘图 (支持 Anima DiT 及主回复模型控制)
    - sd: Stable Diffusion WebUI API
    - gptimage2: 标准 OpenAI Images API 图像生成后端
    - gpt_official: OpenAI 官方 DALL-E 接口
    - nano_banana / google官方nano_banana: Google 官方或第三方 Imagen/Gemini preview
    - novelai / novel_ai: NovelAI 绘图接口
    """
    user = await get_user(event.user_id)
    # 权限检查
    draw_cfg = config.ai_generated_art.config.get("ai绘画", {})
    permission_need = draw_cfg.get("ai绘画所需权限等级", 0)
    if user.permission < permission_need:
        msg = await bot.send(event, "无绘图功能使用权限", True)
        await delay_recall(bot, msg)
        return

    # 获取选择的后端
    backend = str(config.ai_generated_art.config.get("文生图function_calling后端", "comfyui")).strip().lower()

    bot.logger.info(f"统一文生图调用: backend={backend}, user={event.user_id}, prompt={prompt}, is_about_bot={is_about_bot}")

    backend_names = {
        "comfyui": "ComfyUI",
        "sd": "Stable Diffusion",
        "gptimage2": "GPT Image 2",
        "gpt_official": "OpenAI DALL-E",
        "nano_banana": "Google Nano Banana",
        "google官方nano_banana": "Google Nano Banana",
        "novelai": "NovelAI",
        "novel_ai": "NovelAI"
    }
    display_backend = backend_names.get(backend, backend)

    # 在创建后台异步任务前立即固化本轮对话语境（用户原始要求 + Bot 伴随回复 + 近期上下文）
    from run.ai_generated_art.service.prompt_optimizer import resolve_draw_context, set_draw_context
    explicit_ctx = kwargs.pop("draw_context", None)
    draw_context = resolve_draw_context(event=event, explicit=explicit_ctx)

    async def _execute_draw():
        # 后台任务已通过参数持有 draw_context，立即清空本任务 ContextVar 槽位，避免在长耗时出图期间保留多余引用
        set_draw_context(None)
        try:
            wait_msg = await bot.send(event, f"正在使用 {display_backend} 进行绘制，请稍候...", True)
            await delay_recall(bot, wait_msg)
        except Exception:
            pass

        try:
            if backend == "comfyui":
                await _call_comfyui(bot, event, config, prompt, is_about_bot=is_about_bot, draw_context=draw_context, **kwargs)
            elif backend == "sd":
                await _call_sd(bot, event, config, prompt, is_about_bot=is_about_bot, draw_context=draw_context, **kwargs)
            elif backend in ("gptimage2", "gpt_official", "openai", "dalle"):
                await _call_gptimage2(bot, event, config, prompt, is_about_bot=is_about_bot, draw_context=draw_context, **kwargs)
            elif backend in ("nano_banana", "google官方nano_banana"):
                await _call_nano_banana(bot, event, config, prompt, is_about_bot=is_about_bot, draw_context=draw_context, **kwargs)
            elif backend in ("novelai", "novel_ai", "nai"):
                await _call_novelai(bot, event, config, prompt)
            else:
                bot.logger.warning(f"未知文生图后端: {backend}，自动回退到 comfyui")
                await _call_comfyui(bot, event, config, prompt, is_about_bot=is_about_bot, draw_context=draw_context, **kwargs)
        except Exception as e:
            bot.logger.error(f"文生图后端 ({display_backend}) 执行失败: {e}\n{traceback.format_exc()}")
            err_msg = await bot.send(event, f"绘制失败 ({display_backend}): {e}", True)
            await delay_recall(bot, err_msg)

    # 异步非阻塞执行
    asyncio.create_task(_execute_draw())

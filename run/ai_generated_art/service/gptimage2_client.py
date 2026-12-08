# -*- coding: utf-8 -*-
"""
统一 OpenAI Images API 标准的 GPTImage2 服务客户端

功能：
1. 全面遵循 OpenAI `/v1/images/generations` 与 `/v1/images/edits` 接口标准；
2. 兼容响应体中的 `b64_json`（OpenAI / 翻译网关标准）与 `url`（历史中转兼容），
   统一落盘保存至 `data/pictures/cache/` 返回本地图片路径，方便聊天发送、QQ空间上传及表情包切分；
3. 作为与 `comfyui` / `sd` 同级别的画图后端，支持 Bot 自拍与日常穿搭（融合 `bot_oc.png` 与衣橱 `WardrobeManager`）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import aiofiles
import httpx
from PIL import Image

from framework_common.utils.utils import download_img
from run.ai_generated_art.service.gptimage2_prompt_optimizer import (
    optimize_prompt_for_gptimage2,
    resolve_bot_oc_path,
)

try:
    from run.wardrobe.wardrobe_manager import get_wardrobe_manager
except Exception:
    get_wardrobe_manager = None


_RATIO_TO_OPENAI_SIZE: Dict[str, Tuple[str, str]] = {
    "1:1": ("1024x1024", "2048x2048"),
    "3:4": ("1024x1365", "1536x2048"),
    "4:3": ("1365x1024", "2048x1536"),
    "2:3": ("1024x1536", "1365x2048"),
    "3:2": ("1536x1024", "2048x1365"),
    "9:16": ("1024x1792", "1152x2048"),
    "16:9": ("1792x1024", "2048x1152"),
}


def get_gptimage2_config(config: Any) -> Dict[str, Any]:
    """统一读取 gptimage2 配置区块"""
    ai_cfg = getattr(getattr(config, "ai_generated_art", None), "config", None) or {}
    return ai_cfg.get("gptimage2") or {}


def resolve_openai_image_params(
    cfg: Dict[str, Any],
    aspect_ratio: Optional[str] = None,
    resolution: Optional[str] = None,
    explicit_size: Optional[str] = None,
    output_format: Optional[str] = None,
) -> Dict[str, Any]:
    """将配置中的 aspect_ratio/resolution/quality 统一映射为 OpenAI 标准生图参数"""
    ar = (aspect_ratio or cfg.get("aspect_ratio") or "1:1").strip()
    res = str(resolution or cfg.get("resolution") or "1K").strip().upper()
    raw_quality = str(cfg.get("quality") or "").strip().lower()

    size = str(explicit_size or cfg.get("size") or "").strip()
    if not size:
        pair = _RATIO_TO_OPENAI_SIZE.get(ar, ("1024x1024", "2048x2048"))
        size = pair[1] if res in ("2K", "4K") else pair[0]

    if raw_quality in ("low", "medium", "high", "standard", "hd", "auto"):
        quality = raw_quality
    else:
        quality = "high" if res in ("2K", "4K") else "medium"

    resolved_fmt = str(output_format or cfg.get("output_format") or "png").strip().lower()
    if resolved_fmt == "jpg":
        resolved_fmt = "jpeg"
    if resolved_fmt not in ("png", "jpeg", "webp", "gif"):
        resolved_fmt = "png"

    return {
        "model": str(cfg.get("model") or "gpt-image-2.5-flare").strip(),
        "size": size,
        "quality": quality,
        "output_format": resolved_fmt,
        "aspect_ratio": ar,
        "resolution": res,
    }


def _detect_image_ext(raw_bytes: bytes, mime_hint: str = "", fallback_ext: str = "png") -> str:
    """根据二进制魔数与 MIME 类型精确识别图像扩展名（兼容 GIF 动图响应）。"""
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "webp"

    mime = str(mime_hint or "").lower()
    if "gif" in mime:
        return "gif"
    if "jpeg" in mime or "jpg" in mime:
        return "jpg"
    if "webp" in mime:
        return "webp"
    if "png" in mime:
        return "png"

    fb = str(fallback_ext or "png").lower()
    if fb == "jpeg":
        fb = "jpg"
    return fb if fb in ("png", "jpg", "webp", "gif") else "png"


async def save_openai_image_response(
    res_json: Dict[str, Any],
    output_format: str = "png",
    timeout: float = 60.0,
) -> str:
    """
    统一解析 OpenAI `/v1/images/*` 响应（优先 b64_json，兼容 url 与 GIF 动图魔数识别），
    返回本地保存的图像文件路径。
    """
    data_list = res_json.get("data") or []
    if not data_list or not isinstance(data_list, list):
        raise RuntimeError(f"GPTImage2 未返回图像数据: {res_json}")

    first = data_list[0] or {}
    cache_dir = Path("data/pictures/cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    resp_fmt = str(res_json.get("output_format") or output_format or "png").lower()
    fallback_ext = "jpg" if resp_fmt == "jpeg" else resp_fmt
    if fallback_ext not in ("png", "jpg", "webp", "gif"):
        fallback_ext = "png"

    b64_val = first.get("b64_json")
    mime_hint = str(first.get("mime_type") or "")
    if b64_val:
        if isinstance(b64_val, str) and b64_val.startswith("data:") and "," in b64_val:
            header, b64_val = b64_val.split(",", 1)
            if not mime_hint:
                mime_hint = header
        img_bytes = base64.b64decode(b64_val)
        ext = _detect_image_ext(img_bytes, mime_hint=mime_hint, fallback_ext=fallback_ext)
        save_path = cache_dir / f"gptimg_{uuid.uuid4().hex[:10]}.{ext}"
        async with aiofiles.open(save_path, "wb") as f:
            await f.write(img_bytes)
        return str(save_path)

    url_val = first.get("url")
    if url_val:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get(str(url_val))
            r.raise_for_status()
            ct = r.headers.get("content-type", "")
            ext = _detect_image_ext(r.content, mime_hint=ct or mime_hint, fallback_ext=fallback_ext)
            save_path = cache_dir / f"gptimg_{uuid.uuid4().hex[:10]}.{ext}"
            async with aiofiles.open(save_path, "wb") as f:
                await f.write(r.content)
        return str(save_path)

    raise RuntimeError(f"GPTImage2 响应中既无 b64_json 也无 url: {list(first.keys())}")


def _normalize_upload_image(raw: bytes, filename_hint: str = "image.png") -> Tuple[str, bytes, str]:
    """校验并规范化待上传图像字节，确保 filename/MIME 与实际编码一致（非 PNG/JPEG 自动转码为 PNG）。"""
    if not raw:
        raise ValueError("参考图片数据为空")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            stem = os.path.splitext(os.path.basename(filename_hint or "image"))[0] or "image"
            if fmt == "PNG":
                return (f"{stem}.png", raw, "image/png")
            if fmt in ("JPEG", "JPG"):
                return (f"{stem}.jpg", raw, "image/jpeg")
            # WebP / GIF / BMP / 其他格式统一转码为标准 PNG，避免网关返回 400 Unsupported image data
            converted = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            buf = io.BytesIO()
            converted.save(buf, format="PNG")
            return (f"{stem}.png", buf.getvalue(), "image/png")
    except Exception as e:
        raise ValueError(f"参考图片数据无效或无法解析为图像: {e}")


async def _load_image_bytes(src: Union[str, bytes, Path]) -> Tuple[str, bytes, str]:
    """将本地路径、HTTP URL、file://、base64 或 bytes 加载并规范化为 (filename, raw_bytes, mime_type)。"""
    if isinstance(src, (bytes, bytearray)):
        return _normalize_upload_image(bytes(src), "image.png")

    s = str(src).strip()
    if s.startswith("data:") and "," in s:
        b64_part = s.split(",", 1)[1]
        return _normalize_upload_image(base64.b64decode(b64_part), "image.png")
    if s.startswith("base64://"):
        return _normalize_upload_image(base64.b64decode(s[9:]), "image.png")

    if s.startswith("file:///"):
        s = s[8:]
    elif s.startswith("file://"):
        s = s[7:]

    if os.path.exists(s):
        async with aiofiles.open(s, "rb") as f:
            raw = await f.read()
        return _normalize_upload_image(raw, os.path.basename(s) or "image.png")

    if s.startswith(("http://", "https://")):
        local_p = await download_img(s)
        async with aiofiles.open(local_p, "rb") as f:
            raw = await f.read()
        return _normalize_upload_image(raw, os.path.basename(local_p) or "image.png")

    raise ValueError(f"无法读取参考图片路径或 URL: {src}")


def _build_bot_prompt(prompt: str, config: Any, has_ref_image: bool = True) -> str:
    """结合衣橱系统（WardrobeManager）当前穿搭与人设锚点组装自然语言绘画指令"""
    bot_display_name = getattr(getattr(config, "common_config", None), "basic_config", {}).get("bot", "Bot")
    cfg = get_gptimage2_config(config)
    extra_prompt = cfg.get("extra_prompt", "")
    character_anchor = cfg.get("character_anchor", "")

    outfit_desc = ""
    try:
        wm = get_wardrobe_manager() if get_wardrobe_manager else None
        if wm:
            cur_outfit = wm.get_current_outfit() or {}
            o_name = cur_outfit.get("name", "")
            o_desc = cur_outfit.get("description") or cur_outfit.get("clothing_tags", "")
            if o_name or o_desc:
                outfit_desc = f"\n【当前着装参考（若描述未指定其他服饰则采用）】{o_name}：{o_desc}"
    except Exception:
        pass

    ref_line = (
        f"【角色参考】附图为{bot_display_name}的设定图，仅作为外貌参考（发色、瞳色、发型），请在保持角色辨识度的前提下进行完整重绘。\n"
        if has_ref_image
        else ""
    )
    return (
        f"{ref_line}"
        f"【角色特征锚点】{bot_display_name}{character_anchor}{outfit_desc}\n"
        f"【绘制任务】根据以下描述绘制{bot_display_name}：{prompt}。\n"
        f"必须为全新高分辨率绘制，而不是对原图进行模糊放大或机械拼贴。\n"
        f"【细节要求】人物比例自然、表情生动，服装、手部与背景细节完整清晰。\n"
        f"【画质要求】masterpiece, best quality, ultra detailed, sharp focus。\n"
        f"【负面约束】no blur, no low resolution, no extra fingers, no distorted anatomy。\n"
        f"【额外要求】{extra_prompt}"
    )


async def gptimage2_edit(
    image_sources: Union[str, bytes, Path, Sequence[Union[str, bytes, Path]]],
    prompt: str,
    config: Any,
    aspect_ratio: Optional[str] = None,
    resolution: Optional[str] = None,
    max_retries: Optional[int] = None,
    background: Optional[str] = None,
    output_format: Optional[str] = None,
) -> str:
    """
    调用遵循 OpenAI `/v1/images/edits` 标准的 gptimage2 图像编辑接口，
    返回本地保存的结果图片路径。
    """
    cfg = get_gptimage2_config(config)
    base_url = (cfg.get("base_url") or "http://api.apollodorus.xyz/v1").rstrip("/")
    apikey = str(cfg.get("apikey") or "").strip()
    timeout = float(cfg.get("timeout", 180))
    retries = int(max_retries if max_retries is not None else (cfg.get("max_retry") or 5))
    params = resolve_openai_image_params(
        cfg,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        output_format=output_format,
    )

    if isinstance(image_sources, (str, bytes, bytearray, Path)):
        src_list = [image_sources]
    else:
        src_list = list(image_sources)

    loaded_files: List[Tuple[str, bytes, str]] = []
    for src in src_list:
        loaded_files.append(await _load_image_bytes(src))
    if not loaded_files:
        raise ValueError("图像编辑至少需要提供 1 张有效图片")

    field_name = "image" if len(loaded_files) == 1 else "image[]"
    headers = {"Authorization": f"Bearer {apikey}"} if apikey else {}
    form_data = {
        "prompt": prompt or "编辑图像",
        "model": params["model"],
        "size": params["size"],
        "quality": params["quality"],
        "output_format": params["output_format"],
        "n": "1",
    }
    if background:
        form_data["background"] = str(background).strip().lower()

    last_err: Optional[Exception] = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            multipart_files = [
                (field_name, (fn, io.BytesIO(raw), mime))
                for fn, raw, mime in loaded_files
            ]
            async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
                resp = await client.post(
                    f"{base_url}/images/edits",
                    files=multipart_files,
                    data=form_data,
                )
            if resp.status_code == 200:
                return await save_openai_image_response(resp.json(), output_format=params["output_format"], timeout=timeout)
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                raise RuntimeError(f"GPTImage2 编辑请求被拒绝 ({resp.status_code}): {resp.text}")
            last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text}")
        except Exception as e:
            last_err = e
            if isinstance(e, RuntimeError) and "请求被拒绝" in str(e):
                raise
        if attempt < retries:
            await asyncio.sleep(min(8, 2 ** (attempt - 1)))

    raise RuntimeError(f"GPTImage2 图像编辑失败（已重试 {retries} 次）: {last_err}")


async def gptimage2_draw(
    prompt: str,
    config: Any,
    is_about_bot: bool = False,
    aspect_ratio: Optional[str] = None,
    args: Optional[Dict[str, Any]] = None,
    outfit_override: Optional[Dict[str, Any]] = None,
    qzone_context: Optional[Dict[str, Any]] = None,
) -> str:
    """
    与 comfyui_draw / SdDraw0 同级的统一 GPTImage2 文生图/Bot自拍入口：
    - 当 `is_about_bot=True` 且存在 `bot_oc`（默认 `data/system/oc.jpg`）参考设定图时，自动走 `/v1/images/edits` 融合设定图与衣橱穿搭；
    - 否则调用标准 OpenAI `/v1/images/generations` JSON 接口。
    - 统一返回本地图片缓存路径。
    """
    cfg = get_gptimage2_config(config)
    base_url = (cfg.get("base_url") or "http://api.apollodorus.xyz/v1").rstrip("/")
    apikey = str(cfg.get("apikey") or "").strip()
    timeout = float(cfg.get("timeout", 180))
    retries = int(cfg.get("max_retry") or 5)

    explicit_size = args.get("size") if isinstance(args, dict) else None
    ar = (args.get("aspect_ratio") or args.get("ar")) if isinstance(args, dict) else aspect_ratio
    res_override = args.get("resolution") if isinstance(args, dict) else None
    fmt_override = args.get("output_format") if isinstance(args, dict) else None

    bot_oc = resolve_bot_oc_path(cfg) if is_about_bot else None
    has_oc = bool(bot_oc and os.path.exists(bot_oc))

    opt = await optimize_prompt_for_gptimage2(
        user_prompt=prompt,
        config=config,
        is_about_bot=is_about_bot,
        has_ref_image=has_oc,
        outfit_override=outfit_override,
        qzone_context=qzone_context,
        aspect_ratio=ar,
    )
    full_prompt = opt["prompt"]
    effective_ar = ar or opt.get("aspect_ratio")
    params = resolve_openai_image_params(
        cfg,
        aspect_ratio=effective_ar,
        resolution=res_override,
        explicit_size=explicit_size,
        output_format=fmt_override,
    )

    if is_about_bot and has_oc and bot_oc:
        return await gptimage2_edit(
            bot_oc,
            full_prompt,
            config,
            aspect_ratio=params["aspect_ratio"],
            resolution=params["resolution"],
            max_retries=retries,
            output_format=params["output_format"],
        )

    headers = {
        "Authorization": f"Bearer {apikey}",
        "Content-Type": "application/json",
    } if apikey else {"Content-Type": "application/json"}

    payload: Dict[str, Any] = {
        "model": params["model"],
        "prompt": full_prompt,
        "n": 1,
        "size": params["size"],
        "quality": params["quality"],
        "output_format": params["output_format"],
    }

    last_err: Optional[Exception] = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
                resp = await client.post(f"{base_url}/images/generations", json=payload)
            if resp.status_code == 200:
                return await save_openai_image_response(resp.json(), output_format=params["output_format"], timeout=timeout)
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                raise RuntimeError(f"GPTImage2 生图请求被拒绝 ({resp.status_code}): {resp.text}")
            last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text}")
        except Exception as e:
            last_err = e
            if isinstance(e, RuntimeError) and "请求被拒绝" in str(e):
                raise
        if attempt < retries:
            await asyncio.sleep(min(8, 2 ** (attempt - 1)))

    raise RuntimeError(f"GPTImage2 生图失败（已重试 {retries} 次）: {last_err}")

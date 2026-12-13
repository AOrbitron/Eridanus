# -*- coding: utf-8 -*-
"""
AI 图片生成检测服务（面向低配 2H2G 服务器的轻量云端 + 元数据直检方案）
1. 本地 0 成本元数据直检（SD WebUI PNGInfo / ComfyUI workflow / NovelAI 隐写 / C2PA）
2. Sightengine `models=genai`：本地下载图片字节后通过 POST multipart 上传，规避海外拉取 QQ 图床失败
3. AnimeTrace 二次元辅助交叉判断，与 Sightengine 并发执行
"""

import asyncio
import gzip
import io
import json
import os
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
from PIL import ExifTags, Image as PILImage

from framework_common.utils.system_logger import get_logger
from framework_common.utils.utils import get_local_file_path, is_local_file_path
from run.basic_plugin.service.imgae_search.anime_trace import anime_trace

logger = get_logger(__name__)

SIGHTENGINE_API_URL = "https://api.sightengine.com/1.0/check.json"

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_EXT_TO_MIME = {
    ".jpg": ("image.jpg", "image/jpeg"),
    ".jpeg": ("image.jpg", "image/jpeg"),
    ".png": ("image.png", "image/png"),
    ".webp": ("image.webp", "image/webp"),
    ".gif": ("image.gif", "image/gif"),
    ".bmp": ("image.bmp", "image/bmp"),
}


def _guess_mime_from_bytes(data: bytes, fallback_ext: str = ".jpg") -> Tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image.png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image.jpg", "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image.webp", "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image.gif", "image/gif"
    return _EXT_TO_MIME.get(fallback_ext.lower(), ("image.jpg", "image/jpeg"))


def _build_httpx_client(timeout: float, proxy: Optional[str] = None) -> httpx.AsyncClient:
    kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(10.0, timeout)),
        "follow_redirects": True,
        "trust_env": False,
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return httpx.AsyncClient(**kwargs)
    except TypeError:
        # 兼容旧版 httpx (<0.26) 使用 proxies 参数
        if "proxy" in kwargs:
            p = kwargs.pop("proxy")
            kwargs["proxies"] = p
        return httpx.AsyncClient(**kwargs)


def _get_configured_proxy(config: Any) -> Optional[str]:
    if config is None:
        return None
    try:
        proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy")
        proxy = str(proxy or "").strip()
        return proxy or None
    except Exception:
        return None


async def download_image_bytes(
    img_source: str,
    proxy: Optional[str] = None,
    timeout: float = 20.0,
) -> Tuple[bytes, str, str]:
    """
    下载远程图片或读取本地图片文件，返回 (image_bytes, filename, content_type)。
    远程 URL 优先直连，直连失败且配置了代理时自动回退代理。
    """
    src = str(img_source or "").strip()
    if not src:
        raise ValueError("图片地址为空")

    if is_local_file_path(src):
        local_path = get_local_file_path(src)
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"本地图片不存在: {local_path}")
        with open(local_path, "rb") as f:
            raw = f.read()
        ext = os.path.splitext(local_path)[1]
        filename, content_type = _guess_mime_from_bytes(raw, ext)
        return raw, filename, content_type

    headers = {"User-Agent": _DEFAULT_UA, "Accept": "image/*,*/*;q=0.8"}
    attempts: List[Optional[str]] = [None]
    if proxy:
        attempts.append(proxy)

    last_exc: Optional[Exception] = None
    for use_proxy in attempts:
        try:
            async with _build_httpx_client(timeout=timeout, proxy=use_proxy) as client:
                resp = await client.get(src, headers=headers)
                resp.raise_for_status()
                raw = resp.content
                if not raw:
                    raise ValueError("下载到的图片内容为空")
                ct_header = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                filename, guessed_mime = _guess_mime_from_bytes(raw)
                if ct_header.startswith("image/"):
                    content_type = ct_header
                else:
                    content_type = guessed_mime
                return raw, filename, content_type
        except Exception as exc:
            last_exc = exc
            continue

    raise RuntimeError(f"下载图片失败: {last_exc}")


def _check_novelai_stealth_png(im: PILImage.Image) -> Optional[str]:
    """检测 NovelAI 写入 RGBA Alpha 通道最低位的 stealth_pnginfo / stealth_pngcomp 隐写头。"""
    if im.mode != "RGBA":
        return None
    w, h = im.size
    if w * h > 16_000_000 or w * h < 200:
        return None
    # 仅需读取最前面的像素列即可匹配 15 字节签名 (120 bit)，内存开销极低
    cols_needed = max(1, (120 + h - 1) // h)
    crop = im.crop((0, 0, min(w, cols_needed), h))
    alpha = np.asarray(crop.getchannel("A"), dtype=np.uint8)
    # NovelAI 按列优先（x 外层、y 内层）写入最低有效位
    bits = (alpha.T.reshape(-1) & 1)[:120]
    if bits.size < 120:
        return None
    header_bytes = np.packbits(bits).tobytes()
    if header_bytes.startswith(b"stealth_pngcomp"):
        return "NovelAI (Stealth PNG 压缩隐写)"
    if header_bytes.startswith(b"stealth_pnginfo"):
        return "NovelAI (Stealth PNG 隐写)"
    return None


def inspect_ai_metadata(image_bytes: bytes) -> Dict[str, Any]:
    """
    纯内存、零外部请求检查图片中的 AI 生成元信息（PNGInfo / ComfyUI / NovelAI 隐写 / EXIF / C2PA）。
    返回 {"detected": bool, "source": Optional[str], "evidence": Optional[str]}。
    """
    result: Dict[str, Any] = {"detected": False, "source": None, "evidence": None}
    if not image_bytes:
        return result

    raw_lower = image_bytes.lower()
    # 1. C2PA / JUMBF 数字内容凭证检查（GPT-Image / Firefly / Google Imagen 等）
    if b"c2pa" in raw_lower and (b"jumb" in raw_lower or b"c2pa.actions" in raw_lower or b"c2pa.claim" in raw_lower):
        ai_c2pa_hints = [
            (b"openai", "OpenAI / ChatGPT (C2PA 凭证)"),
            (b"dall-e", "OpenAI DALL-E (C2PA 凭证)"),
            (b"chatgpt", "OpenAI ChatGPT (C2PA 凭证)"),
            (b"adobe firefly", "Adobe Firefly (C2PA 凭证)"),
            (b"firefly", "Adobe Firefly (C2PA 凭证)"),
            (b"trainedalgorithmicmedia", "AI 生成内容 (C2PA trainedAlgorithmicMedia)"),
            (b"google", "Google AI (C2PA 凭证)"),
            (b"midjourney", "Midjourney (C2PA 凭证)"),
        ]
        for token, label in ai_c2pa_hints:
            if token in raw_lower:
                return {"detected": True, "source": label, "evidence": "命中 C2PA 内容凭证标记"}

    # 2. 解析 PNGInfo / EXIF / NovelAI Alpha 隐写
    try:
        with PILImage.open(io.BytesIO(image_bytes)) as im:
            info = im.info or {}

            # 2a. SD WebUI / Forge parameters
            params_val = info.get("parameters")
            if isinstance(params_val, str) and params_val.strip():
                if any(k in params_val for k in ("Steps:", "Sampler:", "CFG scale:", "Negative prompt:")):
                    return {
                        "detected": True,
                        "source": "Stable Diffusion WebUI / Forge",
                        "evidence": "命中 PNGInfo parameters 生成参数",
                    }

            # 2b. ComfyUI workflow / prompt
            for key in ("workflow", "prompt"):
                val = info.get(key)
                if isinstance(val, str) and ("class_type" in val or '"nodes"' in val):
                    return {
                        "detected": True,
                        "source": "ComfyUI",
                        "evidence": f"命中 PNGInfo {key} 工作流元数据",
                    }

            # 2c. NovelAI PNG text chunks
            software = str(info.get("Software") or "")
            source_tag = str(info.get("Source") or "")
            if "novelai" in software.lower() or "novelai" in source_tag.lower():
                return {
                    "detected": True,
                    "source": source_tag.strip() or "NovelAI",
                    "evidence": "命中 PNGInfo NovelAI 来源标记",
                }
            comment = info.get("Comment")
            if isinstance(comment, str) and comment.strip().startswith("{"):
                try:
                    cobj = json.loads(comment)
                    if isinstance(cobj, dict) and {"steps", "scale", "uc"}.issubset(cobj.keys()):
                        return {
                            "detected": True,
                            "source": "NovelAI",
                            "evidence": "命中 PNGInfo Comment 生成参数",
                        }
                except Exception:
                    pass

            # 2d. EXIF 文本字段（JPEG / WebP 保留的参数或软件名）
            try:
                exif = im.getexif()
                if exif:
                    exif_text = " ".join(
                        f"{ExifTags.TAGS.get(k, k)}={v}"
                        for k, v in exif.items()
                        if isinstance(v, (str, bytes))
                    ).lower()
                    if "novelai" in exif_text:
                        return {"detected": True, "source": "NovelAI", "evidence": "命中 EXIF NovelAI 标记"}
                    if "comfyui" in exif_text:
                        return {"detected": True, "source": "ComfyUI", "evidence": "命中 EXIF ComfyUI 标记"}
                    if "stable diffusion" in exif_text or ("steps:" in exif_text and "cfg scale:" in exif_text):
                        return {"detected": True, "source": "Stable Diffusion", "evidence": "命中 EXIF 生成参数"}
                    if "midjourney" in exif_text:
                        return {"detected": True, "source": "Midjourney", "evidence": "命中 EXIF Midjourney 标记"}
            except Exception:
                pass

            # 2e. NovelAI Alpha 隐写（仅 RGBA PNG）
            if im.format == "PNG" and im.mode == "RGBA":
                stealth = _check_novelai_stealth_png(im)
                if stealth:
                    return {"detected": True, "source": stealth, "evidence": "命中 Alpha 通道隐写签名"}
    except Exception as exc:
        logger.debug("[aiArtModerate] 元数据检查跳过: %s", exc)

    return result


def _extract_sightengine_generators(data: Dict[str, Any]) -> List[Tuple[str, float]]:
    """兼容提取 Sightengine 返回中可能包含的各生成器置信度（付费/扩展档位）。"""
    candidates = None
    type_block = data.get("type")
    if isinstance(type_block, dict):
        if isinstance(type_block.get("ai_generators"), dict):
            candidates = type_block["ai_generators"]
        elif isinstance(type_block.get("generators"), dict):
            candidates = type_block["generators"]
    if candidates is None and isinstance(data.get("genai"), dict):
        details = data["genai"].get("details")
        if isinstance(details, dict) and isinstance(details.get("sources"), dict):
            candidates = details["sources"]

    if not isinstance(candidates, dict):
        return []
    parsed: List[Tuple[str, float]] = []
    for name, val in candidates.items():
        try:
            score = float(val)
        except (TypeError, ValueError):
            continue
        if score >= 0.05:
            parsed.append((str(name), round(score * 100.0, 1)))
    parsed.sort(key=lambda x: x[1], reverse=True)
    return parsed[:3]


def _verdict_from_percent(percent: float) -> str:
    if percent >= 85.0:
        return "极高概率为 AI 生成"
    if percent >= 60.0:
        return "较可能为 AI 生成"
    if percent >= 35.0:
        return "介于中间区间（疑似混合或较难判定）"
    return "大概率非 AI 生成"


async def aiArtModerate_detail(
    img_source: str,
    api_user: str,
    api_secret: str,
    *,
    image_bytes: Optional[bytes] = None,
    filename: str = "image.jpg",
    content_type: str = "image/jpeg",
    proxy: Optional[str] = None,
    timeout: float = 25.0,
    include_deepfake: bool = False,
) -> Dict[str, Any]:
    """
    调用 Sightengine `models=genai` 接口（通过本地下载后 POST multipart 二进制上传），
    返回结构化检测结果。
    """
    user = str(api_user or "").strip()
    secret = str(api_secret or "").strip()
    if not user or not secret:
        raise ValueError("未配置 sightengine 的 api_user 或 api_secret")

    if image_bytes is None:
        image_bytes, filename, content_type = await download_image_bytes(
            img_source, proxy=proxy, timeout=min(timeout, 20.0)
        )

    models = "genai,deepfake" if include_deepfake else "genai"
    form_data = {
        "models": models,
        "api_user": user,
        "api_secret": secret,
    }

    attempts: List[Optional[str]] = [None]
    if proxy:
        attempts.append(proxy)

    last_exc: Optional[Exception] = None
    data: Optional[Dict[str, Any]] = None
    for use_proxy in attempts:
        try:
            async with _build_httpx_client(timeout=timeout, proxy=use_proxy) as client:
                resp = await client.post(
                    SIGHTENGINE_API_URL,
                    data=form_data,
                    files={"media": (filename, image_bytes, content_type)},
                )
                try:
                    data = resp.json()
                except Exception:
                    resp.raise_for_status()
                    raise RuntimeError(f"Sightengine 返回非 JSON 响应 (HTTP {resp.status_code})")

                if resp.status_code >= 400 or data.get("status") != "success":
                    err_obj = data.get("error") if isinstance(data, dict) else None
                    if isinstance(err_obj, dict):
                        code = err_obj.get("code", resp.status_code)
                        msg = err_obj.get("message") or str(err_obj)
                        raise RuntimeError(f"Sightengine 接口错误({code}): {msg}")
                    raise RuntimeError(f"Sightengine 请求失败 (HTTP {resp.status_code}): {data}")
                break
        except RuntimeError:
            # 明确的业务/鉴权/配额错误直接抛出，无需切换代理重试
            raise
        except Exception as exc:
            last_exc = exc
            continue

    if data is None:
        raise RuntimeError(f"Sightengine 网络请求失败: {last_exc}")

    type_block = data.get("type") if isinstance(data.get("type"), dict) else {}
    if "ai_generated" not in type_block:
        raise RuntimeError(f"Sightengine 响应缺少 type.ai_generated 字段: {data}")

    score = float(type_block["ai_generated"])
    percent = round(score * 100.0, 1)
    deepfake_percent = (
        round(float(type_block["deepfake"]) * 100.0, 1)
        if "deepfake" in type_block and type_block["deepfake"] is not None
        else None
    )
    operations = (data.get("request") or {}).get("operations")
    generators = _extract_sightengine_generators(data)

    return {
        "ok": True,
        "score": score,
        "percent": percent,
        "verdict": _verdict_from_percent(percent),
        "deepfake_percent": deepfake_percent,
        "generators": generators,
        "operations": operations,
        "raw": data,
    }


async def aiArtModerate(imgurl: str, api_user: str, api_secret: str, proxy: Optional[str] = None) -> float:
    """兼容旧版签名：返回 AI 生成百分比 (0.0 ~ 100.0)。"""
    detail = await aiArtModerate_detail(imgurl, api_user, api_secret, proxy=proxy)
    return detail["percent"]


async def detect_ai_image(img_source: str, config: Any) -> Dict[str, Any]:
    """
    统一 AI 图片检测管线（2H2G 轻量模式）：
    1. 一次性下载图片字节并先跑 0 成本元数据直检（命中则直接确认，省去 Sightengine 额度）
    2. 未命中元数据时并发调用 Sightengine (POST media) 与 AnimeTrace
    3. 输出适合 QQ 直接展示的 `text` 与适合 core_reply 函数调用的 `llm_msg`
    """
    proxy = _get_configured_proxy(config)
    se_cfg = {}
    try:
        se_cfg = (config.ai_generated_art.config or {}).get("sightengine", {}) or {}
    except Exception:
        se_cfg = {}

    api_user = str(se_cfg.get("api_user") or "").strip()
    api_secret = str(se_cfg.get("api_secret") or "").strip()
    include_deepfake = bool(se_cfg.get("include_deepfake", False))

    image_bytes: Optional[bytes] = None
    filename = "image.jpg"
    content_type = "image/jpeg"
    download_err: Optional[str] = None

    try:
        image_bytes, filename, content_type = await download_image_bytes(img_source, proxy=proxy)
    except Exception as exc:
        download_err = str(exc)
        logger.warning("[aiArtModerate] 预下载图片失败: %s", exc)

    # 1. 元数据直检
    meta = inspect_ai_metadata(image_bytes) if image_bytes else {"detected": False, "source": None, "evidence": None}
    if meta["detected"]:
        source = meta["source"] or "AI 生成工具"
        evidence = meta["evidence"] or "命中 AI 元数据"
        text = (
            f"【AI 图片检测】\n"
            f"结论：确认为 AI 生成（100%）\n"
            f"依据：{evidence}（来源：{source}，未消耗云端检测额度）"
        )
        llm_msg = f"确认为 AI 生成（元数据实锤：{source}，{evidence}）。"
        return {
            "ok": True,
            "verdict": "确认为 AI 生成",
            "ai_probability": 100.0,
            "metadata_hit": meta,
            "sightengine": None,
            "animetrace": None,
            "text": text,
            "llm_msg": llm_msg,
        }

    # 2. 并发执行 Sightengine 与 AnimeTrace
    async def _run_sightengine():
        if not api_user or not api_secret:
            return {"ok": False, "skipped": True, "error": "未配置 Sightengine 凭据"}
        if image_bytes is None:
            return {"ok": False, "skipped": False, "error": download_err or "图片下载失败"}
        return await aiArtModerate_detail(
            img_source,
            api_user,
            api_secret,
            image_bytes=image_bytes,
            filename=filename,
            content_type=content_type,
            proxy=proxy,
            include_deepfake=include_deepfake,
        )

    async def _run_animetrace():
        res = await anime_trace(img_source)
        if isinstance(res, (list, tuple)) and len(res) >= 3 and isinstance(res[2], bool):
            return {"ok": True, "is_ai": bool(res[2])}
        return {"ok": False, "error": "AnimeTrace 未返回有效结果"}

    se_res, at_res = await asyncio.gather(_run_sightengine(), _run_animetrace(), return_exceptions=True)

    if isinstance(se_res, Exception):
        logger.warning("[aiArtModerate] Sightengine 调用失败: %s", se_res)
        se_info: Dict[str, Any] = {"ok": False, "skipped": False, "error": str(se_res)}
    else:
        se_info = se_res

    if isinstance(at_res, Exception):
        logger.warning("[aiArtModerate] AnimeTrace 调用失败: %s", at_res)
        at_info: Dict[str, Any] = {"ok": False, "error": str(at_res)}
    else:
        at_info = at_res

    # 3. 汇总综合结论与展示文本
    lines = ["【AI 图片检测】"]
    llm_parts: List[str] = []
    verdict = "检测失败"
    ai_prob: Optional[float] = None
    any_ok = False

    if se_info.get("ok"):
        any_ok = True
        ai_prob = float(se_info["percent"])
        verdict = str(se_info["verdict"])
        # 若 Sightengine 分数较低但 AnimeTrace 二次元模型明确检出 AI，给出补充提示
        if ai_prob < 60.0 and at_info.get("ok") and at_info.get("is_ai") is True:
            verdict = "疑似 AI 二次元插画（建议结合画风细节复核）"

        lines.append(f"综合结论：{verdict}")
        se_line = f"Sightengine：AI 生成概率 {ai_prob:.1f}%"
        if se_info.get("generators"):
            gen_str = " / ".join(f"{name} {pct:.0f}%" for name, pct in se_info["generators"])
            se_line += f"（疑似来源：{gen_str}）"
        lines.append(se_line)
        llm_parts.append(f"Sightengine 判定 AI 生成概率为 {ai_prob:.1f}%（{verdict}）")

        if se_info.get("deepfake_percent") is not None:
            df_pct = float(se_info["deepfake_percent"])
            lines.append(f"Deepfake 换脸概率：{df_pct:.1f}%")
            llm_parts.append(f"Deepfake 换脸概率 {df_pct:.1f}%")

        if se_info.get("operations") is not None:
            logger.info(
                "[aiArtModerate] Sightengine 完成: ai_generated=%.1f%%, operations=%s",
                ai_prob,
                se_info["operations"],
            )
    else:
        if se_info.get("skipped"):
            lines.append("Sightengine：未配置（可在 ai_generated_art/config.yaml 填写 sightengine 凭据）")
            llm_parts.append("Sightengine 未配置")
        else:
            lines.append(f"Sightengine：检测失败（{se_info.get('error', '未知错误')}）")
            llm_parts.append(f"Sightengine 调用失败：{se_info.get('error', '未知错误')}")

    if at_info.get("ok"):
        any_ok = True
        is_ai_anime = bool(at_info["is_ai"])
        at_label = "疑似 AI 作品" if is_ai_anime else "未检出 AI 特征"
        lines.append(f"AnimeTrace(仅二次元参考)：{at_label}")
        llm_parts.append(f"AnimeTrace(仅针对二次元插画，写实图不适用) 结果：{at_label}")
        if not se_info.get("ok"):
            verdict = "疑似 AI 作品（仅 AnimeTrace 参考）" if is_ai_anime else "暂未检出 AI 特征（仅 AnimeTrace 参考）"
            lines.insert(1, f"综合结论：{verdict}")
    else:
        lines.append("AnimeTrace(仅二次元参考)：调用失败或限流")
        llm_parts.append("AnimeTrace 调用失败")

    if not any_ok:
        lines.insert(1, "综合结论：检测失败，请稍后重试或检查网络与 Sightengine 配置")

    return {
        "ok": any_ok,
        "verdict": verdict,
        "ai_probability": ai_prob,
        "metadata_hit": meta,
        "sightengine": se_info,
        "animetrace": at_info,
        "text": "\n".join(lines),
        "llm_msg": "；".join(llm_parts),
    }

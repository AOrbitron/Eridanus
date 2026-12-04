# -*- coding: utf-8 -*-
"""YouTube 本地链接解析：提取视频信息与封面，绘制预览卡片，并接入统一的视频/音频下载流程。"""

import asyncio
import copy
import os
import re
from datetime import datetime

import httpx

from developTools.utils.logger import get_logger
from framework_common.manshuo_draw.manshuo_draw import manshuo_draw
from run.streaming_media.service.youtube.youtube_tools import get_img, get_info, get_proxy
from .common import COMMON_HEADER, filepath_init, json_init, no_draw_type

logger = get_logger("Link_parsing.youtube")

YOUTUBE_ID_RE = re.compile(
    r"(?:youtu\.be\/|(?:www\.|m\.|music\.)?youtube\.com\/(?:watch\?(?:.*&)?v=|embed\/|shorts\/|live\/))([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)


def extract_youtube_video_id(url: str) -> str | None:
    if not isinstance(url, str):
        return None
    m = YOUTUBE_ID_RE.search(url)
    return m.group(1) if m else None


def _format_duration(seconds) -> str:
    try:
        total = int(seconds)
        if total <= 0:
            return ""
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
    except (TypeError, ValueError):
        return ""


def _format_upload_date(upload_date) -> str:
    text = str(upload_date or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text


def _format_count(value) -> str:
    try:
        n = int(value)
        if n >= 10000:
            return f"{n / 10000:.1f}万"
        return str(n)
    except (TypeError, ValueError):
        return ""


async def _fetch_oembed_info(video_id: str, proxy: str | None = None) -> dict:
    """轻量回退：通过 YouTube 官方 oEmbed 接口获取标题、作者与缩略图（无需 JS 解算/Cookie）。"""
    canonical = f"https://www.youtube.com/watch?v={video_id}"
    oembed_url = f"https://www.youtube.com/oembed?url={canonical}&format=json"
    eff_proxy = proxy or get_proxy()
    proxies = {"http://": eff_proxy, "https://": eff_proxy} if eff_proxy else None
    async with httpx.AsyncClient(
        headers=COMMON_HEADER,
        proxies=proxies,
        follow_redirects=True,
        timeout=httpx.Timeout(15, connect=8),
    ) as client:
        resp = await client.get(oembed_url)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}


async def youtube(url, filepath=None, proxy=None, type_check=None):
    """解析 YouTube 链接，生成带封面的解析卡片并返回统一 link_prising 结果字典。"""
    result = copy.deepcopy(json_init)
    video_id = extract_youtube_video_id(str(url))
    if not video_id:
        result["reason"] = "未找到有效的 YouTube 视频链接"
        return result

    if filepath is None:
        filepath = filepath_init
    os.makedirs(filepath, exist_ok=True)

    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    eff_proxy = proxy or get_proxy()

    title = ""
    uploader = ""
    pub_time = ""
    duration_str = ""
    view_str = ""
    description = ""
    thumbnail_url = ""

    # 1. 优先使用 yt-dlp 提取完整元数据（复用 Cookie + EJS + 多级回退）
    try:
        info = await asyncio.to_thread(get_info, video_id, True)
        if isinstance(info, dict):
            title = str(info.get("title") or "").strip()
            uploader = str(info.get("uploader") or info.get("channel") or "").strip()
            pub_time = _format_upload_date(info.get("upload_date"))
            if not pub_time and info.get("timestamp"):
                try:
                    pub_time = datetime.fromtimestamp(float(info["timestamp"])).strftime("%Y-%m-%d")
                except Exception:
                    pass
            duration_str = _format_duration(info.get("duration"))
            view_str = _format_count(info.get("view_count"))
            description = str(info.get("description") or "").strip()
            thumbnail_url = str(info.get("thumbnail") or "").strip()
    except Exception as e:
        logger.warning(f"YouTube yt-dlp 元数据提取失败 ({video_id})，尝试 oEmbed 回退: {e}")

    # 2. 若标题或缩略图缺失，使用 oEmbed 补全
    if not title or not thumbnail_url:
        try:
            oembed = await _fetch_oembed_info(video_id, proxy=eff_proxy)
            title = title or str(oembed.get("title") or "").strip()
            uploader = uploader or str(oembed.get("author_name") or "").strip()
            thumbnail_url = thumbnail_url or str(oembed.get("thumbnail_url") or "").strip()
        except Exception as e:
            logger.warning(f"YouTube oEmbed 补全失败 ({video_id}): {e}")

    if not title:
        title = f"YouTube 视频 ({video_id})"
    if not uploader:
        uploader = "YouTube"

    # 3. 本地下载封面图（统一走代理，避免 manshuo_draw 直连 i.ytimg.com 超时失败）
    extra_thumb_urls = [thumbnail_url] if thumbnail_url else []
    cover_path = await get_img(
        video_id,
        output_dir=filepath,
        proxy=eff_proxy,
        extra_urls=extra_thumb_urls,
    )

    meta_parts = []
    if duration_str:
        meta_parts.append(f"时长: {duration_str}")
    if view_str:
        meta_parts.append(f"播放: {view_str}")
    meta_line = "  |  ".join(meta_parts)

    desc_snippet = description[:180].replace("\r", "")
    if len(description) > 180:
        desc_snippet += "..."
    desc_text = f"{meta_line}\n{desc_snippet}".strip() if meta_line else desc_snippet

    context = f"[title]{title}[/title]\n[des]{desc_text or canonical_url}[/des]"
    pic_url = thumbnail_url or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

    result.update({
        "status": True,
        "soft_type": "youtube",
        "url": canonical_url,
        "video_id": video_id,
        "title": title,
        "des": desc_text,
        "user_name": uploader,
        "time": pub_time,
        "video_url": canonical_url,
        "video_options": [{
            "url": canonical_url,
            "type": "video",
            "soft_type": "youtube",
            "video_id": video_id,
        }],
        "audio_url": canonical_url,
        "pic_url_list": [pic_url],
        "content": {"text": context, "type": "video"},
    })

    # 4. 绘制预览卡片；若绘制失败则直接回退发送原始封面图
    if type_check not in no_draw_type:
        if cover_path and os.path.isfile(cover_path) and os.path.getsize(cover_path) > 512:
            try:
                draw_json = [
                    {"type": "basic_set", "debug": False, "proxy": eff_proxy},
                    {"type": "backdrop", "subtype": "one_color"},
                    {
                        "type": "avatar",
                        "subtype": "common",
                        "img": [],
                        "upshift_extra": 20,
                        "content": [f"[name]{uploader}[/name]\n[time]{pub_time or 'YouTube'}[/time]"],
                    },
                    {
                        "type": "img",
                        "subtype": "common_with_des_right",
                        "img": [cover_path],
                        "content": [context],
                    },
                ]
                result["pic_path"] = await manshuo_draw(draw_json)
            except Exception as e:
                logger.warning(f"YouTube 预览卡片绘制失败，回退直接发送封面图: {e}")
                result["pic_path"] = cover_path
        else:
            logger.warning(f"YouTube 封面图下载失败 ({video_id})，仅返回文本解析结果")

    return result

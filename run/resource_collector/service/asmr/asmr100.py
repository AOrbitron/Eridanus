import asyncio
import os
import random
import re
import urllib.parse
import zipfile
from typing import Any, Dict, List, Optional

import httpx

_PRECOMPRESSED_AUDIO_EXTS = {".mp3", ".m4a", ".webm", ".ogg", ".flac", ".aac", ".opus", ".mp4"}


def _build_client(proxy: Optional[str] = None, timeout: float = 30.0) -> httpx.AsyncClient:
    p = str(proxy or "").strip() if not isinstance(proxy, dict) else (
        proxy.get("https://") or proxy.get("http://") or proxy.get("https") or proxy.get("http") or ""
    )
    kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(10.0, timeout)),
        "follow_redirects": True,
        "trust_env": False,
    }
    if p:
        kwargs["proxy"] = p
    try:
        return httpx.AsyncClient(**kwargs)
    except TypeError:
        if "proxy" in kwargs:
            kwargs["proxies"] = kwargs.pop("proxy")
        return httpx.AsyncClient(**kwargs)


def _normalize_work_id(raw_id: Any) -> str:
    """从 RJ01234567 / https://asmr.one/work/RJ254160 / 254160 中提取 API 所需的纯数字 ID。"""
    text = str(raw_id or "").strip()
    m = re.search(r"RJ0*(\d+)", text, re.IGNORECASE)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d+)", text)
    if m2:
        return m2.group(1).lstrip("0") or m2.group(1)
    return ""


def _collect_tracks_recursive(node, results):
    """递归遍历 tracks 树，收集所有音频文件"""
    if isinstance(node, list):
        for item in node:
            _collect_tracks_recursive(item, results)
    elif isinstance(node, dict):
        if "children" in node and isinstance(node["children"], list):
            _collect_tracks_recursive(node["children"], results)

        media_url = node.get("mediaStreamUrl") or node.get("mediaDownloadUrl") or node.get("streamUrl")
        title = node.get("title", "")
        if media_url:
            ext = "." + title.split(".")[-1].lower() if "." in title else ""
            if ext in [".mp3", ".m4a", ".webm", ".ogg", ".flac", ".wav", ".aac", ".opus"]:
                results.append([media_url, title])


async def get_info(data, proxies=None, mode="default"):
    if mode == "random":
        index = random.randint(0, len(data["works"]) - 1)
        work = data["works"][index]
    elif mode == "download":
        work = data
    else:
        work = data["works"][0]

    wid = work["id"]
    source_id = work.get("source_id") or f"RJ{wid}"
    title = work.get("title", f"ASMR_{source_id}")
    nsfw = work.get("nsfw", False)
    mainCoverUrl = work.get("mainCoverUrl", "")
    new_url = f"https://api.asmr-200.com/api/tracks/{wid}?v=1"

    async with _build_client(proxy=proxies, timeout=30.0) as client:
        response = await client.get(new_url)
        response.raise_for_status()
        tracks_data = response.json()

    media_urls = []
    _collect_tracks_recursive(tracks_data, media_urls)

    final_data = {
        "id": wid,
        "source_id": source_id,
        "title": title,
        "source_url": f"https://asmr.one/work/{source_id}",
        "nsfw": nsfw,
        "mainCoverUrl": mainCoverUrl,
        "media_urls": media_urls,
    }
    return final_data


async def random_asmr_100(proxy=None):
    url = "https://api.asmr-200.com/api/works?order=betterRandom"
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()
    return await get_info(data, proxy)


async def latest_asmr_100(proxy=None):
    url = "https://api.asmr-200.com/api/works?order=create_date&sort=desc&page=1&subtitle=0"
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()
    return await get_info(data, proxy)


async def choose_from_latest_asmr_100(proxy=None):
    url = "https://api.asmr-200.com/api/works?order=create_date&sort=desc&page=1&subtitle=0"
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()
    return await get_info(data, proxy, "random")


async def choose_from_hotest_asmr_100(proxy=None):
    url = "https://api.asmr-200.com/api/recommender/popular"
    payload = {"keyword": " ", "page": 1, "subtitle": 0, "localSubtitledWorks": [], "withPlaylistStatus": []}
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    return await get_info(data, proxy, "random")


async def search_asmr_100(keyword: str, proxy=None, limit: int = 8, page: int = 1) -> List[Dict[str, Any]]:
    """按关键词搜索 asmr.one 作品列表（按下载热度排序）。"""
    kw = str(keyword or "").strip()
    if not kw:
        return []
    encoded = urllib.parse.quote(kw, safe="")
    url = f"https://api.asmr-200.com/api/search/{encoded}?order=dl_count&sort=desc&page={max(1, int(page))}&subtitle=0"
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()

    works = data.get("works") if isinstance(data, dict) else []
    results: List[Dict[str, Any]] = []
    for w in (works or [])[: max(1, int(limit))]:
        wid = w.get("id")
        source_id = w.get("source_id") or (f"RJ{wid}" if wid else "")
        vas = [v.get("name", "") for v in (w.get("vas") or []) if isinstance(v, dict) and v.get("name")]
        circle = (w.get("circle") or {}).get("name", "") if isinstance(w.get("circle"), dict) else ""
        tags = [t.get("name", "") for t in (w.get("tags") or [])[:5] if isinstance(t, dict) and t.get("name")]
        results.append(
            {
                "id": wid,
                "source_id": source_id,
                "title": w.get("title", "未知标题"),
                "nsfw": bool(w.get("nsfw", False)),
                "vas": vas,
                "circle": circle,
                "tags": tags,
                "source_url": f"https://asmr.one/work/{source_id}" if source_id else "",
                "mainCoverUrl": w.get("mainCoverUrl") or "",
            }
        )
    return results


async def parse_from_asmr_id(id, proxy=None):
    """解析指定 RJ 号、数字 ID 或 asmr.one 链接中的作品与音轨列表。"""
    work_id = _normalize_work_id(id)
    if not work_id:
        raise ValueError(f"无效的 ASMR 作品 ID 或链接: {id!r}")
    url = f"https://api.asmr-200.com/api/workInfo/{work_id}"
    async with _build_client(proxy=proxy, timeout=30.0) as client:
        response = await client.get(url)
        response.raise_for_status()
        return await get_info(response.json(), proxy, "download")


def package_asmr_audio_zip(
    file_paths: List[str],
    output_dir: str,
    title: str,
    source_id: str = "",
) -> str:
    """
    将下载好的 ASMR 音轨直接打包为单个 ZIP 压缩包（不再解码合并音频，保留原轨且低内存）。
    对已压缩音频格式使用 ZIP_STORED 节省 CPU，对 WAV 等无损未压缩格式使用 ZIP_DEFLATED。
    """
    valid_files = [p for p in file_paths if p and os.path.isfile(p) and os.path.getsize(p) > 0]
    if not valid_files:
        raise ValueError("没有可打包的有效音频文件")

    os.makedirs(output_dir, exist_ok=True)
    safe_title = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(title or "asmr")).strip(" .")
    if len(safe_title) > 80:
        safe_title = safe_title[:80].rstrip(" ._")
    prefix = f"{source_id}_" if source_id and not safe_title.startswith(source_id) else ""
    zip_name = f"{prefix}{safe_title or 'asmr'}.zip"
    zip_path = os.path.abspath(os.path.join(output_dir, zip_name))

    used_names = set()
    tmp_zip_path = f"{zip_path}.{os.getpid()}.{random.randint(1000, 9999)}.tmp"
    try:
        with zipfile.ZipFile(tmp_zip_path, "w") as zf:
            for idx, fpath in enumerate(valid_files, 1):
                base = os.path.basename(fpath)
                if base in used_names:
                    stem, ext = os.path.splitext(base)
                    base = f"{idx:02d}_{stem}{ext}"
                used_names.add(base)
                ext = os.path.splitext(base)[1].lower()
                comp = zipfile.ZIP_STORED if ext in _PRECOMPRESSED_AUDIO_EXTS else zipfile.ZIP_DEFLATED
                zf.write(fpath, arcname=base, compress_type=comp)
        os.replace(tmp_zip_path, zip_path)
    except Exception:
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass
        raise

    if not os.path.isfile(zip_path) or os.path.getsize(zip_path) <= 0:
        raise RuntimeError(f"打包 ZIP 失败，文件无效: {zip_path}")
    return zip_path

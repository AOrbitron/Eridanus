# -*- coding: utf-8 -*-
"""meme-generator 可选扩展字体包异步下载器。

默认不主动下载（由 meme.config.yaml 的 auto_download_fonts 控制，默认 false）。
开启后仅在本地字体目录缺失文件时后台异步流式下载并校验 SHA-256，不阻塞事件循环。
同时支持两种远端地址：
1. 字体仓库 raw 根目录（含 manifest.json 与 fonts/<字体>），兼容 GitCode / GitHub；
2. 单个 .zip 字体压缩包直链（例如 Release 附件）。
"""
import asyncio
import base64
import hashlib
import os
import zipfile
from pathlib import Path
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

import httpx

DEFAULT_FONTS_DIR = "data/pictures/giftoolbox/fonts"
DEFAULT_FONT_URLS = (
    "https://api.gitcode.com/api/v5/repos/faasf/Eridanus-meme-fonts/raw?ref=main",
    "https://raw.githubusercontent.com/AOrbitron/Eridanus-meme-fonts/main",
)
ALLOWED_FONT_EXTS = (".ttf", ".otf", ".ttc")

# 独立字体仓库 AOrbitron/Eridanus-meme-fonts 的默认清单（远端 manifest.json 不可达时兜底）
DEFAULT_FONT_MANIFEST = (
    {"name": "Aller_Bd.ttf", "path": "fonts/Aller_Bd.ttf", "size": 128368, "sha256": "8518454f34e629edae988ecbdb35196519695fa0ce0f212270b2aa1d3d335069"},
    {"name": "FZKATJW.ttf", "path": "fonts/FZKATJW.ttf", "size": 2852808, "sha256": "d3988cdca576ea293487944aac33855fa6f92ab9a163f42b198339db00b0b596"},
    {"name": "FZSEJW.ttf", "path": "fonts/FZSEJW.ttf", "size": 3561264, "sha256": "dc9862417e867e7018c0e87a6bf9677a8fde25ab504bfcb05e5926c24a02e3c8"},
    {"name": "FZSJ-QINGCRJ.ttf", "path": "fonts/FZSJ-QINGCRJ.ttf", "size": 4341676, "sha256": "40df2ae9d2ea46549b141947492e7111240fd2385fd2cc5355bf4708bb086983"},
    {"name": "FZXS14.ttf", "path": "fonts/FZXS14.ttf", "size": 2258080, "sha256": "c1bfb94df96b5e907a0a07c87ab79d50703bd887c0d953e75aa2ea8620e25193"},
    {"name": "GlowSansSC-Normal-Heavy.otf", "path": "fonts/GlowSansSC-Normal-Heavy.otf", "size": 9241072, "sha256": "6f7c4704c1ebf564cbd5fbefed3f497fc7d735521364debe2feb3b38153ec321"},
    {"name": "HiraginoMin-W5-90-RKSJ-H-2.ttc", "path": "fonts/HiraginoMin-W5-90-RKSJ-H-2.ttc", "size": 6896064, "sha256": "52b1b0e94d3a8af284ca0d57c23e74aaed003859c597d047c4b0c3411f451ed7"},
    {"name": "Neo Sans Bold.ttf", "path": "fonts/Neo Sans Bold.ttf", "size": 77040, "sha256": "a16697363125301eb3ef47fd308c94b6924a0932d6f3b8b70194cc38869eac52"},
    {"name": "NotoSansSC-Bold.ttf", "path": "fonts/NotoSansSC-Bold.ttf", "size": 10550116, "sha256": "297c1dd08c6176525405620d8425213906a7759cc3fe2b8dfa22991163bead36"},
    {"name": "NotoSansSC-Regular.ttf", "path": "fonts/NotoSansSC-Regular.ttf", "size": 10560380, "sha256": "ae82f4e2a55e1316a55bcc1d05e9555ce08d8bda07e893b486896b626fd852ff"},
    {"name": "NotoSerifSC-Bold.otf", "path": "fonts/NotoSerifSC-Bold.otf", "size": 11728184, "sha256": "fbb49fb1f7851e663b683d85d1cc8e81cda8c0a227f24964d067b188b8cba946"},
    {"name": "NotoSerifSC-Regular.otf", "path": "fonts/NotoSerifSC-Regular.otf", "size": 11214632, "sha256": "4f05a61b6543b1e595cfdf98b915b8e80ae804d5d0df5aa6ab0ca75bac296699"},
    {"name": "RoGSanSrfStd-Bd.otf", "path": "fonts/RoGSanSrfStd-Bd.otf", "size": 1347308, "sha256": "299f361bd5ca959494799fe804046aa7ccae1748ceaebad927ad95a9737a312c"},
    {"name": "consola.ttf", "path": "fonts/consola.ttf", "size": 459180, "sha256": "c6e6ce8119fdd47ec6a5449a08e2d2ad7f41ea03143aae193068ed9fa58eaebc"},
    {"name": "上首方糖体.ttf", "path": "fonts/上首方糖体.ttf", "size": 2338604, "sha256": "040b439cd7eecc6653e257942d51aa0034422182e362a7641cbe20b879b9c0ec"},
    {"name": "庞门正道粗书体.ttf", "path": "fonts/庞门正道粗书体.ttf", "size": 11094836, "sha256": "06b2048c592b1dae43b7ab895c941fbc7cfe11060da1c0cb8e68cb178ae6735a"},
)


def _is_direct_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "gitcode.com" or host.endswith(".gitcode.com")


def _client_kwargs(url: str, timeout: float, proxy: str | None) -> dict:
    kwargs = {
        "headers": {"User-Agent": "Eridanus-MemeFonts/1.0"},
        "timeout": httpx.Timeout(timeout, connect=15.0),
        "follow_redirects": True,
    }
    if _is_direct_host(url):
        kwargs["trust_env"] = False
    elif proxy:
        kwargs["proxy"] = proxy
    return kwargs


def _join_raw_url(base_url: str, rel_path: str) -> str:
    """拼接基础地址与相对路径，完整保留原有查询参数（如 ?ref=main）。"""
    parts = urlsplit(base_url)
    encoded = "/".join(quote(part, safe="") for part in rel_path.lstrip("/").split("/"))
    joined_path = f"{parts.path.rstrip('/')}/{encoded}"
    return urlunsplit((parts.scheme, parts.netloc, joined_path, parts.query, parts.fragment))


def _gitcode_contents_url(raw_url: str) -> str | None:
    """GitCode v5 /raw/ 接口对含空格文件名可能返回 404，自动转为同路径 /contents/ 接口兜底。"""
    parts = urlsplit(raw_url)
    host = (parts.hostname or "").lower()
    if host != "api.gitcode.com" or "/raw/" not in parts.path:
        return None
    contents_path = parts.path.replace("/raw/", "/contents/", 1)
    return urlunsplit((parts.scheme, parts.netloc, contents_path, parts.query, parts.fragment))


def _file_valid(path: Path, expected_size: int | None = None, expected_sha256: str | None = None) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size <= 0:
        return False
    if expected_size and stat.st_size != int(expected_size):
        return False
    if expected_sha256:
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
        except OSError:
            return False
        return h.hexdigest().lower() == expected_sha256.lower()
    return True


def _missing_items(fonts_dir: Path, items: list[dict]) -> list[dict]:
    missing = []
    for item in items:
        name = os.path.basename(str(item.get("name") or "")).strip()
        if not name or not name.lower().endswith(ALLOWED_FONT_EXTS):
            continue
        dst = fonts_dir / name
        if not _file_valid(dst, item.get("size"), item.get("sha256")):
            missing.append({
                "name": name,
                "path": str(item.get("path") or f"fonts/{name}"),
                "size": item.get("size"),
                "sha256": item.get("sha256"),
            })
    return missing


def _extract_zip_fonts(zip_path: Path, fonts_dir: Path) -> int:
    """安全解压 zip 中的字体文件（防路径穿越，仅提取白名单后缀）。"""
    os.makedirs(fonts_dir, exist_ok=True)
    extracted = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = os.path.basename(info.filename.replace("\\", "/")).strip()
            if not name or not name.lower().endswith(ALLOWED_FONT_EXTS):
                continue
            dst = fonts_dir / name
            tmp = fonts_dir / f".{name}.tmp"
            try:
                with zf.open(info, "r") as src, open(tmp, "wb") as out:
                    while True:
                        buf = src.read(256 * 1024)
                        if not buf:
                            break
                        out.write(buf)
                os.replace(tmp, dst)
                extracted += 1
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
    return extracted


async def _download_gitcode_contents(url: str, dst: Path, timeout: float, proxy: str | None, expected_sha256: str | None = None) -> bool:
    tmp = dst.parent / f".{dst.name}.tmp"
    await asyncio.to_thread(os.makedirs, dst.parent, exist_ok=True)
    try:
        async with httpx.AsyncClient(**_client_kwargs(url, timeout, proxy)) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return False
            data = resp.json()
            encoded = data.get("content") if isinstance(data, dict) else None
            if not isinstance(encoded, str) or not encoded:
                return False
            raw = await asyncio.to_thread(base64.b64decode, encoded)
        if expected_sha256 and hashlib.sha256(raw).hexdigest().lower() != expected_sha256.lower():
            return False

        def _write_atomic():
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, dst)

        await asyncio.to_thread(_write_atomic)
        return True
    except asyncio.CancelledError:
        await asyncio.to_thread(tmp.unlink, missing_ok=True)
        raise
    except Exception:
        await asyncio.to_thread(tmp.unlink, missing_ok=True)
        return False


async def _stream_to_file(url: str, dst: Path, timeout: float, proxy: str | None, expected_sha256: str | None = None) -> bool:
    tmp = dst.parent / f".{dst.name}.tmp"
    await asyncio.to_thread(os.makedirs, dst.parent, exist_ok=True)
    hasher = hashlib.sha256() if expected_sha256 else None
    try:
        async with httpx.AsyncClient(**_client_kwargs(url, timeout, proxy)) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    fallback_url = _gitcode_contents_url(url) if resp.status_code == 404 else None
                    if fallback_url:
                        return await _download_gitcode_contents(fallback_url, dst, timeout, proxy, expected_sha256)
                    return False
                f = await asyncio.to_thread(open, tmp, "wb")
                try:
                    async for chunk in resp.aiter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        if hasher is not None:
                            hasher.update(chunk)
                        await asyncio.to_thread(f.write, chunk)
                finally:
                    await asyncio.to_thread(f.close)
        if hasher is not None and hasher.hexdigest().lower() != expected_sha256.lower():
            await asyncio.to_thread(tmp.unlink, missing_ok=True)
            return False
        await asyncio.to_thread(os.replace, tmp, dst)
        return True
    except asyncio.CancelledError:
        await asyncio.to_thread(tmp.unlink, missing_ok=True)
        raise
    except Exception:
        await asyncio.to_thread(tmp.unlink, missing_ok=True)
        return False


async def _fetch_manifest(base_urls: list[str], proxy: str | None) -> list[dict]:
    for base in base_urls:
        if base.lower().endswith(".zip"):
            continue
        url = _join_raw_url(base, "manifest.json")
        try:
            async with httpx.AsyncClient(**_client_kwargs(url, 15.0, proxy)) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                files = data.get("files") if isinstance(data, dict) else None
                if isinstance(files, list) and files:
                    return files
        except asyncio.CancelledError:
            raise
        except Exception:
            continue
    return [dict(item) for item in DEFAULT_FONT_MANIFEST]


async def download_missing_fonts(
    fonts_dir: str | Path = DEFAULT_FONTS_DIR,
    urls: list[str] | tuple[str, ...] | None = None,
    *,
    timeout: float = 120.0,
    proxy: str | None = None,
    logger=None,
) -> tuple[int, int]:
    """检查并异步下载缺失的 meme 专用字体，返回 (本次成功下载数, 剩余缺失数)。"""
    target_dir = Path(fonts_dir)
    source_urls = [str(u).strip() for u in (urls or DEFAULT_FONT_URLS) if str(u).strip()]
    if not source_urls:
        return 0, 0

    raw_urls = [u for u in source_urls if not u.lower().endswith(".zip")]
    zip_urls = [u for u in source_urls if u.lower().endswith(".zip")]

    manifest = await _fetch_manifest(raw_urls, proxy)
    missing = await asyncio.to_thread(_missing_items, target_dir, manifest)
    if not missing:
        return 0, 0

    if logger:
        logger.info(f"[giftoolbox.meme] 检测到缺失 {len(missing)} 个专用字体，开始后台异步下载...")

    downloaded = 0

    # 1. 若配置了 .zip 压缩包源，优先整包下载解压
    for zurl in zip_urls:
        if not missing:
            break
        zip_tmp = target_dir / ".meme_fonts_pack.zip"
        ok = await _stream_to_file(zurl, zip_tmp, max(timeout, 180.0), proxy)
        if not ok:
            if logger:
                logger.warning(f"[giftoolbox.meme] 字体压缩包下载失败，尝试下一个源: {zurl}")
            continue
        try:
            count = await asyncio.to_thread(_extract_zip_fonts, zip_tmp, target_dir)
            downloaded += count
            missing = await asyncio.to_thread(_missing_items, target_dir, manifest)
        except Exception as exc:
            if logger:
                logger.warning(f"[giftoolbox.meme] 字体压缩包解压失败: {type(exc).__name__}: {exc}")
        finally:
            await asyncio.to_thread(zip_tmp.unlink, missing_ok=True)

    # 2. 按仓库 raw 根目录逐文件下载剩余缺失字体
    remaining = []
    for item in missing:
        dst = target_dir / item["name"]
        ok = False
        for base in raw_urls:
            file_url = _join_raw_url(base, item["path"])
            ok = await _stream_to_file(file_url, dst, timeout, proxy, item.get("sha256"))
            if ok:
                downloaded += 1
                if logger:
                    logger.info(f"[giftoolbox.meme] 字体已下载 ({downloaded}/{len(missing)}): {item['name']}")
                break
        if not ok:
            remaining.append(item["name"])
            if logger:
                logger.warning(f"[giftoolbox.meme] 字体下载失败: {item['name']}")

    if logger:
        if not remaining:
            logger.info(f"[giftoolbox.meme] 专用字体已全部就绪（本次下载 {downloaded} 个）")
        else:
            logger.warning(f"[giftoolbox.meme] 字体下载完成：成功 {downloaded} 个，仍有 {len(remaining)} 个未获取")
    return downloaded, len(remaining)

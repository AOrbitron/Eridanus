# -*- coding: utf-8 -*-
"""
统一联网搜索与网页正文读取引擎（面向 2H2G 轻量部署）：
- 搜索：并发调用 DuckDuckGo HTML 与 Bing CN（无硬编码个人 Cookie、无失效公共 SearXNG 节点），自动 URL 解码与去重
- 读网页：优先直连读取并提取正文（兼容 httpx 0.27/0.28+ 代理回退、防超时、防超大正文爆上下文），
  遇到 JS 渲染页/反爬空壳时自动回退 Jina Reader (r.jina.ai) 获取干净 Markdown
"""

import asyncio
import base64
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

_DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

_BINARY_EXTS = (
    ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".msi", ".apk", ".dmg",
    ".iso", ".pdf", ".mp4", ".mkv", ".avi", ".mp3", ".wav", ".flac",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bin",
)


def _get_proxy(config: Any = None) -> Optional[str]:
    if config is None:
        return None
    try:
        p = str(config.common_config.basic_config.get("proxy", {}).get("http_proxy") or "").strip()
        return p or None
    except Exception:
        return None


def _build_client(timeout: float = 15.0, proxy: Optional[str] = None, headers: Optional[dict] = None) -> httpx.AsyncClient:
    kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(8.0, timeout)),
        "follow_redirects": True,
        "trust_env": False,
        "headers": headers or _DEFAULT_HEADERS,
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return httpx.AsyncClient(**kwargs)
    except TypeError:
        if "proxy" in kwargs:
            kwargs["proxies"] = kwargs.pop("proxy")
        return httpx.AsyncClient(**kwargs)


def _decode_bing_url(href: str) -> str:
    """解码 Bing 搜索结果中的 /ck/a?...&u=a1... 跳转链接。"""
    if not href or "bing.com/ck/a" not in href:
        return href
    try:
        qs = parse_qs(urlparse(href).query)
        raw_u = (qs.get("u") or [""])[0]
        if raw_u.startswith("a1"):
            b64 = raw_u[2:]
            padding = "=" * (-len(b64) % 4)
            decoded = base64.urlsafe_b64decode(b64 + padding).decode("utf-8", errors="ignore")
            if decoded.startswith(("http://", "https://")):
                return decoded
    except Exception:
        pass
    return href


def _decode_ddg_url(href: str) -> str:
    """解码 DuckDuckGo HTML 结果中的 uddg 跳转链接。"""
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "uddg=" in href:
        try:
            qs = parse_qs(urlparse(href).query)
            target = (qs.get("uddg") or [""])[0]
            if target:
                return unquote(target)
        except Exception:
            pass
    return href


async def ddg_search(query: str, config: Any = None, max_results: int = 6) -> List[Dict[str, str]]:
    """通过 DuckDuckGo HTML 接口搜索（无需 Cookie / Key）。"""
    proxy = _get_proxy(config)
    attempts: List[Optional[str]] = [None] + ([proxy] if proxy else [])

    for use_proxy in attempts:
        try:
            async with _build_client(timeout=12.0, proxy=use_proxy) as client:
                resp = await client.get("https://html.duckduckgo.com/html/", params={"q": query})
                if resp.status_code != 200 or not resp.text:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                items: List[Dict[str, str]] = []
                for div in soup.select("div.result"):
                    a = div.select_one("a.result__a")
                    if not a:
                        continue
                    title = a.get_text(" ", strip=True)
                    link = _decode_ddg_url(a.get("href", ""))
                    if not title or not link.startswith(("http://", "https://")):
                        continue
                    sn = div.select_one("a.result__snippet") or div.select_one("div.result__snippet")
                    snippet = sn.get_text(" ", strip=True) if sn else ""
                    items.append({"source": "DuckDuckGo", "title": title, "link": link, "content": snippet})
                    if len(items) >= max_results:
                        break
                if items:
                    return items
        except Exception:
            continue
    return []


async def bing_search(query: str, config: Any = None, max_results: int = 6) -> List[Dict[str, str]]:
    """通过 Bing CN 搜索（国内服务器可直连，无需 Cookie / Key）。"""
    proxy = _get_proxy(config)
    attempts: List[Optional[str]] = [None] + ([proxy] if proxy else [])

    for use_proxy in attempts:
        try:
            async with _build_client(timeout=12.0, proxy=use_proxy) as client:
                resp = await client.get(
                    "https://cn.bing.com/search",
                    params={"q": query, "setlang": "zh-Hans"},
                )
                if resp.status_code != 200 or not resp.text:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                items: List[Dict[str, str]] = []
                for li in soup.select("li.b_algo"):
                    a = li.select_one("h2 a")
                    if not a:
                        continue
                    title = a.get_text(" ", strip=True)
                    link = _decode_bing_url(a.get("href", ""))
                    if not title or not link.startswith(("http://", "https://")):
                        continue
                    cap = li.select_one("div.b_caption p") or li.select_one("p")
                    snippet = cap.get_text(" ", strip=True) if cap else ""
                    items.append({"source": "Bing", "title": title, "link": link, "content": snippet})
                    if len(items) >= max_results:
                        break
                if items:
                    return items
        except Exception:
            continue
    return []


async def multi_engine_search(query: str, config: Any = None, max_total: int = 8) -> List[Dict[str, str]]:
    """并发调用 DuckDuckGo 与 Bing CN，合并去重后返回结构化结果列表。"""
    q = str(query or "").strip()
    if not q:
        return []
    ddg_res, bing_res = await asyncio.gather(
        ddg_search(q, config=config, max_results=6),
        bing_search(q, config=config, max_results=6),
        return_exceptions=True,
    )
    ddg_list = ddg_res if isinstance(ddg_res, list) else []
    bing_list = bing_res if isinstance(bing_res, list) else []

    merged: List[Dict[str, str]] = []
    seen_urls = set()
    # 交替穿插两路结果，兼顾高相关性与中文站点覆盖
    max_len = max(len(ddg_list), len(bing_list))
    for i in range(max_len):
        for bucket in (ddg_list, bing_list):
            if i < len(bucket):
                item = bucket[i]
                key = item["link"].rstrip("/").lower()
                if key not in seen_urls:
                    seen_urls.add(key)
                    merged.append(item)
                    if len(merged) >= max_total:
                        return merged
    return merged


def format_search_items(items: List[Dict[str, str]], query: str = "") -> str:
    if not items:
        return f"未搜索到与「{query}」相关的公开网页结果。"
    lines = [f"联网搜索结果（关键词：{query}，共 {len(items)} 条）："]
    for idx, it in enumerate(items, 1):
        lines.append(
            f"{idx}. [{it['source']}] {it['title']}\n"
            f"   链接: {it['link']}\n"
            f"   摘要: {it['content'] or '（无摘要）'}"
        )
    return "\n".join(lines)


# 兼容旧函数名
async def baidu_search(query: str, config: Any = None) -> str:
    items = await bing_search(query, config=config)
    return format_search_items(items, query)


async def searx_search(query: str, config: Any = None) -> str:
    items = await ddg_search(query, config=config)
    return format_search_items(items, query)


def _extract_readable_text(html_text: str, base_url: str, max_chars: int = 6000) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""

    for tag in soup.select("script, style, noscript, iframe, svg, canvas, nav, footer, header, aside, form"):
        tag.decompose()

    target = soup.find("article") or soup.find("main") or soup.body or soup
    chunks: List[str] = []
    if title:
        chunks.append(f"标题: {title}")

    for el in target.find_all(["h1", "h2", "h3", "h4", "p", "li", "pre", "blockquote", "td"]):
        if el.name == "pre":
            txt = el.get_text("\n", strip=True)
            if txt:
                chunks.append(f"```\n{txt[:1200]}\n```")
            continue
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if not txt or len(txt) < 2:
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            chunks.append(f"\n## {txt}")
        else:
            chunks.append(txt)

    text = "\n".join(chunks).strip()
    if len(text) < 120:
        fallback = re.sub(r"\s+", " ", target.get_text(" ", strip=True)).strip()
        if len(fallback) > len(text):
            text = (f"标题: {title}\n{fallback}" if title else fallback).strip()

    soup.decompose()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（正文过长已截断）"
    return text


async def _read_via_jina(url: str, proxy: Optional[str] = None, max_chars: int = 6000) -> Optional[str]:
    """回退 Jina Reader 读取 JS 渲染页或反爬页面，直接返回干净 Markdown。"""
    jina_url = f"https://r.jina.ai/{url}"
    attempts: List[Optional[str]] = [None] + ([proxy] if proxy else [])
    headers = {
        "User-Agent": _DEFAULT_HEADERS["User-Agent"],
        "Accept": "text/plain, text/markdown;q=0.9, */*;q=0.8",
    }
    for use_proxy in attempts:
        try:
            async with _build_client(timeout=18.0, proxy=use_proxy, headers=headers) as client:
                resp = await client.get(jina_url)
                if resp.status_code == 200:
                    body = (resp.text or "").strip()
                    if len(body) >= 60:
                        if len(body) > max_chars:
                            body = body[:max_chars] + "\n…（正文过长已截断）"
                        return body
        except Exception:
            continue
    return None


async def html_read(url: str, config: Any = None, proxies: Any = None, max_chars: int = 6000) -> str:
    """读取网页正文：直连优先 + 代理回退，正文为空或被反爬拦截时自动回退 Jina Reader。"""
    target_url = str(url or "").strip()
    if not target_url.startswith(("http://", "https://")):
        return f"无效的网页链接：{target_url}"

    parsed = urlparse(target_url)
    if parsed.path.lower().endswith(_BINARY_EXTS):
        return f"该链接指向二进制/媒体文件，不支持作为网页阅读：{target_url}"

    proxy = None
    if isinstance(proxies, str) and proxies.strip():
        proxy = proxies.strip()
    elif isinstance(proxies, dict):
        proxy = proxies.get("https://") or proxies.get("http://") or proxies.get("https") or proxies.get("http")
    if not proxy:
        proxy = _get_proxy(config)

    attempts: List[Optional[str]] = [None] + ([proxy] if proxy else [])
    local_err: Optional[str] = None
    local_text = ""

    for use_proxy in attempts:
        try:
            async with _build_client(timeout=15.0, proxy=use_proxy) as client:
                resp = await client.get(target_url)
                if resp.status_code >= 400:
                    local_err = f"HTTP {resp.status_code}"
                    continue
                ct = (resp.headers.get("Content-Type") or "").lower()
                if any(k in ct for k in ("application/pdf", "application/octet-stream", "image/", "audio/", "video/")):
                    return f"该链接内容类型为 {ct}，不支持网页正文阅读。"
                if "text/plain" in ct or "application/json" in ct:
                    raw_text = (resp.text or "").strip()
                    return raw_text[:max_chars] + ("\n…（内容过长已截断）" if len(raw_text) > max_chars else "")
                local_text = _extract_readable_text(resp.text, target_url, max_chars=max_chars)
                if len(local_text) >= 160:
                    return local_text
                break
        except Exception as exc:
            local_err = str(exc)
            continue

    # 本地抓不到足够正文（如 SPA / 403 反爬）时自动尝试 Jina Reader
    jina_text = await _read_via_jina(target_url, proxy=proxy, max_chars=max_chars)
    if jina_text:
        return jina_text
    if local_text:
        return local_text
    return f"网页读取失败（{local_err or '未能提取正文'}）：{target_url}"

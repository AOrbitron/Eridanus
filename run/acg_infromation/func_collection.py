# -*- coding: utf-8 -*-
"""
供函数调用的 ACG 与游戏查询统一集合：
- blue_archive：碧蓝档案攻略查询
- steam：Steam 游戏查询
- bangumi：Bangumi 番剧/动画/书籍/游戏/音乐/三次元条目搜索
统一以合并转发 Node 形式发送结果，减少群聊刷屏。
"""

import html
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import httpx

from developTools.message.message_components import Image, Node, Text
from run.acg_infromation.service.arona_api import stageStrategy
from run.acg_infromation.service.steam import steam_query_game

_BGM_CAT_TO_TYPE: Dict[str, Optional[int]] = {
    "": None,
    "全部": None,
    "all": None,
    "书籍": 1,
    "小说": 1,
    "漫画": 1,
    "动画": 2,
    "番剧": 2,
    "音乐": 3,
    "游戏": 4,
    "三次元": 6,
    "三次元人物": 6,
}

_BGM_HEADERS = {
    "User-Agent": "EridanusBot/1.0 (https://github.com/eridanus-bot)",
    "Accept": "application/json",
}


def _get_proxy(config: Any) -> Optional[str]:
    try:
        p = str(config.common_config.basic_config.get("proxy", {}).get("http_proxy") or "").strip()
        return p or None
    except Exception:
        return None


def _build_client(timeout: float = 15.0, proxy: Optional[str] = None) -> httpx.AsyncClient:
    kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(8.0, timeout)),
        "headers": _BGM_HEADERS,
        "follow_redirects": True,
        "trust_env": False,
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return httpx.AsyncClient(**kwargs)
    except TypeError:
        if "proxy" in kwargs:
            kwargs["proxies"] = kwargs.pop("proxy")
        return httpx.AsyncClient(**kwargs)


def _clean_summary(raw: Any, limit: int = 120) -> str:
    text = html.unescape(str(raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


async def _query_bangumi_subjects(
    keywords: str,
    subject_type: Optional[int],
    proxy: Optional[str] = None,
    limit: int = 6,
) -> List[Dict[str, Any]]:
    """优先调用 Bangumi 官方 v0 搜索接口，失败时自动回退旧版 subject 搜索接口。"""
    attempts: List[Optional[str]] = [None]
    if proxy:
        attempts.append(proxy)

    last_exc: Optional[Exception] = None
    for use_proxy in attempts:
        try:
            async with _build_client(timeout=15.0, proxy=use_proxy) as client:
                # 1. 官方 v0 POST 搜索
                payload: Dict[str, Any] = {"keyword": keywords, "sort": "match"}
                if subject_type is not None:
                    payload["filter"] = {"type": [subject_type]}
                resp = await client.post(
                    "https://api.bgm.tv/v0/search/subjects",
                    params={"limit": limit, "offset": 0},
                    json=payload,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("data") if isinstance(data, dict) else None
                    if isinstance(items, list):
                        return items[:limit]

                # 2. 回退旧版 GET /search/subject/{keywords}
                encoded = urllib.parse.quote(keywords, safe="")
                params: Dict[str, Any] = {"responseGroup": "large", "max_results": limit}
                if subject_type is not None:
                    params["type"] = subject_type
                resp2 = await client.get(f"https://api.bgm.tv/search/subject/{encoded}", params=params)
                if resp2.status_code == 200:
                    data2 = resp2.json()
                    items2 = data2.get("list") if isinstance(data2, dict) else None
                    if isinstance(items2, list):
                        return items2[:limit]
        except Exception as exc:
            last_exc = exc
            continue

    if last_exc is not None:
        raise last_exc
    return []


def _format_bangumi_item(item: Dict[str, Any], index: int):
    sid = item.get("id", "")
    name_cn = str(item.get("name_cn") or "").strip()
    name_orig = str(item.get("name") or "").strip()
    title = name_cn or name_orig or "未知条目"
    if name_cn and name_orig and name_cn != name_orig:
        title_line = f"{index}. {name_cn} ({name_orig})"
    else:
        title_line = f"{index}. {title}"

    rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
    score = rating.get("score") or item.get("score")
    rank = item.get("rank") or rating.get("rank")
    date_str = str(item.get("date") or item.get("air_date") or "").strip()

    meta_parts = []
    if score:
        meta_parts.append(f"评分：{score}")
    if rank:
        meta_parts.append(f"排名：#{rank}")
    if date_str:
        meta_parts.append(f"日期：{date_str}")

    summary = _clean_summary(item.get("summary"))
    url = str(item.get("url") or (f"https://bgm.tv/subject/{sid}" if sid else "")).strip()

    lines = [title_line]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if summary:
        lines.append(f"简介：{summary}")
    if url:
        lines.append(f"链接：{url}")

    images = item.get("images") if isinstance(item.get("images"), dict) else {}
    cover = (
        item.get("image")
        or images.get("common")
        or images.get("medium")
        or images.get("large")
        or images.get("small")
        or ""
    )
    if isinstance(cover, str) and cover.startswith("//"):
        cover = "https:" + cover

    content = []
    if cover:
        content.append(Image(file=cover))
    content.append(Text("\n".join(lines)))

    brief = {
        "title": title,
        "score": score,
        "date": date_str,
        "url": url,
    }
    return Node(content=content), brief


async def _send_nodes_with_fallback(bot, event, nodes: List[Node], fallback_content=None):
    try:
        await bot.send(event, nodes)
    except Exception as exc:
        bot.logger.warning(f"[anime_game_service] Node 发送失败，回退普通消息: {exc}")
        if fallback_content is not None:
            await bot.send(event, fallback_content)


async def anime_game_service_func_collection(
    bot,
    event,
    config,
    m_type: str,
    query_target: str,
    cat: Optional[str] = None,
):
    """
    统一 ACG / 游戏查询入口：
    - m_type == "blue_archive": 碧蓝档案攻略查询
    - m_type == "steam": Steam 游戏查询
    - m_type == "bangumi": Bangumi 条目搜索（支持 cat 分类过滤）
    所有查询结果均以 Node 合并转发节点发送。
    """
    mode = str(m_type or "").strip().lower()
    target = str(query_target or "").strip()
    if not target:
        await bot.send(event, "请提供要查询的目标关键词~")
        return {"status": "failed", "message": "缺少查询关键词"}

    if mode == "blue_archive":
        try:
            p = await stageStrategy(target)
            nodes = [Node(content=[Text(f"碧蓝档案攻略：{target}"), Image(file=p)])]
            await _send_nodes_with_fallback(bot, event, nodes, fallback_content=Image(file=p))
            return {"status": "ok", "m_type": "blue_archive", "query": target}
        except Exception as e:
            bot.logger.error(f"无效的角色或网络连接错误: {e}")
            await bot.send(event, "无效的角色或网络连接出错")
            return {"status": "failed", "message": str(e)}

    if mode == "steam":
        try:
            bot.logger.info(f"查询 Steam 游戏: {target}")
            result_dict = await steam_query_game(target)
            if result_dict is None:
                await bot.send(event, "没有找到哦，试试其他名字~")
                return {"status": "not_found", "query": target}
            text = (
                f"游戏：{result_dict['name']}({result_dict['name_cn']})\n"
                f"游戏ID：{result_dict['app_id']}\n"
                f"游戏描述：{result_dict['description']}\n"
                f"Steam链接：{result_dict['steam_url']}"
            )
            content = [Image(file=result_dict["path"]), Text(text)] if result_dict.get("path") else [Text(text)]
            await _send_nodes_with_fallback(bot, event, [Node(content=content)], fallback_content=content)
            return {
                "status": "ok",
                "m_type": "steam",
                "name": result_dict.get("name"),
                "name_cn": result_dict.get("name_cn"),
                "app_id": result_dict.get("app_id"),
                "url": result_dict.get("steam_url"),
            }
        except Exception as e:
            bot.logger.error(e)
            bot.logger.exception("详细错误如下：")
            await bot.send(event, "查询失败")
            return {"status": "failed", "message": str(e)}

    if mode in ("bangumi", "bangumi_search", "bgm"):
        cat_label = str(cat or "全部").strip() or "全部"
        subject_type = _BGM_CAT_TO_TYPE.get(cat_label, _BGM_CAT_TO_TYPE.get(cat_label.lower()))
        try:
            bot.logger.info(f"Bangumi 搜索: keywords={target}, cat={cat_label}, type={subject_type}")
            items = await _query_bangumi_subjects(
                target,
                subject_type=subject_type,
                proxy=_get_proxy(config),
                limit=6,
            )
            if not items:
                await bot.send(event, f"Bangumi 未找到「{target}」相关条目~")
                return {"status": "not_found", "m_type": "bangumi", "query": target}

            nodes: List[Node] = [
                Node(content=[Text(f"🔍 Bangumi 搜索结果：「{target}」（分类：{cat_label}，共 {len(items)} 条）")])
            ]
            briefs = []
            for idx, item in enumerate(items, 1):
                node, brief = _format_bangumi_item(item, idx)
                nodes.append(node)
                briefs.append(brief)

            fallback_text = "\n".join(
                f"{i}. {b['title']}" + (f" ({b['score']}分)" if b.get("score") else "") + (f" {b['url']}" if b.get("url") else "")
                for i, b in enumerate(briefs, 1)
            )
            await _send_nodes_with_fallback(bot, event, nodes, fallback_content=fallback_text)
            return {"status": "ok", "m_type": "bangumi", "count": len(briefs), "results": briefs}
        except Exception as e:
            bot.logger.error(f"Bangumi 搜索失败: {e}")
            await bot.send(event, "Bangumi 查询失败，请稍后再试~")
            return {"status": "failed", "message": str(e)}

    await bot.send(event, f"不支持的查询类型：{m_type}")
    return {"status": "failed", "message": f"不支持的 m_type: {m_type}"}

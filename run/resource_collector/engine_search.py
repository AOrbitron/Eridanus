# -*- coding: utf-8 -*-
"""
统一联网搜索与网页阅读入口（合并原 search_net、read_html 与 search_with_official_api）：
- 当配置启用 Gemini 官方 google_search / url_context 时优先调用官方搜索接口，失败自动回退免费引擎
- 否则默认并发调用 DuckDuckGo + Bing CN 搜索，或直连 + Jina Reader 读取指定网页正文
"""

import asyncio
from developTools.event.events import GroupMessageEvent
from developTools.message.message_components import Node, Text
from framework_common.framework_util.reply_config import active_llm_config
from run.resource_collector.service.engine_search import (
    format_search_items,
    html_read,
    multi_engine_search,
)


def _should_show_raw(config) -> bool:
    try:
        llm_cfg = active_llm_config(config)
        return bool(llm_cfg.get("show_search_results", llm_cfg.get("联网搜索显示原始数据", False)))
    except Exception:
        return False


def _official_search_enabled(config) -> bool:
    try:
        llm_cfg = active_llm_config(config)
        if llm_cfg.get("google_search", False) or llm_cfg.get("url_context", False):
            return True
    except Exception:
        pass
    try:
        ai_llm_cfg = getattr(getattr(config, "ai_llm", None), "config", {}).get("llm", {})
        return bool(ai_llm_cfg.get("google_search", False) or ai_llm_cfg.get("url_context", False))
    except Exception:
        return False


async def web_search(bot, event, config, query: str = "", url: str = "", **kwargs):
    """
    统一联网搜索 / 网页阅读工具：
    - 传 url：读取指定网页正文（支持逗号分隔多链接，最多 3 个）
    - 传 query：执行联网搜索（DDG + Bing CN 并发去重）
    - 若启用了 Gemini 官方 google_search / url_context，优先走官方接口并在失败时回退免费路径
    """
    q = str(query or "").strip()
    raw_urls = str(url or kwargs.get("urls") or "").strip()
    url_list = [u.strip() for u in raw_urls.split(",") if u.strip()][:3]

    if not q and not url_list:
        return {"result": "请提供搜索关键词 query 或要阅读的网页 url。"}

    # 1. 若显式开启了 Gemini 官方搜索 / URL 上下文，优先路由至官方搜索
    if _official_search_enabled(config):
        try:
            from run.ai_llm.service.official_search_tool import search_with_official_api
            official_res = await search_with_official_api(
                bot,
                event,
                config,
                query=q or "请提取并总结该网页的核心内容",
                urls=",".join(url_list) if url_list else None,
            )
            res_text = str((official_res or {}).get("result") or "")
            if res_text and not res_text.startswith(("搜索失败:", "官方搜索功能未开启")):
                return official_res
            bot.logger.warning(f"[web_search] 官方搜索返回异常，自动回退免费引擎: {res_text[:120]}")
        except Exception as exc:
            bot.logger.warning(f"[web_search] 官方搜索调用失败，自动回退免费引擎: {exc}")

    # 2. 读取指定网页模式
    if url_list:
        bot.logger.info(f"[web_search] 正在阅读网页: {url_list}")
        if _should_show_raw(config) and bot and event:
            await bot.send(event, f"正在阅读网页：{', '.join(url_list)}")

        per_budget = 6000 if len(url_list) == 1 else max(2500, 7500 // len(url_list))
        contents = await asyncio.gather(
            *(html_read(u, config=config, max_chars=per_budget) for u in url_list),
            return_exceptions=True,
        )
        parts = []
        for u, body in zip(url_list, contents):
            if isinstance(body, Exception):
                parts.append(f"【网页 {u} 读取失败】：{body}")
            else:
                parts.append(f"【网页 {u}】\n{body}")
        return {"result": "\n\n".join(parts)}

    # 3. 联网关键词搜索模式（DuckDuckGo + Bing CN 并发）
    bot.logger.info(f"[web_search] 联网搜索: {q}")
    items = await multi_engine_search(q, config=config, max_total=8)
    formatted = format_search_items(items, query=q)

    if _should_show_raw(config) and items and bot and event:
        nodes = [Node(content=[Text(formatted)])]
        await bot.send(event, nodes)

    return {"result": formatted}


# 兼容旧函数名
async def read_html(bot, event, config, url: str):
    return await web_search(bot, event, config, url=url)


async def search_net(bot, event, config, query: str):
    return await web_search(bot, event, config, query=query)


def main(bot, config):
    @bot.on(GroupMessageEvent)
    async def search111(event):
        return

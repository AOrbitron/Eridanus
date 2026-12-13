import asyncio
from datetime import datetime
from typing import Optional

from developTools.message.message_components import Image, Text
from developTools.utils.logger import get_logger
from framework_common.manshuo_draw import manshuo_draw
from run.anime_game_service.service.epicfree.core import get_epic_free

logger = get_logger()


def _append_game_block(draw_json: list, item: dict, is_upcoming: bool = False) -> None:
    lock_tag = " [锁国区]" if item.get("region_locked") else ""
    orig_price = item.get("original_price") or ""
    price_tag = f" (原价 {orig_price})" if (orig_price and not is_upcoming) else ""

    if is_upcoming:
        header = f"[title]即将免费：{item['game_name']}{lock_tag}[/title]"
        time_line = f"将于 {item['start_date']} 开启免费（至 {item['end_date']}）"
    else:
        header = f"[title]{item['game_name']}{price_tag}{lock_tag} 正在喜加一！[/title]"
        time_line = f"将在 {item['end_date']} 结束免费领取"

    draw_json.append({"type": "text", "content": [header]})

    detail_lines = [f"[title]{item['game_name']}{lock_tag}[/title]"]
    if item.get("companies"):
        detail_lines.append(item["companies"])
    detail_lines.append(time_line)
    if item.get("region_locked"):
        detail_lines.append("提示：该游戏未在国区开放，需使用非国区 Epic 账号领取")
    if item.get("description"):
        detail_lines.append(f"[des]{item['description']}[/des]")
    detail_text = "\n".join(detail_lines)

    if item.get("img"):
        draw_json.append(
            {
                "type": "img",
                "subtype": "common_with_des_right",
                "img": [item["img"]],
                "content": [detail_text],
            }
        )
    else:
        draw_json.append({"type": "text", "content": [detail_text]})


async def epic_free_game_get(
    bot=None,
    event=None,
    proxy_for_draw: Optional[str] = None,
) -> Optional[str]:
    """获取 Epic 免费游戏与即将免费预告，绘制图文卡片并发送（或返回图片路径）。"""
    result = await get_epic_free(proxy=proxy_for_draw)
    if result.get("status") is not True:
        if bot and event:
            await bot.send(event, Text(result.get("msg") or "Epic 喜加一查询失败"))
        else:
            logger.warning(f"[EpicFree] {result.get('msg')}")
        return None

    current_games = result.get("content") or []
    upcoming_games = result.get("upcoming") or []
    if not current_games and not upcoming_games:
        if bot and event:
            await bot.send(event, Text(result.get("msg") or "Epic 当前暂无免费游戏及预告"))
        else:
            logger.info("[EpicFree] 当前无正在免费或即将免费的游戏，跳过绘卡")
        return None

    if bot and getattr(bot, "id", None):
        self_id = bot.id
    elif event and getattr(event, "self_id", None):
        self_id = event.self_id
    else:
        self_id = 2319804644

    formatted_date = datetime.now().strftime("%Y年%m月%d日")
    subtitle_parts = [f"当前时间：{formatted_date}"]
    if current_games:
        subtitle_parts.append(f"正在免费 {len(current_games)} 款")
    if upcoming_games:
        subtitle_parts.append(f"即将免费 {len(upcoming_games)} 款")
    subtitle = "   ".join(subtitle_parts)

    draw_json = [
        {"type": "basic_set", "img_width": 1500, "proxy": proxy_for_draw},
        {
            "type": "avatar",
            "subtype": "common",
            "img": [f"https://q1.qlogo.cn/g?b=qq&nk={self_id}&s=640"],
            "upshift_extra": 15,
            "content": [
                f"[name]Epic 游戏喜加一[/name]\n[time]{subtitle}[/time]"
            ],
        },
    ]

    for item in current_games:
        _append_game_block(draw_json, item, is_upcoming=False)

    for item in upcoming_games:
        _append_game_block(draw_json, item, is_upcoming=True)

    img_path: Optional[str] = None
    try:
        img_path = await manshuo_draw(draw_json)
    except Exception as exc:
        logger.error(f"[EpicFree] 绘卡失败，回退纯文本发送: {exc}")

    if bot and event:
        if img_path:
            await bot.send(event, [Text(result["msg"]), Image(file=img_path)])
        else:
            await bot.send(event, Text(result["msg"]))
        return img_path

    return img_path


if __name__ == "__main__":
    print(asyncio.run(epic_free_game_get()))

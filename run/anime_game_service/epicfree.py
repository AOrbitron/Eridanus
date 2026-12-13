import inspect

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent
from developTools.message.message_components import Image, Text
from framework_common.manshuo_draw import manshuo_draw
from run.anime_game_service.service.epicfree import epic_free_game_get

EPIC_FREE_COMMANDS = {"epicfree", "epic喜加一", "喜加一", "epic免费"}
EPIC_HELP_COMMANDS = {"epichelp", "epic帮助"}


async def _safe_recall(bot, event, send_resp) -> None:
    try:
        if not isinstance(send_resp, dict):
            return
        data = send_resp.get("data")
        msg_id = data.get("message_id") if isinstance(data, dict) else None
        if not msg_id:
            return
        sig = inspect.signature(bot.recall)
        kwargs = {}
        if "group_id" in sig.parameters and isinstance(event, GroupMessageEvent):
            kwargs["group_id"] = event.group_id
        elif "user_id" in sig.parameters and isinstance(event, PrivateMessageEvent):
            kwargs["user_id"] = event.sender.user_id
        await bot.recall(msg_id, **kwargs)
    except Exception:
        pass


def _get_http_proxy(config):
    try:
        proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy")
        return proxy or None
    except Exception:
        return None


def main(bot, config):
    async def _handle_epic_free(event):
        context = (event.pure_text or "").strip().lower()
        if context not in EPIC_FREE_COMMANDS:
            return
        recall_resp = await bot.send(event, Text("开始查询最近的 Epic 喜加一，请稍候..."))
        proxy = _get_http_proxy(config)
        try:
            await epic_free_game_get(bot, event, proxy)
        finally:
            await _safe_recall(bot, event, recall_resp)

    async def _handle_epic_help(event):
        context = (event.pure_text or "").strip().lower()
        if context not in EPIC_HELP_COMMANDS:
            return
        draw_json = [
            {"type": "basic_set", "img_name_save": "epichelp.png"},
            {
                "type": "avatar",
                "subtype": "common",
                "img": [f"https://q1.qlogo.cn/g?b=qq&nk={event.self_id}&s=640"],
                "upshift_extra": 15,
                "content": ["[name]Epic 喜加一菜单[/name]\n[time]支持国区与海外区锁区检测、即将免费预告[/time]"],
            },
            "[title]指令菜单：[/title]"
            "\n- Epic 喜加一：epic喜加一 / epicfree / 喜加一 / epic免费"
            "\n- 帮助菜单：epic帮助 / epichelp\n"
            "[des]                                             Function By 漫朔[/des]",
        ]
        await bot.send(event, Image(file=(await manshuo_draw(draw_json))))

    @bot.on(GroupMessageEvent)
    async def epic_free_group(event: GroupMessageEvent):
        await _handle_epic_free(event)

    @bot.on(PrivateMessageEvent)
    async def epic_free_private(event: PrivateMessageEvent):
        await _handle_epic_free(event)

    @bot.on(GroupMessageEvent)
    async def epic_help_group(event: GroupMessageEvent):
        await _handle_epic_help(event)

    @bot.on(PrivateMessageEvent)
    async def epic_help_private(event: PrivateMessageEvent):
        await _handle_epic_help(event)

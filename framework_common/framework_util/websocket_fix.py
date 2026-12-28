# 实现黑白名单判断，后续 aiReplyCore 的阻断也将在这里实现
import asyncio
from typing import Union

from developTools.adapters.websocket_adapter import WebSocketBot
from developTools.event.base import EventBase
from developTools.message.message_components import MessageComponent, Reply, Text, Music, At, Poke, File, Node
from framework_common.utils.utils import convert_list_to_type


class ExtendBot(WebSocketBot):
    def __init__(self, uri: str, config, **kwargs):
        super().__init__(uri, **kwargs)
        self.config = config
        self.id = 1000000

    def _should_dispatch_event(self, event_obj: EventBase) -> bool:
        """按群/用户黑白名单配置决定是否放行事件（覆盖 ws_client / ws_server / http_server 全通道）。"""
        if not self.config or not hasattr(self.config, "common_config"):
            return True

        common_cfg = self.config.common_config
        basic = getattr(common_cfg, "basic_config", None) or {}
        censor_group = getattr(common_cfg, "censor_group", None) or {}
        censor_user = getattr(common_cfg, "censor_user", None) or {}

        group_logic = basic.get("group_handle_logic", "blacklist")
        user_logic = basic.get("user_handle_logic", "blacklist")

        if hasattr(event_obj, "group_id") and event_obj.group_id is not None:
            if group_logic == "blacklist":
                blocked_groups = convert_list_to_type(censor_group.get("blacklist", []))
                if event_obj.group_id in blocked_groups:
                    self.logger.info(f"群{event_obj.group_id}在黑名单中，跳过处理。")
                    return False
            elif group_logic == "whitelist":
                allowed_groups = convert_list_to_type(censor_group.get("whitelist", []))
                if event_obj.group_id not in allowed_groups:
                    self.logger.info(f"群{event_obj.group_id}不在白名单中，跳过处理。")
                    return False

            if hasattr(event_obj, "user_id") and event_obj.user_id is not None:
                if user_logic == "blacklist":
                    if event_obj.user_id in convert_list_to_type(censor_user.get("blacklist", [])):
                        self.logger.info(f"用户{event_obj.user_id}在黑名单中，跳过处理。")
                        return False
                elif user_logic == "whitelist":
                    if event_obj.user_id not in convert_list_to_type(censor_user.get("whitelist", [])):
                        self.logger.info(f"用户{event_obj.user_id}不在白名单中，跳过处理。")
                        return False
            return True

        if hasattr(event_obj, "user_id") and event_obj.user_id is not None:
            if user_logic == "blacklist":
                if event_obj.user_id in convert_list_to_type(censor_user.get("blacklist", [])):
                    self.logger.info(f"用户{event_obj.user_id}在黑名单中，跳过处理。")
                    return False
            elif user_logic == "whitelist":
                if event_obj.user_id not in convert_list_to_type(censor_user.get("whitelist", [])):
                    self.logger.info(f"用户{event_obj.user_id}不在白名单中，跳过处理。")
                    return False
            return True

        return True

    async def send(self, event: EventBase, components: list[Union[MessageComponent, str]], Quote: bool = False):
        """
        构建并发送消息链。

        Args:
            components (list[Union[MessageComponent, str]]): 消息组件或字符串。
        """
        if isinstance(components, str):
            components = [Text(components)]
        elif not isinstance(components, list):
            components = [components]
        else:
            components = list(components)

        if hasattr(event, "message_id"):
            if event.message_id in (None, 0, "0", 114514, "114514"):  # 自己构建的假事件没有真正的message_id，这里直接跳过
                Quote = False

        cfg_adapter_name = ""
        bot_nickname = "Eridanus"
        if self.config and hasattr(self.config, "common_config"):
            basic = getattr(self.config.common_config, "basic_config", None) or {}
            cfg_adapter_name = str(
                ((basic.get("protocol") or {}).get("onebot_v11") or {}).get("adapter_name", "")
            ).strip()
            bot_nickname = str(basic.get("bot", "Eridanus"))

        effective_adapter = (cfg_adapter_name or getattr(self, "adapter_name", "any") or "any").strip().lower()
        if effective_adapter == "lagrange":
            if Quote:
                components.insert(0, Reply(id=str(event.message_id)))
            for index, item in enumerate(components):
                if isinstance(item, Music):
                    item.id = str(item.id)
                elif isinstance(item, At):
                    item.qq = str(item.qq)
                elif isinstance(item, Poke):
                    item.type = str(item.type)
                    item.id = str(item.id)
                elif isinstance(item, File):
                    item.file = item.file.replace("file://", "")
                elif isinstance(item, Reply):
                    item.id = str(item.id)
                elif isinstance(item, Node):
                    item.user_id = str(self.id)
                    item.nickname = bot_nickname
                components[index] = item
            return await super().send(event, components)
        else:
            return await super().send(event, components, Quote)

    async def delay_recall(self, msg, interval=20):
        """
        延迟撤回消息的非阻塞封装函数，撤回机器人自身消息可以先msg = await bot.send(event, 'xxx')然后调用await delay_recall(bot, msg, 20)这样来不阻塞的撤回，默认20秒后撤回

        参数:
            bot
            msg: 消息
            interval: 延迟时间（秒）
        """

        async def recall_task():
            await asyncio.sleep(interval)
            await super().recall(msg['data']['message_id'])

        asyncio.create_task(recall_task())
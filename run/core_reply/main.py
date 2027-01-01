"""
core_reply/main.py
MaiReply 插件主入口

设计理念源自 MaiBot：
  "最像，而不是最好"
  不追求完美，追求真实。
  bot不是工具，她只是在这里，和大家一起聊天。

功能：
  - 高拟人化 AI 群聊/私聊回复
  - 情绪系统（随时间自然波动）
  - 多会话上下文记忆（Redis 存储）
  - 群聊旁观上下文感知
  - 跨会话用户印象记忆
  - 群聊气氛/话题印象（group_impression）
  - 群内回复时注入最近发言者 impression
  - trigger_llm 触发的回复严格限制长度/句数
  - 消息分割+打字延迟模拟
  - 错字生成
  - 概率触发 + focus持续对话
  - 高并发安全（信号量 + 会话锁 + 消息合并）
  - /clear 清除当前会话，/init 清除指定用户的全局会话
  - 函数调用（兼容 Eridanus func_calling 体系）
"""

import asyncio
import base64
import inspect
import io
import os
import re
import uuid
from framework_common.database_util.User import get_users_with_permission_above
from run.core_reply.service.proactive_service import ProactiveService
from run.core_reply.service.follow_up_service import FollowUpService
from run.core_reply.service.proactive import build_proactive_prompt, should_proactively_message

from PIL import Image as PILImage

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent, LifecycleMetaEvent, Sender
from developTools.message.message_components import Text, Image, Mface, At, Reply, Face
from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.utils import download_img, get_img

from run.core_reply.service.trigger import TriggerChecker
from run.core_reply.service.message_identity import resolve_message_text, sender_display_name
from run.core_reply.service.reply_engine import ReplyEngine


def compress_image_to_b64(file_path: str, quality: int = 70) -> str:
    """
    将本地图片用 Pillow 压缩后返回 JPEG base64 字符串。
    统一转 RGB（兼容 PNG 透明通道），quality 控制压缩质量（0-95）。
    """
    with PILImage.open(file_path) as img:
        img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("utf-8")


async def _download_and_encode_image(img_url: str) -> dict:
    """下载图片并压缩为 OpenAI vision 格式的 image_url 字典。"""
    q_path = f"data/pictures/cache/{uuid.uuid4()}.png"
    try:
        await download_img(img_url, q_path)
        b64 = compress_image_to_b64(q_path)
        return {
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        }
    finally:
        if os.path.exists(q_path):
            try:
                os.remove(q_path)
            except OSError:
                pass


def _extract_quoted_sender_label(quoted_msg) -> str:
    """提取被引用消息发送者的展示名称。"""
    sender = None
    if isinstance(quoted_msg, dict):
        data = quoted_msg.get("data") if isinstance(quoted_msg.get("data"), dict) else quoted_msg
        sender = data.get("sender")
    else:
        sender = getattr(quoted_msg, "sender", None)
    if not sender:
        return ""
    if isinstance(sender, dict):
        return str(sender.get("card") or sender.get("nickname") or sender.get("user_id") or "").strip()
    return str(
        getattr(sender, "card", None)
        or getattr(sender, "nickname", None)
        or getattr(sender, "user_id", None)
        or ""
    ).strip()


async def _extract_quoted_message(bot, reply_id, event=None) -> tuple:
    """
    通过 bot.get_msg() 拉取被引用消息，提取发送者、文本内容、图片直链与 base64 图片列表。
    兼容 OneBot v11 与 Milky 适配器（自动透传 group_id/user_id 上下文）。
    返回 (quoted_text_parts: list[str], quoted_image_items: list[dict])
    """
    try:
        try:
            msg_id_arg = int(reply_id)
        except (TypeError, ValueError):
            msg_id_arg = reply_id
        get_msg_fn = getattr(bot, "get_msg", None)
        if not callable(get_msg_fn):
            return [], []
        kwargs = {}
        if event is not None:
            try:
                params = inspect.signature(get_msg_fn).parameters
                if "group_id" in params and getattr(event, "group_id", None) is not None:
                    kwargs["group_id"] = event.group_id
                if "user_id" in params and getattr(event, "group_id", None) is None and getattr(event, "user_id", None) is not None:
                    kwargs["user_id"] = event.user_id
            except (TypeError, ValueError):
                pass
        quoted_msg = await get_msg_fn(msg_id_arg, **kwargs)
    except Exception as exc:
        if hasattr(bot, "logger"):
            bot.logger.warning(f"[MaiReply] 拉取引用消息 get_msg({reply_id}) 失败: {exc}")
        return [], []

    if not quoted_msg:
        return [], []

    quoted_chain = None
    if isinstance(quoted_msg, dict):
        quoted_chain = quoted_msg.get("data", {}).get("message") or quoted_msg.get("message")
    elif hasattr(quoted_msg, "message_chain"):
        quoted_chain = quoted_msg.message_chain
    elif hasattr(quoted_msg, "message"):
        quoted_chain = quoted_msg.message

    if not quoted_chain:
        return [], []

    q_text_parts = []
    q_img_notes = []
    q_images = []

    for qmsg in quoted_chain:
        if isinstance(qmsg, Text):
            if qmsg.text:
                q_text_parts.append(qmsg.text)
        elif isinstance(qmsg, At):
            uid = str(qmsg.qq)
            q_text_parts.append("@全体成员" if uid == "0" else f"@{qmsg.name or uid}")
        elif isinstance(qmsg, Face):
            q_text_parts.append("[表情]")
        elif isinstance(qmsg, (Image, Mface)) or (isinstance(qmsg, dict) and qmsg.get("type") in ("image", "mface")):
            if isinstance(qmsg, (Image, Mface)):
                img_url = getattr(qmsg, "url", None) or getattr(qmsg, "file", None)
            else:
                qdata = qmsg.get("data", {}) if isinstance(qmsg.get("data"), dict) else {}
                img_url = qdata.get("url") or qdata.get("file")

            if not img_url:
                continue

            try:
                q_images.append(await _download_and_encode_image(img_url))
                q_img_notes.append(f"[引用图片 url: {img_url} ]")
            except Exception as exc:
                if hasattr(bot, "logger"):
                    bot.logger.warning(f"[MaiReply] 下载引用图片失败 ({img_url}): {exc}")
                q_img_notes.append(f"[引用图片获取失败 url: {img_url} ]")
        elif isinstance(qmsg, dict):
            qtype = qmsg.get("type", "")
            qdata = qmsg.get("data", {}) if isinstance(qmsg.get("data"), dict) else {}
            if qtype == "text" and qdata.get("text"):
                q_text_parts.append(str(qdata["text"]))
            elif qtype == "at":
                uid = str(qdata.get("qq", ""))
                q_text_parts.append("@全体成员" if uid == "all" else f"@{qdata.get('name') or uid}")
            elif qtype == "face":
                q_text_parts.append("[表情]")

    sender_label = _extract_quoted_sender_label(quoted_msg)
    header = f"引用 {sender_label} 的消息" if sender_label else "引用消息"
    q_text = "".join(q_text_parts).strip()
    body_parts = [p for p in (q_text, " ".join(q_img_notes).strip()) if p]
    if not body_parts:
        return [], q_images
    return [f"[{header}：{' | '.join(body_parts)}]"], q_images


async def extract_message_content(event, bot, message_text=None) -> tuple:
    """
    从消息链中提取文本和图片，构建 OpenAI 多模态 content 列表。
    返回 (pure_text: str, content: str | list)
    - 若无图片，content 为纯字符串（与原逻辑兼容）
    - 若含图片，content 为 list[dict]，符合 OpenAI vision 格式

    自动检测消息链中的 Reply 组件，通过 bot.get_msg() 拉取被引用消息，
    提取其中的文本、发送者与图片（含直链）一并注入上下文与 content。
    """
    resolved_text = message_text if message_text is not None else await resolve_message_text(event, bot)
    quoted_parts = []
    text_parts = [resolved_text] if resolved_text else []
    image_items = []

    # ── 第一步：检测 Reply 组件，拉取被引用消息中的文本与图片 ──
    for msg in event.message_chain:
        if isinstance(msg, Reply):
            q_texts, q_imgs = await _extract_quoted_message(bot, msg.id, event=event)
            quoted_parts.extend(q_texts)
            image_items.extend(q_imgs)

    # ── 第二步：处理当前消息本身的文本和图片 ──
    for msg in event.message_chain:
        if isinstance(msg, (Reply, Text, At)):
            continue  # 引用已在上方处理；文本和艾特身份已统一解析，避免重复追加
        elif isinstance(msg, (Image, Mface)):
            try:
                url = getattr(msg, "url", None) or getattr(msg, "file", None)
                if not url and not event.message_chain.has(Reply):
                    url = await get_img(event, bot)
                if not url:
                    text_parts.append("[图片获取失败]")
                    continue
                image_items.append(await _download_and_encode_image(url))
                text_parts.append(f"图片url为{url}")
            except Exception as exc:
                if hasattr(bot, "logger"):
                    bot.logger.warning(f"[MaiReply] 下载消息图片失败: {exc}")
                text_parts.append("[图片获取失败]")

    all_parts = quoted_parts + text_parts
    pure_text = "\n".join(p for p in all_parts if p).strip()

    if not image_items:
        return pure_text, pure_text

    content = []
    if pure_text:
        content.append({"type": "text", "text": pure_text})
    else:
        content.append({"type": "text", "text": "(发送了图片)"})
    content.extend(image_items)

    return pure_text, content


_runtime_state: dict = {
    "engine": None,
    "trigger": None,
    "proactive_service": None,
    "follow_up_service": None,
    "proactive_task": None,
    "follow_up_task": None,
}


async def plugin_cleanup():
    """插件卸载/热重载时停止后台巡检协程并关闭连接池与数据库连接，杜绝资源泄漏。"""
    for key in ("proactive_task", "follow_up_task"):
        task = _runtime_state.get(key)
        if task is not None and not task.done():
            task.cancel()
        _runtime_state[key] = None

    follow_up = _runtime_state.get("follow_up_service")
    if follow_up is not None:
        try:
            follow_up.reset_all()
        except Exception:
            pass
    _runtime_state["follow_up_service"] = None

    trigger = _runtime_state.get("trigger")
    if trigger is not None and hasattr(trigger, "aclose"):
        try:
            await trigger.aclose()
        except Exception:
            pass
    _runtime_state["trigger"] = None

    proactive = _runtime_state.get("proactive_service")
    if proactive is not None and hasattr(proactive, "aclose"):
        try:
            await proactive.aclose()
        except Exception:
            pass
    _runtime_state["proactive_service"] = None

    engine = _runtime_state.get("engine")
    if engine is not None and hasattr(engine, "aclose"):
        try:
            await engine.aclose()
        except Exception:
            pass
    _runtime_state["engine"] = None


def main(bot: ExtendBot, config: YAMLManager):
    if not config.core_reply.config["enable"]:
        bot.logger.warning("[MaiReply] 功能未开启。使用旧版ai对话组件")
        bot.logger.warning("[MaiReply] 如要启用新版ai对话请在配置文件中将 core_reply.enable 设置为 true 随后重启bot")
        return
    engine = ReplyEngine(config)
    trigger = TriggerChecker(config, engine.context, engine.emotion)
    proactive_service = ProactiveService(engine)
    follow_up_service = FollowUpService(engine)
    _runtime_state["engine"] = engine
    _runtime_state["trigger"] = trigger
    _runtime_state["proactive_service"] = proactive_service
    _runtime_state["follow_up_service"] = follow_up_service
    proactive_running = False

    async def proactive_loop():
        nonlocal proactive_running
        if proactive_running:
            return
        proactive_running = True
        try:
            while True:
                cfg = proactive_service.get_proactive_config()
                if cfg.get("enable", False):
                    await proactive_service.run_scan_round(bot)
                interval_min = int(cfg.get("scan_interval_minutes") or cfg.get("interval_minutes", 30))
                await asyncio.sleep(max(interval_min, 1) * 60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            bot.logger.error(f"MaiReply proactive loop stopped: {exc}", exc_info=True)
        finally:
            proactive_running = False
    proactive_task = None
    follow_up_task = None

    @bot.on(LifecycleMetaEvent)
    async def start_proactive_loop(_event):
        nonlocal proactive_task, follow_up_task
        if engine.rag_memory.enable:
            engine.rag_memory.start()
        if proactive_task is None or proactive_task.done():
            proactive_task = asyncio.create_task(proactive_loop(), name="mai-reply-proactive")
            _runtime_state["proactive_task"] = proactive_task
        if follow_up_task is None or follow_up_task.done():
            follow_up_task = asyncio.create_task(follow_up_service.start_loop(bot), name="mai-reply-follow-up")
            _runtime_state["follow_up_task"] = follow_up_task
    bot.logger.info("[MaiReply] 高拟人化AI回复插件已加载")

    def is_master(user_id: int) -> bool:
        master = config.common_config.basic_config["master"]["id"]
        if isinstance(master, (list, tuple, set)):
            return str(user_id) in {str(item) for item in master}
        return str(user_id) == str(master)

    def get_command_text(event) -> str:
        if getattr(event, "message_chain", None) and event.message_chain.has(Text):
            return "".join(msg.text for msg in event.message_chain.get(Text)).strip()
        return (event.pure_text or "").strip()

    def parse_clear_target(event, command: str) -> int | None:
        if getattr(event, "message_chain", None) and event.message_chain.has(At):
            target = int(event.message_chain.get(At)[0].qq)
            if target != 0:
                return target

        text = get_command_text(event)
        patterns = [
            rf"^{re.escape(command)}\s+(\d{{5,12}})\s*$",
            rf"^{re.escape(command)}(\d{{5,12}})\s*$",
        ]
        for pattern in patterns:
            match = re.match(pattern, text)
            if match:
                return int(match.group(1))
        return None

    def has_at_target(event) -> bool:
        if not getattr(event, "message_chain", None) or not event.message_chain.has(At):
            return False
        return int(event.message_chain.get(At)[0].qq) != 0

    def command_matches(text: str, command: str, has_at_target: bool) -> bool:
        """精确匹配命令本身或带纯数字目标 ID / @目标，避免 `/clear` 误匹配 `/clear rag` 等子命令。"""
        if re.fullmatch(rf"{re.escape(command)}(?:\s+\d{{5,12}}|\d{{5,12}})?", text):
            return True
        if has_at_target and text == command:
            return True
        return False

    def is_group_admin(event) -> bool:
        role = getattr(event, "permission", None) or getattr(getattr(event, "sender", None), "role", None)
        return role in ("ADMINISTRATOR", "OWNER", "admin", "owner")

    async def handle_clear_command(event, is_group: bool) -> bool:
        text = get_command_text(event)
        group_id = getattr(event, "group_id", None) if is_group else None
        has_target_at = has_at_target(event)

        # 0. RAG 命名空间状态与跨模型迁移（仅主人可用）
        lowered_cmd = text.lower()
        if lowered_cmd in ("/rag status", "/rag migrate status", "/rag状态"):
            if not is_master(event.user_id):
                return True
            if not engine.rag_memory.enable:
                err_msg = getattr(engine.rag_memory, "last_init_error", None)
                if err_msg:
                    await bot.send(event, f"RAG 当前未启用（初始化失败：{err_msg}）")
                else:
                    await bot.send(event, "RAG 当前未启用。")
                return True
            st = await asyncio.to_thread(engine.rag_memory.get_namespace_status)
            other_lines = "\n".join(
                f"  - {item['namespace'][:12]}: 共 {item['total']} 条（有效 {item['active']} 条）"
                for item in st["other_namespaces"]
            ) or "  （无其他历史命名空间）"
            await bot.send(
                event,
                f"📊 RAG 命名空间状态\n"
                f"当前模型: {st['provider']}/{st['model']}\n"
                f"当前命名空间: {st['namespace'][:12]}\n"
                f"已索引: {st['current_indexed']} 条 | 待索引: {st['current_pending']} 条 | 总计: {st['current_total']} 条\n"
                f"其他历史命名空间（共 {len(st['other_namespaces'])} 个，有效 {st['other_active_total']} 条）:\n{other_lines}"
            )
            return True

        if lowered_cmd in ("/rag migrate", "/rag migrate copy", "/rag migrate move", "/迁移rag", "/rag迁移"):
            if not is_master(event.user_id):
                return True
            if not engine.rag_memory.enable:
                await bot.send(event, "RAG 当前未启用。")
                return True
            mig_mode = "move" if lowered_cmd.endswith(" move") else "copy"
            res = await asyncio.to_thread(engine.rag_memory.migrate_from_other_namespaces, mig_mode, False)
            if res["migrated"] == 0 and res["source_namespaces"] == 0:
                await bot.send(event, "未发现其他历史命名空间，无需迁移。")
            elif res["migrated"] == 0:
                await bot.send(
                    event,
                    f"检查了 {res['source_namespaces']} 个历史命名空间，全部 {res['skipped_duplicates']} 条有效记忆均已存在于当前命名空间（去重跳过），当前待索引 {res['pending']} 条。"
                )
            else:
                mode_label = "原地迁移(move)" if mig_mode == "move" else "无损复制(copy，保留旧数据)"
                await bot.send(
                    event,
                    f"✅ RAG 跨模型迁移已提交（{mode_label}）\n"
                    f"来源命名空间: {res['source_namespaces']} 个\n"
                    f"新增迁入: {res['migrated']} 条 | 去重跳过: {res['skipped_duplicates']} 条\n"
                    f"当前待重建向量队列: {res['pending']} 条，后台正在自动使用当前模型重新向量化（可用 /rag status 查看进度）。"
                )
            return True

        if lowered_cmd in ("/rag migrate clean", "/rag clean"):
            if not is_master(event.user_id):
                return True
            if not engine.rag_memory.enable:
                await bot.send(event, "RAG 当前未启用。")
                return True
            res = await asyncio.to_thread(engine.rag_memory.cleanup_other_namespaces, False)
            if not res["ok"]:
                await bot.send(event, f"⚠️ 已拦截清理：{res['reason']}")
            else:
                await bot.send(event, f"🧹 已清理其他历史命名空间的旧记忆共 {res['deleted']} 条，当前命名空间保留已索引 {res['current_indexed']} 条。")
            return True

        # 1. RAG 清理：/clear rag / /clearrag / 清除RAG记忆（优先于 /clear 匹配）
        for command in ("/clear rag", "/clearrag", "清除RAG记忆"):
            if command_matches(text, command, has_target_at):
                parsed_target_id = parse_clear_target(event, command)
                if parsed_target_id:
                    if parsed_target_id != event.user_id and not is_master(event.user_id):
                        return True
                    count = await engine.rag_memory.clear(group_id=None, user_id=parsed_target_id)
                    await bot.send(event, f"已清除用户 {parsed_target_id} 的RAG记忆，共 {count} 条。")
                    return True
                if is_group and not is_master(event.user_id) and not is_group_admin(event):
                    await bot.send(event, "只有管理员或主人可以清空本群的RAG记忆。")
                    return True
                count = await engine.rag_memory.clear(group_id=group_id, user_id=event.user_id)
                await bot.send(event, f"已清除{'本群' if is_group else '你的私聊'}RAG记忆，共 {count} 条。")
                return True

        # 2. 记忆槽位清理：/clear slots [global|group|@用户|QQ号]
        if text == "/clear slots global":
            if not is_master(event.user_id):
                return True
            engine.context.clear_global_memory()
            await bot.send(event, "已清空Bot全局记忆槽位～")
            return True
        if text == "/clear slots group":
            if not is_group:
                await bot.send(event, "请在群内使用 /clear slots group，或使用 /cleargroupmemory [群号]")
                return True
            if not is_master(event.user_id) and not is_group_admin(event):
                await bot.send(event, "只有管理员或主人可以清空群记忆槽位。")
                return True
            slot_cnt = engine.context.clear_group_memory_slots(group_id)
            await bot.send(event, f"已清空本群的生态记忆槽位（共 {slot_cnt} 条）～")
            return True
        for command in ("/clear slots", "/clearmemory", "/清除记忆", "清除记忆"):
            if command_matches(text, command, has_target_at):
                parsed_target_id = parse_clear_target(event, command)
                target_id = parsed_target_id or event.user_id
                if target_id != event.user_id and not is_master(event.user_id):
                    return True
                count = engine.context.clear_user_memory_slots(target_id)
                await bot.send(event, f"已清空 {target_id} 的全部事实记忆槽位（共清除 {count} 条）～")
                return True

        # 3. 主观印象清理：/clear impression [group|@用户|QQ号]
        if text == "/clear impression group":
            if not is_group:
                await bot.send(event, "请在群内使用 /clear impression group，或使用 /cleargroupmemory [群号]")
                return True
            if not is_master(event.user_id) and not is_group_admin(event):
                await bot.send(event, "只有管理员或主人可以清空群印象。")
                return True
            engine.context.clear_group_impression(group_id)
            await bot.send(event, f"已清空群 {group_id} 的整体主观印象～")
            return True
        if command_matches(text, "/clear impression", has_target_at):
            parsed_target_id = parse_clear_target(event, "/clear impression")
            target_id = parsed_target_id or event.user_id
            if target_id != event.user_id and not is_master(event.user_id):
                return True
            engine.context.clear_impression(target_id)
            await bot.send(event, f"已清空 {target_id} 的主观印象记忆～")
            return True

        if text in ("/clearall", "清除全部对话", "清理全部对话"):
            if not is_master(event.user_id):
                return True
            follow_up_service.reset_all()
            count = engine.context.clear_all_sessions(group_id)
            if is_group:
                engine.context.clear_all_group_windows(group_id)
                engine.context.clear_group_impression(group_id)
                engine.context.clear_group_memory_slots(group_id)
                await bot.send(event, f"已清除本群 {count} 个用户的对话记录及群印象～")
            else:
                await bot.send(event, f"已清除全部 {count} 个会话记录～")
            return True

        if text in ("/initall", "初始化全部对话", "重置全部对话"):
            if not is_master(event.user_id):
                return True
            follow_up_service.reset_all()
            session_count = engine.context.clear_all_sessions()
            window_count = engine.context.clear_all_group_windows()
            user_imp_count = engine.context.clear_all_user_impressions()
            group_imp_count = engine.context.clear_all_group_impressions()
            await bot.send(
                event,
                f"已初始化全部记录：会话 {session_count} 条，群窗口 {window_count} 条，用户印象 {user_imp_count} 条，群印象 {group_imp_count} 条～",
            )
            return True

        clear_aliases = ("/clear", "清除对话", "清理对话")
        init_aliases = ("/init", "初始化对话", "重置对话")

        for command in clear_aliases:
            if command_matches(text, command, has_target_at):
                parsed_target_id = parse_clear_target(event, command)
                target_id = parsed_target_id or event.user_id
                if target_id != event.user_id and not is_master(event.user_id):
                    return True
                follow_up_service.reset_user(target_id)
                engine.context.clear_session(group_id, target_id)
                engine.context.clear_impression(target_id)
                if is_group:
                    await bot.send(event, f"已清除 {target_id} 在本群的对话记录和印象～")
                else:
                    await bot.send(event, "好，忘掉了～" if target_id == event.user_id else f"已清除 {target_id} 的私聊记录和印象～")
                return True

        for command in init_aliases:
            if command_matches(text, command, has_target_at):
                parsed_target_id = parse_clear_target(event, command)
                target_id = parsed_target_id or event.user_id
                if target_id != event.user_id and not is_master(event.user_id):
                    return True
                follow_up_service.reset_user(target_id)
                count = engine.context.clear_user_all_sessions(target_id)
                engine.context.clear_impression(target_id)
                await bot.send(event, f"已初始化 {target_id} 在所有群和私聊中的对话记录，共 {count} 条，并清除了用户印象～")
                return True

        # ── 长期固定事实记忆与全局生活记忆管理指令 ──
        show_mem_aliases = ("/showmemory", "/查看记忆", "查看记忆")
        for command in show_mem_aliases:
            if command_matches(text, command, has_target_at):
                parsed_target_id = parse_clear_target(event, command)
                target_id = parsed_target_id or event.user_id
                if target_id != event.user_id and not is_master(event.user_id):
                    return True
                if not getattr(engine.context, "enable_memory_slots", False):
                    await bot.send(event, "结构化记忆槽位功能当前未开启～")
                    return True
                mem = engine.context.get_user_memory(target_id)
                if not mem:
                    await bot.send(event, f"目前尚未记录 {target_id} 的固定事实记忆～")
                else:
                    await bot.send(event, f"【{target_id} 的长期事实记忆槽位】\n{mem}")
                return True

        if text in ("/showglobalmemory", "/查看全局记忆", "查看全局记忆"):
            if not is_master(event.user_id):
                return True
            gmem = engine.context.get_global_memory()
            if not gmem:
                await bot.send(event, "目前暂无Bot全局生活记忆记录～")
            else:
                await bot.send(event, f"【Bot全局生活与经历记忆】\n{gmem}")
            return True

        if text in ("/clearglobalmemory", "/清除全局记忆", "清除全局记忆"):
            if not is_master(event.user_id):
                return True
            engine.context.clear_global_memory()
            await bot.send(event, "已清空Bot全局生活与经历记忆～")
            return True

                # ─── 群生态记忆槽位与群印象指令 ───
        show_group_mem_aliases = ("/showgroupmemory", "/查看群记忆", "查看群记忆", "#查看群记忆")
        for command in show_group_mem_aliases:
            if command_matches(text, command, has_target_at):
                target_gid = parse_clear_target(event, command) or (group_id if is_group else None)
                if not target_gid:
                    await bot.send(event, "请在群内使用该命令，或提供群号：/showgroupmemory [群号]")
                    return True
                slots_text = engine.context.get_group_memory_slots(target_gid)
                imp_text = engine.context.get_group_impression(target_gid)
                parts = []
                if slots_text:
                    parts.append(f"【群 {target_gid} 专属生态槽位记忆（10个槽位）】：\n{slots_text}")
                if imp_text:
                    parts.append(f"【群 {target_gid} 整体主观印象】：\n{imp_text}")
                if not parts:
                    await bot.send(event, f"目前尚未记录群 {target_gid} 的专属生态记忆或群印象。")
                else:
                    await bot.send(event, "\n\n".join(parts))
                return True

        clear_group_mem_aliases = ("/cleargroupmemory", "/清空群记忆", "清空群记忆", "#清空群记忆")
        for command in clear_group_mem_aliases:
            if command_matches(text, command, has_target_at):
                target_gid = parse_clear_target(event, command) or (group_id if is_group else None)
                if not target_gid:
                    await bot.send(event, "请在群内使用该命令，或提供群号：/cleargroupmemory [群号]")
                    return True
                sender_role = getattr(event, "permission", None) or getattr(getattr(event, "sender", None), "role", None)
                is_admin = sender_role in ("ADMINISTRATOR", "OWNER", "admin", "owner")
                if not is_master(event.user_id) and not is_admin:
                    await bot.send(event, "只有管理员或主人可以清空群记忆哦。")
                    return True
                slot_cnt = engine.context.clear_group_memory_slots(target_gid)
                engine.context.clear_group_impression(target_gid)
                await bot.send(event, f"已清空群 {target_gid} 的生态槽位记忆（共 {slot_cnt} 个）及群整体印象。")
                return True

        return False

    def _cli_bridge_claimed(event) -> bool:
        """检查该消息是否已被 CLI Bridge（/codex、/claude、待审批回复、引用续聊、连续对话态）接管。"""
        try:
            from run.cli_bridge.runtime import get_cli_runtime
            return bool(get_cli_runtime().should_claim_event(event))
        except Exception:
            return False

    @bot.on(GroupMessageEvent)
    async def handle_group(event: GroupMessageEvent):
        text = event.pure_text or ""
        if _cli_bridge_claimed(event):
            return
        message_context_text = await resolve_message_text(
            event, bot, config.common_config.basic_config["bot"])

        # 清理指令
        if await handle_clear_command(event, is_group=True):
            return

        async def add_to_context():
            """把消息存入旁观窗口（不触发回复时仍需感知群氛围）"""
            if message_context_text.strip():
                try:
                    user_name = sender_display_name(event)
                    engine.context.push_group_window(
                        event.group_id,
                        user_name,
                        message_context_text,
                        user_id=event.user_id,  # ← 传入 user_id
                    )
                    if (engine.rag_memory.allowed(event.group_id)
                            and engine.rag_memory.cfg.get("group", {}).get("observe_untriggered", True)):
                        await engine.rag_memory.observe(
                            event.group_id, event.user_id, user_name, message_context_text,
                            message_id=getattr(event, "message_id", None),
                            bot_self_id=getattr(event, "self_id", None) or getattr(bot, "id", None),
                        )
                    # 只有在群记忆启用且该群允许时，才进行群记忆 tick
                    if engine.impression_updater.is_group_memory_enabled(event.group_id):
                        group_name_hint = str(event.group_id)  # 此处无法拿到群名，用 group_id 代替
                        bot_name_hint = config.common_config.basic_config["bot"]
                        engine.impression_updater.tick_group(
                            event.group_id, group_name_hint, bot_name_hint
                        )
                except Exception:
                    pass

        # ------------------------------------------------------------------ 触发判断
        triggered_by_llm = False  # 标记是否由 trigger_llm 语义判断触发
        event_self_id = getattr(event, "self_id", None)
        effective_bot_id = event_self_id or bot.id
        is_at_bot = trigger._has_at(event, bot.id) or (
            event_self_id is not None and str(event_self_id) != str(bot.id) and trigger._has_at(event, event_self_id)
        )

        if is_at_bot:
            should_reply = True
            pure_text, content = await extract_message_content(event, bot, message_text=message_context_text)
            clean_text = pure_text or "(艾特了你)"

        elif prefix_check(text, config.core_reply.config["trigger"]["prefix"]):
            should_reply = True
            pure_text, content = await extract_message_content(event, bot, message_text=message_context_text)
            clean_text = pure_text

        else:
            if not config.core_reply.config["trigger_llm"]["enable"]:
                await add_to_context()
                return
            matched_ignore_rule = trigger.match_ignored_command(text)
            if matched_ignore_rule:
                bot.logger.debug(
                    f"[MaiReply] 命中 trigger_llm 指令过滤 ({matched_ignore_rule})，跳过判定: {text.strip()}"
                )
                await add_to_context()
                return
            if config.core_reply.config["trigger_llm"]["whitelist_enabled"]:
                if event.group_id not in config.core_reply.config["trigger_llm"]["whitelist"]:
                    await add_to_context()
                    return
            should_reply, clean_text = await trigger.check(
                event=event,
                bot_self_id=effective_bot_id,
                bot_name=config.common_config.basic_config["bot"],
                pure_text=text,
                message_text=message_context_text,
            )
            pure_text, content = await extract_message_content(event, bot, message_text=message_context_text)
            if pure_text:
                clean_text = pure_text
            if should_reply:
                triggered_by_llm = True  # ← 由 LLM 语义触发，需严格限制回复长度

        bot.logger.info(
            f"[MaiReply] trigger={should_reply} triggered_by_llm={triggered_by_llm} "
            f"self_id={bot.id} text={clean_text}"
        )

        if not should_reply:
            await add_to_context()
            return

        # Live2D 桌面形象服务提示词 + 可选桌面屏幕感知副驾驶
        prefix_parts = []
        history_user_override = None
        is_proactive_copilot = False
        is_live2d = bool(getattr(event, "live2d", False) or getattr(event, "copilot", False))
        if is_live2d:
            try:
                from run.live2d.service.screen_copilot import build_live2d_system_prefix
                prefix_parts.append(build_live2d_system_prefix())
            except Exception as l2d_err:
                bot.logger.debug(f"[MaiReply] 加载 Live2D 服务提示词失败: {l2d_err}")
        if getattr(event, "copilot", False):
            try:
                from run.live2d.service.screen_copilot import (
                    build_copilot_system_prefix,
                    capture_screen_context,
                )
                is_proactive_copilot = bool(getattr(event, "proactive_copilot", False))
                remote_img = getattr(event, "copilot_image", None)
                remote_win = getattr(event, "copilot_window", None)
                if isinstance(remote_img, str) and remote_img.startswith("data:image/"):
                    win_info = remote_win if isinstance(remote_win, dict) else {}
                    screen_ctx = {
                        "window_title": str(win_info.get("title") or ""),
                        "process_name": str(win_info.get("process") or ""),
                        "image_data_url": remote_img,
                        "capture_error": "",
                    }
                else:
                    screen_ctx = await asyncio.to_thread(capture_screen_context)
                prefix_parts.append(build_copilot_system_prefix(screen_ctx, proactive=is_proactive_copilot))
                if screen_ctx.get("image_data_url"):
                    img_part = {"type": "image_url", "image_url": {"url": screen_ctx["image_data_url"]}}
                    if isinstance(content, list):
                        content.append(img_part)
                    else:
                        base_text = str(content or clean_text or "看看我现在的桌面屏幕")
                        content = [{"type": "text", "text": base_text}, img_part]
                history_user_override = "[主动观察桌面]" if is_proactive_copilot else clean_text
            except Exception as copilot_err:
                bot.logger.warning(f"[MaiReply] 屏幕副驾驶采集失败（降级为纯文本对话）: {copilot_err}")
        copilot_prefix = "\n\n".join(p for p in prefix_parts if p) or None

        # 异步处理，传入 triggered_by_llm 标记
        asyncio.create_task(
            engine.handle(
                bot, event, clean_text,
                multimodal_content=content,
                triggered_by_llm=triggered_by_llm,
                system_prompt_prefix=copilot_prefix,
                history_user_text=history_user_override,
                allow_silent=is_proactive_copilot,
            )
        )

    # ------------------------------------------------------------------ 私聊消息处理
    @bot.on(PrivateMessageEvent)
    async def handle_private(event: PrivateMessageEvent):
        text = event.pure_text or ""
        if _cli_bridge_claimed(event):
            return
        follow_up_service.reset_user(event.user_id)

        if await handle_clear_command(event, is_group=False):
            return

        # WebUI / Live2D / Android 均为主人鉴权后的个人私聊通道，即使关闭外部 QQ 陌生人私聊触发也应放行
        is_personal_secondary = getattr(event, "adapter_source", None) in ("webui", "android")
        if not is_personal_secondary and not config.core_reply.config.get("trigger", {}).get("private_trigger", True):
            return

        pure_text, content = await extract_message_content(event, bot)
        clean_text = pure_text or text

        # Live2D 桌面形象服务提示词 + 可选私聊桌面屏幕感知副驾驶
        prefix_parts = []
        history_user_override = None
        is_proactive_copilot = False
        is_live2d = bool(getattr(event, "live2d", False) or getattr(event, "copilot", False))
        if is_live2d:
            try:
                from run.live2d.service.screen_copilot import build_live2d_system_prefix
                prefix_parts.append(build_live2d_system_prefix())
            except Exception as l2d_err:
                bot.logger.debug(f"[MaiReply] 加载私聊 Live2D 服务提示词失败: {l2d_err}")
        if getattr(event, "copilot", False):
            try:
                from run.live2d.service.screen_copilot import (
                    build_copilot_system_prefix,
                    capture_screen_context,
                )
                is_proactive_copilot = bool(getattr(event, "proactive_copilot", False))
                remote_img = getattr(event, "copilot_image", None)
                remote_win = getattr(event, "copilot_window", None)
                if isinstance(remote_img, str) and remote_img.startswith("data:image/"):
                    win_info = remote_win if isinstance(remote_win, dict) else {}
                    screen_ctx = {
                        "window_title": str(win_info.get("title") or ""),
                        "process_name": str(win_info.get("process") or ""),
                        "image_data_url": remote_img,
                        "capture_error": "",
                    }
                else:
                    screen_ctx = await asyncio.to_thread(capture_screen_context)
                prefix_parts.append(build_copilot_system_prefix(screen_ctx, proactive=is_proactive_copilot))
                if screen_ctx.get("image_data_url"):
                    img_part = {"type": "image_url", "image_url": {"url": screen_ctx["image_data_url"]}}
                    if isinstance(content, list):
                        content.append(img_part)
                    else:
                        base_text = str(content or clean_text or "看看我现在的桌面屏幕")
                        content = [{"type": "text", "text": base_text}, img_part]
                history_user_override = "[主动观察桌面]" if is_proactive_copilot else clean_text
            except Exception as copilot_err:
                bot.logger.warning(f"[MaiReply] 私聊屏幕副驾驶采集失败（降级为纯文本对话）: {copilot_err}")
        copilot_prefix = "\n\n".join(p for p in prefix_parts if p) or None

        # 私聊不传 triggered_by_llm，不限制长度
        asyncio.create_task(
            engine.handle(
                bot,
                event,
                clean_text,
                multimodal_content=content,
                system_prompt_prefix=copilot_prefix,
                history_user_text=history_user_override,
                allow_silent=is_proactive_copilot,
            )
        )

    def prefix_check(message: str, prefix: list):
        for p in prefix:
            if message.startswith(p) and p != "":
                bot.logger.info(f"[MaiReply] 消息以触发前缀 {p} 开头，强制触发")
                return True
        return False

# -*- coding: utf-8 -*-
"""
CLI Bridge v2 插件主入口：
1. QQ 混合交互路由器：
   - 优先级 1：待确认交互自动接管（审批 y/always/n/cancel 或 Agent 追问选项/文本答复）
   - 优先级 2：显式前缀指令（/codex、/claude、/cli）及全套子命令（chat/exit/mode/cd/model/sessions/switch/diff/steer/stop/status/new）
   - 优先级 3：引用回复 Bot 发出的任意 CLI 消息自动续聊（空闲则续跑，运行中则实时纠偏）
   - 优先级 4：/codex chat 或 /claude chat 连续对话锁定态
2. 非阻塞 Function Calling（run_cli_tool + cli_session_control）：
   - 脱离 ReplyEngine 抢占取消生命周期，根治僵尸孤儿进程与 120s 锁阻塞
   - 短任务前台内联返回由人设自然回复；长任务自动转后台持续运行，完成或待确认时主动推送到 QQ
3. 插件卸载/重载时通过 plugin_cleanup() 优雅释放常驻进程。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Dict, List, Optional

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent
from developTools.message.message_components import Node, Text
from framework_common.database_util.User import get_user
from framework_common.utils.system_logger import get_logger

from .executor import (
    QQ_MAX_FORWARD_NODES,
    QQ_NODE_MAX_BYTES,
    QQ_NODE_MAX_CHARS,
    build_turn_forward_nodes_data,
    distill_cli_result_with_trigger_llm,
    extract_message_id,
    format_interaction_card,
    format_turn_result,
    record_cli_summary_to_chat_context,
    relay_cli_brief_via_main_model,
    resolve_images,
    split_qq_chunks,
)
from .models import (
    PendingInteraction,
    SessionRecord,
    TurnResult,
    allowed_efforts_for_provider,
    canonical_cwd,
    normalize_mode,
    parse_effort_input,
)
from .runtime import (
    CLI_PREFIXES,
    EXIT_ATTACH_WORDS,
    get_cli_runtime,
    make_channel_key,
    parse_approval_reply,
)

logger = get_logger("cli_bridge")

ERIDANUS_PLUGIN_GUIDE = (
    "[Eridanus 插件开发规范与要求]\n"
    "当且仅当创建或修改 Eridanus 机器人插件时，请遵循以下架构约定：\n"
    "1. 插件目录位于 run/<plugin_name>/，必须包含 __init__.py 与 main.py。\n"
    "2. __init__.py 包含 `plugin_description = '...'`、`dynamic_imports` 与 `function_declarations`。\n"
    "3. 工具函数为异步函数 `async def fn(bot, event, config, ...)`。\n"
    "4. 敏感操作须通过 `await get_user(event.user_id)` 校验 `user.permission`。\n"
    "5. 修改代码后请使用 `python -m py_compile` 确认无语法错误。"
)


def _should_inject_plugin_guide(prompt: str) -> bool:
    low = (prompt or "").lower()
    keywords = ("插件", "plugin", "function_declarations", "dynamic_imports", "run/", "run\\", "eridanus", "bot指令", "机器人功能")
    return any(k in low for k in keywords)


def _get_help_text(provider: Optional[str] = None) -> str:
    p_name = provider.capitalize() if provider else "CLI"
    p_cmd = f"/{provider}" if provider else "/codex"
    return (
        f"【{p_name} 交互终端助手 v2】\n"
        f"• {p_cmd} <需求> ：发起任务；若任务正在运行，则自动进行中途纠偏（Steer）\n"
        f"• {p_cmd} chat / exit ：开启或退出连续对话模式（开启后无需每句输入前缀）\n"
        f"• 引用回复 Bot 的任意 CLI 消息：无需前缀，自动衔接该会话继续对话或纠偏\n"
        f"• {p_cmd} mode <auto|ask|readonly> ：切换权限档位（全自动 / 双向审批 / 只读）\n"
        f"• {p_cmd} cd <目录> ：切换工作目录（支持项目外任意路径）\n"
        f"• {p_cmd} model [模型名] ：查看或全局切换默认模型（跨群/私聊生效，发 `default` 恢复跟随 CLI 默认）\n"
        f"• {p_cmd} reload ：热重载 CLI 外部配置（CC Switch 切换后无需重启 Eridanus）\n"
        f"• {p_cmd} effort [档位] ：查看或切换思考深度（{' / '.join(allowed_efforts_for_provider(provider))} / default）\n"
        f"• {p_cmd} sessions / switch <序号或ID> ：查看与切换历史会话\n"
        f"• {p_cmd} new [目录] ：新建独立会话（保留旧会话历史）\n"
        f"• {p_cmd} status / diff / stop ：查看实时进度、代码改动或优雅中止\n"
        f"💡 也可在 WebUI「CLI 工作台」中同步查看流式输出、Diff 并远程审批。"
    )


async def _send_and_link(
    bot: Any,
    event: Any,
    content: Any,
    session_id: str,
    channel_key: str,
) -> Any:
    """发送消息并记录 message_id -> session_id 映射，支持后续引用续聊。"""
    resp = await bot.send(event, content)
    mid = extract_message_id(resp)
    if mid:
        get_cli_runtime().link_bot_message(mid, session_id, channel_key)
    return resp


def _get_bot_display_name(config: Any) -> str:
    try:
        if hasattr(config, "common_config") and hasattr(config.common_config, "basic_config"):
            name = str((config.common_config.basic_config or {}).get("bot") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return "Eridanus"


def _get_bot_uid(bot: Any) -> str:
    for attr in ("id", "self_id"):
        val = getattr(bot, attr, None)
        if val is not None and str(val).strip() not in ("", "0", "None"):
            return str(val).strip()
    return "10000"


async def _send_forward_entries(
    bot: Any,
    event: Any,
    entries: List[tuple],
    session_id: str,
    channel_key: str,
) -> bool:
    """将 [(nickname, chunk_text), ...] 发送为单条 QQ 合并转发 Node 消息；失败返回 False。"""
    if not entries:
        return False
    uid = _get_bot_uid(bot)
    nodes = [
        Node(user_id=uid, nickname=str(nick or "CLI"), content=[Text(str(txt))])
        for nick, txt in entries
        if str(txt or "").strip()
    ]
    if not nodes:
        return False
    try:
        await _send_and_link(bot, event, nodes, session_id, channel_key)
        return True
    except Exception as exc:
        logger.warning(f"CLI bridge: 发送合并转发失败，将降级为分段文本: {exc}")
        return False


async def _send_result(
    bot: Any,
    event: Any,
    provider: str,
    text: str,
    session_id: str,
    channel_key: str,
    forward_nodes: bool = True,
    node_max_chars: int = QQ_NODE_MAX_CHARS,
    node_max_bytes: int = QQ_NODE_MAX_BYTES,
) -> None:
    if not text:
        await _send_and_link(bot, event, "CLI 执行完毕，无输出内容。", session_id, channel_key)
        return

    nickname = f"{provider.capitalize()} CLI"
    chunks = split_qq_chunks(text, max_chars=node_max_chars, max_bytes=node_max_bytes)
    if not chunks:
        await _send_and_link(bot, event, "CLI 执行完毕，无输出内容。", session_id, channel_key)
        return

    if forward_nodes and (len(chunks) > 1 or len(text) > 500):
        capped = chunks[:QQ_MAX_FORWARD_NODES]
        if len(chunks) > QQ_MAX_FORWARD_NODES:
            omitted = len(chunks) - (QQ_MAX_FORWARD_NODES - 1)
            capped = chunks[:QQ_MAX_FORWARD_NODES - 1] + [
                f"... [后续还有 {omitted} 段内容已折叠，请在 WebUI「CLI 工作台」查看完整记录]"
            ]
        entries = [
            (nickname if len(capped) == 1 else f"{nickname} ({i + 1}/{len(capped)})", c)
            for i, c in enumerate(capped)
        ]
        if await _send_forward_entries(bot, event, entries, session_id, channel_key):
            return

    for chunk in chunks[:5]:
        await _send_and_link(bot, event, chunk, session_id, channel_key)
        if len(chunks) > 1:
            await asyncio.sleep(0.25)
    if len(chunks) > 5:
        await _send_and_link(
            bot,
            event,
            f"... [后续还有 {len(chunks) - 5} 段已折叠，请在 WebUI「CLI 工作台」查看完整记录]",
            session_id,
            channel_key,
        )


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    m, s = divmod(sec, 60)
    if m == 0:
        return f"{s} 秒"
    return f"{m} 分钟" if s == 0 else f"{m} 分 {s} 秒"


def _safe_phase_label(snap: Optional[Dict[str, Any]]) -> str:
    """将运行快照阶段映射为脱敏的状态文案，绝不向 QQ 暴露具体命令原文、环境变量或思考片段。"""
    if not snap:
        return "正在后台执行..."
    phase = str(snap.get("phase") or "").strip().lower()
    mapping = {
        "starting": "正在初始化任务...",
        "thinking": "正在分析问题...",
        "running_command": "正在执行后台操作...",
        "editing": "正在编辑文件...",
        "responding": "正在整理回复...",
        "waiting_interaction": "等待用户确认...",
    }
    return mapping.get(phase, "正在后台执行...")


async def _progress_reporter(
    bot: Any,
    event: Any,
    session: SessionRecord,
    interval: float,
    channel_key: str,
) -> None:
    """脱敏心跳进度汇报（仅展示耗时、安全阶段、步骤数与文件名，绝不暴露命令原文或最近动态）。"""
    if interval <= 0 or not bot or not event:
        return
    rt = get_cli_runtime()
    try:
        while True:
            await asyncio.sleep(interval)
            snap = rt.get_active_run_snapshot(session.session_id)
            if not snap or not rt.is_running(session.session_id):
                break
            # 若正在等待用户审批，不再重复发送心跳打扰
            if snap.get("phase") == "waiting_interaction":
                continue

            lines = [
                f"⏳【{session.provider.capitalize()} 执行进展】",
                f"• 已耗时：{_format_duration(snap.get('elapsed_sec', 0))}",
                f"• 当前阶段：{_safe_phase_label(snap)}",
            ]
            cmds = snap.get("commands") or []
            if cmds:
                lines.append(f"• 已执行步骤：{len(cmds)} 步")
            files = snap.get("files_changed") or []
            if files:
                uniq = list(dict.fromkeys(os.path.basename(str(f.get("path", ""))) for f in files if f.get("path")))
                lines.append(f"• 已触及文件（{len(uniq)}）：{', '.join(uniq[:5])}")
            if snap.get("retry_warning"):
                lines.append("• ⚠️ 上游接口正在自动重试，请稍候...")
            lines.append(f"\n💡 引用本消息或直接发 `/{session.provider} <补充>` 可中途纠偏；发 `/{session.provider} stop` 可优雅中止。")
            try:
                await _send_and_link(bot, event, "\n".join(lines), session.session_id, channel_key)
            except Exception as exc:
                logger.debug(f"CLI bridge: 发送进度汇报忽略: {exc}")
    except asyncio.CancelledError:
        pass


def _attach_qq_interaction_notifier(
    bot: Any,
    event: Any,
    session_id: str,
    channel_key: str,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """把运行时双向审批/追问事件桥接到 QQ 端异步发送卡片。"""
    rt = get_cli_runtime()

    def _notify(inter: PendingInteraction) -> None:
        card = format_interaction_card(inter)

        async def _send_card():
            try:
                await _send_and_link(bot, event, card, session_id, channel_key)
            except Exception as exc:
                logger.warning(f"CLI bridge: 推送审批卡片到 QQ 失败: {exc}")

        try:
            asyncio.run_coroutine_threadsafe(_send_card(), loop)
        except Exception as exc:
            logger.warning(f"CLI bridge: 调度审批卡片发送失败: {exc}")

    rt.register_interaction_notifier(session_id, _notify)


async def _deliver_turn_result_to_qq(
    bot: Any,
    event: Any,
    config: Any,
    session: SessionRecord,
    res: TurnResult,
    channel_key: str,
    user_prompt: str = "",
    include_summary: bool = True,
) -> str:
    """
    任务完成交付链路：
    1. 若开启 enable_summary，先由低成本 trigger_llm 将原始结果压缩为精简客观汇报，
       再交由主回复模型按人设口吻自然转述，并仅将「精简汇报 + 转述回复」写入 core_reply 上下文
       （原始 CLI 执行过程、日志与代码块绝不进入主模型上下文）；
    2. 当 forward_nodes 与 send_raw_result 均开启时，将人设转述、trigger_llm 汇报、
       CLI 执行过程（思考/命令/改动文件）及最终输出统一整理为一条合并转发 Node 卡片发送，
       每条 Node 严格按 QQ 单条安全字符/字节上限自动切分，避免单条超限或群聊多条刷屏。
    """
    cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
    max_len = int(cfg.get("max_output_length", 6000))
    node_max_chars = max(300, min(int(cfg.get("node_max_chars", QQ_NODE_MAX_CHARS) or QQ_NODE_MAX_CHARS), 1200))
    node_max_bytes = max(900, min(int(cfg.get("node_max_bytes", QQ_NODE_MAX_BYTES) or QQ_NODE_MAX_BYTES), 3600))
    forward_nodes = bool(cfg.get("forward_nodes", True))
    send_raw = bool(cfg.get("send_raw_result", True))
    enable_summary = bool(cfg.get("enable_summary", True)) and include_summary
    show_reasoning = bool(cfg.get("show_reasoning", False))
    show_commands = bool(cfg.get("show_commands", False))

    uid = getattr(event, "user_id", None)
    gid = getattr(event, "group_id", None)
    distilled_brief = ""
    persona_reply: Optional[str] = None

    if enable_summary:
        distilled_brief = await distill_cli_result_with_trigger_llm(
            config=config,
            provider=session.provider,
            user_prompt=user_prompt,
            res=res,
            user_id=uid,
            group_id=gid,
        )
        persona_reply = await relay_cli_brief_via_main_model(
            config=config,
            provider=session.provider,
            distilled_brief=distilled_brief,
            user_id=uid,
            group_id=gid,
        )
        # 仅将压缩后的汇报与转述回复写入聊天上下文，原始 CLI 输出与日志绝不污染主模型上下文！
        record_cli_summary_to_chat_context(
            config=config,
            provider=session.provider,
            distilled_brief=distilled_brief,
            persona_reply=persona_reply,
            user_id=uid,
            group_id=gid,
        )

    # 统一合并转发 Node 卡片模式（包含人设转述 + trigger_llm 汇报 + 执行过程 + 详细结果，每条 Node 均严格控长）
    if send_raw and forward_nodes:
        entries = build_turn_forward_nodes_data(
            res,
            bot_name=_get_bot_display_name(config),
            distilled_brief=distilled_brief,
            persona_reply=persona_reply,
            max_output_length=max_len,
            node_max_chars=node_max_chars,
            node_max_bytes=node_max_bytes,
            max_nodes=QQ_MAX_FORWARD_NODES,
            show_reasoning=show_reasoning,
            show_commands=show_commands,
            cwd=session.cwd,
        )
        if await _send_forward_entries(bot, event, entries, session.session_id, channel_key):
            return distilled_brief

    # 降级或非合并转发模式：先安全分段发原始结果，再发转述/汇报
    if send_raw:
        formatted = format_turn_result(res, max_length=max_len)
        await _send_result(
            bot,
            event,
            session.provider,
            formatted,
            session.session_id,
            channel_key,
            forward_nodes=False,
            node_max_chars=node_max_chars,
            node_max_bytes=node_max_bytes,
        )

    final_summary_text = (persona_reply or "").strip() or (distilled_brief if (not send_raw and distilled_brief) else "")
    if final_summary_text:
        for chunk in split_qq_chunks(final_summary_text, max_chars=node_max_chars, max_bytes=node_max_bytes):
            try:
                await _send_and_link(bot, event, chunk, session.session_id, channel_key)
            except Exception:
                pass

    return distilled_brief


async def _dispatch_qq_turn(
    bot: Any,
    event: Any,
    config: Any,
    session: SessionRecord,
    prompt: str,
    image_paths: List[str],
    channel_key: str,
) -> None:
    """QQ 显式指令 / 引用续聊 / 连续对话模式的统一非阻塞调度入口。"""
    rt = get_cli_runtime()
    cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
    timeout = float(cfg.get("timeout", 900))
    report_interval = float(cfg.get("report_interval", 90))
    loop = asyncio.get_running_loop()

    # 注册审批卡片推送器
    _attach_qq_interaction_notifier(bot, event, session.session_id, channel_key, loop)

    dev_inst = ""
    if session.turn_count == 0 and _should_inject_plugin_guide(prompt):
        dev_inst = ERIDANUS_PLUGIN_GUIDE

    action, fut, notice = rt.submit_turn(
        session_id=session.session_id,
        prompt=prompt,
        image_paths=image_paths,
        developer_instructions=dev_inst,
        timeout=timeout,
        allow_steer_if_running=True,
    )

    if action == "steered":
        await _send_and_link(bot, event, f"🧭 {notice}", session.session_id, channel_key)
        return
    if action != "started" or fut is None:
        await _send_and_link(bot, event, f"⚠️ {notice}", session.session_id, channel_key)
        return

    mode_badge = {"full-auto": "全自动", "ask": "双向审批", "readonly": "只读"}.get(session.mode, session.mode)
    eff_model = rt.resolve_effective_model(session)
    model_badge = f" · {eff_model}" if eff_model else ""
    effort_badge = f" · 深度 {session.reasoning_effort}" if session.reasoning_effort else ""
    img_note = f"（含 {len(image_paths)} 张图）" if image_paths else ""
    cwd_short = os.path.basename(session.cwd) or session.cwd
    await _send_and_link(
        bot,
        event,
        f"🚀 已启动 {session.provider.capitalize()} [{mode_badge}{model_badge}{effort_badge} · {cwd_short}]{img_note}，执行中可继续发消息中途纠偏…",
        session.session_id,
        channel_key,
    )

    # 在独立后台协程中等待结果与心跳汇报，不阻塞事件分发线程
    async def _watch_and_deliver():
        reporter = asyncio.create_task(
            _progress_reporter(bot, event, session, report_interval, channel_key)
        ) if report_interval > 0 else None
        try:
            res: TurnResult = await asyncio.wrap_future(fut)
            await _deliver_turn_result_to_qq(
                bot, event, config, session, res, channel_key,
                user_prompt=prompt, include_summary=True,
            )
        except Exception as exc:
            logger.error(f"CLI bridge: 等待或发送结果异常: {exc}", exc_info=True)
            try:
                await _send_and_link(bot, event, f"❌ CLI 任务回调异常: {exc}", session.session_id, channel_key)
            except Exception:
                pass
        finally:
            if reporter:
                reporter.cancel()
                try:
                    await reporter
                except asyncio.CancelledError:
                    pass

    asyncio.create_task(_watch_and_deliver(), name=f"cli-qq-watch-{session.session_id}")


# ======================================================================
# Function Calling 工具接口（供 core_reply / ReplyEngine 调用）
# ======================================================================

async def run_cli_tool(
    bot,
    event,
    config,
    provider: str,
    prompt: str,
    reset_session: bool = False,
    cwd: Optional[str] = None,
    mode: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    image_path: Optional[str] = None,
    **kwargs,
) -> str:
    """
    供大模型 Function Calling 调用的非阻塞 CLI 工具：
    - 彻底脱离 ReplyEngine 的 Task 抢占生命周期（用户发新消息不会产生孤儿僵尸进程）
    - 短任务在 fc_inline_wait_seconds（默认 25s）内完成直接返回给当前人设回复
    - 耗时较长任务自动转入后台持续运行并释放聊天锁，完成后由后台主动推送结果到 QQ
    """
    cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
    if not cfg.get("enable", True):
        return "CLI Bridge 当前未启用。"

    required_perm = int(cfg.get("permission_level", 10))
    user = await get_user(event.user_id)
    if user.permission < required_perm:
        return f"权限不足：当前操作需要权限等级 {required_perm}，您当前等级为 {user.permission}"

    prov = "claude" if str(provider).strip().lower() == "claude" else "codex"
    group_id = getattr(event, "group_id", None)
    channel_key = make_channel_key(event.user_id, group_id)
    rt = get_cli_runtime()

    if cwd and not os.path.isdir(os.path.expanduser(cwd)):
        return f"指定的工作目录不存在：{cwd}"

    if reasoning_effort is not None and str(reasoning_effort).strip():
        _, eff_ok, eff_err = parse_effort_input(reasoning_effort, provider=prov)
        if not eff_ok:
            return eff_err

    session = rt.get_or_create_channel_session(
        channel_key=channel_key,
        provider=prov,  # type: ignore[arg-type]
        owner_user_id=str(event.user_id),
        group_id=str(group_id) if group_id is not None else None,
        source="fc",
        reset=bool(reset_session),
        cwd=cwd,
        mode=mode,
        reasoning_effort=reasoning_effort,
    )

    imgs = await resolve_images(bot, event, raw_image=image_path)
    loop = asyncio.get_running_loop()
    _attach_qq_interaction_notifier(bot, event, session.session_id, channel_key, loop)

    dev_inst = ERIDANUS_PLUGIN_GUIDE if (session.turn_count == 0 and _should_inject_plugin_guide(prompt)) else ""
    timeout = float(cfg.get("timeout", 900))
    inline_wait = float(cfg.get("fc_inline_wait_seconds", 0))
    report_interval = float(cfg.get("report_interval", 90))

    logger.info(
        f"CLI bridge FC invoked: provider={prov} session={session.session_id} user={event.user_id} "
        f"group={group_id} mode={session.mode} cwd={session.cwd} inline_wait={inline_wait}s"
    )

    action, fut, notice = rt.submit_turn(
        session_id=session.session_id,
        prompt=prompt,
        image_paths=imgs,
        developer_instructions=dev_inst,
        timeout=timeout,
        allow_steer_if_running=True,
    )

    if action == "steered":
        return f"任务正在后台执行，已实时注入补充要求（{notice}）。完成后会汇总回报，现在可以继续正常聊天。"
    if action != "started" or fut is None:
        return f"启动 CLI 任务失败：{notice}"

    # 独立后台任务接管结果交付（原始输出不进主模型上下文，完成后走 trigger_llm 蒸馏 -> 主模型人设转述 -> 仅写精简汇报进上下文）
    delivered_inline = {"done": False}

    async def _bg_handoff_monitor():
        reporter = asyncio.create_task(
            _progress_reporter(bot, event, session, report_interval, channel_key)
        ) if report_interval > 0 else None
        try:
            res: TurnResult = await asyncio.wrap_future(fut)
            if not delivered_inline["done"]:
                await _deliver_turn_result_to_qq(
                    bot, event, config, session, res, channel_key,
                    user_prompt=prompt, include_summary=True,
                )
        except Exception as exc:
            logger.error(f"CLI bridge FC 后台监听异常: {exc}", exc_info=True)
        finally:
            if reporter:
                reporter.cancel()
                try:
                    await reporter
                except asyncio.CancelledError:
                    pass

    bg_task = asyncio.create_task(_bg_handoff_monitor(), name=f"cli-fc-bg-{session.session_id}")

    # 默认 fc_inline_wait_seconds == 0：完全零阻塞！立刻把精简回执交还给主回复模型，绝不阻塞正常对话
    if inline_wait <= 0:
        return (
            f"已将任务派发给后台 {prov.capitalize()} CLI 异步执行（会话 {session.session_id[-6:]}，目录 `{session.cwd}`）。"
            f"本次调用不阻塞对话，原始日志不会进入聊天上下文；任务完成后会由后台自动提炼摘要并汇报，请先简短自然地告知用户已经安排处理。"
        )

    try:
        # 若用户显式配置了 >0 的短等待窗口，仍只把 trigger_llm 压缩后的简短摘要交回主模型，绝不塞入原始长日志！
        res: TurnResult = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(fut)), timeout=inline_wait)
        delivered_inline["done"] = True
        bg_task.cancel()
        if bool(cfg.get("send_raw_result", True)):
            await _deliver_turn_result_to_qq(
                bot, event, config, session, res, channel_key,
                user_prompt=prompt, include_summary=False,
            )
        distilled = await distill_cli_result_with_trigger_llm(
            config=config,
            provider=prov,
            user_prompt=prompt,
            res=res,
            user_id=getattr(event, "user_id", None),
            group_id=group_id,
        )
        return f"[后台 {prov.capitalize()} 任务已完成 · trigger_llm 精简汇报]\n{distilled}"
    except asyncio.TimeoutError:
        snap = rt.get_active_run_snapshot(session.session_id) or {}
        cur_act = _safe_phase_label(snap)
        return (
            f"已启动 {prov.capitalize()} CLI 后台任务（会话 {session.session_id[-6:]}，当前进展：{cur_act}）。"
            f"任务正在后台异步执行，不阻塞继续聊天；完成后会由后台提炼摘要并自动汇报。"
        )
    except asyncio.CancelledError:
        logger.info(f"CLI bridge FC 等待被新消息抢占，任务 {session.session_id} 已平滑转入后台继续运行")
        raise


def _get_configured_master_id(config: Any) -> str:
    """从配置读取主人 QQ 号，用于跨端 CLI 会话归属校验。"""
    try:
        if hasattr(config, "common_config") and hasattr(config.common_config, "basic_config"):
            mid = (config.common_config.basic_config or {}).get("master", {}).get("id")
            if mid is not None and str(mid).strip():
                return str(mid).strip()
    except Exception:
        pass
    return ""


def _can_access_session(config: Any, user_id: Any, session: Any, channel_key: str = "") -> bool:
    """
    校验当前用户是否有权读取、操控或切换指定 CLI 会话：
    - 配置的 Master 允许跨端访问任意会话（便于 QQ / WebUI 协同）；
    - 普通高权限用户仅允许访问自身创建的会话（owner_user_id 匹配）或同通道无主会话。
    """
    if session is None:
        return False
    uid = str(user_id if user_id is not None else "").strip()
    if not uid:
        return False
    master_id = _get_configured_master_id(config)
    if master_id and uid == master_id:
        return True
    owner = getattr(session, "owner_user_id", None)
    owner_str = str(owner).strip() if owner is not None else ""
    if owner_str:
        return owner_str == uid
    sess_ch = str(getattr(session, "channel_key", "") or "").strip()
    return bool(channel_key and sess_ch and sess_ch == channel_key)


async def cli_session_control(
    bot,
    event,
    config,
    action: str,
    provider: str = "codex",
    text: str = "",
    session_id: str = "",
    **kwargs,
) -> str:
    """供大模型调用的 CLI 会话控制工具（查进度 / 中途纠偏 / 审批 / 回答追问 / 中止 / Diff / 会话列表）。"""
    cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
    required_perm = int(cfg.get("permission_level", 10))
    user = await get_user(event.user_id)
    if user.permission < required_perm:
        return f"权限不足：需要等级 {required_perm}，当前为 {user.permission}"

    rt = get_cli_runtime()
    prov = "claude" if str(provider).strip().lower() == "claude" else "codex"
    channel_key = make_channel_key(event.user_id, getattr(event, "group_id", None))
    act = str(action or "").strip().lower()

    if act == "list":
        sessions = rt.list_sessions_summary(channel_key=channel_key, limit=10)
        if not sessions:
            return "当前通道暂无 CLI 会话记录。"
        lines = ["当前通道最近的 CLI 会话："]
        for i, s in enumerate(sessions, 1):
            st = "运行中" if s.get("is_running") else ("待审批" if s.get("pending_count") else "空闲")
            lines.append(f"{i}. [{s['provider']}] {s['session_id']} ({st}) · {s['title']} · 目录 {s['cwd']}")
        return "\n".join(lines)

    session = rt.store.get_session(session_id) if session_id else rt.store.get_active_session(channel_key, prov)  # type: ignore[arg-type]
    if not session:
        return f"当前没有找到 {prov.capitalize()} 会话。"
    if not _can_access_session(config, event.user_id, session, channel_key=channel_key):
        return f"权限不足：无权访问或操控不属于你的会话 {session.session_id}。"

    if act == "status":
        snap = rt.get_active_run_snapshot(session.session_id)
        pending = rt.get_pending_interactions(session_id=session.session_id)
        lines = [
            f"会话 {session.session_id} ({session.provider} / {session.mode})",
            f"目录：{session.cwd}",
            f"状态：{'运行中' if snap else ('待确认' if pending else '空闲')}",
        ]
        if snap:
            lines.append(f"耗时：{_format_duration(snap.get('elapsed_sec', 0))}，当前：{_safe_phase_label(snap)}")
        if pending:
            lines.append(f"待处理请求：{pending[0].title} — {pending[0].summary[:200]}")
        return "\n".join(lines)

    if act == "steer":
        if not (text or "").strip():
            return "请提供要注入的补充指令内容。"
        res_act, _, notice = rt.submit_turn(session.session_id, text.strip(), allow_steer_if_running=True)
        return f"[{res_act}] {notice}"

    if act in ("approve", "always", "deny", "cancel", "answer"):
        pending = rt.get_pending_interactions(session_id=session.session_id) or rt.get_pending_interactions(channel_key=channel_key)
        if not pending:
            return "当前没有等待处理的审批或提问请求。"
        decision_map = {
            "approve": "accept",
            "always": "acceptForSession",
            "deny": "decline",
            "cancel": "cancel",
            "answer": None,
        }
        ok, msg = rt.resolve_interaction(
            pending[0].request_id,
            decision=decision_map[act],
            free_text=text,
            resolved_by=f"fc:{event.user_id}",
        )
        return msg if ok else f"处理失败：{msg}"

    if act == "stop":
        ok, msg = rt.interrupt_session(session.session_id)
        return msg

    if act == "diff":
        detail = rt.get_session_detail(session.session_id) or {}
        diff_txt = str(detail.get("latest_diff") or "").strip()
        return diff_txt[:3500] if diff_txt else "当前会话尚无记录的代码 Diff。"

    return f"未知控制动作：{action}"


# ======================================================================
# 插件生命周期钩子
# ======================================================================

async def plugin_cleanup():
    """插件卸载或热重载时优雅清理所有后台 CLI 会话与常驻 app-server。"""
    try:
        rt = get_cli_runtime()
        await asyncio.to_thread(rt.shutdown)
        logger.info("CLI bridge: plugin_cleanup 已释放全部 CLI 后台进程")
    except Exception as exc:
        logger.warning(f"CLI bridge: plugin_cleanup 异常: {exc}")


# ======================================================================
# 插件主入口（QQ 群聊 / 私聊混合交互路由）
# ======================================================================

def main(bot, config):
    @bot.on(GroupMessageEvent)
    @bot.on(PrivateMessageEvent)
    async def cli_message_handler(event):
        current_cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
        if not current_cfg.get("enable", True):
            return
        rt = get_cli_runtime()

        text = (getattr(event, "pure_text", None) or "").strip()
        low = text.lower()
        group_id = getattr(event, "group_id", None)
        channel_key = make_channel_key(event.user_id, group_id)

        # ------------------------------------------------------------------
        # 优先级 1：待确认交互（审批 / Agent 追问）直接回复接管
        # ------------------------------------------------------------------
        pending_list = rt.get_pending_interactions(channel_key=channel_key)
        if pending_list and text:
            # 允许在等待确认时直接输入 /codex stop 中止
            matched_stop = any(low == f"{p} stop" or low == f"{p} cancel" for p in CLI_PREFIXES)
            if not matched_stop:
                required_perm = int(current_cfg.get("permission_level", 10))
                user = await get_user(event.user_id)
                if user.permission < required_perm:
                    await bot.send(event, f"权限不足：无法处理 CLI 审批请求（需要等级 {required_perm}，当前为 {user.permission}）。")
                    return
                rt.mark_event_claimed(event)
                inter = pending_list[0]
                if inter.kind == "user_input":
                    ok, msg = rt.resolve_interaction(
                        inter.request_id,
                        free_text=text,
                        resolved_by=f"qq:{event.user_id}",
                    )
                    await _send_and_link(bot, event, f"✅ {msg}", inter.session_id, channel_key)
                    return
                else:
                    decision = parse_approval_reply(text)
                    if decision:
                        ok, msg = rt.resolve_interaction(
                            inter.request_id,
                            decision=decision,
                            resolved_by=f"qq:{event.user_id}",
                        )
                        await _send_and_link(bot, event, f"✅ {msg}", inter.session_id, channel_key)
                        return
                    # 用户发了非审批词且非显式命令，友好提示如何回复
                    if not any(low == p or low.startswith(p + " ") for p in CLI_PREFIXES):
                        await _send_and_link(
                            bot,
                            event,
                            "⏳ 当前正等待你确认上述操作：请回复 `y`（允许）/ `always`（本会话允许）/ `n`（拒绝）/ `cancel`（中止）。",
                            inter.session_id,
                            channel_key,
                        )
                        return

        # ------------------------------------------------------------------
        # 优先级 2：显式前缀指令 (/codex, /claude, /cli)
        # ------------------------------------------------------------------
        matched_prefix = None
        for p in CLI_PREFIXES:
            if low == p or low.startswith(p + " ") or low.startswith(p + "\n"):
                matched_prefix = p
                break

        if matched_prefix:
            rt.mark_event_claimed(event)
            required_perm = int(current_cfg.get("permission_level", 10))
            user = await get_user(event.user_id)
            if user.permission < required_perm:
                await bot.send(event, f"权限不足：CLI 指令需要权限等级 {required_perm}，您当前等级为 {user.permission}。")
                return

            provider = CLI_PREFIXES[matched_prefix]
            sub_text = text[len(matched_prefix):].strip()
            sub_low = sub_text.lower()

            # help
            if sub_low in ("help", "-h", "--help", "帮助"):
                await bot.send(event, _get_help_text(provider))
                return

            # exit / detach
            if sub_low in ("exit", "detach", "quit", "退出"):
                old_sid = rt.detach_channel(channel_key)
                if old_sid:
                    await bot.send(event, f"已退出 {provider.capitalize()} 连续对话模式，恢复日常聊天。")
                else:
                    await bot.send(event, "当前未处于 CLI 连续对话模式。")
                return

            # chat / attach
            if sub_low in ("chat", "attach", "进入", "锁定"):
                session = rt.get_or_create_channel_session(
                    channel_key=channel_key,
                    provider=provider,  # type: ignore[arg-type]
                    owner_user_id=str(event.user_id),
                    group_id=str(group_id) if group_id is not None else None,
                    source="qq",
                )
                rt.attach_channel(channel_key, session.session_id)
                await _send_and_link(
                    bot,
                    event,
                    (
                        f"🔗 已进入 {provider.capitalize()} 连续对话模式（会话 {session.session_id[-6:]} · 模式 `{session.mode}` · 目录 `{session.cwd}`）。\n"
                        f"接下来直接发消息即可与 {provider.capitalize()} 对话或中途纠偏；发送 `/exit` 或 `{matched_prefix} exit` 退出。"
                    ),
                    session.session_id,
                    channel_key,
                )
                return

            # new [optional cwd] / reset
            if sub_low in ("new", "reset", "新建", "重置", "清空") or sub_low.startswith("new "):
                arg_cwd = sub_text[4:].strip() if sub_low.startswith("new ") else ""
                if arg_cwd and not os.path.isdir(os.path.expanduser(arg_cwd)):
                    await bot.send(event, f"⚠️ 指定工作目录不存在：`{arg_cwd}`")
                    return
                session = rt.get_or_create_channel_session(
                    channel_key=channel_key,
                    provider=provider,  # type: ignore[arg-type]
                    owner_user_id=str(event.user_id),
                    group_id=str(group_id) if group_id is not None else None,
                    source="qq",
                    reset=True,
                    cwd=arg_cwd or None,
                )
                if rt.get_attached_session_id(channel_key):
                    rt.attach_channel(channel_key, session.session_id)
                await _send_and_link(
                    bot,
                    event,
                    f"✨ 已开启全新 {provider.capitalize()} 会话（ID `{session.session_id[-6:]}` · 目录 `{session.cwd}` · 模式 `{session.mode}`）。",
                    session.session_id,
                    channel_key,
                )
                return

            # stop / cancel / kill
            if sub_low in ("stop", "cancel", "kill", "停止", "终止", "取消"):
                session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]
                if not session:
                    await bot.send(event, f"当前没有正在运行的 {provider.capitalize()} 会话。")
                    return
                ok, msg = rt.interrupt_session(session.session_id)
                await _send_and_link(bot, event, f"{'⏹️' if ok else 'ℹ️'} {msg}", session.session_id, channel_key)
                return

            # status
            if sub_low in ("status", "状态"):
                session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]
                attached_sid = rt.get_attached_session_id(channel_key)
                global_model = rt.get_default_model(provider)  # type: ignore[arg-type]
                if not session:
                    model_hint = f"`{global_model}`（全局默认）" if global_model else "跟随 CLI 默认"
                    await bot.send(
                        event,
                        f"【{provider.capitalize()} 状态】\n"
                        f"• 当前无存续会话（下次发送需求将自动创建）\n"
                        f"• 默认模型：{model_hint}",
                    )
                    return
                snap = rt.get_active_run_snapshot(session.session_id)
                pending = rt.get_pending_interactions(session_id=session.session_id)
                st_label = "等待你确认审批/输入" if pending else ("正在执行中" if snap else "空闲")
                if session.model:
                    model_label = f"{session.model}（当前会话覆盖）"
                elif global_model:
                    model_label = f"{global_model}（全局默认）"
                else:
                    model_label = "跟随 CLI 默认"
                lines = [
                    f"【{provider.capitalize()} 会话状态】",
                    f"• 会话 ID：{session.session_id}（远端：{session.remote_session_id[:12] or '未建连'}）",
                    f"• 运行状态：{st_label}" + (f"（已运行 {_format_duration(snap['elapsed_sec'])}）" if snap else ""),
                    f"• 连续模式：{'已开启（发 /exit 退出）' if attached_sid == session.session_id else '未开启'}",
                    f"• 权限档位：{session.mode} | 模型：{model_label} | 思考深度：{session.reasoning_effort or '默认'}",
                    f"• 工作目录：{session.cwd}",
                    f"• 累计轮次：{session.turn_count} 轮 | Token：{session.total_input_tokens + session.total_output_tokens:,}",
                ]
                if snap:
                    lines.append(f"• 当前阶段：{_safe_phase_label(snap)}")
                if pending:
                    lines.append(f"• 待确认项：{pending[0].title} — {pending[0].summary[:120]}")
                await _send_and_link(bot, event, "\n".join(lines), session.session_id, channel_key)
                return

            # diff
            if sub_low in ("diff", "改动", "变更"):
                session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]
                if not session:
                    await bot.send(event, "当前没有活跃会话。")
                    return
                detail = rt.get_session_detail(session.session_id) or {}
                diff_txt = str(detail.get("latest_diff") or "").strip()
                if not diff_txt:
                    await _send_and_link(bot, event, "当前会话暂无捕获到的文件 Diff。", session.session_id, channel_key)
                    return
                node_max_chars = max(300, min(int(current_cfg.get("node_max_chars", QQ_NODE_MAX_CHARS) or QQ_NODE_MAX_CHARS), 1200))
                node_max_bytes = max(900, min(int(current_cfg.get("node_max_bytes", QQ_NODE_MAX_BYTES) or QQ_NODE_MAX_BYTES), 3600))
                await _send_result(
                    bot,
                    event,
                    provider,
                    f"【最新代码 Diff · {session.session_id[-6:]}】\n{diff_txt[:12000]}",
                    session.session_id,
                    channel_key,
                    forward_nodes=bool(current_cfg.get("forward_nodes", True)),
                    node_max_chars=node_max_chars,
                    node_max_bytes=node_max_bytes,
                )
                return

            # mode <auto|ask|readonly>
            if sub_low == "mode" or sub_low.startswith("mode "):
                arg = sub_text[4:].strip()
                session = rt.get_or_create_channel_session(
                    channel_key=channel_key,
                    provider=provider,  # type: ignore[arg-type]
                    owner_user_id=str(event.user_id),
                    group_id=str(group_id) if group_id is not None else None,
                    source="qq",
                )
                if not arg:
                    await _send_and_link(
                        bot,
                        event,
                        f"当前权限档位：`{session.mode}`\n可选：`{matched_prefix} mode auto`（全自动）| `ask`（双向审批）| `readonly`（只读分析）",
                        session.session_id,
                        channel_key,
                    )
                    return
                new_mode = normalize_mode(arg, session.mode)
                rt.update_session_settings(session.session_id, mode=new_mode)
                desc = {
                    "full-auto": "全自动执行（免打扰）",
                    "ask": "双向交互审批（执行命令/修改文件前向 QQ 与 WebUI 请求确认）",
                    "readonly": "只读分析模式（禁止写入与修改）",
                }[new_mode]
                await _send_and_link(bot, event, f"🔧 已切换权限档位为 `{new_mode}` — {desc}", session.session_id, channel_key)
                return

            # cd <path>
            if sub_low == "cd" or sub_low.startswith("cd "):
                arg = sub_text[2:].strip().strip('"').strip("'")
                session = rt.get_or_create_channel_session(
                    channel_key=channel_key,
                    provider=provider,  # type: ignore[arg-type]
                    owner_user_id=str(event.user_id),
                    group_id=str(group_id) if group_id is not None else None,
                    source="qq",
                )
                if not arg:
                    await _send_and_link(bot, event, f"当前工作目录：`{session.cwd}`\n用法：`{matched_prefix} cd <目录路径>`", session.session_id, channel_key)
                    return
                updated, msg = rt.update_session_settings(session.session_id, cwd=arg)
                if not updated:
                    await bot.send(event, f"⚠️ {msg}")
                else:
                    await _send_and_link(bot, event, f"📁 工作目录已切换为：`{updated.cwd}`", updated.session_id, channel_key)
                return

            # reload（热重载 CLI 外部配置，CC Switch 切换后免重启）
            if sub_low in ("reload", "refresh", "重载", "刷新", "同步配置"):
                session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]
                ok, msg = await asyncio.to_thread(
                    rt.reload_backend,
                    provider,  # type: ignore[arg-type]
                    session.session_id if session else None,
                    True,
                )
                if session:
                    await _send_and_link(bot, event, msg if ok else f"⚠️ {msg}", session.session_id, channel_key)
                else:
                    await bot.send(event, msg if ok else f"⚠️ {msg}")
                return

            # model [name] — 默认直接全局生效（跨群/私聊统一），可选 `model session <name>` 仅覆盖当前会话
            if sub_low == "model" or sub_low.startswith("model "):
                arg = sub_text[5:].strip()
                existing_session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]

                async def _reply_model_msg(msg_text: str):
                    if existing_session:
                        await _send_and_link(bot, event, msg_text, existing_session.session_id, channel_key)
                    else:
                        await bot.send(event, msg_text)

                if arg.lower() in ("reload", "refresh", "重载", "刷新"):
                    ok, msg = await asyncio.to_thread(
                        rt.reload_backend,
                        provider,  # type: ignore[arg-type]
                        existing_session.session_id if existing_session else None,
                        True,
                    )
                    await _reply_model_msg(msg if ok else f"⚠️ {msg}")
                    return

                if not arg:
                    extra = ""
                    cli_default_model = ""
                    if provider == "codex":
                        ms = await asyncio.to_thread(rt.codex.list_models)
                        cli_cfg = await asyncio.to_thread(rt.codex.get_cli_default_config)
                        cli_default_model = cli_cfg.get("model", "")
                        if existing_session:
                            fresh_sess = rt.store.get_session(existing_session.session_id)
                            if fresh_sess:
                                existing_session = fresh_sess
                        if ms:
                            extra = "\n可用模型：" + ", ".join(m["id"] for m in ms[:10])
                    global_model = rt.get_default_model(provider)  # type: ignore[arg-type]
                    if existing_session and existing_session.model:
                        fallback_label = global_model or cli_default_model or "跟随 CLI 默认"
                        cur_line = (
                            f"当前会话模型：`{existing_session.model}`（单会话覆盖；全局默认：`{fallback_label}`）"
                        )
                    elif global_model:
                        cli_note = (
                            f"；CLI 原生默认：`{cli_default_model}`"
                            if cli_default_model and cli_default_model != global_model
                            else ""
                        )
                        cur_line = f"当前全局默认模型：`{global_model}`（全群/私聊生效{cli_note}）"
                    else:
                        cur_line = (
                            f"当前全局默认模型：跟随 CLI 默认（`{cli_default_model}`）"
                            if cli_default_model
                            else "当前全局默认模型：跟随 CLI 默认配置"
                        )
                    await _reply_model_msg(
                        f"{cur_line}{extra}\n"
                        f"全局切换：`{matched_prefix} model <模型名>`（跨群/私聊生效，发 `default` 恢复跟随 CLI 默认，发 `reload` 热重载外部配置）"
                    )
                    return

                # 可选语法：`/codex model session <模型名>` 仅覆盖当前会话，不动全局默认
                arg_parts = arg.split(None, 1)
                if len(arg_parts) == 2 and arg_parts[0].lower() in ("session", "local", "当前", "仅本群"):
                    local_arg = arg_parts[1].strip()
                    session = rt.get_or_create_channel_session(
                        channel_key=channel_key,
                        provider=provider,  # type: ignore[arg-type]
                        owner_user_id=str(event.user_id),
                        group_id=str(group_id) if group_id is not None else None,
                        source="qq",
                    )
                    local_target = "" if local_arg.lower() in ("default", "默认", "reset") else local_arg
                    rt.update_session_settings(session.session_id, model=local_target)
                    eff_global = rt.get_default_model(provider)  # type: ignore[arg-type]
                    fallback_desc = f"全局默认 `{eff_global}`" if eff_global else "全局/CLI 默认配置"
                    await _send_and_link(
                        bot,
                        event,
                        f"🧠 已仅对当前会话切换模型为：`{local_target or fallback_desc}`",
                        session.session_id,
                        channel_key,
                    )
                    return

                # 默认行为：全局设置默认模型，并同步清除历史会话的旧单会话覆盖，跨群/私聊立即统一生效
                target_model = "" if arg.lower() in ("default", "默认", "reset") else arg
                saved_model, cleared = rt.set_global_default_model(
                    provider,  # type: ignore[arg-type]
                    target_model,
                    clear_session_overrides=True,
                )
                if saved_model:
                    sync_note = f"（已同步覆盖 {cleared} 个历史会话）" if cleared else ""
                    await _reply_model_msg(
                        f"🧠 已全局切换 {provider.capitalize()} 默认模型为：`{saved_model}`\n"
                        f"• 对所有群聊、私聊及后续新建会话立即生效{sync_note}"
                    )
                else:
                    cli_hint = ""
                    if provider == "codex":
                        cli_m = (await asyncio.to_thread(rt.codex.get_cli_default_config)).get("model", "")
                        if cli_m:
                            cli_hint = f"（当前为 `{cli_m}`）"
                    await _reply_model_msg(
                        f"🧠 已恢复 {provider.capitalize()} 全局模型为跟随 CLI 默认配置{cli_hint}\n"
                        f"• 对所有群聊、私聊及后续新建会话立即生效"
                    )
                return

            # effort [level] / thinking / reasoning
            effort_prefixes = ("effort", "thinking", "reasoning", "思考", "深度")
            matched_effort_cmd = next((ep for ep in effort_prefixes if sub_low == ep or sub_low.startswith(ep + " ")), None)
            if matched_effort_cmd:
                arg = sub_text[len(matched_effort_cmd):].strip()
                session = rt.get_or_create_channel_session(
                    channel_key=channel_key,
                    provider=provider,  # type: ignore[arg-type]
                    owner_user_id=str(event.user_id),
                    group_id=str(group_id) if group_id is not None else None,
                    source="qq",
                )
                allowed_txt = " / ".join(allowed_efforts_for_provider(provider))
                if not arg:
                    extra = ""
                    if provider == "codex":
                        ms = await asyncio.to_thread(rt.codex.list_models)
                        if ms:
                            eff_model = rt.resolve_effective_model(session)
                            cur_m = next((m for m in ms if eff_model and m["id"] == eff_model), None) or next((m for m in ms if m.get("is_default")), None)
                            if cur_m and cur_m.get("supported_reasoning_efforts"):
                                m_effs = [str(e.get("effort") or "") for e in cur_m["supported_reasoning_efforts"] if e.get("effort")]
                                if m_effs:
                                    def_e = cur_m.get("default_reasoning_effort") or "默认"
                                    extra = f"\n当前模型（{cur_m['id']}）声明档位：{' / '.join(m_effs)}（模型默认：{def_e}）"
                    await _send_and_link(
                        bot,
                        event,
                        (
                            f"当前思考深度：`{session.reasoning_effort or '跟随 CLI 默认配置'}`{extra}\n"
                            f"可选档位：{allowed_txt}（支持中文如 低/中/高/超高，发 `default` 恢复默认）\n"
                            f"用法：`{matched_prefix} effort <档位>`"
                        ),
                        session.session_id,
                        channel_key,
                    )
                    return
                norm_eff, ok, err_msg = parse_effort_input(arg, provider=provider)
                if not ok:
                    await _send_and_link(bot, event, f"⚠️ {err_msg}", session.session_id, channel_key)
                    return
                rt.update_session_settings(session.session_id, reasoning_effort=norm_eff)
                await _send_and_link(
                    bot,
                    event,
                    f"🎯 已切换思考深度为：`{norm_eff or '跟随 CLI 默认配置'}`（下一轮生效）",
                    session.session_id,
                    channel_key,
                )
                return

            # sessions
            if sub_low in ("sessions", "list", "会话", "历史"):
                items = rt.list_sessions_summary(channel_key=channel_key, provider=provider, limit=10)
                if not items:
                    await bot.send(event, f"当前通道暂无 {provider.capitalize()} 会话记录。")
                    return
                lines = [f"【{provider.capitalize()} 历史会话列表】"]
                for idx, s in enumerate(items, 1):
                    active_mark = "★ " if s.get("is_active_for_channel") else "  "
                    st = "运行中" if s.get("is_running") else "空闲"
                    lines.append(
                        f"{active_mark}[{idx}] `{s['session_id'][-6:]}` ({st} · {s['mode']}) {s['title']} | {os.path.basename(s['cwd']) or s['cwd']}"
                    )
                lines.append(f"\n发送 `{matched_prefix} switch <序号或ID>` 切换会话。")
                await bot.send(event, "\n".join(lines))
                return

            # switch <idx|id>
            if sub_low.startswith("switch ") or sub_low.startswith("切换 "):
                target = sub_text.split(None, 1)[1].strip()
                items = rt.list_sessions_summary(channel_key=channel_key, provider=provider, limit=30)
                chosen_id = None
                if target.isdigit() and 1 <= int(target) <= len(items):
                    chosen_id = items[int(target) - 1]["session_id"]
                else:
                    for s in items:
                        if s["session_id"] == target or s["session_id"].endswith(target):
                            chosen_id = s["session_id"]
                            break
                if not chosen_id:
                    # 仅允许会话所有者或配置的 Master 按全库 ID 跨端切换（例如 WebUI 创建的会话）
                    direct = rt.store.get_session(target)
                    if direct and direct.provider == provider:
                        if not _can_access_session(config, event.user_id, direct, channel_key=channel_key):
                            await bot.send(event, f"权限不足：无权切换至不属于你的会话 `{target}`。")
                            return
                        chosen_id = direct.session_id
                if not chosen_id:
                    await bot.send(event, f"⚠️ 未找到匹配的会话：`{target}`")
                    return
                target_sess = rt.store.get_session(chosen_id)
                if not target_sess or not _can_access_session(config, event.user_id, target_sess, channel_key=channel_key):
                    await bot.send(event, f"权限不足：无权切换至会话 `{chosen_id}`。")
                    return
                rec = rt.store.set_active_session(channel_key, chosen_id)
                if rec:
                    if rt.get_attached_session_id(channel_key):
                        rt.attach_channel(channel_key, rec.session_id)
                    await _send_and_link(
                        bot,
                        event,
                        f"🔄 已切换至会话 `{rec.session_id[-6:]}`：{rec.title}\n目录：`{rec.cwd}` | 模式：`{rec.mode}`",
                        rec.session_id,
                        channel_key,
                    )
                return

            # explicit steer
            if sub_low.startswith("steer ") or sub_low.startswith("纠偏 "):
                steer_prompt = sub_text.split(None, 1)[1].strip()
                session = rt.store.get_active_session(channel_key, provider)  # type: ignore[arg-type]
                if not session:
                    await bot.send(event, f"当前没有活跃的 {provider.capitalize()} 会话。")
                    return
                imgs = await resolve_images(bot, event)
                await _dispatch_qq_turn(bot, event, config, session, steer_prompt, imgs, channel_key)
                return

            # explicit approve / always / deny
            if sub_low in ("approve", "allow", "always", "deny", "decline"):
                pending = rt.get_pending_interactions(channel_key=channel_key)
                if not pending:
                    await bot.send(event, "当前没有等待审批的请求。")
                    return
                dec = parse_approval_reply(sub_low) or "decline"
                ok, msg = rt.resolve_interaction(pending[0].request_id, decision=dec, resolved_by=f"qq:{event.user_id}")
                await _send_and_link(bot, event, f"✅ {msg}", pending[0].session_id, channel_key)
                return

            # 普通任务执行 / 运行中自动纠偏
            imgs = await resolve_images(bot, event)
            if not sub_text and not imgs:
                await bot.send(event, _get_help_text(provider))
                return
            if not sub_text and imgs:
                sub_text = "请分析该图片的内容并处理相关代码需求。"

            session = rt.get_or_create_channel_session(
                channel_key=channel_key,
                provider=provider,  # type: ignore[arg-type]
                owner_user_id=str(event.user_id),
                group_id=str(group_id) if group_id is not None else None,
                source="qq",
            )
            await _dispatch_qq_turn(bot, event, config, session, sub_text, imgs, channel_key)
            return

        # ------------------------------------------------------------------
        # 优先级 3：引用回复 Bot 的 CLI 消息 -> 自动延续该会话（或中途纠偏）
        # ------------------------------------------------------------------
        quoted_session = rt.resolve_quoted_session(event)
        if quoted_session is not None:
            if not _can_access_session(config, event.user_id, quoted_session, channel_key=channel_key):
                return
            rt.mark_event_claimed(event)
            required_perm = int(current_cfg.get("permission_level", 10))
            user = await get_user(event.user_id)
            if user.permission < required_perm:
                return
            imgs = await resolve_images(bot, event)
            if not text and not imgs:
                return
            rt.store.set_active_session(channel_key, quoted_session.session_id)
            await _dispatch_qq_turn(bot, event, config, quoted_session, text, imgs, channel_key)
            return

        # ------------------------------------------------------------------
        # 优先级 4：/codex chat 或 /claude chat 连续对话锁定态
        # ------------------------------------------------------------------
        attached_sid = rt.get_attached_session_id(channel_key)
        if attached_sid:
            rt.mark_event_claimed(event)
            if low in EXIT_ATTACH_WORDS:
                rt.detach_channel(channel_key)
                await bot.send(event, "已退出 CLI 连续对话模式，恢复日常聊天。")
                return
            required_perm = int(current_cfg.get("permission_level", 10))
            user = await get_user(event.user_id)
            if user.permission < required_perm:
                rt.detach_channel(channel_key)
                return
            session = rt.store.get_session(attached_sid)
            if not session:
                rt.detach_channel(channel_key)
                return
            imgs = await resolve_images(bot, event)
            if not text and not imgs:
                return
            await _dispatch_qq_turn(bot, event, config, session, text, imgs, channel_key)
            return

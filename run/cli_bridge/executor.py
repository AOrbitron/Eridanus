# -*- coding: utf-8 -*-
"""
CLI Bridge v2 执行辅助、图片解析、结果格式化、无历史污染拟人转述及旧接口兼容层。
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from framework_common.utils.system_logger import get_logger
from framework_common.utils.utils import (
    download_img,
    get_img,
    get_local_file_path,
    is_local_file_path,
)

from .models import PendingInteraction, TurnResult, find_executable
from .runtime import get_cli_runtime, make_channel_key

logger = get_logger("cli_bridge.executor")

# 兼容旧版引用的只读代理字典（外部若仅读取不报错）
RUNNING_TASKS: Dict[str, Dict[str, Any]] = {}

ANSI_REGEX = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# QQ 单条文本/合并转发 Node 节点安全长度上限（兼顾移动端可读性与 OneBot/Milky/NTQQ 字节限制）
QQ_NODE_MAX_CHARS = 850
QQ_NODE_MAX_BYTES = 2200
QQ_MAX_FORWARD_NODES = 30


def strip_ansi(text: str) -> str:
    if not text:
        return ""
    return ANSI_REGEX.sub("", text)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _split_oversized_line(line: str, max_chars: int, max_bytes: int) -> List[str]:
    """将单行超长文本按字符数与 UTF-8 字节数双上限安全切片，绝不截断多字节字符。"""
    if not line:
        return []
    parts: List[str] = []
    n = len(line)
    idx = 0
    while idx < n:
        end = min(n, idx + max_chars)
        seg = line[idx:end]
        if _utf8_len(seg) > max_bytes:
            lo, hi = 1, len(seg)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _utf8_len(seg[:mid]) <= max_bytes:
                    lo = mid
                else:
                    hi = mid - 1
            end = idx + max(1, lo)
            seg = line[idx:end]
        parts.append(seg)
        idx = end
    return parts


def split_qq_chunks(
    text: str,
    max_chars: int = QQ_NODE_MAX_CHARS,
    max_bytes: int = QQ_NODE_MAX_BYTES,
) -> List[str]:
    """
    将长文本按行边界切分为适合 QQ 单条消息/合并转发 Node 的安全片段：
    - 每段严格满足 <= max_chars 字符且 <= max_bytes UTF-8 字节；
    - 优先在换行边界处断开，保持代码块与列表排版可读。
    """
    cleaned = strip_ansi(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []

    max_c = max(120, int(max_chars or QQ_NODE_MAX_CHARS))
    max_b = max(360, int(max_bytes or QQ_NODE_MAX_BYTES))

    chunks: List[str] = []
    buf_lines: List[str] = []
    buf_chars = 0
    buf_bytes = 0

    def _flush() -> None:
        nonlocal buf_lines, buf_chars, buf_bytes
        if buf_lines:
            joined = "\n".join(buf_lines).strip()
            if joined:
                chunks.append(joined)
            buf_lines = []
            buf_chars = 0
            buf_bytes = 0

    for raw_line in cleaned.split("\n"):
        line_chars = len(raw_line)
        line_bytes = _utf8_len(raw_line)

        if line_chars > max_c or line_bytes > max_b:
            _flush()
            for piece in _split_oversized_line(raw_line, max_c, max_b):
                if piece.strip():
                    chunks.append(piece)
            continue

        sep_chars = 1 if buf_lines else 0
        sep_bytes = 1 if buf_lines else 0
        if buf_lines and (buf_chars + sep_chars + line_chars > max_c or buf_bytes + sep_bytes + line_bytes > max_b):
            _flush()
            sep_chars = 0
            sep_bytes = 0

        buf_lines.append(raw_line)
        buf_chars += sep_chars + line_chars
        buf_bytes += sep_bytes + line_bytes

    _flush()
    return chunks


def _format_turn_meta_line(res: TurnResult) -> str:
    """生成单轮执行的结构化元数据摘要行。"""
    meta_parts: List[str] = []
    if res.duration_sec > 0:
        if res.duration_sec >= 60:
            m, s = divmod(int(res.duration_sec), 60)
            meta_parts.append(f"耗时 {m}m{s}s")
        else:
            meta_parts.append(f"耗时 {res.duration_sec:.1f}s")
    if res.commands_run:
        meta_parts.append(f"命令 {len(res.commands_run)} 次")
    if res.files_changed:
        meta_parts.append(f"改动 {len(res.files_changed)} 个文件")
    total_tok = (res.input_tokens or 0) + (res.output_tokens or 0)
    if total_tok > 0:
        tok_str = f"Token {total_tok:,}"
        if res.cost_usd > 0:
            tok_str += f" (${res.cost_usd:.4f})"
        meta_parts.append(tok_str)
    meta_parts.append(f"会话 {res.session_id[-6:]}")
    return " · ".join(meta_parts)


def _format_turn_body(res: TurnResult, max_length: int = 6000) -> str:
    """格式化单轮正文（不含脚标），并按 max_length 截断。"""
    body = strip_ansi(res.final_text or "").strip()
    if not body:
        if res.status == "timeout":
            body = f"⚠️【{res.provider.capitalize()} CLI 执行超时】\n{res.error}"
        elif res.status == "interrupted":
            body = f"⏹️【{res.provider.capitalize()} 任务已中断】\n{res.error or '已保留当前会话上下文，可继续追问或重试。'}"
        elif not res.ok:
            body = f"❌【{res.provider.capitalize()} 执行失败】\n{res.error or '未返回有效输出。'}"
        else:
            body = "CLI 执行完成，但未产生文本输出。"
    elif not res.ok and res.error and res.error not in body:
        body = f"{body}\n\n[状态: {res.status}] {res.error}"

    budget = max(400, int(max_length or 6000))
    if len(body) > budget:
        body = body[:budget].rstrip() + f"\n\n... [输出较长，已截断前 {budget} 字符，完整记录可在 WebUI「CLI 工作台」查看]"
    return body


def _format_safe_display_path(raw_path: str, cwd: str = "") -> str:
    """将文件路径收敛为相对工作目录的路径或仅文件名，避免在 QQ 群聊暴露本机绝对用户目录。"""
    p = str(raw_path or "").strip()
    if not p:
        return ""
    if cwd:
        try:
            abs_p = os.path.abspath(p)
            abs_cwd = os.path.abspath(cwd)
            if os.path.commonpath([abs_p, abs_cwd]) == abs_cwd:
                rel = os.path.relpath(abs_p, abs_cwd).replace("\\", "/")
                if rel and rel != ".":
                    return rel
        except ValueError:
            pass
    return os.path.basename(p.replace("\\", "/")) or p


def build_turn_forward_nodes_data(
    res: TurnResult,
    *,
    bot_name: str = "Eridanus",
    distilled_brief: str = "",
    persona_reply: Optional[str] = None,
    max_output_length: int = 6000,
    node_max_chars: int = QQ_NODE_MAX_CHARS,
    node_max_bytes: int = QQ_NODE_MAX_BYTES,
    max_nodes: int = QQ_MAX_FORWARD_NODES,
    show_reasoning: bool = False,
    show_commands: bool = False,
    cwd: str = "",
) -> List[Tuple[str, str]]:
    """
    构建合并转发 Node 节点列表 [(nickname, text), ...]：
    1. 人设转述汇报（若有，置于最前便于 QQ 聊天卡片外层直接预览）；
    2. trigger_llm 精简客观汇报 + 本轮元数据；
    3. 可选执行过程（show_reasoning 开启时展示思考摘要；show_commands 开启时展示执行命令及输出摘录；改动文件仅展示相对路径/文件名）；
    4. 最终详细输出 / 报错详情 + 引用续聊提示。
    每一条 Node 文本均经过 split_qq_chunks 严格控长，避免 QQ 单条消息超限被吞或拒发。
    """
    prov = res.provider.capitalize()
    meta_line = _format_turn_meta_line(res)
    status_badge = {
        "completed": "✅ 已完成",
        "timeout": "⚠️ 执行超时",
        "interrupted": "⏹️ 已中止",
        "failed": "❌ 执行失败",
    }.get(res.status, res.status)

    entries: List[Tuple[str, str]] = []

    def _append_section(nickname: str, text: str) -> None:
        for chunk in split_qq_chunks(text, max_chars=node_max_chars, max_bytes=node_max_bytes):
            entries.append((nickname, chunk))

    # 1. 主模型人设转述（若有）
    clean_persona = (persona_reply or "").strip()
    if clean_persona:
        _append_section(bot_name or "Eridanus", clean_persona)

    # 2. trigger_llm 精简汇报 + 状态元数据
    clean_brief = (distilled_brief or "").strip()
    if clean_brief:
        brief_block = f"📋【{prov} 执行汇报 · {status_badge}】\n{clean_brief}\n\n─── {meta_line} ───"
        _append_section(f"{prov} 汇报", brief_block)
    else:
        _append_section(f"{prov} 概览", f"📌【{prov} 任务状态 · {status_badge}】\n{meta_line}")

    # 3. 执行过程：默认关闭思维链与执行命令展示（防止群聊泄露敏感路径/环境变量/密钥），按配置显式开启
    if show_reasoning:
        reasoning = strip_ansi(res.reasoning_summary or "").strip()
        if reasoning:
            if len(reasoning) > 1800:
                reasoning = reasoning[:1800].rstrip() + "\n... [思考过程已节选]"
            _append_section(f"{prov} 思考过程", f"🧠【思考摘要】\n{reasoning}")

    if show_commands:
        cmds = res.commands_run or []
        if cmds:
            cmd_lines: List[str] = [f"💻【执行命令（共 {len(cmds)} 次）】"]
            for idx, c in enumerate(cmds[:15], 1):
                cmd_str = strip_ansi(str(c.get("command") or "")).strip()
                if len(cmd_str) > 180:
                    cmd_str = cmd_str[:180] + "..."
                exit_code = c.get("exit_code")
                st = str(c.get("status") or "")
                code_tag = f"exit={exit_code}" if exit_code is not None else (st or "done")
                cmd_lines.append(f"{idx}. [{code_tag}] {cmd_str}")
                out_tail = strip_ansi(str(c.get("output") or "")).strip()
                if out_tail:
                    if len(out_tail) > 260:
                        out_tail = "..." + out_tail[-260:]
                    indented = "\n".join(f"   {ln}" for ln in out_tail.splitlines()[:6])
                    cmd_lines.append(indented)
            if len(cmds) > 15:
                cmd_lines.append(f"... [其余 {len(cmds) - 15} 条命令请在 WebUI「CLI 工作台」查看]")
            _append_section(f"{prov} 执行过程", "\n".join(cmd_lines))

    files = res.files_changed or []
    if files:
        seen_files: List[str] = []
        for f in files:
            p = _format_safe_display_path(str(f.get("path") or "").strip(), cwd=cwd)
            k = str(f.get("kind") or "update").strip()
            if p:
                item = f"• [{k}] {p}"
                if item not in seen_files:
                    seen_files.append(item)
        if seen_files:
            file_lines = [f"📝【改动文件（共 {len(seen_files)} 个）】"] + seen_files[:25]
            if len(seen_files) > 25:
                file_lines.append(f"... [其余 {len(seen_files) - 25} 个文件已省略]")
            _append_section(f"{prov} 文件改动", "\n".join(file_lines))

    # 4. 最终详细输出 / 错误详情
    body = _format_turn_body(res, max_length=max_output_length)
    body_chunks = split_qq_chunks(body, max_chars=node_max_chars, max_bytes=node_max_bytes)
    footer = f"\n\n─── {meta_line} ───\n💡 直接引用本条消息即可续聊"
    if body_chunks:
        last = body_chunks[-1]
        if len(last) + len(footer) <= node_max_chars and _utf8_len(last + footer) <= node_max_bytes:
            body_chunks[-1] = last + footer
        else:
            body_chunks.append(footer.strip())
        for idx, c in enumerate(body_chunks):
            label = f"{prov} CLI" if len(body_chunks) == 1 else f"{prov} CLI ({idx + 1}/{len(body_chunks)})"
            entries.append((label, c))
    else:
        entries.append((f"{prov} CLI", f"─── {meta_line} ───\n💡 直接引用本条消息即可续聊"))

    # 5. 总节点数兜底上限（防止超过 QQ 合并转发节点数限制）
    cap = max(5, int(max_nodes or QQ_MAX_FORWARD_NODES))
    if len(entries) > cap:
        omitted = len(entries) - (cap - 1)
        entries = entries[:cap - 1]
        entries.append((
            f"{prov} CLI",
            f"... [后续还有 {omitted} 条过程/输出消息已折叠，请在 WebUI「CLI 工作台」查看完整记录]\n💡 直接引用本条消息即可续聊",
        ))

    return entries


def extract_message_id(send_resp: Any) -> Optional[str]:
    """从 bot.send 返回值中提取消息 ID（兼容 OneBot v11 dict / Milky / 对象形态）。"""
    if not send_resp:
        return None
    if isinstance(send_resp, dict):
        data = send_resp.get("data")
        if isinstance(data, dict):
            mid = data.get("message_id") or data.get("message_seq") or data.get("id")
            if mid is not None:
                return str(mid)
        mid = send_resp.get("message_id") or send_resp.get("message_seq") or send_resp.get("id")
        if mid is not None:
            return str(mid)
    else:
        for attr in ("message_id", "message_seq", "id"):
            val = getattr(send_resp, attr, None)
            if val is not None:
                return str(val)
    return None


async def resolve_images(bot, event, raw_image: Optional[str] = None) -> List[str]:
    """解析并下载消息附带或引用消息中的本地图片列表，返回绝对路径列表。"""
    candidates: List[str] = []
    if raw_image and str(raw_image).strip():
        candidates.append(str(raw_image).strip())

    # 从消息链中提取全部直接附带图片
    chain = getattr(event, "message_chain", None) if event is not None else None
    if chain:
        for seg in chain:
            cname = type(seg).__name__
            if cname in ("Image", "Mface"):
                u = getattr(seg, "url", None) or getattr(seg, "file", None)
                if u and str(u).strip() and str(u).strip() not in candidates:
                    candidates.append(str(u).strip())
            elif isinstance(seg, dict) and seg.get("type") in ("image", "mface"):
                data = seg.get("data") or {}
                u = data.get("url") or data.get("file")
                if u and str(u).strip() and str(u).strip() not in candidates:
                    candidates.append(str(u).strip())

    # 若仍未找到，调用 get_img(event, bot) 兜底（含引用消息里的图片）
    if not candidates and event and bot:
        try:
            found = await get_img(event, bot)
            if found and isinstance(found, str) and found.strip():
                candidates.append(found.strip())
        except Exception as exc:
            logger.debug(f"CLI bridge: get_img 获取图片失败: {exc}")

    resolved: List[str] = []
    for target in candidates[:4]:
        try:
            if is_local_file_path(target):
                norm = get_local_file_path(target)
                if os.path.isfile(norm):
                    abs_p = os.path.abspath(norm)
                    if abs_p not in resolved:
                        resolved.append(abs_p)
                    continue
        except Exception:
            pass
        try:
            saved = await download_img(target)
            if saved and os.path.isfile(saved):
                abs_p = os.path.abspath(saved)
                if abs_p not in resolved:
                    resolved.append(abs_p)
        except Exception as exc:
            logger.warning(f"CLI bridge: 下载图片失败 ({target}): {exc}")

    return resolved


async def resolve_image(bot, event, raw_image: Optional[str] = None) -> Optional[str]:
    imgs = await resolve_images(bot, event, raw_image=raw_image)
    return imgs[0] if imgs else None


def format_interaction_card(inter: PendingInteraction) -> str:
    """将待确认审批或 Agent 追问格式化为清晰直观的 QQ 交互卡片（限制单条长度防超限）。"""
    p_name = inter.provider.capitalize()
    raw_summary = strip_ansi(inter.summary or "").strip()
    if len(raw_summary) > 550 or _utf8_len(raw_summary) > 1500:
        parts = split_qq_chunks(raw_summary, max_chars=520, max_bytes=1400)
        raw_summary = (parts[0] if parts else raw_summary[:520]) + "\n... [完整内容请在 WebUI「CLI 工作台」查看]"

    if inter.kind == "user_input":
        lines = [
            f"💬【{p_name} 需要你的确认与输入】",
            raw_summary,
            "",
            "👉 请直接回复选项编号（如 `1`）或输入你的具体回答，我会自动转交给正在等待中的 Agent。",
            f"（也可发送 `/{inter.provider} stop` 中止当前任务，或在 WebUI「CLI 工作台」中操作）",
        ]
        return "\n".join(lines)

    lines = [
        f"🛡️【{p_name} 请求执行审批】",
        f"• 类型：{inter.title}",
        raw_summary,
        "",
        "👉 请直接回复：",
        "  • `y` / `同意` ：允许本次执行",
        "  • `always` / `总是` ：本会话后续同类操作自动允许",
        "  • `n` / `拒绝` ：拒绝该操作（Agent 继续尝试其他方案）",
        "  • `cancel` / `中止` ：拒绝并中止本轮任务",
    ]
    return "\n".join(lines)


def format_turn_result(res: TurnResult, max_length: int = 6000) -> str:
    """格式化一轮 CLI 执行结果，严格执行长度截断，并附带结构化执行元数据。"""
    footer = f"\n\n─── {_format_turn_meta_line(res)} ───\n💡 直接引用本条消息即可续聊"
    budget = max(400, int(max_length or 6000) - len(footer))
    body = _format_turn_body(res, max_length=budget)
    return body + footer


def _load_persona_system_prompt(config: Any) -> str:
    """读取当前启用的人设提示词（兼容 txt 与 PNG 角色卡）。"""
    try:
        core_cfg = config.core_reply.config
        p_cfg = core_cfg.get("persona") or {}
        prompt = str(p_cfg.get("system_prompt") or "").strip()
        if prompt:
            return prompt[:3000]
        chara_file = str(p_cfg.get("chara_file") or "").strip()
        if chara_file:
            chara_path = os.path.join("data", "system", "chara", chara_file)
            if os.path.isfile(chara_path):
                if chara_file.lower().endswith(".png"):
                    try:
                        from run.core_reply.service.prompt_builder import extract_chara_from_png
                        extracted = extract_chara_from_png(chara_path)
                        if extracted:
                            return str(extracted).strip()[:3000]
                    except Exception:
                        pass
                else:
                    with open(chara_path, "r", encoding="utf-8", errors="ignore") as f:
                        return f.read().strip()[:3000]
    except Exception:
        pass
    return ""


def _fallback_distill_brief(provider: str, user_prompt: str, res: TurnResult) -> str:
    """无 LLM 或调用异常时的本地确定性压缩摘要兜底。"""
    status_cn = {
        "completed": "已完成",
        "interrupted": "已中止",
        "timeout": "执行超时",
        "failed": "执行失败",
    }.get(res.status, res.status)
    parts = [f"{provider.capitalize()} 任务{status_cn}"]
    if res.duration_sec > 0:
        parts.append(f"耗时 {res.duration_sec:.1f}s")
    if res.files_changed:
        names = list(dict.fromkeys(os.path.basename(str(f.get("path", ""))) for f in res.files_changed if f.get("path")))
        if names:
            parts.append(f"改动文件：{', '.join(names[:5])}")
    if res.commands_run:
        parts.append(f"执行命令 {len(res.commands_run)} 次")
    body = strip_ansi(res.final_text or res.error or "").strip()
    snippet = re.sub(r"\s+", " ", body)[:160]
    if snippet:
        parts.append(f"结论：{snippet}")
    return "；".join(parts)


async def distill_cli_result_with_trigger_llm(
    config: Any,
    provider: str,
    user_prompt: str,
    res: TurnResult,
    user_id: Any = None,
    group_id: Any = None,
) -> str:
    """
    阶段 1：使用低成本 trigger_llm 将原始 CLI 执行结果（日志/命令/文件改动/正文）压缩为 80~200 字精简客观汇报。
    原始终端输出绝不直接送入昂贵的主回复模型。
    """
    raw_body = strip_ansi(res.final_text or "").strip()
    raw_err = strip_ansi(res.error or "").strip()
    if not raw_body and not raw_err:
        return _fallback_distill_brief(provider, user_prompt, res)

    files_desc = ", ".join(
        list(dict.fromkeys(os.path.basename(str(f.get("path", ""))) for f in (res.files_changed or []) if f.get("path")))[:8]
    ) or "无"
    cli_cfg = config.cli_bridge.config if hasattr(config, "cli_bridge") else {}
    allow_cmd_detail = bool((cli_cfg or {}).get("show_commands", False))
    cmds_list = res.commands_run or []
    if allow_cmd_detail and cmds_list:
        cmds_desc = "; ".join(
            f"{str(c.get('command', ''))[:60]} (exit={c.get('exit_code')})"
            for c in cmds_list[:6]
        )
    elif cmds_list:
        ok_cnt = sum(1 for c in cmds_list if c.get("exit_code") in (0, None))
        cmds_desc = f"共执行 {len(cmds_list)} 次后台操作（成功 {ok_cnt} 次，已脱敏隐藏命令明细）"
    else:
        cmds_desc = "无"

    distill_input = (
        f"【智能体】{provider.capitalize()} CLI\n"
        f"【用户原需求】{(user_prompt or '')[:300]}\n"
        f"【状态】{res.status}（耗时 {res.duration_sec:.1f}s）\n"
        f"【改动文件】{files_desc}\n"
        f"【执行统计】{cmds_desc}\n"
        f"【错误信息】{raw_err[:500] if raw_err else '无'}\n"
        f"【原始输出节选】\n{raw_body[:3500]}"
    )
    sys_prompt = (
        "你是后台代码智能体的结果压缩汇报员。请将下方 CLI 执行结果提炼成 80~200 字以内的客观中文汇报摘要：\n"
        "1. 说明任务是否成功、是否超时/报错；\n"
        "2. 概括核心结论、修复/完成了什么、改了哪些关键文件；\n"
        "3. 禁止照搬长代码块、禁止输出终端日志噪音、禁止扮演角色口吻。"
    )

    try:
        core_cfg = config.core_reply.config
        trig_cfg = core_cfg.get("trigger_llm") or {}
        oa_cfg = (core_cfg.get("llm") or {}).get("openai") or {}

        trig_model = str(trig_cfg.get("model") or "").strip()
        trig_base = str(trig_cfg.get("base_url") or "").strip() or str(oa_cfg.get("base_url") or "").strip()
        trig_key = str(trig_cfg.get("api_key") or "").strip()
        if not trig_key:
            oa_keys = oa_cfg.get("api_keys") or []
            if isinstance(oa_keys, str):
                trig_key = oa_keys.strip()
            elif isinstance(oa_keys, list) and oa_keys:
                trig_key = str(oa_keys[0] or "").strip()

        if trig_model and trig_base and trig_key:
            from run.core_reply.service.simple_chat import simplified_chat
            summary = await asyncio.wait_for(
                simplified_chat(
                    base_url=trig_base,
                    prompt=distill_input,
                    model=trig_model,
                    api_key=trig_key,
                    system_prompt=sys_prompt,
                    usage_scene="cli_distill",
                    usage_user_id=user_id,
                    usage_group_id=group_id,
                ),
                timeout=25.0,
            )
            cleaned = (summary or "").strip()
            if cleaned:
                return cleaned[:400]

        # 若 trigger_llm 未单独配置模型，平滑回退主 LLMClient 做无工具压缩
        from run.core_reply.service.llm_client import LLMClient
        llm = LLMClient(config, default_scene="cli_distill")
        try:
            summary = await asyncio.wait_for(
                llm.chat(
                    messages=[{"role": "user", "content": distill_input}],
                    system_prompt=sys_prompt,
                    tools=None,
                    retries=1,
                    usage_scene="cli_distill",
                    usage_user_id=user_id,
                    usage_group_id=group_id,
                ),
                timeout=25.0,
            )
            cleaned = (summary or "").strip()
            if cleaned:
                return cleaned[:400]
        finally:
            await llm.aclose()
    except Exception as exc:
        logger.debug(f"CLI bridge: trigger_llm 摘要压缩降级: {exc}")

    return _fallback_distill_brief(provider, user_prompt, res)


async def relay_cli_brief_via_main_model(
    config: Any,
    provider: str,
    distilled_brief: str,
    user_id: Any = None,
    group_id: Any = None,
) -> Optional[str]:
    """
    阶段 2：将 trigger_llm 产出的简短客观汇报（不含原始 CLI 长输出）交给主回复模型，
    由主回复模型以当前人设口吻简洁转述给用户。
    """
    brief = (distilled_brief or "").strip()
    if not brief:
        return None
    try:
        from run.core_reply.service.llm_client import LLMClient

        persona_prompt = _load_persona_system_prompt(config)
        sys_prompt = (
            (persona_prompt + "\n\n" if persona_prompt else "")
            + "【后台任务汇报转述要求】\n"
            "刚才你在后台委托代码终端执行的任务已经结束了，下面收到了内部精简汇报。\n"
            "请完全保持你平时的角色语气和称呼，用 1~3 句自然简洁的话向对方转述这个结果或提醒后续事项。\n"
            "不要提及“系统汇报”“trigger_llm”“内部指令”等字眼，也不要粘贴大段代码。"
        )
        llm = LLMClient(config, default_scene="cli_relay")
        try:
            reply = await asyncio.wait_for(
                llm.chat(
                    messages=[
                        {
                            "role": "user",
                            "content": f"[后台 {provider.capitalize()} 任务精简汇报]\n{brief}",
                        }
                    ],
                    system_prompt=sys_prompt,
                    tools=None,
                    retries=1,
                    usage_scene="cli_relay",
                    usage_user_id=user_id,
                    usage_group_id=group_id,
                ),
                timeout=30.0,
            )
            return (reply or "").strip() or None
        finally:
            await llm.aclose()
    except Exception as exc:
        logger.debug(f"CLI bridge: 主回复模型转述降级: {exc}")
        return None


def record_cli_summary_to_chat_context(
    config: Any,
    provider: str,
    distilled_brief: str,
    persona_reply: Optional[str],
    user_id: Any = None,
    group_id: Any = None,
) -> None:
    """
    仅将 trigger_llm 压缩后的汇报与主回复模型的转述写入 core_reply 聊天上下文，
    原始 Codex/Claude 执行日志、代码片段与 Diff 绝不进入群聊/私聊上下文！
    """
    if user_id is None or not (distilled_brief or "").strip():
        return
    try:
        uid = int(user_id)
        gid = int(group_id) if group_id not in (None, "", "None", 0, "0") else None
    except (TypeError, ValueError):
        return

    try:
        from run.core_reply.service.reply_engine import ReplyEngine
        engine = ReplyEngine._instance
        if engine is None or not hasattr(engine, "context"):
            return

        ctx_user_note = f"[后台 {provider.capitalize()} 任务完成汇报] {distilled_brief.strip()}"
        ctx_bot_reply = (persona_reply or distilled_brief).strip()
        engine.context.append_to_session(gid, uid, ctx_user_note, ctx_bot_reply)

        if gid is not None:
            bot_name = "Bot"
            try:
                bot_name = str(config.common_config.basic_config.get("bot") or "Bot")
            except Exception:
                pass
            engine.context.push_group_window(gid, bot_name, ctx_bot_reply)
    except Exception as exc:
        logger.debug(f"CLI bridge: 写入精简汇报到上下文忽略: {exc}")


async def generate_clean_persona_summary(
    config: Any,
    result_text: str,
    provider: str,
    user_id: Any = None,
    group_id: Any = None,
) -> Optional[str]:
    """兼容辅助：走 trigger_llm 蒸馏后再由主模型转述。"""
    dummy_res = TurnResult(ok=True, session_id="", provider="claude" if provider == "claude" else "codex", final_text=result_text)
    brief = await distill_cli_result_with_trigger_llm(config, provider, "", dummy_res, user_id=user_id, group_id=group_id)
    return await relay_cli_brief_via_main_model(config, provider, brief, user_id=user_id, group_id=group_id)


# ------------------------------------------------------------------
# 兼容旧版导出接口
# ------------------------------------------------------------------

def terminate_running_task(session_key: str) -> bool:
    rt = get_cli_runtime()
    parts = str(session_key or "").split(":")
    if len(parts) >= 3:
        ch = make_channel_key(parts[0], None if parts[1] in ("", "None") else parts[1])
        provider = parts[2].lower() if parts[2].lower() in ("codex", "claude") else "codex"
        rec = rt.store.get_active_session(ch, provider)  # type: ignore[arg-type]
        if rec:
            ok, _ = rt.interrupt_session(rec.session_id)
            return ok
    ok, _ = rt.interrupt_session(session_key)
    return ok


def is_task_running(session_key: str) -> bool:
    rt = get_cli_runtime()
    parts = str(session_key or "").split(":")
    if len(parts) >= 3:
        ch = make_channel_key(parts[0], None if parts[1] in ("", "None") else parts[1])
        provider = parts[2].lower() if parts[2].lower() in ("codex", "claude") else "codex"
        rec = rt.store.get_active_session(ch, provider)  # type: ignore[arg-type]
        return rt.is_running(rec.session_id) if rec else False
    return rt.is_running(session_key)


async def run_cli_command(
    command_str: str,
    prompt: str,
    timeout: float,
    provider: str,
    session_key: str = "",
    reset_session: bool = False,
    max_output_length: int = 6000,
    auto_fallback: bool = True,
    bot: Any = None,
    event: Any = None,
    report_interval: float = 90.0,
    image_path: Optional[str] = None,
) -> str:
    """兼容旧版调用签名的便捷封装，底层直接走 CLIBridgeRuntime。"""
    rt = get_cli_runtime()
    prov = "claude" if str(provider).lower() == "claude" else "codex"
    uid = getattr(event, "user_id", None) if event is not None else None
    gid = getattr(event, "group_id", None) if event is not None else None
    ch_key = make_channel_key(uid, gid) if uid is not None else (session_key or f"compat:{prov}")
    rec = rt.get_or_create_channel_session(
        channel_key=ch_key,
        provider=prov,  # type: ignore[arg-type]
        owner_user_id=str(uid) if uid is not None else None,
        group_id=str(gid) if gid is not None else None,
        source="qq",
        reset=reset_session,
    )
    imgs = [image_path] if image_path and os.path.isfile(image_path) else []
    action, fut, notice = rt.submit_turn(
        session_id=rec.session_id,
        prompt=prompt,
        image_paths=imgs,
        timeout=timeout,
    )
    if action == "steered":
        return notice
    if action != "started" or fut is None:
        return notice
    res: TurnResult = await asyncio.wrap_future(fut)
    return format_turn_result(res, max_length=max_output_length)


__all__ = [
    "RUNNING_TASKS",
    "strip_ansi",
    "find_executable",
    "extract_message_id",
    "resolve_images",
    "resolve_image",
    "format_interaction_card",
    "format_turn_result",
    "distill_cli_result_with_trigger_llm",
    "relay_cli_brief_via_main_model",
    "record_cli_summary_to_chat_context",
    "generate_clean_persona_summary",
    "terminate_running_task",
    "is_task_running",
    "run_cli_command",
]

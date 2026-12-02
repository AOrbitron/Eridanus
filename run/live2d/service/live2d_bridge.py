"""
Bridge between core_reply / plugins and the Live2D renderer over WebUI /api/ws.
Tracks active model expressions/motions so the main bot can invoke any valid
Live2D action or expression in response to specific conversation scenarios.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

from framework_common.framework_util.live2d_webchat_state import get_state
from framework_common.utils.system_logger import get_logger

logger = get_logger("Live2DBridge")

_LOCK = threading.Lock()
_BROADCAST_FN: Optional[Callable[[str], None]] = None


def register_ws_broadcaster(fn: Callable[[str], None]) -> None:
    """Register server_new WebSocket broadcast callback."""
    global _BROADCAST_FN
    with _LOCK:
        _BROADCAST_FN = fn


def get_active_live2d_catalog() -> Dict[str, Any]:
    """Return active model name, expressions list, and motion groups list."""
    st = get_state()
    rt = st.get("runtime") or {}
    return {
        "model": rt.get("current_model") or "",
        "expressions": list(rt.get("expr_names") or []),
        "motions": list(rt.get("motion_names") or []),
    }


def build_live2d_prompt_hint() -> str:
    """Return a concise prompt snippet describing live2d_action capabilities when active."""
    cat = get_active_live2d_catalog()
    if not cat["expressions"] and not cat["motions"]:
        return ""
    exprs = ", ".join(cat["expressions"]) if cat["expressions"] else "无"
    motions = ", ".join(cat["motions"]) if cat["motions"] else "无"
    return (
        f"\n\n【Live2D 桌面形象动作控制】\n"
        f"你当前拥有可实时驱动的桌面 Live2D 形象（{cat['model'] or '默认模型'}）。\n"
        f"- 可用动作组(motion)：{motions}\n"
        f"- 可用表情(expression)：{exprs}\n"
        f"当对话场景适合做出肢体反应、撒娇、打招呼、安慰或表情变化时，可调用工具 `trigger_live2d_action` 配合你的回复做动作/换表情。"
    )


def dispatch_live2d_control(motion: str = "", expression: str = "", reset_expression: bool = False) -> Dict[str, Any]:
    """Broadcast a live2d_control command frame to connected Live2D renderers."""
    cat = get_active_live2d_catalog()
    chosen_motion = (motion or "").strip()
    chosen_expr = (expression or "").strip()

    if chosen_motion and cat["motions"] and chosen_motion not in cat["motions"]:
        return {
            "ok": False,
            "error": f"动作 '{chosen_motion}' 不在当前模型可用列表 {cat['motions']} 中",
        }
    if chosen_expr and cat["expressions"] and chosen_expr not in cat["expressions"]:
        return {
            "ok": False,
            "error": f"表情 '{chosen_expr}' 不在当前模型可用列表 {cat['expressions']} 中",
        }

    payload = json.dumps(
        {
            "action": "live2d_control",
            "params": {
                "motion": chosen_motion,
                "expression": chosen_expr,
                "reset_expression": bool(reset_expression),
            },
        },
        ensure_ascii=False,
    )

    with _LOCK:
        fn = _BROADCAST_FN
    if fn is None:
        return {"ok": False, "error": "WebUI /api/ws 广播器未就绪"}

    try:
        fn(payload)
        return {"ok": True, "motion": chosen_motion, "expression": chosen_expr}
    except Exception as e:
        logger.warning(f"[Live2DBridge] 广播动作控制失败: {e}")
        return {"ok": False, "error": str(e)}


async def trigger_live2d_action(
    motion: str = "",
    expression: str = "",
    reset_expression: bool = False,
) -> Optional[str]:
    """Tool entrypoint for core_reply LLM to drive the live Live2D model."""
    res = dispatch_live2d_control(
        motion=motion,
        expression=expression,
        reset_expression=reset_expression,
    )
    # 成功执行时返回 None：若本轮已有正文输出，llm_client 会直接结束工具循环，
    # 避免把 {"ok": true} 回传给模型触发第二轮重复生成相同回复；仅在无正文时续聊。
    if res.get("ok"):
        return None
    return json.dumps(res, ensure_ascii=False)

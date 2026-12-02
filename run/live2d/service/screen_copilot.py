"""
Desktop Screen Copilot helper for Eridanus Live2D.
Captures active foreground window metadata and a downscaled JPEG screenshot
so core_reply can "see" what the user is doing while keeping its persona.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import io
from ctypes import wintypes
from typing import Any, Dict, Optional

import psutil
from PIL import ImageGrab

from framework_common.utils.system_logger import get_logger

logger = get_logger("Live2DCopilot")


def get_active_window_info() -> Dict[str, Any]:
    """Return foreground window title, process name, and PID on Windows."""
    info: Dict[str, Any] = {"title": "", "process": "", "pid": 0}
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return info
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            info["title"] = buf.value.strip()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        info["pid"] = int(pid.value)
        if pid.value:
            try:
                info["process"] = psutil.Process(pid.value).name()
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"[ScreenCopilot] 读取前台窗口失败: {e}")
    return info


def capture_screen_context(max_width: int = 1280, quality: int = 70, include_image: bool = True) -> Dict[str, Any]:
    """
    Capture active window info and an optional downscaled primary-screen JPEG.
    Returns {window_title, process_name, image_data_url, image_hash, width, height}.
    """
    win = get_active_window_info()
    result: Dict[str, Any] = {
        "window_title": win.get("title", ""),
        "process_name": win.get("process", ""),
        "image_data_url": None,
        "image_hash": "",
        "width": 0,
        "height": 0,
    }
    if not include_image:
        return result

    try:
        img = ImageGrab.grab(all_screens=False)
        img = img.convert("RGB")
        w, h = img.size
        if max_width and w > max_width:
            ratio = max_width / float(w)
            img = img.resize((max_width, max(1, int(h * ratio))))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        raw = buf.getvalue()
        b64 = base64.b64encode(raw).decode("ascii")
        result["image_data_url"] = f"data:image/jpeg;base64,{b64}"
        result["image_hash"] = hashlib.md5(raw).hexdigest()[:12]
        result["width"], result["height"] = img.size
    except Exception as e:
        logger.warning(f"[ScreenCopilot] 截屏失败（将仅提供窗口标题上下文）: {e}")
    return result


def build_copilot_system_prefix(screen_ctx: Optional[Dict[str, Any]] = None, proactive: bool = False) -> str:
    """Build a lightweight persona-preserving desktop copilot prompt prefix."""
    win_title = (screen_ctx or {}).get("window_title") or "未知窗口"
    proc = (screen_ctx or {}).get("process_name") or "未知进程"
    if proactive:
        mode_note = (
            "你正悄悄看着主人电脑屏幕。请先判断画面是否值得搭话：\n"
            "1) 如果只是普通切窗口、空白/静态桌面、常规无异常操作或不需要打扰，**请严格只输出 `[SILENT]`**（不要附带任何其它字，也不要解释）；\n"
            "2) 只有当你看到明显报错/卡壳、有趣的内容、新打开的游戏/网页/作品或很适合自然插一句时，才在完全保持你原有角色卡性格、口吻、称呼和关系设定的前提下简短说 1~2 句。"
        )
    else:
        mode_note = (
            "你正坐在主人电脑桌面上陪伴对方并能直接看到对方当前屏幕画面，请在完全保持你原有角色卡性格、口吻、称呼和关系设定的前提下，"
            "自然结合屏幕里的画面/报错/操作来回应或协助主人（不要用机械AI客服口吻自称助手）。"
        )
    return (
        f"【桌面副驾驶视觉感知】\n"
        f"- 当前活动窗口：[{proc}] {win_title}\n"
        f"- 交互要求：{mode_note}"
    )

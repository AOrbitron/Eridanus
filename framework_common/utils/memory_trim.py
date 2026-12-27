# -*- coding: utf-8 -*-
"""
轻量级进程内存回收工具：
- 裁剪已加载核心单例的过期内存缓存与 SQLite 页缓存（PRAGMA shrink_memory）
- 执行 Python 垃圾回收（gc.collect）
- 在 Linux glibc 环境下调用 malloc_trim(0)，将已释放但滞留在 arena 中的堆内存归还给操作系统
"""

import ctypes
import gc
import sys
from typing import Any, Dict, Optional

_libc_checked = False
_libc_handle = None


def _malloc_trim() -> bool:
    """在 Linux glibc 环境下尝试调用 malloc_trim(0) 归还空闲堆内存；其他平台安全跳过。"""
    global _libc_checked, _libc_handle
    if not sys.platform.startswith("linux"):
        return False
    if not _libc_checked:
        _libc_checked = True
        try:
            _libc_handle = ctypes.CDLL("libc.so.6")
        except Exception:
            _libc_handle = None
    if _libc_handle is None:
        return False
    try:
        fn = getattr(_libc_handle, "malloc_trim", None)
        if fn is None:
            return False
        fn.argtypes = [ctypes.c_size_t]
        fn.restype = ctypes.c_int
        return bool(fn(0))
    except Exception:
        return False


def trim_process_memory(bot: Any = None, logger: Any = None) -> Dict[str, Any]:
    """
    安全执行一轮进程级内存瘦身，不会触发未加载模块的额外导入。
    """
    trimmed_targets = []

    # 1. 适配器级缓存与 SQLite 瘦身（如 MilkyAdapter）
    if bot is not None and hasattr(bot, "trim_memory"):
        try:
            bot.trim_memory()
            trimmed_targets.append("bot")
        except Exception:
            pass

    # 2. CoreReply ReplyEngine（含名称缓存、ContextManager、MemorySlotManager、RAGMemory）
    re_mod = sys.modules.get("run.core_reply.service.reply_engine")
    engine = getattr(getattr(re_mod, "ReplyEngine", None), "_instance", None) if re_mod else None
    if engine is not None and hasattr(engine, "trim_memory"):
        try:
            engine.trim_memory()
            trimmed_targets.append("reply_engine")
        except Exception:
            pass
    else:
        rag = getattr(sys, "_mai_rag_memory_singleton", None)
        if rag is not None and hasattr(rag, "trim_memory"):
            try:
                rag.trim_memory()
                trimmed_targets.append("rag_memory")
            except Exception:
                pass

    # 3. 群消息管理器缓存瘦身（清理陈旧多模态预处理缓存）
    grp_mod = sys.modules.get("framework_common.database_util.Group")
    grp_mgr = getattr(grp_mod, "_manager", None) if grp_mod else None
    if grp_mgr is not None and hasattr(grp_mgr, "trim_memory"):
        try:
            grp_mgr.trim_memory()
            trimmed_targets.append("group_manager")
        except Exception:
            pass

    # 4. 垃圾回收 + 归还 glibc 空闲堆页给 OS
    collected = gc.collect()
    malloc_trimmed = _malloc_trim()

    rss_mb: Optional[float] = None
    try:
        import psutil
        rss_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 2)
    except Exception:
        pass

    result = {
        "targets": trimmed_targets,
        "gc_collected": collected,
        "malloc_trimmed": malloc_trimmed,
        "rss_mb": rss_mb,
    }
    if logger is not None:
        logger.debug(
            f"[MemoryTrim] targets={trimmed_targets} gc_collected={collected} "
            f"malloc_trim={malloc_trimmed} rss={rss_mb}MB"
        )
    return result

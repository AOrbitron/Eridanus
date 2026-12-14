from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

BILIBILI_MUSIC_TOOLS: frozenset[str] = frozenset(
    {"find_music", "deliver_music", "search_music"}
)
NETEASE_MUSIC_TOOLS: frozenset[str] = frozenset({"call_pick_music"})


def get_listen_music_config(config: Any) -> dict[str, Any]:
    """安全提取 streaming_media.config.listen_music 配置字典。"""
    if config is None:
        return {}
    try:
        sm = config.get("streaming_media") if isinstance(config, Mapping) else getattr(config, "streaming_media", None)
        if sm is None:
            if isinstance(config, Mapping) and "listen_music" in config:
                raw = config.get("listen_music")
                return dict(raw) if isinstance(raw, Mapping) else {}
            return {}
        sm_cfg = sm.get("config") if isinstance(sm, Mapping) else getattr(sm, "config", None)
        if not isinstance(sm_cfg, Mapping):
            return {}
        raw = sm_cfg.get("listen_music")
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def listen_music_enabled(config: Any) -> bool:
    """判断 Bilibili 点歌插件开关是否开启。"""
    return bool(get_listen_music_config(config).get("enable", False))


def excluded_music_tools(config: Any) -> frozenset[str]:
    """返回当前配置下应被互斥隐藏的工具名集合。"""
    return NETEASE_MUSIC_TOOLS if listen_music_enabled(config) else BILIBILI_MUSIC_TOOLS


def filter_music_tools(tools: Any, config: Any) -> Any:
    """按互斥规则过滤工具字典；config 为 None 时保持原样。"""
    if tools is None or config is None or not isinstance(tools, Mapping):
        return tools
    blocked = excluded_music_tools(config)
    return {name: value for name, value in tools.items() if name not in blocked}


def filter_music_declarations(declarations: Sequence[dict[str, Any]], config: Any) -> list[dict[str, Any]]:
    """按互斥规则过滤函数声明列表；config 为 None 时返回浅拷贝。"""
    if config is None:
        return list(declarations)
    blocked = excluded_music_tools(config)
    return [
        decl
        for decl in declarations
        if not (isinstance(decl, Mapping) and decl.get("name") in blocked)
    ]

# -*- coding: utf-8 -*-
"""
ai_generated_art 统一配置读取助手（兼容新旧 config.yaml 结构）

新结构（顶层独立区块）：
- `llm_config`: 统一的 AI 提示词优化开关 (`enable`) 与模型配置（作用于 comfyui / sd / gptimage2 / nano_banana）
- `sd`: Stable Diffusion WebUI (A1111 / Forge) 专属配置（原位于 `ai绘画` 下）
- `comfyui`: ComfyUI 专属配置
- `gptimage2`: OpenAI Images API / GPTImage2 专属配置
- `nano_banana_config`: Google Nano Banana 专属配置（含 `nano_banana_key`，原位于 `ai绘画` 下）
- `ai绘画`: 通用绘图开关、权限等级、NSFW 策略、NovelAI / 内置绘画与共享默认参数

向后兼容：
- 老配置文件若仍将 SD 或 Nano Banana 字段放在 `ai绘画` 下，或仍在各引擎下使用旧优化开关
  (`comfyui.主模型控制生图` / `ai绘画.sd提示词优化` / `gptimage2.prompt_optimize`)，均会自动无缝回退读取。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

from framework_common.framework_util.yamlLoader import YAMLManager

SD_CONFIG_KEYS: Tuple[str, ...] = (
    "sdUrl",
    "apikey",
    "sd审核和反推api",
    "反推和审核使用模型",
    "sd默认启动模型",
    "sd图片是否保存到生图端",
    "sd画图默认分辨率",
    "sd分辨率映射最小边长",
    "sd分辨率映射最大边长",
    "sd最大分辨率",
    "sd队列长度限制",
    "sd超时时间",
)

NANO_BANANA_SUBKEYS: Tuple[str, ...] = (
    "nano_banana_key",
    "model",
    "base_url",
    "原生gemini接口",
    "quest_url",
    "nano_banana不限制次数所需权限",
    "nano_banana默认权限用户可用次数",
    "temperature",
    "bot_oc",
    "character_anchor",
    "extra_prompt",
)


def _is_non_empty_value(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, tuple, set)):
        return any(_is_non_empty_value(item) for item in val)
    if isinstance(val, dict):
        return len(val) > 0
    return True


def get_ai_art_root_config(config: Any = None) -> Dict[str, Any]:
    """安全获取 ai_generated_art 的根配置字典。"""
    if config is None:
        try:
            config = YAMLManager.get_instance()
        except Exception:
            return {}
    if hasattr(config, "ai_generated_art") and hasattr(config.ai_generated_art, "config"):
        raw = config.ai_generated_art.config
        return raw if isinstance(raw, dict) else {}
    if isinstance(config, dict):
        return config
    return {}


def get_ai_draw_config(config: Any = None) -> Dict[str, Any]:
    """获取通用 `ai绘画` 配置区块。"""
    root = get_ai_art_root_config(config)
    val = root.get("ai绘画")
    return val if isinstance(val, dict) else {}


def get_sd_config(config: Any = None) -> Dict[str, Any]:
    """
    获取 Stable Diffusion 配置字典（优先顶层 `sd`，自动回退兼容旧版 `ai绘画` 中的 SD 字段）。
    当顶层 `sd` 中字段为占位空值（如 `sdUrl: ['']` 或 `apikey: ''`）且旧版 `ai绘画` 中有真实值时，
    自动回退使用非空旧值，防止升级过渡期失效。
    """
    root = get_ai_art_root_config(config)
    new_sd = root.get("sd") if isinstance(root.get("sd"), dict) else {}
    legacy_ai = root.get("ai绘画") if isinstance(root.get("ai绘画"), dict) else {}

    merged: Dict[str, Any] = {}
    for key in SD_CONFIG_KEYS:
        has_new = key in new_sd
        has_old = key in legacy_ai
        if has_new and has_old:
            new_val = new_sd[key]
            old_val = legacy_ai[key]
            if isinstance(new_val, bool):
                merged[key] = new_val
            elif _is_non_empty_value(new_val):
                merged[key] = new_val
            elif _is_non_empty_value(old_val):
                merged[key] = old_val
            else:
                merged[key] = new_val
        elif has_new:
            merged[key] = new_sd[key]
        elif has_old:
            merged[key] = legacy_ai[key]

    # 透传用户在顶层 sd 中额外自定义的键
    for k, v in new_sd.items():
        if k not in merged:
            merged[k] = v

    return merged


def get_sd_urls(config: Any = None) -> List[str]:
    """提取所有非空 SD WebUI 地址列表。"""
    sd_cfg = get_sd_config(config)
    raw = sd_cfg.get("sdUrl")
    if isinstance(raw, list):
        return [str(u).strip() for u in raw if u is not None and str(u).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def get_sd_apikey(config: Any = None) -> str:
    """获取并清洗 SD API Key。"""
    sd_cfg = get_sd_config(config)
    raw = str(sd_cfg.get("apikey") or "").strip().strip('"\'“”‘’`')
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip().strip('"\'“”‘’`')
    return raw


def get_sd_audit_api(config: Any = None) -> str:
    """获取 SD 审核和反推 API 地址。"""
    sd_cfg = get_sd_config(config)
    return str(sd_cfg.get("sd审核和反推api") or "").strip()


def get_sd_tag_model(config: Any = None) -> str:
    """获取反推和审核使用的模型名。"""
    sd_cfg = get_sd_config(config)
    val = str(sd_cfg.get("反推和审核使用模型") or "").strip()
    return val or "wd14-vit-v2-git"


def get_sd_default_ckpt(config: Any = None) -> Optional[str]:
    """获取 SD 默认启动模型。"""
    sd_cfg = get_sd_config(config)
    val = sd_cfg.get("sd默认启动模型")
    return str(val).strip() if val else None


def set_sd_default_ckpt(config: Any, model: str) -> None:
    """更新 SD 默认启动模型（优先写入顶层 `sd`，若仍为旧结构则写入 `ai绘画`）。"""
    root = get_ai_art_root_config(config)
    if isinstance(root.get("sd"), dict):
        root["sd"]["sd默认启动模型"] = model
        # 若旧位残留该键则同步更新，避免读取歧义
        if isinstance(root.get("ai绘画"), dict) and "sd默认启动模型" in root["ai绘画"]:
            root["ai绘画"]["sd默认启动模型"] = model
    elif isinstance(root.get("ai绘画"), dict):
        root["ai绘画"]["sd默认启动模型"] = model
    else:
        root["sd"] = {"sd默认启动模型": model}


def get_sd_save_images(config: Any = None) -> bool:
    sd_cfg = get_sd_config(config)
    return bool(sd_cfg.get("sd图片是否保存到生图端", False))


def get_sd_default_resolution(config: Any = None, fallback: Tuple[int, int] = (1152, 1536)) -> Tuple[int, int]:
    """解析 SD 默认分辨率 (width, height)。"""
    sd_cfg = get_sd_config(config)
    raw = str(sd_cfg.get("sd画图默认分辨率") or "").strip()
    if raw:
        sep = next((s for s in (",", "x", "X", "*") if s in raw), None)
        if sep:
            try:
                w_s, h_s = raw.split(sep, 1)
                w, h = int(w_s.strip()), int(h_s.strip())
                if w > 0 and h > 0:
                    return w, h
            except Exception:
                pass
    return fallback


def get_sd_resolution_bounds(config: Any = None) -> Tuple[int, int]:
    """获取 SD 比例映射最小/最大边长限制。"""
    sd_cfg = get_sd_config(config)
    try:
        min_dim = int(sd_cfg.get("sd分辨率映射最小边长", 1100))
    except Exception:
        min_dim = 1100
    try:
        max_dim = int(sd_cfg.get("sd分辨率映射最大边长", 1600))
    except Exception:
        max_dim = 1600
    return min_dim, max_dim


def get_sd_max_area(config: Any = None, fallback: int = 1600 * 1600) -> int:
    """获取 SD 最大像素面积限制 (`sd最大分辨率`)。"""
    sd_cfg = get_sd_config(config)
    raw = sd_cfg.get("sd最大分辨率")
    if raw is not None:
        try:
            s = str(raw).strip()
            sep = next((c for c in (",", "*", "x", "X") if c in s), None)
            if sep:
                w_s, h_s = s.split(sep, 1)
                area = int(w_s.strip()) * int(h_s.strip())
                if area > 0:
                    return area
            else:
                area = int(s)
                if area > 0:
                    return area
        except Exception:
            pass
    return fallback


def get_sd_queue_limit(config: Any = None, fallback: int = 6) -> int:
    sd_cfg = get_sd_config(config)
    try:
        val = sd_cfg.get("sd队列长度限制")
        if val is not None:
            return int(val)
    except Exception:
        pass
    return fallback


def get_sd_timeout_value(config: Any = None, fallback: float = 600.0) -> float:
    sd_cfg = get_sd_config(config)
    try:
        val = sd_cfg.get("sd超时时间")
        if val is not None:
            return float(val)
    except Exception:
        pass
    return fallback


def get_nano_banana_config(config: Any = None) -> Dict[str, Any]:
    """
    获取 Nano Banana 配置字典（优先顶层 `nano_banana_config`，自动兼容旧版 `ai绘画.nano_banana_config`）。
    """
    root = get_ai_art_root_config(config)
    new_nb = root.get("nano_banana_config") if isinstance(root.get("nano_banana_config"), dict) else {}
    legacy_ai = root.get("ai绘画") if isinstance(root.get("ai绘画"), dict) else {}
    legacy_nb = legacy_ai.get("nano_banana_config") if isinstance(legacy_ai.get("nano_banana_config"), dict) else {}

    merged: Dict[str, Any] = {}
    all_keys = list(dict.fromkeys(list(legacy_nb.keys()) + list(new_nb.keys())))
    for k in all_keys:
        has_new = k in new_nb
        has_old = k in legacy_nb
        if has_new and has_old:
            new_val, old_val = new_nb[k], legacy_nb[k]
            if isinstance(new_val, bool):
                merged[k] = new_val
            elif _is_non_empty_value(new_val):
                merged[k] = new_val
            elif _is_non_empty_value(old_val):
                merged[k] = old_val
            else:
                merged[k] = new_val
        elif has_new:
            merged[k] = new_nb[k]
        elif has_old:
            merged[k] = legacy_nb[k]

    # 统一附带解析后的 nano_banana_key
    keys = get_nano_banana_keys(config)
    if keys:
        merged["nano_banana_key"] = keys
    elif "nano_banana_key" not in merged:
        merged["nano_banana_key"] = []

    return merged


def get_nano_banana_keys(config: Any = None) -> List[str]:
    """获取 Nano Banana API Key 列表（兼容顶层 `nano_banana_config.nano_banana_key`、顶层 `nano_banana_key` 与旧版 `ai绘画.nano_banana_key`）。"""
    root = get_ai_art_root_config(config)
    new_nb = root.get("nano_banana_config") if isinstance(root.get("nano_banana_config"), dict) else {}
    legacy_ai = root.get("ai绘画") if isinstance(root.get("ai绘画"), dict) else {}
    legacy_nb = legacy_ai.get("nano_banana_config") if isinstance(legacy_ai.get("nano_banana_config"), dict) else {}

    candidates = (
        new_nb.get("nano_banana_key"),
        new_nb.get("api_keys"),
        root.get("nano_banana_key"),
        legacy_ai.get("nano_banana_key"),
        legacy_nb.get("nano_banana_key"),
    )
    for raw in candidates:
        if isinstance(raw, list):
            cleaned = [str(k).strip() for k in raw if k is not None and str(k).strip()]
            if cleaned:
                return cleaned
        elif isinstance(raw, str) and raw.strip():
            return [raw.strip()]
    return []


def is_prompt_optimize_enabled(config: Any = None, backend: Optional[str] = None) -> bool:
    """
    统一读取 AI 提示词优化总开关：
    1. 优先读取顶层 `llm_config.enable`（单一权威开关，作用于全部绘图引擎）；
    2. 仅当配置文件中尚未出现 `llm_config.enable` 时，按 backend 平滑回退到旧版分引擎开关
       (`comfyui.主模型控制生图` / `ai绘画.sd提示词优化` / `gptimage2.prompt_optimize`)。
    """
    root = get_ai_art_root_config(config)
    llm_cfg = root.get("llm_config") if isinstance(root.get("llm_config"), dict) else {}
    if "enable" in llm_cfg and llm_cfg["enable"] is not None:
        return bool(llm_cfg["enable"])

    # 兼容尚未迁移的旧配置
    b = str(backend or root.get("文生图function_calling后端") or "").strip().lower()
    if b == "comfyui":
        comfy_cfg = root.get("comfyui") if isinstance(root.get("comfyui"), dict) else {}
        if "主模型控制生图" in comfy_cfg:
            return bool(comfy_cfg["主模型控制生图"])
        return False
    if b == "sd":
        sd_cfg = root.get("sd") if isinstance(root.get("sd"), dict) else {}
        ai_cfg = root.get("ai绘画") if isinstance(root.get("ai绘画"), dict) else {}
        if "sd提示词优化" in sd_cfg:
            return bool(sd_cfg["sd提示词优化"])
        if "sd提示词优化" in ai_cfg:
            return bool(ai_cfg["sd提示词优化"])
        return False
    if b in ("gptimage2", "gpt_official", "openai", "dalle"):
        gpt_cfg = root.get("gptimage2") if isinstance(root.get("gptimage2"), dict) else {}
        if "prompt_optimize" in gpt_cfg:
            return bool(gpt_cfg["prompt_optimize"])
        return True
    return False


def remap_legacy_ai_art_config_dict(previous: Dict[str, Any]) -> Dict[str, Any]:
    """
    将旧版 `ai_generated_art/config.yaml` 字典中的已迁移字段无损映射到新结构副本，
    用于 `tool.py` 合并与启动迁移，避免用户升级时丢失 `sd` / `nano_banana_config` / `llm_config.enable`。
    不修改调用方原始 dict。
    """
    if not isinstance(previous, dict):
        return previous

    remapped = deepcopy(previous)
    legacy_ai = remapped.get("ai绘画")
    if not isinstance(legacy_ai, dict):
        legacy_ai = {}

    # 1. 迁移 ai绘画 -> 顶层 sd
    sd_block = remapped.get("sd")
    if not isinstance(sd_block, dict):
        sd_block = {}
    sd_touched = False
    for key in SD_CONFIG_KEYS:
        if key in legacy_ai:
            old_val = legacy_ai[key]
            if key not in sd_block or (not isinstance(sd_block[key], bool) and not _is_non_empty_value(sd_block[key]) and _is_non_empty_value(old_val)):
                sd_block[key] = deepcopy(old_val)
                sd_touched = True
    if sd_touched or "sd" in remapped:
        remapped["sd"] = sd_block

    # 2. 迁移 ai绘画.nano_banana_config / ai绘画.nano_banana_key -> 顶层 nano_banana_config
    nb_block = remapped.get("nano_banana_config")
    if not isinstance(nb_block, dict):
        nb_block = {}
    nb_touched = False
    legacy_nb = legacy_ai.get("nano_banana_config")
    if isinstance(legacy_nb, dict):
        for k, v in legacy_nb.items():
            if k not in nb_block or (not isinstance(nb_block[k], bool) and not _is_non_empty_value(nb_block[k]) and _is_non_empty_value(v)):
                nb_block[k] = deepcopy(v)
                nb_touched = True
    legacy_nb_keys = legacy_ai.get("nano_banana_key")
    if legacy_nb_keys is not None:
        if "nano_banana_key" not in nb_block or (not _is_non_empty_value(nb_block.get("nano_banana_key")) and _is_non_empty_value(legacy_nb_keys)):
            nb_block["nano_banana_key"] = deepcopy(legacy_nb_keys)
            nb_touched = True
    if nb_touched or "nano_banana_config" in remapped:
        remapped["nano_banana_config"] = nb_block

    # 3. 迁移旧分引擎提示词优化开关 -> 顶层 llm_config.enable
    llm_block = remapped.get("llm_config")
    if not isinstance(llm_block, dict):
        llm_block = {}
    if "enable" not in llm_block or llm_block.get("enable") is None:
        active_backend = str(remapped.get("文生图function_calling后端") or "").strip().lower()
        comfy_block = remapped.get("comfyui") if isinstance(remapped.get("comfyui"), dict) else {}
        gpt_block = remapped.get("gptimage2") if isinstance(remapped.get("gptimage2"), dict) else {}
        migrated_enable: Optional[bool] = None
        if active_backend == "comfyui" and "主模型控制生图" in comfy_block:
            migrated_enable = bool(comfy_block["主模型控制生图"])
        elif active_backend == "sd" and "sd提示词优化" in legacy_ai:
            migrated_enable = bool(legacy_ai["sd提示词优化"])
        elif active_backend in ("gptimage2", "gpt_official", "openai", "dalle") and "prompt_optimize" in gpt_block:
            migrated_enable = bool(gpt_block["prompt_optimize"])
        elif comfy_block.get("主模型控制生图") is True or legacy_ai.get("sd提示词优化") is True:
            migrated_enable = True
        if migrated_enable is not None:
            llm_block["enable"] = migrated_enable
            remapped["llm_config"] = llm_block

    return remapped

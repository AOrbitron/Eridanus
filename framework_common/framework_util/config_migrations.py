"""One-time plugin configuration migrations, run before YAMLManager loads files.

Keep update-script imports out of this module: tool.py has interactive side effects.
"""

from copy import deepcopy
from pathlib import Path
import os
import re
import tempfile

from ruamel.yaml import YAML


CORE_REPLY_MIGRATION_FLAG = "legacy_mai_reply_migrated"
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _value_kind(value):
    # ruamel adds scalar subclasses for quoting/formatting. Compare YAML types,
    # while keeping bool distinct from int (Python's bool subclasses int).
    for kind in (dict, list, bool, str, int, float):
        if isinstance(value, kind):
            return kind
    return type(value)


def merge_config_values(template, previous):
    """Merge user values into the new schema while guarding against silent drops.

    - Matching YAML types keep the user's previous value (mappings recurse).
    - Empty dicts (`{}`) in template preserve dynamic user-keyed entries.
    - `None` placeholders in template accept non-None user values.
    - `int` <-> `float` (excluding `bool`) are treated as compatible numbers.
    - Placeholder strings (`""`, `"default"`) accept unquoted numeric YAML values
      (e.g. `redis_port: 6379`, numeric `api_user`), and numeric-string IDs
      (`"1840094972"`) convert cleanly into `int` template fields.
    - Removed keys and genuinely incompatible types (e.g. dict vs str, bool vs int)
      continue to use the new template defaults.
    """
    for key, value in previous.items():
        if key not in template:
            continue
        tpl_val = template[key]
        tpl_kind = _value_kind(tpl_val)
        prev_kind = _value_kind(value)

        if tpl_val is None and value is not None:
            template[key] = deepcopy(value)
            continue

        if tpl_kind is prev_kind:
            if isinstance(tpl_val, dict):
                if len(tpl_val) == 0 and len(value) > 0:
                    template[key] = deepcopy(value)
                else:
                    merge_config_values(tpl_val, value)
            else:
                template[key] = deepcopy(value)
            continue

        # Numeric equivalence: int <-> float (never conflate bool with numbers)
        if tpl_kind in (int, float) and prev_kind in (int, float):
            template[key] = deepcopy(value)
            continue

        # Template uses placeholder string ("", "default") while user wrote unquoted number
        if tpl_kind is str and prev_kind in (int, float):
            if str(tpl_val).strip().lower() in ("", "default"):
                template[key] = deepcopy(value)
            continue

        # Template uses int (e.g. QQ/group/port) while user wrote quoted numeric string
        if tpl_kind is int and prev_kind is str and _INT_STR_RE.match(str(value).strip()):
            template[key] = int(str(value).strip())
            continue

    return template


def _load_mapping(path):
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.allow_duplicate_keys = True
    with path.open(encoding="utf-8") as stream:
        data = yaml.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a YAML mapping: {path}")
    return data


def _atomic_save(path, data):
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yaml.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _legacy_source(run_dir, filename):
    # Exact layout produced by tool.clean_and_backup_file; do not scan arbitrary
    # temp files, whose age and ownership cannot be established.
    candidates = (
        run_dir.parent / "temp" / "yaml_backup" / f"run__mai_reply__{filename}",
        run_dir / "mai_reply" / filename,
    )
    return next((path for path in candidates if path.is_file()), None)


def _migrate_core_reply(run_dir, logger):
    target = run_dir / "core_reply" / "config.yaml"
    if not target.is_file():
        return
    config = _load_mapping(target)
    # Missing is deliberately not false: only the shipped opt-in marker triggers
    # the migration, and a completed migration never reads legacy files again.
    if config.get(CORE_REPLY_MIGRATION_FLAG) is not False:
        return

    pending = []
    sources = []
    for filename in ("config.yaml", "rag.yaml", "proactive.yaml"):
        destination = target.parent / filename
        source = _legacy_source(run_dir, filename)
        if source is None or not destination.is_file():
            continue
        current = config if filename == "config.yaml" else _load_mapping(destination)
        merge_config_values(current, _load_mapping(source))
        sources.append(str(source))
        if filename != "config.yaml":
            pending.append((destination, current))

    # Parse and merge everything before writing. Save the completion marker last;
    # interrupted/failed writes can safely retry the idempotent merge next time.
    for destination, current in pending:
        _atomic_save(destination, current)
    config[CORE_REPLY_MIGRATION_FLAG] = True
    _atomic_save(target, config)
    if sources:
        logger.warning(
            "mai_reply -> core_reply: 已合并旧用户配置，建议重启一次。迁移已完成，"
            "以后不再读取旧备份；源文件保持不变。来源: " + ", ".join(sources)
        )


def _is_non_empty(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(_is_non_empty(item) for item in value)
    if isinstance(value, dict):
        return len(value) > 0
    return True


_AI_ART_SD_KEYS = (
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


def remap_legacy_ai_art_previous(previous):
    """将旧版 ai_generated_art/config.yaml 结构无损映射到新顶层 sd / nano_banana_config / llm_config.enable。"""
    if not isinstance(previous, dict):
        return previous
    remapped = deepcopy(previous)
    legacy_ai = remapped.get("ai绘画")
    if not isinstance(legacy_ai, dict):
        legacy_ai = {}

    sd_block = remapped.get("sd")
    if not isinstance(sd_block, dict):
        sd_block = {}
    sd_touched = False
    for key in _AI_ART_SD_KEYS:
        if key in legacy_ai:
            old_val = legacy_ai[key]
            if key not in sd_block or (not isinstance(sd_block[key], bool) and not _is_non_empty(sd_block[key]) and _is_non_empty(old_val)):
                sd_block[key] = deepcopy(old_val)
                sd_touched = True
    if sd_touched or "sd" in remapped:
        remapped["sd"] = sd_block

    nb_block = remapped.get("nano_banana_config")
    if not isinstance(nb_block, dict):
        nb_block = {}
    nb_touched = False
    legacy_nb = legacy_ai.get("nano_banana_config")
    if isinstance(legacy_nb, dict):
        for k, v in legacy_nb.items():
            if k not in nb_block or (not isinstance(nb_block[k], bool) and not _is_non_empty(nb_block[k]) and _is_non_empty(v)):
                nb_block[k] = deepcopy(v)
                nb_touched = True
    if "nano_banana_key" in legacy_ai:
        old_keys = legacy_ai["nano_banana_key"]
        if "nano_banana_key" not in nb_block or (not _is_non_empty(nb_block.get("nano_banana_key")) and _is_non_empty(old_keys)):
            nb_block["nano_banana_key"] = deepcopy(old_keys)
            nb_touched = True
    if nb_touched or "nano_banana_config" in remapped:
        remapped["nano_banana_config"] = nb_block

    llm_block = remapped.get("llm_config")
    if not isinstance(llm_block, dict):
        llm_block = {}
    if "enable" not in llm_block or llm_block.get("enable") is None:
        active_backend = str(remapped.get("文生图function_calling后端") or "").strip().lower()
        comfy_block = remapped.get("comfyui") if isinstance(remapped.get("comfyui"), dict) else {}
        gpt_block = remapped.get("gptimage2") if isinstance(remapped.get("gptimage2"), dict) else {}
        migrated_enable = None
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


def _migrate_ai_generated_art(run_dir, logger):
    """将旧版 ai_generated_art/config.yaml 中的 sd / nano_banana_config 与分引擎提示词优化开关平滑迁移至顶层。"""
    target = run_dir / "ai_generated_art" / "config.yaml"
    if not target.is_file():
        return
    config = _load_mapping(target)
    legacy_ai = config.get("ai绘画")
    if not isinstance(legacy_ai, dict):
        legacy_ai = {}
    comfy_block = config.get("comfyui") if isinstance(config.get("comfyui"), dict) else {}
    gpt_block = config.get("gptimage2") if isinstance(config.get("gptimage2"), dict) else {}
    llm_block = config.get("llm_config") if isinstance(config.get("llm_config"), dict) else {}

    has_legacy_sd = any(k in legacy_ai for k in _AI_ART_SD_KEYS)
    has_legacy_nb = ("nano_banana_config" in legacy_ai) or ("nano_banana_key" in legacy_ai)
    has_legacy_opt = (
        "主模型控制生图" in comfy_block
        or "sd提示词优化" in legacy_ai
        or "prompt_optimize" in gpt_block
        or "enable" not in llm_block
    )
    if not (has_legacy_sd or has_legacy_nb or has_legacy_opt):
        return

    changed = False

    # 1. 迁移 SD 字段到顶层 sd
    if has_legacy_sd:
        if not isinstance(config.get("sd"), dict):
            config["sd"] = {}
        sd_block = config["sd"]
        for k in _AI_ART_SD_KEYS:
            if k in legacy_ai:
                old_val = legacy_ai.pop(k)
                if k not in sd_block or (not isinstance(sd_block[k], bool) and not _is_non_empty(sd_block[k]) and _is_non_empty(old_val)):
                    sd_block[k] = deepcopy(old_val)
                changed = True

    # 2. 迁移 Nano Banana 字段到顶层 nano_banana_config
    if has_legacy_nb:
        if not isinstance(config.get("nano_banana_config"), dict):
            config["nano_banana_config"] = {}
        nb_block = config["nano_banana_config"]
        legacy_nb = legacy_ai.pop("nano_banana_config", None)
        if isinstance(legacy_nb, dict):
            for k, v in legacy_nb.items():
                if k not in nb_block or (not isinstance(nb_block[k], bool) and not _is_non_empty(nb_block[k]) and _is_non_empty(v)):
                    nb_block[k] = deepcopy(v)
            changed = True
        if "nano_banana_key" in legacy_ai:
            old_keys = legacy_ai.pop("nano_banana_key")
            if "nano_banana_key" not in nb_block or (not _is_non_empty(nb_block.get("nano_banana_key")) and _is_non_empty(old_keys)):
                nb_block["nano_banana_key"] = deepcopy(old_keys)
            changed = True

    # 3. 统一提示词优化开关到顶层 llm_config.enable
    if has_legacy_opt:
        if not isinstance(config.get("llm_config"), dict):
            config["llm_config"] = {}
        llm_block = config["llm_config"]
        active_backend = str(config.get("文生图function_calling后端") or "").strip().lower()
        old_comfy_opt = comfy_block.pop("主模型控制生图", None) if isinstance(comfy_block, dict) else None
        old_sd_opt = legacy_ai.pop("sd提示词优化", None) if isinstance(legacy_ai, dict) else None
        old_gpt_opt = gpt_block.pop("prompt_optimize", None) if isinstance(gpt_block, dict) else None

        if "enable" not in llm_block or llm_block.get("enable") is None:
            if active_backend == "comfyui" and old_comfy_opt is not None:
                llm_block["enable"] = bool(old_comfy_opt)
            elif active_backend == "sd" and old_sd_opt is not None:
                llm_block["enable"] = bool(old_sd_opt)
            elif active_backend in ("gptimage2", "gpt_official", "openai", "dalle") and old_gpt_opt is not None:
                llm_block["enable"] = bool(old_gpt_opt)
            elif old_comfy_opt is True or old_sd_opt is True:
                llm_block["enable"] = True
            else:
                llm_block["enable"] = False
            changed = True
        elif old_comfy_opt is not None or old_sd_opt is not None or old_gpt_opt is not None:
            changed = True

    if changed:
        _atomic_save(target, config)
        logger.info(
            "ai_generated_art/config.yaml: 已平滑迁移 sd、nano_banana_config 及统一 llm_config.enable 开关至顶层结构。"
        )


def migrate_plugin_configs(run_dir, logger):
    """Migration registry; failures retain the marker for the next startup."""
    run_dir = Path(run_dir).resolve()
    for migration in (_migrate_core_reply, _migrate_ai_generated_art):
        try:
            migration(run_dir, logger)
        except Exception as exc:
            logger.warning(
                f"配置迁移失败，将在下次启动重试: {exc}"
            )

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


def migrate_plugin_configs(run_dir, logger):
    """Migration registry; failures retain the marker for the next startup."""
    run_dir = Path(run_dir).resolve()
    for migration in (_migrate_core_reply,):
        try:
            migration(run_dir, logger)
        except Exception as exc:
            logger.warning(
                f"配置迁移失败，将在下次启动重试: {exc}"
            )

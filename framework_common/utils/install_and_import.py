# -*- coding: utf-8 -*-
"""
Eridanus 依赖管理组件
提供按需安装、导入前版本检查与自动更新能力：
- install_and_import(package_name, import_name=None, ...): 缺失时安装并导入，可通过 auto_update=True 启用导入前自动检查更新
- update_and_import(package_name, import_name=None, ...): 导入前先检查远端最新版本（或最小版本要求），有新版本则自动更新后再导入
- check_and_update(package_name, ...): 仅执行版本检查与自动更新（不导入模块，适合 from xxx import ... 场景前调用）
"""
from __future__ import annotations

import html as html_lib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlparse

from developTools.utils.logger import get_logger

try:
    from packaging.specifiers import SpecifierSet as _SpecifierSet
    from packaging.version import InvalidVersion as _InvalidVersion
    from packaging.version import Version as _PackagingVersion
except Exception:
    try:
        from pip._vendor.packaging.specifiers import SpecifierSet as _SpecifierSet
        from pip._vendor.packaging.version import InvalidVersion as _InvalidVersion
        from pip._vendor.packaging.version import Version as _PackagingVersion
    except Exception:
        _SpecifierSet = None
        _InvalidVersion = ValueError
        _PackagingVersion = None

logger = get_logger()

DEFAULT_PYPI_SOURCE = "https://mirrors.aliyun.com/pypi/simple/"
OFFICIAL_PYPI_JSON_TEMPLATE = "https://pypi.org/pypi/{package}/json"
DEFAULT_CHECK_INTERVAL_HOURS = 6.0
DEFAULT_CHECK_TIMEOUT = 6.0

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_CACHE_FILE = os.path.join(_REPO_ROOT, "data", "system", "dep_update_cache.json")
_REQUIREMENTS_YAML = os.path.join(_REPO_ROOT, "data", "system", "requirements.yaml")
_CURRENT_PYTHON_VER = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

_DEP_LOCK = threading.RLock()
_SESSION_CHECKED: set[str] = set()


def _normalize_dist_name(package_spec: str) -> str:
    """将包名（可含 extras 或版本约束，如 'yt-dlp[default]>=2026.1'）规范化为 PEP 503 名称"""
    base = re.split(r"[\s\[<>=!~;]", str(package_spec).strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", base).lower()


def _extract_dist_name(package_spec: str) -> str:
    """提取不含 extras 与版本约束的原始分发包名"""
    return re.split(r"[\s\[<>=!~;]", str(package_spec).strip(), maxsplit=1)[0]


def _parse_version(version_str: str):
    """解析版本号，优先使用 PEP 440 packaging.version.Version，缺失时退化为数字元组"""
    if not version_str:
        return None
    text = str(version_str).strip()
    if _PackagingVersion is not None:
        try:
            return _PackagingVersion(text)
        except _InvalidVersion:
            return None
    parts = []
    for seg in re.split(r"[.\-_]", text):
        if seg.isdigit():
            parts.append((0, int(seg), ""))
        else:
            parts.append((1, 0, seg.lower()))
    return tuple(parts)


def _is_prerelease(parsed_ver) -> bool:
    if parsed_ver is None:
        return False
    if _PackagingVersion is not None and isinstance(parsed_ver, _PackagingVersion):
        return bool(parsed_ver.is_prerelease or parsed_ver.is_devrelease)
    return any(isinstance(p, tuple) and p[0] == 1 for p in parsed_ver)


def _is_python_compatible(requires_python: str | None) -> bool:
    """检查包版本的 requires-python 约束是否兼容当前 Python 解释器"""
    if not requires_python or _SpecifierSet is None:
        return True
    try:
        spec = _SpecifierSet(html_lib.unescape(str(requires_python).strip()))
        return spec.contains(_CURRENT_PYTHON_VER, prereleases=True)
    except Exception:
        return True


def _read_basic_config_dict() -> dict | None:
    """尽量无副作用地获取 basic_config 字典（支持早于 YAMLManager 初始化前调用）"""
    try:
        from framework_common.framework_util.yamlLoader import YAMLManager
        if YAMLManager._instance is not None and hasattr(YAMLManager._instance, "common_config"):
            basic_cfg = getattr(YAMLManager._instance.common_config, "basic_config", None)
            if isinstance(basic_cfg, dict):
                return basic_cfg
    except Exception:
        pass
    return None


def _find_basic_config_path() -> str | None:
    candidate_paths = [
        os.path.join(os.getcwd(), "run", "common_config", "basic_config.yaml"),
        os.path.join(_REPO_ROOT, "run", "common_config", "basic_config.yaml"),
    ]
    for cfg_path in candidate_paths:
        if os.path.exists(cfg_path):
            return cfg_path
    return None


def get_pypi_source() -> str:
    """获取 basic_config.yaml 中配置的 PyPI 源，默认阿里源"""
    basic_cfg = _read_basic_config_dict()
    if isinstance(basic_cfg, dict):
        src = basic_cfg.get("pypi_source") or basic_cfg.get("pip_source")
        if src:
            return str(src).strip()

    cfg_path = _find_basic_config_path()
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                file_content = f.read()
            match = re.search(
                r'^\s*(?:pypi_source|pip_source)\s*:\s*["\']?([^"\'\r\n#]+)',
                file_content,
                re.MULTILINE,
            )
            if match:
                src = match.group(1).strip()
                if src:
                    return src
        except Exception:
            pass

    return DEFAULT_PYPI_SOURCE


def _get_configured_proxy() -> str | None:
    """获取 basic_config.yaml 中配置的代理（仅在直连失败时作为回退）"""
    basic_cfg = _read_basic_config_dict()
    if isinstance(basic_cfg, dict):
        proxy_cfg = basic_cfg.get("proxy")
        if isinstance(proxy_cfg, dict):
            p = proxy_cfg.get("http_proxy") or proxy_cfg.get("socks_proxy")
            if p:
                return str(p).strip()
        elif isinstance(proxy_cfg, str) and proxy_cfg.strip():
            return proxy_cfg.strip()

    cfg_path = _find_basic_config_path()
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                file_content = f.read()
            match = re.search(
                r'^\s*http_proxy\s*:\s*["\']?([^"\'\r\n#]+)',
                file_content,
                re.MULTILINE,
            )
            if match:
                val = match.group(1).strip()
                if val:
                    return val
        except Exception:
            pass
    return None


def get_dependency_manager_config() -> dict:
    """读取 basic_config.yaml 中的 dependency_manager 配置"""
    defaults = {
        "auto_update": True,
        "check_interval_hours": DEFAULT_CHECK_INTERVAL_HOURS,
        "check_timeout": DEFAULT_CHECK_TIMEOUT,
    }
    basic_cfg = _read_basic_config_dict()
    if isinstance(basic_cfg, dict) and isinstance(basic_cfg.get("dependency_manager"), dict):
        dm_cfg = basic_cfg["dependency_manager"]
        if "auto_update" in dm_cfg:
            defaults["auto_update"] = bool(dm_cfg["auto_update"])
        if "check_interval_hours" in dm_cfg:
            try:
                defaults["check_interval_hours"] = max(0.0, float(dm_cfg["check_interval_hours"]))
            except (TypeError, ValueError):
                pass
        if "check_timeout" in dm_cfg:
            try:
                defaults["check_timeout"] = max(1.0, float(dm_cfg["check_timeout"]))
            except (TypeError, ValueError):
                pass
        return defaults

    cfg_path = _find_basic_config_path()
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            block_match = re.search(
                r"^dependency_manager\s*:\s*(?:#[^\n]*)?\n((?:[ \t]+[^\n]*\n?)*)",
                content,
                re.MULTILINE,
            )
            if block_match:
                block = block_match.group(1)
                m_auto = re.search(r"^\s+auto_update\s*:\s*(true|false)", block, re.MULTILINE | re.IGNORECASE)
                if m_auto:
                    defaults["auto_update"] = m_auto.group(1).lower() == "true"
                m_int = re.search(r"^\s+check_interval_hours\s*:\s*([0-9.]+)", block, re.MULTILINE)
                if m_int:
                    defaults["check_interval_hours"] = max(0.0, float(m_int.group(1)))
                m_to = re.search(r"^\s+check_timeout\s*:\s*([0-9.]+)", block, re.MULTILINE)
                if m_to:
                    defaults["check_timeout"] = max(1.0, float(m_to.group(1)))
        except Exception:
            pass
    return defaults


def _get_restricted_packages() -> set[str]:
    """读取 data/system/requirements.yaml 中 restrict 字段锁定的包名集合"""
    restricted = set()
    req_candidates = [
        os.path.join(os.getcwd(), "data", "system", "requirements.yaml"),
        _REQUIREMENTS_YAML,
    ]
    req_path = next((p for p in req_candidates if os.path.exists(p)), None)
    if not req_path:
        return restricted
    try:
        with open(req_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        block_match = re.search(
            r"^restrict\s*:\s*(?:#[^\n]*)?\n((?:[ \t]*-[^\n]*\n?)*)",
            content,
            re.MULTILINE,
        )
        if block_match:
            for line in block_match.group(1).splitlines():
                m = re.match(r'^\s*-\s*["\']?([^"\'\r\n#]+)', line)
                if m:
                    restricted.add(_normalize_dist_name(m.group(1)))
    except Exception:
        pass
    return restricted


def _load_update_cache() -> dict:
    try:
        if os.path.exists(_CACHE_FILE):
            with open(_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_update_cache(cache: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        tmp_path = _CACHE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, _CACHE_FILE)
    except Exception:
        pass


def get_installed_version(package_name: str) -> str | None:
    """获取当前环境已安装的包版本（不导入模块本身）"""
    dist_name = _extract_dist_name(package_name)
    norm_name = _normalize_dist_name(package_name)
    for candidate in (dist_name, norm_name, norm_name.replace("-", "_")):
        try:
            return importlib.metadata.version(candidate)
        except importlib.metadata.PackageNotFoundError:
            continue
        except Exception:
            continue
    return None


class _SimpleIndexHTMLParser(HTMLParser):
    """解析 PEP 503 Simple API HTML 中的分发链接"""

    def __init__(self):
        super().__init__()
        self.files = []
        self._in_a = False
        self._current_attrs = {}
        self._current_text = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            self._in_a = True
            self._current_attrs = {k.lower(): v for k, v in attrs}
            self._current_text = []

    def handle_data(self, data):
        if self._in_a:
            self._current_text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._in_a:
            filename = "".join(self._current_text).strip()
            if filename:
                self.files.append(
                    {
                        "filename": filename,
                        "yanked": "data-yanked" in self._current_attrs,
                        "requires-python": self._current_attrs.get("data-requires-python"),
                    }
                )
            self._in_a = False
            self._current_attrs = {}
            self._current_text = []


def _extract_version_from_filename(filename: str, normalized_name: str) -> str | None:
    """从 wheel 或 sdist 文件名中提取版本号"""
    name = filename.strip()
    if name.endswith(".whl"):
        parts = name[:-4].split("-")
        if len(parts) >= 5 and _normalize_dist_name(parts[0]) == normalized_name:
            return parts[1]
        return None

    for suffix in (".tar.gz", ".zip", ".tar.bz2", ".tgz", ".tar.xz"):
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            # 匹配规范化包名（支持 -, _, . 变体）+ "-" + 版本号
            pattern = r"^" + r"[-_.]+".join(re.escape(seg) for seg in normalized_name.split("-")) + r"-(.+)$"
            m = re.match(pattern, stem, re.IGNORECASE)
            if m:
                return m.group(1)
            return None
    return None


def _http_get(url: str, headers: dict, timeout: float, proxy: str | None = None) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers=headers)
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
        with opener.open(req, timeout=timeout) as resp:
            return resp.read(), resp.headers.get("Content-Type", "")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def _http_get_with_proxy_fallback(url: str, headers: dict, timeout: float) -> tuple[bytes, str]:
    try:
        return _http_get(url, headers=headers, timeout=timeout, proxy=None)
    except Exception as direct_err:
        proxy = _get_configured_proxy()
        if proxy:
            return _http_get(url, headers=headers, timeout=timeout, proxy=proxy)
        raise direct_err


def _pick_latest_version_from_files(files: list[dict], normalized_name: str, allow_prerelease: bool) -> str | None:
    best_parsed = None
    best_raw = None
    for item in files:
        if item.get("yanked"):
            continue
        if not _is_python_compatible(item.get("requires-python")):
            continue
        ver_str = _extract_version_from_filename(item.get("filename", ""), normalized_name)
        if not ver_str:
            continue
        parsed = _parse_version(ver_str)
        if parsed is None:
            continue
        if not allow_prerelease and _is_prerelease(parsed):
            continue
        if best_parsed is None or parsed > best_parsed:
            best_parsed = parsed
            best_raw = str(parsed) if _PackagingVersion is not None else ver_str
    return best_raw


def get_latest_version(
    package_name: str,
    pypi_source: str | None = None,
    timeout: float | None = None,
    allow_prerelease: bool = False,
) -> str | None:
    """
    查询 PyPI / 镜像源上指定包的最新稳定版本号。
    优先查询配置的 pypi_source 的 PEP 691 / PEP 503 Simple 接口；失败时回退官方 PyPI JSON API。
    """
    dm_cfg = get_dependency_manager_config()
    eff_timeout = float(timeout if timeout is not None else dm_cfg["check_timeout"])
    source = (pypi_source or get_pypi_source() or DEFAULT_PYPI_SOURCE).rstrip("/")
    norm_name = _normalize_dist_name(package_name)

    # 1. 查询配置的 PyPI Simple Index（兼容阿里/清华/官方源）
    simple_url = f"{source}/{norm_name}/"
    headers = {
        "Accept": "application/vnd.pypi.simple.v1+json, text/html;q=0.9, */*;q=0.8",
        "User-Agent": "Eridanus-DepManager/1.0",
    }
    try:
        body, content_type = _http_get_with_proxy_fallback(simple_url, headers=headers, timeout=eff_timeout)
        if "json" in content_type.lower():
            data = json.loads(body.decode("utf-8", errors="ignore"))
            files = data.get("files", [])
            latest = _pick_latest_version_from_files(files, norm_name, allow_prerelease)
            if latest:
                return latest
        else:
            parser = _SimpleIndexHTMLParser()
            parser.feed(body.decode("utf-8", errors="ignore"))
            latest = _pick_latest_version_from_files(parser.files, norm_name, allow_prerelease)
            if latest:
                return latest
    except Exception as e:
        logger.debug(f"从镜像源查询 {norm_name} 最新版本失败 ({simple_url}): {e}")

    # 2. 若镜像源未返回有效结果，回退查询官方 PyPI JSON API
    if "pypi.org" not in source.lower():
        json_url = OFFICIAL_PYPI_JSON_TEMPLATE.format(package=norm_name)
        try:
            body, _ = _http_get_with_proxy_fallback(
                json_url,
                headers={"Accept": "application/json", "User-Agent": "Eridanus-DepManager/1.0"},
                timeout=eff_timeout,
            )
            data = json.loads(body.decode("utf-8", errors="ignore"))
            info_ver = (data.get("info") or {}).get("version")
            if info_ver:
                parsed = _parse_version(info_ver)
                if parsed is not None and (allow_prerelease or not _is_prerelease(parsed)):
                    return str(parsed) if _PackagingVersion is not None else info_ver
        except Exception as e:
            logger.debug(f"从官方 PyPI JSON API 查询 {norm_name} 最新版本失败: {e}")

    return None


def _run_pip_install(packages: list[str], upgrade: bool = False) -> bool:
    """通过子进程执行 pip install（避免污染主进程状态），失败时自动尝试配置代理"""
    if not packages:
        return True

    source = get_pypi_source()
    cmd = [sys.executable, "-m", "pip", "install"]
    if upgrade:
        cmd.append("--upgrade")
    if source:
        cmd.extend(["-i", source])
        parsed_host = urlparse(source).hostname
        if parsed_host:
            cmd.extend(["--trusted-host", parsed_host])
    cmd.extend(packages)

    def _exec(run_cmd: list[str]) -> bool:
        result = subprocess.run(run_cmd, check=False)
        return result.returncode == 0

    try:
        if _exec(cmd):
            importlib.invalidate_caches()
            return True
        proxy = _get_configured_proxy()
        if proxy and not any(os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
            logger.info(f"直连 pip 安装失败，尝试通过配置代理 {proxy} 重试...")
            if _exec(cmd + ["--proxy", proxy]):
                importlib.invalidate_caches()
                return True
    except Exception as e:
        logger.warning(f"子进程执行 pip 失败 ({e})，尝试回退 pip._internal")
        try:
            from pip._internal.cli.main import main as pip_main
            fallback_args = ["install"]
            if upgrade:
                fallback_args.append("--upgrade")
            if source:
                fallback_args.extend(["-i", source])
            fallback_args.extend(packages)
            rc = pip_main(fallback_args)
            if rc == 0:
                importlib.invalidate_caches()
                return True
        except Exception as inner_e:
            logger.error(f"回退 pip._internal 安装失败: {inner_e}")

    return False


def _evict_loaded_module(import_name: str) -> None:
    """若模块在更新前已被加载到 sys.modules，清除旧缓存以便重新导入新版本"""
    if not import_name:
        return
    prefix = f"{import_name}."
    stale_keys = [k for k in list(sys.modules.keys()) if k == import_name or k.startswith(prefix)]
    for k in stale_keys:
        sys.modules.pop(k, None)
    importlib.invalidate_caches()


def check_and_update(
    package_name: str,
    *,
    min_version: str | None = None,
    companions: list[str] | tuple[str, ...] | None = None,
    check_interval: float | None = None,
    force: bool = False,
    timeout: float | None = None,
    allow_prerelease: bool = False,
) -> dict:
    """
    在导入依赖前检查本地版本并在有新版本（或低于 min_version）时自动更新。

    参数：
    - package_name: 主包名（支持 extras，如 'yt-dlp' 或 'yt-dlp[default]'）
    - min_version: 可选最低版本要求；若当前版本低于它，将忽略冷却直接升级
    - companions: 可选联动依赖列表（如 ['yt-dlp-ejs']）；任意一个缺失或有新版本时将与主包一同原子升级
    - check_interval: 冷却间隔（秒）；None 时读取 basic_config.yaml 的 dependency_manager.check_interval_hours；0 表示每次都检查
    - force: True 时忽略冷却和全局开关强制检查更新
    - timeout: 检查远端版本的 HTTP 超时时间（秒）
    - allow_prerelease: 是否允许升级到预发布版本

    返回字典：
    {"updated": bool, "installed_version": str|None, "latest_version": str|None, "skipped_reason": str|None}
    """
    dm_cfg = get_dependency_manager_config()
    norm_main = _normalize_dist_name(package_name)
    companion_specs = list(companions or [])
    all_specs = [package_name] + companion_specs

    with _DEP_LOCK:
        installed_main = get_installed_version(package_name)
        result = {
            "updated": False,
            "installed_version": installed_main,
            "latest_version": None,
            "skipped_reason": None,
        }

        # 若有缺失的包，先安装（若仅部分联动包缺失，同步 upgrade 保证主包与联动包版本匹配）
        missing_specs = [spec for spec in all_specs if get_installed_version(spec) is None]
        if missing_specs:
            need_sync_upgrade = len(missing_specs) < len(all_specs)
            logger.warning(f"依赖 {', '.join(missing_specs)} 未安装，正在安装...")
            if _run_pip_install(all_specs if need_sync_upgrade else missing_specs, upgrade=need_sync_upgrade):
                result["updated"] = True
                result["installed_version"] = get_installed_version(package_name)
                return result
            result["skipped_reason"] = "install_failed"
            return result

        # 检查是否被 requirements.yaml restrict 锁定
        if not force:
            restricted = _get_restricted_packages()
            if norm_main in restricted:
                logger.debug(f"依赖 {package_name} 在 requirements.yaml 的 restrict 中已锁定版本，跳过自动更新")
                result["skipped_reason"] = "restricted"
                return result

        # 检查是否低于 min_version（满足此条件时无视冷却强制升级）
        need_min_upgrade = False
        if min_version and installed_main:
            cur_v = _parse_version(installed_main)
            min_v = _parse_version(min_version)
            if cur_v is not None and min_v is not None and cur_v < min_v:
                need_min_upgrade = True

        # 检查全局开关
        if not force and not need_min_upgrade and not dm_cfg.get("auto_update", True):
            result["skipped_reason"] = "disabled_by_config"
            return result

        # 计算冷却时间（秒）
        interval_sec = (
            float(check_interval)
            if check_interval is not None
            else float(dm_cfg.get("check_interval_hours", DEFAULT_CHECK_INTERVAL_HOURS)) * 3600.0
        )

        # 会话内去重 + 磁盘冷却缓存检查
        cache_key = ",".join(_normalize_dist_name(s) for s in all_specs)
        installed_map = {_normalize_dist_name(s): get_installed_version(s) for s in all_specs}
        cache = _load_update_cache()
        now = time.time()

        if not force and not need_min_upgrade:
            if interval_sec > 0 and cache_key in _SESSION_CHECKED:
                result["skipped_reason"] = "session_cached"
                return result

            entry = cache.get(cache_key)
            if isinstance(entry, dict) and interval_sec > 0:
                checked_at = float(entry.get("checked_at") or 0)
                cached_installed = entry.get("installed")
                cached_latest = entry.get("latest")
                if (now - checked_at) < interval_sec and cached_installed == installed_map:
                    # 仅在缓存显示所有包的本地版本均不落后于远端时跳过
                    all_up_to_date = True
                    if isinstance(cached_latest, dict):
                        for k, cur_s in installed_map.items():
                            lat_s = cached_latest.get(k)
                            if lat_s:
                                cur_v = _parse_version(cur_s)
                                lat_v = _parse_version(lat_s)
                                if cur_v is None or (lat_v is not None and cur_v < lat_v):
                                    all_up_to_date = False
                                    break
                    if all_up_to_date:
                        _SESSION_CHECKED.add(cache_key)
                        if isinstance(cached_latest, dict):
                            result["latest_version"] = cached_latest.get(norm_main)
                        result["skipped_reason"] = "cooldown"
                        return result

        # 查询主包及联动包的远端最新版本
        packages_needing_update = []
        latest_map = {}
        any_query_succeeded = False

        for spec in all_specs:
            spec_norm = _normalize_dist_name(spec)
            cur_ver_str = installed_map.get(spec_norm)
            cur_ver = _parse_version(cur_ver_str) if cur_ver_str else None
            spec_allow_pre = allow_prerelease or _is_prerelease(cur_ver)
            latest_str = get_latest_version(spec, timeout=timeout, allow_prerelease=spec_allow_pre)
            latest_map[spec_norm] = latest_str
            if latest_str:
                any_query_succeeded = True
                lat_ver = _parse_version(latest_str)
                if cur_ver is None or (lat_ver is not None and lat_ver > cur_ver):
                    packages_needing_update.append((spec, cur_ver_str, latest_str))

        latest_main = latest_map.get(norm_main)
        result["latest_version"] = latest_main
        _SESSION_CHECKED.add(cache_key)

        if need_min_upgrade and not packages_needing_update:
            packages_needing_update.append((package_name, installed_main, f">={min_version}"))

        if packages_needing_update:
            summary = ", ".join(f"{s} ({old} -> {new})" for s, old, new in packages_needing_update)
            logger.info(f"检测到依赖有新版本，正在导入前自动更新: {summary}")
            # 主包与联动包（如 yt-dlp 与 yt-dlp-ejs）保持原子同步升级
            if _run_pip_install(all_specs, upgrade=True):
                new_installed_map = {_normalize_dist_name(s): get_installed_version(s) for s in all_specs}
                new_ver = new_installed_map.get(norm_main)
                actually_changed = new_installed_map != installed_map
                if actually_changed:
                    logger.info(f"✅ 依赖更新完成: {package_name} {installed_main} -> {new_ver}")
                else:
                    logger.info(f"依赖 {package_name} 当前保持 {new_ver}（可能镜像源尚未同步最新版或受环境约束）")
                result["updated"] = actually_changed
                result["installed_version"] = new_ver
                cache[cache_key] = {
                    "checked_at": now,
                    "installed": new_installed_map,
                    "latest": (
                        {k: (latest_map.get(k) or new_installed_map.get(k)) for k in new_installed_map}
                        if actually_changed
                        else new_installed_map
                    ),
                }
                _save_update_cache(cache)
            else:
                logger.warning(f"⚠️ 依赖自动更新失败 ({summary})，将继续使用当前已安装版本 {installed_main}")
                result["skipped_reason"] = "upgrade_failed"
            return result

        if any_query_succeeded:
            logger.debug(f"依赖 {package_name} 已是最新版本 ({installed_main})")
            cache[cache_key] = {
                "checked_at": now,
                "installed": installed_map,
                "latest": latest_map,
            }
            _save_update_cache(cache)
        else:
            logger.debug(f"未能获取 {package_name} 远端版本信息，跳过本次更新检查")
            result["skipped_reason"] = "check_failed"

        return result


def install_and_import(
    package_name: str,
    import_name: str | None = None,
    *,
    auto_update: bool = False,
    min_version: str | None = None,
    companions: list[str] | tuple[str, ...] | None = None,
    check_interval: float | None = None,
    force_update: bool = False,
    timeout: float | None = None,
):
    """
    检测模块是否已安装，若未安装则通过 pip 安装并导入。
    当 auto_update=True（或提供 min_version / force_update=True）时，
    会在导入前检查远端版本并自动更新。
    """
    if import_name is None:
        import_name = _extract_dist_name(package_name).replace("-", "_")

    with _DEP_LOCK:
        should_check_update = auto_update or force_update or bool(min_version)
        upgraded = False

        if should_check_update:
            update_info = check_and_update(
                package_name,
                min_version=min_version,
                companions=companions,
                check_interval=check_interval,
                force=force_update,
                timeout=timeout,
            )
            upgraded = bool(update_info.get("updated"))
            if upgraded:
                _evict_loaded_module(import_name)
                for comp in companions or ():
                    _evict_loaded_module(_extract_dist_name(comp).replace("-", "_"))

        spec = importlib.util.find_spec(import_name)
        if spec is None:
            to_install = [package_name] + list(companions or [])
            logger.warning(f"{package_name} 未安装，正在安装...")
            _run_pip_install(to_install, upgrade=False)
            spec = importlib.util.find_spec(import_name)
            if spec is None:
                logger.error(f"安装失败：无法找到 {import_name} 模块")
                return None

        return importlib.import_module(import_name)


def update_and_import(
    package_name: str,
    import_name: str | None = None,
    *,
    min_version: str | None = None,
    companions: list[str] | tuple[str, ...] | None = None,
    check_interval: float | None = None,
    force_update: bool = False,
    timeout: float | None = None,
):
    """
    在导入依赖前自动检查版本并更新到最新版本（或满足 min_version），再导入模块。
    若网络异常或更新失败，将自动降级继续导入本地已安装版本，避免阻塞启动。
    """
    return install_and_import(
        package_name,
        import_name=import_name,
        auto_update=True,
        min_version=min_version,
        companions=companions,
        check_interval=check_interval,
        force_update=force_update,
        timeout=timeout,
    )

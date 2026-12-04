"""
Electron 桌宠子进程管理与模型标准化准备：
- 定位 node/npm、首次按需安装依赖、拉起 / 关闭渲染进程；
- 扫描可用模型（desktop/models 与 data 下模型）、递归补全表情/动作；
- 规范化模型配置（Version=3、EyeBlink/LipSync Groups、去重 HitAreas），
  构建脱敏的 runtime_config.json（绝不把任何 API Key 写入磁盘）。
"""

import json
import os
import shutil
import subprocess
import sys
import threading

from framework_common.utils.system_logger import get_logger
from run.live2d.service.wpk_importer import infer_cubism_groups_from_moc3

logger = get_logger("Live2DProcess")

# run/live2d/service/process_manager.py -> 项目根目录
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DESKTOP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "desktop")
MODELS_DIR = os.path.join(DESKTOP_DIR, "models")
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
IS_WIN = sys.platform == "win32"


def _which(*names):
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    return None


def _to_file_url(abs_path):
    """把绝对路径转成渲染层可加载的 file:// URL（统一正斜杠）。"""
    p = os.path.abspath(abs_path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p  # Windows 盘符 D:/... -> /D:/...
    return "file://" + p


def resolve_model_dir(config):
    """按 model_path（自定义文件夹）优先、否则内置 model，返回模型目录绝对路径。"""
    model_path = (config.get("model_path") or "").strip()
    if model_path:
        base = model_path if os.path.isabs(model_path) else os.path.join(PROJECT_ROOT, model_path)
        return os.path.abspath(base)
    return os.path.join(MODELS_DIR, config.get("model", "灵魂潮汐-爱莉莎 完美篇章"))


AUG_SUFFIX = ".eridanus.model3.json"  # 自动生成的增强模型文件后缀


def find_model_entry_in(base):
    """在目录下递归找第一个原始 *.model3.json（排除我们生成的增强文件），返回绝对路径。"""
    if not os.path.isdir(base):
        return None
    for root, dirs, files in os.walk(base):
        dirs.sort()
        for f in sorted(files):
            if f.endswith(".model3.json") and not f.endswith(AUG_SUFFIX):
                return os.path.join(root, f)
    return None


def list_available_models():
    """扫描 builtin models 与 data 下的可用 Live2D 模型，返回清单供前端/桌宠切换。"""
    found = []
    seen_dirs = set()

    def _scan_parent(parent_dir, is_builtin):
        if not os.path.isdir(parent_dir):
            return
        for name in sorted(os.listdir(parent_dir)):
            cand_dir = os.path.join(parent_dir, name)
            if not os.path.isdir(cand_dir):
                continue
            entry = find_model_entry_in(cand_dir)
            if not entry:
                continue
            norm_dir = os.path.normcase(os.path.abspath(cand_dir))
            if norm_dir in seen_dirs:
                continue
            seen_dirs.add(norm_dir)
            rel_to_root = os.path.relpath(cand_dir, PROJECT_ROOT).replace("\\", "/")
            found.append({
                "id": name if is_builtin else rel_to_root,
                "name": name,
                "dir": os.path.abspath(cand_dir),
                "is_builtin": is_builtin,
                "model_path": "" if is_builtin else rel_to_root,
                "model": name if is_builtin else "",
            })

    _scan_parent(MODELS_DIR, True)
    _scan_parent(DATA_DIR, False)
    return found


def _collect_relative_assets(model_dir, suffix):
    """递归收集 model_dir 下的指定后缀文件，返回按路径排序的相对 POSIX 路径列表。"""
    items = []
    for root, dirs, files in os.walk(model_dir):
        dirs.sort()
        for fn in sorted(files):
            if fn.endswith(suffix):
                abs_p = os.path.join(root, fn)
                items.append(os.path.relpath(abs_p, model_dir).replace("\\", "/"))
    return items


def prepare_model(base):
    """
    准备模型：
    1. 规范化 Version=3、缺失的 EyeBlink/LipSync Groups（从 .moc3 推断）与去重 HitAreas；
    2. 递归发现 *.exp3.json / *.motion3.json 并补进 FileReferences（非破坏性写入 *.eridanus.model3.json）；
    3. 保留动作内建 Sound / Text / TextDuration / Controllers / ExpressionTriggers 供升级渲染器消费。

    返回 (model_url, expr_names, motion_names)；找不到模型返回 (None, [], [])。
    """
    orig = find_model_entry_in(base)
    if orig is None:
        return None, [], []
    model_dir = os.path.dirname(orig)
    try:
        with open(orig, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning(f"读取 model3.json 失败：{e}")
        return _to_file_url(orig), [], []

    fr = data.setdefault("FileReferences", {})
    changed = False

    if not data.get("Version"):
        data["Version"] = 3
        changed = True

    # 递归补充表情
    if not fr.get("Expressions"):
        exprs = []
        for rel in _collect_relative_assets(model_dir, ".exp3.json"):
            name = os.path.basename(rel)[: -len(".exp3.json")]
            exprs.append({"Name": name, "File": rel})
        if exprs:
            fr["Expressions"] = exprs
            changed = True

    # 递归补充动作
    if not fr.get("Motions"):
        motions = {}
        for rel in _collect_relative_assets(model_dir, ".motion3.json"):
            group_name = os.path.basename(rel)[: -len(".motion3.json")]
            motions[group_name] = [{"File": rel}]
        if motions:
            fr["Motions"] = motions
            changed = True

    # 剥离仅含 Expression 的非标准伪动作（避免 Cubism 4 动作管理器报错），转存为 ExpressionTriggers
    raw_motions = fr.get("Motions") or {}
    if isinstance(raw_motions, dict):
        clean_motions = {}
        expr_triggers = dict(data.get("ExpressionTriggers") or {})
        stripped_any = False
        for grp, items in raw_motions.items():
            if not isinstance(items, list):
                continue
            valid_items = []
            for it in items:
                if isinstance(it, dict) and not it.get("File") and it.get("Expression"):
                    expr_triggers[grp] = str(it["Expression"]).removesuffix(".exp3")
                    stripped_any = True
                elif isinstance(it, dict) and it.get("File"):
                    valid_items.append(it)
            if valid_items:
                clean_motions[grp] = valid_items
        # 为 Idle 动作补上零淡入淡出，减少待机循环过渡时的卡顿感
        idle_changed = False
        for idle_item in clean_motions.get("Idle", []):
            if "FadeInTime" not in idle_item:
                idle_item["FadeInTime"] = 0.0
                idle_changed = True
            if "FadeOutTime" not in idle_item:
                idle_item["FadeOutTime"] = 0.0
                idle_changed = True
        if stripped_any or idle_changed:
            fr["Motions"] = clean_motions
            if expr_triggers:
                data["ExpressionTriggers"] = expr_triggers
            changed = True

    # 缺失 Groups 时扫描 .moc3 补全 EyeBlink / LipSync
    if not data.get("Groups") and fr.get("Moc"):
        moc_abs = os.path.join(model_dir, fr["Moc"])
        if os.path.isfile(moc_abs):
            try:
                with open(moc_abs, "rb") as mf:
                    data["Groups"] = infer_cubism_groups_from_moc3(mf.read())
                changed = True
            except Exception:
                pass

    # HitAreas 重名去重（保留全部点击网格）
    raw_hits = data.get("HitAreas")
    if isinstance(raw_hits, list) and raw_hits:
        seen_names = {}
        deduped = []
        hit_changed = False
        for ha in raw_hits:
            if not isinstance(ha, dict):
                continue
            item = dict(ha)
            base_name = str(item.get("Name") or "HitArea")
            cnt = seen_names.get(base_name, 0) + 1
            seen_names[base_name] = cnt
            if cnt > 1:
                item.setdefault("GroupName", base_name)
                item["Name"] = f"{base_name}#{cnt}"
                hit_changed = True
            deduped.append(item)
        if hit_changed:
            data["HitAreas"] = deduped
            changed = True

    expr_names = [e.get("Name") for e in fr.get("Expressions", []) if isinstance(e, dict) and e.get("Name")]
    motion_names = list((fr.get("Motions") or {}).keys())

    if not changed:
        return _to_file_url(orig), expr_names, motion_names

    out = os.path.join(model_dir, os.path.basename(orig)[: -len(".model3.json")] + AUG_SUFFIX)
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"写入增强 model3.json 失败：{e}，回退原文件")
        return _to_file_url(orig), expr_names, motion_names
    return _to_file_url(out), expr_names, motion_names


def resolve_model_url(config):
    """返回模型（增强后）*.model3.json 的 file:// URL。"""
    url, _exprs, _motions = prepare_model(resolve_model_dir(config))
    return url


def get_model_assets(config):
    """返回 (model_url, expr_names, motion_names)，供桌宠大脑告诉 AI 可用的表情/动作。"""
    return prepare_model(resolve_model_dir(config))


def find_model_entry(folder_or_path):
    """兼容旧接口：传内置文件夹名或路径，返回（增强后）*.model3.json 的 file:// URL。"""
    if os.path.isabs(folder_or_path) or os.sep in folder_or_path or "/" in folder_or_path:
        base = folder_or_path if os.path.isabs(folder_or_path) else os.path.join(PROJECT_ROOT, folder_or_path)
    else:
        base = os.path.join(MODELS_DIR, folder_or_path)
    url, _exprs, _motions = prepare_model(base)
    return url


def sanitize_runtime_for_disk(runtime: dict) -> dict:
    """剔除敏感字段（api_key 等），确保 runtime_config.json 不落盘任何密钥。"""
    safe = json.loads(json.dumps(runtime, ensure_ascii=False))
    expr = safe.get("expression")
    if isinstance(expr, dict):
        expr["has_endpoint"] = bool(expr.get("base_url") or expr.get("llm"))
        expr.pop("api_key", None)
        expr.pop("base_url", None)
    tts = safe.get("tts")
    if isinstance(tts, dict):
        tts["has_endpoint"] = bool(tts.get("api_base") or tts.get("provider") == "breeze_tts")
        tts.pop("api_key", None)
    return safe


class Live2DProcessManager:
    def __init__(self, config: dict, expression_endpoint: dict = None, tts_endpoint: dict = None):
        self.config = config or {}
        self.expression_endpoint = expression_endpoint or {"enable": True, "base_url": "", "api_key": "", "model": ""}
        self.tts_endpoint = tts_endpoint or {"enable": True, "provider": "auto", "api_base": ""}
        self.proc = None
        self._lock = threading.Lock()

    def build_runtime_config(self):
        """构建渲染端运行时配置 dict（Electron 与网页版共用，不含密钥）。"""
        model_url, expr_names, motion_names = get_model_assets(self.config)
        if model_url is None:
            logger.warning(f"未找到模型 *.model3.json：{resolve_model_dir(self.config)}")
        model_dir = resolve_model_dir(self.config)
        model_entry = os.path.basename(model_url) if model_url else None

        expr_public = {
            "enable": bool(self.expression_endpoint.get("enable", True)),
            "llm": bool(self.expression_endpoint.get("base_url")),
            "model": self.expression_endpoint.get("model", ""),
            "emotions": self.expression_endpoint.get("emotions", {}) or {},
            "scenes": self.expression_endpoint.get("scenes", {}) or {},
            "reset_delay_ms": self.expression_endpoint.get("reset_delay_ms", 6000),
        }
        tts_public = {
            "enable": bool(self.tts_endpoint.get("enable", True)),
            "provider": self.tts_endpoint.get("provider", "auto"),
            "speaker": self.tts_endpoint.get("speaker", ""),
        }
        default_interaction = {
            "gaze_tracking": True,
            "auto_idle": True,
            "hit_areas": True,
            "motion_sound": True,
            "suppress_model_media": True,
            "key_triggers": True,
            "chat_mode": "private",
            "copilot_chat": True,
            "copilot_proactive": False,
            "copilot_interval_sec": 45,
        }
        interaction = {**default_interaction, **(self.config.get("interaction") or {})}

        return {
            "model_url": model_url,
            "webui": self.config.get("webui", {"host": "127.0.0.1", "port": 5007}),
            "window": self.config.get("window", {}),
            "chat": self.config.get("chat", {"enable": True}),
            "interaction": interaction,
            "lip_sync_parameter_ids": self.config.get("lip_sync_parameter_ids", ["ParamMouthOpenY"]),
            "expression": expr_public,
            "tts": tts_public,
            "expr_names": expr_names,
            "motion_names": motion_names,
            "available_models": list_available_models(),
            "current_model": os.path.basename(model_dir),
            "model_dir": model_dir,
            "model_entry": model_entry,
        }

    def _write_runtime_config(self):
        runtime = sanitize_runtime_for_disk(self.build_runtime_config())
        with open(os.path.join(DESKTOP_DIR, "runtime_config.json"), "w", encoding="utf-8") as f:
            json.dump(runtime, f, ensure_ascii=False, indent=2)

    def _deps_installed(self):
        return os.path.isdir(os.path.join(DESKTOP_DIR, "node_modules", "electron"))

    def ensure_deps(self):
        if self._deps_installed():
            return True
        if not self.config.get("auto_install", True):
            logger.error("Electron 依赖未安装且 auto_install=false，请手动在 desktop 目录执行 npm install")
            return False
        npm = _which("npm.cmd", "npm") if IS_WIN else _which("npm")
        if not npm:
            logger.error("未找到 npm，请先安装 Node.js (https://nodejs.org)")
            return False
        logger.server("🔧 首次启用 Live2D：正在执行 npm install（将下载 Electron，约百 MB，请耐心等待）…")
        env = os.environ.copy()
        env.setdefault(
            "ELECTRON_MIRROR",
            self.config.get("electron_mirror", "https://registry.npmmirror.com/-/binary/electron/"),
        )
        env.setdefault("npm_config_registry", self.config.get("npm_registry", "https://registry.npmmirror.com/"))
        try:
            result = subprocess.run(
                [npm, "install"],
                cwd=DESKTOP_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                shell=IS_WIN,
                env=env,
            )
            if result.returncode != 0:
                logger.error(f"npm install 失败：\n{result.stdout[-2000:]}")
                return False
            logger.info("Electron 依赖安装完成")
            return True
        except Exception as e:
            logger.error(f"npm install 执行异常：{e}")
            return False

    def is_running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        with self._lock:
            if self.is_running():
                logger.info("Live2D 渲染进程已在运行")
                return True
            if not self.ensure_deps():
                return False
            self._write_runtime_config()

            npx = _which("npx.cmd", "npx") if IS_WIN else _which("npx")
            if not npx:
                logger.error("未找到 npx，无法启动 Electron")
                return False

            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0
            preexec_fn = None if IS_WIN else os.setsid

            try:
                self.proc = subprocess.Popen(
                    [npx, "electron", "."],
                    cwd=DESKTOP_DIR,
                    creationflags=creationflags,
                    preexec_fn=preexec_fn,
                    shell=IS_WIN,
                )
                logger.info(f"Live2D 渲染进程已启动 (pid={self.proc.pid})")
                return True
            except Exception as e:
                logger.error(f"启动 Electron 失败：{e}")
                self.proc = None
                return False

    def stop(self):
        with self._lock:
            if not self.is_running():
                self.proc = None
                return
            try:
                if IS_WIN:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    os.killpg(os.getpgid(self.proc.pid), 15)
            except Exception as e:
                logger.warning(f"终止 Live2D 进程出错：{e}")
                try:
                    self.proc.terminate()
                except Exception:
                    pass
            finally:
                self.proc = None
                logger.info("Live2D 渲染进程已关闭")

    def restart(self):
        self.stop()
        return self.start()

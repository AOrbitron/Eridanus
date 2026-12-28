"""
Live2D 桌宠后端桥接路由（/live2dchat/*）：
- 统一托管模型静态资源、模型列表与热切换、.wpk/.lpk 在线导入；
- 在服务端代理表情识别 LLM 与流式语音合成（优先 Breeze-TTS 2，兼容 GPT-SoVITS），
  所有 API Key 仅停留在服务端内存/环境变量中，绝不下发客户端或写入磁盘配置。
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import os
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from flask import Response, abort, jsonify, request, send_from_directory, stream_with_context

from framework_common.framework_util.live2d_webchat_state import get_state, set_runtime
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.system_logger import get_logger

logger = get_logger("Live2DWebChat")

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DESKTOP_DIR = os.path.join(PLUGIN_DIR, "desktop")
MODELS_DIR = os.path.join(DESKTOP_DIR, "models")
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))

_LLM_TIMEOUT = 20.0
_WEBUI_AUTH_INFO: Dict[str, Any] = {}


def _load_yaml(path: str) -> dict:
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception as e:
        logger.warning(f"读取配置文件失败 ({path}): {e}")
        return {}


def _load_core_reply_config(run_dir: str) -> dict:
    """优先读取内存中的 YAMLManager.core_reply.config（与 BreezeTTS 等插件一致），失败再回退磁盘 YAML。"""
    try:
        from framework_common.framework_util.yamlLoader import YAMLManager
        mgr = YAMLManager.get_instance()
        cr = getattr(mgr, "core_reply", None)
        if cr and isinstance(getattr(cr, "config", None), dict) and cr.config:
            return cr.config
    except Exception:
        pass
    return _load_yaml(os.path.join(run_dir, "core_reply", "config.yaml"))


def resolve_expr_endpoint(live_cfg: dict, mai_cfg: dict | None = None) -> dict:
    """解析表情控制 LLM 端点：环境变量 > core_reply.trigger_llm > core_reply.llm（不再读取 live2d.expression 独立模型配置）。"""
    exp = (live_cfg.get("expression") or {}) if live_cfg else {}
    mai = mai_cfg or {}
    tl = (mai.get("trigger_llm") or {})
    llm_sec = (mai.get("llm") or {})
    main_llm = (llm_sec.get("openai") or {})
    gemini_llm = (llm_sec.get("gemini") or {})

    env_key = (
        os.environ.get("ERIDANUS_LIVE2D_EXPR_API_KEY")
        or os.environ.get("ERIDANUS_TRIGGER_API_KEY")
        or os.environ.get("ERIDANUS_OPENAI_API_KEY")
        or ""
    ).strip()
    env_url = (
        os.environ.get("ERIDANUS_LIVE2D_EXPR_BASE_URL")
        or os.environ.get("ERIDANUS_TRIGGER_BASE_URL")
        or os.environ.get("ERIDANUS_OPENAI_BASE_URL")
        or ""
    ).strip()
    env_model = (
        os.environ.get("ERIDANUS_LIVE2D_EXPR_MODEL")
        or os.environ.get("ERIDANUS_TRIGGER_MODEL")
        or os.environ.get("ERIDANUS_OPENAI_MODEL")
        or ""
    ).strip()

    base_url = (
        env_url
        or (tl.get("base_url") or "").strip()
        or (main_llm.get("base_url") or "").strip()
    )
    api_key = env_key or (tl.get("api_key") or "").strip()
    if not api_key:
        aks = [k for k in (main_llm.get("api_keys") or []) if k and str(k).strip() not in ("", "xxx")]
        api_key = str(aks[0]).strip() if aks else ""
    model = (
        env_model
        or (tl.get("model") or "").strip()
        or (main_llm.get("model") or "").strip()
        or (gemini_llm.get("model") or "").strip()
    )

    return {
        "enable": exp.get("enable", True),
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "emotions": exp.get("emotions", {}) or {},
        "scenes": exp.get("scenes", {}) or {},
        "reset_delay_ms": exp.get("reset_delay_ms", 6000),
    }


def resolve_tts_endpoint(live_cfg: dict, tts_v2_cfg: dict | None = None) -> dict:
    """解析语音端点：支持 Breeze-TTS 2（推荐）与 GPT-SoVITS。"""
    lt = (live_cfg.get("tts") or {}) if live_cfg else {}
    t2 = tts_v2_cfg or {}
    breeze = t2.get("breeze_tts") or {}
    g = t2.get("gpt_sovits") or {}

    breeze_key = (os.environ.get("ERIDANUS_BREEZE_API_KEY") or breeze.get("api_key") or "").strip()
    breeze_mode = (os.environ.get("ERIDANUS_BREEZE_CONNECTION_MODE") or breeze.get("connection_mode") or "gateway").strip().lower()
    breeze_direct = (os.environ.get("ERIDANUS_BREEZE_DIRECT_URL") or breeze.get("direct_url") or "").strip()
    breeze_gateway = (os.environ.get("ERIDANUS_BREEZE_GATEWAY_URL") or breeze.get("gateway_url") or "").strip()
    breeze_speaker = (
        os.environ.get("ERIDANUS_BREEZE_SPEAKER")
        or lt.get("speaker")
        or breeze.get("voice")
        or "达妮娅"
    ).strip()

    provider = str(lt.get("provider") or "auto").strip().lower()
    effective_direct = breeze_direct or (breeze_gateway if breeze_mode == "direct" else "")
    effective_breeze_url = (effective_direct if breeze_mode == "direct" else breeze_gateway).rstrip("/")
    breeze_ready = bool((breeze_mode == "direct" and effective_direct) or (breeze_gateway and breeze_key))
    sovits_base = (lt.get("api_base") or g.get("api_base") or "").strip()

    if provider == "auto":
        provider = "breeze_tts" if (breeze_ready or not sovits_base) else "gpt_sovits"

    return {
        "enable": lt.get("enable", True),
        "provider": provider,
        "speaker": breeze_speaker,
        "breeze_ready": breeze_ready,
        "breeze_url": effective_breeze_url,
        "breeze_api_key": breeze_key,
        "breeze_mode": breeze_mode,
        "breeze_speed": breeze.get("speed"),
        "breeze_instruction": (breeze.get("default_instruction") or "").strip(),
        "api_base": sovits_base,
        "ref_audio_path": lt.get("ref_audio_path") or g.get("ref_audio_path") or "",
        "ref_text": lt.get("ref_text") or g.get("ref_text") or "",
        "target_lang": lt.get("target_lang", "zh"),
        "ref_lang": lt.get("ref_lang", "zh"),
        "top_k": g.get("top_k", 15),
        "top_p": g.get("top_p", 1),
        "temperature": g.get("temperature", 1),
        "text_split_method": g.get("text_split_method", "cut5"),
        "batch_size": g.get("batch_size", 1),
        "speed_factor": g.get("speed_factor", 1),
        "streaming_mode": g.get("streaming_mode", False),
        "seed": g.get("seed", -1),
        "repetition_penalty": g.get("repetition_penalty", 1.35),
    }


def _build_runtime_from_files() -> tuple[dict, dict, dict]:
    """从 YAML + 环境变量按需重建运行时（自愈兜底）。"""
    from run.live2d.service.process_manager import Live2DProcessManager

    run_dir = os.path.dirname(PLUGIN_DIR)
    live = _load_yaml(os.path.join(PLUGIN_DIR, "config.yaml"))
    tts_v2 = _load_yaml(os.path.join(run_dir, "tts_v2", "config.yaml"))
    mai = _load_core_reply_config(run_dir)

    expr_ep = resolve_expr_endpoint(live, mai)
    tts_ep = resolve_tts_endpoint(live, tts_v2)
    mgr = Live2DProcessManager(live, expression_endpoint=expr_ep, tts_endpoint=tts_ep)
    runtime = mgr.build_runtime_config()
    set_runtime(
        runtime,
        model_dir=runtime.get("model_dir"),
        model_entry=runtime.get("model_entry"),
    )
    return runtime, expr_ep, tts_ep


def _get_live_and_endpoints() -> tuple[dict, dict, dict, dict]:
    run_dir = os.path.dirname(PLUGIN_DIR)
    live = _load_yaml(os.path.join(PLUGIN_DIR, "config.yaml"))
    tts_v2 = _load_yaml(os.path.join(run_dir, "tts_v2", "config.yaml"))
    mai = _load_core_reply_config(run_dir)
    expr_ep = resolve_expr_endpoint(live, mai)
    tts_ep = resolve_tts_endpoint(live, tts_v2)
    st = get_state()
    runtime = st.get("runtime")
    if not runtime:
        runtime, expr_ep, tts_ep = _build_runtime_from_files()
    return live, runtime, expr_ep, tts_ep


def _is_loopback_client() -> bool:
    if request.headers.get("X-Forwarded-For") or request.headers.get("Forwarded"):
        return False
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def _extract_client_tokens() -> list[str]:
    """收集请求携带的所有可能鉴权令牌（Header / Query / Cookie）。"""
    tokens: list[str] = []
    auth_hdr = str(request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok:
            tokens.append(tok)
    for hdr in ("X-Auth-Token", "X-Live2D-Token"):
        v = str(request.headers.get(hdr) or "").strip()
        if v:
            tokens.append(v)
    for qk in ("auth_token", "token"):
        v = str(request.args.get(qk) or "").strip()
        if v:
            tokens.append(v)
    for ck in ("auth_token",):
        v = str(request.cookies.get(ck) or "").strip()
        if v:
            tokens.append(v)
    return tokens


def _is_authorized(allow_loopback: bool = False) -> bool:
    # 1. 本地桌宠（file:// 或无 Origin 的回环直连请求）放行
    if allow_loopback and _is_loopback_client():
        origin = request.headers.get("Origin", "")
        if not origin or origin == "null" or origin.startswith("file://"):
            return True

    # 2. 已登录 WebUI 的 auth_token（Header / Query / Cookie）
    for tok in _extract_client_tokens():
        if _WEBUI_AUTH_INFO.get(tok, 0) > time.time():
            return True

    # 3. 本机无 Origin 调试直连放行
    if _is_loopback_client() and not request.headers.get("Origin"):
        return True

    return False


def _require_auth(allow_loopback: bool = False):
    def _dec(fn):
        @functools.wraps(fn)
        def _wrap(*args, **kwargs):
            if not _is_authorized(allow_loopback=allow_loopback):
                return jsonify({"error": "Unauthorized"}), 401
            return fn(*args, **kwargs)
        return _wrap
    return _dec


def _synthesize_with_breeze(text: str, speaker: str, tts_ep: dict) -> bytes:
    """调用 Eridanus Breeze-TTS 2 生成 WAV 音频流并回传字节。"""
    from run.tts_v2.service.breeze_tts import AsyncBreezeTTSClient

    client = AsyncBreezeTTSClient()
    tmp_path = os.path.join(tempfile.gettempdir(), f"eridanus_l2d_{uuid.uuid4().hex}.wav")

    async def _run():
        return await client.generate_tts(
            text=text,
            speaker=speaker or tts_ep.get("speaker") or "达妮娅",
            save_path=tmp_path,
            auto_tag=False,
        )

    out_path = asyncio.run(_run())
    try:
        with open(out_path, "rb") as f:
            return f.read()
    finally:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass


def _synthesize_with_sovits(text: str, tts_ep: dict) -> bytes:
    api_base = (tts_ep.get("api_base") or "").rstrip("/")
    if not api_base:
        raise ValueError("GPT-SoVITS api_base 未配置")
    payload = {
        "text": text,
        "text_lang": tts_ep.get("target_lang", "zh"),
        "ref_audio_path": tts_ep.get("ref_audio_path", ""),
        "prompt_text": tts_ep.get("ref_text", ""),
        "prompt_lang": tts_ep.get("ref_lang", "zh"),
        "top_k": tts_ep.get("top_k", 15),
        "top_p": tts_ep.get("top_p", 1),
        "temperature": tts_ep.get("temperature", 1),
        "text_split_method": tts_ep.get("text_split_method", "cut5"),
        "batch_size": tts_ep.get("batch_size", 1),
        "speed_factor": tts_ep.get("speed_factor", 1),
        "streaming_mode": tts_ep.get("streaming_mode", False),
        "seed": tts_ep.get("seed", -1),
        "fragment_interval": 0.32,
        "media_type": "wav",
        "repetition_penalty": tts_ep.get("repetition_penalty", 1.35),
    }
    with httpx.Client(timeout=60.0, trust_env=False) as hc:
        resp = hc.post(f"{api_base}/tts", json=payload)
        if resp.status_code != 200:
            raise RuntimeError(f"GPT-SoVITS HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.content


_ALLOWED_WPK_EXTS = {".wpk", ".lpk", ".zip"}


def _safe_is_within(child_path: str, parent_dir: str) -> bool:
    """使用 realpath + commonpath 严格判定子路径位于父目录内部，防范前缀绕过与符号链接逃逸。"""
    try:
        child_real = os.path.realpath(child_path)
        parent_real = os.path.realpath(parent_dir)
        return os.path.commonpath([child_real, parent_real]) == parent_real and child_real != parent_real
    except ValueError:
        return False


def _is_safe_model_target(target: str) -> bool:
    """限制模型切换路径仅指向 builtin models 目录或仓库 data 目录。"""
    s = str(target or "").strip()
    if not s or "\x00" in s:
        return False
    parts = [p for p in s.replace("\\", "/").split("/") if p]
    if any(p == ".." for p in parts):
        return False
    if os.path.isabs(s) or "/" in s or "\\" in s:
        cand = s if os.path.isabs(s) else os.path.join(PROJECT_ROOT, s)
    else:
        cand = os.path.join(MODELS_DIR, s)
    allowed_roots = [
        os.path.realpath(MODELS_DIR),
        os.path.realpath(os.path.join(PROJECT_ROOT, "data")),
    ]
    return any(_safe_is_within(cand, r) or os.path.realpath(cand) == r for r in allowed_roots)


def _is_allowed_wpk_source_path(raw_path: str) -> Optional[str]:
    """限制 JSON path 导入仅允许白名单目录内的 .wpk/.lpk/.zip 文件。"""
    s = str(raw_path or "").strip()
    if not s or "\x00" in s:
        return None
    cand = os.path.realpath(s)
    if Path(cand).suffix.lower() not in _ALLOWED_WPK_EXTS:
        return None
    allowed_roots = [
        os.path.realpath(MODELS_DIR),
        os.path.realpath(os.path.join(PROJECT_ROOT, "data")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "temp")),
        os.path.realpath(os.path.join(PROJECT_ROOT, "web", "chat_files")),
        os.path.realpath(tempfile.gettempdir()),
    ]
    if not any(_safe_is_within(cand, r) for r in allowed_roots):
        return None
    if not os.path.isfile(cand):
        return None
    return cand


def register_live2d_webchat(app, auth_info: Optional[dict] = None) -> None:
    """在 WebUI Flask app 上注册 /live2dchat/* 后端接口（供内置桌宠与远程独立客户端使用）。"""
    global _WEBUI_AUTH_INFO
    if auth_info is not None:
        _WEBUI_AUTH_INFO = auth_info

    @app.route("/live2dchat/config", methods=["GET"])
    @_require_auth(allow_loopback=True)
    def live2dchat_config():
        _live, runtime, _expr_ep, _tts_ep = _get_live_and_endpoints()

        from run.live2d.service.process_manager import sanitize_runtime_for_disk
        safe_rt = sanitize_runtime_for_disk(runtime)
        entry = safe_rt.get("model_entry")
        if entry and not (request.args.get("desktop") == "1"):
            safe_rt["model_url"] = "/live2dchat/model/" + urllib.parse.quote(entry)
        return jsonify(safe_rt)

    @app.route("/live2dchat/model/<path:filename>", methods=["GET"])
    @_require_auth(allow_loopback=True)
    def live2dchat_model_file(filename):
        raw_name = str(filename or "").strip()
        if not raw_name or "\x00" in raw_name or raw_name.startswith(("/", "\\")):
            abort(400)
        norm_parts = [p for p in raw_name.replace("\\", "/").split("/") if p]
        if any(p in {".", ".."} or ":" in p for p in norm_parts):
            abort(400)

        st = get_state()
        model_dir = st.get("model_dir")
        if not model_dir or not os.path.isdir(model_dir):
            _, runtime, _, _ = _get_live_and_endpoints()
            model_dir = runtime.get("model_dir")
        if not model_dir or not os.path.isdir(model_dir):
            abort(404)
        # 优先从 model_dir 找；若 model3.json 在子目录（如 hiyori_pro_en/runtime），回退到入口所在目录
        base_abs = os.path.realpath(model_dir)
        cand = os.path.join(base_abs, *norm_parts)
        if _safe_is_within(cand, base_abs) and os.path.isfile(cand):
            return send_from_directory(base_abs, "/".join(norm_parts))

        from run.live2d.service.process_manager import find_model_entry_in
        orig = find_model_entry_in(base_abs)
        if orig:
            entry_dir = os.path.realpath(os.path.dirname(orig))
            try:
                entry_in_base = os.path.commonpath([entry_dir, base_abs]) == base_abs
            except ValueError:
                entry_in_base = False
            if entry_in_base:
                cand_entry = os.path.join(entry_dir, *norm_parts)
                if _safe_is_within(cand_entry, entry_dir) and os.path.isfile(cand_entry):
                    return send_from_directory(entry_dir, "/".join(norm_parts))
        abort(404)

    @app.route("/live2dchat/models", methods=["GET"])
    @_require_auth(allow_loopback=True)
    def live2dchat_list_models():
        from run.live2d.service.process_manager import list_available_models
        live = _load_yaml(os.path.join(PLUGIN_DIR, "config.yaml"))
        return jsonify({
            "models": list_available_models(),
            "current_model": live.get("model_path") or live.get("model") or "",
        })

    @app.route("/live2dchat/switch_model", methods=["POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_switch_model():
        from ruamel.yaml import YAML
        from run.live2d.service.process_manager import find_model_entry

        body = request.get_json(silent=True) or {}
        target = str(body.get("target") or "").strip()
        if not target:
            return jsonify({"error": "缺少 target 参数"}), 400
        if not _is_safe_model_target(target):
            return jsonify({"error": "非法的模型目录路径"}), 400
        model_url = find_model_entry(target)
        if not model_url:
            return jsonify({"error": f"未找到模型：{target}"}), 404

        cfg_path = os.path.join(PLUGIN_DIR, "config.yaml")
        try:
            ry = YAML()
            ry.preserve_quotes = True
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = ry.load(f) or {}
            if "/" in target or "\\" in target:
                data["model_path"] = target
            else:
                data["model_path"] = ""
                data["model"] = target
            with open(cfg_path, "w", encoding="utf-8") as f:
                ry.dump(data, f)
        except Exception as e:
            logger.warning(f"保存切换模型到 config.yaml 失败: {e}")

        runtime, _expr_ep, _tts_ep = _build_runtime_from_files()
        from run.live2d.service.process_manager import sanitize_runtime_for_disk
        safe_rt = sanitize_runtime_for_disk(runtime)
        return jsonify({
            "ok": True,
            "desktop_model_url": runtime.get("model_url"),
            "web_model_url": "/live2dchat/model/" + urllib.parse.quote(safe_rt.get("model_entry") or ""),
            "runtime": safe_rt,
        })

    @app.route("/live2dchat/import_wpk", methods=["POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_import_wpk():
        from run.live2d.service.wpk_importer import import_wpk_or_lpk
        from run.live2d.service.process_manager import list_available_models

        tmp_file = None
        try:
            if "file" in request.files:
                up = request.files["file"]
                safe_name = os.path.basename(str(up.filename or "package.wpk"))
                suffix = Path(safe_name).suffix.lower() or ".wpk"
                if suffix not in _ALLOWED_WPK_EXTS:
                    return jsonify({"error": f"不支持的模型包格式：{suffix}（仅支持 .wpk/.lpk/.zip）"}), 400
                tmp_file = os.path.join(tempfile.gettempdir(), f"l2d_import_{uuid.uuid4().hex}{suffix}")
                up.save(tmp_file)
                src_path = tmp_file
            else:
                body = request.get_json(silent=True) or {}
                raw_path = str(body.get("path") or "").strip()
                if not raw_path:
                    return jsonify({"error": "请提供 .wpk/.lpk 文件或路径"}), 400
                src_path = _is_allowed_wpk_source_path(raw_path)
                if not src_path:
                    return jsonify({"error": "模型包路径不被允许或格式无效（仅支持允许目录内的 .wpk/.lpk/.zip 文件）"}), 403
            report = import_wpk_or_lpk(src_path, MODELS_DIR)
            return jsonify({
                "ok": True,
                "title": report.title,
                "output_dir": report.output_dir,
                "models": report.models,
                "available_models": list_available_models(),
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 400
        finally:
            if tmp_file and os.path.exists(tmp_file):
                try:
                    os.remove(tmp_file)
                except Exception:
                    pass

    @app.route("/live2dchat/llm", methods=["POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_llm():
        _live, _runtime, expr_ep, _tts_ep = _get_live_and_endpoints()
        base_url = (expr_ep.get("base_url") or "").rstrip("/")
        api_key = (expr_ep.get("api_key") or "").strip()
        model = (expr_ep.get("model") or "").strip()
        if not base_url:
            return jsonify({"error": "LLM base_url 未配置"}), 503
        if not model:
            return jsonify({"error": "LLM model 未配置（请在 trigger_llm.model 或 live2d.expression.model 中设置）"}), 503

        body = request.get_json(silent=True) or {}
        messages = body.get("messages")
        if not messages:
            prompt = str(body.get("prompt") or "").strip()
            if not prompt:
                return jsonify({"error": "缺少 prompt 或 messages"}), 400
            messages = [{"role": "user", "content": prompt}]

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "messages": messages,
            "temperature": float(body.get("temperature", 0.3)),
            "max_tokens": int(body.get("max_tokens", 120)),
            "stream": False,
        }
        try:
            with httpx.Client(timeout=_LLM_TIMEOUT, trust_env=False) as hc:
                resp = hc.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                return Response(resp.content, status=resp.status_code, mimetype="application/json")
        except Exception as e:
            return jsonify({"error": str(e)}), 502

    _tts_dedup_lock = threading.Lock()
    _tts_inflight: dict[tuple[str, str, str], dict] = {}
    _tts_cache: dict[tuple[str, str, str], tuple[float, bytes]] = {}

    @app.route("/live2dchat/tts", methods=["POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_tts():
        _live, _runtime, _expr_ep, tts_ep = _get_live_and_endpoints()
        if tts_ep.get("enable") is False:
            return jsonify({"error": "Live2D TTS 已禁用"}), 503

        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "").strip()
        if not text:
            return jsonify({"error": "缺少 text"}), 400
        speaker = str(body.get("speaker") or tts_ep.get("speaker") or "").strip()
        provider = str(body.get("provider") or tts_ep.get("provider") or "auto").lower()

        cache_key = (provider, speaker, text)
        now = time.time()
        is_owner = False
        slot: Optional[dict] = None
        with _tts_dedup_lock:
            expired = [k for k, (ts, _) in _tts_cache.items() if now - ts > 15.0]
            for k in expired:
                _tts_cache.pop(k, None)
            cached = _tts_cache.get(cache_key)
            if cached and (now - cached[0]) <= 15.0:
                return Response(cached[1], mimetype="audio/wav")
            slot = _tts_inflight.get(cache_key)
            if slot is None:
                slot = {"ev": threading.Event(), "bytes": None, "err": None}
                _tts_inflight[cache_key] = slot
                is_owner = True

        if not is_owner and slot is not None:
            slot["ev"].wait(timeout=45.0)
            if slot["err"] is not None:
                return jsonify({"error": str(slot["err"])}), 502
            if slot["bytes"] is not None:
                return Response(slot["bytes"], mimetype="audio/wav")
            return jsonify({"error": "TTS 等待超时"}), 504

        try:
            if provider == "gpt_sovits" and tts_ep.get("api_base"):
                audio_bytes = _synthesize_with_sovits(text, tts_ep)
            elif tts_ep.get("breeze_ready") or provider == "breeze_tts":
                audio_bytes = _synthesize_with_breeze(text, speaker, tts_ep)
            elif tts_ep.get("api_base"):
                audio_bytes = _synthesize_with_sovits(text, tts_ep)
            else:
                slot["err"] = "TTS 端点或 API Key 未配置"
                return jsonify({"error": slot["err"]}), 503
            slot["bytes"] = audio_bytes
            with _tts_dedup_lock:
                _tts_cache[cache_key] = (time.time(), audio_bytes)
                while len(_tts_cache) > 8:
                    oldest_key = min(_tts_cache.items(), key=lambda kv: kv[1][0])[0]
                    _tts_cache.pop(oldest_key, None)
            return Response(audio_bytes, mimetype="audio/wav")
        except Exception as e:
            slot["err"] = str(e)
            logger.warning(f"[Live2D TTS] 合成失败: {e}")
            return jsonify({"error": str(e)}), 502
        finally:
            with _tts_dedup_lock:
                if _tts_inflight.get(cache_key) is slot:
                    _tts_inflight.pop(cache_key, None)
            slot["ev"].set()

    @app.route("/live2dchat/tts/stream", methods=["POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_tts_stream():
        """实时流式语音合成代理：直连配置的 BreezeTTS /v1/audio/speech (stream=true, pcm)，零落盘边收边发。"""
        _live, _runtime, _expr_ep, tts_ep = _get_live_and_endpoints()
        if tts_ep.get("enable") is False:
            return jsonify({"error": "Live2D TTS 已禁用"}), 503

        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "").strip()
        if not text:
            return jsonify({"error": "缺少 text"}), 400
        speaker = str(body.get("speaker") or tts_ep.get("speaker") or "达妮娅").strip()
        provider = str(body.get("provider") or tts_ep.get("provider") or "auto").lower()

        breeze_url = str(tts_ep.get("breeze_url") or "").rstrip("/")
        if (provider == "breeze_tts" or tts_ep.get("breeze_ready")) and breeze_url:
            try:
                from run.tts_v2.service.breeze_tts import protect_and_clean_breeze_text
                cleaned = protect_and_clean_breeze_text(text)
            except Exception:
                cleaned = text
            if not cleaned:
                return jsonify({"error": "清洗后无可朗读文本"}), 400

            target_url = f"{breeze_url}/v1/audio/speech"
            headers = {"Content-Type": "application/json"}
            breeze_key = str(tts_ep.get("breeze_api_key") or "").strip()
            if breeze_key:
                headers["Authorization"] = f"Bearer {breeze_key}"

            payload: dict[str, Any] = {
                "model": "breeze-tts-2",
                "input": cleaned,
                "speaker": speaker,
                "voice": speaker,
                "response_format": "pcm",
                "stream": True,
            }
            if tts_ep.get("breeze_speed") is not None:
                try:
                    spd = float(tts_ep["breeze_speed"])
                    if abs(spd - 1.0) > 1e-4:
                        payload["speed"] = spd
                except Exception:
                    pass
            if tts_ep.get("breeze_instruction"):
                payload["instruction"] = tts_ep["breeze_instruction"]

            hc = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0), trust_env=False)
            try:
                req = hc.build_request("POST", target_url, json=payload, headers=headers)
                upstream = hc.send(req, stream=True)
            except Exception as e:
                hc.close()
                logger.warning(f"[Live2D TTS Stream] 上游连接失败: {e}")
                return jsonify({"error": f"BreezeTTS 连接失败: {e}"}), 502

            if upstream.status_code != 200:
                try:
                    err_body = upstream.read().decode("utf-8", errors="replace")[:300]
                finally:
                    upstream.close()
                    hc.close()
                logger.warning(f"[Live2D TTS Stream] 上游 HTTP {upstream.status_code}: {err_body}")
                return jsonify({"error": f"BreezeTTS HTTP {upstream.status_code}: {err_body}"}), 502

            sr = upstream.headers.get("x-audio-sample-rate", "24000")
            ch = upstream.headers.get("x-audio-channels", "1")
            ct = upstream.headers.get("content-type", "audio/pcm")

            def _gen():
                try:
                    for chunk in upstream.iter_bytes(chunk_size=4096):
                        if chunk:
                            yield chunk
                finally:
                    try:
                        upstream.close()
                    finally:
                        hc.close()

            resp = Response(stream_with_context(_gen()), mimetype=ct)
            resp.headers["X-Audio-Format"] = "pcm_s16le"
            resp.headers["X-Audio-Sample-Rate"] = sr
            resp.headers["X-Audio-Channels"] = ch
            resp.headers["Cache-Control"] = "no-cache"
            resp.headers["X-Accel-Buffering"] = "no"
            return resp

        # 回退到非流式合成（如 GPT-SoVITS）
        return live2dchat_tts()

    _last_copilot_state = {"sig": "", "ts": 0.0}
    _IGNORED_COPILOT_PROCS = {
        "searchhost.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "lockapp.exe",
        "applicationframehost.exe",
    }

    @app.route("/live2dchat/copilot/check", methods=["GET", "POST"])
    @_require_auth(allow_loopback=True)
    def live2dchat_copilot_check():
        """检查当前前台窗口/屏幕是否发生实质变化，供主动副驾驶轮询节流。"""
        from run.live2d.service.screen_copilot import get_active_window_info

        win = get_active_window_info()
        title = win.get("title", "")
        proc = win.get("process", "")
        proc_lower = proc.lower()
        is_self = proc_lower == "electron.exe" and "eridanus" in title.lower()
        is_sys = proc_lower in _IGNORED_COPILOT_PROCS
        sig = f"{proc}|{title}"
        now = time.time()
        live = _load_yaml(os.path.join(PLUGIN_DIR, "config.yaml"))
        min_gap = max(15.0, float((live.get("interaction") or {}).get("copilot_interval_sec", 45)))
        changed = (
            bool(title or proc)
            and (not is_self)
            and (not is_sys)
            and (sig != _last_copilot_state["sig"])
            and ((now - _last_copilot_state["ts"]) >= min_gap)
        )
        if changed:
            _last_copilot_state["sig"] = sig
            _last_copilot_state["ts"] = now
        return jsonify({
            "window_title": title,
            "process_name": proc,
            "is_self": is_self,
            "changed": changed,
        })

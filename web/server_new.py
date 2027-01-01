# encoding: utf-8
import asyncio
import base64
import functools
import hashlib
import hmac
import importlib
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib
from io import StringIO

from cryptography.fernet import Fernet
from flask import Flask, request, jsonify, make_response, send_file, send_from_directory
from ruamel.yaml import YAML, comments
from ruamel.yaml.scalarint import ScalarInt
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, SingleQuotedScalarString
import traceback


sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from developTools.utils.logger import get_logger
from framework_common.utils.install_and_import import install_and_import
from framework_common.database_util.User import get_user, update_user   # 更新用户数据用
from framework_common.framework_util.function_control import (
    list_all_functions, save_disabled, list_all_skills, save_disabled_skills,
)
from userdb_query import get_users_range, get_users_count, search_users_by_id, get_user_signed_days
from chatdb_manage import get_msg, get_msg_since, get_android_history_records, update_msg, delete_specified_msg, delete_all_msg, delete_msgs_by_mode, get_file_storage, update_file_storage

flask_sock = install_and_import("flask_sock")
from flask_sock import Sock

psutil = install_and_import("psutil")
httpx = install_and_import("httpx")
zipfile = install_and_import("zipfile")
# 全局变量，用于存储 logger 实例和屏蔽的日志类别
_logger = None
_blocked_loggers = ["INFO_MSG", "DEBUG"]

app = Flask(__name__, static_folder="dist", static_url_path="")
app.json.sort_keys = False  # 不要对json排序

# 静态资源使用7天缓存；API 和入口页面必须始终向服务端重新校验。
STATIC_CACHE_SECONDS = 7 * 24 * 60 * 60



log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)  # 只显示 ERROR 级别及以上的日志（隐藏 INFO 和 DEBUG）
logger = get_logger(blocked_loggers=["DEBUG", "INFO_MSG"])

BASE_DIR = os.path.dirname(os.path.abspath(__file__))  # 普通运行环境
sock = Sock(app)  # 初始化Flask sock

_basic_cfg_cache = {"path": "", "mtime": 0.0, "data": {}}
_login_rate_lock = threading.Lock()
_login_failures: dict = {}
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_ATTEMPTS = 10


def _read_basic_config_dict() -> dict:
    """读取 run/common_config/basic_config.yaml（带 mtime 缓存，支持热更新）。"""
    try:
        cfg_path = os.path.join(os.path.dirname(BASE_DIR), "run", "common_config", "basic_config.yaml")
        if not os.path.exists(cfg_path):
            cfg_path = os.path.join(BASE_DIR, "run", "common_config", "basic_config.yaml")
        if not os.path.isfile(cfg_path):
            return {}
        mtime = os.path.getmtime(cfg_path)
        if _basic_cfg_cache["path"] == cfg_path and _basic_cfg_cache["mtime"] == mtime:
            return _basic_cfg_cache["data"]
        with open(cfg_path, "r", encoding="utf-8") as f:
            loaded = YAML(typ="safe").load(f) or {}
        if isinstance(loaded, dict):
            _basic_cfg_cache.update({"path": cfg_path, "mtime": mtime, "data": loaded})
            return loaded
    except Exception as e:
        logger.warning(f"[Config] 读取 basic_config.yaml 异常: {e}")
    return {}


def _get_configured_master_id() -> int:
    """从配置读取主人 QQ 号（禁止硬编码个人 QQ）。"""
    try:
        cfg_obj = app.config.get("WEBUI_CONFIG")
        if cfg_obj is not None and hasattr(cfg_obj, "common_config") and hasattr(cfg_obj.common_config, "basic_config"):
            raw = (cfg_obj.common_config.basic_config or {}).get("master", {}).get("id")
            if raw is not None and str(raw).strip():
                return int(str(raw).strip())
    except Exception:
        pass
    try:
        raw = (_read_basic_config_dict().get("master") or {}).get("id")
        if raw is not None and str(raw).strip():
            return int(str(raw).strip())
    except Exception:
        pass
    return 0


def _get_configured_cors_origins() -> set:
    origins = set()
    try:
        raw = (_read_basic_config_dict().get("webui") or {}).get("cors_origins") or []
        if isinstance(raw, list):
            for item in raw:
                s = str(item or "").strip().rstrip("/")
                if s and s != "*" and (s.startswith("http://") or s.startswith("https://")):
                    origins.add(s)
    except Exception:
        pass
    return origins


def _is_direct_loopback_request() -> bool:
    """判定是否为未经代理转发的本机回环直连请求。"""
    client_ip = (request.remote_addr or "").strip()
    try:
        is_local = ipaddress.ip_address(client_ip).is_loopback
    except ValueError:
        is_local = client_ip == "localhost"
    if not is_local:
        return False
    if request.headers.get("X-Forwarded-For") or request.headers.get("Forwarded"):
        return False
    return True


def _is_allowed_origin(origin: str) -> bool:
    """严格校验浏览器 Origin，杜绝任意第三方网站携带 Cookie 跨站接管。"""
    o = str(origin or "").strip().rstrip("/")
    if not o or o in {"null", "*"}:
        return False
    parsed = urllib.parse.urlsplit(o)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    allowed_hosts = set()
    if request.host:
        allowed_hosts.add(request.host.lower())
    xfh = str(request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
    if xfh:
        allowed_hosts.add(xfh)
    if parsed.netloc.lower() in allowed_hosts:
        return True
    if o in _get_configured_cors_origins():
        return True
    return False


def _get_login_client_ip() -> str:
    remote = (request.remote_addr or "unknown").strip()
    try:
        addr = ipaddress.ip_address(remote)
        if addr.is_loopback or addr.is_private:
            xff = str(request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
    except ValueError:
        pass
    return remote

try:
    from tool import get_git_path
    git_path = get_git_path()
except Exception:
    parent_dir = os.path.dirname(os.getcwd())
    candidate_parent = os.path.join(parent_dir, "environments", "MinGit", "cmd", "git.exe")
    candidate_local = os.path.join("environments", "MinGit", "cmd", "git.exe")
    if os.path.exists(candidate_parent):
        git_path = candidate_parent
    elif os.path.exists(candidate_local):
        git_path = candidate_local
    else:
        git_path = "git"

logger.info(f"Git path: {git_path}")

# 默认用户信息
_DEFAULT_ACCOUNT = "eridanus"
_DEFAULT_PASSWORD_HASH = "f6074ac37e2f8825367d9ae118a523abf16924a86414242ae921466db1e84583"

user_info = {
    # webUI默认账户密码
    "account": _DEFAULT_ACCOUNT,
    "password": _DEFAULT_PASSWORD_HASH,
    # 机器人好友和群聊数量
    "friends": 0,
    "groups": 0,
}


def _is_default_credentials() -> bool:
    """只要密码仍为初始默认 eridanus，即判定为未修改默认凭据。"""
    return str(user_info.get("password") or "") == _DEFAULT_PASSWORD_HASH


def _load_user_info_from_disk():
    """从 ./user_info.yaml 加载持久化账号信息，确保独立启动与 start_webui 均读取真实凭据。"""
    try:
        if os.path.isfile("./user_info.yaml"):
            with open("./user_info.yaml", "r", encoding="utf-8") as f:
                yf = create_yaml_parser().load(f) or {}
            if isinstance(yf, dict):
                if yf.get("account"):
                    user_info["account"] = yf["account"]
                if yf.get("password"):
                    user_info["password"] = yf["password"]
                if "friends" in yf:
                    user_info["friends"] = yf["friends"]
                if "groups" in yf:
                    user_info["groups"] = yf["groups"]
    except Exception:
        pass


_load_user_info_from_disk()

# ip白名单，白名单不需要登录，便于不看文档的用户和远程开发调试使用
# 出于安全考虑，release不再使用,仅用于调试
ip_whitelist = []
# ip_whitelist = ["127.0.0.1","192.168.195.128","192.168.195.137","::1"]

# 合法的消息事件，其余不储存进数据库。
valid_message_actions = ['send_group_forward_msg', 'send_private_forward_msg', 'send_group_msg', 'send_private_msg', 'upload_group_file', 'upload_private_file', 'get_msg']

# 用户信息文件
user_file = "./user_info.yaml"

yaml_save_lock = threading.Lock()

# 会话信息字典（token跟expires），持久化到 data/webui_sessions.json 防止重启后远程桌宠全部掉登录
AUTH_SESSIONS_FILE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "webui_sessions.json"))
_auth_sessions_lock = threading.Lock()


def _load_auth_sessions() -> dict:
    now = int(time.time())
    try:
        if os.path.exists(AUTH_SESSIONS_FILE):
            with open(AUTH_SESSIONS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                return {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float)) and int(v) > now}
    except Exception:
        pass
    return {}


def _save_auth_sessions():
    now = int(time.time())
    with _auth_sessions_lock:
        valid = {str(k): int(v) for k, v in list(auth_info.items()) if isinstance(v, (int, float)) and int(v) > now}
        auth_info.clear()
        auth_info.update(valid)
        try:
            os.makedirs(os.path.dirname(AUTH_SESSIONS_FILE), exist_ok=True)
            tmp = AUTH_SESSIONS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(valid, f)
            os.replace(tmp, AUTH_SESSIONS_FILE)
        except Exception:
            pass


auth_info = _load_auth_sessions()

# 会话有效时长，秒数为单位
auth_duration = 720000
# 可用的git源（首选 GitHub 官方源，其次 GitCode 镜像源，与 tool.py 保持单一真源同步）
_DEFAULT_REPO_SOURCES = [
    "https://github.com/AOrbitron/Eridanus.git",
    "https://gitcode.com/faasf/Eridanus.git",
    "https://github.akams.cn/https://github.com/AOrbitron/Eridanus.git",
    "https://mirror.ghproxy.com/https://github.com/AOrbitron/Eridanus.git",
    "https://ghfast.top/https://github.com/AOrbitron/Eridanus.git",
    "https://gh.llkk.cc/https://github.com/AOrbitron/Eridanus.git",
]
try:
    from tool import SOURCES as REPO_SOURCES
except Exception:
    REPO_SOURCES = list(_DEFAULT_REPO_SOURCES)


# 配置文件路径
def get_plugin_description(plugin_dir):
    init_file = os.path.join(plugin_dir, '__init__.py')
    if not os.path.exists(init_file):
        return None
    spec = importlib.util.spec_from_file_location("plugin_init", init_file)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        return getattr(module, 'plugin_description', None)
    except Exception:
        return None


def build_yaml_file_map(run_dir):
    yaml_map = {}
    run_dir = os.path.abspath(run_dir)
    for root, _, files in os.walk(run_dir):
        for file in files:
            if not file.endswith('.yaml'):
                continue
            # 如果文件名包含"基础配置.menu"则跳过
            # if "menu.yaml" in file:
                # continue
            abs_path = os.path.join(root, file)
            rel_path = os.path.relpath(abs_path, run_dir).replace("\\", "/")
            parts = rel_path.split("/")
            if len(parts) < 2:
                continue  # 不处理 run 目录下直接放的文件
            plugin_dir = os.path.join(run_dir, parts[0])
            plugin_desc = get_plugin_description(plugin_dir)
            if not plugin_desc:
                continue  # 没有 plugin_description 就跳过
            filename = os.path.splitext(parts[-1])[0]
            key = f"{plugin_desc}.{filename}"
            yaml_map[key] = abs_path
    return yaml_map


RUN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'run'))
YAML_FILES = build_yaml_file_map(RUN_DIR)
YAML_FILES.pop("定时任务.sheduled_tasks_push_groups_ordinary", None)

# 指定前置顺序
priority_keys = [
    "基础配置.basic_config",
    "core_reply 新版ai对话.config",
    "tts_v2.config",
    "core_reply 新版ai对话.rag",
    "core_reply 新版ai对话.proactive",
    "core_reply 新版ai对话.trigger_filter",
    "ai绘画.config",
    "qq空间.config",
    "live2d",
]

# 重新排序
ordered_yaml_files = {}

for key in priority_keys:
    if key in YAML_FILES:
        ordered_yaml_files[key] = YAML_FILES.pop(key)

# 剩余保持原有顺序
ordered_yaml_files.update(YAML_FILES)

YAML_FILES = ordered_yaml_files

#print(YAML_FILES)

def create_yaml_parser():
    """每次操作独立解析，避免多线程共用 ruamel.yaml 的内部状态。"""
    parser = YAML()
    parser.preserve_quotes = True
    return parser

"""
读取配置
"""

"""
新旧数据合并
"""


def merge_dicts(old, new):
    """
    递归合并旧数据和新数据。
    """
    for k, v in old.items():
        logger.server(
            f"处理 key: {k}, old value: {v} old type: {type(v)}, new value: {new.get(k)} new type: {type(new.get(k))}")
        # 如果值是一个字典，并且键在新的yaml文件中，那么我们就递归地更新键值对
        if isinstance(v, dict) and k in new and isinstance(new[k], dict):
            merge_dicts(v, new[k])
        # 如果值是列表，且新旧值都是列表，则合并并去重
        elif isinstance(v, list) and k in new and isinstance(new[k], list):
            # 合并列表并去重，保留旧列表顺序
            new[k] = [item for item in v if v is not None]
        elif k in new and type(v) != type(new[k]):

            if isinstance(new[k], DoubleQuotedScalarString) or isinstance(new[k], SingleQuotedScalarString):
                v = str(v)
                new[k] = v
            elif isinstance(new[k], ScalarInt) or isinstance(v, ScalarInt):
                v = int(v)
                new[k] = v
            else:
                logger.server(f"类型冲突 key: {k}, old value type: {type(v)}, new value type: {type(new[k])}")
                logger.warning(f"旧值: {v}, 新值: {new[k]} 直接覆盖")
                new[k] = v
        # 如果键在新的yaml文件中且类型一致，则更新值
        elif k in new:
            # logger.server(f"更新 key: {k}, old value: {v}, new value: {new[k]}")
            new[k] = v
        # 如果键不在新的yaml中，直接添加
        # else:
        #     logger.server(f"移除键 key: {k}, value: {v}")


def conflict_file_dealer(old_data: dict, file_new='new_aiReply.yaml'):
    try:
        yaml = create_yaml_parser()
        logger.info(f"冲突文件处理: {file_new}")
    
        old_data_yaml_str = StringIO()
        yaml.dump(old_data, old_data_yaml_str)
        old_data_yaml_str.seek(0)  # 将光标移到字符串开头，以便后续读取
    
        # 将 YAML 字符串加载回 ruamel.yaml 对象
        old_data = yaml.load(old_data_yaml_str)
        # 加载新的YAML文件
        with open(file_new, 'r', encoding="utf-8") as file:
            new_data = yaml.load(file)
    
        # 遍历旧的YAML数据并更新新的YAML数据中的相应值
        merge_dicts(old_data, new_data)
    
        # 把新的YAML数据保存到新的文件中，保留注释
        with open(file_new, 'w', encoding="utf-8") as file:
            yaml.dump(new_data, file)
        return True
    except Exception as e:
        logger.error(f"冲突文件处理失败: {e}")
        return False


def extract_comments(data, path="", comments_dict=None):
    if comments_dict is None:
        comments_dict = {}

    if isinstance(data, comments.CommentedMap):
        for key, value in data.items():
            new_path = f"{path}.{key}" if path else key
            # 提取行尾注释
            if key in data.ca.items and data.ca.items[key][2]:
                comment = data.ca.items[key][2].value.strip("# \n")
                comments_dict[new_path] = comment
            # 递归处理子节点
            extract_comments(value, new_path, comments_dict)

    elif isinstance(data, comments.CommentedSeq):
        for index, item in enumerate(data):
            new_path = f"{path}[{index}]"
            # 序列整体注释（如果存在）
            if data.ca.comment and data.ca.comment[0]:
                comments_dict[path] = data.ca.comment[0].value.strip("# \n")
            # 递归处理子节点
            extract_comments(item, new_path, comments_dict)

    return comments_dict


def extract_key_order(data, path="", order_dict=None):
    if order_dict is None:
        order_dict = {}

    if isinstance(data, comments.CommentedMap):
        order_dict[path] = list(data.keys())  # 记录当前层级 key 的顺序
        for key, value in data.items():
            new_path = f"{path}.{key}" if path else key
            extract_key_order(value, new_path, order_dict)

    elif isinstance(data, comments.CommentedSeq):
        # 对于序列，记录其位置
        for index, item in enumerate(data):
            new_path = f"{path}[{index}]"
            extract_key_order(item, new_path, order_dict)

    return order_dict


def load_yaml_with_comments(file_path):
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = create_yaml_parser().load(f)
        # 提取所有注释
        order = extract_key_order(data)
        comments = extract_comments(data)
        return {"data": data, "comments": comments, "order": order}
    except Exception as e:
        return {"error": str(e)}


def load_yaml(file_path):
    """加载 YAML 文件并返回内容及注释"""
    try:
        return load_yaml_with_comments(file_path)
    except Exception as e:
        return {"error": str(e)}


def save_yaml(file_path, data):
    """将数据保存回 YAML 文件"""

    # logger.server(f"保存文件: {file_path}")
    # logger.server(f"数据: {data}")
    return conflict_file_dealer(data["data"], file_path)

def _extract_server_auth_token():
    """提取认证令牌，返回 (token, from_cookie)。显式 Header/Query 优先于 Cookie，避免过期旧 Cookie 盖掉新令牌。"""
    auth_hdr = str(request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok and tok not in {"null", "undefined"}:
            return tok, False
    for cand in (request.headers.get("X-Auth-Token"), request.args.get("auth_token")):
        tok = str(cand or "").strip()
        if tok and tok not in {"null", "undefined"}:
            return tok, False
    cookie_tok = request.cookies.get("auth_token") or ""
    if cookie_tok and cookie_tok not in {"null", "undefined"}:
        return cookie_tok, True
    return "", False


# 鉴权
def auth(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        #白名单直接放行
        # print(request.remote_addr)
        if request.remote_addr in ip_whitelist:
            return func(*args, **kwargs)
        global auth_info
        recv_token, _ = _extract_server_auth_token()
        try:
            if auth_info[recv_token] < int(time.time()):  # 如果存在token且过期
                return jsonify({"error": "Unauthorized"}), 401
        except:  # 不存在token
            return jsonify({"error": "Unauthorized"}), 401
        return func(*args, **kwargs)
    return wrapper

def _disable_cache(response):
    """让动态接口和 index.html 始终获取最新内容。"""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.before_request
def guard_cors_and_high_privilege():
    """处理受控 CORS 预检、跨站写请求防护，并在默认密码下锁定 WebQQ / CLI 高权限接口。"""
    origin = (request.headers.get("Origin") or "").strip()
    if request.method == "OPTIONS":
        if not origin or _is_allowed_origin(origin):
            return make_response("", 204)
        if request.path.startswith("/live2dchat/") and (origin == "file://" or origin.startswith("file://")):
            return make_response("", 204)
        return make_response("", 403)

    if request.method not in ("GET", "HEAD", "OPTIONS") and request.path.startswith("/api/"):
        sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site" and (not origin or not _is_allowed_origin(origin)):
            return jsonify({"error": "Cross-site request blocked"}), 403

    """若仍使用默认密码 eridanus，后端直接锁定 WebQQ / CLI 工作台高权限接口，防止暴露公网被直接调用。"""
    if (request.path.startswith("/api/webqq/") or request.path.startswith("/api/cli/")) and _is_default_credentials():
        return jsonify({
            "error": "检测到当前仍在使用默认 WebUI 密码，出于安全保护已暂停 WebQQ / CLI 高权限接口，请先修改账户密码",
            "code": "DEFAULT_CREDENTIALS_BLOCKED",
        }), 428


@app.after_request
def set_cache_headers(response):
    """应用受控 CORS 响应头、防 MIME 嗅探头，以及静态资源/动态 API 缓存策略。"""
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if _is_allowed_origin(origin):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Auth-Token, X-Live2D-Token"
            response.headers.add("Vary", "Origin")
        elif request.path.startswith("/live2dchat/") and (origin == "file://" or origin.startswith("file://")):
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Auth-Token, X-Live2D-Token"

    path = request.path
    if path.startswith("/api/"):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if path.startswith("/api/fonts/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers.pop("Pragma", None)
        response.headers.pop("Expires", None)
        return response
    if path.startswith("/api/") or path in {"/api", "/", "/index.html"}:
        return _disable_cache(response)

    if request.endpoint == "static":
        response.headers["Cache-Control"] = (
            f"public, max-age={STATIC_CACHE_SECONDS}, immutable"
        )
        response.headers.pop("Pragma", None)
        response.headers.pop("Expires", None)
    return response

@app.route("/api/load/<path:filename>", methods=["GET"])
@auth
def load_file(filename):
    """加载指定的 YAML 文件"""
    if filename not in YAML_FILES:
        return jsonify({"error": "文件名错误"})

    file_path = YAML_FILES[filename]
    if not os.path.exists(file_path):
        return jsonify({"error": "文件不存在"})

    data_with_comments = load_yaml(file_path)
    rtd = jsonify(data_with_comments)

    return rtd


@app.route("/api/save/<path:filename>", methods=["POST"])
@auth
def save_file(filename):
    """接收前端数据并保存到 YAML 文件"""
    if not yaml_save_lock.acquire(blocking=False):
        return jsonify({"error": "操作过快！"})
    try:
        if filename not in YAML_FILES:
            return jsonify({"error": "文件名错误"})

        file_path = YAML_FILES[filename]
        if not os.path.exists(file_path):
            return jsonify({"error": "文件不存在"})

        data = request.get_json()  # 获取前端发送的 JSON 数据
        if not isinstance(data, dict) or "data" not in data:
            return jsonify({"error": "无效数据"})

        if save_yaml(file_path, data):
            return jsonify({"message": "文件保存成功"})
        return jsonify({"error": "文件保存失败"})
    finally:
        yaml_save_lock.release()


@app.route("/api/sources", methods=["GET"])
@auth
def list_sources():
    """列出所有可用的git源"""
    return jsonify(list(REPO_SOURCES))


@app.route("/api/files", methods=["GET"])
@auth
def list_files():
    """列出所有可用的 YAML 文件"""
    return jsonify({"files": list(YAML_FILES.keys())})


def search_yaml_content(search_key):
    """在所有YAML文件中搜索指定的键名"""
    # 构建索引字典
    index_dict = {}
    for filename, file_path in YAML_FILES.items():
        try:
            # 加载YAML文件
            with open(file_path, 'r', encoding='utf-8') as f:
                yaml_data = create_yaml_parser().load(f)
            
            # 递归搜索键名
            def search_in_dict(d, path=""):
                results = []
                for key, value in d.items():
                    current_path = f"{path}.{key}" if path else key
                    
                    # 如果键是字符串且匹配搜索词
                    if isinstance(key, str) and search_key.lower() in key.lower():
                        results.append({
                            "file": filename,
                            "path": current_path,
                            "value": value
                        })
                    
                    # 如果值是字典，递归搜索
                    if isinstance(value, dict):
                        results.extend(search_in_dict(value, current_path))
                    
                return results
            
            # 在当前文件中搜索
            if isinstance(yaml_data, dict):
                matches = search_in_dict(yaml_data)
                if matches:
                    index_dict[filename] = matches
                    
        except Exception as e:
            logger.error(f"处理文件 {filename} 时出错: {str(e)}")
            continue
    
    # 构建结果列表
    result_list = []
    for filename, matches in index_dict.items():
        for match in matches:
            result_list.append({
                "file": filename,
                "path": match["path"],
                "value": match["value"]
            })
    
    return result_list


@app.route("/api/search_yaml", methods=["POST"])
@auth
def search_yaml_keys():
    """根据键名搜索YAML文件内容"""
    try:
        # 获取请求数据
        data = request.get_json()
        search_key = data.get("search")
        
        if not search_key:
            return jsonify({"error": "搜索键名不能为空"})
        
        # 搜索YAML内容
        result_list = search_yaml_content(search_key)
        
        return jsonify({"results": result_list})
        
    except Exception as e:
        logger.error(f"搜索YAML键名时出错: {str(e)}")
        return jsonify({"error": f"搜索时出错: {str(e)}"})


@app.route("/api/functions/list", methods=["GET"])
@auth
def list_functions():
    """列出所有插件声明的函数及启用状态（供函数管理界面使用）"""
    try:
        return jsonify({"plugins": list_all_functions()})
    except Exception as e:
        logger.error(f"列出函数失败: {e}")
        return jsonify({"error": f"列出函数失败: {e}"})


@app.route("/api/functions/save", methods=["POST"])
@auth
def save_functions():
    """保存被禁用的函数名列表。body: {"disabled": ["name", ...]}"""
    data = request.get_json(silent=True) or {}
    disabled = data.get("disabled", [])
    if not isinstance(disabled, list) or not all(isinstance(x, str) for x in disabled):
        return jsonify({"error": "disabled 必须是字符串列表"})
    try:
        save_disabled(disabled)
        return jsonify({"message": "保存成功"})
    except Exception as e:
        logger.error(f"保存函数开关失败: {e}")
        return jsonify({"error": f"保存失败: {e}"})


@app.route("/api/skills/list", methods=["GET"])
@auth
def list_skills():
    """列出所有 skill 包及启用状态（供功能管理界面使用）"""
    try:
        return jsonify({"skills": list_all_skills()})
    except Exception as e:
        logger.error(f"列出 skill 失败: {e}")
        return jsonify({"error": f"列出 skill 失败: {e}"})


@app.route("/api/skills/save", methods=["POST"])
@auth
def save_skills():
    """保存被禁用的 skill 名列表。body: {"disabled": ["name", ...]}"""
    data = request.get_json(silent=True) or {}
    disabled = data.get("disabled", [])
    if not isinstance(disabled, list) or not all(isinstance(x, str) for x in disabled):
        return jsonify({"error": "disabled 必须是字符串列表"})
    try:
        save_disabled_skills(disabled)
        return jsonify({"message": "保存成功"})
    except Exception as e:
        logger.error(f"保存 skill 开关失败: {e}")
        return jsonify({"error": f"保存失败: {e}"})


@app.route("/api/pull", methods=["POST"])
@auth
def pull_eridanus():
    """从仓库拉取eridanus(未完成)"""
    return jsonify({"message": "success"})


_SAFE_GIT_URL_RE = re.compile(
    r"^https://[A-Za-z0-9._-]+(?::\d+)?(?:/[A-Za-z0-9._~/%+-]+)+(?:\.git)?$"
)


def _is_valid_clone_source(source_url: str) -> bool:
    s = str(source_url or "").strip()
    if not s or s.startswith("-") or any(ch.isspace() for ch in s):
        return False
    if s in REPO_SOURCES:
        return True
    if ".." in s or any(ch in s for ch in (";", "|", "&", "`", "$", "<", ">", "'", '"', "\\", "\n", "\r", "\x00")):
        return False
    return bool(_SAFE_GIT_URL_RE.match(s))


@app.route("/api/clone", methods=["POST"])
@auth
def clone_source():
    data = request.get_json(silent=True) or {}
    source_url = str(data.get("source") or "").strip()

    if not source_url:
        return jsonify({"error": "Missing source URL"}), 400
    if not _is_valid_clone_source(source_url):
        return jsonify({"error": "非法或不受信任的仓库地址"}), 400
    if os.path.exists("Eridanus"):
        return jsonify({"error": "Eridanus already exists。请删除现有Eridanus后再尝试克隆"}), 400

    logger.server(f"开始克隆: {source_url}")
    try:
        proc = subprocess.run(
            [git_path, "clone", "--depth", "1", "--", source_url],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "git clone failed").strip()[:400]
            return jsonify({"error": f"克隆失败: {err_msg}"}), 500
    except subprocess.TimeoutExpired:
        return jsonify({"error": "克隆超时，请检查网络连接或更换镜像源"}), 504
    except Exception as e:
        return jsonify({"error": f"克隆执行异常: {e}"}), 500

    return jsonify({"message": f"开始部署 {source_url}"})


# 登录api
@app.route("/api/login", methods=['POST'])
def login():
    global auth_info
    global auth_duration
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid payload"}), 400

    client_ip = _get_login_client_ip()
    now = time.time()
    with _login_rate_lock:
        recent = [t for t in _login_failures.get(client_ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
        if recent:
            _login_failures[client_ip] = recent
        else:
            _login_failures.pop(client_ip, None)
        if len(recent) >= _LOGIN_MAX_ATTEMPTS:
            retry_after = max(1, int(_LOGIN_WINDOW_SECONDS - (now - recent[0])))
            logger.warning(f"WebUI登录触发频控封禁 - {client_ip} (剩余 {retry_after}s)")
            resp = make_response(jsonify({"error": f"登录失败次数过多，请 {retry_after} 秒后再试"}), 429)
            resp.headers["Retry-After"] = str(retry_after)
            return resp

    recv_account = str(data.get("account") or "")
    recv_password = str(data.get("password") or "")
    acc_ok = hmac.compare_digest(recv_account.encode("utf-8"), str(user_info.get("account") or "").encode("utf-8"))
    pwd_ok = hmac.compare_digest(recv_password.encode("utf-8"), str(user_info.get("password") or "").encode("utf-8"))

    if acc_ok and pwd_ok:
        with _login_rate_lock:
            _login_failures.pop(client_ip, None)
        logger.server(f"WebUI登录 - {client_ip}")
        auth_token = Fernet.generate_key().decode()  # 生成token
        auth_expires = int(time.time() + auth_duration)  # 生成过期时间
        auth_info[auth_token] = auth_expires  # 加入字典
        _save_auth_sessions()
        is_secure = (
            request.is_secure
            or str(request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"
        )
        resp = make_response(jsonify({
            "message": "登录成功",
            "auth_token": auth_token,
            "must_change_password": _is_default_credentials(),
        }))
        resp.set_cookie("auth_token", auth_token, httponly=True, samesite="Lax", secure=is_secure, path="/")
        resp.set_cookie("auth_expires", str(auth_expires), samesite="Lax", secure=is_secure, path="/")
        return resp
    else:
        with _login_rate_lock:
            _login_failures.setdefault(client_ip, []).append(now)
            if len(_login_failures) > 2048:
                cutoff = now - _LOGIN_WINDOW_SECONDS
                for k in list(_login_failures.keys()):
                    kept = [t for t in _login_failures[k] if t >= cutoff]
                    if kept:
                        _login_failures[k] = kept
                    else:
                        _login_failures.pop(k, None)
        logger.error(f"WebUI登录失败 - {client_ip}")
        return jsonify({"error": "Failed"})


# 登出api
@app.route("/api/logout", methods=['GET', 'POST'])
def logout():
    global auth_info
    recv_token, _ = _extract_server_auth_token()
    try:
        if recv_token and recv_token in auth_info:
            del auth_info[recv_token]
            _save_auth_sessions()
            resp = make_response(jsonify({"message": "退出登录成功"}))
            resp.delete_cookie("auth_token", path="/", samesite="Lax")
            resp.delete_cookie("auth_expires", path="/", samesite="Lax")
            return resp
        resp = make_response(jsonify({"error": "登录信息无效"}))
        resp.delete_cookie("auth_token", path="/", samesite="Lax")
        resp.delete_cookie("auth_expires", path="/", samesite="Lax")
        return resp
    except Exception:
        return jsonify({"error": "登录信息无效"})


# 账户修改
@app.route("/api/profile", methods=['GET', 'POST'])
@auth
def profile():
    global user_info
    global auth_info
    if request.method == 'GET':
        return jsonify({
            "account": user_info['account'],
            "must_change_password": _is_default_credentials(),
            "is_default_account": user_info.get("account") == _DEFAULT_ACCOUNT,
        })
    elif request.method == 'POST':
        data = request.get_json() or {}
        next_account = str(data.get("account") or "").strip()
        next_password = str(data.get("password") or "").strip()

        if _is_default_credentials() and not next_password:
            return jsonify({"error": "当前仍为默认密码，请务必设置新密码"}), 400
        if next_password and next_password == _DEFAULT_PASSWORD_HASH:
            return jsonify({"error": "新密码不能继续使用默认密码 eridanus"}), 400

        changed = False
        if next_account:
            user_info["account"] = next_account
            changed = True
        if next_password:
            user_info["password"] = next_password
            changed = True
        if changed:
            with open(user_file, 'w', encoding="utf-8") as file:
                create_yaml_parser().dump(user_info, file)
        auth_info = {}  # 清空登录信息
        _save_auth_sessions()
        return jsonify({"message": "账户信息修改成功，请重新登录"})


# 用户管理
@app.route("/api/usermgr/userList", methods=["GET"])
@auth
def get_users():
    try:
        # 当前页
        current = int(request.args.get("current"))
        # 每页数量
        page_size = int(request.args.get("pageSize"))
        start = (current - 1) * page_size
        end = start + page_size
        sort_by = request.args.get("sortBy")
        sort_order = request.args.get("sortOrder")

        async def fetch_users():
            if request.args.get("user_id"):
                user_id = request.args.get("user_id")
                total_count = await get_users_count(user_id)
                result = await search_users_by_id(user_id, start, end, sort_by, sort_order)
                return total_count, result
            else:
                # 获取用户总数
                total_count = await get_users_count()
                # 获取指定范围的用户
                users = await get_users_range(start, end, sort_by, sort_order)
                return total_count, users

        total_count, users = asyncio.run(fetch_users())

        return jsonify({
            "data": users,
            "total": total_count,
            "success": True,
            "pageSize": page_size,
            "current": current,
        })
    except Exception as e:
        return jsonify({"error": f"获取用户信息失败: {e}"})

# 修改用户信息
@app.route("/api/usermgr/modUser", methods=["POST"])
@auth
def mod_user():
    try:
        data = request.get_json()
        result = asyncio.run(
            update_user(
                user_id = int(data.get("user_id")),
                nickname = data.get("nickname"),
                card = data.get("card"),
                sex = data.get("sex"),
                age = int(data.get("age")),
                city = data.get("city"),
                permission = int(data.get("permission")),
                ai_token_record = int(data.get("ai_token_record")),
                user_portrait = data.get("user_portrait"),
            )
        )
        return jsonify({"message": result })
    except Exception as e:
        return jsonify({"error": f"更新用户信息失败: {e}"})


@app.route("/api/diagnosis", methods=["GET","POST"])
@auth
def diagnosis():
    """日志"""
    try:
        logs_dir = os.path.realpath(os.path.join(BASE_DIR, "..", "log"))
        if request.method == "GET":
            if not os.path.isdir(logs_dir):
                return jsonify({"files": []})
            files = [f for f in os.listdir(logs_dir) if os.path.isfile(os.path.join(logs_dir, f))]
            return jsonify({"files": files})
        elif request.method == "POST":
            data = request.get_json(silent=True) or {}
            filename = str(data.get("file") or "").strip()
            if (
                not filename
                or "\x00" in filename
                or "/" in filename
                or "\\" in filename
                or ".." in filename
                or os.path.basename(filename) != filename
            ):
                return jsonify({"error": "Invalid file path"}), 400
            file_path = os.path.realpath(os.path.join(logs_dir, filename))
            try:
                if os.path.commonpath([file_path, logs_dir]) != logs_dir or file_path == logs_dir:
                    return jsonify({"error": "Invalid file path"}), 400
            except ValueError:
                return jsonify({"error": "Invalid file path"}), 400
            if not os.path.isfile(file_path):
                return jsonify({"error": "File not found"}), 404
            file_size = os.path.getsize(file_path)
            if file_size > 30 * 1024 * 1024:  # 30MB
                return jsonify({"error": f"日志文件过大: {file_size / 1024 / 1024:.2f} MB"}), 413
            return send_file(file_path)
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# 机器人的基本信息
_basic_info_cache = {"ranks": None, "total_users": 0, "ts": 0.0}
try:
    psutil.cpu_percent(interval=None)
except Exception:
    pass


@app.route("/api/dashboard/basicInfo", methods=["GET"])
@auth
def basic_info():
    try:
        system_info_only = request.args.get("systemInfo")
        # 获取系统信息（非阻塞即时采样，避免每次请求硬阻塞 500ms）
        cpu_percent = psutil.cpu_percent(interval=None)
        memory = psutil.virtual_memory()
        disk = psutil.disk_usage('/')
        if system_info_only:
            return jsonify({
                "systemInfo": {
                    "cpuUsage": cpu_percent,
                    "totalMemory": memory.total,
                    "usedMemory": memory.used,
                    "totalDisk": disk.total,
                    "usedDisk": disk.used
                },
            })
        # 获取好友和群聊信息
        with open(user_file, 'r', encoding="utf-8") as file:
            yaml_file = create_yaml_parser().load(file)
            user_info['friends'] = yaml_file['friends']
            user_info['groups'] = yaml_file['groups']

        # 获取排行榜数据（30s 内存缓存，避免并发刷新反复新建事件循环扫表）
        now_m = time.monotonic()
        if _basic_info_cache["ranks"] is not None and (now_m - _basic_info_cache["ts"]) < 30.0:
            token_rank, signin_rank = _basic_info_cache["ranks"]
            total_users = _basic_info_cache["total_users"]
        else:
            async def get_ranks():
                token_rank = await get_users_range(0, 10, "ai_token_record", "DESC")
                signin_rank = await get_user_signed_days()
                total_users = await get_users_count()
                return token_rank, signin_rank, total_users

            token_rank, signin_rank, total_users = asyncio.run(get_ranks())
            _basic_info_cache["ranks"] = (token_rank, signin_rank)
            _basic_info_cache["total_users"] = total_users
            _basic_info_cache["ts"] = now_m

        basic_info = {
            "systemInfo": {
                "cpuUsage": cpu_percent,
                "totalMemory": memory.total,
                "usedMemory": memory.used,
                "totalDisk": disk.total,
                "usedDisk": disk.used
            },
            "botInfo": {
                "totalUsers": total_users,
                "totalFriends": user_info['friends'],
                "totalGroups": user_info['groups']
            },
            "ranks": {
                "tokenRank": token_rank,
                "signInRank": signin_rank
            }
        }
        return jsonify(basic_info)
    except Exception as e:
        return jsonify({"error": f"获取基本信息失败: {e}"})

UPLOAD_FOLDER = os.path.join(BASE_DIR, "chat_files")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 确保目录存在
ALLOWED_EXTENSIONS = {
    'gif', 'png', 'jpg', 'jpeg', 'bmp', 'webp', 'tif', 'tiff', 'heif', 'ico',
    'heic', 'avif', 'jfif', 'zip', 'mp3', 'wav', 'ogg', 'm4a', 'mp4', 'webm',
    'pdf', 'txt', 'md',
}
ALLOWED_MEDIA_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.ico', '.avif', '.jfif',
}
ALLOWED_CHAT_MEDIA_SERVE_EXTS = ALLOWED_MEDIA_EXTENSIONS | {
    '.tif', '.tiff', '.heif', '.heic', '.mp3', '.wav', '.ogg', '.m4a', '.mp4', '.webm', '.silk', '.amr',
}
_CHAT_FILE_ALLOWED_EXTS = ALLOWED_CHAT_MEDIA_SERVE_EXTS | {
    '.flac', '.aac', '.opus', '.mov', '.mkv', '.avi', '.txt', '.md', '.pdf', '.zip', '.7z', '.tar', '.gz', '.image',
}
_CHAT_FILE_INLINE_EXTS = ALLOWED_CHAT_MEDIA_SERVE_EXTS | {'.flac', '.aac', '.opus', '.mov', '.mkv', '.avi'}
_CHAT_FILE_BLOCKED_EXTS = {
    '.yaml', '.yml', '.json', '.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm',
    '.py', '.pyc', '.sh', '.bash', '.bat', '.cmd', '.ps1', '.exe', '.dll', '.so',
    '.env', '.ini', '.cfg', '.conf', '.toml', '.key', '.pem', '.crt', '.p12', '.pfx',
    '.html', '.htm', '.js', '.mjs', '.svg',
}
_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_ANDROID_IMAGE_BYTES = 20 * 1024 * 1024


def _sanitize_upload_filename(raw_name: str) -> str:
    """剥离路径分隔符并清洗非法字符，防止目录穿越与隐藏文件写入。"""
    s = str(raw_name or "").replace("\x00", "").strip()
    if not s:
        return ""
    base = re.split(r"[/\\]", s)[-1].strip()
    base = os.path.basename(base)
    if not base or base in {".", ".."} or base.startswith("."):
        return ""
    safe = re.sub(r"[^\w\-. \u4e00-\u9fff]+", "_", base).strip(" .")
    if not safe or safe in {".", ".."}:
        return ""
    return safe[:180]


def allowed_file(filename):
    return '.' in filename and \
        filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def gen_file_name(filename):
    """
    如果文件存在，加后缀重命名（强制仅保留安全文件名，禁止目录穿越）。
    """
    safe = _sanitize_upload_filename(filename) or "file"
    base_name, extension = os.path.splitext(safe)
    candidate = safe
    i = 1
    while os.path.exists(os.path.join(UPLOAD_FOLDER, candidate)):
        candidate = f"{base_name}_{i}{extension}"
        i += 1
    return candidate


#上传文件
@app.route("/api/chat/uploadFile", methods=["POST"])
@auth
def upload_file():
    try:
        files = request.files.get('file')
        if not files or not files.filename:
            return jsonify({"error": "未提供有效文件"}), 400

        safe_orig = _sanitize_upload_filename(files.filename)
        if not safe_orig or not allowed_file(safe_orig):
            return jsonify({"error": "不支持的文件格式", "files": [{"error": "不支持的文件格式"}]}), 400

        if request.content_length and request.content_length > _MAX_UPLOAD_BYTES:
            return jsonify({"error": "文件体积超出限制（最大 50MB）"}), 413

        filename = gen_file_name(safe_orig)
        mime_type = files.content_type
        upload_root = os.path.realpath(UPLOAD_FOLDER)
        uploaded_file_path = os.path.realpath(os.path.join(upload_root, filename))
        if os.path.commonpath([uploaded_file_path, upload_root]) != upload_root:
            return jsonify({"error": "非法文件路径"}), 400

        files.save(uploaded_file_path)

        return jsonify({"files": [{
                    "name": filename,
                    "type": mime_type,
                    "path": "file://" + uploaded_file_path}]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _resolve_chat_file_path(raw_path: str) -> str:
    """规范化 WebUI/Live2D 聊天文件路径，仅允许访问上传/媒体缓存/临时目录内的安全文件，严禁读取源码、配置与数据库。"""
    p = str(raw_path or "").strip()
    if not p or "\x00" in p:
        return ""
    if p.startswith("file://"):
        parsed = urllib.parse.urlsplit(p)
        raw_unquoted = urllib.parse.unquote(parsed.path or p[7:])
        # 兼容 Windows 两斜杠形式 file://D:/path：urlsplit 会把盘符 D: 解析进 netloc
        if os.name == "nt" and parsed.netloc and len(parsed.netloc) == 2 and parsed.netloc[1] == ":":
            p = parsed.netloc + raw_unquoted
        else:
            p = raw_unquoted
            if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
                p = p[1:]
    repo_root = os.path.realpath(os.path.join(BASE_DIR, ".."))
    cand = os.path.realpath(p if os.path.isabs(p) else os.path.join(repo_root, p))

    ext = os.path.splitext(cand)[1].lower()
    if ext in _CHAT_FILE_BLOCKED_EXTS or ext not in _CHAT_FILE_ALLOWED_EXTS:
        return ""

    allowed_roots = [
        os.path.realpath(UPLOAD_FOLDER),
        os.path.realpath(os.path.join(repo_root, "chat_files")),
        os.path.realpath(os.path.join(repo_root, "temp")),
        os.path.realpath(os.path.join(repo_root, "data", "pictures")),
        os.path.realpath(os.path.join(repo_root, "data", "voice")),
        os.path.realpath(os.path.join(repo_root, "data", "video")),
        os.path.realpath(os.path.join(repo_root, "data", "audio")),
        os.path.realpath(os.path.join(repo_root, "data", "media")),
        os.path.realpath(os.path.join(repo_root, "data", "cache")),
        os.path.realpath(os.path.join(repo_root, "data", "temp")),
        os.path.realpath(tempfile.gettempdir()),
    ]
    for root in allowed_roots:
        try:
            if os.path.commonpath([cand, root]) == root and cand != root:
                return cand
        except ValueError:
            continue
    return ""


# webui对话需要保存聊天记录，从缓存文件夹归纳到聊天文件文件夹并支持跨设备 HTTP 下载
@app.route("/api/chat/file", methods=["GET"])
@auth
def get_file():
    try:
        origin_file_path = request.args.get("path", "")
        file_name = request.args.get("name", "")
        as_att = request.args.get("download", "") in {"1", "true", "yes"}
        upload_abs = os.path.realpath(UPLOAD_FOLDER)

        def _send_safe_file(fpath: str, dl_name: str):
            ext = os.path.splitext(fpath)[1].lower()
            if ext in _CHAT_FILE_BLOCKED_EXTS or ext not in _CHAT_FILE_ALLOWED_EXTS:
                return jsonify({"error": "File type not allowed"}), 403
            force_att = as_att or (ext not in _CHAT_FILE_INLINE_EXTS)
            return send_file(fpath, as_attachment=force_att, download_name=os.path.basename(dl_name) or os.path.basename(fpath))

        if origin_file_path:
            # 1. 先查已归档映射（兼容历史 file:// 键与规范化路径，同时校验路径与扩展名安全边界）
            stored_name = asyncio.run(get_file_storage(origin_file_path))
            if stored_name:
                safe_stored = os.path.basename(str(stored_name))
                stored_path = os.path.realpath(os.path.join(upload_abs, safe_stored))
                try:
                    in_upload = os.path.commonpath([stored_path, upload_abs]) == upload_abs and stored_path != upload_abs
                except ValueError:
                    in_upload = False
                if in_upload and os.path.isfile(stored_path):
                    return _send_safe_file(stored_path, file_name or safe_stored)

            # 2. 解析并校验路径安全边界，归档到 UPLOAD_FOLDER（保留原缓存文件以防并发/重复下载失败）
            resolved_path = _resolve_chat_file_path(origin_file_path)
            if not resolved_path or not os.path.isfile(resolved_path):
                return jsonify({"error": "File not found or access denied"}), 404

            try:
                if os.path.commonpath([resolved_path, upload_abs]) == upload_abs:
                    saved_name = os.path.basename(resolved_path)
                    return _send_safe_file(resolved_path, file_name or saved_name)
            except ValueError:
                pass

            base_name = _sanitize_upload_filename(file_name or os.path.basename(resolved_path)) or "download.bin"
            # 确保落盘后缀与源文件一致，防止伪造危险扩展名
            src_ext = os.path.splitext(resolved_path)[1].lower()
            if os.path.splitext(base_name)[1].lower() != src_ext:
                base_name = os.path.splitext(base_name)[0] + src_ext
            saved_name = gen_file_name(base_name)
            dest_path = os.path.realpath(os.path.join(upload_abs, saved_name))
            if os.path.commonpath([dest_path, upload_abs]) != upload_abs:
                return jsonify({"error": "Access denied"}), 403
            shutil.copy2(resolved_path, dest_path)
            asyncio.run(update_file_storage(origin_file_path, saved_name))
            return _send_safe_file(dest_path, file_name or base_name)

        if file_name:
            safe_name = _sanitize_upload_filename(file_name)
            if not safe_name:
                return jsonify({"error": "Invalid file name"}), 400
            direct_path = os.path.realpath(os.path.join(upload_abs, safe_name))
            try:
                in_upload = os.path.commonpath([direct_path, upload_abs]) == upload_abs and direct_path != upload_abs
            except ValueError:
                in_upload = False
            if in_upload and os.path.isfile(direct_path):
                return _send_safe_file(direct_path, safe_name)
            return jsonify({"error": "File not found"}), 404
        return jsonify({"error": "Missing file path or name"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500

_MUSIC_CARD_ALLOWED_FIELDS = {
    "type", "id", "name", "n", "msg", "br", "num",
    "url", "audio", "title", "content", "image", "singer",
}


# 获取音乐卡片，如果能解决前端请求不发options就不用这个。
@app.route("/api/chat/music", methods=["POST"])
@auth
def get_music():
    try:
        raw = request.get_json(silent=True)
        if not isinstance(raw, dict):
            return jsonify({"error": "无效的请求体，需要 JSON 对象"}), 400

        payload = {}
        for k, v in raw.items():
            if k not in _MUSIC_CARD_ALLOWED_FIELDS:
                continue
            if v is None:
                continue
            if isinstance(v, (bool, int, float)):
                payload[k] = v
            elif isinstance(v, str):
                if len(v) > 512:
                    return jsonify({"error": f"字段 {k} 过长"}), 400
                payload[k] = v
            else:
                return jsonify({"error": f"字段 {k} 类型无效"}), 400

        if not payload:
            return jsonify({"error": "缺少有效的音乐查询参数"}), 400

        response = httpx.post(
            "https://ss.xingzhige.com/music_card/card",  # 赞美源神
            json=payload,
            timeout=15.0,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or not isinstance(result.get("meta"), dict) or "music" not in result["meta"]:
            return jsonify({"error": "上游音乐接口返回格式异常"}), 502
        music_data = result["meta"]["music"]
        return jsonify(music_data)
    except httpx.TimeoutException:
        return jsonify({"error": "音乐卡片上游请求超时"}), 504
    except Exception as e:
        return jsonify({"error": f"请求时出错: {str(e)}"}), 502

# 获取聊天历史记录
@app.route("/api/chat/get_history", methods=["GET"])
@auth
def get_history():
    try:
        start = int(request.args.get("start", 0))
        end = int(request.args.get("end", 200))
        result = asyncio.run(get_msg(start, end))
        return jsonify({"data": result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# 删除历史聊天记录
@app.route("/api/chat/del_history", methods=["POST", "GET"])
@auth
def del_history():
    try:
        body = request.get_json(silent=True) or {}
        msg_id = request.args.get("msg_id") or body.get("msg_id")
        chat_mode = str(request.args.get("chat_mode") or body.get("chat_mode") or "").strip().lower()
        if msg_id:
            asyncio.run(delete_specified_msg(msg_id))
        elif chat_mode in ("private", "group"):
            deleted = asyncio.run(delete_msgs_by_mode(chat_mode))
            return jsonify({"message": f"已清空{('私聊' if chat_mode == 'private' else '群聊模拟')}历史记录（共 {deleted} 条）", "deleted": deleted})
        else:
            asyncio.run(delete_all_msg())
        return jsonify({"message": "删除成功"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# 重启服务器
@app.route("/api/tools/restart", methods=["GET"])
@auth
def restart_server():
    try:
        bot = app.config.get("WEBUI_BOT")
        config = app.config.get("WEBUI_CONFIG")
        receive_task = getattr(bot, "receive_task", None)
        if bot is None or config is None or receive_task is None or receive_task.done():
            return jsonify({"error": "WebUI Bot 尚未就绪，请稍后重试"}), 503

        loop = receive_task.get_loop()
        if not loop.is_running():
            return jsonify({"error": "WebUI Bot 事件循环未运行，请稍后重试"}), 503

        from developTools.event.events import GroupMessageEvent
        from tool import admin_update_system

        master_id = int(config.common_config.basic_config["master"]["id"])
        event = GroupMessageEvent(
            post_type="message",
            sub_type="normal",
            message_type="group",
            message_id=int(time.time() * 1000),
            user_id=master_id,
            group_id=879886836,
            message=[{"type": "text", "data": {"text": "更新并重启服务端"}}],
            raw_message="更新并重启服务端",
            font=14,
            sender={"user_id": master_id, "nickname": "主人", "role": "owner"},
            adapter_source="webui",
            from_secondary=True,
        )

        async def run_update():
            try:
                await admin_update_system(bot, event, config)
            except Exception as exc:
                logger.error(f"WebUI 更新重启任务启动失败: {exc}", exc_info=True)

        # 复用 Bot 的持久事件循环，避免 asyncio.run 在返回时取消后台更新任务。
        asyncio.run_coroutine_threadsafe(run_update(), loop)
        return jsonify({"message": "已提交后台更新任务，更新成功后将自动重启，请留意 WebUI 消息"})
    except Exception as e:
        logger.error(f"WebUI 更新重启请求失败: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# 菜单编辑器
@app.route("/api/menu/load", methods=["GET"])
@auth
def menu_editor():
    """加载菜单的 YAML 文件"""
    file_path = YAML_FILES["基础配置.menu"]
    data_with_comments = load_yaml(file_path)
    rtd = jsonify(data_with_comments["data"]["help_menu"]["content"])
    return rtd

@app.route("/api/menu/update", methods=["POST"])
@auth
def update_menu():
    """更新菜单的 YAML 文件"""
    try:
        data = {"data": {"help_menu": {"content": request.json}}}  # 将收到的数据封装到新字典
        file_path = YAML_FILES["基础配置.menu"]
        result = save_yaml(file_path, data)
        if result:
            return jsonify({"message": "菜单保存成功"})
        else:
            return jsonify({"error": "菜单保存失败"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/tools/export_yaml", methods=["GET"])
@auth
def export_yaml():
    try:
        # 导入tool.py中的export_yaml函数
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from tool import export_yaml as export_yaml_func
        
        # 调用导出函数
        export_yaml_func()
        
        # 创建zip文件名
        timestamp = int(time.time())
        zip_filename = f"yaml_backups_{timestamp}.zip"
        zip_filepath = os.path.join(UPLOAD_FOLDER, zip_filename)
        # 压缩old_yamls文件夹
        with zipfile.ZipFile(zip_filepath, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk("old_yamls"):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.join("old_yamls", os.path.relpath(file_path, "old_yamls"))
                    zipf.write(file_path, arcname)
        # 删除old_yamls文件夹
        shutil.rmtree("old_yamls")
        
        # 储存文件信息到数据库
        asyncio.run(update_file_storage(zip_filename,zip_filename))
        
        return jsonify({"message": "导出成功", "file": zip_filename})
    except Exception as e:
        return jsonify({"error": str(e)})

@app.route("/api/tools/import_yaml", methods=["POST"])
@auth
def import_yaml():
    extract_path = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    target_root = os.path.realpath(os.path.join(extract_path, "old_yamls"))
    extracted_dir = False
    try:
        data = request.get_json(silent=True) or {}
        raw_zip_name = str(data.get("file") or "").strip()

        if (
            not raw_zip_name
            or "\x00" in raw_zip_name
            or "/" in raw_zip_name
            or "\\" in raw_zip_name
            or ".." in raw_zip_name
            or os.path.basename(raw_zip_name) != raw_zip_name
            or not raw_zip_name.lower().endswith(".zip")
        ):
            return jsonify({"error": "非法压缩包文件名"}), 400

        upload_root = os.path.realpath(UPLOAD_FOLDER)
        zip_filepath = os.path.realpath(os.path.join(upload_root, raw_zip_name))
        if os.path.commonpath([zip_filepath, upload_root]) != upload_root or not os.path.isfile(zip_filepath):
            return jsonify({"error": "文件不存在或路径非法"}), 404

        with zipfile.ZipFile(zip_filepath, 'r') as zip_ref:
            infos = zip_ref.infolist()
            if not infos or len(infos) > 1000:
                raise ValueError("压缩包条目数量异常")

            total_uncompressed = 0
            validated_members = []
            for info in infos:
                # 拒绝符号链接
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ValueError(f"压缩包包含不安全的符号链接: {info.filename}")

                member_norm = info.filename.replace("\\", "/")
                if member_norm.startswith("/") or os.path.isabs(info.filename):
                    raise ValueError(f"压缩包包含非法绝对路径: {info.filename}")

                parts = [p for p in member_norm.split("/") if p]
                if not parts or parts[0] != "old_yamls" or any(p in {".", ".."} or ":" in p for p in parts):
                    raise ValueError(f"压缩包路径越界或目录结构有误: {info.filename}")

                dest = os.path.realpath(os.path.join(extract_path, *parts))
                if os.path.commonpath([dest, target_root]) != target_root:
                    raise ValueError(f"压缩包包含 Zip Slip 路径穿越: {info.filename}")

                if not info.is_dir():
                    fname = parts[-1].lower()
                    if not (fname.endswith((".yaml", ".yml")) or fname == "function_control.json"):
                        raise ValueError(f"压缩包包含不允许的文件类型: {info.filename}")
                    total_uncompressed += max(0, int(info.file_size or 0))
                    if total_uncompressed > 50 * 1024 * 1024:
                        raise ValueError("压缩包解压体积超出限制（最大 50MB）")

                validated_members.append((info, dest))

            # 全部校验通过后，逐个流式写入，严禁使用 extractall
            if os.path.exists(target_root):
                shutil.rmtree(target_root)
            os.makedirs(target_root, exist_ok=True)
            extracted_dir = True

            for info, dest in validated_members:
                if info.is_dir():
                    os.makedirs(dest, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with zip_ref.open(info, "r") as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)

        # 导入tool.py中的import_yaml函数
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from tool import import_yaml as import_yaml_func

        # 调用导入函数
        import_yaml_func()

        return jsonify({"message": "导入成功"})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if extracted_dir and os.path.isdir(target_root):
            try:
                shutil.rmtree(target_root)
            except Exception:
                pass

# 首页入口交给 React 前端处理
@app.route("/", methods=["GET"])
def serve_root():
    response = send_from_directory(app.static_folder, 'index.html')
    return _disable_cache(response)

# API 返回 JSON 404，其余路由交给 React 前端处理。
@app.errorhandler(404)
def index(e):
    if request.path == "/api" or request.path.startswith("/api/"):
        return jsonify({"error": "API 不存在"}), 404
    if request.path.startswith("/live2dchat/"):
        return jsonify({"error": "API 不存在"}), 404
    response = send_from_directory(app.static_folder, 'index.html')
    return _disable_cache(response)

clients = set()

# WebSocket路由

# ==========================================
# Android 客户端 / 统一中转接口与图床缓存
# ==========================================
android_pending_events = {}       # user_id -> threading.Event
android_pending_responses = {}    # user_id -> reply_data dict {"reply": str, "images": list}

def clean_expired_chat_files(days=3):
    """清理 chat_files 中超过指定天数(默认3天)的过期临时图片文件"""
    try:
        if not os.path.exists(UPLOAD_FOLDER):
            return
        now = time.time()
        expire_seconds = days * 86400
        removed_count = 0
        for fname in os.listdir(UPLOAD_FOLDER):
            fpath = os.path.join(UPLOAD_FOLDER, fname)
            if os.path.isfile(fpath):
                try:
                    mtime = os.path.getmtime(fpath)
                    if (now - mtime) > expire_seconds:
                        os.remove(fpath)
                        removed_count += 1
                except Exception:
                    pass
        if removed_count > 0:
            logger.server(f"[FileCache] 清理了 {removed_count} 个超过 {days} 天的过期临时文件")
    except Exception as e:
        logger.warning(f"[FileCache] 清理过期文件失败: {e}")

def _start_file_cleanup_thread():
    """后台定时清理线程，每 12 小时清理一次超过 3 天的文件"""
    def _loop():
        while True:
            try:
                clean_expired_chat_files(days=3)
            except Exception:
                pass
            time.sleep(43200)  # 12 小时
    t = threading.Thread(target=_loop, daemon=True, name="FileCleanupThread")
    t.start()

# 启动定时清理线程
_start_file_cleanup_thread()

def cache_local_image_for_remote(img_path_or_url):
    """
    ?????? file:// ????? WebUI ???? chat_files/
    ?? Android App ????????? /api/chat/media/<filename> ????
    """
    if not img_path_or_url or not isinstance(img_path_or_url, str):
        return img_path_or_url

    clean_str = img_path_or_url.strip()
    if clean_str.startswith("/api/chat/media/"):
        return clean_str
    if clean_str.startswith("http://") or clean_str.startswith("https://") or clean_str.startswith("base64://"):
        return clean_str

    resolved_path = _resolve_chat_file_path(clean_str)
    if resolved_path and os.path.isfile(resolved_path):
        try:
            ext = os.path.splitext(resolved_path)[1].lower()
            if ext not in ALLOWED_MEDIA_EXTENSIONS:
                return clean_str
            with open(resolved_path, "rb") as rf:
                file_bytes = rf.read(_MAX_ANDROID_IMAGE_BYTES + 1)
            if len(file_bytes) > _MAX_ANDROID_IMAGE_BYTES:
                return clean_str
            fmd5 = hashlib.md5(file_bytes).hexdigest()[:16]
            dest_name = f"cached_{fmd5}{ext}"
            dest_path = os.path.join(UPLOAD_FOLDER, dest_name)
            if not os.path.exists(dest_path):
                with open(dest_path, "wb") as wf:
                    wf.write(file_bytes)
            return f"/api/chat/media/{dest_name}"
        except Exception as e:
            logger.warning(f"[cache_local_image] 缓存本地图片失败 {resolved_path}: {e}")
            return clean_str
    return clean_str

def extract_onebot_text(message):
    """提取 OneBot 文本消息/过滤图片占位符与 CQ 码"""
    if not message:
        return ""
    def _clean(t):
        s = re.sub(r'\[CQ:[^\]]+\]', '', str(t))
        s = re.sub(r'\[图片\]t=[0-9.]*', '', s)
        return s
    if isinstance(message, str):
        return _clean(message).strip()
    if isinstance(message, list):
        texts = []
        for item in message:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    texts.append(_clean(item.get("data", {}).get("text", "")))
            elif isinstance(item, str):
                texts.append(_clean(item))
        return "".join(texts).strip()
    return _clean(str(message)).strip()

def extract_onebot_images(message):
    """提取并缓存 OneBot 消息列表/CQ码中的图片路径为公开可访问URL"""
    images = []
    if not message:
        return images
    img_pattern = r'\[CQ:image,[^\]]*?(?:file|url)=([^,\]]+)'
    if isinstance(message, str):
        for m in re.finditer(img_pattern, message):
            f_val = m.group(1).strip()
            if f_val:
                cached = cache_local_image_for_remote(f_val)
                if cached not in images:
                    images.append(cached)
    elif isinstance(message, list):
        for item in message:
            if isinstance(item, dict) and item.get("type") == "image":
                f_info = item.get("data", {}).get("file") or item.get("data", {}).get("url")
                if f_info:
                    cached_url = cache_local_image_for_remote(f_info)
                    if cached_url not in images:
                        images.append(cached_url)
            elif isinstance(item, str):
                for m in re.finditer(img_pattern, item):
                    f_val = m.group(1).strip()
                    if f_val:
                        cached = cache_local_image_for_remote(f_val)
                        if cached not in images:
                            images.append(cached)
    return images

_PRIVATE_MESSAGE_ACTIONS = {"send_private_msg", "send_private_forward_msg", "upload_private_file"}
_chat_db_id_lock = threading.Lock()
_last_chat_db_id = 0


def _next_chat_db_id() -> int:
    """生成单调递增的毫秒主键，防止多段消息同毫秒写入互相覆盖。"""
    global _last_chat_db_id
    with _chat_db_id_lock:
        now_ms = int(time.time() * 1000)
        if now_ms <= _last_chat_db_id:
            now_ms = _last_chat_db_id + 1
        _last_chat_db_id = now_ms
        return now_ms


def _infer_chat_record_mode(item_data: dict) -> str:
    """推断历史记录所属模式（private / group），兼容旧版未带 chat_mode 字段的记录。"""
    if not isinstance(item_data, dict):
        return "group"
    explicit = str(item_data.get("chat_mode") or "").strip().lower()
    if explicit in ("private", "group"):
        return explicit
    msg_obj = item_data.get("message")
    if isinstance(msg_obj, dict):
        act = str(msg_obj.get("action") or "").strip().lower()
        if act in _PRIVATE_MESSAGE_ACTIONS:
            return "private"
        if act in ("send_group_msg", "send_group_forward_msg", "upload_group_file"):
            return "group"
    return "group"


def _extract_action_text_and_images(msg_obj: dict) -> tuple[str, list]:
    """统一从 OneBot Action（普通消息 / 合并转发 / 文件上传）提取文本与图片列表。"""
    if not isinstance(msg_obj, dict):
        return extract_onebot_text(msg_obj), extract_onebot_images(msg_obj)
    action = str(msg_obj.get("action") or "").strip().lower()
    params = msg_obj.get("params") if isinstance(msg_obj.get("params"), dict) else {}

    if action in ("send_private_forward_msg", "send_group_forward_msg"):
        texts = []
        images = []
        for node in params.get("messages") or []:
            if not isinstance(node, dict):
                continue
            content = (node.get("data") or {}).get("content") if isinstance(node.get("data"), dict) else node.get("content")
            t = extract_onebot_text(content)
            if t:
                texts.append(t)
            for img in extract_onebot_images(content):
                if img not in images:
                    images.append(img)
        return "\n\n".join(texts).strip(), images

    if action in ("upload_private_file", "upload_group_file"):
        fname = str(params.get("name") or params.get("file_name") or os.path.basename(str(params.get("file") or "")) or "文件").strip()
        return f"[文件] {fname}", []

    raw_msg = params.get("message", "")
    return extract_onebot_text(raw_msg), extract_onebot_images(raw_msg)


def get_webui_auth_token():
    """读取 basic_config.yaml 中的 webui.auth_token 鉴权密钥"""
    try:
        webui_cfg = _read_basic_config_dict().get("webui") or {}
        if isinstance(webui_cfg, dict):
            return str(webui_cfg.get("auth_token", "")).strip()
    except Exception as e:
        logger.warning(f"[Auth] 读取 WebUI auth_token 异常: {e}")
    return ""


def verify_external_request_auth():
    """
    严格检查外部请求鉴权（供 /api/android/* 与 /api/chat/media/* 使用）：
    1. 若携带有效且匹配的 basic_config.yaml webui.auth_token（常量时间比对），放行
    2. 若携带未过期的 WebUI 登录会话 auth_token（Header / Query / Cookie / JSON），放行
    3. 若未携带任何 Token，仅放行无反代转发且非跨站来源的本机回环直连请求；
       当 auth_token 为空时，绝不放行来自公网/外部 IP 的无鉴权访问！
    """
    configured_token = get_webui_auth_token()

    auth_hdr = str(request.headers.get("Authorization") or "").strip()
    bearer_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    recv_token = (
        str(request.headers.get("X-Auth-Token") or "").strip()
        or bearer_tok
        or str(request.args.get("auth_token") or "").strip()
        or str(request.args.get("token") or "").strip()
        or str(request.cookies.get("auth_token") or "").strip()
    )
    if recv_token in {"null", "undefined"}:
        recv_token = ""

    if not recv_token and request.is_json:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict):
            recv_token = str(data.get("auth_token", "")).strip()

    if configured_token and recv_token and hmac.compare_digest(recv_token.encode("utf-8"), configured_token.encode("utf-8")):
        return True, ""

    if recv_token and auth_info.get(recv_token, 0) > int(time.time()):
        return True, ""

    if recv_token:
        return False, "鉴权失败：访问 Token 无效或已过期 (Invalid Auth Token)"

    if _is_direct_loopback_request():
        origin = (request.headers.get("Origin") or "").strip()
        if not origin or _is_allowed_origin(origin):
            return True, ""

    if not configured_token:
        return False, "鉴权失败：外部访问必须先在 basic_config.yaml 配置 webui.auth_token 或携带已登录的 WebUI 会话 Token"
    return False, "鉴权失败：缺少有效或匹配的访问 Token (Invalid Auth Token)"


@app.route("/api/chat/media/<path:filename>", methods=["GET"])
def get_chat_media_file(filename):
    """受鉴权保护地访问 chat_files 中的安全媒体文件，供 Android App / WebUI 跨设备加载"""
    auth_ok, auth_msg = verify_external_request_auth()
    if not auth_ok:
        return jsonify({"error": auth_msg}), 401
    try:
        raw_name = str(filename or "").strip()
        if (
            not raw_name
            or "\x00" in raw_name
            or "/" in raw_name
            or "\\" in raw_name
            or ".." in raw_name
            or os.path.basename(raw_name) != raw_name
        ):
            return jsonify({"error": "Invalid filename"}), 400

        ext = os.path.splitext(raw_name)[1].lower()
        if ext in _CHAT_FILE_BLOCKED_EXTS or ext not in ALLOWED_CHAT_MEDIA_SERVE_EXTS:
            return jsonify({"error": "Unsupported media type"}), 403

        upload_root = os.path.realpath(UPLOAD_FOLDER)
        cand = os.path.realpath(os.path.join(upload_root, raw_name))
        if os.path.commonpath([cand, upload_root]) != upload_root or not os.path.isfile(cand):
            return jsonify({"error": "File not found"}), 404
        return send_from_directory(upload_root, raw_name)
    except Exception as e:
        return jsonify({"error": f"File not found: {e}"}), 404


@app.route("/api/android/status", methods=["GET"])
def android_status():
    """Android App 连通性与状态检查"""
    auth_ok, auth_msg = verify_external_request_auth()
    if not auth_ok:
        return jsonify({
            "status": "error",
            "message": auth_msg
        }), 401

    return jsonify({
        "status": "ok",
        "bot_connected": len(clients) > 0,
        "default_qq_id": _get_configured_master_id(),
        "active_clients": len(clients)
    })

@app.route("/api/android/history", methods=["GET"])
def android_history():
    """? Android App ?????????????? since_id ????"""
    auth_ok, auth_msg = verify_external_request_auth()
    if not auth_ok:
        return jsonify({
            "status": "error",
            "message": auth_msg
        }), 401

    try:
        limit = int(request.args.get("limit", 50))
        mode_filter = str(request.args.get("chat_mode") or "private").strip().lower()
        since_id_raw = request.args.get("since_id")
        since_id = None
        if since_id_raw is not None and str(since_id_raw).strip() != "":
            try:
                since_id = int(str(since_id_raw).strip())
            except Exception:
                since_id = None

        fetch_limit = limit if mode_filter == "all" else min(max(limit * 3, 120), 600)
        rows = asyncio.run(get_android_history_records(since_id=since_id or 0, limit=fetch_limit))

        results = []
        for mid, data_str in rows:
            try:
                item_data = json.loads(data_str)
                msg_obj = item_data.get("message")
                role = item_data.get("role", "start")
                is_user = (role == "end")
                time_val = item_data.get("message_id") or mid
                rec_mode = _infer_chat_record_mode(item_data)
                rec_src = str(item_data.get("source") or "").strip().lower()
                is_legacy_android = (
                    rec_src == "android"
                    or (isinstance(msg_obj, dict) and str((msg_obj.get("params") or {}).get("group_id", "")) == "222222")
                )
                if mode_filter == "private" and rec_mode != "private" and not is_legacy_android:
                    continue
                if mode_filter == "group" and rec_mode != "group":
                    continue

                text_content = ""
                images = []

                if isinstance(msg_obj, dict):
                    text_content, images = _extract_action_text_and_images(msg_obj)
                elif isinstance(msg_obj, list):
                    text_content = extract_onebot_text(msg_obj)
                    images = extract_onebot_images(msg_obj)
                elif isinstance(msg_obj, str):
                    text_content = extract_onebot_text(msg_obj)
                    images = extract_onebot_images(msg_obj)

                if text_content or images:
                    if "||" in text_content and not is_user:
                        parts = [p.strip() for p in text_content.split("||") if p.strip()]
                        for pi, p_seg in enumerate(parts):
                            p_imgs = images if pi == len(parts) - 1 else []
                            results.append({
                                "id": int(time_val) + pi,
                                "raw_msg_id": int(time_val),
                                "text": p_seg,
                                "images": p_imgs,
                                "is_user": False,
                                "time": int(time_val),
                                "chat_mode": rec_mode,
                            })
                    else:
                        results.append({
                            "id": int(time_val),
                            "raw_msg_id": int(time_val),
                            "text": text_content,
                            "images": images,
                            "is_user": is_user,
                            "time": int(time_val),
                            "chat_mode": rec_mode,
                        })
            except Exception:
                continue

        if not since_id and len(results) > limit:
            results = results[-limit:]

        return jsonify({"status": "ok", "messages": results})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/android/upload", methods=["POST"])
def android_upload_image():
    """供 Android App 上传安全图片并保存到 chat_files，返回访问 URL"""
    auth_ok, auth_msg = verify_external_request_auth()
    if not auth_ok:
        return jsonify({
            "status": "error",
            "message": auth_msg
        }), 401

    try:
        file = request.files.get("file")
        if not file:
            return jsonify({"status": "error", "message": "No file uploaded"}), 400
        safe_base = os.path.basename(str(file.filename or "upload.jpg"))
        ext = os.path.splitext(safe_base)[1].lower() or ".jpg"
        if ext not in ALLOWED_MEDIA_EXTENSIONS:
            return jsonify({"status": "error", "message": f"不支持的图片格式: {ext}"}), 400

        content = file.stream.read(_MAX_ANDROID_IMAGE_BYTES + 1)
        if not content:
            return jsonify({"status": "error", "message": "Empty file"}), 400
        if len(content) > _MAX_ANDROID_IMAGE_BYTES:
            return jsonify({"status": "error", "message": "图片体积超出限制（最大 20MB）"}), 413

        fmd5 = hashlib.md5(content).hexdigest()[:16]
        dest_name = f"cached_{fmd5}{ext}"
        upload_root = os.path.realpath(UPLOAD_FOLDER)
        dest_path = os.path.realpath(os.path.join(upload_root, dest_name))
        if os.path.commonpath([dest_path, upload_root]) != upload_root:
            return jsonify({"status": "error", "message": "Invalid destination"}), 400
        if not os.path.exists(dest_path):
            with open(dest_path, "wb") as wf:
                wf.write(content)
        return jsonify({
            "status": "ok",
            "url": f"/api/chat/media/{dest_name}",
            "filename": dest_name
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/android/ask", methods=["POST"])
def android_ask():
    """Android App 发送/提问接口，与 QQ 上下文记忆打通（严格绑定配置的 Master 身份，防止伪造 user_id）"""
    auth_ok, auth_msg = verify_external_request_auth()
    if not auth_ok:
        return jsonify({
            "status": "error",
            "message": auth_msg
        }), 401

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "Invalid JSON body"}), 400
    text = str(data.get("text") or "").strip()
    image_base64 = data.get("image_base64")
    master_id = _get_configured_master_id()
    if master_id <= 0:
        return jsonify({"status": "error", "message": "服务端尚未在 basic_config.yaml 中配置有效的 master.id"}), 400
    # 始终绑定为服务端配置的 master.id，杜绝通过请求体伪造他人 QQ 身份或越权触发指令
    user_id = master_id
    nickname = str(data.get("nickname") or "主人").strip()[:40] or "主人"
    if nickname in ["Android助理", "Android"]:
        nickname = "主人"
    try:
        timeout = max(5.0, min(float(data.get("timeout") or 60.0), 180.0))
    except Exception:
        timeout = 60.0

    # Android 为主人个人专属客户端，默认走私聊通道以共享 QQ 私聊 RAG 记忆与上下文；
    # 仅在显式传 chat_mode="group" 时才走兼容虚拟群 222222。
    raw_chat_mode = str(data.get("chat_mode") or "private").strip().lower()
    chat_mode = raw_chat_mode if raw_chat_mode in ("private", "group") else "private"

    msg_segments = []
    at_bot = bool(data.get("at_bot", True)) if chat_mode == "group" else False
    if chat_mode == "group" and at_bot:
        msg_segments.append({
            "type": "at",
            "data": {"qq": "1000000", "name": "Eridanus"}
        })

    if image_base64:
        try:
            clean_b64 = str(image_base64)
            if "base64," in clean_b64:
                clean_b64 = clean_b64.split("base64,", 1)[1]
            if len(clean_b64) > int(_MAX_ANDROID_IMAGE_BYTES * 1.4):
                return jsonify({"status": "error", "message": "图片 Base64 体积超出限制"}), 413
            img_bytes = base64.b64decode(clean_b64, validate=True)
            if len(img_bytes) > _MAX_ANDROID_IMAGE_BYTES:
                return jsonify({"status": "error", "message": "图片体积超出限制（最大 20MB）"}), 413
            img_md5 = hashlib.md5(img_bytes).hexdigest()[:16]
            dest_name = f"cached_{img_md5}.jpg"
            dest_path = os.path.join(UPLOAD_FOLDER, dest_name)
            if not os.path.exists(dest_path):
                with open(dest_path, "wb") as wf:
                    wf.write(img_bytes)
            # 采用标准本地 file:// 协议，让 core_reply 和视觉模型直接原生加载
            abs_uri = f"file:///{os.path.abspath(dest_path).replace(chr(92), '/')}"
            msg_segments.append({
                "type": "image",
                "data": {"file": abs_uri}
            })
        except Exception as e_b64:
            logger.warning(f"[Android Ask] 保存上传图片失败: {e_b64}")
    if text:
        msg_segments.append({
            "type": "text",
            "data": {"text": text}
        })

    if not any(seg.get("type") != "at" for seg in msg_segments):
        return jsonify({"status": "error", "message": "Prompt is empty"}), 400

    now_ms = _next_chat_db_id()
    if chat_mode == "private":
        event_payload = {
            "self_id": 1000000,
            "user_id": user_id,
            "time": int(time.time()),
            "message_id": now_ms,
            "real_id": now_ms % 2147483647,
            "message_seq": now_ms % 2147483647,
            "message_type": "private",
            "sender": {
                "user_id": user_id,
                "nickname": nickname,
                "card": "",
                "role": "member",
                "title": ""
            },
            "raw_message": text,
            "font": 14,
            "sub_type": "friend",
            "message": msg_segments,
            "message_format": "array",
            "post_type": "message",
            "adapter_source": "android"
        }
    else:
        event_payload = {
            "self_id": 1000000,
            "user_id": user_id,
            "time": int(time.time()),
            "message_id": now_ms,
            "real_id": now_ms % 2147483647,
            "message_seq": now_ms % 2147483647,
            "message_type": "group",
            "sender": {
                "user_id": user_id,
                "nickname": nickname,
                "card": "",
                "role": "member",
                "title": ""
            },
            "raw_message": text,
            "font": 14,
            "sub_type": "normal",
            "message": msg_segments,
            "message_format": "array",
            "post_type": "message",
            "group_id": 222222,  # 兼容模式虚拟 Android 群号
            "adapter_source": "android"
        }

    # 记录该提问消息至数据库
    try:
        asyncio.run(
            update_msg(
                now_ms, json.dumps({
                    "role": "end",
                    "message_id": now_ms,
                    "chat_mode": chat_mode,
                    "source": "android",
                    "message": msg_segments
                }, ensure_ascii=False)
            )
        )
    except Exception as ex:
        logger.warning(f"记录 Android 提问消息失败: {ex}")

    # 等待机器人生成回复的通知事件
    ev = threading.Event()
    android_pending_events[user_id] = ev
    android_pending_responses[user_id] = {"reply": "", "images": [], "msg_id": 0}

    # 广播事件至本地 WebSocket (Eridanus Bot 机器人)
    ev_json = json.dumps(event_payload, ensure_ascii=False)
    for c in list(clients):
        try:
            c.send(ev_json)
        except Exception:
            clients.discard(c)

    # 阻塞等待回复生成
    flag = ev.wait(timeout=timeout)

    if flag:
        # 延时 2.5 秒以确保所有分段消息(|| 分割)接收完整
        time.sleep(2.5)
        android_pending_events.pop(user_id, None)
        reply_info = android_pending_responses.pop(user_id, {"reply": "", "images": [], "msg_id": 0})
        final_reply = reply_info.get("reply", "").strip()
        final_images = reply_info.get("images", [])
        final_msg_id = reply_info.get("msg_id", 0)

        return jsonify({
            "status": "ok",
            "reply": final_reply,
            "images": final_images,
            "msg_id": final_msg_id,
            "message": "success",
            "user_id": user_id,
            "chat_mode": chat_mode,
        })
    else:
        android_pending_events.pop(user_id, None)
        android_pending_responses.pop(user_id, None)
        return jsonify({
            "status": "timeout",
            "reply": "(Eridanus 生成回复超时，请检查 Bot 是否已连接到 Hub)",
            "images": [],
            "message": "timeout",
            "user_id": user_id,
            "chat_mode": chat_mode,
        }), 504

def websocket_authenticated():
    """浏览器校验登录 Cookie 与来源；兼容本机桌宠及携带 Bearer/Query token 的远程独立客户端。"""
    token, from_cookie = _extract_server_auth_token()
    origin = request.headers.get("Origin")
    if not token and (not origin or origin in {"file://", "null"}):
        try:
            is_loopback = ipaddress.ip_address(request.remote_addr or "").is_loopback
        except ValueError:
            is_loopback = False
        if is_loopback and not request.headers.get("X-Forwarded-For") and not request.headers.get("Forwarded"):
            return True
    if not token or token in {"null", "undefined"}:
        return False

    if auth_info.get(token, 0) <= time.time():
        return False

    # 浏览器 Cookie 会自动携带，因此必须严格校验证书来源阻止 CSWSH；
    # 显式传递的 Bearer/Query token 允许 file:// 等桌面客户端跨网络接入，并兼容反代 X-Forwarded-Host。
    if origin:
        allowed_hosts = {request.host}
        xfh = str(request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        if xfh:
            allowed_hosts.add(xfh)
        if from_cookie:
            parsed = urllib.parse.urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or parsed.netloc not in allowed_hosts:
                return False
        elif origin not in {"file://", "null"} and not origin.startswith("file://"):
            parsed = urllib.parse.urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or parsed.netloc not in allowed_hosts:
                return False
    return True


@sock.route('/api/ws')
def handle_websocket(ws):
    return _handle_websocket_connection(ws)


def _handle_websocket_connection(ws):
    global auth_info
    try:
        if not websocket_authenticated():
            logger.warning(f"WebSocket Cookie 鉴权未通过 - IP: {request.remote_addr}")
            ws.close(reason=1008, message="Unauthorized")
            return
        clients.add(ws)
        logger.server("WebSocket 客户端鉴权通过")
        while True:
            # 接收来自前端的消息
            message = ws.receive()
            if message is None:
                break
            if not websocket_authenticated():
                ws.close(reason=1008, message="Unauthorized")
                break
            # logger.server(f"收到前端消息: {message} {type(message)}")
            message = json.loads(message)

            # 心跳保活帧：直接回应 pong，防止反代/FRP/NAT 掐断空闲 WebSocket
            if isinstance(message, dict) and message.get("action") == "ping":
                try:
                    ws.send(json.dumps({"action": "pong", "ts": int(time.time() * 1000)}))
                except Exception:
                    break
                continue

            # 外部适配器（如 TelegramAdapter）对 Action（如 get_msg）的响应帧，直接转发给主程序/请求端
            if isinstance(message, dict) and "status" in message and "echo" in message:
                resp_json = json.dumps(message, ensure_ascii=False)
                for client in list(clients):
                    if client != ws:
                        try:
                            client.send(resp_json)
                        except Exception:
                            clients.discard(client)
                continue

            # 对于不需要适配器返回数据的普通指令，返回虚拟确认；查询类（如 get_msg）由真实适配器响应
            if "echo" in message and message.get("action") != "get_msg":
                for client in list(clients):
                    try:
                        client.send(json.dumps({'status': 'ok',
                                                'retcode': 0,
                                                'data': {'message_id': 1253451396},
                                                'message': '',
                                                'wording': '',
                                                'echo': message['echo']}))
                    except Exception:
                        clients.discard(client)
                        # 获取前端消息的id
            # 统一时间戳
            time_now = int(time.time() * 1000)
            message_id = time_now
            is_update = False
            target_group_id = 879886836
            # 区分消息发起者
            role = 'end'

            # 1.5 Live2D 实时动作/表情控制帧：广播给所有前端但不写入聊天数据库
            if isinstance(message, dict) and message.get("action") == "live2d_control":
                ctrl_json = json.dumps(message, ensure_ascii=False)
                for client in list(clients):
                    if client != ws:
                        try:
                            client.send(ctrl_json)
                        except Exception:
                            clients.discard(client)
                continue

            # 1. 转发主程序 Eridanus 发出的 Action 指令至所有外部客户端（包括 TG）
            if isinstance(message, dict) and message.get("action") in valid_message_actions:
                action_name = str(message.get("action") or "").strip().lower()
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                action_src = str(message.get("adapter_source") or "").strip().lower()
                is_private_action = action_name in _PRIVATE_MESSAGE_ACTIONS
                raw_group_id = params.get("group_id")
                raw_user_id = params.get("user_id")
                is_telegram_action = (
                    action_src == "telegram"
                    or (raw_group_id is not None and str(raw_group_id).startswith("11111"))
                    or (raw_user_id is not None and str(raw_user_id).startswith("11111"))
                )

                # 捕获发送给 Android 客户端的回复（同时支持私聊 adapter_source=="android" 与旧版虚拟群 222222）
                uid_int = None
                if raw_user_id is not None:
                    try:
                        uid_int = int(raw_user_id)
                    except (TypeError, ValueError):
                        uid_int = None

                is_android_reply = (
                    action_name != "get_msg"
                    and not is_telegram_action
                    and (
                        action_src == "android"
                        or raw_group_id in (222222, "222222")
                        or (
                            is_private_action
                            and not action_src
                            and uid_int is not None
                            and uid_int in android_pending_events
                        )
                    )
                )
                if is_android_reply:
                    try:
                        extracted_text, extracted_images = _extract_action_text_and_images(message)

                        if extracted_text or extracted_images:
                            # 唤醒当前阻塞等待回复的 Android 客户端（支持多段 || 拼装）
                            target_waiters = (
                                [(uid_int, android_pending_events[uid_int])]
                                if (uid_int is not None and uid_int in android_pending_events)
                                else list(android_pending_events.items())
                            )
                            for uid, ev in target_waiters:
                                curr_info = android_pending_responses.get(uid, {"reply": "", "images": []})
                                curr_reply = curr_info.get("reply", "")
                                if curr_reply and extracted_text:
                                    curr_reply = curr_reply + "||" + extracted_text
                                elif extracted_text:
                                    curr_reply = extracted_text

                                curr_imgs = list(curr_info.get("images", []))
                                for img in extracted_images:
                                    if img not in curr_imgs:
                                        curr_imgs.append(img)

                                android_pending_responses[uid] = {
                                    "reply": curr_reply,
                                    "images": curr_imgs,
                                    "msg_id": time_now
                                }
                                ev.set()
                    except Exception as e_resp:
                        logger.warning(f"处理 Android 响应失败: {e_resp}")

                action_json = json.dumps(message, ensure_ascii=False)
                # 广播给除发送端外的其它客户端（如 WebUI / Live2D / TelegramAdapter）
                for client in list(clients):
                    if client != ws:
                        try:
                            client.send(action_json)
                        except Exception:
                            clients.discard(client)

                # 统一持久化一次 WebUI / Live2D / Android 回包（排除 get_msg 与 Telegram），避免重复写库
                should_persist = (
                    action_name != "get_msg"
                    and not is_telegram_action
                    and (
                        is_private_action
                        or action_src in ("webui", "android")
                        or raw_group_id in (879886836, "879886836", 222222, "222222")
                    )
                )
                if should_persist:
                    is_update = True
                    db_msg_id = _next_chat_db_id()
                    message_id = db_msg_id
                    role = 'start'
                    persisted_mode = "private" if is_private_action else "group"
                    persisted_source = (
                        action_src
                        or ("android" if raw_group_id in (222222, "222222") else "webui")
                    )
                    try:
                        asyncio.run(
                            update_msg(
                                db_msg_id, json.dumps({
                                    "role": role,
                                    "message_id": db_msg_id,
                                    "chat_mode": persisted_mode,
                                    "source": persisted_source,
                                    "message": message
                                }, ensure_ascii=False)
                            )
                        )
                    except Exception as ex:
                        logger.warning(f"消息记录更新失败: {ex}")

            # 2. 如果收到的是外部适配器（如 TelegramAdapter）发来的 OneBot Event 事件，广播给主程序及 WebUI
            elif isinstance(message, dict) and "post_type" in message:
                event_json = json.dumps(message, ensure_ascii=False)
                for client in list(clients):
                    if client != ws:
                        try:
                            client.send(event_json)
                        except Exception:
                            clients.discard(client)

            # 3. WebUI / Live2D 前端发送的 Array 格式消息，按 chat_mode（默认 private）包装为标准 OneBot v11 Private 或 Group 事件并注入
            elif isinstance(message, list):
                is_update = True
                message_id = _next_chat_db_id()
                chat_mode = "private"
                live2d_flag = False
                copilot_flag = False
                proactive_copilot_flag = False
                copilot_image = None
                copilot_window = None
                if message and isinstance(message[0], dict) and "msg_id" in message[0] and "type" not in message[0]:
                    message_id = message[0]["msg_id"]
                    raw_mode = str(message[0].get("chat_mode") or "").strip().lower()
                    if raw_mode in ("private", "group"):
                        chat_mode = raw_mode
                    copilot_flag = bool(message[0].get("copilot", False))
                    proactive_copilot_flag = bool(message[0].get("proactive_copilot", False))
                    live2d_flag = bool(message[0].get("live2d", False) or ("copilot" in message[0]) or proactive_copilot_flag)
                    raw_img = message[0].get("copilot_image")
                    if isinstance(raw_img, str) and raw_img.startswith("data:image/") and len(raw_img) <= 6 * 1024 * 1024:
                        copilot_image = raw_img
                    if isinstance(message[0].get("copilot_window"), dict):
                        copilot_window = message[0].get("copilot_window")
                    del message[0]

                priv_message = [
                    seg for seg in message
                    if not (isinstance(seg, dict) and seg.get("type") == "at" and str((seg.get("data") or {}).get("qq", "")) in ("1000000", "0"))
                ]
                role = 'end'
                if not proactive_copilot_flag:
                    db_msg_id = _next_chat_db_id()
                    try:
                        asyncio.run(
                            update_msg(
                                db_msg_id, json.dumps({
                                    "role": role,
                                    "message_id": message_id,
                                    "chat_mode": chat_mode,
                                    "source": "webui",
                                    "message": priv_message if chat_mode == "private" else message
                                }, ensure_ascii=False)
                            )
                        )
                    except Exception as ex:
                        logger.warning(f"消息记录更新失败: {ex}")

                effective_uid = _get_configured_master_id() or 111111111
                if chat_mode == "private":
                    # 私聊事件自动剥离群聊专用的 @Bot 占位段，并走 PrivateMessageEvent 与 QQ 私聊共享 RAG 记忆及上下文
                    onebot_event = {
                        'self_id': 1000000,
                        'user_id': effective_uid,
                        'time': int(time.time()),
                        'message_id': message_id,
                        'real_id': 1253451396,
                        'message_seq': 1253451396,
                        'message_type': 'private',
                        'sender': {
                            'user_id': effective_uid,
                            'nickname': '主人',
                            'card': '',
                            'role': 'member',
                            'title': ''
                        },
                        'raw_message': "",
                        'font': 14,
                        'sub_type': 'friend',
                        'message': priv_message,
                        'message_format': 'array',
                        'post_type': 'message',
                        'adapter_source': 'webui',
                        'live2d': live2d_flag,
                        'copilot': copilot_flag,
                        'proactive_copilot': proactive_copilot_flag,
                    }
                else:
                    onebot_event = {
                        'self_id': 1000000,
                        'user_id': effective_uid,
                        'time': int(time.time()),
                        'message_id': message_id,
                        'real_id': 1253451396,
                        'message_seq': 1253451396,
                        'message_type': 'group',
                        'sender': {
                            'user_id': effective_uid,
                            'nickname': '主人',
                            'card': '',
                            'role': 'member',
                            'title': ''
                        },
                        'raw_message': "",
                        'font': 14,
                        'sub_type': 'normal',
                        'message': message,
                        'message_format': 'array',
                        'post_type': 'message',
                        'group_id': 879886836,
                        'adapter_source': 'webui',
                        'live2d': live2d_flag,
                        'copilot': copilot_flag,
                        'proactive_copilot': proactive_copilot_flag,
                    }
                if copilot_image:
                    onebot_event['copilot_image'] = copilot_image
                if copilot_window:
                    onebot_event['copilot_window'] = copilot_window

                event_json = json.dumps(onebot_event, ensure_ascii=False)
                for client in list(clients):
                    try:
                        if client != ws:
                            client.send(event_json)
                    except Exception:
                        clients.discard(client)
    except Exception as e:
        logger.server(f"WebSocket事件: {str(e)}")
        # traceback.print_exc()
    finally:
        # 总有人看见红色就害怕，干脆不要了，不搞这么多提示
        # logger.server("WebSocket 客户端断开连接")
        clients.discard(ws)


# Live2D 网页版与桌宠后端桥接路由（/live2dchat/*）
try:
    from run.live2d.webchat import register_live2d_webchat
    from run.live2d.service.live2d_bridge import register_ws_broadcaster

    def _broadcast_ws_payload(payload_str: str):
        for client in list(clients):
            try:
                client.send(payload_str)
            except Exception:
                clients.discard(client)

    register_ws_broadcaster(_broadcast_ws_payload)
    register_live2d_webchat(app, auth_info=auth_info)
    logger.server("🔧 Live2D 后端接口已注册：/live2dchat/*（供内置桌宠与远程独立客户端调用）")
except Exception as e:
    logger.warning(f"Live2D /live2dchat 注册失败（不影响 WebUI）：{e}")


# WebUI v2 扩展后端路由（协议遥测 / WebQQ / 动态 /models / 人设卡 / 实时日志 / 数据库 CRUD / QZone / 定时计划 / Mface / 沙箱 / 运维）
_attach_v2_bot_hooks = None
try:
    from webui_v2_api import register_webui_v2_routes
    _attach_v2_bot_hooks = register_webui_v2_routes(
        app=app,
        auth_decorator=auth,
        yaml_files_map=YAML_FILES,
        yaml_save_lock=yaml_save_lock,
        extract_comments_fn=extract_comments,
        upload_folder=UPLOAD_FOLDER,
        repo_sources=REPO_SOURCES,
    )
    logger.server("🔧 WebUI v2 扩展后端接口已注册")
except Exception as e:
    logger.warning(f"WebUI v2 扩展接口注册失败（不影响原版 WebUI）：{e}")


# 启动webUI
def start_webui(
    bot=None,
    config=None,
    primary_bot=None,
    plugin_manager_getter=None,
    reload_plugins_fn=None,
    dual_manager_getter=None,
):
    app.config["WEBUI_BOT"] = bot
    app.config["WEBUI_CONFIG"] = config
    app.config["PRIMARY_BOT"] = primary_bot
    app.config["PLUGIN_MANAGER_GETTER"] = plugin_manager_getter
    app.config["RELOAD_PLUGINS_FN"] = reload_plugins_fn
    app.config["DUAL_MANAGER_GETTER"] = dual_manager_getter

    if callable(_attach_v2_bot_hooks) and primary_bot is not None:
        try:
            _attach_v2_bot_hooks(app)
        except Exception as e:
            logger.warning(f"WebUI v2 主 Bot 监听钩子挂载失败：{e}")

    # 初始化用户登录信息
    try:
        with open(user_file, 'r', encoding="utf-8") as file:
            yaml_file = create_yaml_parser().load(file)
            user_info['account'] = yaml_file['account']
            user_info['password'] = yaml_file['password']
            user_info['friends'] = yaml_file['friends']
            user_info['groups'] = yaml_file['groups']
        logger.server("登录信息读取成功。初始用户名和密码均为 eridanus ")
        logger.server("请访问 http://localhost:5007 登录")
        logger.server("请访问 http://localhost:5007 登录")
        logger.server("请访问 http://localhost:5007 登录")
    except:
        logger.warning("登录信息读取失败，已恢复默认。默认用户名/密码：eridanus")
        with open(user_file, 'w', encoding="utf-8") as file:
            create_yaml_parser().dump(user_info, file)

    app.run(host="0.0.0.0", port=5007,threaded=True)
# 启动Eridanus并捕获输出，反馈到前端。
# 不会写，不写！

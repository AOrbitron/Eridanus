"""协议配置解析、鉴权校验与主 Bot 构建工具。

统一处理 basic_config.yaml 中 protocol.onebot_v11 与 protocol.milky 的全部开关与参数，
确保 ws_client / http_client / ws_server / http_server / milky.client / milky.webhook_server
以及 access_token / adapter_name 均真实生效。
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import urlparse


def parse_bool(value: Any, default: bool = False) -> bool:
    """严格解析配置中的布尔开关，避免字符串 'false'/'0' 被 Python bool() 误判为 True。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes", "on", "y"):
            return True
        if norm in ("false", "0", "no", "off", "n", ""):
            return False
    return default


def parse_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_float(value: Any, default: float, min_value: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(str(value).strip())
        if parsed <= min_value:
            return default
        return parsed
    except (TypeError, ValueError):
        return default


def parse_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    """从 Authorization 请求头提取 token，兼容 Bearer/Token 前缀与裸 token。"""
    if not auth_header:
        return None
    raw = str(auth_header).strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
        token = parts[1].strip()
        return token if token else None
    return raw


def verify_token_auth(
    expected_token: str,
    headers: Mapping[str, Any],
    query_params: Optional[Mapping[str, Any]] = None,
) -> Tuple[bool, int, str]:
    """校验 Bearer Token / Query access_token（适用于 OneBot 反向 WS 与 Milky Webhook）。"""
    expected = parse_str(expected_token, "")
    if not expected:
        return True, 200, ""

    auth_header = None
    if headers:
        auth_header = headers.get("Authorization") or headers.get("authorization")
    if auth_header is not None and str(auth_header).strip():
        provided = extract_bearer_token(str(auth_header))
        if provided and hmac.compare_digest(provided, expected):
            return True, 200, ""
        return False, 403, "Invalid access_token in Authorization header"

    if query_params:
        q_token = query_params.get("access_token")
        if q_token is not None and str(q_token).strip():
            if hmac.compare_digest(str(q_token).strip(), expected):
                return True, 200, ""
            return False, 403, "Invalid access_token in query parameters"

    return False, 401, "Missing access_token"


def verify_onebot_http_post_auth(
    expected_token: str,
    headers: Mapping[str, Any],
    query_params: Optional[Mapping[str, Any]],
    raw_body: bytes,
) -> Tuple[bool, int, str]:
    """校验 OneBot v11 HTTP POST 事件上报鉴权。

    支持：
    1. 标准 OneBot v11 HMAC-SHA1 签名头：X-Signature: sha1=<hex>
    2. Authorization: Bearer <access_token>（或 Token <access_token>）
    3. URL 查询参数：?access_token=<access_token>
    """
    expected = parse_str(expected_token, "")
    if not expected:
        return True, 200, ""

    sig_header = None
    if headers:
        sig_header = headers.get("X-Signature") or headers.get("x-signature")
    if sig_header is not None and str(sig_header).strip():
        sig_str = str(sig_header).strip()
        if sig_str.lower().startswith("sha1="):
            provided_hex = sig_str[5:].strip().lower()
            expected_hex = hmac.new(
                expected.encode("utf-8"),
                raw_body or b"",
                hashlib.sha1,
            ).hexdigest().lower()
            if hmac.compare_digest(provided_hex, expected_hex):
                return True, 200, ""
        return False, 403, "Invalid X-Signature"

    return verify_token_auth(expected, headers, query_params)


def build_ws_connect_kwargs(connect_fn, access_token: str = "", disable_proxy: bool = True) -> dict:
    """构造兼容不同 websockets 版本的 connect() 参数（additional_headers / extra_headers / proxy）。"""
    conn_kwargs: dict[str, Any] = {"max_size": None}
    token = parse_str(access_token, "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    try:
        sig = inspect.signature(connect_fn)
        params = sig.parameters
    except (TypeError, ValueError):
        params = {}

    if disable_proxy and "proxy" in params:
        conn_kwargs["proxy"] = None

    if headers:
        if "additional_headers" in params:
            conn_kwargs["additional_headers"] = headers
        elif "extra_headers" in params:
            conn_kwargs["extra_headers"] = list(headers.items())
        else:
            conn_kwargs["additional_headers"] = headers

    return conn_kwargs


def is_event_only_ws_url(url: str) -> bool:
    """判断 OneBot v11 正向 WS 地址是否显式指向 /event（仅事件通道）。"""
    try:
        path = (urlparse(url).path or "").rstrip("/").lower()
        return path == "/event" or path.endswith("/event")
    except Exception:
        return False


def normalize_protocol_type(raw_type: Any) -> Tuple[str, bool]:
    """规范化 protocol.type，返回 (normalized_type, is_valid)。"""
    norm = parse_str(raw_type, "onebot_v11").lower()
    if norm in ("", "onebot_v11", "onebot11", "onebot", "ob11"):
        return "onebot_v11", True
    if norm == "milky":
        return "milky", True
    return "onebot_v11", False


@dataclass
class OneBotV11Settings:
    adapter_name: str = "any"
    access_token: str = ""
    ws_client_enable: bool = False
    ws_client_url: str = ""
    http_client_enable: bool = False
    http_client_url: str = ""
    http_client_timeout: float = 30.0
    ws_server_enable: bool = False
    ws_server_host: str = "0.0.0.0"
    ws_server_port: int = 8080
    http_server_enable: bool = False
    http_server_host: str = "0.0.0.0"
    http_server_port: int = 8081
    warnings: list[str] = field(default_factory=list)


@dataclass
class MilkySettings:
    access_token: str = ""
    client_enable: bool = False
    api_url: str = ""
    api_timeout: float = 60.0
    event_ws_url: str = ""
    webhook_enable: bool = False
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 8082
    warnings: list[str] = field(default_factory=list)

    @property
    def event_ws_active(self) -> bool:
        return bool(self.client_enable and self.event_ws_url)

    @property
    def api_active(self) -> bool:
        # Milky Webhook 仅负责事件推送，回复消息仍需通过 api_url 发送 HTTP 请求；
        # 仅当 client 与 webhook 均关闭（纯离线模式）或 api_url 为空时关闭 API 调用。
        return bool(self.api_url and (self.client_enable or self.webhook_enable))


def parse_onebot_v11_settings(basic_config: Mapping[str, Any]) -> OneBotV11Settings:
    """解析 basic_config 中的 protocol.onebot_v11 配置（兼容旧版 adapter.ws_client.ws_link）。"""
    basic = basic_config if isinstance(basic_config, Mapping) else {}
    protocol_cfg = basic.get("protocol")
    warnings: list[str] = []

    if not isinstance(protocol_cfg, Mapping) or "onebot_v11" not in protocol_cfg:
        # 兼容极老版本没有 protocol 节点、只有 adapter.ws_client.ws_link 的配置
        legacy_ws_link = parse_str(
            ((basic.get("adapter") or {}).get("ws_client") or {}).get("ws_link"),
            "ws://127.0.0.1:3001",
        )
        return OneBotV11Settings(
            ws_client_enable=bool(legacy_ws_link),
            ws_client_url=legacy_ws_link,
        )

    onebot_cfg = protocol_cfg.get("onebot_v11")
    if not isinstance(onebot_cfg, Mapping):
        onebot_cfg = {}

    adapter_name = parse_str(onebot_cfg.get("adapter_name"), "any") or "any"
    access_token = parse_str(onebot_cfg.get("access_token"), "")

    ws_client_cfg = onebot_cfg.get("ws_client") if isinstance(onebot_cfg.get("ws_client"), Mapping) else {}
    http_client_cfg = onebot_cfg.get("http_client") if isinstance(onebot_cfg.get("http_client"), Mapping) else {}
    ws_server_cfg = onebot_cfg.get("ws_server") if isinstance(onebot_cfg.get("ws_server"), Mapping) else {}
    http_server_cfg = onebot_cfg.get("http_server") if isinstance(onebot_cfg.get("http_server"), Mapping) else {}

    http_client_enable = parse_bool(http_client_cfg.get("enable"), default=False)
    http_client_url = parse_str(http_client_cfg.get("url"), "")
    http_client_timeout = parse_float(http_client_cfg.get("timeout"), 30.0)

    ws_server_enable = parse_bool(ws_server_cfg.get("enable"), default=False)
    ws_server_host = parse_str(ws_server_cfg.get("host"), "0.0.0.0") or "0.0.0.0"
    ws_server_port = parse_int(ws_server_cfg.get("port"), 8080)

    http_server_enable = parse_bool(http_server_cfg.get("enable"), default=False)
    http_server_host = parse_str(http_server_cfg.get("host"), "0.0.0.0") or "0.0.0.0"
    http_server_port = parse_int(http_server_cfg.get("port"), 8081)

    ws_client_url = parse_str(ws_client_cfg.get("url"), "")
    if "enable" in ws_client_cfg:
        ws_client_enable = parse_bool(ws_client_cfg.get("enable"), default=False)
    else:
        # 旧配置若仅配置了 ws_client.url 而未写 enable 字段且未开启其他通道，则默认开启 ws_client
        other_enabled = http_client_enable or ws_server_enable or http_server_enable
        ws_client_enable = bool(ws_client_url) and not other_enabled

    if ws_client_enable and not ws_client_url:
        warnings.append("protocol.onebot_v11.ws_client.enable 为 true，但 url 为空，已自动跳过 WS 客户端连接")
        ws_client_enable = False

    if http_client_enable and not http_client_url:
        warnings.append("protocol.onebot_v11.http_client.enable 为 true，但 url 为空，已自动跳过 HTTP 客户端")
        http_client_enable = False

    return OneBotV11Settings(
        adapter_name=adapter_name,
        access_token=access_token,
        ws_client_enable=ws_client_enable,
        ws_client_url=ws_client_url,
        http_client_enable=http_client_enable,
        http_client_url=http_client_url,
        http_client_timeout=http_client_timeout,
        ws_server_enable=ws_server_enable,
        ws_server_host=ws_server_host,
        ws_server_port=ws_server_port,
        http_server_enable=http_server_enable,
        http_server_host=http_server_host,
        http_server_port=http_server_port,
        warnings=warnings,
    )


def parse_milky_settings(basic_config: Mapping[str, Any]) -> MilkySettings:
    """解析 basic_config 中的 protocol.milky 配置。"""
    basic = basic_config if isinstance(basic_config, Mapping) else {}
    protocol_cfg = basic.get("protocol") if isinstance(basic.get("protocol"), Mapping) else {}
    milky_cfg = protocol_cfg.get("milky") if isinstance(protocol_cfg.get("milky"), Mapping) else {}
    warnings: list[str] = []

    access_token = parse_str(milky_cfg.get("access_token"), "")

    client_cfg = milky_cfg.get("client") if isinstance(milky_cfg.get("client"), Mapping) else {}
    webhook_cfg = milky_cfg.get("webhook_server") if isinstance(milky_cfg.get("webhook_server"), Mapping) else {}

    webhook_enable = parse_bool(webhook_cfg.get("enable"), default=False)
    webhook_host = parse_str(webhook_cfg.get("host"), "0.0.0.0") or "0.0.0.0"
    webhook_port = parse_int(webhook_cfg.get("port"), 8082)

    api_url = parse_str(client_cfg.get("api_url"), "")
    api_timeout = parse_float(client_cfg.get("api_timeout"), 60.0)
    event_ws_url = parse_str(client_cfg.get("event_ws_url"), "")

    if "enable" in client_cfg:
        client_enable = parse_bool(client_cfg.get("enable"), default=False)
    else:
        client_enable = bool(api_url or event_ws_url) and not webhook_enable

    if client_enable and not api_url and not event_ws_url:
        warnings.append("protocol.milky.client.enable 为 true，但 api_url 与 event_ws_url 均为空")

    if webhook_enable and not api_url:
        warnings.append("protocol.milky.webhook_server.enable 为 true，但 client.api_url 为空（可接收事件，但无法主动回复消息）")

    return MilkySettings(
        access_token=access_token,
        client_enable=client_enable,
        api_url=api_url,
        api_timeout=api_timeout,
        event_ws_url=event_ws_url,
        webhook_enable=webhook_enable,
        webhook_host=webhook_host,
        webhook_port=webhook_port,
        warnings=warnings,
    )


def summarize_config_endpoint(basic_config: Mapping[str, Any]) -> str:
    """根据 basic_config 生成不包含密钥的已启用协议端点摘要。"""
    basic = basic_config if isinstance(basic_config, Mapping) else {}
    protocol_cfg = basic.get("protocol") if isinstance(basic.get("protocol"), Mapping) else {}
    proto_type, _ = normalize_protocol_type(protocol_cfg.get("type", "onebot_v11"))

    parts: list[str] = []
    if proto_type == "milky":
        s = parse_milky_settings(basic)
        if s.api_active:
            parts.append(s.api_url)
        if s.event_ws_active:
            parts.append(f"WS({s.event_ws_url})")
        if s.webhook_enable:
            parts.append(f"Webhook(http://{s.webhook_host}:{s.webhook_port})")
    else:
        s = parse_onebot_v11_settings(basic)
        if s.ws_client_enable and s.ws_client_url:
            parts.append(s.ws_client_url)
        if s.http_client_enable and s.http_client_url:
            parts.append(f"HTTP({s.http_client_url})")
        if s.ws_server_enable:
            parts.append(f"ReverseWS(ws://{s.ws_server_host}:{s.ws_server_port})")
        if s.http_server_enable:
            parts.append(f"HTTPServer(http://{s.http_server_host}:{s.http_server_port})")

    return " + ".join(parts) if parts else "离线模式（未启用通道）"


def create_primary_bot(
    config,
    *,
    blocked_loggers=None,
    handler_timeout_warning: float = 10.0,
    enable_monitoring: bool = True,
):
    """根据 basic_config.yaml 的 protocol 配置创建主 Bot 适配器实例。"""
    basic = config.common_config.basic_config if (config and hasattr(config, "common_config")) else {}
    protocol_cfg = basic.get("protocol") if isinstance(basic.get("protocol"), Mapping) else {}
    raw_type = protocol_cfg.get("type", "onebot_v11")
    protocol_type, valid_type = normalize_protocol_type(raw_type)

    if protocol_type == "milky":
        from developTools.adapters.milky_adapter import MilkyAdapter

        settings = parse_milky_settings(basic)
        bot = MilkyAdapter(
            api_url=settings.api_url,
            event_ws_url=settings.event_ws_url,
            access_token=settings.access_token,
            api_timeout=settings.api_timeout,
            client_enable=settings.client_enable,
            api_enable=settings.api_active,
            webhook_enable=settings.webhook_enable,
            webhook_host=settings.webhook_host,
            webhook_port=settings.webhook_port,
            config=config,
            blocked_loggers=blocked_loggers,
            handler_timeout_warning=handler_timeout_warning,
            enable_monitoring=enable_monitoring,
        )
        for w in settings.warnings:
            bot.logger.warning(w)
        if settings.webhook_enable and not settings.client_enable and settings.api_url:
            bot.logger.info(
                f"ℹ️ Milky client.enable=false：已关闭主动事件 WS 连接；"
                f"保留使用 api_url({settings.api_url}) 发送 API 请求以支持 Webhook 回复"
            )
        bot.logger.info(f"🚀 已加载 Milky (1.3) 协议适配器 | 通道: {bot.get_endpoint_summary()}")
        return bot

    from framework_common.framework_util.websocket_fix import ExtendBot

    settings = parse_onebot_v11_settings(basic)
    bot = ExtendBot(
        settings.ws_client_url if settings.ws_client_enable else "",
        config,
        blocked_loggers=blocked_loggers,
        handler_timeout_warning=handler_timeout_warning,
        enable_monitoring=enable_monitoring,
        access_token=settings.access_token,
        adapter_name=settings.adapter_name,
        ws_client_enable=settings.ws_client_enable,
        http_client_enable=settings.http_client_enable,
        http_client_url=settings.http_client_url,
        http_client_timeout=settings.http_client_timeout,
        ws_server_enable=settings.ws_server_enable,
        ws_server_host=settings.ws_server_host,
        ws_server_port=settings.ws_server_port,
        http_server_enable=settings.http_server_enable,
        http_server_host=settings.http_server_host,
        http_server_port=settings.http_server_port,
    )
    if not valid_type:
        bot.logger.warning(f"未知的 protocol.type='{raw_type}'，已回退至 onebot_v11")
    for w in settings.warnings:
        bot.logger.warning(w)
    bot.logger.info(f"🚀 已加载 OneBot v11 协议适配器 | 通道: {bot.get_endpoint_summary()}")
    return bot

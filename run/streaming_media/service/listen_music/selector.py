from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from typing import Any, Literal

import aiohttp

from framework_common.framework_util.music_config import get_listen_music_config

from .services import MusicCandidateSummary

SELECTOR_MAX_CANDIDATES = 5
DEFAULT_CONFIDENCE_THRESHOLD = 0.65
DEFAULT_TIMEOUT_SECONDS = 30.0
_PLACEHOLDER_KEYS = frozenset({"", "xxx", "your_api_key", "your_gemini_api_key"})

_SELECTOR_SYSTEM_PROMPT = "你是点歌选择器。只输出 JSON，不输出解释、markdown 或其他文字。"


@dataclass(frozen=True, slots=True)
class SelectorEndpoint:
    provider: Literal["openai", "gemini"]
    api_key: str = field(repr=False)
    base_url: str
    model: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD


def _clean_str(value: Any) -> str:
    return str(value or "").strip()


def _pick_first_key(raw: Any) -> str:
    if isinstance(raw, str):
        val = raw.strip()
        return "" if val.lower() in _PLACEHOLDER_KEYS else val
    if isinstance(raw, Sequence):
        for item in raw:
            val = _clean_str(item)
            if val and val.lower() not in _PLACEHOLDER_KEYS:
                return val
    return ""


def _read_core_reply_cfg(config: Any) -> Mapping[str, Any]:
    if config is None:
        return {}
    try:
        cr = config.get("core_reply") if isinstance(config, Mapping) else getattr(config, "core_reply", None)
        if cr is None:
            return {}
        cr_cfg = cr.get("config") if isinstance(cr, Mapping) else getattr(cr, "config", None)
        return cr_cfg if isinstance(cr_cfg, Mapping) else {}
    except Exception:
        return {}


def resolve_selector_endpoint(config: Any) -> SelectorEndpoint | None:
    """按 listen_music.selector -> core_reply.trigger_llm -> 主 LLM 顺序解析选曲模型。"""
    lm_cfg = get_listen_music_config(config)
    sel_cfg = lm_cfg.get("selector") if isinstance(lm_cfg.get("selector"), Mapping) else {}
    if sel_cfg.get("enable", True) is False:
        return None

    timeout = sel_cfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        timeout_seconds = max(3.0, float(timeout))
    except (TypeError, ValueError):
        timeout_seconds = DEFAULT_TIMEOUT_SECONDS

    threshold = sel_cfg.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD)
    try:
        confidence_threshold = min(1.0, max(0.0, float(threshold)))
    except (TypeError, ValueError):
        confidence_threshold = DEFAULT_CONFIDENCE_THRESHOLD

    cr_cfg = _read_core_reply_cfg(config)
    trigger_cfg = cr_cfg.get("trigger_llm") if isinstance(cr_cfg.get("trigger_llm"), Mapping) else {}
    llm_cfg = cr_cfg.get("llm") if isinstance(cr_cfg.get("llm"), Mapping) else {}
    openai_cfg = llm_cfg.get("openai") if isinstance(llm_cfg.get("openai"), Mapping) else {}
    gemini_cfg = llm_cfg.get("gemini") if isinstance(llm_cfg.get("gemini"), Mapping) else {}
    main_provider = _clean_str(llm_cfg.get("provider") or "openai").lower()

    sel_key = _pick_first_key(sel_cfg.get("api_key"))
    sel_base = _clean_str(sel_cfg.get("base_url")).rstrip("/")
    sel_model = _clean_str(sel_cfg.get("model"))

    trig_key = _pick_first_key(trigger_cfg.get("api_key"))
    trig_base = _clean_str(trigger_cfg.get("base_url")).rstrip("/")
    trig_model = _clean_str(trigger_cfg.get("model"))

    oa_key = _pick_first_key(openai_cfg.get("api_keys") or openai_cfg.get("api_key"))
    oa_base = _clean_str(openai_cfg.get("base_url")).rstrip("/")
    oa_model = _clean_str(openai_cfg.get("model"))

    gm_key = _pick_first_key(gemini_cfg.get("api_keys") or gemini_cfg.get("api_key"))
    gm_base = _clean_str(gemini_cfg.get("base_url") or "https://generativelanguage.googleapis.com").rstrip("/")
    gm_model = _clean_str(gemini_cfg.get("model"))

    # 1) 独立 selector 或 trigger_llm（均为 OpenAI 兼容协议）
    has_custom_sel = bool(sel_key or sel_base or sel_model)
    has_trigger = bool(trig_key or trig_base or trig_model)

    if has_custom_sel or has_trigger or main_provider != "gemini":
        api_key = sel_key or trig_key or oa_key
        base_url = sel_base or trig_base or oa_base or "https://api.openai.com/v1"
        model = sel_model or trig_model or oa_model
        if api_key and model:
            return SelectorEndpoint(
                provider="openai",
                api_key=api_key,
                base_url=base_url,
                model=model,
                timeout_seconds=timeout_seconds,
                confidence_threshold=confidence_threshold,
            )

    # 2) 主模型为 Gemini 或 OpenAI 不可用时回退 Gemini
    if gm_key and gm_model:
        return SelectorEndpoint(
            provider="gemini",
            api_key=gm_key,
            base_url=gm_base,
            model=gm_model,
            timeout_seconds=timeout_seconds,
            confidence_threshold=confidence_threshold,
        )

    return None


def parse_selector_reply(
    text: str,
    valid_positions: set[int],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> int | None:
    """解析选曲器输出的 JSON（兼容 markdown 代码围栏与前后杂文）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw[3:]
        if raw.lower().startswith("json"):
            raw = raw[4:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None

    if not isinstance(data, Mapping):
        return None
    pos = data.get("position")
    if isinstance(pos, bool) or not isinstance(pos, int) or pos not in valid_positions:
        return None
    conf = data.get("confidence", 0)
    if isinstance(conf, bool) or not isinstance(conf, (int, float)):
        conf = 0.0
    if len(valid_positions) > 1 and float(conf) < confidence_threshold:
        return None
    return pos


def build_selector_prompt(
    request_desc: str, candidates: Sequence[MusicCandidateSummary]
) -> str:
    lines = [
        f"{c.position}. {c.title} | 时长 {c.duration} | 搜索标题 {c.search_title} | 分P {c.page_title}"
        for c in candidates
    ]
    return (
        f"用户想听：{request_desc}\n"
        "以下是候选：\n"
        + "\n".join(lines)
        + "\n\n"
        "选择最符合用户想听的那一首歌的序号。歌名精确或完整匹配优先；"
        "用户给出歌手时，候选标题、搜索标题或分P标题中的歌手线索是重要佐证；"
        "必须遵守用户明确的版本偏好；未指定版本时优先普通完整录音，"
        "Live、翻唱、AI、Remix、DJ、伴奏、MV 等标签只是证据，不能据此直接排除；"
        "时长只用于识别明显片段或不合理结果。\n"
        '只输出 JSON：{"position": 序号, "confidence": 0到1}。'
        '没有可信候选时输出 {"position": 0, "confidence": 0}。'
    )


class FastMusicSelector:
    """用低延迟模型从前 5 条候选中直接判定高置信匹配项。"""

    def __init__(self, session: Any, *, proxy: str | None = None) -> None:
        self._session = session
        self._proxy = (proxy or "").strip() or None

    async def select_position(
        self,
        *,
        config: Any,
        request_desc: str,
        candidates: Sequence[MusicCandidateSummary],
    ) -> int | None:
        sliced = tuple(candidates)[:SELECTOR_MAX_CANDIDATES]
        if not sliced:
            return None
        if len(sliced) == 1:
            return sliced[0].position

        endpoint = resolve_selector_endpoint(config)
        if endpoint is None:
            return None

        prompt = build_selector_prompt(request_desc, sliced)
        valid_positions = {c.position for c in sliced}
        try:
            if endpoint.provider == "gemini":
                reply_text = await self._call_gemini(endpoint, prompt)
            else:
                reply_text = await self._call_openai(endpoint, prompt)
        except Exception:
            return None

        return parse_selector_reply(
            reply_text,
            valid_positions,
            confidence_threshold=endpoint.confidence_threshold,
        )

    async def _call_openai(self, endpoint: SelectorEndpoint, prompt: str) -> str:
        base = endpoint.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload = {
            "model": endpoint.model,
            "messages": [
                {"role": "system", "content": _SELECTOR_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 128,
        }
        headers = {
            "Authorization": f"Bearer {endpoint.api_key}",
            "Content-Type": "application/json",
        }
        post_kwargs: dict[str, Any] = {
            "json": payload,
            "headers": headers,
            "timeout": aiohttp.ClientTimeout(total=endpoint.timeout_seconds),
        }
        if self._proxy:
            post_kwargs["proxy"] = self._proxy

        async with self._session.post(url, **post_kwargs) as resp:
            if int(getattr(resp, "status", 0)) >= 400:
                return ""
            data = await resp.json()
        choices = data.get("choices") if isinstance(data, Mapping) else None
        if not isinstance(choices, list) or not choices:
            return ""
        message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
        content = message.get("content") if isinstance(message, Mapping) else ""
        return str(content or "")

    async def _call_gemini(self, endpoint: SelectorEndpoint, prompt: str) -> str:
        base = endpoint.base_url.rstrip("/")
        url = f"{base}/v1beta/models/{endpoint.model}:generateContent?key={endpoint.api_key}"
        payload = {
            "system_instruction": {"parts": [{"text": _SELECTOR_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 128},
        }
        post_kwargs: dict[str, Any] = {
            "json": payload,
            "headers": {"Content-Type": "application/json"},
            "timeout": aiohttp.ClientTimeout(total=endpoint.timeout_seconds),
        }
        if self._proxy:
            post_kwargs["proxy"] = self._proxy

        async with self._session.post(url, **post_kwargs) as resp:
            if int(getattr(resp, "status", 0)) >= 400:
                return ""
            data = await resp.json()
        candidates = data.get("candidates") if isinstance(data, Mapping) else None
        if not isinstance(candidates, list) or not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        if not isinstance(parts, list):
            return ""
        return "".join(
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, Mapping) and part.get("thought") is not True
        )

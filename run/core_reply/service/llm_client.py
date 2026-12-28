"""
llm_client.py
LLM客户端 —— 封装 OpenAI 兼容接口 & Gemini 接口的异步调用
支持：
  - 流式/非流式底层自动处理，对外统一返回纯文本(str)
  - 防网关超时：内部流式分块接收后自动拼接拼接
  - 自动拦截流式传输(SSE)中的工具调用(Function Calling)并静默执行
"""

import asyncio
import itertools
import json
import traceback
import inspect
from typing import List, Dict, Optional, Any, AsyncGenerator, Tuple, Callable, Awaitable

import httpx

from run.core_reply.service.exceptions import (
    DEFAULT_REJECTED_RESPONSE_KEYWORDS,
    DEFAULT_REJECTED_RESPONSE_MODELS,
    LLMResponseError,
    normalize_rejected_list,
    validate_response_content,
    validate_response_model,
)
from run.core_reply.service.reply_processor import strip_thinking

from framework_common.utils.system_logger import get_logger
from framework_common.framework_util.yamlLoader import YAMLManager  # 【新增】引入框架配置管理器
from framework_common.database_util.token_usage import extract_api_usage, resolve_and_record_usage

logger=get_logger(__name__)

# Gemini 官方推荐与逆向中转绕过校验签名常量
# 参考: https://ai.google.dev/gemini-api/docs/thought-signatures#faqs
DUMMY_THOUGHT_SIGNATURE = "skip_thought_signature_validator" 

class LLMClient:

    def __init__(self, config, custom_llm_cfg: Optional[Dict[str, Any]] = None, default_scene: str = "core_reply"):
        self.cfg = config
        self.default_scene: str = default_scene or "core_reply"
        core_lcfg: Dict[str, Any] = {}
        if hasattr(config, "core_reply") and hasattr(config.core_reply, "config"):
            core_lcfg = config.core_reply.config.get("llm", {}) or {}
        elif isinstance(config, dict):
            core_lcfg = config.get("llm", {}) or {}

        if custom_llm_cfg is not None:
            lcfg = custom_llm_cfg
            self._uses_custom_cfg = True
        else:
            lcfg = core_lcfg
            self._uses_custom_cfg = False
        self.provider: str = lcfg.get("provider", "openai").lower()

        # 是否在底层使用流式请求防超时
        self.use_stream: bool = lcfg.get("stream", False)
        self.max_tool_rounds: int = int(lcfg.get("max_tool_rounds", 10))

        # 视同生成失败的回复模型列表与回复内容关键字
        if "rejected_response_models" in lcfg:
            raw_rejected_models = lcfg.get("rejected_response_models")
        elif "rejected_response_models" in core_lcfg:
            raw_rejected_models = core_lcfg.get("rejected_response_models")
        else:
            raw_rejected_models = DEFAULT_REJECTED_RESPONSE_MODELS
        self._rejected_models: Tuple[str, ...] = normalize_rejected_list(
            raw_rejected_models,
            DEFAULT_REJECTED_RESPONSE_MODELS,
            strip_items=True,
        )

        if "rejected_response_keywords" in lcfg:
            raw_rejected_keywords = lcfg.get("rejected_response_keywords")
        elif "rejected_response_keywords" in core_lcfg:
            raw_rejected_keywords = core_lcfg.get("rejected_response_keywords")
        else:
            raw_rejected_keywords = DEFAULT_REJECTED_RESPONSE_KEYWORDS
        self._rejected_keywords: Tuple[str, ...] = normalize_rejected_list(
            raw_rejected_keywords,
            DEFAULT_REJECTED_RESPONSE_KEYWORDS,
            strip_items=False,
        )

        # --- OpenAI 兼容配置
        oa = lcfg.get("openai", {})
        raw_keys = oa.get("api_keys", [])
        if isinstance(raw_keys, str):
            raw_keys = [raw_keys]
        self._oa_keys: List[str] = [k for k in raw_keys if k]
        self._oa_model: str = oa.get("model", "gpt-3.5-turbo")
        self._oa_base_url: str = oa.get("base_url", "https://api.openai.com").rstrip("/")
        self.no_extra_paramters: bool =oa.get("no_extra_paramters",False)
        self._oa_temperature: float = float(oa.get("temperature", 1.0))
        self._oa_max_tokens: int = int(oa.get("max_tokens", 1024)) if not oa.get("max_completion_tokens") else None
        self._oa_max_completion_tokens=int(oa.get("max_completion_tokens")) if oa.get("max_completion_tokens") else None
        self.enable_thought_signature: bool = bool(oa.get("enable_thought_signature", False))

        # --- Gemini 配置
        gm = lcfg.get("gemini", {})
        self._gm_keys: List[str] = gm.get("api_keys",[])
        self._gm_model: str = gm.get("model", "gemini-2.0-flash-001")
        self._gm_base_url: str = gm.get("base_url", "https://generativelanguage.googleapis.com").rstrip("/")
        self._gm_temperature: float = float(gm.get("temperature", 1.0))
        self._gm_max_tokens: int = int(gm.get("max_output_tokens", 1024))

        # 循环迭代器（多key轮询）
        self._oa_key_cycle = itertools.cycle(self._oa_keys) if self._oa_keys else itertools.cycle([""])
        self._gm_key_cycle = itertools.cycle(self._gm_keys) if self._gm_keys else itertools.cycle([""])

        # httpx 共享客户端 (有界连接池 + 空闲连接自动回收，防止长挂机累积 TLS/socket 缓存)
        limits = httpx.Limits(
            max_keepalive_connections=20,
            max_connections=60,
            keepalive_expiry=30.0,
        )
        self._http: Optional[httpx.AsyncClient] = httpx.AsyncClient(timeout=360.0, limits=limits)

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            limits = httpx.Limits(
                max_keepalive_connections=20,
                max_connections=60,
                keepalive_expiry=30.0,
            )
            self._http = httpx.AsyncClient(timeout=360.0, limits=limits)
        return self._http

    @staticmethod
    def _resolve_usage_ids(event=None, usage_user_id=None, usage_group_id=None) -> Tuple[Any, Any]:
        uid = usage_user_id
        gid = usage_group_id
        if event is not None:
            if uid is None:
                uid = getattr(event, "user_id", None)
                if uid is None:
                    sender = getattr(event, "sender", None)
                    uid = getattr(sender, "user_id", None) if sender is not None else None
            if gid is None:
                gid = getattr(event, "group_id", None)
        return uid, gid

    # ------------------------------------------------------------------ 统一入口
    async def chat(
        self,
        messages: List[Dict[str, str]],
        system_prompt: str = "",
        tools=None,
        retries: int = 3,
        stream: Optional[bool] = None,
        bot=None,
        event=None,
        model=None,
        on_intermediate_text: Optional[Callable[[str], Awaitable[None]]] = None,
        usage_scene: Optional[str] = None,
        usage_user_id: Optional[Any] = None,
        usage_group_id: Optional[Any] = None,
    ) -> Optional[str]:
        """
        发送对话请求。
        不论内部是否使用流式传输防止网关超时，对外统一返回最终合并好的纯文本 (str)。
        """
        self._sync_runtime_llm_config()
        should_stream = self.use_stream if stream is None else stream
        scene = usage_scene or getattr(self, "default_scene", "core_reply")
        uid, gid = self._resolve_usage_ids(event, usage_user_id, usage_group_id)

        while True:
            try:
                if should_stream:
                    return await self._chat_stream_with_retries(
                        messages, system_prompt, tools, retries, bot, event, model, on_intermediate_text,
                        usage_scene=scene, usage_user_id=uid, usage_group_id=gid,
                    )
                else:
                    return await self._chat_non_stream_with_retries(
                        messages, system_prompt, tools, retries, bot, event, model, on_intermediate_text,
                        usage_scene=scene, usage_user_id=uid, usage_group_id=gid,
                    )
            except LLMResponseError as e:
                logger.warning("Discarded upstream response (%s); retrying in 1 second", e)
                await asyncio.sleep(1)

    def _sync_runtime_llm_config(self) -> None:
        """从内存 YAMLManager 同步 provider / model / base_url，支持 WebUI 模型快切免重启生效。"""
        if getattr(self, "_uses_custom_cfg", False):
            return
        try:
            if hasattr(self.cfg, "core_reply") and hasattr(self.cfg.core_reply, "config"):
                lcfg = self.cfg.core_reply.config.get("llm", {}) or {}
            elif isinstance(self.cfg, dict):
                lcfg = self.cfg.get("llm", {}) or {}
            else:
                return
            next_provider = str(lcfg.get("provider", self.provider) or self.provider).lower()
            if next_provider:
                self.provider = next_provider
            oa = lcfg.get("openai", {}) or {}
            if oa.get("model"):
                self._oa_model = str(oa["model"])
            if oa.get("base_url"):
                self._oa_base_url = str(oa["base_url"]).rstrip("/")
            gm = lcfg.get("gemini", {}) or {}
            if gm.get("model"):
                self._gm_model = str(gm["model"])
            if gm.get("base_url"):
                self._gm_base_url = str(gm["base_url"]).rstrip("/")
        except Exception:
            pass

    # ==================================================================
    # 流式 (Stream) 执行引擎 (内部消费生成器，合并后返回)
    # ==================================================================
    async def _chat_stream_with_retries(
        self, messages, system_prompt, tools, retries, bot, event, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> Optional[str]:
        for attempt in range(retries):
            try:
                full_text = ""
                if self.provider == "gemini":
                    async for chunk in self._chat_gemini_stream(
                        messages, system_prompt, tools, bot, event, model, on_intermediate_text,
                        usage_scene=usage_scene, usage_user_id=usage_user_id, usage_group_id=usage_group_id,
                    ):
                        full_text += chunk
                else:
                    async for chunk in self._chat_openai_stream(
                        messages, system_prompt, tools, bot, event, model, on_intermediate_text,
                        usage_scene=usage_scene, usage_user_id=usage_user_id, usage_group_id=usage_group_id,
                    ):
                        full_text += chunk

                self._validate_response_content(full_text)
                cleaned_full = strip_thinking(full_text)
                return cleaned_full if cleaned_full else None
            except LLMResponseError:
                raise
            except Exception as e:
                if attempt < retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                else:
                    traceback.print_exc()
                    raise e
        return None

    async def _chat_openai_stream(
        self, messages: List[Dict], system_prompt: str, tools=None, bot=None, event=None, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> AsyncGenerator[str, None]:
        api_key = next(self._oa_key_cycle)
        url = f"{self._oa_base_url}/chat/completions"

        full_messages =[]
        if system_prompt:
            full_messages.append({"role": "system", "content": system_prompt})
        full_messages.extend(messages)
        tool_defs = self._build_openai_tool_defs(tools) if tools else None
        active_model = self._oa_model if not model else model
        #print(tool_defs)
        for _round in range(self.max_tool_rounds):
            req_messages = self._build_openai_messages(full_messages)
            payload = {
                "model": active_model,
                "messages": req_messages,

                #"max_tokens": self._oa_max_tokens,
                "stream": True
            }
            if not self.no_extra_paramters:
                payload["temperature"]=self._oa_temperature
                if self._oa_max_completion_tokens:
                    payload["max_completion_tokens"]=self._oa_max_completion_tokens
                elif self._oa_max_tokens:
                    payload["max_tokens"]=self._oa_max_tokens
                if tool_defs:
                    payload["tools"] = tool_defs
                    payload["tool_choice"] = "auto"

            http = await self._get_http()
            #print(full_messages)
            #traceback.print_stack()
            api_key=api_key.strip()
            async with http.stream(
                "POST", url, json=payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},timeout=360
            ) as resp:
                resp.raise_for_status()

                is_tool_call = False
                tool_calls_dict = {}
                round_text = ""
                round_reasoning = ""
                round_api_usage = None

                async for line in self._openai_response_lines(resp):
                    line = line.strip()
                    if not line or not line.startswith("data: "): continue
                    data_str = line[6:]
                    if data_str == "[DONE]": break
                    try:
                        data = json.loads(data_str)
                        self._validate_openai_response_model(data)
                        chunk_usage = extract_api_usage(data)
                        if chunk_usage is not None:
                            round_api_usage = chunk_usage
                        choices = data.get("choices", [])
                        if not choices:
                            continue
                        delta = choices[0].get("delta", {})

                        if "content" in delta and delta["content"]:
                            round_text += delta["content"]

                        r_chunk = delta.get("reasoning_content") or delta.get("reasoning")
                        if r_chunk and isinstance(r_chunk, str):
                            round_reasoning += r_chunk

                        if "tool_calls" in delta and delta["tool_calls"]:
                            is_tool_call = True
                            for tc in delta["tool_calls"]:
                                idx = tc.get("index", 0)
                                if idx not in tool_calls_dict:
                                    tool_calls_dict[idx] = {
                                        "id": tc.get("id", ""),
                                        "type": tc.get("type", "function"),
                                        "function": {"name": tc.get("function", {}).get("name", ""), "arguments": ""}
                                    }
                                else:
                                    if tc.get("id"): tool_calls_dict[idx]["id"] = tc["id"]
                                    if tc.get("type"): tool_calls_dict[idx]["type"] = tc["type"]
                                    if tc.get("function", {}).get("name"):
                                        tool_calls_dict[idx]["function"]["name"] = tc["function"]["name"]

                                for extra_k in ("thought_signature", "signature", "thoughtSignature", "extra_content"):
                                    if extra_k in tc and tc[extra_k]:
                                        tool_calls_dict[idx][extra_k] = tc[extra_k]

                                func = tc.get("function", {})
                                if "arguments" in func and func["arguments"]:
                                    tool_calls_dict[idx]["function"]["arguments"] += func["arguments"]
                    except json.JSONDecodeError:
                        pass

                round_tc_list = [tool_calls_dict[k] for k in sorted(tool_calls_dict.keys())] if is_tool_call else None
                resolve_and_record_usage(
                    api_usage=round_api_usage,
                    messages=req_messages,
                    tools=payload.get("tools"),
                    output_text=round_text,
                    reasoning_text=round_reasoning,
                    tool_calls=round_tc_list,
                    module=usage_scene,
                    provider="openai",
                    model=str(active_model or ""),
                    user_id=usage_user_id,
                    group_id=usage_group_id,
                )

                if round_text:
                    self._validate_response_content(round_text)
                cleaned_round_text = strip_thinking(round_text)
                if cleaned_round_text:
                    yield cleaned_round_text

                if not is_tool_call:
                    return

                if cleaned_round_text and on_intermediate_text:
                    await on_intermediate_text(cleaned_round_text)

                tool_calls_list = round_tc_list or []
                if self.enable_thought_signature:
                    for tc in tool_calls_list:
                        if not any(k in tc for k in ("thought_signature", "signature", "thoughtSignature")):
                            tc["thought_signature"] = DUMMY_THOUGHT_SIGNATURE
                full_messages.append({"role": "assistant", "content": cleaned_round_text or None, "tool_calls": tool_calls_list})
                tool_results, should_continue = await self._execute_openai_tool_calls(tool_calls_list, tools, bot, event, continue_on_none=not cleaned_round_text)

                if not should_continue:
                    return
                full_messages.extend(tool_results)

    async def _chat_gemini_stream(
        self, messages: List[Dict], system_prompt: str, tools=None, bot=None, event=None, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> AsyncGenerator[str, None]:
        api_key = next(self._gm_key_cycle)
        model=self._gm_model if not model else model
        url = f"{self._gm_base_url}/v1beta/models/{model}:streamGenerateContent?alt=sse&key={api_key}"

        gemini_tools = self._build_gemini_tool_defs(tools) if tools else None
        contents = self._build_gemini_contents(messages)
        for _round in range(self.max_tool_rounds):
            payload = {
                "contents": contents,
                "generationConfig": {"temperature": self._gm_temperature, "maxOutputTokens": self._gm_max_tokens},
            }
            if system_prompt:
                payload["system_instruction"] = {"parts":[{"text": system_prompt}]}
            if gemini_tools:
                payload["tools"] = gemini_tools

            http = await self._get_http()

            async with http.stream("POST", url, json=payload, headers={"Content-Type": "application/json"},timeout=360) as resp:
                resp.raise_for_status()

                is_tool_call = False
                func_call_parts_accum =[]
                round_text_parts = []
                round_thought_parts = []
                round_api_usage = None

                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data: "): continue
                    data_str = line[6:]
                    try:
                        data = json.loads(data_str)
                        self._validate_openai_response_model(data)
                        chunk_usage = extract_api_usage(data)
                        if chunk_usage is not None:
                            round_api_usage = chunk_usage
                        if "candidates" not in data or not data["candidates"]: continue
                        candidate = data["candidates"][0]
                        parts = candidate.get("content", {}).get("parts",[])

                        for part in parts:
                            if part.get("thought") is True:
                                if "text" in part and part["text"]:
                                    round_thought_parts.append(part["text"])
                                continue
                            if "text" in part:
                                round_text_parts.append(part["text"])
                            elif "functionCall" in part:
                                is_tool_call = True
                                func_call_parts_accum.append(part)
                    except json.JSONDecodeError:
                        pass

                round_text = "".join(round_text_parts)
                resolve_and_record_usage(
                    api_usage=round_api_usage,
                    messages=contents,
                    system_prompt=system_prompt,
                    tools=gemini_tools,
                    output_text=round_text,
                    reasoning_text="".join(round_thought_parts),
                    tool_calls=func_call_parts_accum or None,
                    module=usage_scene,
                    provider="gemini",
                    model=str(model or ""),
                    user_id=usage_user_id,
                    group_id=usage_group_id,
                )
                if round_text:
                    self._validate_response_content(round_text)
                cleaned_round_text = strip_thinking(round_text)
                if cleaned_round_text:
                    yield cleaned_round_text

                if not is_tool_call:
                    return

                if cleaned_round_text and on_intermediate_text:
                    await on_intermediate_text(cleaned_round_text)

                model_parts = []
                if cleaned_round_text:
                    model_parts.append({"text": cleaned_round_text})
                model_parts.extend(func_call_parts_accum)
                contents.append({"role": "model", "parts": model_parts})
                response_parts, should_continue = await self._execute_gemini_function_calls(func_call_parts_accum, tools, bot, event, continue_on_none=not cleaned_round_text)

                if not should_continue:
                    return
                contents.append({"role": "user", "parts": response_parts})

    # ==================================================================
    # 非流式 (Non-Stream) 传统执行引擎
    # ==================================================================
    async def _chat_non_stream_with_retries(
        self, messages, system_prompt, tools, retries, bot, event, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> Optional[str]:
        for attempt in range(retries):
            try:
                if self.provider == "gemini":
                    return await self._chat_gemini_non_stream(
                        messages, system_prompt, tools, bot, event, model, on_intermediate_text,
                        usage_scene=usage_scene, usage_user_id=usage_user_id, usage_group_id=usage_group_id,
                    )
                else:
                    return await self._chat_openai_non_stream(
                        messages, system_prompt, tools, bot, event, model, on_intermediate_text,
                        usage_scene=usage_scene, usage_user_id=usage_user_id, usage_group_id=usage_group_id,
                    )
            except LLMResponseError:
                raise
            except Exception as e:
                if attempt < retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                else:
                    traceback.print_exc()
                    raise e
        return None

    async def _chat_openai_non_stream(
        self, messages: List[Dict], system_prompt: str, tools=None, bot=None, event=None, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> Optional[str]:
        api_key = next(self._oa_key_cycle)
        url = f"{self._oa_base_url}/chat/completions"
        full_messages =[{"role": "system", "content": system_prompt}] if system_prompt else[]
        full_messages.extend(messages)
        tool_defs = self._build_openai_tool_defs(tools) if tools else None
        temp_model=model if model else self._oa_model
        accumulated_text = ""
        for _round in range(self.max_tool_rounds):
            req_messages = self._build_openai_messages(full_messages)
            payload: Dict[str, Any] = {
                "model": temp_model, "messages": req_messages,
                #"max_tokens": self._oa_max_tokens,
            }
            if not self.no_extra_paramters:
                payload["temperature"]=self._oa_temperature
                if self._oa_max_completion_tokens:
                    payload["max_completion_tokens"]=self._oa_max_completion_tokens
                elif self._oa_max_tokens:
                    payload["max_tokens"]=self._oa_max_tokens
                if tool_defs:
                    payload["tools"] = tool_defs
                    payload["tool_choice"] = "auto"

            http = await self._get_http()
            resp = await http.post(url, json=payload, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},timeout=360)
            resp.raise_for_status()
            data = resp.json()
            self._validate_openai_response_model(data)

            choice = data["choices"][0]
            message = choice["message"]
            finish_reason = choice.get("finish_reason", "")

            tool_calls = message.get("tool_calls")
            resolve_and_record_usage(
                api_usage=extract_api_usage(data),
                messages=req_messages,
                tools=payload.get("tools"),
                output_text=message.get("content") or "",
                reasoning_text=str(message.get("reasoning_content") or message.get("reasoning") or ""),
                tool_calls=tool_calls,
                module=usage_scene,
                provider="openai",
                model=str(temp_model or ""),
                user_id=usage_user_id,
                group_id=usage_group_id,
            )
            if not tool_calls:
                raw_part = message.get("content") or ""
                self._validate_response_content(accumulated_text + raw_part)
                final_text = accumulated_text + strip_thinking(raw_part)
                return strip_thinking(final_text) or None

            raw_text_before_tool = message.get("content") or ""
            self._validate_response_content(raw_text_before_tool)
            text_before_tool = strip_thinking(raw_text_before_tool)
            if text_before_tool and on_intermediate_text:
                await on_intermediate_text(text_before_tool)
            accumulated_text += text_before_tool

            if self.enable_thought_signature and isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict) and not any(k in tc for k in ("thought_signature", "signature", "thoughtSignature")):
                        tc["thought_signature"] = DUMMY_THOUGHT_SIGNATURE

            assistant_msg = dict(message)
            assistant_msg["content"] = text_before_tool or None
            full_messages.append(assistant_msg)
            tool_results, should_continue = await self._execute_openai_tool_calls(tool_calls, tools, bot, event, continue_on_none=not text_before_tool)

            if not should_continue:
                return strip_thinking(accumulated_text) or None
            full_messages.extend(tool_results)
        return None

    async def _chat_gemini_non_stream(
        self, messages: List[Dict], system_prompt: str, tools=None, bot=None, event=None, model=None, on_intermediate_text=None,
        usage_scene: str = "core_reply", usage_user_id=None, usage_group_id=None,
    ) -> Optional[str]:
        api_key = next(self._gm_key_cycle)
        temp_model=model if model else self._gm_model
        url = f"{self._gm_base_url}/v1beta/models/{temp_model}:generateContent?key={api_key}"
        contents = self._build_gemini_contents(messages)
        gemini_tools = self._build_gemini_tool_defs(tools) if tools else None
        accumulated_text = ""
        for _round in range(self.max_tool_rounds):
            payload: Dict[str, Any] = {
                "contents": contents,
                "generationConfig": {"temperature": self._gm_temperature, "maxOutputTokens": self._gm_max_tokens},
            }
            if system_prompt: payload["system_instruction"] = {"parts": [{"text": system_prompt}]}
            if gemini_tools: payload["tools"] = gemini_tools

            http = await self._get_http()
            resp = await http.post(url, json=payload, headers={"Content-Type": "application/json"},timeout=360)
            resp.raise_for_status()
            data = resp.json()
            self._validate_openai_response_model(data)

            candidate = data["candidates"][0]
            parts = candidate.get("content", {}).get("parts",[])
            func_call_parts =[p for p in parts if "functionCall" in p]
            text_parts =[p for p in parts if "text" in p and p.get("thought") is not True]
            thought_parts = [p for p in parts if "text" in p and p.get("thought") is True]

            resolve_and_record_usage(
                api_usage=extract_api_usage(data),
                messages=contents,
                system_prompt=system_prompt,
                tools=gemini_tools,
                output_text="".join(p.get("text", "") for p in text_parts),
                reasoning_text="".join(p.get("text", "") for p in thought_parts),
                tool_calls=func_call_parts or None,
                module=usage_scene,
                provider="gemini",
                model=str(temp_model or ""),
                user_id=usage_user_id,
                group_id=usage_group_id,
            )

            if not func_call_parts:
                raw_part = "".join(p["text"] for p in text_parts)
                self._validate_response_content(accumulated_text + raw_part)
                final_text = accumulated_text + strip_thinking(raw_part)
                return strip_thinking(final_text) or None

            raw_text_before_tool = "".join(p["text"] for p in text_parts)
            self._validate_response_content(raw_text_before_tool)
            text_before_tool = strip_thinking(raw_text_before_tool)
            if text_before_tool and on_intermediate_text:
                await on_intermediate_text(text_before_tool)
            accumulated_text += text_before_tool

            cleaned_text_parts = [{"text": text_before_tool}] if text_before_tool else []
            contents.append({"role": "model", "parts": cleaned_text_parts + func_call_parts})
            response_parts, should_continue = await self._execute_gemini_function_calls(func_call_parts, tools, bot, event, continue_on_none=not text_before_tool)

            if not should_continue:
                return strip_thinking(accumulated_text) or None
            contents.append({"role": "user", "parts": response_parts})
        return None

    # ==================================================================
    # 辅助构建与执行方法
    # ==================================================================
    async def _openai_response_lines(self, response):
        # Some gateways ignore stream=True and return a JSON response body.
        if "application/json" in response.headers.get("content-type", ""):
            await response.aread()
            data = response.json()
            self._validate_openai_response_model(data)
            for choice in data.get("choices", []):
                choice["delta"] = choice.get("message") or choice.get("delta") or dict(choice)
            yield "data: " + json.dumps(data)
        else:
            async for line in response.aiter_lines():
                yield line

    def _validate_openai_response_model(self, data):
        rejected_models = getattr(self, "_rejected_models", DEFAULT_REJECTED_RESPONSE_MODELS)
        validate_response_model(data, rejected_models=rejected_models)

    def _validate_response_content(self, content):
        rejected_keywords = getattr(self, "_rejected_keywords", DEFAULT_REJECTED_RESPONSE_KEYWORDS)
        validate_response_content(content, rejected_keywords=rejected_keywords)

    @staticmethod
    def _nonempty_content(content):
        """Fill empty transport content without removing messages or media."""
        if content is None or (isinstance(content, str) and not content.strip()):
            return "。"
        if isinstance(content, list):
            if not content:
                return "。"
            return [
                {**part, "text": LLMClient._nonempty_content(part.get("text"))}
                if isinstance(part, dict) and part.get("type") == "text" else part
                for part in content
            ]
        return content

    @staticmethod
    def _build_openai_messages(messages: List[Dict]) -> List[Dict]:
        """Copy messages for transport, retaining roles and local history."""
        result = []
        for message in messages:
            item = {key: value for key, value in message.items()
                    if key not in ("ts", "hour", "timestamp")}
            # Native assistant tool calls may omit text or use null content.
            if not (item.get("role") == "assistant" and item.get("tool_calls")
                    and item.get("content") is None):
                item["content"] = LLMClient._nonempty_content(item.get("content"))
            result.append(item)
        return result

    def _build_gemini_contents(self, messages: List[Dict]) -> List[Dict]:
        contents = []
        for msg in messages:
            role = "user" if msg["role"] == "user" else "model"
            content = self._nonempty_content(msg.get("content"))

            if isinstance(content, str):
                contents.append({"role": role, "parts": [{"text": content}]})

            elif msg.get("role") == "tool":
                contents.append({
                    "role": "user",
                    "parts": [{"functionResponse": {
                        "name": msg.get("name", ""),
                        "response": {"result": msg.get("content", "")}
                    }}]
                })

            elif isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            parts.append({"text": part["text"]})
                        elif part.get("type") == "image_url":
                            # 支持 OpenAI vision 格式：data URI 或普通 URL
                            url_val = part.get("image_url", {}).get("url", "")
                            if url_val.startswith("data:"):
                                # data:image/png;base64,<b64data>
                                try:
                                    header, b64data = url_val.split(",", 1)
                                    mime = header.split(":")[1].split(";")[0]
                                    parts.append({
                                        "inlineData": {
                                            "mimeType": mime,
                                            "data": b64data
                                        }
                                    })
                                except Exception:
                                    pass
                            else:
                                # 普通 URL —— Gemini 支持 fileUri
                                parts.append({"fileData": {"fileUri": url_val, "mimeType": "image/jpeg"}})
                        elif "functionCall" in part:
                            parts.append(part)
                if parts:
                    contents.append({"role": role, "parts": parts})

        return contents

    @staticmethod
    def _build_openai_tool_defs(tools) -> List[Dict]:
        """
        将工具定义转换为 OpenAI 标准格式：
        [{"type": "function", "function": {"name": ..., "description": ..., "parameters": {...}}}]

        输入支持：
        - 已是 OpenAI 格式的 list（直接透传）
        - dict，值为 {"func": callable, "declaration": <Gemini 格式 decl>}（_load_tools 产出的标准结构）
        - dict，值为已经是 OpenAI 格式的 dict（含 "type" 字段）
        - dict，值为纯 callable（降级，仅用函数名/docstring）
        """
        if isinstance(tools, list):
            return tools

        if not isinstance(tools, dict):
            return []

        result = []
        for name, val in tools.items():
            # ── 情况 1：标准结构 {"func": ..., "declaration": <Gemini decl>} ──
            if isinstance(val, dict) and "func" in val:
                decl = val.get("declaration")
                if isinstance(decl, dict):
                    # Gemini 格式：{"name": ..., "description": ..., "parameters": {...}}
                    params = decl.get("parameters", {"type": "object", "properties": {}})
                    # 确保 required 字段存在（Gemini 有时省略它）
                    if "required" not in params:
                        params = dict(params)  # 浅拷贝，不污染原始数据
                        params["required"] = []
                    result.append({
                        "type": "function",
                        "function": {
                            "name": decl.get("name", name),
                            "description": decl.get("description", f"调用 {name}"),
                            "parameters": params,
                        }
                    })
                else:
                    # 没有 declaration，降级用 docstring
                    func = val["func"]
                    result.append({
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": (getattr(func, "__doc__", None) or f"调用 {name}").strip(),
                            "parameters": {"type": "object", "properties": {}, "required": []},
                        }
                    })

            # ── 情况 2：已是 OpenAI 格式 {"type": "function", ...} ──
            elif isinstance(val, dict) and val.get("type") == "function":
                result.append(val)

            # ── 情况 3：旧式 {"declaration": ...} 结构（无 func 字段） ──
            elif isinstance(val, dict) and "declaration" in val:
                decl = val["declaration"]
                if isinstance(decl, dict):
                    # 可能是已包装好的 OpenAI 格式
                    if decl.get("type") == "function":
                        result.append(decl)
                    else:
                        # Gemini 格式
                        params = decl.get("parameters", {"type": "object", "properties": {}})
                        if "required" not in params:
                            params = dict(params)
                            params["required"] = []
                        result.append({
                            "type": "function",
                            "function": {
                                "name": decl.get("name", name),
                                "description": decl.get("description", f"调用 {name}"),
                                "parameters": params,
                            }
                        })

            # ── 情况 4：纯 callable（最低降级） ──
            elif callable(val):
                result.append({
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": (getattr(val, "__doc__", None) or f"调用 {name}").strip(),
                        "parameters": {"type": "object", "properties": {}, "required": []},
                    }
                })

        return result

    @staticmethod
    def _build_gemini_tool_defs(tools) -> List[Dict]:
        declarations =[]
        if isinstance(tools, dict):
            for name, val in tools.items():
                if isinstance(val, dict) and "declaration" in val:
                    decl = val["declaration"]
                    if "functionDeclarations" in decl:
                        declarations.extend(decl["functionDeclarations"])
                        continue
                    fn = decl.get("function", decl)
                    declarations.append({"name": fn.get("name", name), "description": fn.get("description", ""), "parameters": fn.get("parameters", {"type": "object", "properties": {}})})
                else:
                    declarations.append({"name": name, "description": getattr(val, "__doc__", f"调用 {name}") or "", "parameters": {"type": "object", "properties": {}}})
        return [{"functionDeclarations": declarations}] if declarations else[]

    async def _execute_openai_tool_calls(self, tool_calls: List[Dict], tools, bot=None, event=None, continue_on_none: bool = False) -> Tuple[List[Dict], bool]:
        """执行工具，动态注入上下文。若发生异常，自动终止下一轮调用防止死循环。"""
        func_map = {name: val["func"] if isinstance(val, dict) and "func" in val else val for name, val in tools.items()} if isinstance(tools, dict) else {}
        results =[]
        should_continue = True

        for tc in tool_calls:
            call_id, func_name = tc.get("id", ""), tc.get("function", {}).get("name", "")
            try: args = json.loads(tc.get("function", {}).get("arguments", "{}") or "{}")
            except: args = {}

            func = func_map.get(func_name)
            if not func:
                content = json.dumps({"error": f"未找到工具 {func_name}"}, ensure_ascii=False)
            else:
                try:
                    # 【核心修复】动态注入框架所需的对象
                    sig = inspect.signature(func)
                    if 'bot' in sig.parameters and bot is not None:
                        args['bot'] = bot
                    if 'event' in sig.parameters and event is not None:
                        args['event'] = event
                    if 'config' in sig.parameters:
                        # 【更新】通过单例获取全局 config
                        args['config'] = YAMLManager.get_instance()
                    logger.info(f"[MaiReply] 正在执行工具 {func_name}，参数: {args.keys()}")
                    ret = await func(**args) if asyncio.iscoroutinefunction(func) else await asyncio.to_thread(func, **args)

                    if ret is None:
                        # 仅在本轮没有文本时，为成功执行的无返回值工具补结果并续聊。
                        if continue_on_none:
                            ret = {"success": True}
                        else:
                            should_continue = False

                    content = json.dumps(ret, ensure_ascii=False) if not isinstance(ret, str) else ret
                except Exception as e:
                    traceback.print_exc()
                    logger.error(
                        f"[MaiReply] 执行工具 {func_name} 时发生系统异常: {e!r}",
                        exc_info=True,
                    )
                    content = json.dumps({"error": str(e)}, ensure_ascii=False)
                    # 【防刷屏死循环机制】遇到崩溃级别的异常，直接强制中断
                    should_continue = False

            results.append({"role": "tool", "tool_call_id": call_id, "content": content})

        return results, should_continue

    async def _execute_gemini_function_calls(self, func_call_parts: List[Dict], tools, bot=None, event=None, continue_on_none: bool = False) -> Tuple[List[Dict], bool]:
        func_map = {name: val["func"] if isinstance(val, dict) and "func" in val else val for name, val in tools.items()} if isinstance(tools, dict) else {}
        response_parts =[]
        should_continue = True

        for part in func_call_parts:
            fc = part["functionCall"]
            func_name, args = fc.get("name", ""), fc.get("args", {})

            func = func_map.get(func_name)
            if not func:
                result = {"error": f"未找到工具 {func_name}"}
            else:
                try:
                    # 【核心修复】动态注入框架所需的对象
                    sig = inspect.signature(func)
                    if 'bot' in sig.parameters and bot is not None:
                        args['bot'] = bot
                    if 'event' in sig.parameters and event is not None:
                        args['event'] = event
                    if 'config' in sig.parameters:
                        # 【更新】通过单例获取全局 config
                        args['config'] = YAMLManager.get_instance()

                    ret = await func(**args) if asyncio.iscoroutinefunction(func) else await asyncio.to_thread(func, **args)

                    if ret is None:
                        # 仅在本轮没有文本时，为成功执行的无返回值工具补结果并续聊。
                        if continue_on_none:
                            ret = {"success": True}
                        else:
                            should_continue = False

                    result = ret if isinstance(ret, dict) else {"result": str(ret)}
                except Exception as e:
                    logger.error(
                        f"[MaiReply] 执行工具 {func_name} 时发生系统异常: {e!r}",
                        exc_info=True,
                    )
                    result = {"error": str(e)}
                    # 【防刷屏死循环机制】遇到崩溃级别的异常，直接强制中断
                    should_continue = False

            response_parts.append({"functionResponse": {"name": func_name, "response": result}})

        return response_parts, should_continue

    async def aclose(self):
        if self._http and not self._http.is_closed:
            await self._http.aclose()

import httpx
from typing import Union, List, Dict, Any, Optional

from run.core_reply.service.reply_processor import strip_thinking
from framework_common.database_util.token_usage import extract_api_usage, resolve_and_record_usage


async def simplified_chat(
    base_url: str,
    prompt: Union[str, List[Dict[str, Any]]],
    model: str,
    api_key: str,
    system_prompt: str = "",
    usage_scene: str = "simple_chat",
    usage_user_id: Optional[Any] = None,
    usage_group_id: Optional[Any] = None,
) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    full_messages = []
    if system_prompt:
        full_messages.append({"role": "system", "content": system_prompt})

    if isinstance(prompt, str):
        full_messages.append({"role": "user", "content": prompt})
    elif isinstance(prompt, list):
        full_messages.extend(prompt)
    else:
        full_messages.append({"role": "user", "content": str(prompt)})

    data = {
        "model": model,
        "messages": full_messages
    }

    async with httpx.AsyncClient(headers=headers, timeout=60.0) as client:
        resp = await client.post(f"{base_url.rstrip('/')}/chat/completions", json=data)
        resp.raise_for_status()
        content = resp.json()
        msg_obj = content["choices"][0]["message"]
        raw_text = msg_obj.get("content") or ""
        resolve_and_record_usage(
            api_usage=extract_api_usage(content),
            messages=full_messages,
            output_text=raw_text,
            reasoning_text=str(msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or ""),
            module=usage_scene,
            provider="openai",
            model=str(model or ""),
            user_id=usage_user_id,
            group_id=usage_group_id,
        )
        return strip_thinking(raw_text)

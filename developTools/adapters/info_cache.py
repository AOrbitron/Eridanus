import asyncio
import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional

_VIRTUAL_SOURCES = frozenset({"webui", "telegram", "android"})
_DEFAULT_VIRTUAL_GROUP_IDS = frozenset({879886836, 222222})
_VIRTUAL_USER_IDS = frozenset({1000000, 111111111})
_VIRTUAL_EVENT_SOURCE: ContextVar[Optional[str]] = ContextVar("eridanus_virtual_event_source", default=None)


def _to_int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def is_virtual_group_id(group_id: Any, bot: Any = None) -> bool:
    if group_id is None:
        return False
    gid_int = _to_int_or_none(group_id)
    if gid_int is not None:
        if gid_int in _DEFAULT_VIRTUAL_GROUP_IDS:
            return True
        extra_gids = getattr(bot, "_virtual_group_ids", None) if bot is not None else None
        if extra_gids and gid_int in extra_gids:
            return True
    s = str(group_id).strip()
    return s.startswith("11111") and len(s) >= 11


def is_virtual_user_id(user_id: Any, event: Any = None) -> bool:
    if user_id is None:
        return False
    uid_int = _to_int_or_none(user_id)
    if uid_int is not None and uid_int in _VIRTUAL_USER_IDS:
        return True
    if event is not None:
        self_id = getattr(event, "self_id", None)
        if self_id is not None and str(user_id) == str(self_id):
            return True
    s = str(user_id).strip()
    return s.startswith("11111") and len(s) >= 11


def is_virtual_event(event: Any = None, bot: Any = None, group_id: Any = None, user_id: Any = None) -> bool:
    if _VIRTUAL_EVENT_SOURCE.get() is not None:
        return True
    if event is not None:
        if getattr(event, "from_secondary", False):
            return True
        if getattr(event, "adapter_source", None) in _VIRTUAL_SOURCES:
            return True
        if group_id is None:
            group_id = getattr(event, "group_id", None)
    if group_id is not None and is_virtual_group_id(group_id, bot=bot):
        return True
    if user_id is not None and is_virtual_user_id(user_id, event=event):
        return True
    return False


def virtual_group_label(group_id: Any, event: Any = None) -> str:
    src = (getattr(event, "adapter_source", None) if event is not None else None) or _VIRTUAL_EVENT_SOURCE.get()
    if src == "telegram" or (group_id is not None and str(group_id).startswith("11111")):
        return "Telegram群聊"
    if src == "android" or _to_int_or_none(group_id) == 222222:
        return "Android桌面"
    if src == "webui" or _to_int_or_none(group_id) == 879886836:
        return "WebUI对话"
    return str(group_id) if group_id is not None else "虚拟对话"


def enter_virtual_event_context(event_instance: Any):
    if event_instance is None:
        return None
    src = getattr(event_instance, "adapter_source", None)
    if getattr(event_instance, "from_secondary", False) or src in _VIRTUAL_SOURCES:
        return _VIRTUAL_EVENT_SOURCE.set(src or "webui")
    gid = getattr(event_instance, "group_id", None)
    if gid is not None and is_virtual_group_id(gid):
        return _VIRTUAL_EVENT_SOURCE.set("telegram" if str(gid).startswith("11111") else "webui")
    return None


def exit_virtual_event_context(token: Any) -> None:
    if token is not None:
        _VIRTUAL_EVENT_SOURCE.reset(token)


def is_ok_api_response(value: Any) -> bool:
    return isinstance(value, dict) and value.get("status") == "ok" and bool(value.get("data"))


def clone_api_dict(value: Any) -> Any:
    """Return a shallow copy of an API response dict and its nested data dict."""
    if not isinstance(value, dict):
        return value
    cloned = dict(value)
    if isinstance(cloned.get("data"), dict):
        cloned["data"] = dict(cloned["data"])
    return cloned


class AsyncTTLCache:
    """Bounded in-memory TTL cache with singleflight deduplication for async lookups."""

    def __init__(self, default_ttl: float = 600.0, max_size: int = 5000) -> None:
        self.default_ttl = float(default_ttl)
        self.max_size = int(max_size)
        self._entries: Dict[Any, tuple[float, Any]] = {}
        self._inflight: Dict[Any, asyncio.Future] = {}

    def get(self, key: Any) -> tuple[bool, Any]:
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key, None)
            return False, None
        return True, value

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        now = time.monotonic()
        if len(self._entries) >= self.max_size:
            expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
            for k in expired:
                self._entries.pop(k, None)
            while len(self._entries) >= self.max_size:
                self._entries.pop(next(iter(self._entries)), None)
        effective_ttl = self.default_ttl if ttl is None else float(ttl)
        self._entries[key] = (now + effective_ttl, value)

    async def get_or_fetch(
        self,
        key: Any,
        fetcher: Callable[[], Any],
        *,
        ttl: Optional[float] = None,
        negative_ttl: Optional[float] = None,
        negative_value: Any = None,
        no_cache: bool = False,
        should_cache: Optional[Callable[[Any], bool]] = None,
        clone: Optional[Callable[[Any], Any]] = None,
    ) -> Any:
        if not no_cache:
            hit, cached = self.get(key)
            if hit:
                return clone(cached) if clone else cached

        waiter = self._inflight.get(key)
        if waiter is not None:
            res = await asyncio.shield(waiter)
            return clone(res) if clone else res

        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._inflight[key] = waiter
        res = negative_value
        try:
            res = await fetcher()
            cacheable = should_cache(res) if should_cache else bool(res)
            if cacheable:
                stored = clone(res) if clone else res
                self.set(key, stored, ttl=ttl)
            elif negative_ttl is not None:
                self.set(key, negative_value, ttl=negative_ttl)
            return clone(res) if clone else res
        except Exception:
            if negative_ttl is not None:
                self.set(key, negative_value, ttl=negative_ttl)
            raise
        finally:
            self._inflight.pop(key, None)
            if not waiter.done():
                waiter.set_result(res)

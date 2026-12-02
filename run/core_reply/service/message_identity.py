"""One identity-preserving text representation for observation, trigger and reply."""
import asyncio

from developTools.message.message_components import At, Text


def _value(obj, key):
    value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return str(value).strip() if value is not None else ''


def sender_display_name(event):
    sender, user = getattr(event, 'sender', None), getattr(event, 'user', None)
    return (_value(sender, 'card') or _value(user, 'card')
            or _value(sender, 'nickname') or _value(user, 'nickname')
            or _value(user, 'user_name') or str(event.user_id))


from developTools.adapters.info_cache import AsyncTTLCache

_IDENTITY_TTL = 600.0
_MAX_IDENTITY_CACHE = 4096


def _bot_identity_cache(bot) -> AsyncTTLCache:
    cache = getattr(bot, '_message_identity_cache', None)
    if cache is None:
        cache = AsyncTTLCache(default_ttl=_IDENTITY_TTL, max_size=_MAX_IDENTITY_CACHE)
        try:
            setattr(bot, '_message_identity_cache', cache)
        except Exception:
            pass
    return cache


def _cache_identity_name(bot, group_id, user_id, name, ttl=_IDENTITY_TTL):
    if bot is None or not user_id or not name:
        return
    key = ('group:' + str(group_id) if group_id is not None else 'private', str(user_id))
    _bot_identity_cache(bot).set(key, name, ttl=ttl)


def _lookup_passive_adapter_name(bot, group_id, user_id) -> str:
    """Read already-received adapter cache only; never trigger a network API call."""
    info_cache = getattr(bot, '_info_ttl_cache', None)
    if info_cache is None:
        return ''
    try:
        uid = int(user_id)
        keys = [('group_member_info', int(group_id), uid)] if group_id is not None else []
        keys.append(('stranger_info', uid))
        for k in keys:
            hit, res = info_cache.get(k)
            if hit and isinstance(res, dict):
                data = res.get('data', res)
                name = _value(data, 'card') or _value(data, 'nickname') or _value(data, 'user_name')
                if name:
                    return name
    except (TypeError, ValueError):
        pass
    return ''


async def resolve_user_name(bot, event, user_id, group_id, fallback=''):
    """Resolve display name from event/local passive cache without calling QQ profile APIs."""
    uid_str = str(user_id)
    is_sender = uid_str == str(getattr(event, 'user_id', ''))
    sender = getattr(event, 'sender', None) if is_sender else None
    user = getattr(event, 'user', None) if is_sender else None
    name_from_event = (
        _value(sender, 'card') or _value(user, 'card')
        or _value(sender, 'nickname') or _value(user, 'nickname')
        or _value(sender, 'user_name') or _value(user, 'user_name')
    )
    if name_from_event:
        _cache_identity_name(bot, group_id, uid_str, name_from_event)
        return name_from_event

    key = ('group:' + str(group_id) if group_id is not None else 'private', uid_str)
    hit, cached_name = _bot_identity_cache(bot).get(key)
    if hit and cached_name:
        return cached_name

    passive_name = _lookup_passive_adapter_name(bot, group_id, user_id)
    if passive_name:
        _cache_identity_name(bot, group_id, uid_str, passive_name)
        return passive_name

    return (sender_display_name(event) if is_sender else '') or fallback or f'未知用户({user_id})'


def _normalize_bot_ids(bot_self_id) -> set:
    if bot_self_id is None:
        return set()
    if isinstance(bot_self_id, (set, frozenset, list, tuple)):
        return {str(item) for item in bot_self_id if item is not None}
    return {str(bot_self_id)}


def render_message_text(event, bot_self_id=None, bot_name='', names=None, fallback=''):
    parts = []
    names = names or {}
    bot_ids = _normalize_bot_ids(bot_self_id)
    for component in getattr(event, 'message_chain', None) or []:
        if isinstance(component, Text):
            parts.append(component.text)
        elif isinstance(component, At):
            uid = str(component.qq)
            if uid == '0':
                parts.append('[@全体成员，非单独艾特机器人]')
            elif uid in bot_ids:
                parts.append(f'[@{bot_name or "机器人"}，QQ: {uid}，机器人自身]')
            else:
                name = names.get(uid) or component.name or f'未知用户({uid})'
                parts.append(f'[@{name}，QQ: {uid}，非机器人]')
    return ''.join(parts).strip() or fallback.strip()


async def resolve_message_text(event, bot, bot_name=''):
    bot_id = getattr(bot, 'id', None)
    event_self_id = getattr(event, 'self_id', None)
    bot_ids = {str(x) for x in (bot_id, event_self_id) if x is not None}
    group_id = getattr(event, 'group_id', None)
    sender_uid = getattr(event, 'user_id', None)
    if sender_uid is not None:
        sender = getattr(event, 'sender', None)
        user = getattr(event, 'user', None)
        sender_name = (
            _value(sender, 'card') or _value(user, 'card')
            or _value(sender, 'nickname') or _value(user, 'nickname')
            or _value(sender, 'user_name') or _value(user, 'user_name')
        )
        if sender_name:
            _cache_identity_name(bot, group_id, str(sender_uid), sender_name)
    targets = {str(c.qq): c for c in getattr(event, 'message_chain', None) or []
               if isinstance(c, At) and str(c.qq) not in ({'0'} | bot_ids)}
    resolved = await asyncio.gather(*(resolve_user_name(
        bot, event, uid, group_id, component.name or '')
        for uid, component in targets.items()))
    return render_message_text(event, bot_ids, bot_name, dict(zip(targets, resolved)),
                               fallback=getattr(event, 'pure_text', '') or '')

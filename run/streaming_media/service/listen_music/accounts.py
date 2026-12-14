from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import inspect
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Literal, TypeAlias

_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_BILI_DYNAMIC_COOKIE_MAP = (
    ("sessdata", "SESSDATA"),
    ("dedeuserid", "DedeUserID"),
    ("bili_jct", "bili_jct"),
    ("buvid3", "buvid3"),
    ("ac_time_value", "ac_time_value"),
)

CredentialSource: TypeAlias = Literal["local", "bili_dynamic", "anonymous"]
FallbackCookieGetter: TypeAlias = Callable[
    [], Mapping[str, str] | Awaitable[Mapping[str, str] | None] | None
]


class AccountError(RuntimeError):
    """账号凭证相关用户安全错误。"""


class CredentialStoreError(AccountError):
    """凭证文件读写或格式解析失败。"""


@dataclass(frozen=True, slots=True)
class AccountProfile:
    display_name: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {"display_name": self.display_name}


@dataclass(frozen=True, slots=True)
class AccountCredentials:
    cookies: Mapping[str, str] = field(repr=False)
    profile: AccountProfile = field(default_factory=AccountProfile)
    saved_at: float = 0.0


@dataclass(frozen=True, slots=True)
class AccountStatus:
    source: CredentialSource
    display_name: str | None = None
    storage_error: str | None = None


def normalize_cookies(value: Mapping[str, Any] | None) -> dict[str, str]:
    """清洗并校验 Cookie 键值，防止非法头字符注入。"""
    if not isinstance(value, Mapping):
        return {}
    cookies: dict[str, str] = {}
    for raw_name, raw_value in value.items():
        if not isinstance(raw_name, str) or raw_value is None:
            continue
        name = raw_name.strip()
        cookie = str(raw_value).strip()
        if (
            not name
            or not cookie
            or len(name) > 256
            or len(cookie) > 8192
            or "\r" in name
            or "\n" in name
            or "\r" in cookie
            or "\n" in cookie
            or ";" in cookie
            or not _COOKIE_NAME_RE.fullmatch(name)
        ):
            continue
        cookies[name] = cookie
    return cookies


def map_bili_dynamic_cookies(raw: Mapping[str, Any] | None) -> dict[str, str]:
    """将 Eridanus bili_dynamic SQLite 中的小写字段映射为标准 Bilibili Cookie 名。"""
    if not isinstance(raw, Mapping):
        return {}
    mapped: dict[str, str] = {}
    for src_key, target_name in _BILI_DYNAMIC_COOKIE_MAP:
        value = raw.get(src_key) or raw.get(target_name)
        if value:
            mapped[target_name] = str(value).strip()
    return normalize_cookies(mapped)


async def read_bili_dynamic_cookies() -> dict[str, str]:
    """只读方式尝试复用 Eridanus SQLite 中 /bili login 保存的凭证。"""
    try:
        from framework_common.database_util.ManShuoDrawCompatibleDataBase import (
            AsyncSQLiteDatabase,
        )

        db = await AsyncSQLiteDatabase.get_instance()
        user_info = await db.read_user("bili_dynamic")
        if not isinstance(user_info, Mapping):
            return {}
        info = user_info.get("info")
        if not isinstance(info, Mapping):
            return {}
        raw_cookies = info.get("cookies")
        return map_bili_dynamic_cookies(raw_cookies if isinstance(raw_cookies, Mapping) else None)
    except Exception:
        return {}


def _normalize_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().replace("\x00", "")
    return cleaned[:240] or None


def _encode_credentials(record: AccountCredentials | None) -> bytes:
    payload: dict[str, object] = {"version": 1}
    if record is not None:
        payload["bilibili"] = {
            "cookies": dict(record.cookies),
            "profile": record.profile.as_dict(),
            "saved_at": record.saved_at,
        }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _decode_credentials(raw: bytes) -> AccountCredentials | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CredentialStoreError("账号凭证文件无法读取") from exc
    if not isinstance(payload, Mapping) or payload.get("version") != 1:
        raise CredentialStoreError("账号凭证文件格式不受支持")

    raw_record = payload.get("bilibili")
    if raw_record is None:
        return None
    if not isinstance(raw_record, Mapping):
        raise CredentialStoreError("账号凭证文件格式不正确")
    cookies = normalize_cookies(raw_record.get("cookies"))
    if not cookies:
        return None
    raw_profile = raw_record.get("profile")
    display_name = (
        _normalize_name(raw_profile.get("display_name"))
        if isinstance(raw_profile, Mapping)
        else None
    )
    saved_at = raw_record.get("saved_at")
    return AccountCredentials(
        cookies=cookies,
        profile=AccountProfile(display_name=display_name),
        saved_at=float(saved_at) if isinstance(saved_at, (int, float)) else 0.0,
    )


class CredentialStore:
    """跨平台原子读写的插件独立凭证文件（data/listen_music/accounts.json）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    async def load(self) -> AccountCredentials | None:
        return await asyncio.to_thread(self._load_sync)

    async def save(self, record: AccountCredentials | None) -> None:
        await asyncio.to_thread(self._write_sync, _encode_credentials(record))

    async def delete(self) -> bool:
        return await asyncio.to_thread(self._delete_sync)

    def _load_sync(self) -> AccountCredentials | None:
        if not self.path.exists():
            return None
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise CredentialStoreError("账号凭证文件无法读取") from exc
        return _decode_credentials(raw)

    def _delete_sync(self) -> bool:
        if not self.path.exists():
            return False
        try:
            self.path.unlink()
            return True
        except OSError as exc:
            raise CredentialStoreError("无法删除账号凭证文件") from exc

    def _write_sync(self, payload: bytes) -> None:
        temp_path: Path | None = None
        fd: int | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            temp_path = Path(temp_name)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fp:
                fd = None
                fp.write(payload)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            raise CredentialStoreError("账号凭证文件无法保存") from exc
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass


class AccountManager:
    """按 独立 accounts.json > bili_dynamic SQLite > 匿名 的优先级解析 Bilibili 凭证。"""

    def __init__(
        self,
        store: CredentialStore,
        *,
        fallback_getter: FallbackCookieGetter | None = read_bili_dynamic_cookies,
    ) -> None:
        self._store = store
        self._fallback_getter = fallback_getter
        self._lock = asyncio.Lock()

    async def resolve_cookies(self) -> tuple[CredentialSource, dict[str, str], AccountProfile | None, str | None]:
        """返回 (source, cookies, local_profile, storage_error)，Cookie 仅限内存使用。"""
        storage_error: str | None = None
        try:
            local = await self._store.load()
        except CredentialStoreError as exc:
            local = None
            storage_error = str(exc)

        if local is not None and local.cookies:
            return "local", dict(local.cookies), local.profile, storage_error

        fallback = await self._read_fallback()
        if fallback:
            return "bili_dynamic", fallback, None, storage_error

        return "anonymous", {}, None, storage_error

    async def get_cookies(self) -> dict[str, str]:
        _, cookies, _, _ = await self.resolve_cookies()
        return cookies

    async def save_local_cookies(
        self,
        cookies: Mapping[str, Any],
        *,
        display_name: str | None = None,
    ) -> AccountCredentials:
        cleaned = normalize_cookies(cookies)
        if not cleaned:
            raise AccountError("登录未返回有效凭证")
        record = AccountCredentials(
            cookies=cleaned,
            profile=AccountProfile(display_name=_normalize_name(display_name)),
            saved_at=time.time(),
        )
        async with self._lock:
            await self._store.save(record)
        return record

    async def logout_local(self) -> bool:
        """仅删除插件独立凭证文件，不触碰 bili_dynamic 数据。"""
        async with self._lock:
            return await self._store.delete()

    async def get_status(
        self,
        *,
        profile_fetcher: Callable[[Mapping[str, str]], Awaitable[Any]] | None = None,
    ) -> AccountStatus:
        source, cookies, local_profile, storage_error = await self.resolve_cookies()
        if source == "anonymous":
            return AccountStatus(source="anonymous", display_name=None, storage_error=storage_error)

        display_name = local_profile.display_name if local_profile else None
        if profile_fetcher is not None and cookies:
            try:
                profile = await profile_fetcher(cookies)
                if profile is not None:
                    fetched_name = _normalize_name(getattr(profile, "display_name", None))
                    if fetched_name:
                        display_name = fetched_name
            except Exception:
                pass
        return AccountStatus(
            source=source,
            display_name=display_name,
            storage_error=storage_error,
        )

    async def _read_fallback(self) -> dict[str, str]:
        if self._fallback_getter is None:
            return {}
        try:
            raw = self._fallback_getter()
            if inspect.isawaitable(raw):
                raw = await raw
            return normalize_cookies(raw if isinstance(raw, Mapping) else None)
        except Exception:
            return {}

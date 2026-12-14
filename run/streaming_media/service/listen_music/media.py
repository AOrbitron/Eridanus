from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .models import LocalMedia, ResolvedAudio

_MEBIBYTE = 1024 * 1024


class MediaError(RuntimeError):
    """本地音频文件准备失败基类。"""


class MediaDownloadError(MediaError):
    """所有可用远程音频地址均下载失败。"""


class MediaTooLargeError(MediaError):
    """远程音频流超出当前交付模式的体积限制。"""


class FfmpegUnavailableError(MediaError):
    """宿主机未检测到 ffmpeg。"""


class MediaRemuxError(MediaError):
    """ffmpeg 封装 M4A 失败。"""


@dataclass(frozen=True, slots=True)
class MediaLimits:
    max_bytes: int
    max_duration_ms: int | None
    download_timeout_seconds: float

    def __post_init__(self) -> None:
        if self.max_bytes < 1:
            raise ValueError("max_bytes 必须为正整数")
        if self.max_duration_ms is not None and self.max_duration_ms < 1:
            raise ValueError("max_duration_ms 必须为正整数或 None")
        if self.download_timeout_seconds <= 0:
            raise ValueError("download_timeout_seconds 必须大于 0")


VOICE_MEDIA_LIMITS = MediaLimits(
    max_bytes=25 * _MEBIBYTE,
    max_duration_ms=15 * 60 * 1000,
    download_timeout_seconds=180.0,
)
DOWNLOAD_MEDIA_LIMITS = MediaLimits(
    max_bytes=100 * _MEBIBYTE,
    max_duration_ms=None,
    download_timeout_seconds=900.0,
)


def build_voice_limits(*, max_duration_minutes: int = 15, max_size_mb: int = 25) -> MediaLimits:
    minutes = max(1, int(max_duration_minutes))
    size_mb = max(1, int(max_size_mb))
    return MediaLimits(
        max_bytes=size_mb * _MEBIBYTE,
        max_duration_ms=minutes * 60 * 1000,
        download_timeout_seconds=180.0,
    )


def build_download_limits(*, max_size_mb: int = 100) -> MediaLimits:
    size_mb = max(1, int(max_size_mb))
    return MediaLimits(
        max_bytes=size_mb * _MEBIBYTE,
        max_duration_ms=None,
        download_timeout_seconds=900.0,
    )


@dataclass(frozen=True, slots=True)
class _DownloadedFile:
    path: Path
    mime_type: str


@dataclass(slots=True)
class _DeliveryLease:
    released: bool = False


class MediaStore:
    """管理临时音频文件的有界下载、无重编码封装、并发背压与即时删档。"""

    def __init__(
        self,
        session: Any,
        media_dir: str | Path,
        *,
        max_concurrent_deliveries: int = 4,
        ffmpeg_binary: str = "ffmpeg",
        proxy: str | None = None,
    ) -> None:
        if max_concurrent_deliveries < 1:
            raise ValueError("max_concurrent_deliveries 必须为正整数")

        self._session = session
        self._media_dir = Path(media_dir)
        self._max_concurrent = max_concurrent_deliveries
        self._delivery_slots = asyncio.Semaphore(max_concurrent_deliveries)
        self._state_lock = asyncio.Lock()
        self._preparations: set[asyncio.Task[Any]] = set()
        self._active_paths: dict[Path, _DeliveryLease] = {}
        self._has_started_preparation = False
        self._reclaiming_stale = False
        self._closed = False
        self._ffmpeg_path = shutil.which(ffmpeg_binary)
        self._proxy = (proxy or "").strip() or None

    @property
    def ffmpeg_available(self) -> bool:
        return bool(self._ffmpeg_path)

    @property
    def ffmpeg_path(self) -> str | None:
        return self._ffmpeg_path

    @property
    def max_concurrent_deliveries(self) -> int:
        return self._max_concurrent

    async def reclaim_stale(self) -> None:
        """仅允许在首次准备任务前调用，清理进程异常退出遗留文件。"""
        async with self._state_lock:
            self._raise_if_closed_locked()
            if self._has_started_preparation:
                raise MediaError("媒体准备已开始，不能清理启动遗留文件")
            if self._reclaiming_stale:
                raise MediaError("媒体目录正在清理启动遗留文件")
            self._reclaiming_stale = True
        try:
            try:
                await asyncio.to_thread(shutil.rmtree, self._media_dir)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise MediaError("无法清理上次运行遗留的媒体文件") from exc
        finally:
            async with self._state_lock:
                self._reclaiming_stale = False

    async def prepare(
        self,
        audio: ResolvedAudio,
        *,
        filename_stem: str,
        limits: MediaLimits = VOICE_MEDIA_LIMITS,
    ) -> LocalMedia:
        if _duration_exceeds_limit(audio.duration_ms, limits):
            raise MediaError(_duration_limit_message(limits))
        if not self._ffmpeg_path:
            raise FfmpegUnavailableError("宿主机未安装 ffmpeg，暂时无法听歌或下载歌曲")

        task = await self._begin_preparation()
        token = secrets.token_hex(16)
        downloaded: _DownloadedFile | None = None
        output_path: Path | None = None
        lease: _DeliveryLease | None = None
        handed_off = False
        preparation_finished = False
        try:
            await self._delivery_slots.acquire()
            lease = _DeliveryLease()
            await self._ensure_open()
            try:
                # 所有备用 CDN 共用单次交付总超时，防止慢流无限拉长排队时间
                downloaded = await asyncio.wait_for(
                    self._download_with_backups(audio, token, limits=limits),
                    timeout=limits.download_timeout_seconds,
                )
            except asyncio.TimeoutError as exc:
                raise MediaDownloadError("音源下载超时") from exc
            if audio.needs_remux:
                output_path = await self._remux_to_m4a(downloaded.path, token)
                mime_type = "audio/mp4"
            else:
                output_path = downloaded.path
                mime_type = downloaded.mime_type
                downloaded = None

            size_bytes = output_path.stat().st_size
            if size_bytes > limits.max_bytes:
                raise _too_large_error(limits)

            media = LocalMedia(
                path=output_path,
                filename=_filename_for(filename_stem, mime_type),
                mime_type=mime_type,
                size_bytes=size_bytes,
            )
            await self._register_path(output_path, lease)
            await self._finish_preparation(task)
            preparation_finished = True
            handed_off = True
            output_path = None
            return media
        except asyncio.CancelledError:
            raise
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError("无法处理音频文件") from exc
        finally:
            if downloaded is not None:
                _unlink_quietly(downloaded.path)
            if output_path is not None:
                _unlink_quietly(output_path)
            if lease is not None and not handed_off:
                await self._release_lease(lease)
            if not preparation_finished:
                await self._finish_preparation(task)

    async def release(self, media: LocalMedia) -> None:
        path = Path(media.path)
        async with self._state_lock:
            lease = self._active_paths.pop(path, None)
            if lease is not None:
                self._release_lease_locked(lease)
        if lease is not None:
            _unlink_quietly(path)

    async def aclose(self) -> None:
        current = asyncio.current_task()
        async with self._state_lock:
            if self._closed:
                return
            self._closed = True
            pending = tuple(
                t for t in self._preparations if t is not current and not t.done()
            )
            active_paths = tuple(self._active_paths)
            active_leases = tuple(self._active_paths.values())
            self._active_paths.clear()
            for lease in active_leases:
                self._release_lease_locked(lease)

        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for path in active_paths:
            _unlink_quietly(path)
        await asyncio.to_thread(shutil.rmtree, self._media_dir, ignore_errors=True)

    async def _begin_preparation(self) -> asyncio.Task[Any] | None:
        task = asyncio.current_task()
        async with self._state_lock:
            self._raise_if_closed_locked()
            if self._reclaiming_stale:
                raise MediaError("媒体服务正在清理启动遗留文件")
            self._has_started_preparation = True
            if task is not None:
                self._preparations.add(task)
        return task

    async def _finish_preparation(self, task: asyncio.Task[Any] | None) -> None:
        if task is None:
            return
        async with self._state_lock:
            self._preparations.discard(task)

    async def _ensure_open(self) -> None:
        async with self._state_lock:
            self._raise_if_closed_locked()

    async def _register_path(self, path: Path, lease: _DeliveryLease) -> None:
        async with self._state_lock:
            self._raise_if_closed_locked()
            self._active_paths[path] = lease

    async def _release_lease(self, lease: _DeliveryLease) -> None:
        async with self._state_lock:
            for path, active_lease in tuple(self._active_paths.items()):
                if active_lease is lease:
                    self._active_paths.pop(path)
                    break
            self._release_lease_locked(lease)

    def _release_lease_locked(self, lease: _DeliveryLease) -> None:
        if lease.released:
            return
        lease.released = True
        self._delivery_slots.release()

    def _raise_if_closed_locked(self) -> None:
        if self._closed:
            raise MediaError("媒体服务已关闭")

    async def _download_with_backups(
        self,
        audio: ResolvedAudio,
        token: str,
        *,
        limits: MediaLimits,
    ) -> _DownloadedFile:
        last_error: Exception | None = None
        for index, url in enumerate((audio.url, *audio.backup_urls)):
            try:
                downloaded = await self._download_one(
                    url,
                    headers=audio.headers,
                    fallback_mime=audio.mime_type,
                    token=f"{token}-{index}",
                    limits=limits,
                )
                if not _is_audio_mime(
                    downloaded.mime_type, allow_video=audio.needs_remux
                ):
                    _unlink_quietly(downloaded.path)
                    raise MediaDownloadError("音源返回了非音频内容")
                return downloaded
            except asyncio.CancelledError:
                raise
            except MediaError as exc:
                last_error = exc
        if isinstance(last_error, MediaTooLargeError):
            raise last_error
        raise MediaDownloadError("没有可下载的音频流") from last_error

    async def _download_one(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        fallback_mime: str | None,
        token: str,
        limits: MediaLimits,
    ) -> _DownloadedFile:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise MediaDownloadError("音源返回了无效地址")

        await asyncio.to_thread(self._media_dir.mkdir, parents=True, exist_ok=True)
        part_path = self._media_dir / f".{token}.part"
        _unlink_quietly(part_path)
        response_headers: Any = {}
        get_kwargs: dict[str, Any] = {
            "headers": dict(headers),
            "allow_redirects": True,
            "timeout": aiohttp.ClientTimeout(
                connect=15,
                sock_read=120,
                total=limits.download_timeout_seconds,
            ),
        }
        if self._proxy:
            get_kwargs["proxy"] = self._proxy

        try:
            async with self._session.get(url, **get_kwargs) as response:
                status = int(getattr(response, "status", 0))
                if status < 200 or status >= 300:
                    raise MediaDownloadError(f"音源请求失败（HTTP {status}）")
                response_headers = getattr(response, "headers", {})
                content_length = _content_length(response_headers)
                if content_length is not None and content_length > limits.max_bytes:
                    raise _too_large_error(limits)

                size_bytes = 0
                with part_path.open("wb") as target:
                    async for chunk in response.content.iter_chunked(128 * 1024):
                        if not chunk:
                            continue
                        size_bytes += len(chunk)
                        if size_bytes > limits.max_bytes:
                            raise _too_large_error(limits)
                        target.write(chunk)
        except asyncio.CancelledError:
            _unlink_quietly(part_path)
            raise
        except MediaError:
            _unlink_quietly(part_path)
            raise
        except Exception as exc:
            _unlink_quietly(part_path)
            raise MediaDownloadError("音源下载失败") from exc

        try:
            if not part_path.is_file() or part_path.stat().st_size == 0:
                raise MediaDownloadError("音源返回了空音频文件")

            mime_type = _media_mime(response_headers, fallback_mime)
            output_path = self._media_dir / f"{token}{_suffix_for_mime(mime_type)}"
            _unlink_quietly(output_path)
            os.replace(part_path, output_path)
            return _DownloadedFile(path=output_path, mime_type=mime_type)
        except asyncio.CancelledError:
            _unlink_quietly(part_path)
            raise
        except MediaError:
            _unlink_quietly(part_path)
            raise
        except OSError as exc:
            _unlink_quietly(part_path)
            raise MediaDownloadError("无法保存音频文件") from exc

    async def _remux_to_m4a(self, input_path: Path, token: str) -> Path:
        assert self._ffmpeg_path is not None
        output_path = self._media_dir / f"{token}.m4a"
        _unlink_quietly(output_path)
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                self._ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(input_path),
                "-vn",
                "-c:a",
                "copy",
                str(output_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await process.wait()
                except ProcessLookupError:
                    pass
            _unlink_quietly(output_path)
            raise
        except OSError as exc:
            _unlink_quietly(output_path)
            raise MediaRemuxError("无法启动 ffmpeg") from exc
        except Exception as exc:
            _unlink_quietly(output_path)
            raise MediaRemuxError("无法使用 ffmpeg 封装 Bilibili 音频") from exc

        if (
            process.returncode != 0
            or not output_path.is_file()
            or output_path.stat().st_size == 0
        ):
            _unlink_quietly(output_path)
            detail = stderr.decode("utf-8", "replace").strip()
            raise MediaRemuxError(
                "无法使用 ffmpeg 封装 Bilibili 音频"
                + (f"：{detail[:240]}" if detail else "")
            )
        return output_path


def _content_length(headers: Any) -> int | None:
    try:
        value = int(headers.get("Content-Length"))
    except (AttributeError, TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _duration_exceeds_limit(duration_ms: int | None, limits: MediaLimits) -> bool:
    return (
        duration_ms is not None
        and limits.max_duration_ms is not None
        and duration_ms > limits.max_duration_ms
    )


def _duration_limit_message(limits: MediaLimits) -> str:
    assert limits.max_duration_ms is not None
    duration_ms = limits.max_duration_ms
    if duration_ms % 60_000 == 0:
        limit_text = f"{duration_ms // 60_000} 分钟"
    elif duration_ms % 1_000 == 0:
        limit_text = f"{duration_ms // 1_000} 秒"
    else:
        limit_text = f"{duration_ms} 毫秒"
    return f"音频时长超过 {limit_text} 限制"


def _too_large_error(limits: MediaLimits) -> MediaTooLargeError:
    return MediaTooLargeError(
        f"音频文件超过 {_format_byte_limit(limits.max_bytes)} 限制"
    )


def _format_byte_limit(max_bytes: int) -> str:
    if max_bytes % _MEBIBYTE == 0:
        return f"{max_bytes // _MEBIBYTE} MiB"
    if max_bytes % 1024 == 0:
        return f"{max_bytes // 1024} KiB"
    return f"{max_bytes} B"


def _media_mime(headers: Any, fallback: str | None) -> str:
    raw = ""
    try:
        raw = str(headers.get("Content-Type") or "")
    except AttributeError:
        pass
    mime_type = raw.partition(";")[0].strip().lower()
    if mime_type and mime_type not in {
        "application/octet-stream",
        "binary/octet-stream",
    }:
        return mime_type
    if fallback:
        return fallback.partition(";")[0].strip().lower() or "audio/mpeg"
    return "audio/mpeg"


def _suffix_for_mime(mime_type: str) -> str:
    known = {
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "audio/aac": ".aac",
        "audio/flac": ".flac",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
    }
    if mime_type in known:
        return known[mime_type]
    guessed = mimetypes.guess_extension(mime_type, strict=False)
    return guessed if guessed and len(guessed) <= 8 else ".audio"


def _is_audio_mime(mime_type: str, *, allow_video: bool) -> bool:
    if mime_type.startswith("audio/"):
        return True
    return allow_video and mime_type in {"video/mp4", "application/mp4"}


def _filename_for(stem: str, mime_type: str) -> str:
    cleaned = "".join(
        "_" if ch in '<>:"/\\|?*\x00' or ord(ch) < 32 else ch
        for ch in stem.strip()
    ).strip(" .")
    compact = " ".join(cleaned.split())[:120].strip(" .")
    return f"{compact or 'music'}{_suffix_for_mime(mime_type)}"


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass

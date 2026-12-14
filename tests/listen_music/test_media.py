from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from run.streaming_media.service.listen_music.media import (
    DOWNLOAD_MEDIA_LIMITS,
    FfmpegUnavailableError,
    MediaDownloadError,
    MediaError,
    MediaLimits,
    MediaStore,
    MediaTooLargeError,
    VOICE_MEDIA_LIMITS,
)
from run.streaming_media.service.listen_music.models import ResolvedAudio


class _FakeContent:
    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self._chunks = chunks
        self._delay = delay

    async def iter_chunked(self, size: int):
        for chunk in self._chunks:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            yield chunk


class _FakeDownloadResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.status = status
        self.headers = headers or {"Content-Type": "audio/mp4"}
        self.content = _FakeContent(chunks if chunks is not None else [b"audio-bytes"], delay=delay)

    async def __aenter__(self) -> "_FakeDownloadResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeDownloadSession:
    def __init__(self, responses: dict[str, _FakeDownloadResponse]) -> None:
        self._responses = responses
        self.urls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeDownloadResponse:
        self.urls.append(url)
        return self._responses[url]


def _make_store(tmp_path: Path, session: Any, *, max_concurrent: int = 2) -> MediaStore:
    store = MediaStore(session, tmp_path / "media", max_concurrent_deliveries=max_concurrent)
    store._ffmpeg_path = "fake-ffmpeg"

    async def fake_remux(input_path: Path, token: str) -> Path:
        out = store._media_dir / f"{token}.m4a"
        out.write_bytes(input_path.read_bytes())
        return out

    store._remux_to_m4a = fake_remux  # type: ignore[method-assign]
    return store


@pytest.mark.asyncio
async def test_prepare_and_release_leaves_zero_files(tmp_path: Path) -> None:
    session = _FakeDownloadSession(
        {
            "https://bad.example/a.m4s": _FakeDownloadResponse(status=502),
            "https://good.example/a.m4s": _FakeDownloadResponse(
                status=200, chunks=[b"hello-audio-data"]
            ),
        }
    )
    store = _make_store(tmp_path, session)
    audio = ResolvedAudio(
        url="https://bad.example/a.m4s",
        backup_urls=("https://good.example/a.m4s",),
        mime_type="audio/mp4",
        duration_ms=120_000,
        needs_remux=True,
    )
    media = await store.prepare(audio, filename_stem='晴天:周杰伦/官方?', limits=VOICE_MEDIA_LIMITS)
    assert media.path.is_file()
    assert media.filename == "晴天_周杰伦_官方_.m4a"
    assert media.size_bytes == len(b"hello-audio-data")

    await store.release(media)
    assert not media.path.exists()
    assert list((tmp_path / "media").iterdir()) == []


@pytest.mark.asyncio
async def test_limits_enforce_size_duration_and_ffmpeg(tmp_path: Path) -> None:
    session = _FakeDownloadSession(
        {
            "https://big.example/a.m4s": _FakeDownloadResponse(
                status=200, chunks=[b"x" * 60, b"y" * 60]
            )
        }
    )
    store = _make_store(tmp_path, session)
    tight = MediaLimits(max_bytes=100, max_duration_ms=60_000, download_timeout_seconds=10.0)

    with pytest.raises(MediaError, match="时长超过"):
        await store.prepare(
            ResolvedAudio(url="https://big.example/a.m4s", duration_ms=61_000),
            filename_stem="long",
            limits=tight,
        )

    with pytest.raises(MediaTooLargeError, match="超过 100 B 限制"):
        await store.prepare(
            ResolvedAudio(url="https://big.example/a.m4s", duration_ms=30_000),
            filename_stem="big",
            limits=tight,
        )
    assert list((tmp_path / "media").iterdir()) == []

    # 缺少 ffmpeg 时不发起任何网络请求
    no_ffmpeg = MediaStore(session, tmp_path / "media2", ffmpeg_binary="nonexistent_ffmpeg_binary_xyz")
    with pytest.raises(FfmpegUnavailableError, match="宿主机未安装 ffmpeg"):
        await no_ffmpeg.prepare(
            ResolvedAudio(url="https://big.example/a.m4s", duration_ms=10_000),
            filename_stem="no_ff",
            limits=DOWNLOAD_MEDIA_LIMITS,
        )


@pytest.mark.asyncio
async def test_shared_timeout_across_backups_and_reclaim_stale(tmp_path: Path) -> None:
    stale_dir = tmp_path / "media"
    stale_dir.mkdir(parents=True)
    (stale_dir / "leftover.m4a").write_bytes(b"stale")

    session = _FakeDownloadSession(
        {
            "https://slow1.example/a.m4s": _FakeDownloadResponse(chunks=[b"a", b"b"], delay=0.15),
            "https://slow2.example/a.m4s": _FakeDownloadResponse(chunks=[b"c", b"d"], delay=0.15),
        }
    )
    store = _make_store(tmp_path, session)
    await store.reclaim_stale()
    assert not stale_dir.exists()

    with pytest.raises(MediaDownloadError, match="下载超时"):
        await store.prepare(
            ResolvedAudio(
                url="https://slow1.example/a.m4s",
                backup_urls=("https://slow2.example/a.m4s",),
                needs_remux=True,
            ),
            filename_stem="timeout",
            limits=MediaLimits(max_bytes=1024, max_duration_ms=None, download_timeout_seconds=0.08),
        )

    # 开始准备后禁止再次调用 reclaim_stale
    with pytest.raises(MediaError, match="不能清理启动遗留文件"):
        await store.reclaim_stale()
    await store.aclose()


@pytest.mark.asyncio
async def test_concurrency_semaphore_backpressure(tmp_path: Path) -> None:
    session = _FakeDownloadSession(
        {"https://ok.example/a.m4s": _FakeDownloadResponse(chunks=[b"ok"])}
    )
    store = _make_store(tmp_path, session, max_concurrent=1)
    audio = ResolvedAudio(url="https://ok.example/a.m4s", needs_remux=True)

    first = await store.prepare(audio, filename_stem="one")
    second_done = asyncio.Event()

    async def prepare_second():
        m = await store.prepare(audio, filename_stem="two")
        second_done.set()
        return m

    task = asyncio.create_task(prepare_second())
    await asyncio.sleep(0.05)
    assert not second_done.is_set()

    await store.release(first)
    second = await asyncio.wait_for(task, timeout=1.0)
    assert second_done.is_set()
    await store.release(second)
    await store.aclose()

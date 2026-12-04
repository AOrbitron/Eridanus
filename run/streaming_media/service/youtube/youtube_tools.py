# -*- coding: utf-8 -*-
import os
import re
import shutil
import asyncio
import httpx
from framework_common.utils.install_and_import import install_and_import, update_and_import

# 导入前自动检查版本并同步更新 yt-dlp 与 yt-dlp-ejs（两者版本与哈希强绑定）
yt_dlp = update_and_import("yt-dlp", "yt_dlp", companions=["yt-dlp-ejs"])
install_and_import("yt-dlp-ejs", "yt_dlp_ejs")

from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.utils import get_headers
from developTools.utils.logger import get_logger

logger = get_logger()

def get_proxy():
    # 1. 尝试从 YAML 配置文件中读取
    try:
        yamlmanager = YAMLManager.get_instance()
        basic_cfg = yamlmanager.common_config.basic_config
        if isinstance(basic_cfg.get("proxy"), dict):
            p = basic_cfg.get("proxy", {}).get("http_proxy")
            if p:
                return p
            p = basic_cfg.get("proxy", {}).get("socks_proxy")
            if p:
                return p
        elif isinstance(basic_cfg.get("proxy"), str) and basic_cfg.get("proxy"):
            return basic_cfg.get("proxy")

        tg_p = basic_cfg.get("telegram", {}).get("proxy")
        if tg_p:
            return tg_p

        bs_p = basic_cfg.get("basic_setting", {}).get("proxy")
        if bs_p:
            return bs_p
    except Exception:
        pass

    # 2. 尝试从环境变量读取
    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        val = os.environ.get(env_key)
        if val:
            return val

    # 3. 尝试从 Windows 系统代理注册表读取
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if enabled:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                if server:
                    if not server.startswith("http://") and not server.startswith("https://"):
                        server = "http://" + server
                    return server
    except Exception:
        pass

    return None

def find_youtube_cookie_file():
    """按优先级查找 YouTube cookies 文件"""
    candidate_paths = [
        os.path.join("data", "cookies", "youtube_cookies.txt"),
        os.path.join("data", "youtube_cookies.txt"),
        os.path.join("data", "cookies.txt"),
        "cookies.txt",
        "youtube_cookies.txt",
    ]
    for path in candidate_paths:
        if os.path.exists(path) and os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None

def _detect_js_runtimes():
    """探测可用的 JS 运行时（按 yt-dlp 推荐优先级：deno > node > quickjs > bun）"""
    runtimes = {}
    candidates = (
        ("deno", "deno"),
        ("node", "node"),
        ("quickjs", "qjs"),
        ("bun", "bun"),
    )
    for runtime_name, binary_name in candidates:
        path = shutil.which(binary_name)
        if not path and runtime_name == "deno":
            home_deno = os.path.join(
                os.path.expanduser("~"),
                ".deno",
                "bin",
                "deno.exe" if os.name == "nt" else "deno",
            )
            if os.path.isfile(home_deno):
                path = home_deno
        if path:
            runtimes[runtime_name] = {"path": path}
    return runtimes


def get_ydl_base_opts(use_cookie=True, extractor_args=None):
    proxy = get_proxy()
    opts = {
        "quiet": False,
        "no_warnings": False,
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 5,
        "socket_timeout": 30,
        "buffersize": 1024 * 16,
        "http_chunk_size": 10485760,
        # 允许 yt-dlp 在本地 yt-dlp-ejs 版本不匹配时自动从 GitHub 拉取对应 EJS 解算脚本
        "remote_components": ["ejs:github"],
    }
    if proxy:
        opts["proxy"] = proxy

    # 自动探测所有可用 JS 运行时（优先 Deno，其次 Node.js / QuickJS / Bun）
    js_runtimes = _detect_js_runtimes()
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes

    # 自动探测并加载 Cookie 文件
    if use_cookie:
        cookie_file = find_youtube_cookie_file()
        if cookie_file:
            opts["cookiefile"] = cookie_file
            logger.info(f"已加载 YouTube Cookie 文件: {cookie_file}")

    if extractor_args:
        opts["extractor_args"] = extractor_args

    return opts


_NON_RETRYABLE_ERROR_MARKERS = (
    "video unavailable",
    "private video",
    "this video has been removed",
    "this video is private",
    "join this channel to get access",
    "members-only content",
    "this live event will begin",
    "premieres in",
    "is not a valid url",
)


def _should_retry_with_fallback(err_msg: str) -> bool:
    lower = (err_msg or "").lower()
    if any(marker in lower for marker in _NON_RETRYABLE_ERROR_MARKERS):
        return False
    return True


def _format_final_error(err: Exception) -> Exception:
    msg = str(err)
    lower = msg.lower()
    if any(
        k in lower
        for k in (
            "requested format is not available",
            "addondisposecallback",
            "n challenge",
            "only images are available",
            "sabr",
        )
    ):
        hint = (
            "（可能因 YouTube 更新播放器导致 yt-dlp / yt-dlp-ejs 解算失败，"
            "请运行 `pip install -U yt-dlp yt-dlp-ejs` 或在 tool.py 中更新依赖后重试）"
        )
        if hint not in msg:
            return RuntimeError(f"{msg} {hint}")
    return err


def _build_ydl_strategies(has_cookie: bool):
    """
    构建多级回退策略：
    - 优先使用 yt-dlp 内置默认客户端（避免写死过期的 player_client）
    - 当 main 播放器 JS 解算（yt-dlp-ejs）因 YouTube 更新崩溃或触发账号 SABR 时：
      1) 尝试切换 player_js_variant=tv 避开 main 播放器 JS 回归
      2) 去掉 Cookie 回退到免 JS 解算的 visionos / default 客户端（visionos 不支持 Cookie）
      3) 最后尝试 android_vr / ios / android 等免 JS 客户端
    """
    if has_cookie:
        return [
            ("default_with_cookie", True, None),
            ("cookie_tv_player_js", True, {"youtube": {"player_js_variant": ["tv"]}}),
            ("no_cookie_visionos", False, {"youtube": {"player_client": ["visionos", "default"]}}),
            ("no_cookie_mobile_fallback", False, {"youtube": {"player_client": ["android_vr", "ios", "android"]}}),
        ]
    return [
        ("default_no_cookie", False, None),
        ("no_cookie_tv_player_js", False, {"youtube": {"player_js_variant": ["tv"]}}),
        ("no_cookie_mobile_fallback", False, {"youtube": {"player_client": ["visionos", "android_vr", "ios", "android"]}}),
    ]


def _run_ydl_with_fallback(action_desc, runner, extra_opts=None):
    has_cookie = bool(find_youtube_cookie_file())
    strategies = _build_ydl_strategies(has_cookie)
    last_err = None

    for idx, (strategy_name, use_cookie, extractor_args) in enumerate(strategies):
        ydl_opts = get_ydl_base_opts(use_cookie=use_cookie, extractor_args=extractor_args)
        if extra_opts:
            ydl_opts.update(extra_opts)
        try:
            if idx > 0:
                logger.warning(f"YouTube {action_desc} 尝试回退策略 [{strategy_name}]...")
            return runner(ydl_opts, strategy_name)
        except Exception as e:
            last_err = e
            err_msg = str(e)
            if idx < len(strategies) - 1 and _should_retry_with_fallback(err_msg):
                logger.warning(
                    f"YouTube {action_desc} 策略 [{strategy_name}] 失败: {err_msg}，准备切换下一个回退策略"
                )
                continue
            break

    raise _format_final_error(last_err)


def test_youtube_connection(video_id="QhUvJLOI6_E"):
    """测试 YouTube 连接与 Cookie 有效性"""
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_and_import("yt-dlp", "yt_dlp")
        if yt_dlp is None:
            return False, "无法加载或安装 yt-dlp 模块"

    url = f"https://www.youtube.com/watch?v={video_id}"

    def _run(ydl_opts, strategy_name):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            # 过滤掉纯缩略图/storyboard（vcodec 和 acodec 均为 none），只统计真实可播放流
            formats = [
                f for f in info.get("formats", [])
                if f.get("url") and (f.get("vcodec") != "none" or f.get("acodec") != "none")
            ]
            if not formats:
                raise RuntimeError("Requested format is not available (Only images are available)")
            return {
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "duration": info.get("duration"),
                "formats_count": len(formats),
                "strategy": strategy_name,
                "cookie_used": ydl_opts.get("cookiefile", "未配置或已自动回退免登录客户端"),
            }

    try:
        result = _run_ydl_with_fallback(
            "连接测试",
            _run,
            extra_opts={"quiet": True, "no_warnings": True},
        )
        return True, result
    except Exception as e:
        return False, str(e)

def audio_download(video_id, output_dir="data/voice/cache"):
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_and_import("yt-dlp", "yt_dlp")
        if yt_dlp is None:
            raise ImportError("无法加载或安装 yt-dlp 模块")

    os.makedirs(output_dir, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    target_file = os.path.join(output_dir, f"{video_id}.mp3")

    if os.path.exists(target_file) and os.path.getsize(target_file) > 1024:
        logger.info(f"YouTube audio cache hit: {target_file}")
        return target_file

    outtmpl = os.path.join(output_dir, f"{video_id}.%(ext)s")
    extra_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
        "overwrites": True,
    }

    logger.info(f"Downloading YouTube audio: {url} -> {target_file}")

    def _run(ydl_opts, _strategy_name):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

    _run_ydl_with_fallback(f"音频下载({video_id})", _run, extra_opts=extra_opts)

    if not os.path.exists(target_file):
        for f in os.listdir(output_dir):
            if f.startswith(video_id):
                return os.path.join(output_dir, f)
        raise FileNotFoundError(f"Failed to find downloaded audio for {video_id}")

    return target_file

def video_download(video_id, output_dir="data/video/cache"):
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_and_import("yt-dlp", "yt_dlp")
        if yt_dlp is None:
            raise ImportError("无法加载或安装 yt-dlp 模块")

    os.makedirs(output_dir, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    target_file = os.path.join(output_dir, f"{video_id}.mp4")

    if os.path.exists(target_file) and os.path.getsize(target_file) > 1024:
        logger.info(f"YouTube video cache hit: {target_file}")
        return target_file

    outtmpl = os.path.join(output_dir, f"{video_id}.%(ext)s")
    extra_opts = {
        # 优先 H.264(avc1) + AAC(mp4a) 封装的 MP4，兼容 QQ 内置视频播放器（避免下载 AV1 导致无法播放/黑屏）
        "format": (
            "bestvideo[vcodec^=avc1][ext=mp4]+bestaudio[acodec^=mp4a][ext=m4a]/"
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo+bestaudio/best[ext=mp4]/best"
        ),
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "overwrites": True,
    }

    logger.info(f"Downloading YouTube video: {url} -> {target_file}")

    def _run(ydl_opts, _strategy_name):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

    _run_ydl_with_fallback(f"视频下载({video_id})", _run, extra_opts=extra_opts)

    if not os.path.exists(target_file):
        for f in os.listdir(output_dir):
            if f.startswith(video_id):
                return os.path.join(output_dir, f)
        raise FileNotFoundError(f"Failed to find downloaded video for {video_id}")

    return target_file

async def get_img(video_id, output_dir="data/pictures/cache", proxy=None, extra_urls=None):
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, f"{video_id}.jpg")
    if os.path.exists(path) and os.path.getsize(path) > 512:
        return path

    eff_proxy = proxy or get_proxy()
    proxies = {"http://": eff_proxy, "https://": eff_proxy} if eff_proxy else None

    thumb_urls = [
        f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/hq720.jpg",
        f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    ]
    if extra_urls:
        for u in extra_urls:
            if isinstance(u, str) and u.strip() and u.strip() not in thumb_urls:
                thumb_urls.append(u.strip())

    async with httpx.AsyncClient(
        headers=get_headers(),
        proxies=proxies,
        follow_redirects=True,
        timeout=httpx.Timeout(20, connect=10),
    ) as client:
        for url in thumb_urls:
            try:
                response = await client.get(url)
                if response.status_code == 200 and len(response.content) > 1000:
                    with open(path, "wb") as f:
                        f.write(response.content)
                    return path
            except Exception as e:
                logger.warning(f"Failed to download thumbnail from {url}: {e}")

    return None

def get_info(video_id, quiet=False):
    global yt_dlp
    if yt_dlp is None:
        yt_dlp = install_and_import("yt-dlp", "yt_dlp")
        if yt_dlp is None:
            raise ImportError("无法加载或安装 yt-dlp 模块")

    url = f"https://www.youtube.com/watch?v={video_id}"
    extra_opts = {"quiet": True, "no_warnings": True} if quiet else None

    def _run(ydl_opts, _strategy_name):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=False)

    info = _run_ydl_with_fallback(f"获取信息({video_id})", _run, extra_opts=extra_opts)
    if not quiet:
        print(f"标题: {info.get('title')}")
        print(f"作者: {info.get('uploader')}")
        print(f"时长(秒): {info.get('duration')}")
        print(f"观看次数: {info.get('view_count')}")
        desc = info.get("description") or ""
        print(f"描述: {desc[:200]}...")
    return info

if __name__ == "__main__":
    url = "https://youtu.be/QhUvJLOI6_E?si=nARo0Y6GtfKlhPp0"
    regex = r"(?:youtu\.be\/|youtube\.com\/(?:watch\?(?:.*&)?v=|embed\/|shorts\/|live\/))([a-zA-Z0-9_-]{11})"
    match = re.search(regex, url)
    if match:
        v_id = match.group(1)
        print("Video ID:", v_id)
        get_info(v_id)
        print("Audio:", audio_download(v_id))
        print("Video:", video_download(v_id))

import re
import os
import asyncio
from concurrent.futures import ThreadPoolExecutor

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent
from developTools.message.message_components import File, Image, Video, Node, Text
from framework_common.database_util.User import get_user
from run.resource_collector.service.asmr.asmr100 import parse_from_asmr_id
from run.streaming_media.service.Link_parsing.Link_parsing import link_prising, download_video_link_prising
from run.streaming_media.service.Link_parsing.core.common import download_audio, get_video_options
from run.streaming_media.service.Link_parsing.core.manshuo_api import manshuo_api
from run.streaming_media.service.Link_parsing.core.twitter_download import download_twitter_media, twitter_gif_reference
from run.streaming_media.service.youtube.youtube_tools import get_img, audio_download, video_download
from framework_common.utils.random_str import random_str
from framework_common.utils.utils import download_img

_LINK_PARSING_PLATFORMS = {
    "bilibili", "bili", "b23",
    "x", "twitter",
    "douyin", "dy",
    "xiaohongshu", "xhs",
    "weibo", "wb",
}

_SUPPORTED_SOFT_TYPES = {"bilibili", "dy", "wb", "xhs", "x", "youtube"}


def _resolve_platform(url: str, platform: str = "auto") -> str:
    """根据链接特征与显式 platform 参数统一路由到 youtube / asmr100 / link_parsing。"""
    u = str(url or "").strip()
    u_lower = u.lower()

    if re.search(r"(?:youtu\.be/|youtube\.com/)", u_lower):
        return "youtube"
    if "asmr.one" in u_lower or re.search(r"\brj\d+\b", u_lower):
        return "asmr100"
    if any(
        dom in u_lower
        for dom in (
            "bilibili.com", "b23.tv", "bili2233.cn",
            "x.com/", "twitter.com/", "t.co/",
            "douyin.com", "iesdouyin.com",
            "xiaohongshu.com", "xhslink.com",
            "weibo.com", "weibo.cn",
        )
    ):
        return "link_parsing"

    p = str(platform or "auto").strip().lower()
    if p in ("youtube", "yt"):
        return "youtube"
    if p in ("asmr100", "asmr"):
        return "asmr100"
    if p in _LINK_PARSING_PLATFORMS or p in ("auto", ""):
        return "link_parsing"
    return "link_parsing"


async def _download_parsed_image(image_url: str, parsed_json: dict, config, proxy: str):
    if manshuo_api.should_use_manshuo_api(parsed_json.get("url")):
        info = await manshuo_api.download_media(
            image_url, "image", filepath="data/pictures/cache/", soft_type=parsed_json.get("soft_type")
        )
        return info["image_path"]
    if parsed_json.get("soft_type") == "x":
        return await download_twitter_media(
            image_url, "data/pictures/cache/", proxy=proxy, media_type="image"
        )
    return await download_img(image_url, f"data/pictures/cache/{random_str()}.png")


async def _send_file_if_valid(bot, event, file_path: str):
    if file_path and os.path.isfile(file_path) and os.path.getsize(file_path) > 0:
        await bot.send(event, File(file=file_path))


async def download_video(bot, event, config, url, type="video", platform="auto"):
    """
    多平台媒体下载工具：
    支持 B站、YouTube、X(Twitter)、抖音、小红书、微博、ASMR100 的视频/音频/图片下载。
    默认自动根据 URL 识别平台，兼容历史传入 platform="youtube"|"bilibili"|"asmr100"。
    """
    req_url = str(url or "").strip()
    req_type = str(type or "video").strip().lower()
    if req_type == "img":
        req_type = "image"
    resolved_platform = _resolve_platform(req_url, platform)

    async def _download_video():
        if resolved_platform == "youtube":
            loop = asyncio.get_running_loop()
            regex = r"(?:youtu\.be\/|youtube\.com\/(?:watch\?(?:.*&)?v=|embed\/|shorts\/|live\/))([a-zA-Z0-9_-]{11})"

            match1 = re.search(regex, req_url)
            user_info = await get_user(event.user_id)
            if match1:
                video_id = match1.group(1)
                bot.logger.info(f"Video ID from url: {video_id}")
                try:
                    streaming_cfg = config.streaming_media.config.get("流媒体", {})
                    yt_cfg = streaming_cfg.get("youtube", {})
                    download_audio_level = yt_cfg.get("download_audio_level", 0)
                    download_video_level = yt_cfg.get("download_video_level", 4)

                    path = None
                    if req_type == "image":
                        imgurl = await get_img(video_id)
                        if imgurl and os.path.exists(imgurl):
                            await bot.send(event, [Image(file=imgurl)], True)
                        else:
                            await bot.send(event, "未能获取到 YouTube 封面图")
                        return
                    elif req_type == "audio":
                        if user_info.permission < download_audio_level:
                            await bot.send(event, "您的权限不足，无法下载音频")
                            return
                        await bot.send(event, "正在下载音频，请稍后...")
                        imgurl = await get_img(video_id)
                        with ThreadPoolExecutor() as executor:
                            path = await loop.run_in_executor(executor, audio_download, video_id)
                        if imgurl and os.path.exists(imgurl):
                            await bot.send(event, [Image(file=imgurl)], True)
                    else:
                        if user_info.permission < download_video_level:
                            await bot.send(event, "您的权限不足，无法下载视频")
                            return
                        await bot.send(event, "正在下载视频，请稍后...")
                        with ThreadPoolExecutor() as executor:
                            path = await loop.run_in_executor(executor, video_download, video_id)

                    if path and os.path.exists(path):
                        if req_type != "audio":
                            size_mb = os.path.getsize(path) / (1024 * 1024)
                            if size_mb < 80:
                                if size_mb >= 25:
                                    await bot.send(event, f"视频较大({size_mb:.1f}MB)，正在上传发送，请稍后...")
                                await bot.send(event, Video(file=path))
                            elif size_mb < 300:
                                await bot.send(event, f"视频较大({size_mb:.1f}MB)，将以群文件形式发送...")
                                await bot.send(event, File(file=path))
                            else:
                                await bot.send(event, f"视频过大({size_mb:.1f}MB)，超过发送限制")
                        else:
                            await bot.send(event, File(file=path))
                    else:
                        await bot.send(event, "下载完成但未找到目标文件")
                except Exception as e:
                    bot.logger.error(f"YouTube下载出错: {e}")
                    await bot.send(event, f"YouTube下载失败: {e}")
            else:
                await bot.send(event, "无效的YouTube链接 (Invalid URL)")

        elif resolved_platform == "link_parsing":
            proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy")
            link_prising_json = await link_prising(req_url, filepath="data/pictures/cache/", proxy=proxy)
            if not link_prising_json or not link_prising_json.get("status"):
                reason = (link_prising_json or {}).get("reason") or "链接解析失败"
                bot.logger.error(f"[download_video] 链接解析失败 ({req_url}): {reason}")
                await bot.send(event, f"链接解析失败：{reason}")
                return {"status": False, "reason": reason}

            soft_type = link_prising_json.get("soft_type")
            if soft_type not in _SUPPORTED_SOFT_TYPES:
                await bot.send(event, f"该类型媒体({soft_type})暂未提供下载支持，敬请期待")
                return {"status": False, "reason": f"unsupported soft_type: {soft_type}"}

            bili_cfg = config.streaming_media.config.get("bili_dynamic", {})
            send_gif_as_file = bool(bili_cfg.get("x_send_gif_as_file", True))
            send_img_as_file = bool(bili_cfg.get("x_send_img_as_file", False))
            is_use_api = manshuo_api.should_use_manshuo_api(link_prising_json.get("url"))
            media_proxy = proxy if soft_type in {"x", "youtube"} else None

            video_options = get_video_options(link_prising_json)
            pic_urls = link_prising_json.get("pic_url_list") or []
            audio_url = link_prising_json.get("audio_url")

            if video_options and "QQ小程序" in req_url and bili_cfg.get("is_QQ_chek") is not True:
                return {"status": False, "reason": "QQ小程序动态暂不支持下载"}

            # 1. 音频下载模式
            if req_type == "audio":
                if not isinstance(audio_url, str) or not audio_url.strip():
                    await bot.send(event, "下载失败：该链接未解析出音频地址")
                    return {"status": False, "reason": "音频下载地址为空"}
                try:
                    if is_use_api:
                        audio_path = (
                            await manshuo_api.download_media(
                                audio_url, "audio", filepath="data/pictures/cache/", soft_type=soft_type
                            )
                        )["audio_path"]
                    else:
                        audio_path = await download_audio(
                            audio_url,
                            path="data/pictures/cache/",
                            proxy=media_proxy,
                            convert2mp3=True,
                            download_type=soft_type,
                            backup_urls=link_prising_json.get("audio_backup_urls"),
                        )
                    if not audio_path or not os.path.isfile(audio_path) or os.path.getsize(audio_path) <= 0:
                        raise FileNotFoundError(f"音频下载未生成有效文件: {audio_path!r}")
                    await bot.send(event, File(file=audio_path))
                    return {"status": True, "reason": "音频下载成功，已发送。"}
                except Exception as e:
                    await bot.send(event, f"音频下载失败\n{e}")
                    return {"status": False, "reason": str(e)}

            # 2. 图片下载模式（或请求视频但该帖子仅有图片时自动降级发送图片）
            if (req_type == "image" and pic_urls) or (req_type == "video" and not video_options and pic_urls):
                try:
                    image_paths = []
                    for img_u in pic_urls:
                        image_paths.append(await _download_parsed_image(img_u, link_prising_json, config, proxy))
                    if len(image_paths) == 1:
                        await bot.send(event, [Image(file=image_paths[0])])
                    else:
                        nodes = [Node(content=[Image(file=p)]) for p in image_paths]
                        await bot.send(event, nodes)
                    if send_img_as_file and soft_type == "x":
                        for p in image_paths:
                            await _send_file_if_valid(bot, event, p)
                    return {"status": True, "reason": f"图片下载成功，共 {len(image_paths)} 张。"}
                except Exception as e:
                    await bot.send(event, f"图片下载失败\n{e}")
                    return {"status": False, "reason": str(e)}

            # 3. 视频/动图下载模式（含 X GIF 附带 File）
            try:
                if not video_options:
                    raise ValueError("未解析出可下载的视频或图片地址")

                for item in video_options:
                    item_soft_type = item.get("soft_type") or soft_type
                    dl_proxy = proxy if item_soft_type in {"x", "youtube"} else None
                    if is_use_api:
                        item_url = item["url"]
                        if item_soft_type == "x" and item.get("type") == "gif":
                            item_url = twitter_gif_reference(item_url)
                        video_json = await manshuo_api.download_media(
                            item_url,
                            "video",
                            filepath="data/pictures/cache/",
                            soft_type=item_soft_type,
                            audio_url=item.get("audio_url", audio_url),
                        )
                    else:
                        video_json = await download_video_link_prising(
                            item["url"],
                            item["type"],
                            filepath="data/pictures/cache/",
                            proxy=dl_proxy,
                            soft_type=item_soft_type,
                            audio_url=item.get("audio_url", audio_url),
                            video_backup_urls=item.get("backup_urls") or link_prising_json.get("video_backup_urls"),
                            audio_backup_urls=item.get("audio_backup_urls") or link_prising_json.get("audio_backup_urls"),
                        )

                    if video_json["type"] == "too_big":
                        await bot.send(event, "视频文件过大，超过发送限制")
                        return {"status": False, "reason": "文件过大"}
                    elif video_json["type"] == "file":
                        await bot.send(event, File(file=video_json["video_path"]))
                    elif video_json["video_path"].endswith(".gif"):
                        await bot.send(event, Image(file=video_json["video_path"]))
                        if send_gif_as_file:
                            await _send_file_if_valid(bot, event, video_json["video_path"])
                    else:
                        await bot.send(event, Video(file=video_json["video_path"]))
                return {"status": True, "reason": "下载成功，媒体已发送。"}
            except Exception as e:
                await bot.send(event, f"下载失败\n{e}")
                return {"status": False, "reason": str(e)}

        elif resolved_platform == "asmr100":
            user_info = await get_user(event.user_id)
            streaming_cfg = config.streaming_media.config.get("流媒体", {})
            asmr_cfg = streaming_cfg.get("asmr", {})
            download_audio_level = asmr_cfg.get("download_audio_level", 4)
            if user_info.permission < download_audio_level:
                await bot.send(event, "您的权限不足，无法下载音频")
                return
            match = re.search(r"(?:RJ|asmr\.one/work/(?:RJ)?)(\d+)", req_url, re.IGNORECASE)
            if match:
                bot.logger.info(f"Asmr ID from url1: {match.group(1)}")
                proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy")
                r = await parse_from_asmr_id(match.group(1), proxy=proxy)
                bot.logger.info(f"Asmr title:{r['title']}  nsfw:{r['nsfw']}  source_url:{r['source_url']}")
                try:
                    img = await download_img(
                        r["mainCoverUrl"],
                        f"data/pictures/cache/{random_str()}.png",
                        config.resource_collector.config["asmr"]["gray_layer"],
                        proxy=proxy,
                    )
                except Exception as e:
                    bot.logger.error(f"download_img error:{e}")
                    img = r["mainCoverUrl"]
                forward_list = [
                    Node(
                        content=[
                            Text(f"ASMR\n标题: {r['title']}\nnsfw: {r['nsfw']}\n源: {r['source_url']}"),
                            Image(file=img),
                        ]
                    )
                ]
                await bot.send(event, forward_list)

                try:
                    from run.resource_collector.resource_search import download_and_pack_asmr_zip
                    await bot.send(event, "正在下载 ASMR 音轨并打包压缩为 ZIP，请稍候...")
                    zip_path = await download_and_pack_asmr_zip(r, config)
                    await bot.send(event, File(file=zip_path))
                except Exception as e:
                    bot.logger.error(f"asmr zip package and upload error:{e}")
                    await bot.send(event, f"ASMR 打包下载失败：{e}")
            else:
                await bot.send(event, "未识别到有效的 ASMR RJ 号")

    asyncio.create_task(_download_video())
    return {"status": "running", "message": "任务已在后台启动，请耐心等待结果"}


def main(bot, config):
    async def handle_yt_cmd(event):
        text = event.pure_text.strip()
        if text.startswith("/yt音频"):
            url = text[len("/yt音频"):].strip()
            await download_video(bot, event, config, url, type="audio", platform="youtube")
        elif text.startswith("/yt视频"):
            url = text[len("/yt视频"):].strip()
            await download_video(bot, event, config, url, type="video", platform="youtube")

    @bot.on(GroupMessageEvent)
    async def dl_youtube_group(event):
        await handle_yt_cmd(event)

    @bot.on(PrivateMessageEvent)
    async def dl_youtube_private(event):
        await handle_yt_cmd(event)

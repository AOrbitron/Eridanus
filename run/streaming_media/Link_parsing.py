import ast
import asyncio
import gc
import re
import shutil
import os
import pprint
import json as json_handle
from developTools.event.events import GroupMessageEvent, LifecycleMetaEvent
from developTools.message.message_components import Image, File, Video, Node, Text, Image, Music, Json, At
from run.streaming_media.service.Link_parsing.core.login_core import ini_login_Link_Prising
from run.streaming_media.service.Link_parsing.Link_parsing import download_video_link_prising
from run.streaming_media.service.Link_parsing.core.common import download_audio, get_video_options
from run.streaming_media.service.Link_parsing.core.manshuo_api import manshuo_api
from run.streaming_media.service.Link_parsing.core.twitter_download import download_twitter_media, twitter_gif_reference
from run.streaming_media.service.Link_parsing.music_link_parsing import netease_music_link_parse
from run.streaming_media.service.Link_parsing import *
import traceback
from collections import defaultdict
from time import monotonic, time

teamlist = defaultdict(lambda: {'data': None, 'expire_at': 0})
global Cachecleaner
Cachecleaner = False
linking_prising_list = {}
_linking_prising_ts: dict[int, float] = {}

# 防重复解析状态（在任何 await 之前同步读写，防止同一消息或并发同链重复推送）
_processed_message_keys: dict[tuple, float] = {}
_in_flight_link_keys: set[tuple] = set()
_recent_link_keys: dict[tuple, float] = {}
_MESSAGE_DEDUP_TTL = 120.0
_LINK_DEDUP_TTL = 5.0


def _prune_dedup_map(store: dict, now: float, ttl: float, max_size: int = 512) -> None:
    if len(store) <= max_size:
        expired = [k for k, ts in store.items() if now - ts > ttl]
    else:
        expired = [k for k, ts in store.items() if now - ts > ttl]
        if len(store) - len(expired) > max_size:
            overflow = sorted(store.items(), key=lambda kv: kv[1])[: len(store) - max_size]
            expired.extend(k for k, _ in overflow)
    for k in expired:
        store.pop(k, None)


def _extract_qqdocurl_from_json_payload(payload_str: str):
    if not isinstance(payload_str, str) or not payload_str.strip():
        return None
    try:
        parsed = json_handle.loads(payload_str)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    meta = parsed.get("meta")
    if not isinstance(meta, dict):
        return None
    detail = meta.get("detail_1")
    if isinstance(detail, dict) and detail.get("qqdocurl"):
        return str(detail["qqdocurl"])
    return None


def _extract_link_url_from_event(event: GroupMessageEvent, config) -> tuple[str, object]:
    """从群消息事件提取待解析文本与 type_link，兼容标准 Json 与 Milky light_app 回退文本。"""
    type_link = None
    is_qq_check = bool(config.streaming_media.config["bili_dynamic"].get("is_QQ_chek", False))

    if event.message_chain.has(Json):
        raw_json = event.message_chain.get(Json)[0].data
        qqdocurl = _extract_qqdocurl_from_json_payload(raw_json)
        if qqdocurl:
            if not is_qq_check:
                type_link = 'QQ_Check'
            return "QQ小程序" + qqdocurl, type_link
        return raw_json, type_link

    if event.message_chain.has(Text):
        raw_text = "".join(i.text for i in event.message_chain.get(Text))
        stripped = raw_text.strip()
        if stripped.startswith("{") and "'light_app'" in stripped and "json_payload" in stripped:
            try:
                obj = ast.literal_eval(stripped)
                if isinstance(obj, dict) and obj.get("type") == "light_app":
                    payload_str = (obj.get("data") or {}).get("json_payload", "")
                    qqdocurl = _extract_qqdocurl_from_json_payload(payload_str)
                    if qqdocurl:
                        if not is_qq_check:
                            type_link = 'QQ_Check'
                        return "QQ小程序" + qqdocurl, type_link
            except Exception:
                pass
        return raw_text, type_link

    return "", None


def _extract_dedup_url(raw_text: str) -> str:
    """提取规范化的主链接用于同群并发/短窗去重；无链接时返回空串。"""
    urls = re.findall(r"https?://[^\s\]\)\"'<>\\]+", raw_text or "")
    if not urls:
        return ""
    chosen = urls[0]
    for candidate in urls:
        if "b23" in candidate or "bili2233" in candidate:
            chosen = candidate
            break
    return chosen.strip()


async def _download_link_image(image_url, result, config):
    """单条与批量解析共用图片下载方式。"""
    if manshuo_api.should_use_manshuo_api(result.get('url')):
        info = await manshuo_api.download_media(
            image_url, 'image', filepath='data/pictures/cache/', soft_type=result.get('soft_type'),
        )
        return info['image_path']
    if result.get('soft_type') == 'x':
        return await download_twitter_media(
            image_url, 'data/pictures/cache/',
            proxy=config.common_config.basic_config["proxy"]["http_proxy"], media_type='image',
        )
    return await download_img(image_url, 'data/pictures/cache/')


async def _recall_message_if_available(bot, send_result):
    """仅在消息发送接口返回有效 message_id 时撤回消息。"""
    if not isinstance(send_result, dict):
        return
    data = send_result.get('data')
    if not isinstance(data, dict):
        return
    message_id = data.get('message_id')
    if message_id is None:
        return
    try:
        await bot.recall(message_id)
    except Exception as e:
        bot.logger.warning(f'撤回链接解析提示消息失败: {e}')


async def _send_file_if_valid(bot, event, file_path):
    """校验文件存在且非空后以 File 格式发送，便于跨平台保存原图/原GIF。"""
    if not file_path or not os.path.isfile(file_path) or os.path.getsize(file_path) <= 0:
        raise FileNotFoundError(f'媒体文件无效或不存在: {file_path!r}')
    await bot.send(event, File(file=file_path))


async def call_bili_download_video(bot, event, config, type_download='video'):
    if event.group_id in teamlist:
        json_linking = teamlist[event.group_id]['data']
        teamlist.pop(event.group_id)
        recall_result = teamlist.pop(f'{event.group_id}_recall', None)
        await _recall_message_if_available(bot, recall_result)
    else:
        return {"status": "当前群聊没有已缓存的解析结果。"}
    if config is not None and bot and config.common_config.basic_config["master"]["id"] == 1270858640:
        from run.manshuo_test.core import bot_http
        await bot_http.set_msg_emoji_like(event, 282)
    audio_url = json_linking.get('audio_url')
    is_use_api = manshuo_api.should_use_manshuo_api(json_linking.get('url'))
    bili_cfg = (
        config.streaming_media.config.get("bili_dynamic", {})
        if config is not None and hasattr(config, "streaming_media")
        else {}
    )
    send_gif_as_file = bool(bili_cfg.get("x_send_gif_as_file", True))
    send_img_as_file = bool(bili_cfg.get("x_send_img_as_file", False))

    if json_linking['soft_type'] in {'x'}:
        proxy = config.common_config.basic_config["proxy"]["http_proxy"]
    else:
        proxy = None

    if type_download == 'video':
        video_options = get_video_options(json_linking)
        if not video_options:
            await bot.send(event, '下载失败\n视频下载地址为空')
            return
        try:
            async def download_option(item):
                soft_type = item.get('soft_type') or json_linking.get('soft_type')
                if is_use_api:
                    url = item['url']
                    if soft_type == 'x' and item['type'] == 'gif':
                        url = twitter_gif_reference(url)
                    return await manshuo_api.download_media(
                        url, 'video', filepath='data/pictures/cache/', soft_type=soft_type,
                        audio_url=item.get('audio_url', audio_url),
                    )
                return await download_video_link_prising(
                    item['url'], item['type'], filepath='data/pictures/cache/', proxy=proxy,
                    soft_type=soft_type, audio_url=item.get('audio_url', audio_url),
                    video_backup_urls=item.get('backup_urls') or json_linking.get('video_backup_urls'),
                    audio_backup_urls=item.get('audio_backup_urls') or json_linking.get('audio_backup_urls'),
                )

            if len(video_options) == 1:
                video_json = await download_option(video_options[0])
                # 首先检测是否为gif
                if video_json['video_path'].endswith('.gif'):
                    await bot.send(event, [Image(file=video_json['video_path'])])
                    if send_gif_as_file:
                        await _send_file_if_valid(bot, event, video_json['video_path'])
                # 非gif走下面逻辑
                elif 'video' in video_json['type']:
                    recall_id = None
                    if video_json['type'] == 'video_bigger':
                        recall_id = await bot.send(event, f'视频有些大，请耐心等待喵~~')
                    await bot.send(event, Video(file=video_json['video_path']))
                    if video_json['type'] == 'video_bigger':
                        await _recall_message_if_available(bot, recall_id)
                elif video_json['type'] == 'file':
                    recall_id = await bot.send(event, f'好大的视频，小的将发送至群文件喵~')
                    await bot.send(event, File(file=video_json['video_path']))
                    await _recall_message_if_available(bot, recall_id)
                elif video_json['type'] == 'too_big':
                    await bot.send(event, f'太大了，罢工！')
            else:
                node_list = [Node(content=[Text("小的找的视频如下，请君过目喵")])]
                gif_file_paths = []
                for item in video_options:
                    video_json = await download_option(item)
                    if video_json['type'] == 'too_big':
                        component = Text("视频过大，拒绝发送喵")
                    elif video_json['type'] == 'file':
                        component = File(file=video_json['video_path'])
                    elif video_json['video_path'].endswith('.gif'):
                        component = Image(file=video_json['video_path'])
                        gif_file_paths.append(video_json['video_path'])
                    else:
                        component = Video(file=video_json['video_path'])
                    node_list.append(Node(content=[component]))
                await bot.send(event, node_list)
                if send_gif_as_file:
                    for gif_path in gif_file_paths:
                        await _send_file_if_valid(bot, event, gif_path)
        except Exception as e:
            traceback.print_exc()
            await bot.send(event, f'下载失败\n {e}')
    elif type_download == 'audio':
        if not isinstance(audio_url, str) or not audio_url.strip():
            await bot.send(event, '下载失败\n音频下载地址为空')
            return
        try:
            if is_use_api:
                audio_path = (await manshuo_api.download_media(audio_url, 'audio', filepath='data/pictures/cache/',
                                                               soft_type=json_linking.get('soft_type')))['audio_path']
            elif json_linking.get('soft_type') == 'youtube':
                from run.streaming_media.service.Link_parsing.core.youtube import extract_youtube_video_id
                from run.streaming_media.service.youtube.youtube_tools import audio_download as yt_audio_download
                yt_id = json_linking.get('video_id') or extract_youtube_video_id(audio_url)
                if not yt_id:
                    raise ValueError(f'无效的 YouTube 链接: {audio_url!r}')
                audio_path = await asyncio.to_thread(yt_audio_download, yt_id)
            else:
                audio_path = await download_audio(
                    audio_url, path='data/pictures/cache/', proxy=proxy, convert2mp3=True,
                    download_type=json_linking.get('soft_type'),
                    backup_urls=json_linking.get('audio_backup_urls'))
            if not audio_path or not os.path.isfile(audio_path) or os.path.getsize(audio_path) <= 0:
                raise FileNotFoundError(f'音频下载未生成有效文件: {audio_path!r}')
            await bot.send(event, File(file=audio_path))
        except Exception as e:
            traceback.print_exc()
            await bot.send(event, f'下载失败\n {e}')
    elif type_download == 'img' and json_linking['pic_url_list'] != []:
        image_urls_list, image_paths_list = json_linking.get('pic_url_list') or [], []
        for image_url in image_urls_list:
            image_paths_list.append(await _download_link_image(image_url, json_linking, config))
        send_context = "小的找的图片如下，请君过目喵"
        if len(image_paths_list) == 1:
            await bot.send(event, [f'{send_context}\n', Image(file=image_paths_list[0])])
        else:
            node_list = [Node(content=[Text(send_context)])]
            for pic_path in image_paths_list:
                node_list.append(Node(content=[Image(file=pic_path)]))
            await bot.send(event, node_list)
        if send_img_as_file and json_linking.get('soft_type') == 'x':
            for pic_path in image_paths_list:
                await _send_file_if_valid(bot, event, pic_path)


def main(bot, config):
    botname = config.common_config.basic_config["bot"]
    bili_login_check, douyin_login_check, xhs_login_check = ini_login_Link_Prising(type=0)
    if bili_login_check and douyin_login_check and xhs_login_check:
        bot.logger.info('✅ 链接解析功能已上线！')
    else:
        if not bili_login_check:
            # bot.logger.warning('⚠️ B站session未能成功获取')
            pass
        else:
            bot.logger.warning('✅ B站session成功获取')
        if not douyin_login_check:
            bot.logger.warning('⚠️ 未能获取到设置抖音的ck')
        else:
            bot.logger.info('✅ 抖音的ck成功获取！')
        if not xhs_login_check:
            bot.logger.warning('⚠️ 未能获取到设置小红书的ck')
        else:
            bot.logger.info('✅ 小红书的ck成功获取！')

    node_path = shutil.which("node")  # 自动查找 Node.js 可执行文件路径
    if not node_path:
        bot.logger.warning("⚠️ Node.js 未安装或未正确添加到系统 PATH 中!")
    try:
        import execjs
        if "Node.js" in execjs.get().name:
            bot.logger.info('✅ 系统已正确读取到node.js')
    except:
        pass

    proxy = config.common_config.basic_config["proxy"]["http_proxy"]

    # 初始化漫朔api网关
    api_config = config.streaming_media.config["bili_dynamic"].get('manshuo_api', {})
    manshuo_api.enable = api_config.get('enable', False)
    manshuo_api.base_url = api_config.get('base_url', '')
    manshuo_api.api_key = api_config.get('api_key', '')
    manshuo_api.parse_domains = api_config.get('parse_domains', [])

    @bot.on(GroupMessageEvent)
    async def Link_Prising_search(event: GroupMessageEvent):
        global Cachecleaner, linking_prising_list
        if event.sender.user_id in linking_prising_list:
            return

        if not Cachecleaner:
            Cachecleaner = True
            asyncio.create_task(cleanup_teamlist(bot))

        url, type_link = _extract_link_url_from_event(event, config)
        if not url:
            return
        if url.strip().startswith(('下载视频', '下载图片', '下载音频', '/bili ', '/yt视频', '/yt音频')):
            return

        dedup_url = _extract_dedup_url(url)
        if not dedup_url:
            return

        now_mono = monotonic()
        _prune_dedup_map(_processed_message_keys, now_mono, _MESSAGE_DEDUP_TTL)
        _prune_dedup_map(_recent_link_keys, now_mono, _LINK_DEDUP_TTL)

        msg_id = getattr(event, "message_id", None)
        msg_key = (event.group_id, msg_id) if msg_id else None
        if msg_key is not None:
            if msg_key in _processed_message_keys:
                bot.logger.debug(f"[Link_parsing] 跳过重复消息事件: {msg_key}")
                return
            _processed_message_keys[msg_key] = now_mono

        link_key = (event.group_id, dedup_url)
        if link_key in _in_flight_link_keys:
            bot.logger.debug(f"[Link_parsing] 同群同链接正在解析中，跳过重复任务: {dedup_url}")
            return
        if link_key in _recent_link_keys and (now_mono - _recent_link_keys[link_key]) < _LINK_DEDUP_TTL:
            bot.logger.debug(f"[Link_parsing] 同群同链接短时间内已推送过，跳过重复推送: {dedup_url}")
            return

        _in_flight_link_keys.add(link_key)
        try:
            link_prising_json = await link_prising(
                url, filepath='data/pictures/cache/', proxy=proxy, type=type_link,
                absorb_color=config.streaming_media.config["bili_dynamic"]["is_absorb_color"],
                up_info_get=config.streaming_media.config["bili_dynamic"]["is_fetch_up_info"],
                credential_bili=config.streaming_media.config["bili_dynamic"]["is_download_high_quality"],
            )
            send_context = f'{botname}识别结果：'
            if link_prising_json['status']:
                _recent_link_keys[link_key] = monotonic()
                bot.logger.info('链接解析成功，开始推送~~')
                has_video_url = bool(get_video_options(link_prising_json))
                has_audio_url = isinstance(link_prising_json.get('audio_url'), str) and bool(
                    link_prising_json['audio_url'].strip())
                if has_video_url or has_audio_url:
                    teamlist[event.group_id] = {'data': link_prising_json, 'expire_at': time() + 600}
                    if has_video_url:
                        send_context = config.streaming_media.config["bili_dynamic"]["linking_prising_video_text"]
                    elif has_audio_url:
                        send_context = '可“下载音频”喵'
                    if "QQ小程序" in url and config.streaming_media.config["bili_dynamic"]["is_QQ_chek"] is not True:
                        teamlist[f'{event.group_id}_recall'] = await bot.send(event, [f'{send_context}'])
                        return
                elif link_prising_json['pic_url_list'] != []:
                    send_context = config.streaming_media.config["bili_dynamic"]["linking_prising_picture_text"]
                    teamlist[event.group_id] = {'data': link_prising_json, 'expire_at': time() + 300}
                send_message = [f'{send_context}\n']
                if link_prising_json.get('pic_path'):
                    send_message.append(Image(file=link_prising_json['pic_path']))
                teamlist[f'{event.group_id}_recall'] = await bot.send(event, send_message)
            else:
                if link_prising_json['reason']:
                    bot.logger.error(str('bili_link_error ') + link_prising_json['reason'])
        finally:
            _in_flight_link_keys.discard(link_key)

    # 这里专门用来下载图片、视频或音频
    @bot.on(GroupMessageEvent)
    async def Linking_prising_download(event):
        if event.get("reply"): return
        if event.group_id in teamlist and event.message_chain.has(Text):
            if event.message_chain.has(At):
                context = "".join(i.text for i in event.message_chain.get(Text))
            else:
                context = event.pure_text
            if context.strip() in ["下载视频"]:
                bot.logger.info('视频下载ing')
                await call_bili_download_video(bot, event, config)
            elif context.strip() in ["下载图片"]:
                bot.logger.info('图片下载ing')
                await call_bili_download_video(bot, event, config, 'img')
            elif context.strip() in ["下载音频"]:
                bot.logger.info('音频下载ing')
                await call_bili_download_video(bot, event, config, 'audio')

    # 写一个方法专门用来引用开始下载、
    # 这里专门用来下载图片、视频或音频
    @bot.on(GroupMessageEvent)
    async def Linking_prising_download_without_send(event):
        if event.get("reply") and event.get("text"):
            context = event.get("text")[0].strip()
            if not context.startswith(('下载视频', '下载图片', '下载音频')): return
            event_obj = await bot.get_msg(int(event.get("reply")[0]["id"]))
            # if event_obj.message[0]['type'] == 'forward': return
            if event_obj.message_chain.has(Json):
                url = event_obj.message_chain.get(Json)[0].data
            elif event_obj.message_chain.has(Text):
                url = "".join(i.text for i in event_obj.message_chain.get(Text))
            else:
                return
        elif not event.get("reply") and event.get("text"):
            context = event.get("text")[0].strip()
            if not context.startswith(('下载视频', '下载图片', '下载音频')): return
            if 'http' in context:
                url = context
            else:
                return
        else:
            return
        info = await link_prising(url, type='no_draw', credential_bili=config.streaming_media.config["bili_dynamic"][
            "is_download_high_quality"])
        if info['status']:
            teamlist[event.group_id] = {'data': info, 'expire_at': time() + 600}
            if context.startswith('下载视频'):
                bot.logger.info('视频下载ing')
                await call_bili_download_video(bot, event, config)
            elif context.startswith('下载图片'):
                bot.logger.info('图片下载ing')
                await call_bili_download_video(bot, event, config, 'img')
            elif context.startswith('下载音频'):
                bot.logger.info('音频下载ing')
                await call_bili_download_video(bot, event, config, 'audio')

    @bot.on(GroupMessageEvent)
    async def img_collect_download(event):
        context, userid, nickname, group_id = event.pure_text.strip(), event.sender.user_id, event.sender.nickname, event.group_id
        global linking_prising_list
        if context in ['开始链接解析', '开启链接解析'] or userid in linking_prising_list:
            if userid not in linking_prising_list:
                await bot.send(event, '请发送需要解析的链接，完成请发送 “end” 喵')
                linking_prising_list[userid] = []
                _linking_prising_ts[userid] = time()
                return
            if context == 'end':
                urls_to_parse = linking_prising_list.pop(userid, [])
                _linking_prising_ts.pop(userid, None)
                try:
                    await bot.send(event, '开始解析ing，请耐心等待喵')
                    prising_list = []
                    for url in urls_to_parse:
                        prising_list.append(await link_prising(
                            url, type='no_draw', proxy=config.common_config.basic_config["proxy"]["http_proxy"],
                        ))
                    await bot.send(event, '开始下载图片ing，请耐心等待喵')
                    node_list = [Node(content=[Text("解析结果如下，请君过目喵")])]
                    for prising_result in prising_list:
                        if prising_result['status']:
                            msg = f"链接：{prising_result['url']}\n状态：解析成功喵"
                            node_list.append(Node(content=[Text(msg)]))
                            for img_url in prising_result['pic_url_list']:
                                try:
                                    node_list.append(Node(
                                        content=[Image(file=await _download_link_image(img_url, prising_result, config))]))
                                except:
                                    node_list.append(Node(content=[Text('此图片下载失败喵')]))
                        else:
                            msg = f"链接：{prising_result['url']}\n状态：解析失败了喵QAQ"
                            node_list.append(Node(content=[Text(msg)]))
                    await bot.send(event, node_list)
                except Exception as exc:
                    bot.logger.error(f"批量链接解析异常: {exc}")
                    await bot.send(event, f"批量解析出错了喵: {exc}")
            else:
                linking_prising_list[userid].append(context)
                _linking_prising_ts[userid] = time()


async def cleanup_teamlist(bot):
    global Cachecleaner
    Cachecleaner = True
    try:
        while True:
            bot.logger.info('清理链接解析过期缓存')
            current_time = time()
            expired_keys = []
            for k, v in list(teamlist.items()):
                if isinstance(k, str) and k.endswith('_recall'):
                    continue
                if isinstance(v, dict) and 'expire_at' in v:
                    if v['expire_at'] < current_time:
                        expired_keys.append(k)
                else:
                    expired_keys.append(k)
                    bot.logger.warning(f"teamlist[{k}] 格式错误，强制清理: {type(v)}")

            for key in expired_keys:
                # 同时清理对应的 _recall 键（如果存在）
                recall_key = f'{key}_recall'
                teamlist.pop(key, None)
                teamlist.pop(recall_key, None)
                bot.logger.debug(f"清理 teamlist 键: {key} 和 {recall_key}")

            # 清理超期未发 end 的批量链接采集会话（超过 30 分钟自动放弃）
            stale_collectors = [
                uid for uid in list(linking_prising_list.keys())
                if current_time - _linking_prising_ts.get(uid, 0.0) > 1800.0
            ]
            for uid in stale_collectors:
                linking_prising_list.pop(uid, None)
                _linking_prising_ts.pop(uid, None)

            bot.logger.debug(f"teamlist 当前键数: {len(teamlist)}")
            collected = gc.collect()
            bot.logger.info_func(f"回收了 {collected} 个对象")
            await asyncio.sleep(1000)
    finally:
        Cachecleaner = False

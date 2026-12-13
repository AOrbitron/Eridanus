import asyncio
import random
import re
import shutil
import traceback
import pprint
from framework_common.utils.install_and_import import install_and_import
import subprocess
from concurrent.futures.thread import ThreadPoolExecutor

from developTools.event.events import GroupMessageEvent, LifecycleMetaEvent, PrivateMessageEvent
from developTools.message.message_components import Image, Node, Text, File, Card
from developTools.utils.logger import get_logger
from framework_common.database_util.User import get_user
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.PDFEncrypt import AsyncPDFEncryptor
from run.resource_collector.service.asmr.asmr100 import (
    random_asmr_100,
    latest_asmr_100,
    choose_from_latest_asmr_100,
    choose_from_hotest_asmr_100,
    search_asmr_100,
    parse_from_asmr_id,
    package_asmr_audio_zip,
)
from run.resource_collector.service.jmComic.jmComic import (
    JM_search, JM_search_week, JM_search_month,
    JM_ranking_week, JM_ranking_today,get_jm_name,
    download_covers_concurrent,OpenListClient,check_jm_multiple,
    downloadComic, downloadALLAndToPdf, JM_search_id, JM_search_with_covers,
)
from run.resource_collector.service.zLibrary.zLib import search_book, download_book
from run.resource_collector.service.zLibrary.zLibrary import Zlibrary
from framework_common.utils.random_str import random_str
from framework_common.utils.utils import download_file, download_img, delay_recall
import os

logger=get_logger()
module_config=YAMLManager.get_instance()
proxy = module_config.common_config.basic_config["proxy"]["http_proxy"]
if proxy != "":
    proxies = {
        "http": proxy,
        "https": proxy
    }
else:
    proxies = None
global Z
Z = None
_z_login_lock = None


def _get_proxies(config=None):
    cfg = config or YAMLManager.get_instance()
    try:
        proxy = cfg.common_config.basic_config["proxy"]["http_proxy"]
        if proxy != "":
            return {"http": proxy, "https": proxy}
    except Exception:
        pass
    return None


def _login_zlibrary_sync(email, password, proxies):
    try:
        client = Zlibrary(email=email, password=password, proxies=proxies)
        if client.isLoggedIn():
            logger.info("✔ z_library 登陆成功")
            return client
        else:
            logger.warning("❌ z_library 登录未成功（请检查账号密码或网络）")
    except Exception as e:
        logger.error(f"❌ z_library login error: {e}")
    return None


async def get_zlibrary(config=None):
    global Z, _z_login_lock
    if Z is not None and Z.isLoggedIn():
        return Z

    if _z_login_lock is None:
        _z_login_lock = asyncio.Lock()

    async with _z_login_lock:
        if Z is not None and Z.isLoggedIn():
            return Z

        cfg = config or YAMLManager.get_instance()
        try:
            z_conf = cfg.resource_collector.config.get("z_library", {})
            email = str(z_conf.get("email", "")).strip()
            password = str(z_conf.get("password", "")).strip()
        except Exception:
            email, password = "", ""

        if not email or not password:
            logger.warning("z_library 未配置账号或密码")
            return None

        proxies = _get_proxies(cfg)
        loop = asyncio.get_running_loop()
        client = await loop.run_in_executor(None, _login_zlibrary_sync, email, password, proxies)
        if client and client.isLoggedIn():
            Z = client
            return Z
        return None


def start_zlibrary_background_init(config=None):
    """后台异步启动登录，绝不阻塞启动流程"""
    try:
        loop = asyncio.get_running_loop()
        return loop.create_task(get_zlibrary(config))
    except RuntimeError:
        return None

global operating
operating = {}  #jm文件共享的维护列表

async def search_book_info(bot,event,config,info):
    global Z
    user_info = await get_user(event.user_id)
    if user_info.permission >= config.resource_collector.config["z_library"]["search_operate_level"]:
        await bot.send(event, "正在搜索中，请稍候...")
        client = await get_zlibrary(config)
        if not client or not client.isLoggedIn():
            await bot.send(event, "z_library 尚未登录成功，正在尝试登录或请检查配置与网络状态", True)
            return

        try:
            result = await search_book(client, info, config.resource_collector.config["z_library"]["search_num"])
            if not result:
                await bot.send(event, "未搜索到相关书籍", True)
                return
            forward_list = []
            for r in result:
                if len(r) > 1 and r[1]:
                    forward_list.append(Node(content=[Text(r[0]), Image(file=r[1])]))
                else:
                    forward_list.append(Node(content=[Text(r[0])]))
            await bot.send(event, forward_list)
        except Exception as e:
            bot.logger.error(f"search_book error: {e}")
            await bot.send(event, f"搜索书籍出错：{e}", True)
    else:
        await bot.send(event, "你没有权限使用该功能")
async def call_download_book(bot,event,config,book_id: str,hash:str):
    global Z
    user_info = await get_user(event.user_id)
    if user_info.permission >= config.resource_collector.config["z_library"]["download_operate_level"]:
        await bot.send(event, "正在下载中，请稍候...")
        client = await get_zlibrary(config)
        if not client or not client.isLoggedIn():
            await bot.send(event, "z_library 尚未登录成功，正在尝试登录或请检查配置与网络状态", True)
            return

        loop = asyncio.get_running_loop()
        try:
            with ThreadPoolExecutor() as executor:
                path = await loop.run_in_executor(executor,download_book,client,book_id.strip(),hash.strip())
            await bot.send(event, File(file=path))
            await bot.send(event, "下载成功，请查看文件",True)
        except Exception as e:
            bot.logger.error(f"download_book error:{e}")
            await bot.send(event, f"下载失败：{e}",True)
    else:
        await bot.send(event, "你没有权限使用该功能")


async def zlib_book(
    bot,
    event,
    config,
    action: str,
    query: str = "",
    book_id: str = "",
    hash: str = "",
    **kwargs,
):
    """统一 Z-Library 书籍/小说工具：search(搜索) / download(下载)。"""
    act = str(action or "").strip().lower()
    if act in ("search", "搜索", "find"):
        keyword = str(query or kwargs.get("info") or "").strip()
        if not keyword:
            await bot.send(event, "请提供要搜索的书名或作者名~", True)
            return {"status": "failed", "message": "缺少搜索关键词"}
        await search_book_info(bot, event, config, keyword)
        return {"status": "ok", "action": "search", "query": keyword}

    if act in ("download", "下载"):
        bid = str(book_id or "").strip()
        bhash = str(hash or kwargs.get("book_hash") or "").strip()
        if not bid or not bhash:
            await bot.send(event, "下载书籍需要同时提供 book_id 和 hash，请先搜书获取~", True)
            return {"status": "failed", "message": "缺少 book_id 或 hash"}
        await call_download_book(bot, event, config, bid, bhash)
        return {"status": "ok", "action": "download", "book_id": bid}

    await bot.send(event, f"不支持的 Z-Library 操作：{action}", True)
    return {"status": "failed", "message": f"不支持的 action: {action}"}


async def download_and_pack_asmr_zip(work_info: dict, config, max_files: int = None) -> str:
    """并发下载 ASMR 音轨（不限制单一扩展名、不再合并音频）并打包为单个 ZIP 文件，自动清理临时音轨目录。"""
    asmr_cfg = config.resource_collector.config.get("asmr", {})
    proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy") or None
    limit = int(max_files if max_files is not None else asmr_cfg.get("max_merge_file_num", 10))
    media_list = (work_info.get("media_urls") or [])[: max(1, limit)]
    if not media_list:
        raise ValueError("该 ASMR 作品没有可下载的音频轨道")

    tmp_dir = os.path.abspath(os.path.join("data", "voice", "cache", f"asmr_{random_str()}"))
    os.makedirs(tmp_dir, exist_ok=True)
    sem = asyncio.Semaphore(3)

    async def _dl_one(idx: int, track):
        url, raw_name = track[0], track[1]
        clean_name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(raw_name or f"track_{idx}.mp3")).strip(" .")
        if not clean_name:
            clean_name = f"track_{idx}.mp3"
        dest = os.path.join(tmp_dir, f"{idx:02d}_{clean_name}")
        async with sem:
            return await download_file(url, dest, proxy)

    try:
        results = await asyncio.gather(
            *(_dl_one(idx, tr) for idx, tr in enumerate(media_list, 1)),
            return_exceptions=True,
        )
        file_paths = [
            p for p in results
            if isinstance(p, str) and os.path.isfile(p) and os.path.getsize(p) > 0
        ]
        if not file_paths:
            errs = [str(x) for x in results if isinstance(x, Exception)]
            raise RuntimeError(f"所有音轨下载失败: {errs[:2]}")

        loop = asyncio.get_running_loop()
        source_id = str(work_info.get("source_id") or (f"RJ{work_info['id']}" if work_info.get("id") else ""))
        zip_path = await loop.run_in_executor(
            None,
            package_asmr_audio_zip,
            file_paths,
            os.path.abspath(os.path.join("data", "voice", "cache")),
            work_info.get("title") or source_id or "asmr",
            source_id,
        )
        return zip_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def call_asmr(
    bot,
    event,
    config,
    try_again=False,
    mode="random",
    query: str = "",
    rj_id: str = "",
):
    user_info = await get_user(event.user_id)
    asmr_cfg = config.resource_collector.config.get("asmr", {})
    if user_info.permission < asmr_cfg.get("asmr_level", 0):
        await bot.send(event, "你没有权限使用该功能")
        return {"status": "failed", "message": "你没有权限使用该功能"}

    proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy") or None
    norm_mode = str(mode or "random").strip().lower()
    if norm_mode in ("hot", "popular", "热门", "最热"):
        norm_mode = "hotest"
    elif norm_mode in ("随机",):
        norm_mode = "random"
    elif norm_mode in ("最新",):
        norm_mode = "latest"
    elif norm_mode in ("搜索", "find"):
        norm_mode = "search"
    elif norm_mode in ("下载", "dl"):
        norm_mode = "download"

    # 判断是否为 Telegram / WebUI / Android 等无审核限制平台
    adapter_src = getattr(event, "adapter_source", None)
    if not adapter_src and hasattr(event, "group_id"):
        gid_s = str(event.group_id)
        if gid_s.startswith("11111"):
            adapter_src = "telegram"
        elif gid_s == "222222":
            adapter_src = "android"
        elif gid_s == "879886836":
            adapter_src = "webui"
    is_unrestricted = adapter_src in ("telegram", "webui", "android")
    use_gray = False if is_unrestricted else bool(asmr_cfg.get("gray_layer", True))

    # ── 1. 搜索模式 ──
    if norm_mode == "search":
        kw = str(query or rj_id or "").strip()
        if not kw:
            await bot.send(event, "请提供要搜索的 ASMR 关键词~", True)
            return {"status": "failed", "message": "缺少搜索关键词"}
        bot.logger.info(f"asmr search start: {kw}")
        try:
            works = await search_asmr_100(kw, proxy=proxy, limit=8)
            if not works:
                await bot.send(event, f"没有搜索到与「{kw}」相关的 ASMR 作品~", True)
                return {"status": "not_found", "query": kw}

            nodes = [
                Node(content=[Text(
                    f"🎧 ASMR 搜索结果：「{kw}」（共 {len(works)} 条）\n"
                    f"可继续让我按 RJ 号下载打包发送音频 ZIP~"
                )])
            ]
            briefs = []
            for idx, w in enumerate(works, 1):
                va_str = " / ".join(w["vas"]) if w.get("vas") else "未知"
                tag_str = " ".join(f"#{t}" for t in (w.get("tags") or []))
                info_lines = [
                    f"{idx}. [{w['source_id']}] {w['title']}",
                    f"CV：{va_str} | 社团：{w.get('circle') or '未知'} | NSFW：{'是' if w.get('nsfw') else '否'}",
                ]
                if tag_str:
                    info_lines.append(f"标签：{tag_str}")
                if w.get("source_url"):
                    info_lines.append(f"链接：{w['source_url']}")
                info_text = "\n".join(info_lines)

                cover_path = None
                if w.get("mainCoverUrl"):
                    try:
                        cover_path = await download_img(
                            w["mainCoverUrl"],
                            f"data/pictures/cache/{random_str()}.png",
                            use_gray,
                            proxy=proxy,
                        )
                    except Exception:
                        cover_path = None
                if cover_path:
                    nodes.append(Node(content=[Text(info_text), Image(file=cover_path)]))
                else:
                    nodes.append(Node(content=[Text(info_text)]))
                briefs.append({"rj_id": w["source_id"], "title": w["title"], "nsfw": w["nsfw"]})

            await bot.send(event, nodes)
            return {"status": "ok", "mode": "search", "count": len(briefs), "results": briefs}
        except Exception as e:
            bot.logger.error(f"asmr search error: {e}")
            await bot.send(event, f"搜索 ASMR 失败：{e}", True)
            return {"status": "failed", "message": str(e)}

    # ── 2. 随机 / 最新 / 热门 / 按 RJ 号下载模式 ──
    bot.logger.info(f"asmr start: mode={norm_mode}, rj_id={rj_id}")
    try:
        if norm_mode == "download":
            target_id = str(rj_id or query or "").strip()
            if not target_id:
                await bot.send(event, "请提供要下载的 ASMR 作品 RJ 号或 asmr.one 链接~", True)
                return {"status": "failed", "message": "缺少 rj_id"}
            r = await parse_from_asmr_id(target_id, proxy=proxy)
        elif norm_mode == "latest":
            r = await choose_from_latest_asmr_100(proxy=proxy)
        elif norm_mode == "hotest":
            r = await choose_from_hotest_asmr_100(proxy=proxy)
        else:
            r = await random_asmr_100(proxy=proxy)

        media_list = r.get("media_urls") or []
        selected_track = random.choice(media_list) if media_list else None

        # 1. Card 卡片发送（仅 QQ 端支持 Card，TG/WebUI 非 QQ 环境跳过）
        if not is_unrestricted and selected_track:
            try:
                await bot.send(event, Card(audio=selected_track[0], title=selected_track[1], image=r["mainCoverUrl"]))
            except Exception as card_err:
                bot.logger.warning(f"Card 发送失败，将通过图文下发: {card_err}")

        # 2. 封面图片下载
        try:
            img = await download_img(
                r["mainCoverUrl"],
                f"data/pictures/cache/{random_str()}.png",
                use_gray,
                proxy=proxy,
            )
        except Exception as e:
            bot.logger.error(f"download_img error:{e}")
            img = r["mainCoverUrl"]

        forward_list = []
        audio_info_suffix = f"\n\n🎧 推荐音轨: {selected_track[1]}\n🔗 播放直链: {selected_track[0]}" if selected_track else ""
        summary_text = f"ASMR\n标题: {r['title']}\nnsfw: {r['nsfw']}\n源: {r['source_url']}{audio_info_suffix}"

        if is_unrestricted:
            await bot.send(event, [Text(summary_text), Image(file=img)])
        elif asmr_cfg.get("with_url"):
            forward_list.append(Node(content=[Text(summary_text), Image(file=img)]))
        else:
            await bot.send(event, [Text(summary_text), Image(file=img)])

        if media_list and not is_unrestricted and asmr_cfg.get("with_url"):
            for track in media_list:
                clean_name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", track[1]).strip(". ")
                forward_list.append(Node(content=[Text(f"音频名称: {clean_name}\n音频url: {track[0]}")]))
            if forward_list:
                await bot.send(event, forward_list)

        # 3. 音频打包压缩发送 File（download 模式强制打包发送；其他模式遵循 with_file 配置；不再合并音频）
        should_send_zip = bool(media_list) and (norm_mode == "download" or bool(asmr_cfg.get("with_file", False)))
        if should_send_zip:
            try:
                tip = await bot.send(event, "正在下载 ASMR 音轨并打包压缩为 ZIP，请稍候...", True)
                await delay_recall(bot, tip)
                zip_path = await download_and_pack_asmr_zip(r, config)
                await bot.send(event, File(file=zip_path))
            except Exception as e:
                bot.logger.error(f"asmr zip package/upload error:{e}")
                await bot.send(event, f"ASMR 音频打包发送失败：{e}", True)
                return {"status": "failed", "message": str(e)}
        elif norm_mode == "download":
            await bot.send(event, "该 ASMR 作品暂未解析到可下载的音频轨道", True)

        return {
            "status": "ok",
            "mode": norm_mode,
            "id": r.get("source_id") or r.get("id"),
            "title": r.get("title"),
            "source_url": r.get("source_url"),
            "tracks": len(media_list),
            "zip_sent": should_send_zip,
        }
    except Exception as e:
        bot.logger.error(f"asmr error:{e}")
        if not try_again and norm_mode in ("random", "latest", "hotest"):
            bot.logger.warning("asmr try again!")
            return await call_asmr(bot, event, config, try_again=True, mode=norm_mode)
        await bot.send(event, f"获取 ASMR 失败了：{e}")
        return {"status": "failed", "message": str(e)}


async def check_latest_asmr(bot, event, config):
    bot.logger.info_func("开始监测 asmr.one 更新")
    try:
        proxy = config.common_config.basic_config["proxy"]["http_proxy"]
        r = await latest_asmr_100(proxy=proxy)
        if r["id"] != config.scheduled_tasks.sheduled_tasks_push_groups_ordinary["nightASMR"]["latest_asmr_id"]:
            bot.logger.info_func(f"最新asmr id:{r['id']} {r['title']} 开始推送")
            group_list = config.scheduled_tasks.sheduled_tasks_push_groups_ordinary["nightASMR"]["groups"]
            zip_path = None
            if config.resource_collector.config["asmr"]["with_file"] and r.get("media_urls"):
                try:
                    zip_path = await download_and_pack_asmr_zip(r, config)
                except Exception as e:
                    bot.logger.error(f"latest_asmr zip package error:{e}")

            for group_id in group_list:
                if group_id == 0:
                    continue
                try:
                    if r.get("media_urls"):
                        i = random.choice(r["media_urls"])
                        await bot.send_group_message(group_id, Card(audio=i[0], title=i[1], image=r["mainCoverUrl"]))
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
                    forward_list = []
                    if config.resource_collector.config["asmr"]["with_url"]:
                        forward_list.append(
                            Node(
                                content=[
                                    Text(f"asmr更新啦\n标题: {r['title']}\nnsfw: {r['nsfw']}\n源: {r['source_url']}"),
                                    Image(file=img),
                                ]
                            )
                        )
                        for track in r.get("media_urls") or []:
                            forward_list.append(Node(content=[Text(f"音频名称: {track[1]}\n音频url: {track[0]}")]))
                        await bot.send_group_message(group_id, forward_list)
                    else:
                        await bot.send_group_message(
                            group_id,
                            [
                                Text(f"asmr更新啦\n标题: {r['title']}\nnsfw: {r['nsfw']}\n源: {r['source_url']}"),
                                Image(file=img),
                            ],
                        )
                    if zip_path and os.path.isfile(zip_path):
                        await bot.send_group_message(group_id, File(file=zip_path))
                except Exception as e:
                    bot.logger.error(f"latest_asmr_push error:{e}")
            bot.logger.info_func(f"最新asmr id:{r['id']} {r['title']} 推送完成")
            config.scheduled_tasks.sheduled_tasks_push_groups_ordinary["nightASMR"]["latest_asmr_id"] = r["id"]
            config.save_yaml("sheduled_tasks_push_groups_ordinary", plugin_name="scheduled_tasks")
        else:
            bot.logger.info_func("asmr.one 无更新")
    except Exception as e:
        bot.logger.error(f"check_latest_asmr error:{e}")


# ──────────────────────────────────────────────────────────────────────────────
# JM 排行榜图文展示
# ──────────────────────────────────────────────────────────────────────────────

async def call_jm_ranking(bot, event, config, mode: str = "week"):
    """
    发送 JM 排行榜图文合并转发。

    mode:
        "week"  - 本周热门榜
        "today" - 今日热门榜

    流程：
      1. 拉取排行榜列表（有缓存，速度快）
      2. 在线程池中并发下载封面并做反 NSFW 处理
      3. 组装成 [Node, Node, ...] 发送，避免刷屏
    """
    jm_cfg = config.resource_collector.config["JMComic"]
    anti_nsfw = jm_cfg.get("anti_nsfw", "black_and_white")
    if getattr(event, "adapter_source", None) in ("telegram", "webui", "android") or getattr(event, "from_secondary", False):
        anti_nsfw = "no_censor"
        bot.logger.info("JM排行榜：来源为 Telegram/WebUI/Android，免除图片混淆，返回原图")
    limit = jm_cfg.get("ranking_limit", 10)          # 榜单条数，默认 10
    cover_workers = jm_cfg.get("cover_workers", 5)   # 并发封面下载线程数

    # ── 1. 鉴权 ──────────────────────────────────────────────
    user_info = await get_user(event.user_id)
    if user_info.permission < jm_cfg.get("jm_comic_search_level", 0):
        await bot.send(event, "你没有权限使用该功能")
        return

    title_text = "📅 今日JM热门榜" if mode == "today" else "📆 本周JM热门榜"
    await bot.send(event, f"{title_text} 正在加载，请稍候...", True)

    # ── 2. 获取榜单列表（同步，有缓存基本秒返回）────────────
    loop = asyncio.get_running_loop()
    try:
        with ThreadPoolExecutor() as executor:
            if mode == "today":
                id_title_list = await loop.run_in_executor(
                    executor, JM_ranking_today, limit
                )
            else:
                id_title_list = await loop.run_in_executor(
                    executor, JM_ranking_week, limit
                )
    except Exception as e:
        bot.logger.error(f"jm_ranking fetch error: {e}")
        await bot.send(event, "获取榜单失败，请稍后再试", True)
        return

    if not id_title_list:
        await bot.send(event, "暂时没有获取到榜单数据，请稍后再试", True)
        return

    # ── 3. 并发下载封面（在线程池中执行，不阻塞事件循环）────
    try:
        with ThreadPoolExecutor() as executor:
            ranked_items = await loop.run_in_executor(
                executor,
                download_covers_concurrent,
                id_title_list,
                anti_nsfw,
                cover_workers,
            )
    except Exception as e:
        bot.logger.error(f"jm_ranking cover download error: {e}")
        await bot.send(event, "封面下载失败，请稍后再试", True)
        return

    # ── 4. 组装合并转发消息 ────────────────────────────────
    cm_list = [
        Node(content=[Text(
            f"{title_text}\n共 {len(ranked_items)} 部\n"
            f"发送「验车+车牌号」可查看预览，「jm下载+车牌号」可下载完整PDF"
        )])
    ]

    for rank, (aid, title, cover_path) in enumerate(ranked_items, start=1):
        info_text = f"🏅 第 {rank} 名\n车牌号：{aid}\n标题：{title}"
        if cover_path:
            print(cover_path)
            cm_list.append(Node(content=[Text(info_text), Image(file=cover_path)]))
        else:
            # 封面下载失败时退化为纯文字，不中断整体输出
            cm_list.append(Node(content=[Text(f"{info_text}\n（封面加载失败）")]))
    print(cm_list)
    await bot.send(event, cm_list)


# ──────────────────────────────────────────────────────────────────────────────
# JM 验车 / 下载（原有逻辑，保持不变）
# ──────────────────────────────────────────────────────────────────────────────
async def jm_search(bot,event,config,search_topic):
    user_info = await get_user(event.user_id)
    if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_search_level"]:
        await bot.send(event, "你没有权限使用该功能")
        return {"status": "failed", "message": "你没有权限使用该功能"}
    async def _call_search():
        global operating

        bot.logger.info(f"JM搜索: {search_topic}")
        keyword = search_topic
        if keyword.startswith((':', '：', ' ')):
            keyword = keyword[1:]
        keyword = keyword.strip()

        if not keyword:
            await bot.send(event, "请输入搜索关键字")
            return

        await bot.send(event, f"正在搜索「{keyword}」，请稍候...", True)

        jm_cfg = config.resource_collector.config["JMComic"]
        anti_nsfw = jm_cfg.get("anti_nsfw", "obfuscate")
        if getattr(event, "adapter_source", None) in ("telegram", "webui", "android") or getattr(event, "from_secondary", False):
            anti_nsfw = "no_censor"
            bot.logger.info("JM搜索：来源为 Telegram/WebUI/Android，免除图片混淆，返回原图")
        limit = jm_cfg.get("ranking_limit", 10)
        cover_workers = jm_cfg.get("cover_workers", 5)

        loop = asyncio.get_running_loop()
        try:
            with ThreadPoolExecutor() as executor:
                results = await loop.run_in_executor(
                    executor,
                    JM_search_with_covers,
                    keyword,
                    limit,
                    anti_nsfw,
                    cover_workers,
                )
        except Exception as e:
            logger.error(f"jm搜索失败: {e}")
            await bot.send(event, "搜索失败，请稍后再试", True)
            return

        if not results:
            await bot.send(event, "好像没有找到你说的本子呢~~~")
            return

        cm_list = [
            Node(content=[Text(
                f"「{keyword}」的搜索结果，共 {len(results)} 部\n"
                f"发送「验车+车牌号」可查看预览，「jm下载+车牌号」可下载完整PDF"
            )])
        ]
        for rank, (aid, title, cover_path) in enumerate(results, start=1):
            info_text = f"第 {rank} 条\n车牌号：{aid}\n标题：{title}"
            if cover_path:
                cm_list.append(Node(content=[Text(info_text), Image(file=cover_path)]))
            else:
                cm_list.append(Node(content=[Text(f"{info_text}\n（封面加载失败）")]))

        try:
            await bot.send(event, cm_list)
        except Exception as e:
            logger.error(f"jm搜索结果发送失败: {e}")
            await bot.send(event, "结果发送失败", True)

    asyncio.create_task(_call_search())
    return {"status": "running", "message": "任务已在后台启动，请耐心等待结果"}
def _get_peer_id(event):
    group_id = getattr(event, "group_id", None)
    return group_id if group_id is not None else event.user_id


def _is_banned_comic(comic_id, jm_cfg: dict) -> bool:
    ban_set = {str(item) for item in (jm_cfg.get("jm_ban") or [])}
    return str(comic_id) in ban_set


async def _register_operating(bot, event, comic_key: str) -> bool:
    """登记下载/预览占用；若已被占用则加入等待列表并返回 False。"""
    global operating
    peer_id = _get_peer_id(event)
    if comic_key in operating:
        waiting_peers = [pid for pid, _ in operating[comic_key]]
        if peer_id not in waiting_peers:
            operating[comic_key].append((peer_id, event))
            await bot.send(event, "相关文件占用中，请等待...", True)
        else:
            await bot.send(event, "已有相关文件占用，请稍等", True)
        return False
    operating[comic_key] = [(peer_id, event)]
    return True


async def jm_download(bot,event,config,comic_id):
    user_info = await get_user(event.user_id)
    if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_download_level"]:
        await bot.send(event, "你没有权限使用该功能")
        return {"status": "failed", "message": "你没有权限使用该功能"}

    async def _call_download():
        global operating
        jm_cfg = config.resource_collector.config["JMComic"]
        if _is_banned_comic(comic_id, jm_cfg):
            answers = jm_cfg["ban_answer"]
            await bot.send(event, answers[random.randint(0, len(answers) - 1)], True)
            return

        comic_key = str(comic_id)
        if not await _register_operating(bot, event, comic_key):
            return

        try:
            msg = await bot.send(event, "已启用线程,请等待下载完成", True)
            await delay_recall(bot, msg)
            #新增一个判断，当下载的本子有多个时直接拒绝
            if jm_cfg["禁止批量下载"]:
                if await check_jm_multiple(comic_id):
                    await bot.send(event, "检测到该jm包含多个本子，拒绝下载喵", True)
                    return

            loop = asyncio.get_running_loop()
            try:
                with ThreadPoolExecutor() as executor:
                    await loop.run_in_executor(
                        executor, downloadALLAndToPdf, comic_id,
                        jm_cfg["savePath"],
                    )
                bot.logger.info(
                    f"下载完成，车牌号：{comic_id} \n保存路径：{jm_cfg['savePath']} {comic_id} "
                )
            except Exception as e:
                bot.logger.error(f"JM下载失败 ({comic_id}): {e}")
                await bot.send(event, f"下载失败：{e}", True)
                return

            raw_pdf_path = f"{jm_cfg['savePath']}/{comic_id}.pdf"
            if not os.path.isfile(raw_pdf_path):
                bot.logger.error(f"JM下载后未找到PDF文件: {raw_pdf_path}")
                await bot.send(event, "下载失败：未生成 PDF 文件", True)
                return

            # 判断发送目标是否为 Telegram / WebUI / Android 等无审核限制渠道
            is_unrestricted_target = (
                getattr(event, "adapter_source", None) in ("telegram", "webui", "android")
                or getattr(event, "from_secondary", False)
                or any(
                    str(gid).startswith("11111") or str(gid) in ("879886836", "222222")
                    for gid, _ in operating.get(comic_key, [])
                )
            )

            # TG/WebUI/Android 环境下不需要加密，直接使用原始 PDF
            should_encrypt = jm_cfg["autoEncrypt"] and not is_unrestricted_target
            if should_encrypt:
                encryptor = AsyncPDFEncryptor()
                try:
                    encrypted_pdf_path = f"{jm_cfg['savePath']}/{comic_id}_encrypted.pdf"
                    await encryptor.encrypt_pdf_file(
                        raw_pdf_path,
                        encrypted_pdf_path,
                        f"{comic_id}",
                    )
                    pdf_path = encrypted_pdf_path
                except Exception as e:
                    bot.logger.error(f"encrypt_pdf_file error:{e}")
                    traceback.print_exc()
                    pdf_path = raw_pdf_path
            else:
                if is_unrestricted_target:
                    bot.logger.info("JM下载：检测到目标渠道为 Telegram/WebUI/Android，已免除 PDF 加密")
                pdf_path = raw_pdf_path

            msg_pdf = f"加密成功喵，密码：{comic_id}"
            # 这里压缩PDF，以免过大
            if jm_cfg["pdg_compress"] is True:
                # 首先检查该库有无正确安装
                Ghostscript_installed_check = False
                cmds = ['gs', 'gswin64c', 'gswin32c']  # 常见Ghostscript命令
                for cmd in cmds:
                    try:
                        result = subprocess.run([cmd, '--version'], capture_output=True, text=True)
                        if result.returncode == 0:
                            bot.logger.info(f"Ghostscript 已安装，版本号: {result.stdout.strip()}，命令: {cmd}")
                            Ghostscript_installed_check = True
                    except FileNotFoundError:
                        pass
                if Ghostscript_installed_check:
                    bot.logger.info('开始压缩下载的pdf文件')
                    pdf_path_cache = f"{jm_cfg['savePath']}/{comic_id}_cache.pdf"
                    dpi = 72
                    cmd = [
                        'gs',
                        '-sDEVICE=pdfwrite',
                        '-dCompatibilityLevel=1.4',
                        '-dPDFSETTINGS=/screen',
                        '-dNOPAUSE',
                        '-dQUIET',
                        '-dBATCH',
                        '-dDownsampleColorImages=true',
                        f'-dColorImageResolution={dpi}',
                        '-dDownsampleGrayImages=true',
                        f'-dGrayImageResolution={dpi}',
                        '-dDownsampleMonoImages=true',
                        f'-dMonoImageResolution={dpi}',
                        f'-sOutputFile={pdf_path_cache}',
                        pdf_path
                    ]
                    subprocess.run(cmd, check=True)
                    pdf_path = pdf_path_cache
                else:
                    bot.logger.error("Ghostscript 未安装或命令未添加到环境变量。")
            # #重命名文件
            if jm_cfg["is_rename"] is True:
                bot.logger.info('开始重命名本子')
                jm_name = await get_jm_name(comic_id)
                pdf_path_rename = f"{jm_cfg['savePath']}/{comic_id}_{jm_name}.pdf"
                shutil.copy(pdf_path, pdf_path_rename)
                pdf_path = pdf_path_rename

            # 新增Openlist上传方式
            targets = list(operating.get(comic_key, []))
            for _, target_event in targets:
                if jm_cfg["openlist"]["enable"] is True:
                    bot.logger.info('使用Openlist上传喵')
                    OpenList = OpenListClient(
                        jm_cfg["openlist"]["base_url"],
                        jm_cfg["openlist"]["username"],
                        jm_cfg["openlist"]["password"])
                    info = await OpenList.login()
                    bot.logger.info('Openlist登录成功，开始上传')
                    if info['status'] is False:
                        await bot.send(target_event, info['msg'])
                        return
                    info = await OpenList.upload_file(pdf_path, jm_cfg["openlist"]["upload_dir"])
                    if info['status'] is False:
                        await bot.send(target_event, info['msg'])
                        return
                    base_url = jm_cfg["openlist"]["base_url"] + jm_cfg["openlist"]["upload_dir"]
                    msg_pdf = f"请前往此网址查看：\n{base_url}"
                    await bot.send(target_event, msg_pdf)
                    await OpenList.logout()
                else:
                    msg = await bot.send(target_event, "下载完成了( >ρ< )。请等待上传完成。")
                    if not os.path.exists('/mnt/video_disk/temp/JM'):
                        await bot.send(target_event, File(file=pdf_path))
                    if jm_cfg["autoEncrypt"] and not is_unrestricted_target:
                        await bot.send(target_event, msg_pdf)
                    await delay_recall(bot, msg)
            bot.logger.info("移除下载任务缓存")
            operating.pop(comic_key, None)
            if jm_cfg["autoClearPDF"]:
                await wait_and_delete_file(
                    bot,
                    file_path=raw_pdf_path,
                )
                if jm_cfg["autoEncrypt"]:
                    await wait_and_delete_file(
                        bot,
                        file_path=f"{jm_cfg['savePath']}/{comic_id}_encrypted.pdf",
                    )
        except Exception as e:
            bot.logger.error(e)
        finally:
            operating.pop(comic_key, None)


    asyncio.create_task(_call_download())
    return {"status": "running", "message": "任务已在后台启动，请耐心等待结果"}
async def jm_preview(bot, event, config, comic_id=607279,mode_check='preview'):
    async def _call_jm():
        global operating
        jm_cfg = config.resource_collector.config["JMComic"]
        if _is_banned_comic(comic_id, jm_cfg):
            answers = jm_cfg["ban_answer"]
            await bot.send(event, answers[random.randint(0, len(answers) - 1)], True)
            return

        comic_key = str(comic_id)
        if not await _register_operating(bot, event, comic_key):
            return

        try:
            bot.logger.info(f"JM验车 {comic_id}")
            if mode_check in ['preview']:
                msg = await bot.send(event, "下载中...稍等喵", True)
                await delay_recall(bot, msg)
            if jm_cfg["openlist"]["enable"] is True:
                anti_nsfw = 'no_censor'
            else:
                # 主bot接入公开平台需对图片脱敏；副bot/Telegram/WebUI/Android 等内部通道无需，直接返回原图。
                anti_nsfw = jm_cfg["anti_nsfw"]
                if getattr(event, "adapter_source", None) in ("telegram", "webui", "android") or getattr(event, "from_secondary", False):
                    anti_nsfw = "no_censor"
                    bot.logger.info("JM预览：来源为 Telegram/WebUI/Android，免除图片混淆，返回原图")
            try:
                loop = asyncio.get_running_loop()
                with ThreadPoolExecutor() as executor:
                    png_files = await loop.run_in_executor(
                        executor, downloadComic, comic_id, 1,
                        jm_cfg["previewPages"],
                        anti_nsfw,
                        jm_cfg["gif_compress"],
                    )
            except Exception as e:
                bot.logger.error(f"JM预览下载失败 ({comic_id}): {e}")
                await bot.send(event, f"下载失败：{e}", True)
                return

            if not png_files:
                bot.logger.warning(f"JM预览未获取到图片: {comic_id}")
                await bot.send(event, f"未能获取到本子 {comic_id} 的预览图片（可能不存在、已下架或需要登录）", True)
                return

            if jm_cfg["openlist"]["enable"] is True:
                bot.logger.info('使用Openlist上传喵')
                OpenList = OpenListClient(
                    jm_cfg["openlist"]["base_url"],
                    jm_cfg["openlist"]["username"],
                    jm_cfg["openlist"]["password"])
                info = await OpenList.login()
                bot.logger.info('Openlist登录成功，开始上传')
                if info['status'] is False:
                    await bot.send(event, info['msg'])
                    return
                folder_path = jm_cfg["openlist"]["upload_dir"] + f'/cache/{comic_id}'
                for img_path in png_files:
                    info = await OpenList.upload_file(img_path, folder_path)
                    if info['status'] is False:
                        await bot.send(event, info['msg'])
                        return
                base_url = jm_cfg["openlist"]["base_url"] + folder_path
                msg_pdf = f"请前往此网址查看：\n{base_url}"
                for _, target_event in list(operating.get(comic_key, [])):
                    await bot.send(target_event, msg_pdf)
                await OpenList.logout()
            else:
                cmList = []
                bot.logger.info(png_files)
                cmList.append(Node(content=[Text(
                    f"车牌号：{comic_id} \nbot仅提供本子部分页面预览。\n图片已经过处理，但不保证百分百不被吞。预览是黑色是正常的，点进去查看"
                )]))
                for path in png_files:
                    cmList.append(Node(content=[Image(file=path)]))
                for _, target_event in list(operating.get(comic_key, [])):
                    await bot.send(target_event, cmList)
        except Exception as e:
            bot.logger.error(f"JM预览异常 ({comic_id}): {e}")
        finally:
            operating.pop(comic_key, None)


    user_info = await get_user(event.user_id)
    if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_search_level"]:
        await bot.send(event, "你没有权限使用该功能")
        return {"status": "failed", "message": "你没有权限使用该功能"}
    asyncio.create_task(_call_jm())
    return {"status": "running", "message": "任务已在后台启动，请耐心等待结果"}


async def jm_comic(
    bot,
    event,
    config,
    action: str,
    query: str = "",
    comic_id=None,
    **kwargs,
):
    """统一 JMComic 漫画工具：search(搜索) / preview(预览/验车) / download(下载PDF)。"""
    act = str(action or "").strip().lower()
    if act in ("search", "搜索"):
        keyword = str(query or kwargs.get("search_topic") or (comic_id if comic_id is not None else "")).strip()
        if not keyword:
            await bot.send(event, "请输入要搜索的关键词~", True)
            return {"status": "failed", "message": "缺少搜索关键词"}
        return await jm_search(bot, event, config, keyword)

    if act in ("preview", "验车", "预览", "download", "下载"):
        raw_id = comic_id if comic_id is not None else query
        digits = re.findall(r"\d+", str(raw_id or ""))
        if not digits:
            await bot.send(event, "请提供有效的 JM 车牌号（纯数字 ID）~", True)
            return {"status": "failed", "message": "缺少有效的 comic_id"}
        cid = int(digits[0])
        if act in ("preview", "验车", "预览"):
            return await jm_preview(bot, event, config, cid)
        return await jm_download(bot, event, config, cid)

    await bot.send(event, f"不支持的 JM 操作：{action}", True)
    return {"status": "failed", "message": f"不支持的 action: {action}"}


def main(bot, config):

    logger = bot.logger

    # 启动时后台异步初始化 zlibrary，绝不阻塞启动流程
    start_zlibrary_background_init(config)

    asmr_task_activated = False

    @bot.on(GroupMessageEvent)
    @bot.on(PrivateMessageEvent)
    async def book_resource_search(event):
        if str(event.pure_text).startswith("搜书"):
            book_name = str(event.pure_text).split("搜书")[1]
            await search_book_info(bot, event, config, book_name)

    @bot.on(GroupMessageEvent)
    @bot.on(PrivateMessageEvent)
    async def book_resource_download(event):
        if str(event.pure_text).startswith("下载书"):
            try:
                book_id = str(event.pure_text).split("下载书")[1].split(" ")[0]
                hash = str(event.pure_text).split("下载书")[1].split(" ")[1]
                await call_download_book(bot, event, config, book_id, hash)
            except Exception as e:
                bot.logger.error(f"book_resource_download error:{e}")
                await bot.send(event, "指令格式错误，请使用'下载书{book_id} {hash}'")
        elif event.pure_text == "随机奥术" or event.pure_text == "随机asmr" or event.pure_text == "随机奥数":
            await call_asmr(bot, event, config)
        elif event.pure_text == "最新asmr" or event.pure_text == "最新奥术" or event.pure_text == "最新奥数":
            await call_asmr(bot, event, config, mode="latest")
        elif event.pure_text == "最热asmr" or event.pure_text == "最热奥术" or event.pure_text == "热门asmr":
            await call_asmr(bot, event, config, mode="hotest")

    @bot.on(LifecycleMetaEvent)
    async def _(event):
        nonlocal asmr_task_activated
        if not asmr_task_activated:
            asmr_task_activated = True
            asyncio.create_task(asmr_monitor_loop(bot, event, config))

    async def asmr_monitor_loop(bot, event, config):
        """ASMR监控循环"""
        while True:
            try:
                await check_latest_asmr(bot, event, config)
            except Exception as e:
                bot.logger.error(e)
            await asyncio.sleep(700)

    """
    以下为jm的功能实现
    """

    @bot.on(GroupMessageEvent)
    async def querycomic(event: GroupMessageEvent):
        if event.pure_text.startswith("jm搜") or event.pure_text.startswith("JM搜"):
            user_info = await get_user(event.user_id)
            if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_search_level"]:
                await bot.send(event, "你没有权限使用该功能")
                return

            index = event.pure_text.find("搜")
            if index == -1:
                await bot.send(event, "指令格式错误，请使用'jm搜{关键字}'")
                return
            keyword = event.pure_text[index + 1:]
            if keyword.startswith((':', '：', ' ')):
                keyword = keyword[1:]
            keyword = keyword.strip()

            if not keyword:
                await bot.send(event, "请输入搜索关键字")
                return

            await bot.send(event, f"正在搜索「{keyword}」，请稍候...", True)

            jm_cfg = config.resource_collector.config["JMComic"]
            anti_nsfw = jm_cfg.get("anti_nsfw", "obfuscate")
            if getattr(event, "adapter_source", None) in ("telegram", "webui", "android") or getattr(event, "from_secondary", False):
                anti_nsfw = "no_censor"
                bot.logger.info("JM搜索：来源为 Telegram/WebUI/Android，免除图片混淆，返回原图")
            limit = jm_cfg.get("ranking_limit", 10)
            cover_workers = jm_cfg.get("cover_workers", 5)

            loop = asyncio.get_running_loop()
            try:
                with ThreadPoolExecutor() as executor:
                    results = await loop.run_in_executor(
                        executor,
                        JM_search_with_covers,
                        keyword,
                        limit,
                        anti_nsfw,
                        cover_workers,
                    )
            except Exception as e:
                logger.error(f"jm搜索失败: {e}")
                await bot.send(event, "搜索失败，请稍后再试", True)
                return

            if not results:
                await bot.send(event, "好像没有找到你说的本子呢~~~")
                return

            cm_list = [
                Node(content=[Text(
                    f"「{keyword}」的搜索结果，共 {len(results)} 部\n"
                    f"发送「验车+车牌号」可查看预览，「jm下载+车牌号」可下载完整PDF"
                )])
            ]
            for rank, (aid, title, cover_path) in enumerate(results, start=1):
                info_text = f"第 {rank} 条\n车牌号：{aid}\n标题：{title}"
                if cover_path:
                    cm_list.append(Node(content=[Text(info_text), Image(file=cover_path)]))
                else:
                    cm_list.append(Node(content=[Text(f"{info_text}\n（封面加载失败）")]))

            try:
                await bot.send(event, cm_list)
            except Exception as e:
                logger.error(f"jm搜索结果发送失败: {e}")
                await bot.send(event, "结果发送失败", True)

    @bot.on(GroupMessageEvent)
    async def ranking_comic(event: GroupMessageEvent):
        """今日jm / 本周jm：图文并茂的排行榜合并转发"""
        text = event.pure_text
        if text in ('今日jm', '今日JM'):
            asyncio.create_task(call_jm_ranking(bot, event, config, mode="today"))
        elif text in ('本周jm', '本周JM'):
            asyncio.create_task(call_jm_ranking(bot, event, config, mode="week"))

    @bot.on(GroupMessageEvent)
    async def download(event: GroupMessageEvent):
        if event.pure_text.startswith("验车") or event.pure_text.lower().startswith("jm验车") or event.pure_text == "随机本子":
            user_info = await get_user(event.user_id)
            if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_random_level"]:
                await bot.send(event, "你没有权限使用该功能")
                return
            mode_check = 'preview'
            try:
                if event.pure_text.startswith("验车"):
                    comic_id = int(event.pure_text.replace("验车", ""))
                elif event.pure_text.lower().startswith("jm验车"):
                    comic_id = int(event.pure_text.lower().replace("jm验车", ""))
                else:
                    context = ['正在随机ing，请稍等喵~~', '正在翻找好看的本子喵~', '嘿嘿，JM，启动！！！！', '正在翻找JM.jpg',
                               '有色色！我来了', 'hero来了喵~~', '了解~', '全力色色ing~']
                    await bot.send(event, random.choice(context))
                    context = await asyncio.to_thread(JM_search_month)
                    comic_id = random.choice(context)
                    mode_check = 'random'
            except Exception as e:
                logger.error(e)
                await bot.send(event, "无效输入 int，指令格式如下\n验车【车牌号】\n如：验车604142", True)
                return
            await jm_preview(bot,event,config,comic_id,mode_check)
            #await jm_search(bot, event, config, comic_id)
            #await call_jm(bot, event, config, mode="preview", comic_id=comic_id)

    @bot.on(GroupMessageEvent)
    async def downloadAndToPdf(event: GroupMessageEvent):
        if event.pure_text.lower().startswith("jm下载"):
            user_info = await get_user(event.user_id)
            if user_info.permission < config.resource_collector.config["jmcomic"]["jm_comic_download_level"]:
                await bot.send(event, "你没有权限使用该功能")
                return
            try:
                comic_id = int(event.pure_text.lower().replace("jm下载", ""))
                logger.info(f"JM下载启动 aim: {comic_id}")
            except:
                await bot.send(event, "非法参数，指令示例 JM下载601279")
                return
            await jm_download(bot, event, config, comic_id)
            #await call_jm(bot, event, config, mode="download", comic_id=comic_id)


async def wait_and_delete_file(bot, file_path, interval=60):
    await asyncio.sleep(1800)  # 30min后自动删除
    for _ in range(10):
        try:
            shutil.os.remove(file_path)
            bot.logger.info(f"文件 {file_path} 已成功删除")
            return
        except PermissionError:
            bot.logger.warning(f"文件 {file_path} 被占用，等待重试...")
            await asyncio.sleep(interval)
        except FileNotFoundError:
            bot.logger.warning(f"文件 {file_path} 已不存在")
            return
        except Exception as e:
            bot.logger.error(f"删除文件时出现错误: {e}")
            return

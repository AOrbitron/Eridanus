import os
import random
import traceback
import shutil
import pprint
from developTools.event.events import GroupMessageEvent
from developTools.message.message_components import Node, Text, Image, Music
from framework_common.database_util.User import get_user
from framework_common.utils.random_str import random_str
from framework_common.utils.utils import download_img
from run.basic_plugin.service.anime_setu import anime_setu, anime_setu1
from run.basic_plugin.service.cloudMusic import cccdddm
from run.basic_plugin.service.divination import tarotChoice
from run.basic_plugin.service.weather_query import weather_query
from framework_common.manshuo_draw.manshuo_draw import *
"""
供func call调用
"""
async def call_menu(bot, event, config):
    doc_dir = 'data/pictures/doc'
    file_lists, reply_list = [], []
    if os.path.isdir(doc_dir):
        for file in os.listdir(doc_dir):
            if file.startswith('help_menu_page') and file.endswith('.png'):
                file_lists.append(file)
    def _page_sort_key(name: str):
        tail = name.split('page')[-1].replace('.png', '')
        return (0, int(tail)) if tail.isdigit() else (1, name)
    file_lists.sort(key=_page_sort_key)
    send_text = config.common_config.menu["help_menu"]["send_text"].replace(r'\\n','\n').replace(r'\n','\n')
    if file_lists == []:
        await bot.send(event, f'图片菜单丢失，请联系管理员重新生成\n{send_text}')
        return
    if config.common_config.menu["help_menu"]["send_as_node"]:
        node_list = [Node(
            content=[Text(send_text)])]

        for file_name in file_lists:
            node_list.append(Node(content=[Image(file=os.path.join(doc_dir, file_name))]))
        await bot.send(event, node_list)
    else:
        for file_name in file_lists:
            reply_list.append(Image(file=os.path.join(doc_dir, file_name)))
        reply_list.append(send_text)
        await bot.send(event, reply_list)



async def call_weather_query(bot, event, config, location=None, city=None):
    """Explicit location/city wins; otherwise use the current user's saved city."""
    location = (location or city or "").strip()
    if not location or location.lower() in {"无", "未设置", "none", "null"}:
        # Scheduled AnyEvent has user_id but no sender.
        user_info = await get_user(event.user_id)
        location = (getattr(user_info, "city", None) or "").strip()
    if not location or location.lower() in {"无", "未设置", "none", "null"}:
        return {"result": "你还没有设置所在城市，请先发送“修改城市 城市名”，再查询天气。"}
    r = await weather_query(config.common_config.basic_config["proxy"]["http_proxy"],
                            config.basic_plugin.config["心知天气"]["api_key"], location)
    return {"result": r}


async def call_setu(bot, event, config, tags, num=3):
    user_info = await get_user(event.user_id, event.sender.nickname)

    if user_info.permission >= config.basic_plugin.config["setu"]["setu_operate_level"]:
        try:
            r = await anime_setu(tags, num, config.basic_plugin.config["setu"]["r18mode"])
            fordMes = []
            for i in r:
                try:
                    url = i["url"].replace("i.pximg.net", "i.pixiv.re")
                    page = i["page"]
                    author = i["author"]
                    author_uid = i["author_uid"]
                    tags = i["tags"]
                    path = f"data/pictures/cache/{random_str()}.png"
                    bot.logger.info(f"Downloading {url} to {path}")
                    if config.basic_plugin.config["setu"]["download"]:
                        p = await download_img(url, path, config.basic_plugin.config["setu"]["gray_layer"],
                                               proxy=config.common_config.basic_config["proxy"]["http_proxy"])
                    else:
                        p = url
                    r = Node(
                        content=[Text(f"link：{page}\n作者：{author}\nUID：{author_uid}\n标签：{tags}\n"), Image(file=p)])
                    fordMes.append(r)
                except Exception as e:
                    bot.logger.error(f"Error downloading: {e}")
                    continue
        except Exception as e:
            bot.logger.error(f"Error in setu: {e}")
            fordMes = []
        if not fordMes:
            bot.logger.warning("No setu found.Change resource")
            r = await anime_setu1(tags, num, config.basic_plugin.config["setu"]["r18mode"])
            for i in r:
                try:
                    url = i["urls"]["regular"]
                    title = i["title"]
                    author = i["author"]
                    tags = i["tags"]
                    path = f"data/pictures/cache/{random_str()}.png"
                    bot.logger.info(f"Downloading {url} to {path}")
                    if config.basic_plugin.config["setu"]["download"]:
                        p = await download_img(url, path, config.basic_plugin.config["setu"]["gray_layer"],
                                               proxy=config.common_config.basic_config["proxy"]["http_proxy"])
                    else:
                        p = url
                    r = Node(content=[Text(f"标题：{title}\n作者：{author}\n标签：{tags}\nurl：{url}"), Image(file=p)])
                    fordMes.append(r)
                except Exception as e:

                    traceback.print_exc()
                    bot.logger.error(f"Error downloading: {e}")
                    try:
                        fordMes.append(Node(content=[Text(f"标题：{title}\n作者：{author}\n标签：{tags}\nurl：{url}")]))
                    except:
                        pass
        if not fordMes:
            await bot.send(event, "没有找到符合条件的涩图/或下载失败，换个标签试试吧")
            return
        await bot.send(event, fordMes)
    else:
        await bot.send(event, "权限不够呢.....")


async def call_tarot(bot, event, config):
    if config.basic_plugin.config["tarot"]["彩蛋牌"] and random.randint(1, 100) < \
            config.basic_plugin.config["tarot"]["彩蛋牌"]["probability"]:
        cards_ = config.basic_plugin.config["tarot"]["彩蛋牌"]["card_index"]
        card = random.choice(cards_)
        card_path, text = list(card.items())[0]
        if text == "": text = "no description"
        await bot.send(event, [Text(f"{text}"), Image(file=card_path)])
        return {"text": "开出彩蛋牌，来源：jojo的奇妙冒险", "img": card_path}
    txt, img, tarots = tarotChoice('bilibili')
    await bot.send(event, Image(file=(
        await manshuo_draw([{'type': 'basic_set', 'img_width': 750, 'img_name_save': f'{event.pure_text}_{tarots}.png'},
                            {'type': 'img', 'subtype': 'common_with_des_right', 'img': [img], 'content': [txt]}]))))
    return {"text": txt, "img": img}


async def call_fortune(bot, event, config):
    r = random.randint(1, 100)
    if r <= 10:
        card_ = "data/pictures/Amamiya/谕吉.jpg"
    elif 10 < r <= 30:
        card_ = "data/pictures/Amamiya/大吉.jpg"
    elif 30 < r <= 60:
        card_ = "data/pictures/Amamiya/中吉.jpg"
    elif 60 < r <= 90:
        card_ = "data/pictures/Amamiya/小吉.jpg"
    else:
        card_ = "data/pictures/Amamiya/凶.jpg"
    await bot.send(event, [Text(f"{event.sender.nickname}今天的运势是："), Image(file=card_)])


async def call_pick_music(
    bot,
    event,
    config,
    aim: str = "",
    action: str = "card",
    level: str = None,
    url: str = "",
):
    """
    统一网易云音乐工具（整合原点歌 call_pick_music 与网易云解析下载 parse_cloud_music）：
    - action="card"（默认）：按歌名/歌手搜索并发送网易云音乐卡片
    - action="download"（或 aim/url 为网易云链接）：解析并下载网易云单曲音频文件与封面卡片
    """
    target = str(url or aim or "").strip()
    if not target:
        await bot.send(event, "请提供歌名、歌手或网易云音乐链接/ID~")
        return {"status": "failed", "message": "缺少歌曲信息"}

    act = str(action or "card").strip().lower()
    is_url = target.startswith(("http://", "https://")) or "163.com" in target or "163cn.tv" in target
    want_download = act in ("download", "parse", "dl", "下载", "解析") or is_url

    from framework_common.framework_util.music_config import listen_music_enabled
    if not want_download and listen_music_enabled(config):
        return {"status": "disabled", "message": "当前已启用 Bilibili 点歌，网易云点歌已互斥关闭"}

    if want_download:
        from run.streaming_media.cloud_music_parsing import parse_cloud_music
        song_target = target
        if not is_url and not target.isdigit():
            try:
                r = await cccdddm(target)
                if not r:
                    await bot.send(event, f"没有找到歌曲「{target}」~")
                    return {"status": "not_found", "aim": target}
                song_target = str(r[0][1])
            except Exception as e:
                bot.logger.error(f"Error searching music for download: {e}")
                await bot.send(event, "搜索歌曲失败，请提供网易云链接或歌曲ID试试~")
                return {"status": "failed", "message": str(e)}
        await parse_cloud_music(bot, event, config, song_target, level=level)
        return {"status": "ok", "action": "download", "target": song_target}

    try:
        r = await cccdddm(target)
        await bot.send(event, Music(type="163", id=r[0][1]))
        return {"status": "ok", "action": "card", "song_id": r[0][1]}
    except Exception as e:
        bot.logger.error(f"Error in pick_music: {e}")
        await bot.send(event, "出错了，再试一次看看？")
        return {"status": "failed", "message": str(e)}


def main(bot, config):
    global avatar
    avatar = False
    if not os.path.exists('data/pictures/cache'):
        os.makedirs('data/pictures/cache')

    @bot.on(GroupMessageEvent)
    async def weather_query(event: GroupMessageEvent):
        if event.pure_text.startswith("查天气"):
            #await bot.send(event, "已修改")
            remark = event.pure_text.split("查天气")[1].strip()
            r = await call_weather_query(bot, event, config, remark)
            await bot.send(event, str(r.get("result")))
            #await bot.set_friend_remark(event.user_id, remark)

    @bot.on(GroupMessageEvent)
    async def weather(event: GroupMessageEvent):
        if event.pure_text.startswith("/setu"):
            tags = event.pure_text.replace("/setu", "").split(" ")
            try:
                await call_setu(bot, event, config, tags[2:], int(tags[1]))
            except Exception as e:
                bot.logger.error(f"Error in setu: {e}")
                await bot.send(event, "出错，格式请按照\n/setu 数量 标签 标签")

    @bot.on(GroupMessageEvent)
    async def cyber_divination(event: GroupMessageEvent):
        if event.pure_text == "运势":
            await call_fortune(bot, event, config)

    @bot.on(GroupMessageEvent)
    async def help_menu(event: GroupMessageEvent):
        if event.pure_text in ["帮助", "菜单", "/help", "/menu"]:
            await call_menu(bot, event, config)
        if "/remenu"==event.pure_text and event.sender.user_id==config.common_config.basic_config["master"]["id"]:
            bot.logger.info(f"开始重新生成菜单")
            await bot.send(event, "开始重新生成菜单")
            cache_dir = 'data/pictures/cache'
            doc_dir = 'data/pictures/doc'
            os.makedirs(cache_dir, exist_ok=True)
            os.makedirs(doc_dir, exist_ok=True)
            for name in os.listdir(cache_dir):
                if name.startswith('help_menu_page') and name.endswith('.png'):
                    os.remove(os.path.join(cache_dir, name))

            reply_list = []
            generated_files = []
            menu_context = await menu_maker()
            for page_number in menu_context:
                bot.logger.info(f"开始生成 {page_number} 菜单")
                img_path = await manshuo_draw(menu_context[page_number])
                generated_files.append(img_path)
                reply_list.append(Node(content=[Image(file=img_path)]))
            bot.logger.info(f"菜单生成完毕，开始推送")
            await bot.send(event, reply_list)
            for name in os.listdir(doc_dir):
                if name.startswith('help_menu_page') and name.endswith('.png'):
                    os.remove(os.path.join(doc_dir, name))
            for img_path in generated_files:
                if img_path and os.path.exists(img_path):
                    shutil.copy(img_path, os.path.join(doc_dir, os.path.basename(img_path)))
                    os.remove(img_path)


    @bot.on(GroupMessageEvent)
    async def cyber_divination_tarot(event: GroupMessageEvent):
        if event.pure_text == "今日塔罗":
            if config.basic_plugin.config["tarot"]["彩蛋牌"] and random.randint(1, 100) < \
                    config.basic_plugin.config["tarot"]["彩蛋牌"]["probability"]:
                cards_ = config.basic_plugin.config["tarot"]["彩蛋牌"]["card_index"]
                card = random.choice(cards_)
                img, txt = list(card.items())[0]
                if txt == "": txt = "no description"
            else:txt, img, tarots = tarotChoice(config.basic_plugin.config["tarot"]["mode"])
        elif event.pure_text == "抽象塔罗":
            txt, img, tarots = tarotChoice('AbstractImages')
        elif event.pure_text == "bili塔罗" or event.pure_text == "2233塔罗":
            txt, img, tarots = tarotChoice('bilibili')
        else:return
        await bot.send(event, Image(file=(await manshuo_draw([{'type': 'basic_set', 'img_width':750, 'img_name_save': f'{event.pure_text}_{tarots}.png'},
                                                              {'type': 'img', 'subtype': 'common_with_des_right','img': [img],'content': [txt]}]))))



    @bot.on(GroupMessageEvent)
    async def pick_music(event: GroupMessageEvent):
        from framework_common.framework_util.music_config import listen_music_enabled
        if listen_music_enabled(config):
            return
        if event.pure_text.startswith("点歌 "):
            song_name = event.pure_text.split("点歌 ")[1]
            await call_pick_music(bot, event, config, song_name)

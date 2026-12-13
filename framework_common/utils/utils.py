
import inspect
import os
import urllib.parse

import asyncio


from framework_common.ToolKits import Util
from developTools.message.message_components import Reply, Mface
from developTools.message.message_components import Image as Bot_Image


util=Util.get_instance()
async def delay_recall(bot, msg, interval=20):
    """
    延迟撤回消息的非阻塞封装函数，撤回机器人自身消息可以先msg = await bot.send(event, 'xxx')然后调用await delay_recall(bot, msg, 20)这样来不阻塞的撤回，默认20秒后撤回
    
    参数:
        bot
        msg: 消息
        interval: 延迟时间（秒）
    """
    async def recall_task():
        await asyncio.sleep(interval)
        await bot.recall(msg['data']['message_id'])

    asyncio.create_task(recall_task())


def get_local_file_path(url: str) -> str:
    r"""
    解析本地 URI / 绝对路径 / 兼容反斜杠与 URL 解码
    支持 file:///D:/..., file://D:/..., /D:/..., D:/..., D:\... 等
    """
    if not url:
        return ""
    p = str(url).strip()
    if p.startswith("file:///"):
        p = p[8:]
    elif p.startswith("file://"):
        p = p[7:]
    try:
        p = urllib.parse.unquote(p)
    except Exception:
        pass
    if len(p) >= 3 and p[0] in ('/', '\\') and p[2] == ':' and p[1].isalpha():
        p = p[1:]
    return os.path.normpath(p)

def is_local_file_path(url: str) -> bool:
    """判断输入是否为本地文件或 file:// URI"""
    if not url:
        return False
    u = str(url).strip()
    if u.startswith("file://"):
        return True
    if u.startswith(("http://", "https://", "data:image")):
        return False
    if len(u) >= 2 and u[1] == ':' and u[0].isalpha():
        return True
    if u.startswith(('/', '\\')):
        return True
    norm = get_local_file_path(u)
    return os.path.exists(norm)

def _extract_img_from_chain(chain):
    """从 MessageChain 或消息段列表中提取首个 Image / Mface 的 url 或 file。"""
    if not chain:
        return False
    if hasattr(chain, "has") and hasattr(chain, "get"):
        if chain.has(Bot_Image):
            item = chain.get(Bot_Image)[0]
            url = getattr(item, "url", None) or getattr(item, "file", None)
            if url:
                return url
        if chain.has(Mface):
            item = chain.get(Mface)[0]
            url = getattr(item, "url", None) or getattr(item, "file", None)
            if url:
                return url
        return False

    if isinstance(chain, (list, tuple)):
        for seg in chain:
            if isinstance(seg, (Bot_Image, Mface)):
                url = getattr(seg, "url", None) or getattr(seg, "file", None)
                if url:
                    return url
            elif isinstance(seg, dict) and seg.get("type") in ("image", "mface"):
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                url = data.get("url") or data.get("file") or seg.get("url") or seg.get("file")
                if url:
                    return url
    return False


async def get_img(event, bot):
    """
    获取消息中或者引用消息中的图片 url，如果没有找到返回 False。
    兼容 OneBot v11 与 Milky 适配器（自动透传 group_id/user_id 上下文，支持对象或 dict 返回结构）；
    若引用消息中不含图片，则自动回退检查当前消息自身是否附带图片。
    """
    chain = getattr(event, "message_chain", None)
    if not chain:
        return False

    if chain.has(Reply):
        reply_id = chain.get(Reply)[0].id
        try:
            try:
                msg_id_arg = int(reply_id)
            except (TypeError, ValueError):
                msg_id_arg = reply_id

            get_msg_fn = getattr(bot, "get_msg", None)
            if callable(get_msg_fn):
                kwargs = {}
                try:
                    params = inspect.signature(get_msg_fn).parameters
                    if "group_id" in params and getattr(event, "group_id", None) is not None:
                        kwargs["group_id"] = event.group_id
                    if "user_id" in params and getattr(event, "group_id", None) is None and getattr(event, "user_id", None) is not None:
                        kwargs["user_id"] = event.user_id
                except (TypeError, ValueError):
                    pass
                msg = await get_msg_fn(msg_id_arg, **kwargs)
            else:
                msg = None
        except Exception as exc:
            if hasattr(bot, "logger"):
                bot.logger.warning(f"get_img 拉取引用消息 get_msg({reply_id}) 失败: {exc}")
            msg = None

        if msg is not None:
            quoted_chain = None
            if isinstance(msg, dict):
                data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
                quoted_chain = data.get("message") or msg.get("message")
            elif hasattr(msg, "message_chain"):
                quoted_chain = msg.message_chain
            elif hasattr(msg, "message"):
                quoted_chain = msg.message

            if hasattr(bot, "logger"):
                bot.logger.debug(f"get_img 获取到的引用消息：{quoted_chain}")
            quoted_img = _extract_img_from_chain(quoted_chain)
            if quoted_img:
                return quoted_img

    return _extract_img_from_chain(chain)



def parse_arguments(arg_string, original_dict):
    args = arg_string.split()
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith('--') and len(arg) > 2:
            key = arg[2:]
            value_parts = []
            j = i + 1
            while j < len(args) and not args[j].startswith('--'):
                value_parts.append(args[j])
                j += 1
            if value_parts:
                value = ' '.join(value_parts)
                try:
                    value = int(value)
                except ValueError:
                    try:
                        value = float(value)
                    except ValueError:
                        pass
                original_dict[key] = value
                i = j - 1
            else:
                if key in original_dict:
                    del original_dict[key]
        i += 1
    return original_dict
def convert_list_to_type(input_list, target_type_str="int"):
    """
    将列表中的每个元素尝试转换为指定类型, 返回转换后的列表
    input_list: 原始列表，包含各种可转换的元素。
    target_type_str: 目标类型名称，例如 "int", "float", "str" 等。
    """
    type_mapping = {
        'int': int,
        'float': float,
        'str': str,
        'bool': bool,
        'complex': complex,
    }
    convert_func = type_mapping.get(target_type_str.lower())
    if not convert_func:
        raise ValueError(f"不支持的类型: {target_type_str}")
    converted_list = []
    error_occurred = False
    for index, item in enumerate(input_list):
        try:
            converted_item = convert_func(item)
            converted_list.append(converted_item)
        except (ValueError, TypeError):
            print(f"转换失败：元素 '{item}'（位置索引 {index}）无法转换为 {target_type_str}")
            error_occurred = True
    if error_occurred:
        return input_list
    else:
        return converted_list

#以下函数均建议直接使用Util类中的方法，这将更加简便，出于兼容性考虑，原函数暂时保留
async def url_to_base64(url):
    """图片2base64"""
    return await util.image.Image2Base64(url)
async def download_img(url, path=None, gray_layer=False, proxy=None, headers=None):
    """下载图片"""
    return await util.image.download_img(url, path, gray_layer, proxy, headers)
async def download_file(url,path,proxy=None):
    """下载文件"""
    return await util.file.download_file(url,path,proxy)
def get_headers():
    """随机headers"""
    return util.network.random_headers()

def merge_audio_files(audio_files: list, output_file: str) -> str:
    """
    合并音频文件列表并保存为一个文件，支持 MP3、FLAC、WAV 等格式。
    :param audio_files: 音频文件路径列表（支持 wav, mp3, flac 等格式）。
    :param output_file: 输出的合并音频文件路径。
    :return: 输出文件路径。
    """
    return util.file.merge_audio_files(audio_files, output_file)





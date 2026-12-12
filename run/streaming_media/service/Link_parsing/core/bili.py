from bilibili_api import hot, sync,Credential,dynamic
import requests
import platform
import subprocess
import re
import os
import subprocess
import aiofiles
import httpx
from typing import Optional
import asyncio
from PIL import Image, ImageDraw, ImageFont
import time
from io import BytesIO
import inspect
import random
import pprint
import traceback
from urllib.parse import urlparse, urlunparse
#from run.streaming_media.service.bili_dynamic.data import *

BILI_UPOS_FALLBACK_HOSTS = (
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirror08c.bilivideo.com",
)

_BILI_FRAGILE_HOST_MARKERS = (
    ".mcdn.bilivideo.cn",
    ".szbdyd.com",
    ".pcdn.",
    "akamaized.net",
    "mirrorcosov.bilivideo.com",
    "mirroraliov.bilivideo.com",
    "mirrorhwov.bilivideo.com",
)


def _is_fragile_bili_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return True
        if parsed.port not in (None, 80, 443):
            return True
        if any(marker in host for marker in _BILI_FRAGILE_HOST_MARKERS):
            return True
        if host.startswith("xy") and host.endswith(".bilivideo.cn"):
            return True
        return False
    except Exception:
        return True


def _is_swappable_upos_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if "/upgcxcode/" in path or "/v1/resource/" in path:
            return True
        return host.endswith((".bilivideo.com", ".bilivideo.cn", ".akamaized.net")) and "upos" in host
    except Exception:
        return False


def build_bili_candidate_urls(url, backup_urls=None) -> list[str]:
    """整理并排序 B 站媒体下载候选 URL：优先官方标准端口节点，追加备用节点与 UPOS 镜像回退。"""
    raw_urls = []
    if isinstance(url, (list, tuple)):
        raw_urls.extend(url)
    elif isinstance(url, str):
        raw_urls.append(url)
    if isinstance(backup_urls, (list, tuple)):
        raw_urls.extend(backup_urls)
    elif isinstance(backup_urls, str):
        raw_urls.append(backup_urls)

    deduped = []
    seen = set()
    for u in raw_urls:
        if isinstance(u, str):
            u = u.strip()
            if u and u not in seen:
                seen.add(u)
                deduped.append(u)

    preferred = [u for u in deduped if not _is_fragile_bili_url(u)]
    fragile = [u for u in deduped if _is_fragile_bili_url(u)]

    # 生成官方 UPOS 镜像兜底（解决 PCDN 连不上 / 海外节点 567 / Akamai 403）
    mirror_fallbacks = []
    # 优先选非 PCDN 的模板 URL（查询参数更兼容 UPOS 节点）
    template_sources = [u for u in (preferred + fragile) if _is_swappable_upos_url(u)]
    if template_sources:
        template = template_sources[0]
        parsed = urlparse(template)
        for mirror_host in BILI_UPOS_FALLBACK_HOSTS:
            swapped = urlunparse(parsed._replace(scheme="https", netloc=mirror_host))
            if swapped not in seen:
                seen.add(swapped)
                mirror_fallbacks.append(swapped)

    # 顺序：已有稳定官方节点 -> UPOS 镜像兜底 -> PCDN/海外/不稳定节点
    if preferred:
        return preferred + fragile + mirror_fallbacks
    return mirror_fallbacks + fragile


def _make_bili_client_kwargs(proxy=None, ipv4_only: bool = False) -> dict:
    proxy_str = proxy.strip() if isinstance(proxy, str) else ""
    kwargs = {
        "follow_redirects": True,
        "trust_env": False,
        "timeout": httpx.Timeout(60.0, connect=12.0, read=60.0),
    }
    if proxy_str:
        sig_params = inspect.signature(httpx.AsyncClient.__init__).parameters
        if "proxy" in sig_params:
            kwargs["proxy"] = proxy_str
        else:
            kwargs["proxies"] = proxy_str
    elif ipv4_only:
        kwargs["transport"] = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
    else:
        kwargs["transport"] = httpx.AsyncHTTPTransport(retries=1)
    return kwargs


async def bili_init():
    BILIBILI_HEADER = {
        'User-Agent':
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/100.0.4896.127 '
            'Safari/537.36',
        'referer': 'https://www.bilibili.com',
    }
    # try:
    #     cookies = await data_init()
    # except:cookies = None
    cookies = None
    if cookies is not None:
        BILI_SESSDATA = cookies['cookies']['sessdata']
        bili_jct = cookies['cookies']['bili_jct']
        buvid3 = cookies['cookies']['buvid3']
        DedeUserID = cookies['cookies']['dedeuserid']
        ac_time_value = cookies['cookies']['ac_time_value']
        credential = Credential(sessdata=BILI_SESSDATA, bili_jct=bili_jct, buvid3=buvid3,dedeuserid=DedeUserID)
    else:
        BILI_SESSDATA: Optional[str] = f' '
        credential = Credential(sessdata=BILI_SESSDATA)
    return BILIBILI_HEADER,credential,BILI_SESSDATA

def add_rounded_rectangle(draw, xy, radius, fill):
    """绘制圆角矩形"""
    x0, y0, x1, y1 = xy
    draw.rectangle([x0 + radius, y0, x1 - radius, y1], fill=fill)
    draw.rectangle([x0, y0 + radius, x1, y1 - radius], fill=fill)
    draw.pieslice([x0, y0, x0 + 2 * radius, y0 + 2 * radius], 180, 270, fill=fill)
    draw.pieslice([x1 - 2 * radius, y0, x1, y0 + 2 * radius], 270, 360, fill=fill)
    draw.pieslice([x0, y1 - 2 * radius, x0 + 2 * radius, y1], 90, 180, fill=fill)
    draw.pieslice([x1 - 2 * radius, y1 - 2 * radius, x1, y1], 0, 90, fill=fill)

def draw_video_thumbnail():
    # 打开模板图片

    file_path = 'manshuo_data/'
    template_path=f'{file_path}check.png'
    output_path=f'{file_path}correct-copy.png'
    template = Image.open(template_path).convert("RGBA")
    draw = ImageDraw.Draw(template)

    resize_x=370
    resize_y=260
    resize_x_touxiang=90
    resize_y_touxiang=90

    hot_get_bili = sync(hot.get_hot_videos())
    number=0
    for context_check in hot_get_bili['list']:

        print(number)
        if number == 8:break
        text=context_check[f'title']
        thumbnail_path_url = context_check[f'pic']
        touxiang_path_url = context_check['owner']['face']
        thumbnail_path=f'{file_path}fengmian.png'
        touxiang_path=f'{file_path}touxiang.png'
        response = requests.get(thumbnail_path_url)
        with open(thumbnail_path, 'wb') as file:
            file.write(response.content)
        response = requests.get(touxiang_path_url)
        with open(touxiang_path, 'wb') as file:
            file.write(response.content)

        x_check=number%2
        y_check=number//2
        #print(x_check,y_check)
        paste_x=146+x_check*430
        paste_y=343+y_check*394
        paste_x_touxiang=paste_x
        paste_y_touxiang=paste_y+283

        thumbnail = Image.open(thumbnail_path).resize((resize_x, resize_y), Image.Resampling.LANCZOS)
        mask = Image.new("L", (resize_x, resize_y), 0)
        mask_draw = ImageDraw.Draw(mask)
        add_rounded_rectangle(mask_draw, (0, 0, resize_x, resize_y), radius=20, fill=255)
        template.paste(thumbnail, (paste_x, paste_y), mask)

        thumbnail = Image.open(touxiang_path).resize((resize_x_touxiang, resize_y_touxiang), Image.Resampling.LANCZOS)
        mask = Image.new("L", (resize_x_touxiang, resize_y_touxiang), 0)
        mask_draw = ImageDraw.Draw(mask)
        add_rounded_rectangle(mask_draw, (0, 0, resize_x_touxiang, resize_y_touxiang), radius=45, fill=255)
        template.paste(thumbnail, (paste_x_touxiang, paste_y_touxiang), mask)

        text = [text[i:i + 9] for i in range(0, len(text), 9)]
        text = text[:2]
        text = '\n'.join(text)
        # 添加文案
        font = ImageFont.truetype(f"{file_path}微软雅黑.ttf", 30)  # 替换为实际字体路径
        text_position = (paste_x_touxiang+100, paste_y_touxiang+5)  # 文案位置
        draw.text(text_position, text, font=font, fill="black")
        number += 1
    # 保存输出图片
    template.save(output_path)
    #template.show()

async def download_b_file(url, full_file_name, progress_callback=None, proxy=None, backup_urls=None):
    """
        下载视频文件和音频文件（自动处理 B 站 PCDN/海外节点连接失败、IPv4/IPv6 与代理异常）
    :param url: 主下载地址（字符串或候选 URL 列表）
    :param full_file_name: 本地保存路径
    :param progress_callback: 可选进度回调
    :param proxy: 可选代理地址
    :param backup_urls: 可选备用下载地址列表
    :return: full_file_name
    """
    BILIBILI_HEADER = {
        'User-Agent':
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 '
            'Safari/537.36',
        'Referer': 'https://www.bilibili.com/',
    }
    candidates = build_bili_candidate_urls(url, backup_urls=backup_urls)
    if not candidates:
        raise ValueError("B站视频或音频下载地址为空")

    # 默认严格直连（trust_env=False，不读取系统/环境变量代理），仅在显式传入 proxy 时优先走代理
    explicit_proxy = proxy.strip() if isinstance(proxy, str) and proxy.strip() else None
    if explicit_proxy:
        strategies = [
            ("proxy", {"proxy": explicit_proxy, "ipv4_only": False}),
            ("direct", {"proxy": None, "ipv4_only": False}),
            ("direct_ipv4", {"proxy": None, "ipv4_only": True}),
        ]
    else:
        strategies = [
            ("direct", {"proxy": None, "ipv4_only": False}),
            ("direct_ipv4", {"proxy": None, "ipv4_only": True}),
        ]

    parent_dir = os.path.dirname(full_file_name)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    last_error = None
    saw_direct_connect_error = False
    for strategy_name, strategy_cfg in strategies:
        if strategy_name == "direct_ipv4" and not saw_direct_connect_error:
            continue
        client_kwargs = _make_bili_client_kwargs(**strategy_cfg)
        async with httpx.AsyncClient(**client_kwargs) as client:
            for candidate_url in candidates:
                download_completed = False
                try:
                    async with client.stream("GET", candidate_url, headers=BILIBILI_HEADER) as resp:
                        resp.raise_for_status()
                        current_len = 0
                        total_len = int(resp.headers.get('content-length') or 0)
                        async with aiofiles.open(full_file_name, "wb") as f:
                            async for chunk in resp.aiter_bytes():
                                if chunk:
                                    current_len += len(chunk)
                                    await f.write(chunk)
                        if current_len <= 0:
                            raise IOError(f"B站媒体响应体为空: {urlparse(candidate_url).netloc}")
                        if total_len > 0 and current_len < total_len:
                            raise IOError(f"B站媒体下载不完整 ({current_len}/{total_len})")
                        download_completed = True
                    return full_file_name
                except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                    if strategy_name == "direct":
                        saw_direct_connect_error = True
                    last_error = e
                except Exception as e:
                    last_error = e
                finally:
                    if not download_completed and os.path.isfile(full_file_name):
                        try:
                            os.remove(full_file_name)
                        except OSError:
                            pass

    raise last_error if last_error is not None else RuntimeError("B站媒体下载失败")

def download_and_process_image(image_url, save_path):
    """
    下载网络图片，获取中央正方形区域并保存
    """
    def crop_center_square(image):
        width, height = image.size
        min_edge = min(width, height)
        left = (width - min_edge) // 2
        top = (height - min_edge) // 2
        right = left + min_edge
        bottom = top + min_edge
        return image.crop((left, top, right, bottom))
    response = requests.get(image_url)
    if response.status_code == 200:
        image_data = BytesIO(response.content)
        image = Image.open(image_data)
        square_image = crop_center_square(image)
        square_image.save(save_path)

async def merge_file_to_mp4(v_full_file_name: str, a_full_file_name: str, output_file_name: str, log_output: bool = False):
    """
    合并视频文件和音频文件
    :param v_full_file_name: 视频文件路径
    :param a_full_file_name: 音频文件路径
    :param output_file_name: 输出文件路径
    :param log_output: 是否显示 ffmpeg 输出日志，默认忽略
    :return:
    """
    #print(f'正在合并：{output_file_name}')
    def file_exists_and_nonzero(file_path):
        return os.path.isfile(file_path) and os.path.getsize(file_path) > 0

    video_valid = file_exists_and_nonzero(v_full_file_name)
    audio_valid = file_exists_and_nonzero(a_full_file_name)
    # 构建 ffmpeg 命令
    if video_valid and audio_valid:
        # 视频和音频都存在且有效，合成
        command = [
            'ffmpeg', '-y',
            '-i', v_full_file_name,
            '-i', a_full_file_name,
            '-c', 'copy',
            output_file_name
        ]
    elif video_valid:
        # 只有视频文件存在且有效，只转换视频
        command = [
            'ffmpeg', '-y',
            '-i', v_full_file_name,
            '-c', 'copy',
            output_file_name
        ]
    else:
        raise FileNotFoundError("视频文件不存在或大小为0，无法处理")


    # command = f'ffmpeg -y -i "{v_full_file_name}" -i "{a_full_file_name}" -c copy "{output_file_name}"'
    command = ' '.join(f'"{arg}"' if ' ' in arg else arg for arg in command)
    stdout = None if log_output else subprocess.DEVNULL
    stderr = None if log_output else subprocess.DEVNULL
    try:
        # 调用 ffmpeg -version，捕获输出
        result = subprocess.run(['ffmpeg', '-version'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode == 0:
            pass
        else:
            print("ffmpeg 未安装或无法访问")
            raise FileNotFoundError("ffmpeg 未安装或无法访问")
            return False
    except FileNotFoundError:
        # 命令未找到，说明 ffmpeg 没有安装或不在 PATH 中
        print("ffmpeg 未安装或不在系统 PATH 中")
        traceback.print_exc()
        raise FileNotFoundError("ffmpeg 未安装或不在系统 PATH 中")
        return False
    #print(platform.system())
    if platform.system() == "Windows":
        # Windows 下使用 run_in_executor
        loop = asyncio.get_event_loop()
        return_code = await loop.run_in_executor(
            None,
            lambda: subprocess.call(command, shell=True, stdout=stdout, stderr=stderr)
        )
    else:
        # 其他平台使用 create_subprocess_shell
        process = await asyncio.create_subprocess_shell(
            command,
            shell=True,
            stdout=stdout,
            stderr=stderr
        )
        await process.communicate()
        return_code = process.returncode
    if return_code != 0:
        raise RuntimeError(f"ffmpeg 合并失败，退出码: {return_code}")
    if not file_exists_and_nonzero(output_file_name):
        raise FileNotFoundError(f"ffmpeg 未生成有效视频文件: {output_file_name}")

def extra_bili_info(video_info):
    """
        格式化视频信息
    """
    video_state = video_info['stat']
    video_like, video_coin, video_favorite, video_share, video_view, video_danmaku, video_reply = video_state['like'], \
        video_state['coin'], video_state['favorite'], video_state['share'], video_state['view'], video_state['danmaku'], \
        video_state['reply']

    video_data_map = {
        "点赞": video_like,
        "硬币": video_coin,
        "收藏": video_favorite,
        "分享": video_share,
        "总播放量": video_view,
        "弹幕数量": video_danmaku,
        "评论": video_reply
    }

    video_info_result = ""
    for key, value in video_data_map.items():
        if int(value) > 10000:
            formatted_value = f"{value / 10000:.1f}万"
        else:
            formatted_value = value
        video_info_result += f"{key}: {formatted_value} | "

    return video_info_result

#B站将av号转化为bv号
def av_to_bv(av_link):
    # AV号和BV号转换核心算法
    def av_to_bv_core(av_number):
        table = 'fZodR9XQDSUm21yCkr6zBqFLu4caZJMe5nvg7w8ETpKHYx3WjhAtGNPV'
        tr = [11, 10, 3, 8, 4, 6]
        xor = 177451812
        add = 8728348608

        av_number = int(av_number)  # 转为整数
        av_number = (av_number ^ xor) + add
        bv = list("BV1  4 1 7  ")

        for i in range(6):
            bv[tr[i]] = table[av_number // 58**i % 58]

        return ''.join(bv)

    # 从链接中提取 AV 号
    match = re.search(r'av(\d+)', av_link)
    if match:
        av_number = match.group(1)  # 提取数字部分
        return av_to_bv_core(av_number)
    else:
        raise ValueError("输入链接中不包含有效的 AV 号")

async def fetch_latest_dynamic_id_api(uid):
    BILIBILI_HEADER, credential, BILI_SESSDATA = await bili_init()
    time.sleep(1)
    if BILI_SESSDATA == ' ':
        raise ValueError(" credential失效，请先登录或重新配置")
    try:
        dynamic_list = await dynamic.get_dynamic_page_info(credential,host_mid=int(uid))
    except Exception as e:
        #print(e)
        raise ValueError(" bilibili_api动态抓取失效")
    dy_id_1=(await dynamic_list[0].get_info())['item']['id_str']
    dy_id_2=(await dynamic_list[1].get_info())['item']['id_str']
    return dy_id_1,dy_id_2


async def download_b(video_url, audio_url, video_id, filepath=None, proxy=None, video_backup_urls=None, audio_backup_urls=None):
    if video_id is None or not video_id:
        video_id = 'default'
    if not build_bili_candidate_urls(video_url, backup_urls=video_backup_urls):
        raise ValueError("B站视频下载地址为空")
    if filepath is None:
        raise ValueError("视频保存路径不能为空")
    os.makedirs(filepath, exist_ok=True)
    path = filepath + str(video_id)
    #print('start video downloading')
    download_tasks = [
        download_b_file(video_url, f"{path}-video.m4s", proxy=proxy, backup_urls=video_backup_urls)
    ]
    if build_bili_candidate_urls(audio_url, backup_urls=audio_backup_urls):
        download_tasks.append(
            download_b_file(audio_url, f"{path}-audio.m4s", proxy=proxy, backup_urls=audio_backup_urls)
        )
    await asyncio.gather(*download_tasks)
    await merge_file_to_mp4(f"{path}-video.m4s", f"{path}-audio.m4s", f"{path}-res.mp4")
    return f"{path}-res.mp4"


async def download_img(url: str, path: str = '', proxy: str = None, session=None, headers=None,len=None) -> str:
    """
    异步下载（aiohttp）网络图片，并支持通过代理下载。
    如果未指定path，则图片将保存在当前工作目录并以图片的文件名命名。
    如果提供了代理地址，则会通过该代理下载图片。

    :param url: 要下载的图片的URL。
    :param path: 图片保存的路径。如果为空，则保存在当前目录。
    :param proxy: 可选，下载图片时使用的代理服务器的URL。
    :return: 保存图片的路径。
    """
    def crop_center_square(image):
        width, height = image.size
        min_edge = min(width, height)
        left = (width - min_edge) // 2
        top = (height - min_edge) // 2
        right = left + min_edge
        bottom = top + min_edge
        return image.crop((left, top, right, bottom))
    file_name=re.sub(r'[:]', '_', url.split('/').pop().split('?')[0])
    path=f'{path}{file_name}'
    if 'gif' in path:
        path=path.replace("gif", "jpg")
    #if not ('jpg' in path or 'png' in path or 'webp' in path or 'jpeg' in path):
    if not path.lower().endswith((".jpg", ".jpeg", ".png")):
        path = f'{path}.jpg'
    if 'jpeg' in path:
        path=path.replace("jpeg", "jpg")
    # print(f'url:{url}\nfilename:{file_name}\npath:{path}')
    if len is None:
        len=1
    # 单个文件下载
    if int(len) == 1 :
        async with httpx.AsyncClient(proxies=proxy, headers=headers) as client:
            response = await client.get(url)
            if response.status_code  == 200:
                with open(path, 'wb') as f:
                    f.write(response.content)
                return path
    # 多个文件
    else:
        async with httpx.AsyncClient(proxies=proxy, headers=headers) as client:
            response = await client.get(url)
            if response.status_code  == 200:
                square_image = crop_center_square(Image.open(BytesIO(response.content)))
                if square_image.mode != "RGB":
                    square_image = square_image.convert("RGB")
                square_image.save(path)
                return path


async def info_search_bili(dy_info,is_opus=None,filepath=None,type=None,card_url_list=None):
    #print(f'is_opus:{is_opus}')
    #print(json.dumps(dy_info, indent=4))
    try:
        json_dy = {'status': False,'pendant_path':False,'card_path':False,'card_number':False,'card_color':False,'card_is_fan':False}
        try:
            dy_info_check=dy_info['item']['modules']['module_author']
        except:
            for check in dy_info['item']['modules']:
                if 'module_author' in check:
                    dy_info_check = check['module_author']
        if 'pendant' in dy_info_check:
            pendant_url=dy_info_check['pendant']['image']
            if pendant_url != '':
                pendant_path=await asyncio.gather(*[asyncio.create_task(download_img(pendant_url, f'{filepath}'))])
                json_dy['pendant_path']=pendant_path[0]

        if 'decorate' in dy_info_check:
            card_check = dy_info_check['decorate']
            json_dy['card_number'] = card_check['fan']['num_str']
            card_url = card_check['card_url']
            card_path = await asyncio.gather(*[asyncio.create_task(download_img(card_url, f'{filepath}'))])
            json_dy['card_color'] = card_check['fan']['color']
            json_dy['card_is_fan'] = card_check['fan']['is_fan']
            json_dy['card_path'] = card_path[0]
        elif 'decorate_card' in dy_info_check:
            card_check = dy_info_check['decorate_card']
            json_dy['card_number'] = card_check['fan']['num_desc']
            card_url = card_check['card_url']
            card_path = await asyncio.gather(*[asyncio.create_task(download_img(card_url, f'{filepath}'))])
            json_dy['card_color'] = card_check['fan']['color']
            json_dy['card_is_fan'] = card_check['fan']['is_fan']
            json_dy['card_path'] = card_path[0]

        if not json_dy['card_path']:
            json_dy['card_path'] = (await asyncio.gather(*[asyncio.create_task(download_img(card_url_list[random.randint(0, len(card_url_list) - 1)], f'{filepath}'))]))[0]


        return json_dy
    except Exception as e:
        #traceback.print_exc()
        return None

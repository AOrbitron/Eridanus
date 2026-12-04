import asyncio
import calendar
import os
import random
import time
import gc
import traceback
from io import BytesIO

from framework_common.database_util.ManShuoDrawCompatibleDataBase import AsyncSQLiteDatabase
from framework_common.manshuo_draw.manshuo_draw import manshuo_draw

from datetime import datetime
from framework_common.manshuo_draw import *
import aiosqlite
import requests
from PIL import Image, ImageDraw, ImageFont
from framework_common.framework_util.yamlLoader import YAMLManager
import httpx
import asyncio

db=asyncio.run(AsyncSQLiteDatabase.get_instance())


# 添加或更新用户数据
async def add_or_update_user(category_name, group_name, username, times):
    global db
    await db.write_user("WifeYouWant", {category_name: {group_name: {username: times}}})


# 添加或更新整组用户数据
async def add_or_update_user_collect(queue_check_make):
    for user_info in queue_check_make:
        category_name, group_name, username, times = user_info[2], user_info[1], user_info[0], user_info[3]
        await add_or_update_user(category_name, group_name, username, times)

    # 批量操作后强制垃圾回收
    gc.collect()


# 查询某个小组的用户数据，按照次数排序
async def query_group_users(category_name, group_name):
    global db
    content =await db.read_user("WifeYouWant")
    if content and f'{category_name}' in content and f'{group_name}' in content[f'{category_name}']:
        content_dict = content[f'{category_name}'][f'{group_name}']
        sorted_data = sorted(content_dict.items(), key=lambda item: item[1], reverse=True)
    else:
        sorted_data = [(1, 1)]

    # 清理临时变量
    del content
    if 'content_dict' in locals():
        del content_dict

    return sorted_data


# 查询某个小组下特定用户的数据
async def query_user_data(category_name, group_name, username):
    global db
    content =await db.read_user("WifeYouWant")
    if content and f'{category_name}' in content and f'{group_name}' in content[f'{category_name}'] and f'{username}' in \
            content[f'{category_name}'][f'{group_name}']:
        user_data = content[f'{category_name}'][f'{group_name}'][f'{username}']
        # 清理临时变量
        del content
        return user_data
    else:
        # 清理临时变量
        if 'content' in locals():
            del content
        return None


# 删除类别及其关联数据
async def delete_category(category_name):
    global db
    await db.delete_user_field("WifeYouWant", f'{category_name}')


# 删除组别及其关联用户
async def delete_group(category_name, group_name):
    global db
    await db.delete_user_field("WifeYouWant", "category_name.group_name")


async def manage_group_status(user_id, group_id, type, status=None):  # 顺序为：个人，组别和状态
    if status is None:
        context = await query_user_data(f'{type}', f'{group_id}', f"{user_id}")
        return context if context is not None else 0  # 直接返回0，不写入数据库
    else:
        await add_or_update_user(f'{type}', f'{group_id}', f"{user_id}", status)
        return status


async def manage_group_add(from_id, target_id, target_group):
    types = ['wife_from_Year', 'wife_target_Year', 'wife_from_month', 'wife_target_month',
             'wife_from_week', 'wife_target_week', 'wife_from_day', 'wife_target_day']

    tasks = []
    for i in range(0, len(types), 2):
        tasks.append(manage_group_status(from_id, target_group, types[i]))
        tasks.append(manage_group_status(target_id, target_group, types[i + 1]))

    results = await asyncio.gather(*tasks)

    update_tasks = []
    for i, result in enumerate(results):
        user_id = from_id if i % 2 == 0 else target_id
        type_name = types[i]
        update_tasks.append(manage_group_status(user_id, target_group, type_name, result + 1))

    await asyncio.gather(*update_tasks)


async def manage_group_check(target_group, type):
    times_from = await query_group_users(f'wife_from_{type}', target_group)
    times_target = await query_group_users(f'wife_target_{type}', target_group)
    return times_from, times_target


async def PIL_lu_maker(today, target_id, target_name, type='lu', contents=None):
    # print('进入图片制作')
    year, month, day = today.year, today.month, today.day
    current_year_month = f'{year}_{month}'

    try:
        lu_list = await query_group_users(target_id, current_year_month)
        lu_content = {}

        for lu in lu_list:
            if lu[1] == 1:
                times = await manage_group_status('lu', f'{year}_{month}_{lu[0]}', target_id)
                lu_content[f'{int(lu[0]) - 1}'] = {'type': 'lu', 'times': times}
            elif lu[1] == 2:
                lu_content[f'{int(lu[0]) - 1}'] = {'type': 'nolu', 'times': 1}

        if type == 'lu':
            length_today = await manage_group_status('lu_length', f'{year}_{month}_{day}', target_id)
            length_total = await manage_group_status('lu_length_total', f'basic_info', target_id)
            times_total = await manage_group_status('lu_times_total', f'basic_info', target_id)
            today_times = lu_content.get(f'{day - 1}', {}).get('times', 0)
            content = f"[title]{target_name} 的{today.strftime('%Y年%m月')}的开🦌计划[/title]\n今天🦌了{today_times}次，牛牛可开心了.今天牛牛一共变长了{length_today}cm\n您一共🦌了{times_total}次，现在牛牛一共{length_total}cm!!!"
        elif type == 'supple_lu':
            length_today = await manage_group_status('lu_length', f'{year}_{month}_{day}', target_id)
            length_total = await manage_group_status('lu_length_total', f'basic_info', target_id)
            times_total = await manage_group_status('lu_times_total', f'basic_info', target_id)
            content = f"[title]{target_name} 的{today.strftime('%Y年%m月')}的开🦌计划[/title]\n您补🦌了！！！！！，今天牛牛一共变长了{length_today}cm\n您一共🦌了{times_total}次，现在牛牛一共{length_total}cm!!!"
        elif type == 'nolu':
            content = f"[title]{target_name} 的{today.strftime('%Y年%m月')}的开🦌计划[/title]\n您今天戒鹿了，非常棒！"

        formatted_time = datetime.now().strftime("%Y年%m月%d日 %H:%M")
        draw_content = [{'type': 'backdrop', 'subtype': 'one_color'},
                        {'type': 'basic_set', 'img_height': 1100,'backdrop_mode':'one_color','is_stroke_layer':True,'is_shadow_layer':False,'is_rounded_corners_layer':True},
            str(content),
            {'type': 'games', 'subtype': 'LuRecordMake', 'content_list': lu_content},
        ]


        img_path = await manshuo_draw(draw_content)

        # 清理临时变量
        del lu_list, lu_content, draw_content
        if 'content' in locals():
            del content

        return img_path

    except Exception as e:
        print(f"PIL_lu_maker error: {e}")
        # 确保在异常情况下也能清理内存
        #traceback.print_exc()
        gc.collect()
        raise
    finally:
        # 图片生成后强制垃圾回收
        gc.collect()



async def daily_task():
    try:
        today = datetime.today()
        weekday = today.weekday()
        month = datetime.now().month
        day = datetime.now().day

        await delete_category('wife_from_day')
        await delete_category('wife_target_day')

        if int(weekday) == 0:
            await delete_category('wife_from_week')
            await delete_category('wife_target_week')

        if int(day) == 1:
            await delete_category('wife_from_month')
            await delete_category('wife_target_month')

        print(f"每日今日老婆已重置")

    except Exception as e:
        print(f"daily_task error: {e}")
    finally:
        # 清理任务后强制垃圾回收
        gc.collect()


# 包装一个同步任务来调用异步任务
def run_async_task():
    try:
        asyncio.run(daily_task())
    finally:
        gc.collect()


_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _is_valid_image_bytes(content: bytes, content_type: str = "") -> bool:
    if not content or len(content) < 1024:
        return False
    is_image_header = (
        'image' in content_type
        or content.startswith(b'\xff\xd8')  # JPEG
        or content.startswith(b'\x89PNG')  # PNG
        or (content.startswith(b'RIFF') and content[8:12] == b'WEBP')  # WEBP
        or content.startswith((b'GIF87a', b'GIF89a'))  # GIF
    )
    if not is_image_header:
        return False
    try:
        with Image.open(BytesIO(content)) as img:
            img.verify()
        return True
    except Exception:
        return False


def save_image_response(response, save_path: str) -> str:
    """将图片响应安全解码并保存为标准 JPEG，兼容 WEBP/PNG/RGBA 等格式。"""
    if response is None or not getattr(response, "content", None):
        raise ValueError("Empty image response")
    parent = os.path.dirname(save_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with Image.open(BytesIO(response.content)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            background.save(save_path, format="JPEG", quality=92)
            rgba.close()
            background.close()
        else:
            rgb = img.convert("RGB") if img.mode != "RGB" else img
            rgb.save(save_path, format="JPEG", quality=92)
            if rgb is not img:
                rgb.close()
    return save_path


async def today_check_api(
    today_wife_api,
    header=None,
    num_check=None,
    priority_mode: bool = True,
    priority_top_n: int = 1,
):
    headers = {'User-Agent': _DEFAULT_USER_AGENT}
    if header and isinstance(header, str) and header.strip():
        headers['Referer'] = header.strip()

    if isinstance(today_wife_api, str):
        api_candidates = [today_wife_api]
    else:
        api_candidates = [u for u in (today_wife_api or []) if isinstance(u, str) and u.strip()]

    if not api_candidates:
        return None

    if not priority_mode:
        random.shuffle(api_candidates)
    else:
        top_n = max(1, int(priority_top_n or 1))
        if top_n > 1 and len(api_candidates) > 1:
            primary = api_candidates[:top_n]
            fallback = api_candidates[top_n:]
            random.shuffle(primary)
            api_candidates = primary + fallback

    timeout = httpx.Timeout(12.0, connect=5.0)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            for api_url in api_candidates:
                try:
                    response = await client.get(api_url, headers=headers)
                    content_type = response.headers.get('Content-Type', '').lower()
                    if response.status_code == 200 and _is_valid_image_bytes(response.content, content_type):
                        return response
                    print(f"Invalid image response from {api_url}: status={response.status_code}, content-type={content_type}, len={len(response.content)}")
                except Exception as e:
                    print(f"Request error for {api_url}: {e}")
        return None
    finally:
        gc.collect()


if __name__ == '__main__':
    target_id = 1270858640
    current_date = datetime.today()
    start_time = time.perf_counter()
    asyncio.run(PIL_lu_maker(current_date, target_id, 'manshuo'))
    end_time = time.perf_counter()

    elapsed_time = end_time - start_time  # 秒数（浮点数）

    # 转换为小时、分钟、秒
    hours = int(elapsed_time // 3600)
    minutes = int((elapsed_time % 3600) // 60)
    seconds = elapsed_time % 60

    print(f"{hours}时 {minutes}分 {seconds:.2f}秒")
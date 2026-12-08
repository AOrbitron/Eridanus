# -*- coding: utf-8 -*-
import traceback
import aiofiles
import httpx
import os
import asyncio
import numpy as np
import uuid
import io

from developTools.event.events import GroupMessageEvent
from developTools.message.message_components import Image, Text, Mface
from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.install_and_import import install_and_import
from framework_common.utils.utils import get_img

cv2 = install_and_import("opencv-python", "cv2")


async def download_img_from_url(url: str) -> str:
    cache_dir = "data/pictures/cache"
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{uuid.uuid4().hex[:8]}.png")
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(url)
        async with aiofiles.open(path, "wb") as f:
            await f.write(r.content)
    return path


# --- 核心 3x3 稳健网格切分逻辑 ---
def split_grid_3x3(image_bytes: bytes, output_folder: str) -> list:
    """
    稳健 3x3 网格切分逻辑：
    1. 优先识别 RGBA 透明通道（alpha > 20 视为前景），切分后完整保留透明底 PNG；
    2. 非透明图自动探测边界底色（纯白/纯黑/渐变底），避免暗底或灰底误判导致切坏相邻贴纸。
    """
    nparr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_UNCHANGED)
    if img is None:
        return []

    has_alpha = img.ndim == 3 and img.shape[2] == 4
    if has_alpha:
        alpha = img[:, :, 3]
        bg_transparent_ratio = float(np.mean(alpha < 20))
        if bg_transparent_ratio > 0.05:
            binary = np.where(alpha > 20, 255, 0).astype(np.uint8)
        else:
            has_alpha = False

    if not has_alpha:
        bgr = img[:, :, :3] if (img.ndim == 3 and img.shape[2] >= 3) else cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        border_vals = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
        bg_med = float(np.median(border_vals))
        if bg_med >= 220:
            _, binary = cv2.threshold(gray, 248, 255, cv2.THRESH_BINARY_INV)
        elif bg_med <= 45:
            _, binary = cv2.threshold(gray, 25, 255, cv2.THRESH_BINARY)
        else:
            # 渐变/灰底兜底：计算相对局部平滑背景的差异
            bg_blur = cv2.GaussianBlur(gray, (51, 51), 0)
            diff = cv2.absdiff(gray, bg_blur)
            _, binary = cv2.threshold(diff, 14, 255, cv2.THRESH_BINARY)
        img = bgr

    row_sum = np.sum(binary > 0, axis=1)

    def get_split_points(projection, count=3):
        points = [0]
        step = len(projection) // count
        for i in range(1, count):
            search_start = max(0, i * step - step // 3)
            search_end = min(len(projection), i * step + step // 3)
            window = projection[search_start:search_end]
            valley = search_start + int(np.argmin(window))
            points.append(valley)
        points.append(len(projection))
        return points

    row_points = get_split_points(row_sum, 3)

    saved_paths = []
    batch_id = uuid.uuid4().hex[:6]
    idx = 1
    os.makedirs(output_folder, exist_ok=True)

    for i in range(3):
        r_s, r_e = row_points[i], row_points[i + 1]
        row_img = img[r_s:r_e, :]
        row_bin = binary[r_s:r_e, :]

        col_sum = np.sum(row_bin > 0, axis=0)
        col_points = get_split_points(col_sum, 3)

        for j in range(3):
            c_s, c_e = col_points[j], col_points[j + 1]

            sub_bin = row_bin[:, c_s:c_e]
            coords = cv2.findNonZero(sub_bin)

            pad = 10
            if coords is not None:
                x, y, sw, sh = cv2.boundingRect(coords)
                y1 = max(r_s, r_s + y - pad)
                y2 = min(r_e, r_s + y + sh + pad)
                x1 = max(c_s, c_s + x - pad)
                x2 = min(c_e, c_s + x + sw + pad)
                roi = img[y1:y2, x1:x2]
            else:
                roi = row_img[:, c_s:c_e]

            path = os.path.join(output_folder, f"sticker_{batch_id}_{idx}.png")
            is_success, buffer = cv2.imencode(".png", roi)
            if is_success:
                with open(path, "wb") as f_out:
                    f_out.write(buffer)
                saved_paths.append(path)
            idx += 1

    return saved_paths


# 别名兼容
split_stickers = split_grid_3x3


DEFAULT_GIF_EXPRESSIONS = [
    "狂喜欢呼：`> <` 闭眼张大嘴欢呼，双臂上下挥舞跳动，周围飘出红心与红色手写 `Suki!!` 闪光特效",
    "委屈大哭：泪眼汪汪撇嘴委屈，大颗晶莹眼泪从眼角滚落、身子微微抽泣晃动",
    "元气比耶：开心眨眼或张嘴大笑，双手比耶/比心轻轻晃动，头顶呆毛欢快摇摆，旁带闪光音符",
    "晕头转向：两眼变成 `@ @` 螺旋蚊香眼，小脑袋左右晃动，头顶一圈小星星旋转",
    "黑化阴沉：额头压下大块紫黑阴影，面无表情慢动作掏出亮晶晶小刀，旁边气泡 `...` 微微颤动",
    "呆萌吃瓜：双手捧着一大块红西瓜，`w` 嘴圆眼开心左右晃着啃西瓜",
    "羞耻喷蒸汽：脸颊爆红，双手捂脸或抱拳跺脚，头顶左右噗噗喷出漫画白气",
    "死鱼眼无语：半睁冷漠死鱼眼放空，头顶呆毛无精打采垂下，旁带蓝色省略号气泡",
    "暗中观察：从左侧竖直门框边缘探出半个脑袋和一只小手偷偷张望眨眼",
]


def build_gif_sticker_prompt(has_style_ref: bool, user_prompt: str = "", expression_hint: str = "") -> str:
    """构建单张循环动态 GIF Q版贴纸表情包提示词（沿用去鱼鳞纹平涂规范）"""
    if has_style_ref:
        style_ref_clause = (
            "【严格分图参考规则】：\n"
            "- 图1是目标角色设定图：角色外貌、发型、发色、渐变、呆毛、发饰、瞳色与服装特征遵循图1（绝对不要把图2的猫耳、黑发夹或深色衣服套给图1角色！），同时请将图1服饰上的繁复绒毛质感、细碎褶皱与素描排线**大幅简化为干净平滑的纯色块**。\n"
            "- 图2仅作为画风与漫画表现力参考：请学习图2那种**清秀灵动、漫画感极强、极其干净平滑的日系 Q 版表情包画风**。\n\n"
        )
    else:
        style_ref_clause = (
            "将图1中的角色绘制为**单张居中、无缝循环的动态 GIF 日系 Q 版贴纸表情包**（外貌特征严格遵循图1，服饰细节大幅简化为干净平涂）：\n"
        )

    action_desc = expression_hint.strip() or (user_prompt.strip() if user_prompt and user_prompt.strip() else DEFAULT_GIF_EXPRESSIONS[0])
    extra_clause = f"\n附加要求：{user_prompt.strip()}" if (user_prompt and user_prompt.strip() and expression_hint) else ""

    return (
        f"{style_ref_clause}"
        "【动态 GIF 核心要求（极端重要）】：\n"
        "1. **单张居中循环动图**：只绘制**1 个**居中的 Q 版角色贴纸（**绝对不要**画 3×3 多格或分格拼接！），输出流畅自然的短循环动画 GIF，动作幅度鲜明可爱、首尾衔接顺滑。\n"
        "2. **体型与脸型**：采用**纤细灵动的日系 Q 版比例**——保留清秀小巧的瓜子/鹅蛋下巴与瘦削脸颊，**严禁把脸画得圆鼓鼓或把身材画得臃肿肥胖**！\n"
        "3. **线条与上色（极端重要·去鱼鳞纹）**：采用**清晰有力、极度光滑均匀的深紫灰/深蓝黑动漫描线**，搭配**极其平滑纯净的矢量平涂赛璐璐色块**（ultra-smooth flat cel-shading，颜色过渡干净利落）。**严禁保留图1的素描/毛绒笔触，严禁任何鱼鳞纹、噪点、颗粒、网点、水彩晕染或高光杂色**！\n"
        f"4. **表情与动态动作**：{action_desc}。{extra_clause}\n"
        "5. **纯白底与贴纸白边**：整张画布背景必须是**100% 均匀纯白色（#FFFFFF，无任何灰黑渐变或阴影！）**，角色贴纸外围带有粗细均匀的白色剪纸轮廓与极细浅灰外框，四周留出适当纯白边距。"
    )


def build_sticker_prompt(has_style_ref: bool, user_prompt: str = "") -> str:
    """构建对齐 sticker_style_ref_16 灵动瘦脸漫画风的极净平涂 3x3 贴纸表情包提示词"""
    user_extra = f"\n附加需求与偏好：{user_prompt.strip()}" if user_prompt and user_prompt.strip() else ""
    if has_style_ref:
        style_ref_clause = (
            "【严格分图参考规则】：\n"
            "- 图1是目标角色设定图：角色外貌、发型、发色、渐变、呆毛、发饰、瞳色与服装特征遵循图1（绝对不要把图2的猫耳、黑发夹或深色衣服套给图1角色！），同时请将图1服饰上的繁复绒毛质感、细碎褶皱与素描排线**大幅简化为干净平滑的纯色块**。\n"
            "- 图2仅作为画风与漫画表现力参考：请学习图2那种**清秀灵动、漫画感极强、极其干净平滑的日系 Q 版表情包画风**。\n\n"
            "【必须精准复刻的视觉特征】：\n"
        )
    else:
        style_ref_clause = (
            "将图1中的角色绘制为 3×3 矩阵排列的 9 张“漫画夸张表现力极强”的日系 Q 版贴纸表情包（外貌特征严格遵循图1，服饰细节大幅简化为干净平涂）：\n"
        )
    return (
        f"{style_ref_clause}"
        "1. 体型与脸型（极端重要）：采用**纤细灵动的日系 Q 版比例**——保留清秀小巧的瓜子/鹅蛋下巴与瘦削脸颊，**严禁把脸画得圆鼓鼓或把身材画得臃肿肥胖**！四肢与肩颈纤细灵活，富有动感。\n"
        "2. 线条与上色（极端重要·去鱼鳞纹）：采用**清晰有力、极度光滑均匀的深紫灰/深蓝黑动漫描线**，搭配**极其平滑纯净的矢量平涂赛璐璐色块**（ultra-smooth flat cel-shading，颜色过渡干净利落）。**严禁保留图1的素描/毛绒笔触，严禁任何鱼鳞纹、噪点、颗粒、网点、水彩晕染或高光杂色**！\n"
        "3. 漫画式夸张颜艺与小道具（核心灵魂）：不要画千篇一律的乖巧微笑！9 格分别为：\n"
        "   - (1) 黑化阴沉：额头压下大块紫黑阴影，面无表情掏出亮晶晶小刀（气泡 `...`）\n"
        "   - (2) 哭成水滩：委屈到整个人瘫扁融化在一滩浅蓝眼泪水洼里\n"
        "   - (3) 狂喜欢呼：`> <` 闭眼张大嘴高举双臂欢呼，飘红心与红色手写 `Suki!!`\n"
        "   - (4) 呆萌吃瓜：双手捧着一大块红西瓜，`w` 嘴圆眼专心啃\n"
        "   - (5) 羞耻/气急喷蒸汽：脸颊爆红，双手捂脸或抱拳，头顶左右喷出漫画白气\n"
        "   - (6) 晕头转向：两眼变成 `@ @` 螺旋蚊香眼，头发乱翘冒小星星\n"
        "   - (7) 死鱼眼无语：半睁冷漠死鱼眼放空，旁带蓝色省略号气泡\n"
        "   - (8) 元气大笑：开心眨眼或张嘴大笑，双手比耶/比心，旁带音符或闪光\n"
        "   - (9) 墙角暗中观察：从左侧竖直门框边缘探出半个脑袋和一只小手偷偷张望\n"
        "4. 纯白底与贴纸白边：整张画布背景必须是**100% 均匀纯白色（#FFFFFF，无任何灰黑渐变或阴影！）**，3×3 整齐排列 9 个贴纸，每个贴纸外围带有粗细均匀的白色剪纸轮廓与极细浅灰外框，贴纸之间保留宽阔干净的纯白间隔。"
        f"{user_extra}"
    )


# --- 插件主类 ---
def main(bot: ExtendBot, config: YAMLManager):
    # 存储格式: {user_id: {"image": [path1], "text": [prompt1]}}
    sticker_user_dict = {}

    CACHE_DIR = "data/pictures/cache"
    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)

    @bot.on(GroupMessageEvent)
    async def handle_sticker_maker(event: GroupMessageEvent):
        nonlocal sticker_user_dict
        uid = event.user_id

        # 1. 进入制作模式
        if event.pure_text in ["/制作表情包", "/表情包制作"]:
            sticker_user_dict[uid] = {"image": [], "text": []}
            await bot.send(
                event,
                "🎨 已进入表情包制作模式\n"
                "请发送：\n"
                "1. 参考角色图片（1张）\n"
                "2. 描述文字（可选，如：生气的、可爱的）\n"
                "全部发送后，发送 /end 开始制作"
            )
            return

        # 2. 提交并处理
        elif event.pure_text == "/end" and uid in sticker_user_dict:
            data_store = sticker_user_dict[uid]

            if not data_store["image"]:
                await bot.send(event, "❌ 你还没有发送参考图片呢。")
                return

            await bot.send(
                event,
                "🚀 正在为您制作萌系动态 GIF 表情包，请稍候..."
                if config.ai_generated_art.config.get("gptimage2", {}).get("sticker_gif_mode", False)
                else "🚀 正在为您生成 3x3（共9张）萌系表情包矩阵并切分，请稍候...",
            )

            # 配置获取
            api_config = config.ai_generated_art.config.get("gptimage2", {})
            base_url = api_config.get("base_url", "http://api.apollodorus.xyz/v1")
            apikey = api_config.get("apikey", "")
            model = api_config.get("model", "gpt-image-2.5-flare")
            resolution = api_config.get("sticker_resolution") or "1K"
            style_ref_path = api_config.get("sticker_style_ref") or "data/system/sticker_style_ref_16.png"
            max_retry = api_config.get("max_retry", 5)
            gif_mode = bool(api_config.get("sticker_gif_mode", False))
            gif_count = max(1, min(9, int(api_config.get("sticker_gif_count", 4) or 4)))

            # 兼容不同相对路径解析风格参考图（优先使用 sticker_style_ref_16.png 作为软萌团子风参考）
            if not style_ref_path or not os.path.exists(style_ref_path):
                candidates = [
                    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), style_ref_path) if style_ref_path else "",
                    os.path.join("data", "system", "sticker_style_ref_16.png"),
                    os.path.join(os.path.dirname(__file__), "assets", "test_result_1.png"),
                    os.path.join("data", "system", os.path.basename(style_ref_path)) if style_ref_path else "",
                    os.path.join(os.path.dirname(__file__), "assets", "sticker_style_ref.png"),
                ]
                for c in candidates:
                    if c and os.path.exists(c):
                        style_ref_path = c
                        break

            # 构造 Prompt（对齐 test_result_1.png 干净平涂半身大头贴纸风格，消除鱼鳞纹）
            user_prompt = " ".join(data_store["text"]).strip() if data_store["text"] else ""

            # 准备图片
            img_path = data_store["image"][0]
            try:
                src_images = [img_path]
                has_style_ref = False
                if style_ref_path and os.path.exists(style_ref_path):
                    src_images.append(style_ref_path)
                    has_style_ref = True

                # 提交后清理当前用户状态
                saved_images = list(sticker_user_dict[uid]["image"])
                sticker_user_dict.pop(uid, None)

                from run.ai_generated_art.service.gptimage2_client import gptimage2_edit
                if gif_mode:
                    if user_prompt:
                        prompts_to_run = [build_gif_sticker_prompt(has_style_ref=has_style_ref, user_prompt=user_prompt)]
                    else:
                        prompts_to_run = [
                            build_gif_sticker_prompt(has_style_ref=has_style_ref, expression_hint=expr)
                            for expr in DEFAULT_GIF_EXPRESSIONS[:gif_count]
                        ]
                    gif_tasks = [
                        gptimage2_edit(
                            src_images,
                            p_txt,
                            config,
                            aspect_ratio="1:1",
                            resolution="1K",
                            max_retries=max_retry,
                            output_format="gif",
                        )
                        for p_txt in prompts_to_run
                    ]
                    results = await asyncio.gather(*gif_tasks, return_exceptions=True)
                    sticker_paths = [r for r in results if isinstance(r, str) and os.path.exists(r)]
                    if not sticker_paths:
                        first_err = next((r for r in results if isinstance(r, Exception)), RuntimeError("GIF 表情包生成失败"))
                        raise first_err
                    msg_list = [Text(f"✅ 成功制作 {len(sticker_paths)} 张动态 GIF 表情包：")]
                    for p in sticker_paths:
                        msg_list.append(Image(file=f"file:///{os.path.abspath(p)}"))
                    await bot.send(event, msg_list)
                else:
                    final_prompt = build_sticker_prompt(has_style_ref=has_style_ref, user_prompt=user_prompt)
                    grid_img_path = await gptimage2_edit(
                        src_images,
                        final_prompt,
                        config,
                        aspect_ratio="1:1",
                        resolution=resolution,
                        max_retries=max_retry,
                    )
                    async with aiofiles.open(grid_img_path, "rb") as f_grid:
                        grid_img_bytes = await f_grid.read()

                    # 在线程池中执行 OpenCV 切分，避免阻塞事件循环
                    loop = asyncio.get_event_loop()
                    sticker_paths = await loop.run_in_executor(
                        None, split_grid_3x3, grid_img_bytes, CACHE_DIR
                    )

                    if not sticker_paths:
                        await bot.send(event, "❌ 切分失败，未能识别到表情区域。")
                    else:
                        msg_list = [Text(f"✅ 成功制作 {len(sticker_paths)} 张表情包：")]
                        for p in sticker_paths:
                            msg_list.append(Image(file=f"file:///{os.path.abspath(p)}"))
                        await bot.send(event, msg_list)

            except Exception as e:
                bot.logger.error(traceback.format_exc())
                await bot.send(event, f"❌ 发生错误: {str(e)}")
            finally:
                if uid in sticker_user_dict:
                    for p in sticker_user_dict[uid]["image"]:
                        if os.path.exists(p):
                            try: os.remove(p)
                            except: pass
                    sticker_user_dict.pop(uid, None)
                if "saved_images" in locals():
                    for p in saved_images:
                        if os.path.exists(p):
                            try: os.remove(p)
                            except: pass
            return

        # 3. 收集模式
        elif uid in sticker_user_dict:
            found = False
            for mes in event.message_chain:
                if isinstance(mes, Text):
                    t = mes.text.strip()
                    if t:
                        sticker_user_dict[uid]["text"].append(t)
                        found = True

                elif isinstance(mes, Image) or isinstance(mes, Mface):
                    url = mes.url if hasattr(mes, "url") and mes.url else mes.file
                    if url:
                        path = await download_img_from_url(url)
                        sticker_user_dict[uid]["image"].append(path)
                        found = True
                elif get_img(event, bot):
                    path = await download_img_from_url(get_img(event, bot))
                    sticker_user_dict[uid]["image"].append(path)
                    found = True

            if found:
                await bot.send(event, "已添加", True)

# -*- coding: utf-8 -*-
"""单文件内置依赖工具：用项目已有的 Pillow/numpy 实现官方 pil-utils / meme-generator 的 API。

目标：不 pip 安装任何包、不依赖外部 meme-generator 服务。在本文件内按**类型**实现
``pil_utils.BuildImage`` / ``pil_utils.Text2Image`` / ``meme_generator.*`` 这套接口，
并注入 sys.modules，让 data/pictures/giftoolbox/memes 里的原生 meme 定义可直接 import 与执行。
接口按官方 pil-utils 0.2.x（skia 版）逐项对齐，不针对单个表情做特判：对照过官方源码的
全部公开方法，缺失的补上、参数名改成与官方一致，所以之后新加的表情只要用的是官方 API 就能跑。

对齐的内容
- BuildImage：open / new / resize / resize_canvas / resize_width / resize_height / rotate / square /
  circle / circle_corner / crop / convert / paste / alpha_composite / filter / transpose / perspective /
  gradient_color / motion_blur / distort / color_mask / draw_point / draw_line / draw_rectangle /
  draw_rounded_rectangle / draw_polygon / draw_arc / draw_ellipse / draw_text / draw_bbcode_text /
  save / save_jpg / save_png，以及 width / height / size / mode / draw。
- Text2Image：from_text / from_bbcode_text（支持 align、color、stroke、font、size、b、i、u、del）/
  wrap / longest_line / height / to_image / draw_on_image；行高按字体度量计算，折行时 CJK 逐字可断、
  拉丁单词不拆；首选字体缺字时逐字回退到后备字体；加粗 / 斜体优先用同族字重，没有就合成。
- draw_text：xy 为两个数时按 font_size 固定字号画在该点；为四个数时从 max_fontsize（默认 30）
  逐号递减到 min_fontsize（默认 12），allow_wrap 默认 False。最小字号也放不下时照画而不报错，
  这是与官方唯一的差别。
- 字体：索引字体文件内部记录的全部名称（族名 / PostScript 名 / 全名 / 文件名），项目字体目录
  data/pictures/giftoolbox/fonts 优先，其次系统字体目录。
- meme_generator.utils：save_gif / merge_gif / make_jpg_or_gif / make_png_or_gif /
  make_gif_or_combined_gif / get_avg_duration / split_gif / get_aligned_gif_indexes / run_sync /
  is_coroutine_callable / random_text / translate 等；表情函数可以是 async。
- 0.1.x 旧版参数名（fontsize、fontname、style、weight 等）作为别名同样接受。

没有实现的部分：依赖 skia 着色器的表情（如 flick、sphere_rotate 只能得到占位图）、
需要翻译服务的 translate（原样返回）、random_image（官方从自带素材取图，这里给占位图）。

兼容模块只在真实包不存在时才注入（见 _module），已安装的 cv2 等不会被桩覆盖。

用法：
    from .service.meme_deps import install
    install()                       # 注入兼容模块（幂等）
    from .service.meme_deps import load_meme, generate
    entry = load_meme(".../__init__.py", "key")
    result = generate(entry, images=[bytes], texts=["..."], user_infos=[UserInfo(...)])   # BytesIO
"""
import asyncio
import importlib.util
import inspect
import io
import math
import os
import struct
import random
import re
import sys
import threading
import types
from collections import OrderedDict
from functools import partial, wraps
from enum import Enum
from pathlib import Path

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageFont

# --------------------------------------------------------------------------
# 字体：索引字体文件内部记录的全部名称（族名 / PostScript 名 / 全名 / 文件名），
# 表情定义里写哪种名称都能对上；新增字体或表情不需要维护别名表
# --------------------------------------------------------------------------

_FONTS_DIR = Path("data/pictures/giftoolbox/fonts")
_MANSHUO_FONTS_DIR = Path("framework_common/manshuo_draw/data/fort")
_PROJECT_FONT_DIRS = (_FONTS_DIR, _MANSHUO_FONTS_DIR)
# 跨热重载保存真正的原始 Pillow truetype，避免每次重载再套一层包装导致旧模块泄漏
_original_truetype = getattr(ImageFont, "_eridanus_original_truetype", None) or ImageFont.truetype
if not hasattr(ImageFont, "_eridanus_original_truetype"):
    ImageFont._eridanus_original_truetype = _original_truetype

# 首选字体缺字时按这个顺序往后找（优先通用黑体/系统字体，其次项目内置 manshuo 霞鹜文楷）
_DEFAULT_FALLBACK_FONTS = (
    "Microsoft YaHei", "Noto Sans SC", "LXGW WenKai", "SimHei", "Segoe UI Symbol", "Noto Color Emoji",
)

# 项目字体目录里找不到时，再依次查系统字体目录
_SYSTEM_FONT_DIRS = (
    "C:/Windows/Fonts",
    "/usr/share/fonts", "/usr/local/share/fonts", "~/.fonts", "~/.local/share/fonts",
    "/System/Library/Fonts", "/Library/Fonts",
)

# name 表里用到的名称：1/16 族名，2/17 字重样式，4 全名，6 PostScript 名
_NAME_KINDS = {1: "family", 2: "subfamily", 4: "full", 6: "postscript", 16: "family", 17: "subfamily"}
_BOLD_WORDS = ("bold", "heavy", "black", "demi", "medium")
_ITALIC_WORDS = ("italic", "oblique", "slant")

_FONT_LOCK = threading.Lock()
_FONT_INDEX = {}                   # 名称(小写) -> {字体文件路径}
_COMPACT_INDEX = {}                # 去掉空格 / 连字符的名称 -> {字体文件路径}
_FONT_META = {}                    # 字体文件路径 -> {"family": {…}, "subfamily": {…}, "full": {…}, "postscript": {…}}
_INDEXED_DIRS = set()
_FAMILY_CACHE = OrderedDict()      # 查过的字体名 -> 字体文件路径或 ""（找不到）
_FONT_CACHE = OrderedDict()        # (路径, 字号, index) -> FreeTypeFont
_FONT_CACHE_MAX = 128              # 实测每项约 0.16 MB；Windows 下字体对象还占用文件句柄，容量必须受限
_GLYPH_CACHE = OrderedDict()       # (字体路径, 字号, 字符) -> 是否有字形
_METRICS_CACHE = {}                # (字体路径, 字号) -> (ascent, descent)


def _read_font_names(path):
    """读出字体文件 name 表里的名称；不是字体或读不了时返回空。TTC 只取第一个字体。"""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            if head[:4] == b"ttcf":                 # 字体集合：跳到第一个字体的位置
                f.seek(struct.unpack(">I", f.read(4))[0])
                head = f.read(12)
            if head[:4] not in (b"\x00\x01\x00\x00", b"true", b"OTTO", b"typ1"):
                return []
            table_dir = f.read(struct.unpack(">H", head[4:6])[0] * 16)
            for i in range(0, len(table_dir) - 15, 16):
                if table_dir[i:i + 4] == b"name":
                    offset, length = struct.unpack(">II", table_dir[i + 8:i + 16])
                    break
            else:
                return []
            f.seek(offset)
            table = f.read(length)
    except (OSError, struct.error, ValueError):
        return []
    names = []
    try:
        count, strings_at = struct.unpack(">HH", table[2:6])
        for i in range(count):
            record = table[6 + i * 12:6 + i * 12 + 12]
            if len(record) < 12:
                break
            platform, _, _, name_id, size, start = struct.unpack(">6H", record)
            if name_id not in _NAME_KINDS:
                continue
            raw = table[strings_at + start:strings_at + start + size]
            try:
                text = raw.decode("utf-16-be") if platform in (0, 3) else raw.decode("mac_roman")
            except UnicodeDecodeError:
                continue
            if text.strip():
                names.append((name_id, text.strip()))
    except struct.error:
        return []
    return names


def _register_font(path, names):
    meta = _FONT_META.setdefault(path, {"family": set(), "subfamily": set(), "full": set(), "postscript": set()})
    for name_id, text in names:
        kind = _NAME_KINDS[name_id]
        meta[kind].add(text.lower())
        if kind != "subfamily":
            _FONT_INDEX.setdefault(text.lower(), set()).add(path)
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    meta["full"].add(stem)
    _FONT_INDEX.setdefault(stem, set()).add(path)
    for name in list(meta["full"]) + list(meta["family"]) + list(meta["postscript"]):
        compact = _compact_name(name)
        if compact:
            _COMPACT_INDEX.setdefault(compact, set()).add(path)


def _compact_name(name):
    """去掉空格和连字符后的名称，用来容忍大小写之外的写法差异（如 NotoSansSC / Noto Sans SC）。"""
    return re.sub(r"[\s\-_]+", "", name.lower())


def _index_fonts(directory):
    """把目录下（含子目录）所有字体文件的名称记入索引。"""
    for dirpath, _, filenames in os.walk(directory):
        for fname in filenames:
            path = os.path.join(dirpath, fname)
            names = _read_font_names(path)
            if names:
                _register_font(path, names)


def _ensure_indexed(*directories):
    with _FONT_LOCK:
        for directory in directories:
            if directory not in _INDEXED_DIRS:
                _INDEXED_DIRS.add(directory)
                if os.path.isdir(directory):
                    _index_fonts(directory)


def reload_fonts():
    """重新索引字体目录（自动下载新字体完成后调用，无需重启 Bot 即可生效）。"""
    with _FONT_LOCK:
        _FONT_INDEX.clear()
        _COMPACT_INDEX.clear()
        _FONT_META.clear()
        _INDEXED_DIRS.clear()
        _FAMILY_CACHE.clear()
        _FONT_CACHE.clear()
        _GLYPH_CACHE.clear()
        _METRICS_CACHE.clear()


def _match_in_index(key):
    """按名称挑最合适的字体文件：PostScript 名、全名精确命中优先，族名命中时优先常规字重。"""
    with _FONT_LOCK:
        paths = list(_FONT_INDEX.get(key) or _COMPACT_INDEX.get(_compact_name(key)) or ())
        if not paths:
            return None
        compact = _compact_name(key)

        def rank(path):
            meta = _FONT_META.get(path)
            if not meta:
                return 0
            for score, kind in ((4, "postscript"), (3, "full"), (1, "family")):
                if any(_compact_name(name) == compact for name in meta[kind]):
                    if kind == "family":      # 族名命中：常规字重优先于粗体等变体
                        style = " ".join(meta["subfamily"])
                        score = 2.5 if not any(w in style for w in _BOLD_WORDS + _ITALIC_WORDS) else 2
                    return score
            return 1

        return max(sorted(paths), key=rank)


def _resolve_font_family(family):
    """字体名 -> 字体文件路径。族名、PostScript 名、全名、文件名都能对上，大小写不敏感；找不到返回 None。"""
    key = str(family).strip().lower()
    if not key:
        return None
    with _FONT_LOCK:
        if key in _FAMILY_CACHE:
            _FAMILY_CACHE.move_to_end(key)
            return _FAMILY_CACHE[key] or None
    found = None
    try:
        is_file = Path(str(family)).is_file()
    except (OSError, ValueError):
        is_file = False
    if is_file:
        found = str(family)
        with _FONT_LOCK:
            if found not in _FONT_META:
                _register_font(found, _read_font_names(found))
    else:
        _ensure_indexed(*(str(d) for d in _PROJECT_FONT_DIRS))
        found = _match_in_index(key)
        for directory in _SYSTEM_FONT_DIRS:
            if found:
                break
            directory = os.path.expanduser(directory)
            _ensure_indexed(directory)
            found = _match_in_index(key)
    with _FONT_LOCK:
        if len(_FAMILY_CACHE) > 4096:
            _FAMILY_CACHE.clear()
        _FAMILY_CACHE[key] = found or ""
    return found


def _styled_path(path, bold, italic):
    """同一字族里找粗体 / 斜体字重。当前字体已经是这个样式、或没有对应字重时返回 None（改用合成样式）。"""
    with _FONT_LOCK:
        meta = _FONT_META.get(path)
        if not meta:
            return None

        def style_of(m):
            text = " ".join(m["subfamily"]).lower()
            return any(w in text for w in _BOLD_WORDS), any(w in text for w in _ITALIC_WORDS)

        has_bold, has_italic = style_of(meta)
        if (bold and not has_bold) or (italic and not has_italic):
            best, best_rank = None, 99
            for cand_path, cand in _FONT_META.items():
                if cand_path == path or not (cand["family"] & meta["family"]):
                    continue
                cand_bold, cand_italic = style_of(cand)
                if cand_bold == bool(bold) and cand_italic == bool(italic):
                    sub = " ".join(cand["subfamily"]).lower()
                    rank = 0 if "bold" in sub else 1 if ("semibold" in sub or "demibold" in sub or "medium" in sub) else 2
                    if rank < best_rank:
                        best, best_rank = cand_path, rank
            return best
        return None


def _pick_font(families, bold=False, italic=False):
    """首选字体的路径与最终采用的样式：(路径或 None, 是否合成加粗, 是否合成斜体)。"""
    for family in families or []:
        path = _resolve_font_family(family)
        if not path:
            continue
        if bold or italic:
            styled = _styled_path(path, bold, italic)
            if styled:
                return styled, False, False
        return path, bool(bold), bool(italic)
    return None, False, False      # 没指定或都找不到：用兜底字体的常规字重


def _fallback_chain(families=None, extra=None):
    """逐字后备链：首选字体 -> 调用方给的备选 -> 默认备选。"""
    chain = []
    for family in list(families or []) + list(extra or []) + list(_DEFAULT_FALLBACK_FONTS):
        path = _resolve_font_family(family)
        if path and path not in chain:
            chain.append(path)
    return chain


def _cached_truetype(path, size, index=0):
    """同一 (字体, 字号) 只创建一次 FreeTypeFont；自动缩放循环不必反复读盘。"""
    key = (str(path), float(size), int(index or 0))
    with _FONT_LOCK:
        font = _FONT_CACHE.get(key)
        if font is not None:
            _FONT_CACHE.move_to_end(key)
            return font
    font = _original_truetype(str(path), size, index=int(index or 0))
    with _FONT_LOCK:
        _FONT_CACHE[key] = font
        while len(_FONT_CACHE) > _FONT_CACHE_MAX:
            _FONT_CACHE.popitem(last=False)
    return font


def _try_load(path, size, index=0):
    if not path:
        return None
    try:
        return _cached_truetype(path, max(1, int(round(float(size)))), index)
    except OSError:
        return None


def _load_truetype(font, args, kwargs):
    """只传 (字体, 字号[, index]) 时走缓存，其余参数组合原样交给 Pillow。"""
    if isinstance(font, (str, Path)) and 1 <= len(args) <= 2 and set(kwargs) <= {"index"}:
        return _try_load(font, args[0], args[1] if len(args) == 2 else kwargs.get("index", 0)) or _original_truetype(font, *args, **kwargs)
    return _original_truetype(font, *args, **kwargs)


def _truetype_with_project_fonts(font, *args, **kwargs):
    """裸字体名（如 "FZShaoEr-M11S"、"FZSEJW"）先按字体名称索引解析，再交给 Pillow 原逻辑。"""
    if isinstance(font, str) and "/" not in font and "\\" not in font and ":" not in font:
        resolved = _resolve_font_family(font)
        if resolved is None and not font.lower().endswith((".ttf", ".otf", ".ttc")):
            for ext in (".ttf", ".otf", ".ttc"):      # 旧写法：只写了文件名主干
                if (_FONTS_DIR / f"{font}{ext}").is_file():
                    resolved = str(_FONTS_DIR / f"{font}{ext}")
                    break
        if resolved:
            try:
                return _load_truetype(resolved, args, kwargs)
            except OSError:
                pass
    return _load_truetype(font, args, kwargs)


def install_font_patch():
    """让表情定义里的 ImageFont.truetype(裸字体名) 能按名称找到字体；幂等。"""
    if ImageFont.truetype is not _truetype_with_project_fonts:
        ImageFont.truetype = _truetype_with_project_fonts


def _font(size, families=None, bold=False, italic=False):
    """首选字体（不含后备链）；一个都拿不到时用 Pillow 自带字体。"""
    path, bold, italic = _pick_font(list(families or []) or list(_DEFAULT_FALLBACK_FONTS), bold, italic)
    font = _try_load(path, size)
    if font is None:
        font = next((f for p in _fallback_chain(families) if (f := _try_load(p, size)) is not None), None)
    return font if font is not None else ImageFont.load_default(max(1, int(size)))


def _has_glyph(font, char):
    """字体里有没有这个字的字形。缺字时 FreeType 画的是 .notdef，和未分配码位 U+0378 的渲染结果一样。"""
    if char.isspace() or getattr(font, "path", None) is None:
        return True
    key = (font.path, getattr(font, "size", 0), char)
    with _FONT_LOCK:
        hit = _GLYPH_CACHE.get(key)
    if hit is None:
        try:
            blank = font.getmask("\u0378").tobytes()
            hit = not blank or font.getmask(char).tobytes() != blank
        except Exception:  # noqa: BLE001  个别字体对某些码位会报错，按“有字形”处理
            hit = True
        with _FONT_LOCK:
            _GLYPH_CACHE[key] = hit
            while len(_GLYPH_CACHE) > 4096:
                _GLYPH_CACHE.popitem(last=False)
    return hit


def _metrics(font):
    """(ascent, descent)：一行文字的基线位置和行高都以它为准（与 skia 的行高算法一致）。"""
    key = (getattr(font, "path", None), getattr(font, "size", 0))
    with _FONT_LOCK:
        value = _METRICS_CACHE.get(key)
    if value is None:
        value = font.getmetrics()
        with _FONT_LOCK:
            _METRICS_CACHE[key] = value
    return value

def _color(value):
    if value is None:
        return None
    if isinstance(value, str):
        if value.startswith("#"):
            h = value.lstrip("#")
            if len(h) == 6:
                return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        return value
    if isinstance(value, (tuple, list)):
        return tuple(value)
    return value


_SHAPE_MASKS = {}
_SHAPE_MASK_LOCK = threading.Lock()
_SHAPE_MASK_PIXELS = 16_000_000      # 单个蒙版超采样的像素上限
_SHAPE_MASK_BUDGET = 32_000_000      # 蒙版缓存的总像素预算（约 32 MB）
_SHAPE_MASK_PIXELS_USED = 0


def _shape_mask(kind, size, radius=0):
    """5 倍超采样的抗锯齿蒙版（与官方 pil-utils 相同做法），按尺寸缓存。

    kind 为 "circle"（圆形）或 "corner"（圆角矩形，radius 为圆角半径）。
    缓存按总像素量设预算（每个蒙版占 w*h 字节），避免内存里越积越多。
    """
    global _SHAPE_MASK_PIXELS_USED
    w, h = int(size[0]), int(size[1])
    key = (kind, w, h, int(radius or 0))
    with _SHAPE_MASK_LOCK:
        mask = _SHAPE_MASKS.get(key)
        if mask is not None:
            return mask
    scale = max(1, min(5, int(math.sqrt(_SHAPE_MASK_PIXELS / max(1, w * h)))))
    big = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(big)
    if kind == "circle":
        draw.ellipse((0, 0, big.width - 1, big.height - 1), fill=255)
    else:
        draw.rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius=int(radius) * scale, fill=255)
    # 整数倍降采样用盒式滤波即可，比 LANCZOS 快 5 倍，覆盖率和 LANCZOS 几乎一样
    mask = big.reduce(scale) if scale > 1 else big
    with _SHAPE_MASK_LOCK:
        if _SHAPE_MASK_PIXELS_USED + w * h > _SHAPE_MASK_BUDGET:
            _SHAPE_MASKS.clear()
            _SHAPE_MASK_PIXELS_USED = 0
        _SHAPE_MASKS[key] = mask
        _SHAPE_MASK_PIXELS_USED += w * h
    return mask


_NORTH = ("north", "top", "northwest", "northeast", "nw", "ne")
_SOUTH = ("south", "bottom", "southwest", "southeast", "sw", "se")
_WEST = ("west", "left", "northwest", "southwest", "nw", "sw")
_EAST = ("east", "right", "northeast", "southeast", "ne", "se")


def _extend_canvas(image, size, x, y, bg_color=None):
    """把 image 放到 size 大小的新画布上 (x, y) 处；画布沿用 image 的模式、调色板和透明色信息。"""
    try:
        canvas = Image.new(image.mode, size, bg_color if bg_color is not None else 0)
    except ValueError:                  # P 模式的背景色必须是调色板下标
        canvas = Image.new(image.mode, size, 0)
    if image.mode == "P" and image.getpalette():
        canvas.putpalette(image.getpalette())
    if "transparency" in image.info:
        canvas.info["transparency"] = image.info["transparency"]
    canvas.paste(image, (int(x), int(y)))
    return canvas


class BuildImage:
    """Pillow 实现的 pil_utils.BuildImage，公开方法与官方 0.2.x 一致。"""

    def __init__(self, image, font_families=None):
        """与官方一致：直接包装 PIL 图片（不复制），路径 / 文件对象用 Image.open 打开，动图保持动图。"""
        if isinstance(image, BuildImage):
            self.image = image.image
        elif isinstance(image, Image.Image):
            self.image = image
        elif isinstance(image, (str, Path)) or hasattr(image, "read"):
            self.image = Image.open(image)
        elif hasattr(image, "_img") or hasattr(image, "get_image"):
            # qrcode PilImage 等 Pillow 包装对象
            inner = getattr(image, "_img", None) or image.get_image()
            self.image = inner.convert("RGBA") if inner.mode != "RGBA" else inner
        else:
            raise TypeError(f"不支持的图片输入：{type(image)}")
        self.font_families = list(font_families or [])

    @classmethod
    def open(cls, file=None, *args, path=None, **kwargs):
        return cls(file if file is not None else path, font_families=kwargs.get("font_families"))

    @classmethod
    def new(cls, mode, size, color=None, **kwargs):
        image = Image.new(mode, size, color)
        if mode == "RGB":
            image = image.convert("RGBA")
        obj = cls.__new__(cls)
        obj.image = image
        obj.font_families = list(kwargs.get("font_families") or [])
        return obj

    @property
    def width(self):
        return self.image.width

    @property
    def height(self):
        return self.image.height

    @property
    def size(self):
        return self.image.size

    @property
    def mode(self):
        return self.image.mode

    @property
    def draw(self):
        """与官方一致：返回这张图的 ImageDraw。"""
        return ImageDraw.Draw(self.image)

    def copy(self):
        obj = BuildImage.__new__(BuildImage)
        obj.image = self.image.copy()
        obj.font_families = list(self.font_families)
        return obj

    def save(self, format="PNG", **params):
        """按格式保存成 BytesIO，参数原样交给 Pillow（如 save_all、append_images、duration）。"""
        output = io.BytesIO()
        self.image.save(output, format, **params)
        output.seek(0)
        return output

    def convert(self, mode, *args, **kwargs):
        return BuildImage(self.image.convert(mode, *args, **kwargs))

    def resize(self, size, resample=Image.LANCZOS, keep_ratio=False, inside=False,
               direction="center", bg_color=None, **kwargs):
        """与官方 pil_utils 一致：keep_ratio 时 inside=False 填满后裁剪，inside=True 缩进框内再补边。"""
        width, height = max(1, int(size[0])), max(1, int(size[1]))
        if not keep_ratio:
            return BuildImage(self.image.resize((width, height), resample, **kwargs))
        if inside:
            ratio = min(width / self.width, height / self.height)
            scaled = self.image.resize((max(1, int(self.width * ratio)), max(1, int(self.height * ratio))), resample, **kwargs)
            return BuildImage(scaled).resize_canvas(size, direction, bg_color)
        # 填满后裁剪。等价做法是先在原图上取出目标框对应的那一块再缩放，
        # 不必缩放整张图后又把一大半裁掉（逐帧调用时差别很明显）
        ratio = max(width / self.width, height / self.height)
        crop_w, crop_h = width / ratio, height / ratio
        d = str(direction or "center").lower()
        left = 0.0 if d in _WEST else self.width - crop_w if d in _EAST else (self.width - crop_w) / 2
        top = 0.0 if d in _NORTH else self.height - crop_h if d in _SOUTH else (self.height - crop_h) / 2
        left, top = max(0.0, min(left, self.width - crop_w)), max(0.0, min(top, self.height - crop_h))
        box = (int(round(left)), int(round(top)), int(round(left + crop_w)), int(round(top + crop_h)))
        box = (max(0, box[0]), max(0, box[1]), min(self.width, box[2]), min(self.height, box[3]))
        return BuildImage(self.image.crop(box).resize((width, height), resample, **kwargs))

    def resize_canvas(self, size, direction="center", bg_color=None, **kwargs):
        """调整画布：超出部分裁剪，不足部分设为 bg_color（默认透明/黑）。"""
        w, h = max(1, int(size[0])), max(1, int(size[1]))
        x, y = int((w - self.width) / 2), int((h - self.height) / 2)
        d = str(direction or "center").lower()
        if d in _NORTH:
            y = 0
        elif d in _SOUTH:
            y = h - self.height
        if d in _WEST:
            x = 0
        elif d in _EAST:
            x = w - self.width
        return BuildImage(_extend_canvas(self.image, (w, h), x, y, bg_color))

    def circle(self, **kwargs):
        """与官方 pil_utils 一致：先裁成方形，再用抗锯齿蒙版裁圆。"""
        obj = self.square()
        return obj._apply_mask(_shape_mask("circle", obj.size))

    def _apply_mask(self, mask):
        obj = self.copy()
        if obj.image.mode != "RGBA":
            obj.image = obj.image.convert("RGBA")
        # 与原有 alpha 相乘：本来就透明的像素不会被重新填实
        obj.image.putalpha(ImageChops.multiply(obj.image.getchannel("A"), mask))
        return obj

    def square(self, **kwargs):
        side = min(self.size)
        left = (self.width - side) // 2
        top = (self.height - side) // 2
        return BuildImage(self.image.crop((left, top, left + side, top + side)))

    def paste(self, img, pos=None, alpha=False, below=False, mask=None, *args, **kwargs):
        source = img.image if isinstance(img, BuildImage) else img
        pos = (0, 0) if pos is None else pos
        if "position" in kwargs:                       # 旧兼容层的参数名
            pos = kwargs.pop("position")
        # 兼容官方 paste(img, pos, mask) 的第三位置参数写法
        if args and mask is None:
            mask = args[0]
        if len(pos) == 2:
            x, y = (int(pos[0]), int(pos[1]))
        else:
            x, y = 0, 0
        if mask is not None:
            mask_img = mask.image if isinstance(mask, BuildImage) else mask
        elif alpha:
            source = source.convert("RGBA")          # 与官方一致：带透明通道的图用自身作蒙版
            mask_img = source
        else:
            mask_img = None
        if below:
            canvas = Image.new("RGBA", self.image.size, (0, 0, 0, 0))
            canvas.paste(source, (x, y), source if source.mode == "RGBA" else None)
            canvas.paste(self.image, (0, 0), self.image if self.image.mode == "RGBA" else None)
            self.image = canvas
        else:
            self.image.paste(source, (x, y), mask_img)
        return self

    def crop(self, box, **kwargs):
        return BuildImage(self.image.crop(tuple(int(v) for v in box)))

    def rotate(self, angle, center=None, resample=Image.BICUBIC, expand=False, **kwargs):
        """与官方 pil_utils 一致：直接用 Pillow 的 rotate；expand=True 时画布随旋转扩大，内容不缩放。"""
        if center is not None:
            kwargs["center"] = center
        return BuildImage(self.image.rotate(angle, resample=resample, expand=expand, **kwargs))

    def perspective(self, points, size=None, **kwargs):
        """与官方 pil_utils 一致：points 为原图四角变换后的位置（左上→右上→右下→左下），输出取其包围盒。"""
        corners = ((0.0, 0.0), (float(self.width), 0.0),
                   (float(self.width), float(self.height)), (0.0, float(self.height)))
        pts = [(float(point[0]), float(point[1])) for point in points]
        if size is not None:
            new_w, new_h = int(size[0]), int(size[1])
            target_pts = pts
        else:
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            min_x, min_y = min(xs), min(ys)
            new_w, new_h = int(max(xs) - min_x), int(max(ys) - min_y)
            target_pts = [(x - min_x, y - min_y) for x, y in pts]
        # PIL 的 PERSPECTIVE 系数把「输出像素」映射回「输入像素」，因此求的是 target_pts → 四角
        coeffs = _find_perspective_coeffs(target_pts, corners)
        return BuildImage(self.image.transform((max(1, new_w), max(1, new_h)), Image.PERSPECTIVE, coeffs, Image.BICUBIC))

    def resize_width(self, width, **kwargs):
        """调整宽度并保持长宽比；其余参数（keep_ratio、direction 等）原样交给 resize。"""
        width = int(width)
        return self.resize((width, max(1, round(self.height * width / self.width))), **kwargs)

    def resize_height(self, height, **kwargs):
        """调整高度并保持长宽比；其余参数原样交给 resize。"""
        height = int(height)
        return self.resize((max(1, round(self.width * height / self.height)), height), **kwargs)

    def circle_corner(self, radius=None, r=None, **kwargs):
        """圆角矩形，抗锯齿；radius / r 为圆角半径。"""
        return self._apply_mask(_shape_mask("corner", self.size, radius if radius is not None else r))

    @classmethod
    def from_text(cls, text, font_size=20, *, fill=(0, 0, 0), stroke_fill=None,
                  stroke_width=0, font_families=None, **kwargs):
        text = str(text)
        font = _font(font_size, font_families or None)
        width, height = 1, 1
        for part in text.split("\n"):
            bbox = font.getbbox(part, stroke_width=int(stroke_width))
            width = max(width, int(bbox[2] - bbox[0]) + int(stroke_width) * 2 + 2)
            height += int(bbox[3] - bbox[1]) + int(stroke_width) * 2 + 4
        obj = cls.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(obj.image).text(
            (int(stroke_width) + 1, int(stroke_width) + 1), text, font=font,
            fill=_color(fill), stroke_width=int(stroke_width), stroke_fill=_color(stroke_fill),
        )
        return obj

    def wrap(self, width, **kwargs):
        return self

    def to_image(self, **kwargs):
        return self

    def filter(self, filt=None, *args, **kwargs):
        """滤波；filt 可以是滤波器实例或类（与官方一致，参数名 filter 也可用）。"""
        filt = kwargs.pop("filter", filt)
        if filt is None and args:
            filt = args[0]
        return BuildImage(self.image.filter(filt))

    def transpose(self, method, **kwargs):
        return BuildImage(self.image.transpose(method))

    def alpha_composite(self, img, dest=(0, 0), source=(0, 0), *args, **kwargs):
        """把 img 原位合成到这张图上。dest 是左上角位置；source 是 img 上的 (左, 上) 或取框。"""
        if "position" in kwargs:                       # 旧兼容层的参数名
            dest = kwargs.pop("position")
        overlay = (img.image if isinstance(img, BuildImage) else img).convert("RGBA")
        sx, sy = int(source[0]), int(source[1])
        overlay = overlay.crop((sx, sy, int(source[2]), int(source[3])) if len(source) == 4
                               else (sx, sy, overlay.width, overlay.height))
        layer = Image.new("RGBA", self.image.size, (0, 0, 0, 0))
        layer.paste(overlay, (int(dest[0]), int(dest[1])))
        self.image = Image.alpha_composite(self.image.convert("RGBA"), layer)
        return self

    def color_mask(self, color, **kwargs):
        """官方 pil_utils 语义：保留亮度，把颜色染成指定色相。"""
        base = self.image.convert("L")
        tint = Image.new("RGBA", self.size, _color(color) or (0, 0, 0))
        tint.putalpha(base)
        return BuildImage(tint)

    def distort(self, coefficients=None, *args, coeffs=None, **kwargs):
        """镜头畸变，与官方一致：cv2.undistort，焦距 100、主点在图片中心。没装 cv2 时退化为近似变形。"""
        coefficients = coefficients if coefficients is not None else coeffs
        if coefficients is None and args:
            coefficients = args[0]
        try:
            import cv2
            import numpy as np
        except ImportError:
            return self._skew(coefficients)
        image = self.image if self.image.mode in ("RGB", "RGBA") else self.image.convert("RGBA")
        camera = np.array([[100, 0, self.width / 2], [0, 100, self.height / 2], [0, 0, 1]])
        result = cv2.undistort(np.array(image), camera, np.asarray(coefficients, dtype=np.float64))
        return BuildImage(Image.fromarray(np.asarray(result, dtype=np.uint8)))

    def _skew(self, coefficients):
        """没有 cv2 时的近似：按前 4 项做仿射变形。"""
        seq = list(coefficients or ())
        if len(seq) < 4:
            return self.copy()
        a, _, c, _ = seq[:4]
        skew_x = float(a) * self.height
        skew_y = float(c) * self.width
        new_size = (max(1, int(self.width + abs(skew_x))), max(1, int(self.height + abs(skew_y))))
        src = self.image if self.image.mode == "RGBA" else self.image.convert("RGBA")
        canvas = Image.new("RGBA", new_size, (0, 0, 0, 0))
        transformed = src.transform(
            new_size, Image.AFFINE,
            (1, -float(a) if skew_x >= 0 else float(a), skew_x if skew_x >= 0 else 0,
             -float(c) if skew_y >= 0 else float(c), 1, skew_y if skew_y >= 0 else 0),
            Image.BICUBIC,
        )
        canvas.paste(transformed, (0, 0), transformed)
        return BuildImage(canvas)

    def motion_blur(self, angle=0, degree=None, *args, intensity=None, **kwargs):
        """运动模糊，与官方一致：沿 angle+45° 方向、长度为 degree 的线状卷积核。"""
        if degree is None:
            degree = intensity if intensity is not None else 0
        if not degree or int(degree) < 1:
            return self.copy()
        try:
            import cv2
            import numpy as np
        except ImportError:
            return self._motion_blur_fallback(angle, degree)
        matrix = cv2.getRotationMatrix2D((degree / 2, degree / 2), angle + 45, 1)
        kernel = cv2.warpAffine(np.diag(np.ones(int(degree))), matrix, (int(degree), int(degree))) / degree
        blurred = cv2.filter2D(np.array(self.image.convert("RGBA")), -1, kernel)
        blurred = cv2.normalize(blurred, None, 0, 255, cv2.NORM_MINMAX)
        return BuildImage(Image.fromarray(np.asarray(blurred, dtype=np.uint8)))

    def _motion_blur_fallback(self, angle, degree):
        """没有 cv2 时的近似：按方向做多份位移叠加。"""
        rad = math.radians(float(angle))
        base = self.image.convert("RGBA")
        canvas = Image.new("RGBA", base.size, (0, 0, 0, 0))
        steps = max(2, int(min(10, degree)))
        for i in range(steps):
            dist = (i + 1) * float(degree) / steps
            dx, dy = round(math.cos(rad) * dist), round(math.sin(rad) * dist)
            layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
            layer.paste(base, (dx, dy), base)
            canvas = Image.alpha_composite(canvas, layer)
        return BuildImage(Image.blend(base, canvas, 0.5))

    def draw_point(self, pos, fill=None, *args, **kwargs):
        """在图片上画点。"""
        self.draw.point(tuple(float(v) for v in pos), fill=_color(fill))
        return self

    def draw_line(self, xy, fill=None, width=1, *args, **kwargs):
        """在图片上画直线。"""
        xy = kwargs.pop("box", xy)
        self.draw.line(tuple(int(v) for v in xy), fill=_color(fill), width=int(width))
        return self

    def draw_circle(self, center, radius, fill=None, outline=None, width=1, **kwargs):
        x, y = int(center[0]), int(center[1])
        self.draw.ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill=_color(fill), outline=_color(outline), width=int(width),
        )
        return self

    def draw_rectangle(self, xy=None, fill=None, outline=None, width=1, *args, **kwargs):
        """在图片上画矩形。"""
        xy = kwargs.pop("box", xy)
        self.draw.rectangle(tuple(int(v) for v in xy), fill=_color(fill), outline=_color(outline), width=int(width))
        return self

    def draw_rounded_rectangle(self, xy, radius=0, fill=None, outline=None, width=1, *args, **kwargs):
        """在图片上画圆角矩形。"""
        self.draw.rounded_rectangle(tuple(int(v) for v in xy), int(radius), _color(fill), _color(outline), int(width))
        return self

    def draw_polygon(self, xy, fill=None, outline=None, width=1, *args, **kwargs):
        """在图片上画多边形。"""
        self.draw.polygon([tuple(p) for p in xy], _color(fill), _color(outline), int(width))
        return self

    def draw_arc(self, xy, start, end, fill=None, width=1, *args, **kwargs):
        """在图片上画圆弧。"""
        self.draw.arc(tuple(int(v) for v in xy), float(start), float(end), _color(fill), int(width))
        return self

    def draw_ellipse(self, xy, fill=None, outline=None, width=1, *args, **kwargs):
        """在图片上画圆 / 椭圆。"""
        self.draw.ellipse(tuple(int(v) for v in xy), fill=_color(fill), outline=_color(outline), width=int(width))
        return self

    def gradient_color(self, gradient, *args, **kwargs):
        """把整张图替换成渐变（渐变对象需提供 create_image(size)）。"""
        create = getattr(gradient, "create_image", None) or gradient
        return BuildImage(create(self.size))

    @staticmethod
    def _fit_text(make, width, height, allow_wrap, top, bottom):
        """官方 draw_text 的区域写法：从 max_fontsize 起逐号递减，取第一个放得下的字号。

        放不放得下与字号单调相关，用二分查找；最小字号也放不下时按最小字号照画
        （官方此时抛 ValueError，这里宁可挤一点也不让表情直接失败）。
        """
        built = {}

        def check(size):
            if size not in built:
                text2img = make(size)
                text2img.wrap(math.ceil(text2img.longest_line))
                text_w, text_h = text2img.longest_line, text2img.height
                if text_w > width and allow_wrap:
                    text2img.wrap(width)
                    text_w, text_h = text2img.longest_line, text2img.height
                built[size] = (text2img, text_w <= width and text_h <= height)
            return built[size][1]

        size = top
        if not check(top):
            if check(bottom):
                low, high = bottom, top        # low 放得下，high 放不下
                while high - low > 1:
                    middle = (low + high) // 2
                    if check(middle):
                        low = middle
                    else:
                        high = middle
                size = low
            else:
                size = bottom
        return built[size][0]

    def _draw_text(self, points, make, font_size, max_fontsize, min_fontsize, allow_wrap, halign, valign):
        """xy 是两个数：按 font_size 固定字号画在该点左上；四个数：在区域内选字号并按对齐方式摆放。"""
        if len(points) == 2:
            make(max(1, int(font_size or 16))).draw_on_image(self.image, (points[0], points[1]))
            return self
        x1, y1, x2, y2 = points
        width, height = max(1, x2 - x1), max(1, y2 - y1)
        try:
            top, bottom = max(1, int(max_fontsize)), max(1, int(min_fontsize))
        except (TypeError, ValueError):
            top, bottom = 30, 12
        text2img = self._fit_text(make, width, height, allow_wrap, top, bottom)
        text_w, text_h = text2img.longest_line, text2img.height
        x, y = float(x1), float(y1)
        if halign == "center":
            x += (width - text_w) / 2
        elif halign == "right":
            x += width - text_w
        if valign == "bottom":
            y += height - text_h
        elif valign != "top":
            y += (height - text_h) / 2
        text2img.draw_on_image(self.image, (x, y))
        return self

    def draw_text(self, xy, text="", *, font_size=None, max_fontsize=30, min_fontsize=12, allow_wrap=False,
                  font_style="normal", fill="black", halign="center", valign="center", lines_align="left",
                  stroke_ratio=0.02, stroke_fill=None, font_families=None, fallback_fonts_families=None,
                  box=None, fontsize=None, style=None, weight=None, fontname=None, fallback_fonts=None, **kwargs):
        """在指定位置画文字，语义与官方 pil_utils 一致。

        xy 传两个数时是文字左上角，按 font_size 固定字号；传四个数时是区域（左、上、右、下），
        从 max_fontsize 起逐号递减取第一个放得下的字号，allow_wrap 决定放不下时是否折行。
        描边宽度为 round(字号 × stroke_ratio)，给了 stroke_fill 才描边。
        fontsize / style / weight / fontname / fallback_fonts 是 0.1.x 旧版的参数名，含义相同。
        """
        text = "" if text is None else str(text)
        if box is not None:
            xy = box

        def make(size):
            return Text2Image.from_text(
                text, size, font_style=font_style, fill=fill, align=lines_align,
                stroke_width=round(size * float(stroke_ratio or 0)), stroke_fill=stroke_fill,
                font_families=font_families if font_families is not None else fontname,
                fallback_fonts_families=fallback_fonts_families
                if fallback_fonts_families is not None else fallback_fonts,
                style=style, weight=weight)

        return self._draw_text([int(v) for v in xy], make, font_size or fontsize,
                               max_fontsize, min_fontsize, allow_wrap, halign, valign)

    def draw_bbcode_text(self, xy, text="", *, font_size=None, max_fontsize=30, min_fontsize=12, allow_wrap=False,
                         fill="black", halign="center", valign="center", lines_align="left", stroke_ratio=0.02,
                         stroke_fill=None, font_families=None, fallback_fonts_families=None,
                         box=None, fontsize=None, fontname=None, fallback_fonts=None, **kwargs):
        """同 draw_text，文字里可以带 BBCode（颜色、描边、字体、字号、加粗、斜体、下划线、删除线、对齐）。"""
        text = "" if text is None else str(text)
        if box is not None:
            xy = box

        def make(size):
            return Text2Image.from_bbcode_text(
                text, size, fill=fill, align=lines_align, stroke_ratio=stroke_ratio, stroke_fill=stroke_fill,
                font_families=font_families if font_families is not None else fontname,
                fallback_fonts_families=fallback_fonts_families
                if fallback_fonts_families is not None else fallback_fonts)

        return self._draw_text([int(v) for v in xy], make, font_size or fontsize,
                               max_fontsize, min_fontsize, allow_wrap, halign, valign)

    def save_jpg(self, bg_color="white", quality=95, **kwargs):
        """与官方 pil_utils 一致：透明部分先合成到背景色（默认白色）上再存 JPG。"""
        image = self.image
        if image.mode in ("RGBA", "LA", "PA") and image.getchannel("A").getextrema()[0] < 255:
            color = _color(bg_color)
            if isinstance(color, tuple) and len(color) == 3:
                color = color + (255,)
            image = Image.alpha_composite(Image.new("RGBA", image.size, color or (255, 255, 255, 255)),
                                          image.convert("RGBA"))
        output = io.BytesIO()
        image.convert("RGB").save(output, format="JPEG", quality=quality)
        output.seek(0)
        return output

    def save_png(self):
        output = io.BytesIO()
        self.image.save(output, format="PNG")
        output.seek(0)
        return output

    def save_gif(self, duration=100):
        output = io.BytesIO()
        self.image.save(output, format="GIF", duration=duration)
        output.seek(0)
        return output


# --------------------------------------------------------------------------
# meme_generator 兼容模块
# --------------------------------------------------------------------------

class TextOverLength(Exception):
    pass


class TextOrNameNotEnough(Exception):
    """既没有文字参数、也拿不到用户昵称。"""


class MemeFeedback(Exception):
    pass


class MemeParamsType:
    """官方 meme_generator.MemeParamsType：表情的图片 / 文字数量限制（这里只作属性容器）。"""

    def __init__(self, min_images=0, max_images=0, min_texts=0, max_texts=0, default_texts=None, args_type=None):
        self.min_images, self.max_images = min_images, max_images
        self.min_texts, self.max_texts = min_texts, max_texts
        self.default_texts, self.args_type = list(default_texts or []), args_type


class Meme:
    """官方 meme_generator.Meme：一个已注册表情的信息（这里只作属性容器）。"""

    def __init__(self, key, function, params_type=None, keywords=None, shortcuts=None, tags=None):
        self.key, self.function = key, function
        self.params_type = params_type or MemeParamsType()
        self.keywords, self.shortcuts, self.tags = list(keywords or []), list(shortcuts or []), list(tags or [])


class CommandShortcut:
    def __init__(self, key, args=None, humanized=None):
        self.key, self.args, self.humanized = key, args, humanized


class ParserArg:
    def __init__(self, name, value, default=None, flags=None):
        self.name, self.value, self.default, self.flags = name, value, default, flags


class ParserOption:
    def __init__(self, names, args=None, dest=None, default=None, action=None,
                 help_text=None, compact=False):
        self.names = names
        self.args = args or []
        self.dest, self.default, self.action = dest, default, action
        self.help_text, self.compact = help_text, compact


class UserInfo:
    """对应官方 MemeArgsModel.UserInfo：昵称 / 性别 / QQ 号。"""

    def __init__(self, name="", gender="unknown", uid=""):
        self.name = name
        self.gender = gender
        self.uid = str(uid)

    def __repr__(self):
        return f"UserInfo(name={self.name!r}, gender={self.gender!r}, uid={self.uid!r})"


class MemeArgsModel:
    UserInfo = UserInfo

    def __init__(self, **kwargs):
        self.user_infos = list(kwargs.get("user_infos") or [])
        for klass in reversed(type(self).__mro__):
            for key, value in vars(klass).items():
                if key.startswith("_") or inspect.isclass(value) or callable(value):
                    continue
                default = getattr(value, "default", value)
                default_type = type(default).__name__ if default is not None else ""
                if default_type in ("_Unset", "PydanticUndefinedType", "_PydanticUndefinedType"):
                    factory = getattr(value, "default_factory", None)
                    default = factory() if callable(factory) else None
                elif isinstance(default, (list, dict, set)):
                    default = default.copy()
                setattr(self, key, default)
        for key, value in kwargs.items():
            setattr(self, key, value)


class MemeArgsType:
    def __init__(self, args_model=None, args_examples=None, parser_options=None):
        self.args_model = args_model or MemeArgsModel
        self.args_examples = args_examples or []
        self.parser_options = parser_options or []


class _TagsMeta(type):
    def __getattr__(cls, name):
        return _TagValue(name)


class _TagValue:
    """支持 MemeTags.a | MemeTags.b 的位或运算。"""
    def __init__(self, *names):
        self.names = frozenset(names)

    def __or__(self, other):
        other_names = other.names if isinstance(other, _TagValue) else {str(other)}
        return _TagValue(*(self.names | other_names))

    def __ror__(self, other):
        return self.__or__(other)


class MemeTags(metaclass=_TagsMeta):
    def __class_getitem__(cls, name):
        return name


class FrameAlignPolicy(Enum):
    no_extend = 0
    extend_first = 1
    extend_last = 2
    extend_loop = 3


Maker = object
GifMaker = object


def _find_perspective_coeffs(src, dst):
    """求 PIL PERSPECTIVE 的 8 个系数，使输出点 src[i] 采样到输入点 dst[i]。

    方程行按 (x0, y0, x1, y1, …) 交错排列，目标向量必须用同样的顺序。
    """
    matrix, targets = [], []
    for p1, p2 in zip(src, dst):
        matrix.append([p1[0], p1[1], 1, 0, 0, 0, -p2[0] * p1[0], -p2[0] * p1[1]])
        matrix.append([0, 0, 0, p1[0], p1[1], 1, -p2[1] * p1[0], -p2[1] * p1[1]])
        targets.extend((p2[0], p2[1]))
    a, b = [], []
    for row, target in zip(matrix, targets):
        a.append([float(v) for v in row])
        b.append(float(target))
    n = 8
    for i in range(n):
        pivot = max(range(i, n), key=lambda r: abs(a[r][i]))
        a[i], a[pivot] = a[pivot], a[i]
        b[i], b[pivot] = b[pivot], b[i]
        factor = a[i][i] or 1e-10
        for j in range(i, n):
            a[i][j] /= factor
        b[i] /= factor
        for r in range(n):
            if r == i:
                continue
            ratio = a[r][i]
            for j in range(i, n):
                a[r][j] -= ratio * a[i][j]
            b[r] -= ratio * b[i]
    return tuple(b)


GIF_MAX_SIZE_MB = 0             # GIF 体积上限（MB），0 表示不限制。
                                # 官方默认 10 MB，超出后反复缩小重编码，重编码时新旧两批帧同时驻留，
                                # 大表情的内存峰值会翻倍，小内存机器上不划算，所以这里默认不开
GIF_MAX_FRAMES = 100


def run_sync(call):
    """把同步函数包成可在 async 表情里 await 的协程函数（与官方一致）。"""

    @wraps(call)
    async def _wrapper(*args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, partial(call, *args, **kwargs))

    return _wrapper


def is_coroutine_callable(call):
    """call 是不是协程函数（官方 meme_generator.utils 的同名函数）。"""
    if inspect.isroutine(call):
        return inspect.iscoroutinefunction(call)
    if inspect.isclass(call):
        return False
    return inspect.iscoroutinefunction(getattr(call, "__call__", None))


def get_avg_duration(image):
    """动图的平均帧间隔（秒）；静图返回 0。"""
    if not getattr(image, "is_animated", False):
        return 0
    n_frames = getattr(image, "n_frames", 1)
    total = 0
    for i in range(n_frames):
        image.seek(i)
        total += image.info.get("duration", 20)
    image.seek(0)
    return total / n_frames / 1000


def split_gif(image):
    """把动图拆成逐帧的静图；首帧保留透明色信息。"""
    frames = []
    for i in range(getattr(image, "n_frames", 1)):
        image.seek(i)
        frames.append(image.copy())
    image.seek(0)
    if frames and "transparency" in image.info:
        frames[0].info["transparency"] = image.info["transparency"]
    return frames


def _encode_gif(pil_frames, durations):
    output = io.BytesIO()
    pil_frames[0].save(output, format="GIF", save_all=True, append_images=pil_frames[1:],
                       duration=durations, loop=0, disposal=2, optimize=False)
    return output


def save_gif(frames, duration):
    """按帧间隔（秒）存 GIF。设了体积上限（GIF_MAX_SIZE_MB）时，与官方一致：超出后先抽帧、再逐次缩小尺寸。

    duration 也可以是逐帧间隔列表（秒），这是本兼容层原有的写法。
    """
    pil_frames = [f.image if isinstance(f, BuildImage) else f for f in frames]
    per_frame = isinstance(duration, (list, tuple))
    durations = ([max(1, int(float(d) * 1000)) for d in duration] if per_frame
                 else max(1, int(float(duration) * 1000)))
    output = _encode_gif(pil_frames, durations)
    if GIF_MAX_SIZE_MB <= 0 or output.getbuffer().nbytes <= GIF_MAX_SIZE_MB * 10 ** 6:
        output.seek(0)
        return output
    if len(pil_frames) > GIF_MAX_FRAMES:        # 帧数超出上限：等间隔抽帧，帧间隔相应拉长
        ratio = len(pil_frames) / GIF_MAX_FRAMES
        picked = [int(i * ratio) for i in range(GIF_MAX_FRAMES)]
        frames = [pil_frames[i] for i in picked]
        return save_gif(frames, [duration[i] * ratio for i in picked] if per_frame else float(duration) * ratio)
    frames = [f.resize((max(1, int(f.width * 0.9)), max(1, int(f.height * 0.9)))) for f in pil_frames]
    return save_gif(frames, duration)


def get_aligned_gif_indexes(gif_infos, frame_num_target, duration_target,
                            frame_align=FrameAlignPolicy.no_extend):
    """把各输入动图的帧索引对齐到目标帧数和帧间隔（时间单位为秒），与官方实现一致。"""
    frame_num_target = max(1, int(frame_num_target))
    duration_target = float(duration_target) if float(duration_target or 0) > 0 else 0.02
    gif_infos = [(max(1, int(n)), float(d) if float(d or 0) > 0 else 0.02) for n, d in gif_infos]
    frame_idxs_target = list(range(frame_num_target))
    diff_duration = max((n * d for n, d in gif_infos), default=0) - frame_num_target * duration_target
    if diff_duration >= duration_target:
        diff_num = math.ceil(diff_duration / duration_target)
        if frame_align == FrameAlignPolicy.extend_first:
            frame_idxs_target = [0] * diff_num + frame_idxs_target
        elif frame_align == FrameAlignPolicy.extend_last:
            frame_idxs_target += [frame_num_target - 1] * diff_num
        elif frame_align == FrameAlignPolicy.extend_loop:
            frame_num_total = frame_num_target
            # 循环重复目标 gif，直到各输入 gif 的总时长之差都在一个间隔以内，或总帧数超出上限
            while frame_num_total + frame_num_target <= GIF_MAX_FRAMES:
                frame_num_total += frame_num_target
                frame_idxs_target += list(range(frame_num_target))
                total_duration = frame_num_total * duration_target
                if all(abs(round(total_duration / d / n) * d * n - total_duration) <= duration_target
                       for n, d in gif_infos):
                    break
    frame_idxs_input = []
    for frame_num, duration in gif_infos:
        frame_idxs = [int((i * duration_target) / duration) % frame_num for i in range(len(frame_idxs_target))]
        frame_idxs_input.append(frame_idxs)
    return frame_idxs_input, frame_idxs_target


def merge_gif(imgs, func):
    """把若干静图 / 动图逐帧套用 func 后合成动图；各动图按时间对齐（与官方实现一致）。"""
    images = [img.image for img in imgs]
    gif_images = [im for im in images if getattr(im, "is_animated", False)]
    if not gif_images:
        return func(imgs).save_png()
    if len(gif_images) == 1:
        frame_num = getattr(gif_images[0], "n_frames", 1)
        duration = get_avg_duration(gif_images[0]) or 0.02
        frames = []
        for i in range(frame_num):
            current = []
            for image in images:
                if getattr(image, "is_animated", False):
                    image.seek(i)
                current.append(image.copy())
            frames.append(func([BuildImage(im) for im in current]).image)
        return save_gif(frames, duration)
    gif_infos = [(getattr(im, "n_frames", 1), get_avg_duration(im) or 0.02) for im in gif_images]
    target_duration = min(d for _, d in gif_infos)
    target_gif_idx = next(i for i, (_, d) in enumerate(gif_infos) if d == target_duration)
    target_frame_num = gif_infos[target_gif_idx][0]
    gif_infos.pop(target_gif_idx)
    frame_idxs, target_frame_idxs = get_aligned_gif_indexes(
        gif_infos, target_frame_num, target_duration, FrameAlignPolicy.extend_loop)
    frame_idxs.insert(target_gif_idx, target_frame_idxs)
    frames = []
    for i in range(len(target_frame_idxs)):
        current, gif_idx = [], 0
        for image in images:
            if getattr(image, "is_animated", False):
                image.seek(frame_idxs[gif_idx][i])
                gif_idx += 1
            current.append(image.copy())
        frames.append(func([BuildImage(im) for im in current]).image)
    return save_gif(frames, target_duration)


def make_jpg_or_gif(imgs, func):
    if all(not getattr(img.image, "is_animated", False) for img in imgs):
        return func(imgs).save_jpg()
    return merge_gif(imgs, func)


def make_png_or_gif(imgs, func):
    if all(not getattr(img.image, "is_animated", False) for img in imgs):
        return func(imgs).save_png()
    return merge_gif(imgs, func)


def make_gif_or_combined_gif(imgs, maker, frame_num, duration,
                             frame_align=FrameAlignPolicy.no_extend):
    """静图输入时按 maker(第几帧) 生成 frame_num 帧；带动图输入时各动图按时间对齐后再套用 maker。"""
    images = [img.image for img in imgs]
    if all(not getattr(im, "is_animated", False) for im in images):
        return save_gif([maker(i)(imgs).image for i in range(frame_num)], duration)
    gif_infos = [(getattr(im, "n_frames", 1), get_avg_duration(im)) for im in images
                 if getattr(im, "is_animated", False)]
    frame_idxs_input, frame_idxs_target = get_aligned_gif_indexes(gif_infos, frame_num, duration, frame_align)
    frames = []
    for i, idx in enumerate(frame_idxs_target):
        current, gif_idx = [], 0
        for image in images:
            if getattr(image, "is_animated", False):
                image.seek(frame_idxs_input[gif_idx][i])
                gif_idx += 1
            current.append(image.copy())
        frames.append(maker(idx)([BuildImage(im) for im in current]).image)
    return save_gif(frames, duration)


# --------------------------------------------------------------------------
# Gradient：官方 pil_utils.gradient 的线性渐变
# --------------------------------------------------------------------------

class ColorStop:
    """渐变色标：stop 为 0~1 的位置（旧写法 position 同样可用）。"""

    def __init__(self, stop, color):
        self.stop = float(stop)
        self.color = tuple(color) if isinstance(color, (tuple, list)) else color

    position = property(lambda self: self.stop, lambda self, value: setattr(self, "stop", float(value)))

    def __lt__(self, other):
        return self.stop < other.stop


class Gradient:
    """渐变基类（与官方 pil_utils.gradient 一致）。"""

    def __init__(self, color_stops=None):
        self.color_stops = sorted(color_stops or [])

    def add_color_stop(self, stop, color):
        self.color_stops.append(ColorStop(stop, color))
        self.color_stops.sort()
        return self

    def create_image(self, size=None, **kwargs):
        raise NotImplementedError

    def create_paint(self):
        raise NotImplementedError


class LinearGradient(Gradient):
    """沿 (x0, y0) → (x1, y1) 的线性渐变，色标之间线性插值（与 skia 渐变一致）。"""

    def __init__(self, xy=None, color_stops=None, box=None, *args, **kwargs):
        self.xy = self.box = tuple(xy if xy is not None else box or (0, 0, 0, 0))
        self.color_stops = self.stops = sorted(color_stops or [])

    @property
    def _default_size(self):
        return (max(1, int(abs(self.box[2] - self.box[0])) or 1),
                max(1, int(abs(self.box[3] - self.box[1])) or 1))

    def _make_gradient_image(self, size):
        w, h = max(1, int(size[0])), max(1, int(size[1]))
        x0, y0, x1, y1 = (float(v) for v in self.box)
        dx, dy = x1 - x0, y1 - y0
        length2 = max(1e-6, dx * dx + dy * dy)
        stops = self.stops or [ColorStop(0.0, (0, 0, 0, 0))]
        positions = [stop.position for stop in stops]
        colors = []
        for stop in stops:
            color = stop.color
            if isinstance(color, str):
                color = ImageColor.getrgb(color)
            colors.append(tuple(color) if len(color) == 4 else tuple(color) + (255,))
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            # 逐像素投影到渐变方向后按色标插值；向量化，避免 Python 双重循环
            t = ((np.arange(w, dtype=np.float32)[None, :] - x0) * dx
                 + (np.arange(h, dtype=np.float32)[:, None] - y0) * dy) / length2
            t.clip(0.0, 1.0, out=t)
            data = np.empty((h, w, 4), dtype=np.uint8)
            for channel in range(4):
                band = np.interp(t, positions, [color[channel] for color in colors])
                data[..., channel] = band.round().clip(0, 255).astype(np.uint8)
            return Image.fromarray(data, "RGBA")
        image = Image.new("RGBA", (w, h))
        pixels = image.load()
        for yy in range(h):
            for xx in range(w):
                t = min(1.0, max(0.0, ((xx - x0) * dx + (yy - y0) * dy) / length2))
                index = 0
                for i in range(1, len(stops)):
                    if stops[i].position <= t:
                        index = i
                lower, upper = stops[index], stops[min(index + 1, len(stops) - 1)]
                span = upper.position - lower.position
                ratio = (t - lower.position) / span if span > 0 else 0.0
                pixels[xx, yy] = tuple(
                    int(round(a + (b - a) * ratio)) for a, b in zip(colors[index], colors[min(index + 1, len(colors) - 1)])
                )
        return image

    def create_image(self, size=None, **kwargs):
        return self._make_gradient_image(size if size is not None else self._default_size)

    def create_paint(self):
        def paint(size_xy=None, **kwargs):
            return self._make_gradient_image(size_xy if size_xy is not None else self._default_size)
        return paint


# --------------------------------------------------------------------------
# Text2Image：对应官方 pil_utils 0.2.x —— 段落 → 折行 → 对齐 → 绘制
# --------------------------------------------------------------------------

_ATOM_RE = re.compile(r"[A-Za-z0-9_]+(?:['’\-][A-Za-z0-9_]+)*|\s+|.", re.S)
_BBCODE_RE = re.compile(r"\[(/?)([a-zA-Z]+)(?:=([^\]]*))?\]")
_BBCODE_TAGS = ("align", "color", "stroke", "font", "size", "b", "i", "u", "del")


def _is_ignorable(char):
    """零宽字符（连接符、变体选择符等）：不占位，也不该当成缺字。"""
    code = ord(char)
    return (code in (0xAD, 0x200B, 0x200C, 0x200D, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0xFEFF)
            or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF)


def _families(*values):
    """字体参数统一成字符串列表：单个名称、列表、None 都可以。"""
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            return [value] if value.strip() else []
        return [str(v) for v in value]
    return []


def _style_flags(*styles):
    """font_style="bold_italic"、旧版 style / weight="bold" 等，统一成 (是否加粗, 是否斜体)。"""
    name = " ".join(s.lower() for s in styles if isinstance(s, str))
    return "bold" in name or "heavy" in name, "italic" in name or "oblique" in name


def _font_size(font):
    return getattr(font, "size", 16) or 16


class _TextRun:
    """样式相同的一段文字。"""

    def __init__(self, text, font, fallback, fill="black", stroke_width=0, stroke_fill=None,
                 bold=False, italic=False, underline=False, strike=False):
        self.text = text
        self.font = font
        self.fallback = fallback
        self.fill = fill
        self.stroke_width = stroke_width
        self.stroke_fill = stroke_fill
        self.bold = bold
        self.italic = italic
        self.underline = underline
        self.strike = strike
        self._picked = {}           # 首选字体缺的字 -> 实际使用的字体
        self._chain = None

    def _fallback_fonts(self):
        if self._chain is None:
            size = _font_size(self.font)
            self._chain = [f for f in (_try_load(p, size) for p in self.fallback) if f is not None]
        return self._chain

    def shape(self, text=None):
        """把文字切成 [(字体, 片段)]：首选字体缺的字依次改用后备字体。"""
        out = []
        for char in self.text if text is None else text:
            if _is_ignorable(char):
                continue
            font = self.font
            if not _has_glyph(font, char):
                font = self._picked.get(char)
                if font is None:
                    font = next((f for f in self._fallback_fonts() if _has_glyph(f, char)), self.font)
                    self._picked[char] = font
            if out and out[-1][0] is font:
                out[-1][1] += char
            else:
                out.append([font, char])
        return out


def _make_run(text, size, families=(), fallback=(), fill="black", stroke_width=0, stroke_fill=None,
              bold=False, italic=False, underline=False, strike=False):
    path, bold, italic = _pick_font(families, bold, italic)
    chain = _fallback_chain(families, fallback)
    font = _try_load(path, size)
    if font is None:
        font = next((f for f in (_try_load(p, size) for p in chain) if f is not None), None)
    if font is None:
        font = ImageFont.load_default(max(1, int(size)))
    return _TextRun(text, font, chain, fill, stroke_width, stroke_fill, bold, italic, underline, strike)


class _Paragraph:
    """对齐方式一致的一个段落；文字里的 "\\n" 表示换行。"""

    def __init__(self, align="left"):
        self.align = align if align in ("left", "center", "right") else "left"
        self.runs = []
        self.width = None         # 排版宽度；None 表示不限宽（不折行）
        self._lines = None

    def wrap(self, width):
        self.width = width
        self._lines = None
        return self

    @property
    def lines(self):
        if self._lines is None:
            self._lines = _layout(self)
        return self._lines

    @property
    def longest_line(self):
        return max((line["width"] for line in self.lines), default=0)

    @property
    def height(self):
        return sum(line["ascent"] + line["descent"] for line in self.lines)


def _layout(para):
    rows, current = [], []
    for run in para.runs:
        for i, piece in enumerate(run.text.split("\n")):
            if i:
                rows.append(current)
                current = []
            current.extend((run, font, text) for font, text in run.shape(piece))
    rows.append(current)
    if para.width is not None:
        rows = _wrap_rows(rows, para.width)
    lines = []
    for row in rows:
        ascent = descent = 0
        for _, font, _ in row:
            up, down = _metrics(font)
            ascent, descent = max(ascent, up), max(descent, down)
        if not row and para.runs:               # 空行的高度按段落里第一个字体算
            ascent, descent = _metrics(para.runs[0].font)
        lines.append({"chunks": row, "width": sum(font.getlength(text) for _, font, text in row),
                      "ascent": ascent, "descent": descent})
    return lines


def _wrap_rows(rows, width):
    """折行：CJK 逐字可断，拉丁单词和数字串整体保留；整词都放不下时才按字符硬切。"""
    out = []
    for row in rows:
        atoms = [(run, font, m.group(0)) for run, font, text in row for m in _ATOM_RE.finditer(text)]
        line, pending, line_w, pending_w = [], [], 0.0, 0.0
        for run, font, atom in atoms:
            w = font.getlength(atom)
            if atom.isspace():
                pending.append((run, font, atom))
                pending_w += w
                continue
            if line and line_w + pending_w + w > width:
                out.append(line)                  # 换行，行尾空白丢掉
                line, line_w, pending, pending_w = [], 0.0, [], 0.0
            if w > width:
                for char in atom:                 # 单个单词就超宽
                    cw = font.getlength(char)
                    if line and line_w + cw > width:
                        out.append(line)
                        line, line_w = [], 0.0
                    line.append((run, font, char))
                    line_w += cw
                pending, pending_w = [], 0.0
                continue
            line.extend(pending)
            line_w += pending_w
            pending, pending_w = [], 0.0
            line.append((run, font, atom))
            line_w += w
        out.append(line)
    return out


def _shear(mask, baseline):
    """斜体：以基线为轴，把上方向右错切 12°。"""
    k = math.tan(math.radians(12))
    return mask.transform(mask.size, Image.AFFINE, (1, k, -k * baseline, 0, 1, 0),
                          resample=Image.BILINEAR, fillcolor=0)


def _text_mask(size, pos, text, font, stroke_w, extra, italic, anchor):
    """把一段文字画成蒙版：stroke_w > 0 时连同描边一起实心，否则按 extra 合成加粗。"""
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).text(pos, text, font=font, anchor=anchor, fill=255,
                              stroke_width=stroke_w or extra, stroke_fill=255)
    return _shear(mask, pos[1]) if italic else mask


def _draw_chunk(image, font, text, x, baseline, run):
    """按基线画一段文字，返回这段文字的宽度。"""
    advance = font.getlength(text)
    if not text:
        return advance
    size = _font_size(font)
    pos = (int(round(x)), int(round(baseline)))
    extra = max(1, round(size * 0.03)) if run.bold else 0      # 没有粗体字重时用描边加粗
    stroke = float(run.stroke_width or 0)
    outline_w = max(1, round(stroke)) if stroke >= 0.5 else 0
    has_outline = run.stroke_fill is not None and outline_w > 0
    anchor = None if not isinstance(font, ImageFont.FreeTypeFont) else "ls"
    if anchor is None:
        pos = (pos[0], pos[1] - _metrics(font)[0])
    if callable(run.fill) or run.italic:
        # 渐变填充、斜体都要经过蒙版
        if has_outline:
            mask = _text_mask(image.size, pos, text, font, outline_w + extra, 0, run.italic, anchor)
            image.paste(_solid(image, run.stroke_fill), (0, 0), mask)
        mask = _text_mask(image.size, pos, text, font, 0, extra, run.italic, anchor)
        if callable(run.fill):
            gradient = _gradient(run.fill, image.size)
            if gradient is None:
                return advance
            gradient = gradient.copy()
            gradient.putalpha(ImageChops.multiply(gradient.getchannel("A"), mask))
            image.paste(gradient, (0, 0), gradient)
        else:
            image.paste(_solid(image, run.fill), (0, 0), mask)
    else:
        draw = ImageDraw.Draw(image)
        if has_outline:
            draw.text(pos, text, font=font, anchor=anchor, fill=_color(run.stroke_fill),
                      stroke_width=outline_w + extra, stroke_fill=_color(run.stroke_fill))
        draw.text(pos, text, font=font, anchor=anchor, fill=_color(run.fill),
                  stroke_width=extra, stroke_fill=_color(run.fill))
    if run.underline or run.strike:
        draw = ImageDraw.Draw(image)
        color = (255, 255, 255, 255) if callable(run.fill) else _color(run.fill)
        thick = max(1, round(size * 0.075))
        x1 = max(pos[0], int(round(x + advance)) - 1)
        for enabled, offset in ((run.underline, 0.12), (run.strike, -0.3)):
            if enabled:
                y = pos[1] + round(size * offset)
                draw.rectangle((pos[0], y, x1, y + thick - 1), fill=color)
    return advance


def _solid(image, color):
    """整张图大小的纯色图层，用来透过蒙版上色。"""
    value = (255, 255, 255, 255) if callable(color) else _color(color)
    return Image.new("RGBA", image.size, value)


def _gradient(fill, size):
    """fill 是可调用对象（渐变 paint）时生成一张同尺寸的渐变图。"""
    try:
        gradient = fill(size)
    except Exception:  # noqa: BLE001
        return None
    return gradient.convert("RGBA") if isinstance(gradient, Image.Image) else None


def _paint(para, image, x, y):
    """把段落画到 image 上，(x, y) 为段落左上角；返回段落高度。"""
    top = float(y)
    for line in para.lines:
        baseline = top + line["ascent"]
        left = float(x)
        if para.width is not None:
            if para.align == "center":
                left += (para.width - line["width"]) / 2
            elif para.align == "right":
                left += para.width - line["width"]
        cursor = left
        for run, font, text in line["chunks"]:
            cursor += _draw_chunk(image, font, text, cursor, baseline, run)
        top += line["ascent"] + line["descent"]
    return top - float(y)


class Text2Image:
    """对应官方 pil_utils.Text2Image：若干段落，可折行、量尺寸、转成图片或画到已有图片上。"""

    def __init__(self, paragraphs=None, *args, **kwargs):
        if isinstance(paragraphs, list):
            self.paragraphs = paragraphs
        else:       # 兼容直接写 Text2Image("文字", 字号) 的旧用法
            self.paragraphs = Text2Image.from_text(
                "" if paragraphs is None else paragraphs, *(args or (20,)), **kwargs).paragraphs

    @classmethod
    def from_text(cls, text, font_size, *, font_style="normal", fill="black", align="left", stroke_width=0,
                  stroke_fill=None, font_families=None, fallback_fonts_families=None,
                  style=None, weight=None, fontname=None, fallback_fonts=None, **kwargs):
        """整段一种样式。stroke_width 与 stroke_fill 同时给出才描边（与官方一致）。"""
        families = _families(font_families, fontname)
        fallback = _families(fallback_fonts_families, fallback_fonts)
        bold, italic = _style_flags(font_style, style, weight)
        stroke = float(stroke_width or 0) if stroke_width and stroke_fill is not None else 0
        para = _Paragraph(align)
        for i, line in enumerate(str(text).split("\n")):
            if i:
                para.runs.append(_make_run("\n", font_size, families, fallback))
            para.runs.append(_make_run(line, font_size, families, fallback, fill, stroke, stroke_fill, bold, italic))
        return cls([para])

    @classmethod
    def from_bbcode_text(cls, text, font_size, *, fill="black", align="left", stroke_ratio=0.02, stroke_fill=None,
                         font_families=None, fallback_fonts_families=None,
                         fontname=None, fallback_fonts=None, **kwargs):
        """带 BBCode 的富文本，支持的标签与官方一致：
        [align=left|center|right] [color=…] [stroke=…] [font=…] [size=…] [b] [i] [u] [del]。
        """
        families = _families(font_families, fontname)
        fallback = _families(fallback_fonts_families, fallback_fonts)
        text = str(text)
        state = {tag: [] for tag in _BBCODE_TAGS}
        paragraphs = []

        def emit(segment):
            text_align = state["align"][-1] if state["align"] else align
            para = paragraphs[-1] if paragraphs and paragraphs[-1].align == text_align else None
            if para is None:
                para = _Paragraph(text_align)
                paragraphs.append(para)
            size = state["size"][-1] if state["size"] else font_size
            stroke = state["stroke"][-1] if state["stroke"] else stroke_fill
            for i, line in enumerate(segment.split("\n")):
                if i:
                    para.runs.append(_make_run("\n", size, families, fallback))
                para.runs.append(_make_run(
                    line, size, (state["font"][-1:]+families) if state["font"] else families, fallback,
                    state["color"][-1] if state["color"] else fill,
                    float(size) * float(stroke_ratio or 0) if stroke is not None and stroke_ratio else 0,
                    stroke, bool(state["b"]), bool(state["i"]), bool(state["u"]), bool(state["del"])))

        pos = 0
        for match in _BBCODE_RE.finditer(text):
            if match.start() > pos:
                emit(text[pos:match.start()])
            closing, tag, option = match.group(1) == "/", match.group(2).lower(), match.group(3)
            pos = match.end()
            if tag not in state:
                emit(match.group(0))            # 不认识的标签当普通文字
                continue
            if closing:
                if option is None and state[tag]:
                    state[tag].pop()
                continue
            valid = (option is not None) if tag in ("align", "color", "stroke", "font", "size") else option is None
            if tag == "align":
                valid = valid and option in ("left", "center", "right")
            elif tag == "size":
                valid = valid and option.isascii() and option.isdigit() and int(option) > 0
            if not valid:
                continue
            state[tag].append(int(option) if tag == "size" else (option if option is not None else True))
        if pos < len(text):
            emit(text[pos:])
        return cls(paragraphs or [_Paragraph(align)])

    @property
    def longest_line(self):
        return max((para.longest_line for para in self.paragraphs), default=0)

    @property
    def height(self):
        return sum(para.height for para in self.paragraphs)

    width = longest_line          # 旧兼容层的叫法，保留

    def wrap(self, width):
        """按宽度重新排版；各行的对齐以这个宽度为准。"""
        for para in self.paragraphs:
            para.wrap(width)
        return self

    def to_image(self, max_width=None, bg_color=None, padding=(0, 0), **kwargs):
        """转成 RGBA 图片。max_width 不给时取最长行的宽度；padding 可为 (宽, 高) 或 (左, 上, 右, 下)。"""
        if max_width is not None and not isinstance(max_width, (int, float)):
            bg_color, max_width = bg_color or max_width, None      # 旧写法按位置传了 bg_color
        padding = 0 if padding is None else padding
        padding = (padding, padding) if isinstance(padding, (int, float)) else tuple(padding)
        sides = (padding * 2)[:4] if len(padding) <= 2 else padding + (0,) * (4 - len(padding))
        if not max_width:
            max_width = math.ceil(self.longest_line)
        self.wrap(max_width)
        image = Image.new("RGBA", (max(1, int(max_width) + sides[0] + sides[2]),
                                   max(1, math.ceil(self.height) + sides[1] + sides[3])),
                          _color(bg_color) if bg_color else (0, 0, 0, 0))
        y = float(sides[1])
        for para in self.paragraphs:
            y += _paint(para, image, float(sides[0]), y)
        return image

    def draw_on_image(self, img, pos, max_width=None, **kwargs):
        """画到已有图片上，(x, y) 是文字块左上角。"""
        pos = kwargs.get("position", pos)
        if not max_width:
            max_width = math.ceil(self.longest_line)
        self.wrap(max_width)
        target = img.image if isinstance(img, BuildImage) else img
        base = target if target.mode == "RGBA" else target.convert("RGBA")   # 其他颜色模式先转到 RGBA 上画
        y = float(pos[1])
        for para in self.paragraphs:
            y += _paint(para, base, float(pos[0]), y)
        if base is not target:
            converted = base.convert(target.mode)
            if converted.mode == target.mode:
                target.im = converted.im.copy()
            else:
                target.paste(converted, (0, 0))
        return self


def text2image(text, *, font_size=30, max_width=None, bg_color="white", padding=(10, 10), **kwargs):
    """文字转图片，支持少量 BBCode（见 Text2Image.from_bbcode_text）。"""
    return Text2Image.from_bbcode_text(text, font_size, **kwargs).to_image(max_width, bg_color, padding)

def _is_stub(mod):
    """兼容层注入的模块没有 __spec__，真实包一定有。"""
    return getattr(mod, "__spec__", None) is None


def _module(name, optional=False):
    """注入（或取回已有的）兼容模块。

    optional=True 仅在本机没有真实包时才注入：已安装的 cv2 / dateparser / skia 等不能被桩覆盖，
    否则生成过 meme 之后，其他插件再 import 到的会是没有完整接口的桩。
    """
    mod = sys.modules.get(name)
    if optional and mod is not None and _is_stub(mod):
        sys.modules.pop(name, None)      # 旧版兼容层留下的桩，重新判断一次
        mod = None
    if mod is None and optional and name not in sys.modules:
        try:
            if importlib.util.find_spec(name) is not None:
                return None
        except (ImportError, ValueError):
            pass
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    elif optional and not _is_stub(mod):
        return None
    return mod


_REGISTRY = {}
_CAPTURE = None     # load_meme 执行定义文件期间暂存该文件注册的条目


def _wants_user_infos(function):
    """meme 函数是否声明了第 4 个参数 user_infos。

    按参数名判断而不是数参数个数：个别表情在第 4 个位置放的是自己的参数。
    """
    try:
        params = list(inspect.signature(function).parameters.values())
    except (TypeError, ValueError):
        return False
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return any(p.kind == p.VAR_POSITIONAL for p in params) or (
        len(positional) >= 4 and positional[3].name == "user_infos"
    )


def add_meme(key, function, *, min_images=0, max_images=0, min_texts=0, max_texts=0,
             default_texts=None, args_type=None, keywords=None, shortcuts=None,
             tags=None, date_created=None, date_modified=None):
    args_model = args_type.args_model() if args_type is not None and hasattr(args_type, "args_model") else None
    entry = {
        "key": key, "function": function, "min_images": min_images, "max_images": max_images,
        "min_texts": min_texts, "max_texts": max_texts, "default_texts": default_texts or [],
        "args_type": args_type, "args_model": args_model, "keywords": keywords or [], "shortcuts": shortcuts or [],
        "tags": tags or set(), "wants_user_infos": _wants_user_infos(function),
    }
    _REGISTRY[key] = entry
    if _CAPTURE is not None:
        _CAPTURE.append(entry)


def get_meme(key):
    return _REGISTRY.get(key)


def get_memes():
    return list(_REGISTRY.values())


def get_meme_keys():
    return list(_REGISTRY)


_installed = False


def install():
    """注入 pil_utils / meme_generator 兼容模块；可重复调用。"""
    global _installed
    if _installed:
        return

    install_font_patch()

    pil_utils = _module("pil_utils")
    pil_utils.BuildImage = BuildImage
    pil_utils.Text2Image = Text2Image
    pil_utils.text2image = text2image
    pil_utils.__path__ = []

    # pil_utils.typing 里只有类型别名，表情在参数注解里引用它们，给个占位即可
    typing = _module("pil_utils.typing")
    for name in ("ModeType", "ColorType", "PosTypeFloat", "PosTypeInt", "XYType", "BoxType", "PointsType",
                 "DistortType", "SizeType", "HAlignType", "VAlignType", "DirectionType", "FontStyle",
                 "SkiaParagraph", "SkiaTextAlign", "SkiaFontStyle", "SkiaPaint", "Transpose"):
        setattr(typing, name, object)

    gradient = _module("pil_utils.gradient")
    gradient.ColorStop = ColorStop
    gradient.Gradient = Gradient
    gradient.LinearGradient = LinearGradient

    mg = _module("meme_generator")
    mg.__path__ = []
    mg.__version__ = "0.1.14"
    for name in ("add_meme", "MemeArgsModel", "MemeArgsType", "MemeParamsType", "Meme", "ParserArg", "ParserOption",
                 "CommandShortcut", "UserInfo", "get_meme", "get_memes", "get_meme_keys", "load_meme", "load_memes"):
        setattr(mg, name, globals()[name])

    utils = _module("meme_generator.utils")
    for name in ("save_gif", "merge_gif", "make_jpg_or_gif", "make_png_or_gif", "make_gif_or_combined_gif",
                 "FrameAlignPolicy", "Maker", "GifMaker", "get_avg_duration", "split_gif", "get_aligned_gif_indexes",
                 "run_sync", "is_coroutine_callable"):
        setattr(utils, name, globals()[name])

    def translate(text, lang_from="auto", lang_to="zh", *args, **kwargs):
        """没有翻译服务：原样返回，布局参数照常有效。"""
        return str(text)

    def random_text(length=None, *args, **kwargs):
        """与官方一致：随机返回一个常见的中文占位名。给了 length 时返回对应长度的随机字母数字。"""
        if length:
            return "".join(random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
                           for _ in range(int(length)))
        return random.choice(["刘一", "陈二", "张三", "李四", "王五", "赵六", "孙七", "周八", "吴九", "郑十"])

    def random_image(*args, **kwargs):
        """官方从自带素材里随机取一张 emoji 图；这里没有素材，给一张随机颜色的圆点占位图。"""
        image = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        ImageDraw.Draw(image).ellipse((8, 8, 120, 120), fill=tuple(random.randrange(80, 256) for _ in range(3)) + (255,))
        output = io.BytesIO()
        image.save(output, "PNG")
        return output.getvalue()

    class _SkiaValue:
        """skia 对象的占位：任何属性、调用都返回同类占位。"""

        def __init__(self, *args, **kwargs):
            pass

        def __getattr__(self, name):
            if name == "uniforms":
                return lambda *args, **kwargs: []
            return lambda *args, **kwargs: None

        def __iter__(self):
            return iter([])

        def __call__(self, *args, **kwargs):
            return _SkiaValue()

        @staticmethod
        def MakeWithCopy(data):
            return _SkiaValue()

        @staticmethod
        def MakeForShader(code):
            return _SkiaValue()

        def makeShader(self, *args, **kwargs):
            return _SkiaValue()

        def makeImageSnapshot(self):
            return Image.new("RGBA", (1, 1))

    def from_skia_image(skia_image, **kwargs):
        # 兼容层无 skia：meme 拿到的对象本身就是 PIL 图或占位
        if isinstance(skia_image, Image.Image):
            return skia_image
        return Image.new("RGBA", (1, 1))

    def to_skia_image(pil_image, **kwargs):
        class _SkiaImageWrapper:
            def __init__(self, img):
                self._img = img

            def makeShader(self, *args, **kwargs):
                return _SkiaValue()

            def __getattr__(self, name):
                return getattr(self._img, name)
        return _SkiaImageWrapper(pil_image)

    def new_skia_surface(size, **kwargs):
        class _Surface:
            def getCanvas(self):
                class _Canvas:
                    def drawPaint(self, paint):
                        pass

                    def drawImage(self, image, x=0, y=0):
                        pass
                return _Canvas()

            def makeImageSnapshot(self):
                return Image.new("RGBA", (int(size[0]), int(size[1])), (0, 0, 0, 0))
        return _Surface()

    def skia_sampling_options(**kwargs):
        return _SkiaValue()

    utils.translate = translate
    utils.random_text = random_text
    utils.random_image = random_image
    utils.from_skia_image = from_skia_image
    utils.to_skia_image = to_skia_image
    utils.new_skia_surface = new_skia_surface
    utils.skia_sampling_options = skia_sampling_options

    exception = _module("meme_generator.exception")
    exception.TextOverLength = TextOverLength
    exception.MemeFeedback = MemeFeedback
    exception.TextOrNameNotEnough = TextOrNameNotEnough

    tags = _module("meme_generator.tags")
    tags.MemeTags = MemeTags

    arclet = _module("arclet")
    arclet.__path__ = []
    alconna = _module("arclet.alconna")
    def store_value(value):
        return ("store_value", value)
    def store_true(**kwargs):
        return ("store_true", True)
    def store_false(**kwargs):
        return ("store_false", False)
    alconna.store_value = store_value
    alconna.store_true = store_true
    alconna.store_false = store_false

    # skia / cv2 / dateparser 仅在未安装时才提供桩；qrcode 同理
    skia = _module("skia", optional=True)
    if skia is not None:
        class _SkiaModule(types.ModuleType):
            def __getattr__(self, name):
                return _SkiaValue
        skia = _SkiaModule("skia")
        skia.RuntimeEffect = _SkiaValue
        skia.Data = _SkiaValue
        skia.Paint = _SkiaValue
        sys.modules["skia"] = skia

    cv2 = _module("cv2", optional=True)
    if cv2 is not None:
        def _filter2d(src, ddepth, kernel):
            try:
                import numpy as np
                from PIL import Image as _Image, ImageFilter as _ImageFilter
                filt = _ImageFilter.Kernel((kernel.shape[1], kernel.shape[0]), kernel.flatten().tolist(), scale=1)
                return np.asarray(_Image.fromarray(src).filter(filt))
            except Exception:
                return src
        cv2.filter2D = _filter2d

    dateparser = _module("dateparser", optional=True)
    if dateparser is not None:
        def _parse_date(value):
            try:
                from datetime import datetime
                return datetime.fromisoformat(str(value).strip())
            except Exception:
                return None
        dateparser.parse = _parse_date

    qrcode = _module("qrcode", optional=True)
    if qrcode is not None:
        class _QRCodeStub:
            def __init__(self, *args, **kwargs):
                pass
            def add_data(self, data):
                pass
            def make(self, fit=True):
                pass
            def make_image(self, **kwargs):
                return Image.new("L", (200, 200), 255)
        qrcode.__path__ = []
        qrcode.QRCode = _QRCodeStub
        qrcode.ERROR_CORRECT_Q = 1
        qrimg = _module("qrcode.image")
        qrimg.__path__ = []
        qrcode.image = qrimg
        qrpil = _module("qrcode.image.pil")
        qrpil.PilImage = object
        qrimg.pil = qrpil

    _installed = True


_LOAD_LOCK = threading.Lock()
_LOADED = OrderedDict()    # (路径, mtime_ns, 大小) -> 该文件注册的条目列表
_LOADED_MAX = 64           # 全部 1022 个表情用过之后常驻约 88 MB，小内存机器上只留最近用过的


def clear_cache():
    """丢弃已加载的 meme 定义缓存（meme刷新时调用，资源文件改动后可重新读取）。"""
    with _LOAD_LOCK:
        _LOADED.clear()
        _REGISTRY.clear()


def _exec_meme(path):
    """以兼容依赖执行一个 meme 定义文件，返回它注册的条目列表（可能为空）。"""
    global _CAPTURE
    unique = "_meme_" + str(abs(hash(str(path))))
    spec = importlib.util.spec_from_file_location(unique, path)
    if spec is None or spec.loader is None:
        return []
    module = importlib.util.module_from_spec(spec)
    sys.modules[unique] = module
    _CAPTURE = []
    try:
        spec.loader.exec_module(module)
    finally:
        captured, _CAPTURE = _CAPTURE, None
        sys.modules.pop(unique, None)
    return captured


def load_meme(path, prefer_key=None):
    """加载一个 meme 定义文件并返回其注册条目（含 function）；同一文件按 mtime/大小缓存。

    prefer_key 为静态扫描到的 key：同一文件注册多个条目、或与别的文件重名时优先返回它。
    不再比较加载前后的注册表差异，重名 key 不会被误判为「未注册」。
    """
    install()
    path = Path(path)
    try:
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (str(path), None, None)
    with _LOAD_LOCK:
        entries = _LOADED.get(stamp)
        if entries is None:
            entries = _exec_meme(path)
            _LOADED[stamp] = entries
            while len(_LOADED) > _LOADED_MAX:
                _, expired = _LOADED.popitem(last=False)
                # 注册表同步淘汰，否则条目里的函数会一直拽着模块级数据不放
                for entry in expired:
                    if _REGISTRY.get(entry["key"]) is entry:
                        del _REGISTRY[entry["key"]]
        else:
            _LOADED.move_to_end(stamp)
    for entry in entries:
        if entry["key"] == prefer_key:
            return entry
    return entries[0] if entries else None


def load_memes(directory):
    """加载目录下一层的全部表情定义（每个子目录一个 __init__.py），返回注册的条目。"""
    loaded = []
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name, "__init__.py")
        if os.path.isfile(path):
            entry = load_meme(path)
            if entry is not None:
                loaded.append(entry)
    return loaded


_INPUT_MAX_SIDE = 1600     # 输入静图最长边上限：小内存机器扛不住 4K 原图，表情本身也用不到这么高
_INPUT_MAX_FRAMES = 300    # 动图输入最多保留这么多帧（Pillow 按帧惰性解码，帧数本身不太占内存）
_INPUT_MAX_PIXELS = 40_000_000   # 动图总像素（帧数 × 宽 × 高）上限，约 160 MB 的 RGBA


def _load_input(source):
    """解码输入图片（bytes / 路径 / 文件对象）并包装成 BuildImage。

    静图超过 _INPUT_MAX_SIDE 的先缩小（JPEG 可以在解码阶段就降采样）；动图保留动画，与官方一致。
    帧数或总像素超出上限的动图只取当前帧当静图，避免小内存机器被一张大 GIF 撑爆。
    """
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(bytes(source))
    image = Image.open(source)
    if image.format == "JPEG":
        try:
            image.draft("RGB", (_INPUT_MAX_SIDE, _INPUT_MAX_SIDE))
        except Exception:  # noqa: BLE001 - 个别 JPEG 的 draft 会失败，退回完整解码
            pass
    image.load()
    frames = getattr(image, "n_frames", 1) if getattr(image, "is_animated", False) else 1
    if frames > 1 and frames <= _INPUT_MAX_FRAMES and image.width * image.height * frames <= _INPUT_MAX_PIXELS:
        # Pillow 对动图按帧惰性解码：数据来源的对象要跟着图片一起活着，否则翻页时文件已被回收
        try:
            image._meme_source = source
        except AttributeError:
            pass
        return BuildImage(image)
    if max(image.size) > _INPUT_MAX_SIDE:
        ratio = _INPUT_MAX_SIDE / max(image.size)
        image = image.resize((max(1, round(image.width * ratio)), max(1, round(image.height * ratio))), Image.LANCZOS)
    # 静图统一转成 RGBA；超出上限的动图走到这里时 convert 只取当前帧，也就是降级成静图
    return BuildImage(image.convert("RGBA"))


def generate(meme, images=None, texts=None, args=None, user_infos=None):
    """按注册条目（或 key）生成表情，返回 BytesIO；图片可为 bytes/路径/BuildImage。

    传入 load_meme 返回的条目时直接调用条目里的函数，同名 key 之间不会互相覆盖。
    user_infos 为发送者与被 @ 者的信息列表，meme 用它取昵称。
    """
    install()
    if isinstance(meme, str):
        meme = get_meme(meme)
    if not meme:
        raise KeyError(f"未注册的 meme：{meme}")
    key = meme["key"]
    imgs = []
    for item in images or []:
        if isinstance(item, BuildImage):
            imgs.append(item)
        elif isinstance(item, Image.Image):
            imgs.append(BuildImage(item))
        else:
            imgs.append(_load_input(item))
    args_type = meme.get("args_type")
    if args_type is not None and hasattr(args_type, "args_model"):
        params = args_type.args_model()
    else:
        params = MemeArgsModel()
    if args:
        for k, v in args.items():
            setattr(params, k, v)
    infos = list(user_infos) if user_infos is not None else []
    params.user_infos = infos
    texts = [t for t in (texts or []) if t]
    if len(imgs) < meme["min_images"] or len(imgs) > (meme["max_images"] or 10**6):
        raise ValueError(f"{key} 需要 {meme['min_images']}-{meme['max_images']} 张图，收到 {len(imgs)} 张")
    if len(texts) < meme["min_texts"]:
        texts += list(meme["default_texts"][: meme["min_texts"] - len(texts)])
    if len(texts) < meme["min_texts"] and not infos:
        raise ValueError(f"{key} 需要提供 {meme['min_texts']} 段文字")
    if meme.get("wants_user_infos"):
        result = meme["function"](imgs, texts, params, infos)
    else:
        result = meme["function"](imgs, texts, params)
    if inspect.isawaitable(result):        # async 表情（官方支持在表情里 await run_sync）
        result = asyncio.run(result)
    return result

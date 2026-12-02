# -*- coding: utf-8 -*-
"""单文件内置依赖工具：用项目已有的 Pillow/numpy 顶替 meme-generator 依赖链。

目标：不 pip 安装任何包、不依赖外部 meme-generator 服务。通过在本文件内实现
``pil_utils.BuildImage`` 与 ``meme_generator.*`` 的最小 API，并注入 sys.modules，
让 data/pictures/giftoolbox/memes 里的原生 meme 定义可直接 import 与执行。

覆盖的 API 来自实测清单：BuildImage.open/new/resize/circle/paste/convert/copy/
rotate/crop/square/resize_canvas/perspective/draw_text/save_jpg/save_png/image/
width/height/size；meme_generator 的 add_meme/MemeArgsModel/MemeArgsType/ParserArg/
ParserOption/CommandShortcut、utils 的 save_gif/make_*/FrameAlignPolicy/Maker、
exception 的 TextOverLength/MemeFeedback、tags 的 MemeTags。

未提供官方 skia 的逐像素字体排版；draw_text 用 Pillow 实现自动换行、字号自适应、
对齐与描边，覆盖 meme 定义里实际使用的参数组合。

用法：
    from .service.meme_deps import install
    install()                       # 注入兼容模块（幂等）
    from .service.meme_deps import load_meme, get_meme
    meme = load_meme(".../__init__.py")
    result = meme(images=[bytes], texts=["..."], args={})   # BytesIO
"""
import importlib.util
import io
import math
import random
import sys
import types
from enum import Enum
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "data/pictures/giftoolbox/fonts/NotoSansSC-Regular.ttf",
]


def _font(size, families=None):
    paths = []
    for family in (families or []):
        paths.append(f"data/pictures/giftoolbox/fonts/{family}.ttf")
        paths.append(f"data/pictures/giftoolbox/fonts/{family}.otf")
    paths += _FONT_CANDIDATES
    for path in paths:
        try:
            return ImageFont.truetype(str(path), max(1, int(size)))
        except OSError:
            continue
    return ImageFont.load_default(max(1, int(size)))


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


class BuildImage:
    """Pillow-backed subset of pil_utils.BuildImage."""

    def __init__(self, image_or_path, font_families=None):
        if isinstance(image_or_path, BuildImage):
            self.image = image_or_path.image.copy()
        elif isinstance(image_or_path, (str, Path)):
            self.image = Image.open(image_or_path).convert("RGBA")
        elif isinstance(image_or_path, Image.Image):
            self.image = image_or_path.copy()
        elif hasattr(image_or_path, "read"):
            self.image = Image.open(image_or_path).convert("RGBA")
        else:
            raise TypeError(f"不支持的图片输入：{type(image_or_path)}")
        self.font_families = list(font_families or [])

    @classmethod
    def open(cls, path, **kwargs):
        return cls(path, font_families=kwargs.get("font_families"))

    @classmethod
    def new(cls, mode, size, color=0, **kwargs):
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

    def copy(self):
        obj = BuildImage.__new__(BuildImage)
        obj.image = self.image.copy()
        obj.font_families = list(self.font_families)
        return obj

    def convert(self, mode, *args, **kwargs):
        obj = self.copy()
        obj.image = self.image.convert(mode, *args, **kwargs)
        return obj

    def resize(self, size, keep_ratio=False, **kwargs):
        if keep_ratio:
            w, h = size
            ratio = min(w / self.width, h / self.height)
            new = (max(1, int(self.width * ratio)), max(1, int(self.height * ratio)))
        else:
            new = tuple(int(v) for v in size)
        obj = self.copy()
        obj.image = self.image.resize(new, Image.LANCZOS)
        return obj

    def resize_canvas(self, size, **kwargs):
        obj = BuildImage.new("RGBA", size, (0, 0, 0, 0))
        obj.paste(self, ((size[0] - self.width) // 2, (size[1] - self.height) // 2), alpha=True)
        return obj

    def circle(self, **kwargs):
        obj = self.copy()
        mask = Image.new("L", self.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, self.width, self.height), fill=255)
        obj.image.putalpha(mask)
        return obj

    def square(self, **kwargs):
        side = min(self.size)
        left = (self.width - side) // 2
        top = (self.height - side) // 2
        obj = self.copy()
        obj.image = self.image.crop((left, top, left + side, top + side))
        return obj

    def paste(self, img, position, alpha=False, below=False, **kwargs):
        source = img.image if isinstance(img, BuildImage) else img
        x, y = (int(position[0]), int(position[1]))
        if below:
            canvas = Image.new("RGBA", self.image.size, (0, 0, 0, 0))
            canvas.paste(source, (x, y), source if alpha and source.mode == "RGBA" else None)
            canvas.paste(self.image, (0, 0), self.image)
            self.image = canvas
        else:
            mask = source if alpha and source.mode == "RGBA" else None
            self.image.paste(source, (x, y), mask)
        return self

    def crop(self, box, **kwargs):
        obj = self.copy()
        obj.image = self.image.crop(tuple(int(v) for v in box))
        return obj

    def rotate(self, angle, **kwargs):
        obj = self.copy()
        obj.image = self.image.rotate(angle, expand=True, resample=Image.BICUBIC)
        return obj

    def perspective(self, points, **kwargs):
        obj = self.copy()
        obj.image = self.image.transform(self.size, Image.PERSPECTIVE, tuple(points))
        return obj

    def filter(self, filt, **kwargs):
        obj = self.copy()
        obj.image = self.image.filter(filt)
        return obj

    def draw_rectangle(self, box, **kwargs):
        ImageDraw.Draw(self.image).rectangle(box, **kwargs)
        return self

    def _wrap_line(self, text, font, width):
        lines, current = [], ""
        for char in text:
            if char == "\n":
                lines.append(current)
                current = ""
                continue
            trial = current + char
            if current and font.getlength(trial) > width:
                lines.append(current)
                current = char
            else:
                current = trial
        if current:
            lines.append(current)
        return lines or [""]

    def draw_text(self, box, text, *, fill=(0, 0, 0), max_fontsize=100, min_fontsize=10,
                  font_families=None, allow_wrap=True, lines_align="center",
                  stroke_fill=None, stroke_width=0, valign="center", halign=None, **kwargs):
        x1, y1, x2, y2 = [int(v) for v in box]
        width, height = max(1, x2 - x1), max(1, y2 - y1)
        families = font_families or self.font_families or []
        text = str(text)
        size = int(max_fontsize)
        while size >= int(min_fontsize):
            font = _font(size, families)
            lines = self._wrap_line(text, font, width) if allow_wrap else [text]
            line_h = int(size * 1.2)
            if len(lines) * line_h <= height and all(font.getlength(line) <= width for line in lines):
                break
            size -= 2
        else:
            size = max(1, int(min_fontsize))
            font = _font(size, families)
            lines = self._wrap_line(text, font, width) if allow_wrap else [text]
            line_h = int(size * 1.2)

        draw = ImageDraw.Draw(self.image)
        align = lines_align if lines_align != "letf" else "left"
        total_h = len(lines) * line_h
        y = y1 if valign == "top" else (y2 - total_h) // 2 if valign == "bottom" else y1 + (height - total_h) // 2
        for line in lines:
            line_w = font.getlength(line)
            x = x1 + max(0, (width - line_w) // 2) if align == "center" else x2 - line_w if align == "right" else x1
            if halign == "left":
                x = x1
            draw.text((x, y), line, font=font, fill=_color(fill),
                      stroke_width=int(stroke_width), stroke_fill=_color(stroke_fill))
            y += line_h
        return self

    def save_jpg(self, quality=95):
        output = io.BytesIO()
        self.image.convert("RGB").save(output, format="JPEG", quality=quality)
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


class MemeFeedback(Exception):
    pass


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


class MemeArgsModel:
    def __init__(self, **kwargs):
        self.user_infos = kwargs.get("user_infos", [])
        for key, value in kwargs.items():
            setattr(self, key, value)


class MemeArgsType:
    def __init__(self, args_model=None, args_examples=None, parser_options=None):
        self.args_model = args_model or MemeArgsModel
        self.args_examples = args_examples or []
        self.parser_options = parser_options or []


class _TagsMeta(type):
    def __getattr__(cls, name):
        return name


class MemeTags(metaclass=_TagsMeta):
    pass


class FrameAlignPolicy(Enum):
    no_extend = 0
    extend_first = 1
    extend_last = 2
    extend_loop = 3


Maker = object
GifMaker = object


def _split_frames(image):
    frames = []
    n = getattr(image, "n_frames", 1)
    for i in range(n):
        image.seek(i)
        frames.append(image.copy())
    image.seek(0)
    return frames


def _avg_duration(image):
    if not getattr(image, "is_animated", False):
        return 0
    n = getattr(image, "n_frames", 1)
    total = 0
    for i in range(n):
        image.seek(i)
        total += image.info.get("duration", 20)
    image.seek(0)
    return total / n / 1000


def save_gif(frames, duration):
    output = io.BytesIO()
    pil_frames = [f.image if isinstance(f, BuildImage) else f for f in frames]
    pil_frames[0].save(output, format="GIF", save_all=True, append_images=pil_frames[1:],
                       duration=max(1, int(duration * 1000)), loop=0, disposal=2, optimize=False)
    output.seek(0)
    return output


def _merge_gif(imgs, func):
    images = [img.image for img in imgs]
    gifs = [im for im in images if getattr(im, "is_animated", False)]
    if not gifs:
        return func(imgs).save_png()
    n = max(getattr(g, "n_frames", 1) for g in gifs)
    duration = _avg_duration(gifs[0]) or 0.1
    frames = []
    for i in range(n):
        current = []
        for im in images:
            if getattr(im, "is_animated", False):
                im.seek(min(i, getattr(im, "n_frames", 1) - 1))
            current.append(im.copy())
        for im in images:
            if getattr(im, "is_animated", False):
                im.seek(0)
        frames.append(func([BuildImage(im) for im in current]).image)
    return save_gif(frames, duration)


def make_jpg_or_gif(imgs, func):
    if all(not getattr(img.image, "is_animated", False) for img in imgs):
        return func(imgs).save_jpg()
    return _merge_gif(imgs, func)


def make_png_or_gif(imgs, func):
    if all(not getattr(img.image, "is_animated", False) for img in imgs):
        return func(imgs).save_png()
    return _merge_gif(imgs, func)


def make_gif_or_combined_gif(imgs, maker, frame_num, duration,
                             frame_align=FrameAlignPolicy.no_extend):
    images = [img.image for img in imgs]
    if all(not getattr(im, "is_animated", False) for im in images):
        return save_gif([maker(i)(imgs).image for i in range(frame_num)], duration)
    n = max(getattr(im, "n_frames", 1) for im in images)
    frames = []
    for i in range(frame_num):
        current = []
        for im in images:
            if getattr(im, "is_animated", False):
                im.seek(min(int(i * getattr(im, "n_frames", 1) / frame_num),
                            getattr(im, "n_frames", 1) - 1))
            current.append(im.copy())
        for im in images:
            if getattr(im, "is_animated", False):
                im.seek(0)
        frames.append(maker(i)([BuildImage(im) for im in current]).image)
    return save_gif(frames, duration)


def _module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


_REGISTRY = {}


def add_meme(key, function, *, min_images=0, max_images=0, min_texts=0, max_texts=0,
             default_texts=None, args_type=None, keywords=None, shortcuts=None,
             tags=None, date_created=None, date_modified=None):
    _REGISTRY[key] = {
        "key": key, "function": function, "min_images": min_images, "max_images": max_images,
        "min_texts": min_texts, "max_texts": max_texts, "default_texts": default_texts or [],
        "args_type": args_type, "keywords": keywords or [], "shortcuts": shortcuts or [],
        "tags": tags or set(),
    }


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

    pil_utils = _module("pil_utils")
    pil_utils.BuildImage = BuildImage
    pil_utils.Text2Image = BuildImage
    pil_utils.__path__ = []
    typing = _module("pil_utils.typing")
    typing.ColorType = object

    mg = _module("meme_generator")
    mg.__path__ = []
    for name in ("add_meme", "MemeArgsModel", "MemeArgsType", "ParserArg", "ParserOption",
                 "CommandShortcut", "get_meme", "get_memes", "get_meme_keys"):
        setattr(mg, name, globals()[name])

    utils = _module("meme_generator.utils")
    for name in ("save_gif", "make_jpg_or_gif", "make_png_or_gif",
                 "make_gif_or_combined_gif", "FrameAlignPolicy", "Maker", "GifMaker"):
        setattr(utils, name, globals()[name])

    exception = _module("meme_generator.exception")
    exception.TextOverLength = TextOverLength
    exception.MemeFeedback = MemeFeedback

    tags = _module("meme_generator.tags")
    tags.MemeTags = MemeTags

    _installed = True


def load_meme(path):
    """以兼容依赖执行一个 meme 定义文件，返回其注册信息（含 function）。"""
    install()
    path = Path(path)
    before = set(_REGISTRY)
    unique = "_meme_" + str(abs(hash(str(path))))
    spec = importlib.util.spec_from_file_location(unique, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[unique] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(unique, None)
    added = set(_REGISTRY) - before
    if not added:
        return None
    return _REGISTRY[sorted(added)[0]]


def generate(key, images=None, texts=None, args=None):
    """按 key 生成表情，返回 BytesIO；图片可为 bytes/路径/BuildImage。"""
    install()
    meme = get_meme(key)
    if meme is None:
        raise KeyError(f"未注册的 meme：{key}")
    imgs = []
    for item in images or []:
        if isinstance(item, BuildImage):
            imgs.append(item)
        elif isinstance(item, (bytes, bytearray)):
            imgs.append(BuildImage(io.BytesIO(bytes(item))))
        else:
            imgs.append(BuildImage(item))
    params = meme["args_type"].args_model() if meme["args_type"] else MemeArgsModel()
    if args:
        for k, v in args.items():
            setattr(params, k, v)
    texts = [t for t in (texts or []) if t]
    if len(imgs) < meme["min_images"] or len(imgs) > (meme["max_images"] or 10**6):
        raise ValueError(f"{key} 需要 {meme['min_images']}-{meme['max_images']} 张图，收到 {len(imgs)}")
    if texts and len(texts) < meme["min_texts"]:
        texts += meme["default_texts"][:meme["min_texts"] - len(texts)]
    return meme["function"](imgs, texts, params)

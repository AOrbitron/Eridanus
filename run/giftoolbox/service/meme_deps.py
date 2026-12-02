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
import re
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

_FONTS_DIR = Path("data/pictures/giftoolbox/fonts")
_original_truetype = ImageFont.truetype


_FONT_ALIASES = {
    # meme 定义使用的字体名 -> 项目 fonts 目录中的实际文件（不含扩展名）
    "033-ssfangtangti": "上首方糖体",
    "noto sans sc": "NotoSansSC-Regular",
    "noto serif sc": "NotoSerifSC-Regular",
    "noto sans sc bold": "NotoSansSC-Bold",
    "ro gsan serif std": "RoGSanSrfStd-Bd",
    "ro gsan serif std bd": "RoGSanSrfStd-Bd",
    "glow sans sc": "GlowSansSC-Normal-Heavy",
    "glow sans sc heavy": "GlowSansSC-Normal-Heavy",
    "consolas": "consola",
    "simhei": "C:/Windows/Fonts/simhei.ttf",
    "microsoft yahei": "C:/Windows/Fonts/msyh.ttc",
    "庞门正道粗书体": "庞门正道粗书体",
    "上首方糖体": "上首方糖体",
}


def _resolve_font_family(family):
    """把裸字体名/别名解析为可用的字体文件路径；找不到返回 None。"""
    key = str(family).strip().lower()
    if key in _FONT_ALIASES:
        return _FONT_ALIASES[key]
    for ext in (".ttf", ".otf", ".ttc"):
        candidate = _FONTS_DIR / f"{family}{ext}"
        if candidate.exists():
            return str(candidate)
    return None


def _truetype_with_project_fonts(font, *args, **kwargs):
    """裸字体名（如 "FZSEJW"）先在项目 fonts 目录解析，再回退系统字体目录。"""
    if isinstance(font, str) and not Path(font).is_absolute() and "/" not in font and "\\" not in font and ":" not in font:
        resolved = _resolve_font_family(font)
        if resolved and Path(resolved).exists():
            try:
                return _original_truetype(str(resolved), *args, **kwargs)
            except OSError:
                pass
        has_ext = font.lower().endswith((".ttf", ".otf", ".ttc"))
        name = font if has_ext else None
        if not has_ext:
            for ext in (".ttf", ".otf", ".ttc"):
                candidate = _FONTS_DIR / f"{font}{ext}"
                if candidate.exists():
                    name = str(candidate)
                    break
        if name:
            candidate = Path(name)
            if not candidate.is_absolute():
                candidate = _FONTS_DIR / candidate.name
            if candidate.exists():
                try:
                    return _original_truetype(str(candidate), *args, **kwargs)
                except OSError:
                    pass
    return _original_truetype(font, *args, **kwargs)


def install_font_patch():
    """让 meme 定义里的 ImageFont.truetype(裸字体名) 能找到项目字体；幂等。"""
    if ImageFont.truetype is not _truetype_with_project_fonts:
        ImageFont.truetype = _truetype_with_project_fonts


def _font(size, families=None):
    paths = []
    for family in (families or []):
        resolved = _resolve_font_family(family)
        if resolved:
            paths.append(resolved)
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
        elif hasattr(image_or_path, "_img") or hasattr(image_or_path, "get_image"):
            # qrcode PilImage 等 Pillow 包装对象
            inner = getattr(image_or_path, "_img", None) or image_or_path.get_image()
            self.image = inner.convert("RGBA") if inner.mode != "RGBA" else inner.copy()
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

    def resize(self, size, keep_ratio=False, inside=False, **kwargs):
        if keep_ratio or inside:
            w, h = int(size[0]), int(size[1])
            ratio = min(w / self.width, h / self.height)
            if not inside and not keep_ratio:
                ratio = max(w / self.width, h / self.height)
            new = (max(1, int(self.width * ratio)), max(1, int(self.height * ratio)))
            obj = self.copy()
            obj.image = self.image.resize(new, Image.LANCZOS)
            if not inside and new != (w, h):
                canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                canvas.paste(obj.image, ((w - new[0]) // 2, (h - new[1]) // 2))
                obj.image = canvas
            return obj
        new = tuple(int(v) for v in size)
        obj = self.copy()
        obj.image = self.image.resize(new, Image.LANCZOS)
        return obj

    def resize_canvas(self, size, direction="center", **kwargs):
        obj = BuildImage.new("RGBA", size, (0, 0, 0, 0))
        if str(direction).lower() in {"northwest", "nw", "left", "top"}:
            x, y = 0, 0
        else:
            x, y = (size[0] - self.width) // 2, (size[1] - self.height) // 2
        obj.paste(self, (x, y), alpha=True)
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

    def paste(self, img, position=(0, 0), alpha=False, below=False, mask=None, *args, **kwargs):
        source = img.image if isinstance(img, BuildImage) else img
        # 兼容官方 paste(img, pos, mask) 的第三位置参数写法
        if args and mask is None:
            mask = args[0]
        if len(position) == 2:
            x, y = (int(position[0]), int(position[1]))
        else:
            x, y = 0, 0
        if mask is not None:
            mask_img = mask.image if isinstance(mask, BuildImage) else mask
        elif alpha and getattr(source, "mode", None) == "RGBA":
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
        obj = self.copy()
        obj.image = self.image.crop(tuple(int(v) for v in box))
        return obj

    def rotate(self, angle, center=None, **kwargs):
        """按官方 pil_utils 行为保持原图尺寸；expand=True 时旋转后缩放回原尺寸。"""
        obj = self.copy()
        original_size = self.size
        if center is not None:
            pivot = tuple(int(v) for v in center)
            rotated = self.image.rotate(angle, expand=True, resample=Image.BICUBIC, center=pivot)
        else:
            rotated = self.image.rotate(angle, expand=True, resample=Image.BICUBIC)
        if rotated.size != original_size:
            rotated = rotated.resize(original_size, Image.LANCZOS)
        obj.image = rotated
        return obj

    def perspective(self, points, size=None, **kwargs):
        obj = self.copy()
        if size is not None:
            size = (int(size[0]), int(size[1]))
        else:
            size = self.size
        # PIL 的 PERSPECTIVE 需要 8 个系数，官方 4 点坐标需先求解单应矩阵
        src = ((0.0, 0.0), (float(self.width), 0.0),
               (float(self.width), float(self.height)), (0.0, float(self.height)))
        dst = [(float(point[0]), float(point[1])) for point in points]
        matrix = _find_perspective_coeffs(src, dst)
        obj.image = self.image.transform(size, Image.PERSPECTIVE, matrix)
        return obj

    def resize_width(self, width, **kwargs):
        width = int(width)
        height = max(1, round(self.height * width / self.width))
        return self.resize((width, height))

    def resize_height(self, height, **kwargs):
        height = int(height)
        width = max(1, round(self.width * height / self.height))
        return self.resize((width, height))

    def circle_corner(self, radius, **kwargs):
        obj = self.copy()
        mask = Image.new("L", self.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, self.width, self.height), radius=int(radius), fill=255)
        obj.image.putalpha(mask)
        return obj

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

    def filter(self, filt, **kwargs):
        obj = self.copy()
        obj.image = self.image.filter(filt)
        return obj

    def transpose(self, method, **kwargs):
        obj = self.copy()
        obj.image = self.image.transpose(method)
        return obj

    def alpha_composite(self, img, position=(0, 0), **kwargs):
        source = img.image if isinstance(img, BuildImage) else img
        base = self.image.convert("RGBA")
        overlay = source.convert("RGBA")
        if position != (0, 0):
            layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
            layer.paste(overlay, (int(position[0]), int(position[1])))
            overlay = layer
        self.image = Image.alpha_composite(base, overlay)
        return self

    def color_mask(self, color, **kwargs):
        """官方 pil_utils 语义：保留亮度，把颜色染成指定色相。"""
        obj = self.copy()
        base = self.image.convert("L")
        tint = Image.new("RGBA", self.size, _color(color) or (0, 0, 0))
        tint.putalpha(base)
        obj.image = tint
        return obj

    def distort(self, coeffs, **kwargs):
        """官方 distort 用 (x轴斜切, x轴缩放, y轴斜切, y轴缩放) 变形图片。"""
        obj = self.copy()
        a, b, c, d = coeffs
        skew_x = float(a) * self.height
        skew_y = float(c) * self.width
        scale_x = max(1, int(self.width * (1 + abs(float(b)))))
        scale_y = max(1, int(self.height * (1 + abs(float(d)))))
        new_size = (int(self.width + abs(skew_x)), int(self.height + abs(skew_y)))
        canvas = Image.new("RGBA", new_size, (0, 0, 0, 0))
        transformed = self.image.transform(
            new_size, Image.AFFINE,
            (1, -float(a) if skew_x >= 0 else float(a), skew_x if skew_x >= 0 else 0,
             -float(c) if skew_y >= 0 else float(c), 1, skew_y if skew_y >= 0 else 0),
            Image.BICUBIC,
        )
        canvas.paste(transformed, (0, 0), transformed)
        obj.image = canvas
        return obj

    def motion_blur(self, angle, intensity, **kwargs):
        """按 angle 方向对图片做多份位移叠加，模拟官方的运动模糊。"""
        obj = self.copy()
        if intensity <= 0:
            return obj
        rad = math.radians(float(angle))
        base = self.image.convert("RGBA")
        canvas = Image.new("RGBA", base.size, (0, 0, 0, 0))
        steps = max(2, int(min(10, intensity)))
        for i in range(steps):
            dist = (i + 1) * float(intensity) / steps
            dx, dy = round(math.cos(rad) * dist), round(math.sin(rad) * dist)
            layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
            layer.paste(base, (dx, dy), base)
            canvas = Image.alpha_composite(canvas, layer)
        obj.image = Image.blend(base, canvas, 0.5)
        return obj

    def draw_line(self, box, fill=(0, 0, 0), width=1, **kwargs):
        ImageDraw.Draw(self.image).line(tuple(int(v) for v in box), fill=_color(fill), width=int(width))
        return self

    def draw_circle(self, center, radius, fill=None, outline=None, width=1, **kwargs):
        x, y = int(center[0]), int(center[1])
        ImageDraw.Draw(self.image).ellipse(
            (x - radius, y - radius, x + radius, y + radius),
            fill=_color(fill), outline=_color(outline), width=int(width),
        )
        return self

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

    def draw_bbcode_text(self, *args, **kwargs):
        text = kwargs.get("text") or (args[1] if len(args) > 1 else "")
        text = self._strip_bbcode(str(text))
        kwargs = {k: v for k, v in kwargs.items() if k != "text"}
        return self.draw_text(*args[:1], text, **kwargs)

    @staticmethod
    def _strip_bbcode(text):
        """去掉 [color=..]/[stroke=..]/[b]/[u] 等 bbcode 标签，只保留纯文本。"""
        return re.sub(r"\[/?(?:color=[^\]]+|stroke=[^\]]+|[a-z]+)\]", "", text)

    def draw_text(self, box, text, *, fill=(0, 0, 0), max_fontsize=100, min_fontsize=10,
                  font_families=None, allow_wrap=True, lines_align="center",
                  stroke_fill=None, stroke_width=0, stroke_ratio=0, font_style=None,
                  font_size=None, valign="center", halign=None, **kwargs):
        # 兼容官方 draw_text(box, text, font_size=N) 只传左上角单点坐标的写法
        if len(box) == 2:
            box = (box[0], box[1], box[0] + 600, box[1] + 200)
        x1, y1, x2, y2 = [int(v) for v in box]
        # 兼容官方 draw_text(box, text, font_size=N) 只传单点坐标的写法
        if x2 <= x1:
            x2 = x1 + 600
        if y2 <= y1:
            y2 = y1 + 200
        width, height = max(1, x2 - x1), max(1, y2 - y1)
        families = font_families or self.font_families or []
        text = str(text)
        if font_size:
            size = min_size = max(1, int(font_size))
        else:
            try:
                size = int(max_fontsize)
                min_size = int(min_fontsize)
            except (TypeError, ValueError):
                size = min_size = 100
            size = max(1, size)
            min_size = max(1, min_size)
        stroke_width = int(stroke_width) or (max(1, round(size * float(stroke_ratio))) if stroke_ratio else 0)
        while size >= min_size:
            font = _font(size, families)
            lines = self._wrap_line(text, font, width) if allow_wrap else [text]
            line_h = int(size * 1.2)
            if len(lines) * line_h <= height and all(font.getlength(line) <= width for line in lines):
                break
            size -= 2
        else:
            size = min_size
            font = _font(size, families)
            lines = self._wrap_line(text, font, width) if allow_wrap else [text]
            line_h = int(size * 1.2)

        draw = ImageDraw.Draw(self.image)
        align = lines_align if lines_align != "letf" else "left"
        total_h = len(lines) * line_h
        y = y1 if valign == "top" else (y2 - total_h) // 2 if valign == "bottom" else y1 + (height - total_h) // 2
        gradient_fill = callable(fill)
        for line in lines:
            line_w = font.getlength(line)
            x = x1 + max(0, (width - line_w) // 2) if align == "center" else x2 - line_w if align == "right" else x1
            if halign == "left":
                x = x1
            if gradient_fill:
                mask = Image.new("L", self.image.size, 0)
                ImageDraw.Draw(mask).text((x, y), line, font=font, fill=255,
                                          stroke_width=int(stroke_width), stroke_fill=255 if stroke_width else 0)
                grad = fill((self.width, self.height))
                if not isinstance(grad, Image.Image):
                    grad = Image.new("RGBA", self.size, (255, 255, 255, 255))
                self.image.paste(grad, (0, 0), mask)
            else:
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
        for klass in reversed(type(self).__mro__):
            for key, value in vars(klass).items():
                if key.startswith("_"):
                    continue
                default = getattr(value, "default", value)
                if default is not None and hasattr(default, "__class__") and type(default).__name__ == "_Unset":
                    default = None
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
    matrix = []
    for p1, p2 in zip(src, dst):
        matrix.append([p1[0], p1[1], 1, 0, 0, 0, -p2[0] * p1[0], -p2[0] * p1[1]])
        matrix.append([0, 0, 0, p1[0], p1[1], 1, -p2[1] * p1[0], -p2[1] * p1[1]])
    a, b = [], []
    for row, target in zip(matrix, [p[0] for p in dst] + [p[1] for p in dst]):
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
    if isinstance(duration, (list, tuple)):
        durations = [max(1, int(float(d) * 1000)) for d in duration]
    else:
        durations = max(1, int(float(duration) * 1000))
    pil_frames[0].save(output, format="GIF", save_all=True, append_images=pil_frames[1:],
                       duration=durations, loop=0, disposal=2, optimize=False)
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


# --------------------------------------------------------------------------
# Text2Image：官方 pil_utils 的独立文本排版类
# --------------------------------------------------------------------------

class Text2Image:
    """渲染一行/多行文本，支持 longest_line、wrap、to_image、draw_on_image。"""

    def __init__(self, text, fontsize=20, fill=(0, 0, 0), stroke_width=0, stroke_fill=None,
                 font_families=None, align="left", font_style=None, stroke_ratio=0, **kwargs):
        self.text = str(text)
        self.fontsize = int(fontsize)
        self.font = _font(self.fontsize, font_families)
        self.fill = fill
        self.stroke_width = int(stroke_width or 0)
        if not self.stroke_width and stroke_ratio:
            self.stroke_width = max(1, round(self.fontsize * float(stroke_ratio)))
        self.stroke_fill = stroke_fill
        self.align = align or "left"
        self.lines = self.text.split("\n") or [""]

    @property
    def longest_line(self):
        return max((int(self.font.getlength(line)) for line in self.lines), default=1)

    @property
    def height(self):
        return max(1, len(self.lines) * int(self.fontsize * 1.2) + self.stroke_width * 2)

    @property
    def width(self):
        return max(1, self.longest_line + self.stroke_width * 2)

    def wrap(self, width):
        wrapped = []
        for line in self.lines:
            wrapped.extend(_wrap_text_line(line, self.font, int(width)))
        self.lines = wrapped
        return self

    def to_image(self, bg_color=None, padding=(0, 0), **kwargs):
        pl, pt, pr, pb = (padding + (0,) * 4)[:4] if isinstance(padding, (tuple, list)) else (padding,) * 4
        width = self.width + int(pl) + int(pr)
        height = self.height + int(pt) + int(pb)
        mode = "RGBA" if bg_color is None else "RGB"
        color = (0, 0, 0, 0) if bg_color is None else _color(bg_color)
        image = Image.new(mode, (width, height), color)
        draw = ImageDraw.Draw(image)
        y = int(pt)
        for line in self.lines:
            line_w = self.font.getlength(line)
            if self.align in ("center", "middle"):
                x = (width - line_w) / 2
            elif self.align == "right":
                x = width - line_w - int(pr)
            else:
                x = int(pl)
            fill_value = self.fill
            if callable(fill_value):
                grad = fill_value((width, height))
                if not isinstance(grad, Image.Image):
                    grad = Image.new("RGBA", (width, height), (255, 255, 255, 255))
                mask = Image.new("L", (width, height), 0)
                ImageDraw.Draw(mask).text((x, y), line, font=self.font, fill=255)
                image.paste(grad, (0, 0), mask)
            else:
                draw.text((x, y), line, font=self.font, fill=_color(fill_value),
                          stroke_width=self.stroke_width, stroke_fill=_color(self.stroke_fill))
            y += int(self.fontsize * 1.2)
        return image

    def draw_on_image(self, image, position, **kwargs):
        text_img = self.to_image()
        if isinstance(image, BuildImage):
            image.paste(BuildImage(text_img), tuple(position), alpha=True)
        else:
            base = image.convert("RGBA") if image.mode != "RGBA" else image
            mask = text_img
            base.paste(text_img, (int(position[0]), int(position[1])), mask)
        return self

    @classmethod
    def from_text(cls, text, fontsize=20, **kwargs):
        return cls(text, fontsize, **kwargs)

    @classmethod
    def from_bbcode_text(cls, text, fontsize=20, **kwargs):
        kwargs.pop("align", None)
        text = BuildImage._strip_bbcode(str(text))
        return cls(text, fontsize, **kwargs)


def _wrap_text_line(text, font, width):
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


def _module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


_REGISTRY = {}


def add_meme(key, function, *, min_images=0, max_images=0, min_texts=0, max_texts=0,
             default_texts=None, args_type=None, keywords=None, shortcuts=None,
             tags=None, date_created=None, date_modified=None):
    args_model = args_type.args_model() if args_type is not None and hasattr(args_type, "args_model") else None
    _REGISTRY[key] = {
        "key": key, "function": function, "min_images": min_images, "max_images": max_images,
        "min_texts": min_texts, "max_texts": max_texts, "default_texts": default_texts or [],
        "args_type": args_type, "args_model": args_model, "keywords": keywords or [], "shortcuts": shortcuts or [],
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

    install_font_patch()

    pil_utils = _module("pil_utils")
    pil_utils.BuildImage = BuildImage
    pil_utils.Text2Image = Text2Image
    pil_utils.__path__ = []
    typing = _module("pil_utils.typing")
    typing.ColorType = object
    typing.Transpose = object

    gradient = _module("pil_utils.gradient")
    class ColorStop:
        def __init__(self, position, color):
            self.position = float(position)
            self.color = tuple(color) if isinstance(color, (tuple, list)) else color
    class LinearGradient:
        def __init__(self, box, stops):
            self.box = tuple(box)
            self.stops = stops
        def _make_gradient_image(self, size):
            w, h = size
            x0, y0, x1, y1 = self.box
            img = Image.new("RGBA", (w, h))
            dx, dy = x1 - x0, y1 - y0
            length = max(1e-3, math.hypot(dx, dy))
            pixels = img.load()
            for yy in range(h):
                for xx in range(w):
                    t = ((xx - x0) * dx + (yy - y0) * dy) / (length * length)
                    t = min(1.0, max(0.0, t))
                    stop = None
                    for s in self.stops:
                        if s.position <= t:
                            stop = s
                    if stop is None:
                        stop = self.stops[0]
                    rgba = tuple(stop.color)
                    if len(rgba) == 3:
                        rgba = rgba + (255,)
                    pixels[xx, yy] = rgba
            return img
        def create_image(self, size=None, **kwargs):
            if size is None:
                size = (max(1, int(abs(self.box[2] - self.box[0])) or 1), max(1, int(abs(self.box[3] - self.box[1])) or 1))
            return self._make_gradient_image(size)
        def create_paint(self):
            def paint(size_xy=None, **kwargs):
                if size_xy is None:
                    size_xy = (max(1, int(abs(self.box[2] - self.box[0])) or 1), max(1, int(abs(self.box[3] - self.box[1])) or 1))
                return self._make_gradient_image(size_xy)
            return paint
    gradient.ColorStop = ColorStop
    gradient.LinearGradient = LinearGradient

    mg = _module("meme_generator")
    mg.__path__ = []
    for name in ("add_meme", "MemeArgsModel", "MemeArgsType", "ParserArg", "ParserOption",
                 "CommandShortcut", "get_meme", "get_memes", "get_meme_keys"):
        setattr(mg, name, globals()[name])

    utils = _module("meme_generator.utils")
    for name in ("save_gif", "make_jpg_or_gif", "make_png_or_gif",
                 "make_gif_or_combined_gif", "FrameAlignPolicy", "Maker", "GifMaker"):
        setattr(utils, name, globals()[name])

    def translate(text, lang_from="zh", lang_to="en", **kwargs):
        """无翻译服务的桩实现：原样返回，保持布局参数有效。"""
        return str(text)

    def random_text(length=6, **kwargs):
        return "".join(random.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789") for _ in range(length))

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
                w, h = size
                return Image.new("RGBA", (int(w), int(h)), (0, 0, 0, 0))
        return _Surface()

    def skia_sampling_options(**kwargs):
        return _SkiaValue()

    utils.translate = translate
    utils.random_text = random_text
    utils.from_skia_image = from_skia_image
    utils.to_skia_image = to_skia_image
    utils.new_skia_surface = new_skia_surface
    utils.skia_sampling_options = skia_sampling_options

    exception = _module("meme_generator.exception")
    exception.TextOverLength = TextOverLength
    exception.MemeFeedback = MemeFeedback
    class TextOrNameNotEnough(Exception):
        pass
    exception.TextOrNameNotEnough = TextOrNameNotEnough
    globals()["TextOrNameNotEnough"] = TextOrNameNotEnough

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

    skia = _module("skia")
    class _SkiaValue:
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
    class _SkiaModule(types.ModuleType):
        def __getattr__(self, name):
            return _SkiaValue
    skia = _SkiaModule("skia")
    skia.RuntimeEffect = _SkiaValue
    skia.Data = _SkiaValue
    skia.Paint = _SkiaValue
    sys.modules["skia"] = skia

    cv2 = _module("cv2")
    def _filter2d(src, ddepth, kernel):
        try:
            import numpy as np
            from PIL import Image as _Image, ImageFilter as _ImageFilter
            filt = _ImageFilter.Kernel((kernel.shape[1], kernel.shape[0]), kernel.flatten().tolist(), scale=1)
            return np.asarray(_Image.fromarray(src).filter(filt))
        except Exception:
            return src
    cv2.filter2D = _filter2d

    dateparser = _module("dateparser")
    def _parse_date(value):
        try:
            from datetime import datetime
            return datetime.fromisoformat(str(value).strip())
        except Exception:
            return None
    dateparser.parse = _parse_date

    # qrcode 已 pip 安装；这里仅在缺失时提供桩，保证 alipay 等可导入
    if "qrcode" not in sys.modules:
        try:
            import qrcode as _qrcode  # noqa: F401
        except ImportError:
            qrcode = _module("qrcode")
            class _QRCodeStub:
                def __init__(self, *args, **kwargs):
                    pass
                def add_data(self, data):
                    pass
                def make(self, fit=True):
                    pass
                def make_image(self, **kwargs):
                    return Image.new("L", (200, 200), 255)
            qrcode.QRCode = _QRCodeStub
            qrcode.ERROR_CORRECT_Q = 1
            qrpil = _module("qrcode.image.pil")
            qrpil.PilImage = object

    _installed = True


def load_meme(path):
    """以兼容依赖执行一个 meme 定义文件，返回其注册信息（含 function）。"""
    install()
    path = Path(path)
    utils_file = path.parents[2] / "utils.py" if len(path.parents) > 2 else None
    if utils_file is not None and not utils_file.exists() and "meme" in path.parts:
        try:
            utils_file.write_text(
                "def reduce_frames(img):\n"
                "    return img\n",
                encoding="utf-8",
            )
        except OSError:
            pass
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
    params = meme.get("args_model") or MemeArgsModel()
    if args:
        for k, v in args.items():
            setattr(params, k, v)
    texts = [t for t in (texts or []) if t]
    if not texts and meme.get("default_texts"):
        texts = list(meme["default_texts"][:meme["min_texts"]])
    if len(imgs) < meme["min_images"] or len(imgs) > (meme["max_images"] or 10**6):
        raise ValueError(f"{key} 需要 {meme['min_images']}-{meme['max_images']} 张图，收到 {len(imgs)}")
    if texts and len(texts) < meme["min_texts"]:
        texts += meme["default_texts"][:meme["min_texts"] - len(texts)]
    return meme["function"](imgs, texts, params)

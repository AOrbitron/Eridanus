"""meme-generator 表情素材扫描与菜单渲染。

memes 目录里允许两种定义：
1. meme-generator 原生的 Python 模块（源码里调用 add_meme），用 ast 静态读取注册参数；
2. 简单的 .json 描述文件，字段为 key / keywords / description / min_images / max_images / min_texts / max_texts。

扫描结果以目录指纹缓存，memes 未变化时菜单不会重新生成。静态扫描不执行用户代码，
也不要求本机安装 meme_generator 包。
"""
import ast
import asyncio
import hashlib
import json
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .help_image import escape


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_json_dump(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def _keywords(raw):
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(k).strip() for k in raw if str(k).strip()]


def _normalise(key, keywords, description="", **limits):
    key = str(key or "").strip()
    if not key:
        return None
    item = {
        "key": key,
        "keywords": _keywords(keywords),
        "description": str(description or ""),
        "min_images": limits.get("min_images", 0),
        "max_images": limits.get("max_images", 0),
        "min_texts": limits.get("min_texts", 0),
        "max_texts": limits.get("max_texts", 0),
    }
    source = limits.get("source")
    if source:
        item["source"] = str(source)
    return item


def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def _read_python_meme(path):
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = getattr(func, "attr", None) or getattr(func, "id", None)
        if name != "add_meme" or not node.args:
            continue
        key = _literal(node.args[0])
        if key is None:
            continue
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                continue
            value = _literal(kw.value)
            if value is not None:
                kwargs[kw.arg] = value
        return _normalise(key, kwargs.get("keywords"), kwargs.get("description", ""), source=path, **{
            k: v for k, v in kwargs.items()
            if k in ("min_images", "max_images", "min_texts", "max_texts")
        })
    return None


def _read_json_meme(path):
    data = _load_json(path)
    if not data:
        return None
    return _normalise(source=path, **{k: data.get(k) for k in (
        "key", "keywords", "description", "min_images", "max_images", "min_texts", "max_texts"
    )})


def scan_memes(memes_dir):
    """扫描 memes 目录，返回 (memes 列表, 目录指纹)。"""
    directory = Path(memes_dir)
    if not directory.is_dir():
        return [], ""
    entries = []
    stamps = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith("_") and path.name != "__init__.py":
            continue
        if path.name == "__init__.py":
            item = _read_python_meme(path)
        elif path.suffix.lower() == ".json":
            item = _read_json_meme(path)
        elif path.suffix.lower() == ".py":
            item = _read_python_meme(path)
        else:
            continue
        if item:
            entries.append(item)
            stat = path.stat()
            stamps.append(f"{path.relative_to(directory)}:{stat.st_size}:{int(stat.st_mtime)}")
    entries.sort(key=lambda item: item["key"])
    fingerprint = hashlib.md5(
        ("|".join(stamps) + "#" + "|".join(f"{e['key']}:{','.join(e['keywords'])}" for e in entries))
        .encode("utf-8")
    ).hexdigest()[:12]
    return entries, fingerprint


def load_cached_memes(index_path, expected_fingerprint):
    data = _load_json(index_path)
    if not data or data.get("fingerprint") != expected_fingerprint:
        return None
    memes = data.get("memes")
    return memes if isinstance(memes, list) else None


def cached_fingerprint(index_path):
    data = _load_json(index_path)
    return str(data.get("fingerprint")) if data and data.get("fingerprint") else None


def save_cached_memes(index_path, memes, fingerprint):
    _atomic_json_dump(index_path, {"fingerprint": fingerprint, "memes": memes})


def _meme_line(index, meme):
    key = meme.get("key", "")
    keywords = "/".join(meme.get("keywords") or [])
    desc = meme.get("description") or ""
    head = f"{index}. {keywords or key}"
    if key:
        head += f"  ({key})"
    lines = [escape(head)]
    if desc:
        lines.append(escape("    " + str(desc)))
    return lines


def menu_body(memes):
    lines = ["[title]meme 表情包列表[/title]"]
    if not memes:
        lines.append("[des]尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes[/des]")
        return "\n".join(lines)
    for index, meme in enumerate(memes, 1):
        lines.extend(_meme_line(index, meme))
    lines.append(f"[des]共 {len(memes)} 个 meme[/des]")
    return "\n".join(lines)


def _chunks(seq, size):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def menu_pages(memes, page_size):
    """把菜单拆成若干页；每页带标题和页码，正文条目不重复。"""
    size = max(1, int(page_size))
    items = memes or []
    pages = list(_chunks(items, size)) or [[]]
    result = []
    offset = 0
    for index, page in enumerate(pages, 1):
        lines = [f"[title]meme 表情包列表（{index}/{len(pages)}）[/title]"]
        if not page:
            lines.append("[des]尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes[/des]")
        else:
            for meme in page:
                lines.extend(_meme_line(offset + 1, meme))
                offset += 1
        result.append("\n".join(lines))
    return result


def _meme_entry(index, meme):
    key = meme.get("key", "")
    keywords = "/".join(meme.get("keywords") or [])
    return f"{index}. {keywords or key}  ({key})" if key else f"{index}. {keywords}"


def _font(size):
    candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        os.path.join("data", "pictures", "giftoolbox", "fonts", "NotoSansSC-Regular.ttf"),
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _wrap(text, font, width):
    if font.getlength(text) <= width:
        return [text]
    lines, current = [], ""
    for char in text:
        if current and font.getlength(current + char) > width:
            lines.append(current)
            current = char
        else:
            current += char
    if current:
        lines.append(current)
    return lines


def _render_page_pil(memes, index, total, path, columns=3, page_size=100):
    """固定列宽、逐行对齐地绘制一页菜单，避免自动分栏造成截断。"""
    font_title = _font(30)
    font_item = _font(20)
    margin, gap = 32, 24
    col_w = 330
    width = margin * 2 + col_w * columns + gap * (columns - 1)
    title = f"meme 表情包列表（{index}/{total}）"
    rows_per_col = (page_size + columns - 1) // columns
    entries = [_meme_entry(i, m) for i, m in enumerate(memes, 1)]
    if not entries:
        entries = ["尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes"]
    columns_text = []
    for col in range(columns):
        lines = []
        for entry in entries[col * rows_per_col:(col + 1) * rows_per_col]:
            lines.extend(_wrap(entry, font_item, col_w - 8))
        columns_text.append(lines)
    row_h = 30
    height = margin * 2 + 50 + max(len(c) for c in columns_text) * row_h
    image = Image.new("RGB", (width, height), (245, 248, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (8, 8, width - 8, height - 8), radius=18, fill=(250, 250, 253), outline=(205, 215, 240), width=2
    )
    draw.text((margin, margin), title, font=font_title, fill=(30, 40, 70))
    y0 = margin + 56
    for col, lines in enumerate(columns_text):
        x = margin + col * (col_w + gap)
        for row, line in enumerate(lines):
            draw.text((x, y0 + row * row_h), line, font=font_item, fill=(35, 40, 55))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    image.save(path)
    return path


async def ensure_menu_images(memes, directory, page_size=100, prefix="meme_menu", columns=3):
    """分页生成菜单图，返回按页排序的路径列表。"""
    os.makedirs(directory, exist_ok=True)
    pages = list(_chunks(memes or [], page_size)) or [[]]
    paths = []
    for index, page in enumerate(pages, 1):
        name = f"{prefix}_{index:02d}.png"
        path = os.path.join(directory, name)
        await asyncio.to_thread(_render_page_pil, page, index, len(pages), path, columns, page_size)
        paths.append(path)
    stale = [
        name for name in os.listdir(directory)
        if name.startswith(prefix.rsplit("_", 1)[0] + "_")
        and name.endswith(".png")
        and name not in {os.path.basename(p) for p in paths}
    ]
    for name in stale:
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            pass
    return paths

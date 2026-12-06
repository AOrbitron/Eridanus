"""meme-generator 表情素材扫描与菜单渲染。

memes 目录里允许两种定义：
1. meme-generator 原生的 Python 模块（源码里调用 add_meme），用 ast 静态读取注册参数；
2. 简单的 .json 描述文件，字段为 key / keywords / description / min_images / max_images / min_texts / max_texts。

扫描结果以目录指纹缓存，memes 未变化时菜单不会重新生成。静态扫描不执行用户代码，
也不要求本机安装 meme_generator 包。

扫描分两步：先用 os.scandir 收集候选文件的大小和 mtime 算出指纹；指纹与索引缓存一致就直接
复用缓存的扫描结果，不一致才逐个文件做 AST 解析。disabled_folders 可按子目录屏蔽 meme；
同一个关键词被多个 meme 使用时只有排序靠前的那个能触发，其余条目会被去掉。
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
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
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
    folder = limits.get("folder")
    if folder:
        item["folder"] = str(folder)
    source = limits.get("source")
    if source:
        item["source"] = str(source)
    return item


def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None


def _read_python_meme(path, folder=""):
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
        return _normalise(key, kwargs.get("keywords"), kwargs.get("description", ""), source=path, folder=folder, **{
            k: v for k, v in kwargs.items()
            if k in ("min_images", "max_images", "min_texts", "max_texts")
        })
    return None


def _read_json_meme(path, folder=""):
    data = _load_json(path)
    if not data:
        return None
    return _normalise(source=path, folder=folder, **{k: data.get(k) for k in (
        "key", "keywords", "description", "min_images", "max_images", "min_texts", "max_texts"
    )})


def _candidate(name):
    """参与扫描的文件：meme 定义（__init__.py 或其他 .py）和 .json 描述文件；下划线开头的辅助文件跳过。"""
    if name.startswith("_") and name != "__init__.py":
        return False
    return name == "__init__.py" or name.lower().endswith((".py", ".json"))


def _walk(memes_dir):
    """列出候选文件并计算目录指纹，返回 (相对路径列表, 指纹)。

    用 os.scandir 一次拿到大小和 mtime：Windows 上不像 rglob + is_file + stat 那样逐文件发系统调用，
    1.5 万个文件从约 3.8 秒降到约 0.2 秒。指纹只取决于路径、大小和 mtime，所以文件没变时可以直接
    复用索引缓存，不必再做 AST 解析。
    """
    root = os.path.abspath(str(memes_dir))
    found = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        if entry.name != "__pycache__":
                            stack.append(entry.path)
                    elif _candidate(entry.name):
                        stat = entry.stat()
                        relative = os.path.relpath(entry.path, root).replace("\\", "/")
                        found.append((relative, stat.st_size, stat.st_mtime_ns))
                except OSError:
                    continue
    found.sort(key=lambda item: item[0].lower())
    fingerprint = ""
    if found:
        fingerprint = hashlib.md5(
            "|".join(f"{path}:{size}:{mtime}" for path, size, mtime in found).encode("utf-8")
        ).hexdigest()[:12]
    return [relative for relative, _, _ in found], fingerprint


def _parse_all(memes_dir, relative_paths):
    """解析候选文件，按 (目录, key) 排序后返回；不做屏蔽和去重，缓存里保存的就是这一份。"""
    entries = []
    for relative in relative_paths:
        path = Path(memes_dir) / relative
        parts = Path(relative).parts
        folder = parts[0] if len(parts) > 1 else ""
        if path.suffix.lower() == ".py":
            item = _read_python_meme(path, folder=folder)
        else:
            item = _read_json_meme(path, folder=folder)
        if item:
            entries.append(item)
    entries.sort(key=lambda item: (item.get("folder") or "", item["key"]))
    return entries


def _finalise(memes, disabled_folders=None):
    """应用目录屏蔽，并去掉已被前面条目占用的关键词。

    同一个关键词只会触发排在前面（按目录、key 排序）的那个 meme；后面的条目如果关键词全被占用，
    实际上触发不到，菜单里也不该再出现。
    """
    disabled = {str(name) for name in (disabled_folders or []) if name}
    result, claimed = [], set()
    for meme in memes or []:
        if disabled and meme.get("folder") in disabled:
            continue
        keywords = [keyword for keyword in meme.get("keywords") or [] if keyword not in claimed]
        claimed.update(keywords)
        if not keywords:
            continue
        item = dict(meme)
        item["keywords"] = keywords
        result.append(item)
    return result


def scan_memes(memes_dir, disabled_folders=None):
    """完整扫描 memes 目录，返回 (memes 列表, 目录指纹)。"""
    directory = Path(memes_dir)
    if not directory.is_dir():
        return [], ""
    relative, fingerprint = _walk(directory)
    return _finalise(_parse_all(directory, relative), disabled_folders), fingerprint


def scan_memes_cached(memes_dir, index_path, disabled_folders=None):
    """带缓存的扫描，返回 (memes 列表, 指纹, 是否有更新)。

    指纹未变化时直接读索引缓存、不做 AST 解析，第三项为 None；有变化时重新解析并写回缓存，
    第三项表示相对上次缓存的指纹是否真的变了。
    """
    directory = Path(memes_dir)
    if not directory.is_dir():
        return [], "", False
    relative, fingerprint = _walk(directory)
    cached = load_cached_memes(index_path, fingerprint)
    if cached is None:
        previous = cached_fingerprint(index_path)
        cached = _parse_all(directory, relative)
        save_cached_memes(index_path, cached, fingerprint)
        updated = previous != fingerprint
    else:
        updated = None
    return _finalise(cached, disabled_folders), fingerprint, updated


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


USAGE_HINT = "发送关键词即可触发；带文字的表情在关键词后加空格再写文字，例如「入典 你好」。"


def usage_tag(meme):
    """菜单和搜索结果里的简短用法标签；最常见的「单张图、无文字」返回空串。"""
    min_img, max_img = int(meme.get("min_images") or 0), int(meme.get("max_images") or 0)
    min_txt, max_txt = int(meme.get("min_texts") or 0), int(meme.get("max_texts") or 0)
    if (min_img, max_img, max_txt) == (1, 1, 0):
        return ""
    parts = []
    if max_img:
        if (min_img, max_img) == (1, 1):
            parts.append("图")
        else:
            parts.append(f"{min_img}图" if min_img == max_img else f"{min_img}-{max_img}图")
    if max_txt:
        if max_txt == 1:
            parts.append("文字" if min_txt or not min_img else "可选文字")
        elif min_txt == max_txt:
            parts.append(f"{min_txt}段文字")
        else:
            parts.append(f"{min_txt}-{max_txt}段文字")
    return "+".join(parts)


def search(memes, query, limit=15):
    """按关键词 / key 搜索 meme，返回 (命中的词, meme) 列表；完全匹配 > 前缀 > 包含。"""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    ranked = []
    for meme in memes or []:
        best = None
        for word in [meme.get("key") or ""] + list(meme.get("keywords") or []):
            low = str(word).lower()
            if low == needle:
                score = 0
            elif low.startswith(needle):
                score = 1
            elif needle in low:
                score = 2
            else:
                continue
            if best is None or score < best[0]:
                best = (score, str(word))
        if best is not None:
            ranked.append((best[0], best[1], meme))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [(word, meme) for _, word, meme in ranked[: max(1, int(limit))]]


def _meme_line(index, meme):
    key = meme.get("key", "")
    keywords = "/".join(meme.get("keywords") or [])
    desc = meme.get("description") or ""
    head = f"{index}. {keywords or key}"
    if key:
        head += f"  ({key})"
    tag = usage_tag(meme)
    if tag:
        head += f"  [{tag}]"
    lines = [escape(head)]
    if desc:
        lines.append(escape("    " + str(desc)))
    return lines


def menu_body(memes):
    lines = ["[title]meme 表情包列表[/title]", f"[des]{USAGE_HINT}[/des]"]
    if not memes:
        lines.append("[des]尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes[/des]")
        return "\n".join(lines)
    last_folder = None
    for index, meme in enumerate(memes, 1):
        folder = meme.get("folder")
        if folder and folder != last_folder:
            lines.append(f"[title]{escape(folder)}[/title]")
            last_folder = folder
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
    last_folder = None
    for index, page in enumerate(pages, 1):
        lines = [f"[title]meme 表情包列表（{index}/{len(pages)}）[/title]"]
        if not page:
            lines.append("[des]尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes[/des]")
        else:
            for meme in page:
                folder = meme.get("folder")
                if folder and folder != last_folder:
                    lines.append(f"[title]{escape(folder)}[/title]")
                    last_folder = folder
                lines.extend(_meme_line(offset + 1, meme))
                offset += 1
        result.append("\n".join(lines))
    return result


def _meme_entry(index, meme):
    key = meme.get("key", "")
    keywords = "/".join(meme.get("keywords") or [])
    return f"{index}. {keywords or key}  ({key})" if key else f"{index}. {keywords}"


def menu_plain_text(memes):
    """纯文本回退菜单（不含绘图框架 BBCode 标记）。"""
    lines = ["meme 表情包列表", USAGE_HINT]
    if not memes:
        lines.append("尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes")
        return "\n".join(lines)
    last_folder = None
    for index, meme in enumerate(memes, 1):
        folder = meme.get("folder")
        if folder and folder != last_folder:
            lines.append(f"【{folder}】")
            last_folder = folder
        tag = usage_tag(meme)
        line = _meme_entry(index, meme) + (f"  [{tag}]" if tag else "")
        lines.append(line)
    lines.append(f"共 {len(memes)} 个 meme")
    return "\n".join(lines)


def _font(size):
    candidates = [
        os.path.join("data", "pictures", "giftoolbox", "fonts", "NotoSansSC-Regular.ttf"),
        os.path.join("framework_common", "manshuo_draw", "data", "fort", "LXGWWenKai-Regular.ttf"),
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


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


def _render_page_pil(memes, index, total, path, columns=3, page_size=100, hint="", start=1):
    """固定列宽、逐行对齐地绘制一页菜单，避免自动分栏造成截断。"""
    font_title = _font(30)
    font_hint = _font(17)
    font_item = _font(20)
    margin, gap = 32, 24
    col_w = 330
    width = margin * 2 + col_w * columns + gap * (columns - 1)
    title = f"meme 表情包列表（{index}/{total}）"
    hint_lines = _wrap(hint, font_hint, width - margin * 2) if hint else []
    entries = []
    last_folder = None
    for offset, m in enumerate(memes):
        folder = m.get("folder")
        if folder and folder != last_folder:
            entries.append((f"【{folder}】", ""))
            last_folder = folder
        entries.append((_meme_entry(start + offset, m), usage_tag(m)))
    if not entries:
        entries = [("尚未扫描到 meme 定义，请把 meme 文件放进 data/pictures/giftoolbox/memes", "")]
    rows_per_col = max(1, (len(entries) + columns - 1) // columns)
    columns_text = []
    for col in range(columns):
        lines = []
        for head, tag in entries[col * rows_per_col:(col + 1) * rows_per_col]:
            wrapped = _wrap(head, font_item, col_w - 8)
            if tag:
                # 用法标签跟在末行后面，放不下就另起一行
                if font_item.getlength(wrapped[-1]) + font_item.getlength("  " + tag) <= col_w - 8:
                    wrapped[-1] = (wrapped[-1], tag)
                else:
                    wrapped.append(("", tag))
            lines.extend(wrapped)
        columns_text.append(lines)
    row_h = 30
    y0 = margin + 56 + len(hint_lines) * 26
    height = y0 + max(len(c) for c in columns_text) * row_h + margin
    image = Image.new("RGB", (width, height), (245, 248, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (8, 8, width - 8, height - 8), radius=18, fill=(250, 250, 253), outline=(205, 215, 240), width=2
    )
    draw.text((margin, margin), title, font=font_title, fill=(30, 40, 70))
    for row, line in enumerate(hint_lines):
        draw.text((margin, margin + 46 + row * 26), line, font=font_hint, fill=(110, 120, 145))
    for col, lines in enumerate(columns_text):
        x = margin + col * (col_w + gap)
        for row, line in enumerate(lines):
            y = y0 + row * row_h
            if isinstance(line, tuple):
                text, tag = line
                draw.text((x, y), text, font=font_item, fill=(35, 40, 55))
                draw.text((x + font_item.getlength(text) + 10, y), tag, font=font_item, fill=(135, 145, 170))
            else:
                draw.text((x, y), line, font=font_item, fill=(35, 40, 55))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    image.save(path)
    return path


def _cleanup_stale_menu_pages(directory, family, keep_names):
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if name.startswith(family) and name.endswith(".png") and name not in keep_names:
            try:
                os.remove(os.path.join(directory, name))
            except OSError:
                pass


async def ensure_menu_images(memes, directory, page_size=100, prefix="meme_menu", columns=3, hint=""):
    """分页生成菜单图，返回按页排序的路径列表。"""
    await asyncio.to_thread(os.makedirs, directory, exist_ok=True)
    pages = list(_chunks(memes or [], page_size)) or [[]]
    paths = []
    start = 1
    for index, page in enumerate(pages, 1):
        name = f"{prefix}_{index:02d}.png"
        path = os.path.join(directory, name)
        await asyncio.to_thread(_render_page_pil, page, index, len(pages), path, columns, page_size, hint, start)
        paths.append(path)
        start += len(page)
    # 同一批菜单的所有页（含旧指纹、旧分页大小留下的）都算过期，只保留这次生成的
    family = "_".join(prefix.split("_")[:2]) + "_"
    keep_names = {os.path.basename(p) for p in paths}
    await asyncio.to_thread(_cleanup_stale_menu_pages, directory, family, keep_names)
    return paths

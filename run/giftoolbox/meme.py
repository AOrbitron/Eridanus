# -*- coding: utf-8 -*-
"""meme-generator 表情包功能（giftoolbox 子模块）。

功能默认关闭，由 meme.config.yaml 控制。扫描 memes 目录、生成菜单图片、响应用户
发送的 meme 关键词。复用 giftoolbox 的媒体解析、下载与缓存清理，以及配置热重载机制。

触发规则：
- 纯图片表情：整句精确匹配关键词。短关键词很多（「摸」「坐」「口」……），不做前缀匹配以免误触；
- 带文字的图片表情：`关键词` 用默认文案，`关键词␣文字` 自定义文字，关键词后必须有空白；
- 纯文字表情：`关键词 + 文字` 前缀匹配。
英文关键词大小写不敏感，精确匹配优先。
"""
import asyncio
import hashlib
import os
import re
import time

from developTools.event.events import GroupMessageEvent, LifecycleMetaEvent, PrivateMessageEvent
from developTools.message.message_components import At, Image, Node, Text
from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.random_str import random_str

from .service import meme_deps
from .service import meme_fonts
from .service import meme_menu
from .giftoolbox import (
    CACHE_MAX_AGE,
    CLEANUP_INTERVAL,
    _cleanup_cache,
    _collect_media,
    _download,
    _ext_of,
    _run_in_worker,
)

DEFAULT_MEMES_DIR = "data/pictures/giftoolbox/memes"
DEFAULT_CACHE_DIR = "data/pictures/giftoolbox"
DEFAULT_OUTPUT_DIR = "data/pictures/cache"
_MEME_OUTPUT_RE = re.compile(r"^meme_[0-9A-Za-z]{12}\.(gif|png|jpe?g|webp|apng|mp4)$")
_last_output_cleanup = 0.0
AVATAR_URL = "https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640"
MEME_COOLDOWN = 1.0            # 同一个人同一个表情的最短间隔（秒）
NAME_TTL = 10 * 60             # 被 @ 者昵称的缓存时间（秒）
NAME_CACHE_MAX = 2000          # 昵称缓存条目上限，防止长期运行无限增长
NAME_TIMEOUT = 3               # 查询单个昵称的超时（秒）
BUSY_NOTICE_INTERVAL = 5.0     # 「排队中」提示的最短间隔（秒）
DEBOUNCE_KEEP = 300            # 防抖记录保留时间（秒）
MEMORY_LOW_RATIO = 0.08        # 可用内存低于总内存的这个比例时，生成前先排队等一会儿
MEMORY_HARD_FLOOR = 64         # 可用内存不足这个数（MB）时才真的拦下不生成
_psutil = None                 # 首次用到时才导入 psutil，导入结果缓存在这里


class MemeError(Exception):
    """可以直接展示给用户的生成失败原因。"""


def _cfg(config: YAMLManager) -> dict:
    try:
        plugin = config.giftoolbox
        data = getattr(plugin, "meme.config")
        return data if isinstance(data, dict) else {}
    except (AttributeError, KeyError, TypeError):
        return {}


def _bool(value, default=False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on", "开", "开启", "启用")
    return bool(value)


def _enabled(cfg: dict) -> bool:
    return _bool(cfg.get("enable"), False)


def _auto_download_fonts(cfg: dict) -> bool:
    return _bool(cfg.get("auto_download_fonts"), False)


def _proxy(config: YAMLManager) -> str | None:
    try:
        proxy = config.common_config.basic_config.get("proxy", {}).get("http_proxy")
        return str(proxy).strip() or None if proxy else None
    except Exception:
        return None


def _cleanup_output(output_dir: str) -> None:
    """清理本插件生成的过期临时表情图（仅匹配 meme_ 前缀，不碰同目录其他插件文件）。"""
    global _last_output_cleanup
    _cleanup_cache()
    now = time.time()
    if now - _last_output_cleanup < CLEANUP_INTERVAL:
        return
    _last_output_cleanup = now
    try:
        for name in os.listdir(output_dir):
            if not _MEME_OUTPUT_RE.match(name):
                continue
            p = os.path.join(output_dir, name)
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > CACHE_MAX_AGE:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def _strip_prefix(text, cfg):
    value = (text or "").strip()
    prefixes = cfg.get("prefixes") or ["/", "#", "＃"]
    for prefix in prefixes:
        p = str(prefix)
        if p and value.startswith(p):
            return value[len(p):].strip()
    return value


def _chain_text(event) -> str:
    return "".join(
        c.text for c in event.message_chain if isinstance(c, Text)
    ).strip()


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _free_mb():
    """(可用内存 MB, 总内存 MB)；没装 psutil 或读不到时返回 (None, None)。"""
    global _psutil
    if _psutil is None:
        try:
            import psutil
            _psutil = psutil
        except Exception:
            _psutil = False
    if not _psutil:
        return None, None
    try:
        mem = _psutil.virtual_memory()
        return mem.available >> 20, mem.total >> 20
    except Exception:
        return None, None


def _memory_low(cfg):
    """可用内存是否偏低（偏低时先排队等一会儿，并不会丢请求）。

    阈值默认取总内存的 8%：2G 的机器约 160 MB，8G 约 640 MB，再多的机器最多按 1G 算，
    所以配置高的机器基本碰不到；min_free_mb 填了正数就按设定值（MB）算。
    """
    free, total = _free_mb()
    if free is None:
        return False
    floor = _int(cfg.get("min_free_mb"), 0)
    if floor <= 0:
        floor = min(1024, max(96, int((total or 2048) * MEMORY_LOW_RATIO)))
    return free < floor


def _str_list(value, default=()):
    return [str(item).strip() for item in (value if value is not None else default) if str(item).strip()]


def _avatar(qq):
    qq = str(qq or "").strip()
    return AVATAR_URL.format(qq=qq) if qq.isdigit() and int(qq) else None


def _mentions(event):
    """消息里被 @ 的 QQ 号，按出现顺序去重；@全体成员（qq 为 0）不算。"""
    result = []
    for item in getattr(event, "message_chain", []) or []:
        if isinstance(item, At):
            qq = str(getattr(item, "qq", "") or "").strip()
            if qq.isdigit() and int(qq) and qq not in result:
                result.append(qq)
    return result


def _field(obj, *names):
    """取第一个非空字符串字段；兼容 dict 与对象两种形状。"""
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _fail_text(exc, keyword) -> str:
    """把生成异常翻译成一句用户看得懂的提示。"""
    if isinstance(exc, MemeError):
        return str(exc)
    if isinstance(exc, meme_deps.TextOverLength):
        return "文字太长了，换短一点的试试"
    if isinstance(exc, meme_deps.TextOrNameNotEnough):
        return f"这个表情需要文字，例如「{keyword} 你好」"
    if isinstance(exc, meme_deps.MemeFeedback):
        return str(exc) or "这个表情生成不了"
    if isinstance(exc, ValueError) and "段文字" in str(exc):
        return f"这个表情需要文字，例如「{keyword} 你好」"
    return "表情生成失败了，稍后再试试～"


def _save(data: bytes, output_dir: str) -> str:
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, f"meme_{random_str(12)}.{_ext_of(data)}")
    with open(path, "wb") as file:
        file.write(data)
    return path


class _MemeFeature:
    def __init__(self, bot: ExtendBot, config: YAMLManager):
        self.bot = bot
        self.config = config
        self.memes = []
        self.index_path = ""
        self.menu_dir = ""
        self._debounce = {}
        self._debounce_swept = 0.0
        self._names = {}
        self._jobs = set()          # 仍在执行的生成任务，用来限制并发
        self._busy_at = 0.0
        self._scan_lock = asyncio.Lock()
        self._menu_lock = asyncio.Lock()
        self._font_lock = asyncio.Lock()
        self._font_task = None
        self._font_checked = False
        self._scanned = False
        self._scan_key = None
        self._fingerprint = None
        self._help = frozenset()
        self._refresh = frozenset()
        self._search = ()
        # 匹配索引：精确表 + 小写精确表 + 按首字符分组的前缀表
        self._exact = {}
        self._ci_exact = {}
        self._prefix = {}

    @staticmethod
    def _paths(cfg):
        cache = cfg.get("cache_dir") or DEFAULT_CACHE_DIR
        return (
            cache,
            os.path.join(cache, cfg.get("menu_index_name") or "meme_menu_index.json"),
            os.path.join(cache, "menu_pages"),
        )

    async def ensure_fonts(self, cfg, force=False):
        """当 auto_download_fonts 开启时后台异步下载缺失的专用字体，不阻塞机器人响应。"""
        if not _auto_download_fonts(cfg):
            return
        if self._font_checked and not force:
            return
        if self._font_lock.locked():
            return
        async with self._font_lock:
            if self._font_checked and not force:
                return
            urls = _str_list(cfg.get("font_pack_urls"), meme_fonts.DEFAULT_FONT_URLS)
            timeout = max(10.0, _float(cfg.get("font_download_timeout"), 120.0))
            downloaded, remaining = await meme_fonts.download_missing_fonts(
                urls=urls,
                timeout=timeout,
                proxy=_proxy(self.config),
                logger=self.bot.logger,
            )
            self._font_checked = (remaining == 0)
            if downloaded > 0:
                await asyncio.to_thread(meme_deps.reload_fonts)

    def schedule_fonts(self, cfg, force=False):
        """在当前事件循环上调度后台字体下载任务（防重入）。"""
        if not _auto_download_fonts(cfg):
            return
        if self._font_task is not None and not self._font_task.done():
            return

        async def _runner():
            try:
                await self.ensure_fonts(cfg, force=force)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.bot.logger.warning(f"[giftoolbox.meme] 自动下载字体异常: {type(exc).__name__}: {exc}")

        try:
            loop = asyncio.get_running_loop()
            self._font_task = loop.create_task(_runner())
        except RuntimeError:
            loop = getattr(self.bot, "loop", None)
            if loop is not None and loop.is_running():
                def _spawn():
                    if self._font_task is None or self._font_task.done():
                        self._font_task = loop.create_task(_runner())
                loop.call_soon_threadsafe(_spawn)

    async def scan(self, cfg, force=False):
        """扫描 memes；返回 (当前指纹, 是否有更新)。

        目录和屏蔽设置没变、且非强制时直接返回；指纹与索引缓存一致时不做 AST 解析，
        此时「是否有更新」为 None；重新解析后才是 True / False。
        """
        memes_dir = cfg.get("memes_dir") or DEFAULT_MEMES_DIR
        disabled = _str_list(cfg.get("disabled_folders"))
        key = (memes_dir, tuple(disabled))
        async with self._scan_lock:
            if self._scanned and not force and key == self._scan_key:
                return self._fingerprint, None
            if force:
                await asyncio.to_thread(meme_deps.clear_cache)
            cache_dir, index_path, menu_dir = self._paths(cfg)
            await asyncio.to_thread(os.makedirs, cache_dir, exist_ok=True)
            self.index_path, self.menu_dir = index_path, menu_dir
            try:
                memes, fingerprint, updated = await asyncio.to_thread(
                    meme_menu.scan_memes_cached, memes_dir, index_path, disabled
                )
            except OSError as exc:
                # 索引写不进去（只读目录等）时不影响使用，退回不落盘的扫描
                self.bot.logger.warning(f"[giftoolbox.meme] 菜单索引写入失败，改为临时扫描: {exc}")
                memes, fingerprint = await asyncio.to_thread(meme_menu.scan_memes, memes_dir, disabled)
                updated = False
            self.memes, self._fingerprint = memes, fingerprint
            self._scan_key, self._scanned = key, True
            self._help = frozenset(_str_list(cfg.get("help_triggers")))
            self._refresh = frozenset(_str_list(cfg.get("refresh_triggers"), ["meme刷新"]))
            self._search = tuple(_str_list(cfg.get("search_triggers"), ["meme搜索"]))
            self._build_index()
            return fingerprint, updated

    def _build_index(self):
        """建立匹配索引，单条消息只需几次字典查找，不必逐个关键词比较。"""
        exact, ci_exact, prefix = {}, {}, {}
        for meme in self.memes:
            accepts_text = bool(meme.get("max_texts"))
            text_only = accepts_text and not (meme.get("min_images") or meme.get("max_images"))
            for keyword in meme.get("keywords") or []:
                keyword = str(keyword).strip()
                if not keyword:
                    continue
                if text_only:
                    # 纯文字表情必须带文字参数，只参与前缀匹配
                    prefix.setdefault(keyword[0].lower()[0], []).append((keyword, meme, False))
                    continue
                exact.setdefault(keyword, meme)
                ci_exact.setdefault(keyword.lower(), meme)
                if accepts_text:
                    # 图片表情要求关键词后有空白再接文字，否则「打分90」这类日常消息会被当成表情指令
                    prefix.setdefault(keyword[0].lower()[0], []).append((keyword, meme, True))
        for items in prefix.values():
            items.sort(key=lambda item: -len(item[0]))
        self._exact, self._ci_exact, self._prefix = exact, ci_exact, prefix

    def match(self, text, allow_text_args=True):
        """返回 {"key", "keyword", "args", "meme"} 或 None；未命中返回 None。

        先查精确表（区分大小写优先），再按首字符取前缀候选，取最长的关键词。
        纯图片表情只认整句精确匹配。allow_text_args 关闭时，图片表情不再接受 `关键词␣文字`。
        """
        t = (text or "").strip()
        if not t:
            return None
        meme = self._exact.get(t) or self._ci_exact.get(t.lower())
        if meme is not None:
            return {"key": meme["key"], "keyword": t, "args": "", "meme": meme}
        low = t.lower()
        best = None
        for keyword, meme, needs_space in self._prefix.get(low[0], ()):
            lowered = keyword.lower()
            # 个别字符小写后长度会变，这种关键词只做区分大小写的匹配
            if len(lowered) == len(keyword) and len(low) == len(t):
                if not low.startswith(lowered):
                    continue
            elif not t.startswith(keyword):
                continue
            rest = t[len(keyword):]
            if needs_space and (not allow_text_args or not rest[:1].isspace()):
                continue
            args = rest.strip()
            if args and (best is None or len(keyword) > len(best[1])):
                best = (args, keyword, meme)
        if best is None:
            return None
        args, keyword, meme = best
        return {"key": meme["key"], "keyword": keyword, "args": args, "meme": meme}

    def _sweep(self, now):
        """防抖表只增不减，每隔一分钟清掉过期项。"""
        if now - self._debounce_swept < 60:
            return
        self._debounce_swept = now
        for key, stamp in list(self._debounce.items()):
            if now - stamp > DEBOUNCE_KEEP:
                self._debounce.pop(key, None)

    def _accept(self, event, cfg, action):
        """防误触：同一用户短时间内重复指令不响应。"""
        key = (getattr(event, "user_id", None), action)
        now = time.monotonic()
        self._sweep(now)
        if now - self._debounce.get(key, 0.0) < max(0.0, _float(cfg.get("help_debounce_seconds"), 3)):
            return False
        self._debounce[key] = now
        return True

    async def _feedback(self, event, cfg, text, recall=True):
        """失败 / 繁忙提示；error_feedback 关闭时不发，开启时 10 秒后撤回，避免刷屏。"""
        if not cfg.get("error_feedback", True):
            return
        try:
            msg = await self.bot.send(event, [Text(text)])
            data = msg.get("data") if isinstance(msg, dict) else None
            if recall and isinstance(data, dict) and data.get("message_id") and hasattr(self.bot, "delay_recall"):
                await self.bot.delay_recall(msg, interval=10)
        except Exception as exc:
            self.bot.logger.debug(f"[giftoolbox.meme] 发送提示失败: {type(exc).__name__}: {exc}")

    async def _send_menu(self, event, cfg, note=""):
        async with self._menu_lock:
            try:
                page_size = max(1, _int(cfg.get("menu_page_size"), 100))
                paths = await self._menu_paths(cfg, page_size)
                nodes = [Node(content=[Image(file=path)]) for path in paths]
                if note:
                    nodes.insert(0, Node(content=[Text(note)]))
                await self.bot.send(event, nodes)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.bot.logger.warning(f"[giftoolbox.meme] 菜单绘图失败: {type(exc).__name__}: {exc}")
                if note:
                    await self.bot.send(event, [Text(note)])
                await self._send_text_menu(event)

    async def _menu_paths(self, cfg, page_size):
        """按当前指纹、屏蔽目录、提示语与每页条数缓存菜单页；未变化时直接复用已有图片。"""
        hint = str(cfg["menu_hint"]) if "menu_hint" in cfg and cfg["menu_hint"] is not None else meme_menu.USAGE_HINT
        disabled = _str_list(cfg.get("disabled_folders"))
        variant = hashlib.md5(f"{','.join(disabled)}|{hint}".encode("utf-8")).hexdigest()[:8]
        prefix = f"meme_menu_{self._fingerprint or 'none'}_{variant}_p{page_size}"
        names = []
        if await asyncio.to_thread(os.path.isdir, self.menu_dir):
            names = sorted(
                name for name in await asyncio.to_thread(os.listdir, self.menu_dir)
                if name.startswith(prefix + "_") and name.endswith(".png")
            )
        if names:
            return [os.path.join(self.menu_dir, name) for name in names]
        return await meme_menu.ensure_menu_images(
            self.memes, self.menu_dir, page_size=page_size, prefix=prefix,
            hint=hint,
        )

    async def _handle_refresh(self, event, cfg):
        if not self._accept(event, cfg, "refresh"):
            return
        self.schedule_fonts(cfg, force=True)
        _, updated = await self.scan(cfg, force=True)
        if updated:
            status = "表情有更新，菜单已刷新"
        elif updated is None:
            status = "表情无更新"
        else:
            status = "已重新扫描，表情无更新"
        await self._send_menu(event, cfg, f"{status}，共 {len(self.memes)} 个指令")

    async def _handle_help(self, event, cfg):
        if not self._accept(event, cfg, "help"):
            return
        await self._send_menu(event, cfg)

    async def _send_text_menu(self, event):
        text = meme_menu.menu_plain_text(self.memes)
        limit = 1500
        chunks = [text[start:start + limit] for start in range(0, len(text), limit)]
        if len(chunks) <= 2:
            for chunk in chunks:
                await self.bot.send(event, [Text(chunk)])
            return
        # 条目过多时用合并转发发送，避免连续刷屏触发风控
        nodes = [Node(content=[Text(chunk)]) for chunk in chunks[:100]]
        await self.bot.send(event, nodes)

    async def _handle_search(self, event, cfg, query):
        """`meme搜索 关键词`：从上千条表情里按关键词 / key 找出想用的那个。"""
        if not self._accept(event, cfg, "search"):
            return
        hits = meme_menu.search(self.memes, query, limit=max(1, _int(cfg.get("search_limit"), 15)))
        if not hits:
            await self.bot.send(event, [Text(f"没有找到和「{query}」相关的表情")])
            return
        lines = [f"找到 {len(hits)} 个和「{query}」相关的表情："]
        for word, meme in hits:
            tag = meme_menu.usage_tag(meme)
            lines.append(f"· {word}  ({meme['key']})" + (f"  {tag}" if tag else ""))
            others = [keyword for keyword in meme.get("keywords") or [] if keyword != word][:3]
            if others:
                lines.append(f"    还可以用：{' / '.join(others)}")
        await self.bot.send(event, [Text("\n".join(lines))])

    async def on_message(self, event):
        cfg = _cfg(self.config)
        if not _enabled(cfg):
            return
        if isinstance(event, PrivateMessageEvent) and not cfg.get("enable_private", True):
            return
        text = _strip_prefix(_chain_text(event), cfg)
        if not text:
            return
        if not self._scanned:
            await self.scan(cfg)
        if _auto_download_fonts(cfg) and not self._font_checked:
            self.schedule_fonts(cfg)
        if text in self._refresh:
            await self._handle_refresh(event, cfg)
            return
        if text in self._help:
            await self._handle_help(event, cfg)
            return
        for trigger in self._search:
            if text.startswith(trigger) and len(text) > len(trigger):
                await self._handle_search(event, cfg, text[len(trigger):].strip())
                return
        matched = self.match(text, allow_text_args=cfg.get("image_meme_text_args", True) is not False)
        if matched:
            await self._handle_meme(event, matched, cfg)
            return

    async def _handle_meme(self, event, matched, cfg):
        meme, keyword = matched["meme"], matched["keyword"]
        min_img = int(meme.get("min_images") or 0)
        max_img = int(meme.get("max_images") or 0)
        max_txt = int(meme.get("max_texts") or 0)
        raw = matched["args"].strip()
        if not max_txt or not raw:
            texts = []
        elif max_txt == 1:
            texts = [raw]                    # 单段文字取整句，里面可以有空格
        else:
            texts = raw.split()[:max_txt]    # 多段文字按空白切分

        # 同一个人同一个表情短时间内只响应一次
        key = (getattr(event, "user_id", None), "meme:" + matched["key"])
        now = time.monotonic()
        self._sweep(now)
        if now - self._debounce.get(key, 0.0) < MEME_COOLDOWN:
            return
        self._debounce[key] = now

        # 并发与内存：名额满了、或可用内存偏低时，最多排队 queue_wait_seconds 这么久
        limit = max(1, _int(cfg.get("max_concurrent"), 1))
        wait_until = now + max(0.0, _float(cfg.get("queue_wait_seconds"), 8))
        while True:
            now = time.monotonic()
            busy, low = len(self._jobs) >= limit, _memory_low(cfg)
            if not busy and not low:
                break
            if now >= wait_until:
                free = _free_mb()[0]
                # 名额还是满的，或者内存已经见底（生成下去大概率被系统杀掉）才真的拦下；
                # 只是内存偏低的话等过了照样生成，不丢请求
                if busy or (free is not None and free < MEMORY_HARD_FLOOR):
                    if now - self._busy_at >= BUSY_NOTICE_INTERVAL:
                        self._busy_at = now
                        await self._feedback(event, cfg, "表情还在生成中，稍等一下再试～", recall=False)
                    return
                break
            await asyncio.sleep(0.1)

        try:
            result = await self._generate(event, cfg, meme, texts, min_img, max_img)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.bot.logger.warning(f"[giftoolbox.meme] 生成 {matched['key']} 失败: {type(exc).__name__}: {exc}")
            await self._feedback(event, cfg, _fail_text(exc, keyword))
            return
        output_dir = cfg.get("output_dir") or DEFAULT_OUTPUT_DIR
        path = await _run_in_worker(_save, result, output_dir)
        try:
            await self.bot.send(event, [Image(file=path)])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.bot.logger.warning(f"[giftoolbox.meme] 发送 {matched['key']} 失败: {type(exc).__name__}: {exc}")
            return
        # 顺手清理本插件过期临时图（每 10 分钟节流一次），同时由 Eridanus 全局缓存清理定时兜底
        await _run_in_worker(_cleanup_output, output_dir)

    async def _inputs(self, event, meme, min_img, max_img):
        """按「消息里的图片 → 被 @ 者头像 → 发送者头像补位」的顺序凑图，并整理昵称信息。"""
        mentions = _mentions(event)
        urls = []
        if max_img:
            # 只收集真实图片；@头像单独处理，避免混淆 self / user 的语义
            urls = [u for u in await _collect_media(self.bot, event, allow_avatar=False)
                    if isinstance(u, str) and u][:max_img]
            for qq in mentions:
                avatar = _avatar(qq)
                if avatar and len(urls) < max_img and avatar not in urls:
                    urls.append(avatar)
        sender = _avatar(getattr(event, "user_id", None))
        # 双图表情（如撅）：图1=发送者，图2=被 @ 的人；不足时用发送者头像补到最前
        while len(urls) < min_img and sender:
            urls.insert(0, sender)
        if len(urls) < min_img:
            raise MemeError(f"图片不够，这个表情需要 {min_img} 张图")
        datas = await asyncio.gather(*(_download(url) for url in urls), return_exceptions=True)
        fallback_img = next((data for data in datas if isinstance(data, bytes)), None)
        images = [data if isinstance(data, bytes) else fallback_img for data in datas if isinstance(data, bytes) or fallback_img is not None]
        if len(images) < min_img:
            raise MemeError("图片下载失败了，稍后再试试～")
        return images, await self._user_infos(event, mentions)

    async def _user_infos(self, event, mentions):
        """发送者与被 @ 者的昵称；取不到昵称时留空，不影响生成。"""
        sender = getattr(event, "sender", None)
        uid = str(getattr(event, "user_id", "") or "")
        infos = [meme_deps.UserInfo(
            name=_field(sender, "card", "nickname", "name"),
            gender=_field(sender, "sex", "gender") or "unknown",
            uid=uid,
        )]
        seen = {uid} if uid else set()
        for qq in mentions:
            name, gender = await self._member_name(event, qq)
            if qq not in seen:
                seen.add(qq)
                infos.append(meme_deps.UserInfo(name=name, gender=gender or "unknown", uid=qq))
        return infos

    async def _member_name(self, event, qq):
        """查询被 @ 者的群名片 / 昵称，带缓存和超时；失败返回空串。"""
        group_id = getattr(event, "group_id", None)
        cache_key = (group_id, qq)
        hit = self._names.get(cache_key)
        now = time.monotonic()
        if hit and now - hit[1] < NAME_TTL:
            return hit[0], hit[2]
        raw = None
        try:
            if group_id and hasattr(self.bot, "get_group_member_info"):
                raw = await asyncio.wait_for(
                    self.bot.get_group_member_info(group_id=group_id, user_id=int(qq)), NAME_TIMEOUT)
            elif hasattr(self.bot, "get_stranger_info"):
                raw = await asyncio.wait_for(self.bot.get_stranger_info(user_id=int(qq)), NAME_TIMEOUT)
        except Exception:
            raw = None
        data = raw.get("data") if isinstance(raw, dict) else None
        name, gender = "", ""
        if isinstance(data, dict):
            name = _field(data, "card", "nickname", "name")
            gender = _field(data, "sex", "gender")
        if name:
            if len(self._names) >= NAME_CACHE_MAX:
                expired = [k for k, v in self._names.items() if now - v[1] >= NAME_TTL]
                for k in expired:
                    self._names.pop(k, None)
                if len(self._names) >= NAME_CACHE_MAX:
                    self._names.clear()
            self._names[cache_key] = (name, now, gender)
        return name, gender

    async def _generate(self, event, cfg, meme, texts, min_img, max_img):
        """取图 + 线程里生成，整段算一个并发名额；网络取图超时可取消，线程渲染跑完再释放名额。"""
        def render(images, infos):
            entry = meme_deps.load_meme(meme.get("source"), meme.get("key"))
            if entry is None:
                raise MemeError("表情定义加载失败")
            return meme_deps.generate(entry, images=images, texts=texts, user_infos=infos).getvalue()

        slot = object()
        self._jobs.add(slot)
        timeout = max(1.0, _float(cfg.get("generate_timeout"), 60))
        deadline = time.monotonic() + timeout
        try:
            images, infos = await asyncio.wait_for(self._inputs(event, meme, min_img, max_img), timeout)
        except asyncio.TimeoutError:
            self._jobs.discard(slot)
            raise MemeError("获取图片超时了，稍后再试试～") from None
        except BaseException:
            self._jobs.discard(slot)
            raise

        remaining = max(1.0, deadline - time.monotonic())

        def done(task):
            self._jobs.discard(task)
            if not task.cancelled():
                task.exception()      # 超时后线程才结束的异常也要取走，避免 asyncio 报「异常未处理」

        task = asyncio.create_task(asyncio.to_thread(render, images, infos))
        self._jobs.discard(slot)
        self._jobs.add(task)
        task.add_done_callback(done)
        try:
            return await asyncio.wait_for(asyncio.shield(task), remaining)
        except asyncio.TimeoutError:
            raise MemeError("这个表情生成超时了，稍后再试试～") from None


def main(bot: ExtendBot, config: YAMLManager):
    cfg = _cfg(config)
    if not _enabled(cfg):
        bot.logger.info("[giftoolbox.meme] 功能已关闭（meme.config.yaml enable: false）")
        return
    feature = _MemeFeature(bot, config)

    # 启动时/插件重载后的生命周期事件里扫描 memes；首次消息也会兜底扫描。
    @bot.on(LifecycleMetaEvent)
    async def _(event: LifecycleMetaEvent):
        try:
            await feature.scan(_cfg(config))
            feature.schedule_fonts(_cfg(config))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            bot.logger.warning(f"[giftoolbox.meme] 启动扫描失败，将在收到消息时重试: {type(exc).__name__}: {exc}")

    @bot.on(GroupMessageEvent)
    async def _(event: GroupMessageEvent):
        await feature.on_message(event)

    @bot.on(PrivateMessageEvent)
    async def _(event: PrivateMessageEvent):
        await feature.on_message(event)

    # 热重载打开 auto_download_fonts 时立即在后台开始下载，无需等下一次消息或重启
    if _auto_download_fonts(cfg):
        feature.schedule_fonts(cfg)

    bot.logger.info("[giftoolbox.meme] meme-generator 表情功能已加载")

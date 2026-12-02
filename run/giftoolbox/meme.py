# -*- coding: utf-8 -*-
"""meme-generator 表情包功能（giftoolbox 子模块）。

功能默认关闭，由 meme.config.yaml 控制。扫描 memes 目录、生成菜单图片、响应用户
发送的 meme 关键词。复用 giftoolbox 的绘图框架（manshuo_draw）与配置热重载机制。
"""
import asyncio
import os
import time

import httpx

from developTools.event.events import GroupMessageEvent, LifecycleMetaEvent, PrivateMessageEvent
from developTools.message.message_components import At, Image, Mface, Node, Text
from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.random_str import random_str

from .service import meme_menu
from .service import meme_deps
from .giftoolbox import _collect_media


def _cfg(config: YAMLManager) -> dict:
    try:
        plugin = config.giftoolbox
        data = getattr(plugin, "meme.config")
        return data if isinstance(data, dict) else {}
    except (AttributeError, KeyError, TypeError):
        return {}


def _enabled(cfg: dict) -> bool:
    value = cfg.get("enable", False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on", "开", "开启", "启用")
    return bool(value)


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


def _avatar(event):
    for item in event.message_chain:
        if isinstance(item, At) and item.qq:
            return f"https://q1.qlogo.cn/g?b=qq&nk={item.qq}&s=640"
    return None


def _user_avatar(event):
    user_id = getattr(event, "user_id", None)
    return f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640" if user_id else None


class _MemeFeature:
    def __init__(self, bot: ExtendBot, config: YAMLManager):
        self.bot = bot
        self.config = config
        self.memes = []
        self.index_path = ""
        self.menu_dir = ""
        self._debounce = {}
        self._scan_lock = asyncio.Lock()
        self._menu_lock = asyncio.Lock()
        self._scanned = False
        self._fingerprint = None

    @staticmethod
    def _paths(cfg):
        cache = cfg.get("cache_dir") or "data/pictures/giftoolbox"
        os.makedirs(cache, exist_ok=True)
        return (
            os.path.join(cache, cfg.get("menu_index_name") or "meme_menu_index.json"),
            os.path.join(cache, "menu_pages"),
        )

    async def scan(self, cfg, force=False):
        """扫描 memes；返回 (当前指纹, 是否有更新)。"""
        async with self._scan_lock:
            if self._scanned and not force:
                return self._fingerprint, False
            index_path, menu_dir = self._paths(cfg)
            self.index_path, self.menu_dir = index_path, menu_dir
            memes, fingerprint = await asyncio.to_thread(
                meme_menu.scan_memes, cfg.get("memes_dir") or "data/pictures/giftoolbox/memes"
            )
            previous = await asyncio.to_thread(meme_menu.cached_fingerprint, index_path)
            cached = await asyncio.to_thread(meme_menu.load_cached_memes, index_path, fingerprint)
            if cached is not None:
                self.memes = cached
                self._scanned = True
                self._fingerprint = fingerprint
                return fingerprint, False
            updated = previous is not None and previous != fingerprint
            self.memes = memes
            self._fingerprint = fingerprint
            await asyncio.to_thread(meme_menu.save_cached_memes, index_path, memes, fingerprint)
            self._scanned = True
            return fingerprint, updated

    async def on_message(self, event):
        cfg = _cfg(self.config)
        if not _enabled(cfg):
            return
        if isinstance(event, PrivateMessageEvent) and not cfg.get("enable_private", True):
            return
        text = _strip_prefix(_chain_text(event), cfg)
        if not text:
            return
        await self.scan(cfg)

        triggers = [str(t).strip() for t in (cfg.get("help_triggers") or []) if str(t).strip()]
        refresh_triggers = [
            str(t).strip() for t in (cfg.get("refresh_triggers") or ["meme刷新"]) if str(t).strip()
        ]
        if text in refresh_triggers:
            await self._handle_refresh(event, cfg)
            return
        if text in triggers:
            await self._handle_help(event, cfg)
            return
        await self._handle_meme(event, text, cfg)

    def _accept(self, event, cfg, action):
        """防误触：完整匹配指令 + 同一用户短时间内重复指令不响应。"""
        key = (getattr(event, "user_id", None), action)
        try:
            debounce = max(0.0, float(cfg.get("help_debounce_seconds", 3)))
        except (TypeError, ValueError):
            debounce = 3.0
        now = time.monotonic()
        if debounce and now - self._debounce.get(key, 0.0) < debounce:
            return False
        self._debounce[key] = now
        return True

    async def _send_menu(self, event, cfg, note=""):
        async with self._menu_lock:
            try:
                page_size = int(cfg.get("menu_page_size", 100))
            except (TypeError, ValueError):
                page_size = 100
            try:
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
        """按当前指纹缓存菜单页；未更新时直接复用已有图片。"""
        fp = self._fingerprint or "none"
        prefix = "meme_menu_" + fp
        exists = await asyncio.to_thread(os.path.isdir, self.menu_dir)
        if exists:
            names = sorted(
                name for name in await asyncio.to_thread(os.listdir, self.menu_dir)
                if name.startswith(prefix + "_") and name.endswith(".png")
            )
            if names:
                return [os.path.join(self.menu_dir, name) for name in names]
        return await meme_menu.ensure_menu_images(
            self.memes, self.menu_dir, page_size=page_size, prefix=prefix
        )

    async def _handle_refresh(self, event, cfg):
        if not self._accept(event, cfg, "refresh"):
            return
        _, updated = await self.scan(cfg, force=True)
        status = "有更新，已更新菜单" if updated else "无更新，直接发送菜单"
        await self._send_menu(event, cfg, f"{status}，共 {len(self.memes)} 个指令")

    async def _handle_help(self, event, cfg):
        if not self._accept(event, cfg, "help"):
            return
        await self._send_menu(event, cfg)

    async def _send_text_menu(self, event):
        text = meme_menu.menu_body(self.memes)
        limit = 1500
        for start in range(0, len(text), limit):
            await self.bot.send(event, [Text(text[start:start + limit])])

    async def _handle_meme(self, event, text, cfg):
        matched = self._match(text)
        if not matched or not matched.get("key"):
            return
        meme_info = matched["meme"]
        try:
            need = int(meme_info.get("min_images") or meme_info.get("max_images") or 0)
        except (TypeError, ValueError):
            need = 0
        raw_args = matched.get("args", "").strip()
        # 纯文字 meme 的参数是整句；图片 meme 的参数按空格切分兼容多段输入
        if need == 0 and (meme_info.get("min_texts") or meme_info.get("max_texts")):
            texts = [raw_args] if raw_args else []
        else:
            texts = [part for part in raw_args.split() if part]
        key = (getattr(event, "user_id", None), "meme:" + matched["key"])
        now = time.monotonic()
        if now - self._debounce.get(key, 0.0) < 1.0:
            return
        self._debounce[key] = now
        try:
            # 只收集真实图片；@头像单独处理，避免混淆 self / user 的语义。
            urls = await _collect_media(self.bot, event, allow_avatar=False) if need else []
            urls = urls[:need]
            mentioned = _avatar(event)
            sender = _user_avatar(event)
            # 双图 meme（如撅）：图1=发送者，图2=被@的人。
            # 有额外上传的图片时优先保留，@头像放到末尾，缺的用发送者头像补到最前。
            if mentioned and len(urls) < need and mentioned not in urls:
                urls.append(mentioned)
            while len(urls) < need and sender:
                urls.insert(0, sender)
            images = []
            for url in urls:
                try:
                    images.append(await self._download(url, cfg))
                except Exception:
                    if images:
                        images.append(images[0])
            if need and len(images) < need:
                raise ValueError(f"图片不足（需要 {need} 张，拿到 {len(images)} 张）")
            result = await asyncio.to_thread(
                self._generate, matched["key"], images, cfg, texts, meme_info
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.bot.logger.warning(f"[giftoolbox.meme] 生成 {matched['key']} 失败: {type(exc).__name__}: {exc}")
            return
        ext = self._ext(result)
        cache = cfg.get("cache_dir") or "data/pictures/giftoolbox"
        os.makedirs(cache, exist_ok=True)
        path = os.path.join(cache, f"meme_{random_str(12)}.{ext}")
        with open(path, "wb") as file:
            file.write(result)
        await self.bot.send(event, [Image(file=path)])

    def _match(self, text):
        """图片 meme 整句精确匹配防误触；纯文字 meme 支持「关键词 + 文字」前缀匹配。"""
        t = (text or "").strip()
        best = None
        for meme in self.memes:
            for keyword in meme.get("keywords") or []:
                keyword = str(keyword).strip()
                if not keyword:
                    continue
                is_text_only = not (meme.get("min_images") or meme.get("max_images")) and (meme.get("min_texts") or meme.get("max_texts"))
                if is_text_only:
                    # 纯文字 meme：关键词后必须紧跟非空文字参数
                    if not t.startswith(keyword):
                        continue
                    arg = t[len(keyword):].strip()
                    if not arg:
                        continue
                    score = len(keyword)
                else:
                    # 图片 meme：整句匹配，避免「撅：（）撅」这类误触
                    if t != keyword:
                        continue
                    arg = ""
                    score = len(keyword) + 1000
                if best is None or score > best[0]:
                    best = (score, keyword, meme, arg)
        if not best:
            return None
        _, keyword, meme, arg = best
        return {"key": meme.get("key") or keyword, "args": arg, "meme": meme}

    async def _download(self, source, cfg):
        source = str(source)
        if not source.lower().startswith(("http://", "https://")):
            source = source[7:] if source.startswith("file://") else source
            with open(source, "rb") as file:
                return file.read()
        timeout = float(cfg.get("request_timeout", 30))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(source)
            resp.raise_for_status()
            return resp.content

    def _generate(self, key, images, cfg, texts=None, meme=None):
        """用内置兼容层直接生成表情，不再依赖外部 meme-generator 服务。"""
        source = (meme or {}).get("source")
        if not source:
            raise ValueError(f"meme {key} 缺少定义文件路径")
        loaded = meme_deps.load_meme(source)
        target_key = loaded["key"] if loaded else key
        output = meme_deps.generate(
            target_key,
            images=images or [],
            texts=texts or [],
        )
        return output.getvalue()

    @staticmethod
    def _ext(data):
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "png"
        if data[:3] == b"\xff\xd8\xff":
            return "jpg"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "gif"
        return "png"


def main(bot: ExtendBot, config: YAMLManager):
    cfg = _cfg(config)
    if not _enabled(cfg):
        bot.logger.info("[giftoolbox.meme] 功能已关闭（meme.config.yaml enable: false）")
        return
    feature = _MemeFeature(bot, config)

    # 启动时/插件重载后的生命周期事件里扫描 memes；首次消息也会兜底扫描。
    @bot.on(LifecycleMetaEvent)
    async def _(event: LifecycleMetaEvent):
        await feature.scan(cfg)

    @bot.on(GroupMessageEvent)
    async def _(event: GroupMessageEvent):
        await feature.on_message(event)

    @bot.on(PrivateMessageEvent)
    async def _(event: PrivateMessageEvent):
        await feature.on_message(event)

    bot.logger.info("[giftoolbox.meme] meme-generator 表情功能已加载")

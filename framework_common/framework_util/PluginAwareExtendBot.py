import gc
import hashlib
import os
import sys
import asyncio
import importlib
import importlib.util
import traceback

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, List, Callable, Any, Set, Optional, Tuple
import time
import weakref
from framework_common.utils.install_and_import import install_and_import
from framework_common.framework_util.main_func_detector import load_main_functions
watchdog = install_and_import("watchdog")
import psutil
from watchdog.watchmedo import load_config


from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import logging
from threading import Lock, Timer
from concurrent.futures import ThreadPoolExecutor

from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from framework_common.utils.system_logger import get_logger


class LoadStrategy(Enum):
    """插件加载策略"""
    ALL_AT_ONCE = "all_at_once"
    BATCH_LOADING = "batch_loading"
    MEMORY_AWARE = "memory_aware"


@dataclass
class PluginLoadConfig:
    """插件加载配置"""
    batch_size: int = 4  # 每批加载的插件数量
    batch_delay: float| int = 2.0  # 批次间延迟（秒）
    max_retries: int = 3  # 最大重试次数
    retry_delay: float | int = 1.0  # 重试延迟（秒）
    memory_threshold_mb: int = 100  # 内存阈值（MB）
    enable_gc_between_batches: bool = True  # 批次间是否强制垃圾回收
    load_strategy: LoadStrategy = LoadStrategy.BATCH_LOADING


@dataclass
class PluginLoadResult:
    """插件加载结果"""
    plugin_name: str
    success: bool
    error: str = None
    retry_count: int = 0
    load_time: float = 0.0
    memory_used: float = 0.0


class MemoryMonitor:
    """内存监控器"""

    @staticmethod
    def get_memory_usage() -> float:
        try:
            process = psutil.Process()
            return process.memory_info().rss / 1024 / 1024
        except:
            return 0.0

    @staticmethod
    def get_available_memory() -> float:
        try:
            return psutil.virtual_memory().available / 1024 / 1024
        except:
            return 1000.0

    @staticmethod
    def is_memory_sufficient(threshold_mb: int = 100) -> bool:
        return MemoryMonitor.get_available_memory() > threshold_mb

    @staticmethod
    def get_detailed_memory_info():
        """获取详细的内存信息"""
        try:
            process = psutil.Process()
            memory_info = process.memory_info()
            return {
                'rss': memory_info.rss / 1024 / 1024,  # 物理内存
                'vms': memory_info.vms / 1024 / 1024,  # 虚拟内存
                'percent': process.memory_percent(),  # 内存占用百分比
                'available': psutil.virtual_memory().available / 1024 / 1024
            }
        except:
            return None

    @staticmethod
    def calculate_memory_diff(before, after):
        """计算内存差异"""
        if not before or not after:
            return None
        return {
            'rss_diff': after['rss'] - before['rss'],
            'vms_diff': after['vms'] - before['vms'],
            'percent_diff': after['percent'] - before['percent']
        }
def _infer_plugin_name_from_func(func) -> Optional[str]:
    """根据处理器所属模块（如 run.streaming_media.Link_parsing）推断插件名，消除并发加载竞态。"""
    mod = getattr(func, "__module__", "") or ""
    if mod.startswith("run."):
        parts = mod.split(".")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return None


def _handler_source_fingerprint(func) -> Optional[tuple]:
    """按模块+限定名+源码文件+首行号生成指纹，阻止同一源码位置的处理器被重复注册到 event_bus。"""
    code = getattr(func, "__code__", None)
    if code is None:
        return None
    filename = os.path.normcase(os.path.abspath(code.co_filename)) if code.co_filename else ""
    return (
        getattr(func, "__module__", ""),
        getattr(func, "__qualname__", getattr(func, "__name__", "")),
        filename,
        code.co_firstlineno,
    )


def _evict_duplicate_handler_locked(bot, event, func) -> int:
    """在持有 bot._handler_lock 的前提下，移除同源码指纹的旧处理器，避免热重载/重试产生双份注册。"""
    fp = _handler_source_fingerprint(func)
    if fp is None or not hasattr(bot, "event_bus") or not hasattr(bot.event_bus, "handlers"):
        return 0
    existing_set = bot.event_bus.handlers.get(event)
    if not existing_set:
        return 0

    stale = [h for h in list(existing_set) if h is not func and _handler_source_fingerprint(h) == fp]
    for old in stale:
        existing_set.discard(old)
        if hasattr(bot, "_plugin_handlers"):
            for emap in bot._plugin_handlers.values():
                if event in emap:
                    emap[event].discard(old)
    return len(stale)


class PluginAwareExtendBot(ExtendBot):
    """继承ExtendBot，添加插件感知的事件管理功能"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 插件名 -> {事件类型: {处理器函数}}
        self._plugin_handlers: Dict[str, Dict[type, Set[Callable]]] = {}
        self._current_plugin: str = None
        self._handler_lock = Lock()

    def _set_current_plugin(self, plugin_name: str):
        """设置当前正在加载的插件名（内部使用）"""
        self._current_plugin = plugin_name

    def _clear_current_plugin(self):
        """清除当前插件名（内部使用）"""
        self._current_plugin = None

    def on(self, event):
        """重写on方法，添加插件感知功能"""

        def decorator(func):
            with self._handler_lock:
                _evict_duplicate_handler_locked(self, event, func)
                # 调用父类的on方法注册事件
                result = super(PluginAwareExtendBot, self).on(event)(func)

                # 优先按模块名识别插件归属，避免并发加载时 _current_plugin 被其他插件覆盖
                plugin_name = _infer_plugin_name_from_func(func) or self._current_plugin
                if plugin_name:
                    if plugin_name not in self._plugin_handlers:
                        self._plugin_handlers[plugin_name] = {}
                    if event not in self._plugin_handlers[plugin_name]:
                        self._plugin_handlers[plugin_name][event] = set()
                    self._plugin_handlers[plugin_name][event].add(func)

            return result

        return decorator

    def _unload_plugin_handlers(self, plugin_name: str):
        """卸载指定插件的所有事件处理器（内部使用）"""
        with self._handler_lock:
            if plugin_name not in self._plugin_handlers:
                return 0

            handler_count = 0
            plugin_handlers_map = self._plugin_handlers[plugin_name]

            for event_type, handlers in plugin_handlers_map.items():
                if event_type in self.event_bus.handlers:
                    # 从事件总线中移除这些处理器
                    for handler in handlers:
                        self.event_bus.handlers[event_type].discard(handler)
                        handler_count += 1

                    # 如果该事件类型没有处理器了，清理空集合
                    if not self.event_bus.handlers[event_type]:
                        del self.event_bus.handlers[event_type]

            # 清理插件的处理器记录
            del self._plugin_handlers[plugin_name]
            return handler_count

    def _get_plugin_handlers_count(self, plugin_name: str) -> int:
        """获取插件注册的处理器数量（内部使用）"""
        with self._handler_lock:
            if plugin_name not in self._plugin_handlers:
                return 0
            return sum(len(handlers) for handlers in self._plugin_handlers[plugin_name].values())


class PluginManager:
    def __init__(self, bot: ExtendBot, config: YAMLManager,
                 plugins_dir: str = "run",
                 load_config: PluginLoadConfig = None):
        # 如果传入的不是PluginAwareExtendBot，则需要动态增强原bot
        if isinstance(bot, PluginAwareExtendBot):
            self.bot = bot
        else:
            # 直接在原bot实例上添加插件感知功能，而不是创建新实例
            self._enhance_bot_instance(bot)
            self.bot = bot

        self.config = config
        self.plugins_dir = Path(plugins_dir)
        self.loaded_plugins: Dict[str, Dict] = {}
        self.plugin_lock = Lock()
        self.executor = ThreadPoolExecutor(max_workers=10)
        self.observer = None

        # 文件指纹缓存与尾部防抖状态，防止伪修改事件与多文件连续触发导致热重载雪崩
        self._file_mod_times: Dict[str, float] = {}
        self._file_fingerprints: Dict[str, Tuple[int, int, str]] = {}
        self._fp_lock = Lock()
        self._reload_debounce_time = 1.2  # 插件级尾部静默防抖窗口（秒）
        self._debounce_timers: Dict[str, Timer] = {}
        self._pending_changed_files: Dict[str, Set[str]] = {}
        self._reload_semaphores: Dict[int, asyncio.Semaphore] = {}
        self._max_concurrent_reloads = 2
        self._fallback_reload_executor: Optional[ThreadPoolExecutor] = None

        # 设置日志
        self.logger = get_logger("PluginManager")

        # 确保插件目录存在
        self.plugins_dir.mkdir(exist_ok=True)

        # 添加新属性
        self.load_config = load_config or PluginLoadConfig()
        self.failed_plugins: Dict[str, PluginLoadResult] = {}
        self.memory_monitor = MemoryMonitor()
        self.load_statistics = {
            'total_attempts': 0,
            'successful_loads': 0,
            'failed_loads': 0,
            'retry_count': 0,
            'total_memory_used': 0.0
        }
        # 配置文件变更时不触发热重载的插件列表
        self._yaml_reload_excluded_plugins: Set[str] = {
            'resource_collector',
            'scheduled_tasks',
            'live2d',
        }
        """
        内存监控
        """
        # 插件内存跟踪
        self.plugin_memory_usage: Dict[str, Dict] = {}
        self.memory_snapshots: Dict[str, Dict] = {}
        self._plugin_op_locks: Dict[tuple, asyncio.Lock] = {}
        self._reload_state_lock = Lock()
        self._reloading_plugins: Set[str] = set()
        self._pending_reloads: Set[str] = set()

    def _get_plugin_op_lock(self, plugin_name: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        key = (loop_id, plugin_name)
        with self.plugin_lock:
            lock = self._plugin_op_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._plugin_op_locks[key] = lock
            return lock

    def _get_reload_semaphore(self) -> asyncio.Semaphore:
        """限制同一事件循环下并行热重载插件数量，防止导入锁争抢与线程池耗尽。"""
        loop_id = id(asyncio.get_running_loop())
        with self.plugin_lock:
            sem = self._reload_semaphores.get(loop_id)
            if sem is None:
                sem = asyncio.Semaphore(max(1, int(self._max_concurrent_reloads)))
                self._reload_semaphores[loop_id] = sem
            return sem

    @staticmethod
    def _ignored_watch_dirs() -> Set[str]:
        return {"data", "log", "logs", "cache", "__pycache__", ".git", "temp", "tmp"}

    @staticmethod
    def _norm_path_key(file_path: Path) -> str:
        return os.path.normcase(os.path.abspath(str(file_path)))

    def _snapshot_plugin_files(self, plugin_name: Optional[str] = None) -> None:
        """对插件目录下的 .py 源码建立 (mtime_ns, size, blake2b) 内容指纹基线。"""
        base_dir = (self.plugins_dir / plugin_name) if plugin_name else self.plugins_dir
        if not base_dir.is_dir():
            return
        ignored = self._ignored_watch_dirs()
        collected: Dict[str, Tuple[int, int, str]] = {}
        for root, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in ignored and not d.startswith('.')]
            for fname in files:
                if not fname.lower().endswith('.py'):
                    continue
                fp = Path(root) / fname
                try:
                    st = fp.stat()
                    data = fp.read_bytes()
                    digest = hashlib.blake2b(data, digest_size=16).hexdigest()
                    collected[self._norm_path_key(fp)] = (st.st_mtime_ns, st.st_size, digest)
                except OSError:
                    continue
        if collected:
            with self._fp_lock:
                self._file_fingerprints.update(collected)

    def _has_py_file_actually_changed(self, file_path: Path) -> bool:
        """
        严格校验 .py 文件内容哈希是否真实变化：
        彻底过滤 Windows Defender / 杀毒扫描 / 同步工具 / ACL / 时间戳刷新触发的伪 on_modified 事件。
        """
        key = self._norm_path_key(file_path)
        try:
            st = file_path.stat()
        except OSError:
            return False

        with self._fp_lock:
            prev = self._file_fingerprints.get(key)
        if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
            return False

        try:
            data = file_path.read_bytes()
        except OSError:
            return False

        digest = hashlib.blake2b(data, digest_size=16).hexdigest()
        with self._fp_lock:
            prev = self._file_fingerprints.get(key)
            self._file_fingerprints[key] = (st.st_mtime_ns, st.st_size, digest)

        if prev is not None and prev[2] == digest:
            # 仅文件属性或时间戳被触碰，源码字节完全未变
            return False
        return True

    def _request_debounced_reload(self, plugin_name: str, reason: str = "") -> None:
        """按插件粒度做尾部静默防抖：多文件或 .py + .yaml 连续变更合并为一次热重载。"""
        with self._reload_state_lock:
            reasons = self._pending_changed_files.setdefault(plugin_name, set())
            if reason:
                reasons.add(reason)
            old_timer = self._debounce_timers.get(plugin_name)
            if old_timer is not None:
                old_timer.cancel()
            timer = Timer(self._reload_debounce_time, self._flush_debounced_reload, args=(plugin_name,))
            timer.daemon = True
            self._debounce_timers[plugin_name] = timer
            timer.start()

    def _flush_debounced_reload(self, plugin_name: str) -> None:
        with self._reload_state_lock:
            self._debounce_timers.pop(plugin_name, None)
            reasons = sorted(self._pending_changed_files.pop(plugin_name, set()))

        if not reasons:
            detail = "文件变更"
        elif len(reasons) == 1:
            detail = f"文件 {reasons[0]} 变更"
        else:
            preview = ", ".join(reasons[:4]) + (f" 等 {len(reasons)} 项" if len(reasons) > 4 else "")
            detail = f"{len(reasons)} 项文件变更 ({preview})"

        self.logger.info(f"检测到插件 {plugin_name} {detail}，触发防抖热重载...")
        self._schedule_reload(plugin_name)

    def _enhance_bot_instance(self, bot: ExtendBot):
        """动态增强现有bot实例，添加插件感知功能"""
        # 添加插件相关属性
        bot._plugin_handlers = {}
        bot._current_plugin = None
        bot._handler_lock = Lock()

        # 保存原始的on方法
        bot._original_on = bot.on

        # 定义新的on方法
        def enhanced_on(event):
            def decorator(func):
                with bot._handler_lock:
                    _evict_duplicate_handler_locked(bot, event, func)
                    # 调用原始的on方法注册事件
                    result = bot._original_on(event)(func)

                    # 优先从模块路径推断归属插件，消除批量并发加载时 _current_plugin 竞态
                    plugin_name = _infer_plugin_name_from_func(func) or getattr(bot, '_current_plugin', None)
                    if plugin_name:
                        if plugin_name not in bot._plugin_handlers:
                            bot._plugin_handlers[plugin_name] = {}
                        if event not in bot._plugin_handlers[plugin_name]:
                            bot._plugin_handlers[plugin_name][event] = set()
                        bot._plugin_handlers[plugin_name][event].add(func)

                return result

            return decorator

        # 定义插件管理方法
        def _set_current_plugin(plugin_name: str):
            bot._current_plugin = plugin_name

        def _clear_current_plugin():
            bot._current_plugin = None

        def _unload_plugin_handlers(plugin_name: str):
            """改进的处理器清理方法"""
            if not hasattr(bot, '_plugin_handlers'):
                return 0

            with bot._handler_lock:
                handler_count = 0

                # 方法1: 使用插件记录的方式清理
                if plugin_name in bot._plugin_handlers:
                    plugin_handlers_map = bot._plugin_handlers[plugin_name]
                    self.logger.debug(f"开始清理插件 {plugin_name} 的事件处理器")

                    for event_type, handlers in plugin_handlers_map.items():
                        self.logger.debug(f"事件类型 {event_type.__name__}: 需要清理 {len(handlers)} 个处理器")

                        if event_type in bot.event_bus.handlers:
                            original_count = len(bot.event_bus.handlers[event_type])

                            # 从事件总线中移除这些处理器
                            for handler in handlers:
                                if handler in bot.event_bus.handlers[event_type]:
                                    bot.event_bus.handlers[event_type].discard(handler)
                                    handler_count += 1
                                    self.logger.debug(f"已移除处理器: {handler.__name__}")

                            final_count = len(bot.event_bus.handlers[event_type])
                            self.logger.debug(
                                f"事件类型 {event_type.__name__}: 清理前 {original_count} 个，清理后 {final_count} 个")

                            # 如果该事件类型没有处理器了，清理空集合
                            if not bot.event_bus.handlers[event_type]:
                                del bot.event_bus.handlers[event_type]
                                self.logger.debug(f"已删除空的事件类型: {event_type.__name__}")

                    # 清理插件的处理器记录
                    del bot._plugin_handlers[plugin_name]

                # 方法2: 强制按模块名清理（备用方案）
                force_cleared = _force_clear_all_handlers_for_plugin(plugin_name)
                handler_count += force_cleared

                if force_cleared > 0:
                    self.logger.warning(f"强制清理了额外的 {force_cleared} 个处理器")

                self.logger.debug(f"插件 {plugin_name} 的处理器清理完成，共清理 {handler_count} 个")
                return handler_count

        def _force_clear_all_handlers_for_plugin(plugin_name: str):
            """强制清理插件的所有处理器（按模块名匹配）"""
            if not hasattr(bot, 'event_bus') or not hasattr(bot.event_bus, 'handlers'):
                return 0

            cleared_count = 0
            module_prefix = f"run.{plugin_name}"

            # 遍历所有事件类型的处理器
            for event_type in list(bot.event_bus.handlers.keys()):
                handlers_to_remove = set()

                for handler in list(bot.event_bus.handlers[event_type]):
                    # 检查处理器所属的模块
                    if hasattr(handler, '__module__') and handler.__module__:
                        if (handler.__module__.startswith(module_prefix + ".") or
                                handler.__module__ == module_prefix):
                            handlers_to_remove.add(handler)

                # 移除找到的处理器
                for handler in handlers_to_remove:
                    if handler in bot.event_bus.handlers[event_type]:
                        bot.event_bus.handlers[event_type].discard(handler)
                        cleared_count += 1
                        self.logger.debug(f"强制清理处理器: {handler.__name__} (模块: {handler.__module__})")

                # 如果该事件类型没有处理器了，清理空集合
                if not bot.event_bus.handlers[event_type]:
                    del bot.event_bus.handlers[event_type]

            return cleared_count

        def _get_plugin_handlers_count(plugin_name: str) -> int:
            if not hasattr(bot, '_plugin_handlers'):
                return 0
            with bot._handler_lock:
                if plugin_name not in bot._plugin_handlers:
                    return 0
                return sum(len(handlers) for handlers in bot._plugin_handlers[plugin_name].values())

        # 动态添加方法到bot实例
        bot.on = enhanced_on
        bot._set_current_plugin = _set_current_plugin
        bot._clear_current_plugin = _clear_current_plugin
        bot._unload_plugin_handlers = _unload_plugin_handlers
        bot._get_plugin_handlers_count = _get_plugin_handlers_count
        bot._force_clear_all_handlers_for_plugin = _force_clear_all_handlers_for_plugin

    async def start(self):
        """启动插件管理器"""
        self.logger.info(f"启动优化插件管理器 (策略: {self.load_config.load_strategy.value})")
        self.bot.loop = asyncio.get_running_loop()

        # 记录初始内存使用
        initial_memory = self.memory_monitor.get_memory_usage()
        self.logger.info(f"初始内存使用: {initial_memory:.2f} MB")

        # 根据策略加载插件
        if self.load_config.load_strategy == LoadStrategy.BATCH_LOADING:
            await self.batch_load_all_plugins()
        elif self.load_config.load_strategy == LoadStrategy.MEMORY_AWARE:
            await self.memory_aware_load_plugins()
        else:
            await self.load_all_plugins()

        # 启动文件监控（先建立内容指纹基线再启动监听）
        self.start_file_watcher()

        # 注册 YAML 配置变更回调，当插件配置文件被修改时触发插件重载
        self.config.register_reload_callback(self._on_yaml_changed, key=f"plugin_manager:{id(self)}")

        # 输出加载统计
        self._log_load_statistics()
        # 启动定期内存监控
        await self.start_memory_monitoring()

    def _on_yaml_changed(self, plugin_name: str):
        """YAML 配置文件变更时触发对应插件的防抖重载"""
        if not plugin_name:
            return
        if plugin_name in self._yaml_reload_excluded_plugins:
            self.logger.debug(f"插件 {plugin_name} 在配置变更排除列表中，跳过重载")
            return
        if plugin_name in self.loaded_plugins or plugin_name in self.failed_plugins:
            self._request_debounced_reload(plugin_name, reason="配置文件")

    async def stop(self):
        """停止插件管理器"""
        self.logger.info("停止插件管理器...")

        with self._reload_state_lock:
            for timer in self._debounce_timers.values():
                try:
                    timer.cancel()
                except Exception:
                    pass
            self._debounce_timers.clear()
            self._pending_changed_files.clear()

        if self.observer:
            self.observer.stop()
            self.observer.join()

        if self._fallback_reload_executor is not None:
            self._fallback_reload_executor.shutdown(wait=False)
            self._fallback_reload_executor = None

        self.executor.shutdown(wait=True)

    def start_file_watcher(self):
        """启动文件监控以支持热重载"""
        self._snapshot_plugin_files()

        class PluginFileHandler(FileSystemEventHandler):
            def __init__(self, plugin_manager):
                self.plugin_manager = plugin_manager

            def _handle_py_event(self, raw_path: str):
                file_path = Path(raw_path)
                if file_path.suffix.lower() != '.py' or not self._is_plugin_file(file_path):
                    return
                plugin_name = self._get_plugin_name_from_path(file_path)
                if not plugin_name:
                    return
                if not self.plugin_manager._has_py_file_actually_changed(file_path):
                    return
                self.plugin_manager._file_mod_times[str(file_path)] = time.time()
                self.plugin_manager._request_debounced_reload(plugin_name, reason=file_path.name)

            def on_modified(self, event):
                if event.is_directory:
                    return
                self._handle_py_event(event.src_path)

            def on_moved(self, event):
                if event.is_directory:
                    return
                dest = getattr(event, "dest_path", None)
                if dest:
                    self._handle_py_event(dest)

            def _is_plugin_file(self, file_path: Path) -> bool:
                """检查是否是插件相关的文件"""
                try:
                    # 确保文件在run目录下的某个插件目录中
                    relative_path = file_path.resolve().relative_to(self.plugin_manager.plugins_dir.resolve())
                    parts = relative_path.parts

                    # 忽略插件产生的数据、日志与缓存子目录，避免插件写数据自发触发热重载
                    ignored_dirs = self.plugin_manager._ignored_watch_dirs()
                    if any(part in ignored_dirs for part in parts[1:-1]):
                        return False

                    # 至少要有两个部分：插件目录名和文件名
                    if len(parts) >= 2:
                        plugin_dir = self.plugin_manager.plugins_dir / parts[0]
                        return plugin_dir.is_dir() and (plugin_dir / "__init__.py").exists()

                    return False
                except ValueError:
                    # 文件不在plugins_dir中
                    return False

            def _get_plugin_name_from_path(self, file_path: Path) -> str:
                """从文件路径提取插件名"""
                try:
                    relative_path = file_path.resolve().relative_to(self.plugin_manager.plugins_dir.resolve())
                    return relative_path.parts[0]  # 第一部分就是插件目录名
                except (ValueError, IndexError):
                    return None

        self.observer = Observer()
        # 递归监控run目录及其子目录
        self.observer.schedule(
            PluginFileHandler(self),
            str(self.plugins_dir),
            recursive=True  # 改为True，监控所有子目录
        )
        self.observer.start()
        self.logger.info("文件监控已启动（内容哈希防误报 + 插件级尾部防抖）")



    async def load_all_plugins(self):
        """加载所有插件"""
        self.logger.info("开始加载所有插件...")

        # 只检查run文件夹下第一层的目录，不递归
        plugin_dirs = [d for d in self.plugins_dir.iterdir()
                       if d.is_dir() and not d.name.startswith('.')]

        # 使用异步方式并发加载插件
        tasks = []
        for plugin_dir in plugin_dirs:
            # 确保该目录有__init__.py文件才加载
            if (plugin_dir / "__init__.py").exists():
                task = self.load_plugin(plugin_dir.name)
                tasks.append(task)
            else:
                self.logger.debug(f"跳过目录 '{plugin_dir.name}' - 缺少 __init__.py 文件")

        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 统计加载结果
            success_count = sum(1 for r in results if r is True)
            self.logger.info(f"插件加载完成: 成功 {success_count}/{len(tasks)}")
        else:
            self.logger.info("未找到可加载的插件")

    async def batch_load_all_plugins(self):
        """分批加载所有插件"""
        self.logger.info("开始分批加载插件...")

        all_plugins = self._discover_plugins()
        if not all_plugins:
            self.logger.info("未找到可加载的插件")
            return

        total_batches = (len(all_plugins) + self.load_config.batch_size - 1) // self.load_config.batch_size

        for batch_idx in range(total_batches):
            start_idx = batch_idx * self.load_config.batch_size
            end_idx = min(start_idx + self.load_config.batch_size, len(all_plugins))
            batch_plugins = all_plugins[start_idx:end_idx]

            self.logger.info(f"加载批次 {batch_idx + 1}/{total_batches}: {batch_plugins}")

            # 检查内存是否充足
            # 检查内存是否充足
            if not self.memory_monitor.is_memory_sufficient(self.load_config.memory_threshold_mb):
                self.logger.warning(f"内存不足，批次 {batch_idx + 1} 将逐个加载")

                for plugin_name in batch_plugins:
                    try:
                        result = await self.load_plugin_with_retry(plugin_name)
                        if result.success:
                            self.logger.info(f"插件 {plugin_name} 在内存不足情况下成功加载")
                        else:
                            self.logger.error(f"插件 {plugin_name} 在内存不足情况下加载失败")
                        await self._force_garbage_collection()
                    except Exception as e:
                        self.logger.error(f"逐个加载插件 {plugin_name} 时发生错误: {e}")
                continue

            # 并发加载当前批次的插件
            batch_tasks = [self.load_plugin_with_retry(name) for name in batch_plugins]
            batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)

            # 统计批次结果
            successful_in_batch = sum(1 for r in batch_results if isinstance(r, PluginLoadResult) and r.success)
            self.logger.info(f"批次 {batch_idx + 1} 完成: {successful_in_batch}/{len(batch_plugins)} 成功")

            # 批次间清理和延迟
            if batch_idx < total_batches - 1:
                if self.load_config.enable_gc_between_batches:
                    await self._force_garbage_collection()

                if self.load_config.batch_delay > 0:
                    await asyncio.sleep(self.load_config.batch_delay)

    async def memory_aware_load_plugins(self):
        """内存感知的插件加载"""
        self.logger.info("开始内存感知加载插件...")

        all_plugins = self._discover_plugins()
        loaded_count = 0

        for plugin_name in all_plugins:
            # 检查可用内存
            available_memory = self.memory_monitor.get_available_memory()

            if available_memory < self.load_config.memory_threshold_mb:
                self.logger.warning(f"内存不足 ({available_memory:.2f}MB)，暂停加载插件 {plugin_name}")

                # 尝试垃圾回收释放内存
                await self._force_garbage_collection()

                # 重新检查内存
                available_memory = self.memory_monitor.get_available_memory()
                if available_memory < self.load_config.memory_threshold_mb:
                    self.logger.error(f"内存回收后仍不足，跳过插件 {plugin_name}")
                    continue

            # 加载插件
            result = await self.load_plugin_with_retry(plugin_name)
            if result.success:
                loaded_count += 1
                self.logger.info(f"已加载 {loaded_count}/{len(all_plugins)} 个插件")

            await asyncio.sleep(0.1)  # 小延迟

    async def load_plugin_with_retry(self, plugin_name: str) -> PluginLoadResult:
        """带重试机制的插件加载"""


        result = PluginLoadResult(plugin_name=plugin_name, success=False)

        for attempt in range(self.load_config.max_retries + 1):
            try:
                start_time = time.time()

                # 记录加载前的详细内存信息
                memory_before = self.memory_monitor.get_detailed_memory_info()
                gc_before = len(gc.get_objects())  # 记录对象数量

                success = await self.load_plugin(plugin_name)

                if success:
                    # 记录加载后的详细内存信息
                    memory_after = self.memory_monitor.get_detailed_memory_info()
                    gc_after = len(gc.get_objects())

                    memory_diff = self.memory_monitor.calculate_memory_diff(memory_before, memory_after)

                    # 保存插件内存使用信息
                    self.plugin_memory_usage[plugin_name] = {
                        'memory_before': memory_before,
                        'memory_after': memory_after,
                        'memory_diff': memory_diff,
                        'object_count_diff': gc_after - gc_before,
                        'load_time': time.time() - start_time,
                        'load_timestamp': time.time(),
                        'retry_count': attempt
                    }

                    result.success = True
                    result.load_time = time.time() - start_time
                    result.memory_used = memory_diff['rss_diff'] if memory_diff else 0
                    result.retry_count = attempt

                    #self.logger.info(
                        #f"插件 {plugin_name} 内存使用: RSS +{memory_diff['rss_diff']:.2f}MB, 对象 +{gc_after - gc_before}")

                    return result
                else:
                    raise Exception("插件加载返回False")

            except Exception as e:
                result.error = str(e)
                result.retry_count = attempt

                self.logger.warning(
                    f"插件 {plugin_name} 加载失败 (尝试 {attempt + 1}/{self.load_config.max_retries + 1}): {str(e)}")

                if attempt < self.load_config.max_retries:
                    await self._force_garbage_collection()
                    await asyncio.sleep(self.load_config.retry_delay * (attempt + 1))
                    self.load_statistics['retry_count'] += 1

        # 所有重试都失败了
        self.failed_plugins[plugin_name] = result
        self.load_statistics['failed_loads'] += 1
        self.logger.error(f"插件 {plugin_name} 加载最终失败")
        return result

    def get_plugin_memory_usage(self, plugin_name: str = None) -> Dict:
        """获取插件内存使用情况"""
        if plugin_name:
            return self.plugin_memory_usage.get(plugin_name, {})
        else:
            return dict(self.plugin_memory_usage)

    def get_memory_usage_report(self) -> Dict:
        """生成内存使用报告"""
        total_memory_increase = 0
        total_objects_increase = 0
        plugin_rankings = []

        for plugin_name, usage_info in self.plugin_memory_usage.items():
            memory_diff = usage_info.get('memory_diff', {})
            rss_diff = memory_diff.get('rss_diff', 0)
            obj_diff = usage_info.get('object_count_diff', 0)

            total_memory_increase += rss_diff
            total_objects_increase += obj_diff

            plugin_rankings.append({
                'plugin_name': plugin_name,
                'memory_increase_mb': rss_diff,
                'object_increase': obj_diff,
                'load_time': usage_info.get('load_time', 0),
                'event_handlers': self.bot._get_plugin_handlers_count(plugin_name)
            })

        # 按内存增长排序
        plugin_rankings.sort(key=lambda x: x['memory_increase_mb'], reverse=True)

        current_memory = self.memory_monitor.get_detailed_memory_info()

        return {
            'current_memory': current_memory,
            'total_memory_increase_mb': total_memory_increase,
            'total_objects_increase': total_objects_increase,
            'plugin_count': len(self.loaded_plugins),
            'plugin_rankings': plugin_rankings,
            'top_memory_consumers': plugin_rankings[:5]  # 前5个内存消耗大户
        }

    def log_memory_report(self):
        """输出内存使用报告"""
        report = self.get_memory_usage_report()

        self.logger.info("=== 插件内存使用报告 ===")
        self.logger.info(f"当前内存使用: {report['current_memory']['rss']:.2f} MB")
        self.logger.info(f"插件总内存增长: {report['total_memory_increase_mb']:.2f} MB")
        self.logger.info(f"插件总对象增长: {report['total_objects_increase']}")

        self.logger.info("内存消耗排行:")
        full_test=f"当前内存使用: {report['current_memory']['rss']:.2f} MB\n插件总内存增长: {report['total_memory_increase_mb']:.2f} MB\n插件总对象增长: {report['total_objects_increase']}\n\n内存消耗排行:\n"
        for i, plugin in enumerate(report['top_memory_consumers'], 1):
            self.logger.info(f"  {i}. {plugin['plugin_name']}: "
                             f"+{plugin['memory_increase_mb']:.2f}MB, "
                             f"+{plugin['object_increase']}对象, "
                             f"{plugin['event_handlers']}个处理器")
        return full_test
    async def start_memory_monitoring(self, interval: int = 300):
        """启动定期内存监控与轻量回收 (默认5分钟间隔)"""

        async def memory_monitor_task():
            from framework_common.utils.memory_trim import trim_process_memory
            while True:
                try:
                    await asyncio.sleep(interval)

                    # 定期执行缓存裁剪 + SQLite shrink_memory + GC + Linux malloc_trim(0)
                    # 在事件循环线程执行，确保与主线程持有的 SQLite 连接（如 MilkyAdapter）线程安全
                    trim_res = trim_process_memory(bot=self.bot, logger=self.logger)
                    rss = trim_res.get("rss_mb")
                    if rss is None:
                        report = self.get_memory_usage_report()
                        rss = (report.get("current_memory") or {}).get("rss", 0)
                    if rss and rss > 500:  # 超过500MB
                        self.logger.warning(f"内存使用较高 ({rss:.1f} MB)，已执行自动回收，建议检查插件状态!")

                except Exception as e:
                    self.logger.error(f"内存监控任务出错: {e}")

        # 启动后台监控任务
        asyncio.create_task(memory_monitor_task())
    def _discover_plugins(self) -> List[str]:
        """发现所有可加载的插件"""
        plugin_dirs = [d for d in self.plugins_dir.iterdir()
                       if d.is_dir() and not d.name.startswith('.')]

        plugins = []
        for plugin_dir in plugin_dirs:
            if (plugin_dir / "__init__.py").exists():
                plugins.append(plugin_dir.name)
        return plugins

    async def _force_garbage_collection(self):
        """强制垃圾回收"""
        loop = asyncio.get_event_loop()

        def gc_task():
            collected = 0
            for i in range(3):
                round_collected = gc.collect()
                collected += round_collected
                if round_collected == 0:
                    break
            return collected

        collected = await loop.run_in_executor(self.executor, gc_task)
        if collected > 0:
            memory_after = self.memory_monitor.get_memory_usage()
            self.logger.debug(f"垃圾回收: 回收了 {collected} 个对象，当前内存: {memory_after:.2f} MB")

    def _log_load_statistics(self):
        """输出加载统计信息"""
        stats = self.load_statistics
        current_memory = self.memory_monitor.get_memory_usage()

        self.logger.info("=== 插件加载统计 ===")
        self.logger.info(f"成功加载: {stats['successful_loads']}")
        self.logger.info(f"加载失败: {stats['failed_loads']}")
        self.logger.info(f"重试次数: {stats['retry_count']}")
        self.logger.info(f"当前内存: {current_memory:.2f} MB")

        if self.failed_plugins:
            self.logger.warning(f"失败的插件: {list(self.failed_plugins.keys())}")

    async def retry_failed_plugins(self):
        """重试所有失败的插件"""
        if not self.failed_plugins:
            self.logger.info("没有失败的插件需要重试")
            return

        failed_list = list(self.failed_plugins.keys())
        self.logger.info(f"开始重试 {len(failed_list)} 个失败的插件")

        self.failed_plugins.clear()

        retry_tasks = [self.load_plugin_with_retry(name) for name in failed_list]
        results = await asyncio.gather(*retry_tasks, return_exceptions=True)

        success_count = sum(1 for r in results if isinstance(r, PluginLoadResult) and r.success)
        self.logger.info(f"重试完成: {success_count}/{len(failed_list)} 个插件成功加载")
    async def load_plugin(self, plugin_name: str, _locked: bool = False) -> bool:
        """加载单个插件"""
        if not _locked:
            async with self._get_plugin_op_lock(plugin_name):
                return await self.load_plugin(plugin_name, _locked=True)

        try:
            self.load_statistics['total_attempts'] += 1  # 添加这行
            plugin_dir = self.plugins_dir / plugin_name
            init_file = plugin_dir / "__init__.py"

            if not init_file.exists():
                self.logger.warning(f"插件 {plugin_name} 缺少 __init__.py 文件")
                return False

            # 加载/重试前先清理该插件可能残留的旧处理器，杜绝重复注册
            if hasattr(self.bot, "_unload_plugin_handlers"):
                self.bot._unload_plugin_handlers(plugin_name)

            # 使用线程池执行导入操作，避免阻塞
            loop = asyncio.get_event_loop()
            self.bot.loop = loop
            plugin_info = await loop.run_in_executor(
                self.executor,
                self._import_plugin,
                plugin_name,
                str(init_file)
            )

            if not plugin_info:
                self.logger.warning(f"插件 {plugin_name} 导入失败")
                return False
            #print(plugin_info)
            # 执行插件的入口函数（在插件上下文中）
            await self._execute_plugin_functions(plugin_name, plugin_info)

            with self.plugin_lock:
                self.loaded_plugins[plugin_name] = plugin_info

            # 刷新该插件源码指纹基线
            self._snapshot_plugin_files(plugin_name)

            # 记录插件注册的处理器数量
            handler_count = self.bot._get_plugin_handlers_count(plugin_name)
            self.logger.info(f"插件 {plugin_name} 加载成功，注册了 {handler_count} 个事件处理器")
            return True

        except Exception as e:
            if hasattr(self.bot, "_unload_plugin_handlers"):
                self.bot._unload_plugin_handlers(plugin_name)
            traceback.print_exc()
            self.logger.error(f"加载插件 {plugin_name} 失败: {str(e)}")
            return False

    def _clear_plugin_modules_from_cache(self, plugin_name: str):
        """彻底清理插件相关的模块缓存（线程安全快照，避免并发迭代/KeyError二次崩溃）"""
        module_prefix = f"run.{plugin_name}"
        self.logger.debug(f"开始清理插件 {plugin_name} 的模块缓存...")
        modules_to_remove = [
            module_name
            for module_name in list(sys.modules.keys())
            if module_name == module_prefix or module_name.startswith(module_prefix + ".")
        ]
        self.logger.debug(f"需要清理 {len(modules_to_remove)} 个模块: {modules_to_remove}")
        for module_name in modules_to_remove:
            removed = sys.modules.pop(module_name, None)
            if removed is not None:
                self.logger.debug(f"已清理模块缓存: {module_name}")

    def _import_plugin(self, plugin_name: str, init_file_path: str) -> Dict:
        """导入插件模块（在线程池中执行）"""
        try:
            # 构造模块名
            module_name = f"run.{plugin_name}"

            # 彻底清理相关模块缓存
            self._clear_plugin_modules_from_cache(plugin_name)

            # 强制垃圾回收
            from framework_common.utils.memory_trim import trim_process_memory
            trim_process_memory(bot=self.bot, logger=self.logger)

            # 重新导入模块
            spec = importlib.util.spec_from_file_location(module_name, init_file_path)
            if not spec or not spec.loader:
                raise ImportError(f"无法创建模块规格: {module_name}")

            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module

            try:
                spec.loader.exec_module(module)
            except Exception as e:
                sys.modules.pop(module_name, None)
                raise e

            # 始终通过目录扫描加载插件目录下全部顶层 .py 模块的 main()，
            # 避免 sys.modules 中提前被其他插件导入的单个子模块导致其余文件被静默跳过。
            dir_funcs = self._get_stable_entrance_func(init_file_path, max_attempts=3)
            init_funcs = self._fallback_find_main_functions(module, plugin_name)
            mod_funcs = self._find_main_functions_from_modules(plugin_name)

            entrance_func: List[Callable] = []
            seen_keys = set()
            for fn in [*dir_funcs, *init_funcs, *mod_funcs]:
                if not callable(fn):
                    continue
                fn_key = _handler_source_fingerprint(fn) or id(fn)
                if fn_key not in seen_keys:
                    seen_keys.add(fn_key)
                    entrance_func.append(fn)

            if not entrance_func:
                self.logger.warning(f"插件 {plugin_name} 未找到任何main函数")

            return {
                'module': module,
                'entrance_func': entrance_func,
                'module_name': module_name,
                'load_time': time.time()
            }

        except Exception as e:
            traceback.print_exc()
            self.logger.error(f"导入插件 {plugin_name} 失败: {str(e)}")
            self._clear_plugin_modules_from_cache(plugin_name)
            return None

    def _find_main_functions_from_modules(self, plugin_name: str) -> List[Callable]:
        """从已加载的顶层插件模块中查找main函数（跳过 service 等子包并去重）"""
        entrance_funcs = []
        seen_ids = set()
        module_prefix = f"run.{plugin_name}"
        skip_subpackages = {'service', 'services', 'clients', 'utils', 'lib', 'libs', 'config', 'configs'}

        try:
            for module_name, module in list(sys.modules.items()):
                if module is None:
                    continue
                if module_name == module_prefix:
                    pass
                elif module_name.startswith(module_prefix + ".") and module_name.count(".") == 2:
                    sub_name = module_name.split(".", 2)[2]
                    if sub_name in skip_subpackages:
                        continue
                else:
                    continue

                attr = getattr(module, 'main', None)
                if callable(attr) and id(attr) not in seen_ids:
                    seen_ids.add(id(attr))
                    entrance_funcs.append(attr)
                    self.logger.debug(f"从模块 {module_name} 找到main函数")

        except Exception as e:
            self.logger.debug(f"从模块查找main函数失败: {e}")

        return entrance_funcs

    def _fallback_find_main_functions(self, main_module, plugin_name: str) -> List[Callable]:
        """兜底方案：直接从主模块查找main函数"""
        entrance_funcs = []

        try:
            # 检查主模块是否有main函数
            if hasattr(main_module, 'main') and callable(getattr(main_module, 'main')):
                entrance_funcs.append(getattr(main_module, 'main'))
                self.logger.debug(f"从主模块找到main函数")

            # 检查主模块的__dict__中的所有函数
            for name, obj in main_module.__dict__.items():
                if name == 'main' and callable(obj):
                    if obj not in entrance_funcs:  # 避免重复
                        entrance_funcs.append(obj)
                        self.logger.debug(f"从主模块__dict__找到main函数")

        except Exception as e:
            self.logger.debug(f"兜底查找main函数失败: {e}")

        return entrance_funcs

    def _preload_plugin_modules(self, plugin_name: str):
        """预加载插件目录下的所有Python模块（只加载第一层，跳过特定目录）"""
        plugin_dir = self.plugins_dir / plugin_name

        # 定义需要跳过的目录名
        skip_dirs = {'service', 'services', 'clients','utils', 'lib', 'libs', 'config', 'configs', '__pycache__'}

        # 只加载插件目录第一层的.py文件，不递归，同时跳过特定目录中的文件
        py_files = []
        for f in plugin_dir.glob("*.py"):
            if f.name != "__init__.py":
                # 检查文件是否在跳过的目录中
                if f.parent.name not in skip_dirs:
                    py_files.append(f)

    def _get_stable_entrance_func(self, init_file_path: str, max_attempts: int = 5) -> List[Callable]:
        """多次尝试获取entrance_func直到结果稳定"""
        previous_result = None

        for attempt in range(max_attempts):
            try:
                # 清理importlib缓存
                importlib.invalidate_caches()

                # 【修改】：增加等待时间
                time.sleep(0.05 * (attempt + 1))  # 递增等待时间

                # 获取entrance_func
                current_result = load_main_functions(init_file_path)

                self.logger.debug(f"第 {attempt + 1} 次扫描找到 {len(current_result)} 个main函数")

                # 如果找到了函数就返回
                if current_result:
                    return current_result

                # 如果结果与上次相同且都为空，再试一次
                if attempt > 1 and len(current_result) == len(previous_result or []):
                    continue

                previous_result = current_result

            except Exception as e:
                self.logger.debug(f"第 {attempt + 1} 次获取entrance_func失败: {e}")

        return previous_result or []

    async def _execute_plugin_functions(self, plugin_name: str, plugin_info: Dict):
        """执行插件的入口函数"""
        entrance_funcs = plugin_info['entrance_func']

        self.logger.info(f"插件 {plugin_name} 找到 {len(entrance_funcs)} 个main函数")

        # 设置插件上下文
        self.bot._set_current_plugin(plugin_name)

        try:
            for i, func in enumerate(entrance_funcs):
                try:
                    if callable(func):
                        import inspect
                        try:
                            sig = inspect.signature(func)
                            param_count = len(sig.parameters)
                            param_names = list(sig.parameters.keys())
                        except (TypeError, ValueError):
                            param_count = "unknown"
                            param_names = []

                        # 获取函数所在的文件路径
                        func_file = "unknown"
                        if hasattr(func, '__code__') and hasattr(func.__code__, 'co_filename'):
                            func_file = func.__code__.co_filename

                        '''self.logger.info(f"执行插件 {plugin_name} 的第 {i + 1} 个main函数:")
                        self.logger.info(f"  - 函数名: {func.__name__}")
                        self.logger.info(f"  - 所在文件: {func_file}")
                        self.logger.info(f"  - 所在模块: {getattr(func, '__module__', 'unknown')}")
                        self.logger.info(f"  - 参数数量: {param_count}")
                        self.logger.info(f"  - 参数名称: {param_names}")'''

                        # 在独立线程中执行插件函数，避免事件循环冲突
                        loop = asyncio.get_event_loop()
                        await loop.run_in_executor(
                            self.executor,
                            self._run_plugin_function,
                            func,
                            self.bot,
                            self.config
                        )
                        self.logger.debug(f"插件 {plugin_name} 的函数 {func.__name__} 执行成功")
                    else:
                        self.logger.warning(f"插件 {plugin_name} 的 entrance_func 中包含非可调用对象: {func}")

                except Exception as e:
                    # 获取更详细的错误信息
                    func_file = "unknown"
                    if hasattr(func, '__code__') and hasattr(func.__code__, 'co_filename'):
                        func_file = func.__code__.co_filename
                    traceback.print_exc()
                    self.logger.error(f"执行插件 {plugin_name} 的函数失败:")
                    self.logger.error(f"  - 函数名: {getattr(func, '__name__', str(func))}")
                    self.logger.error(f"  - 所在文件: {func_file}")
                    self.logger.error(f"  - 所在模块: {getattr(func, '__module__', 'unknown')}")
                    self.logger.error(f"  - 错误信息: {str(e)}")

        finally:
            # 清理插件上下文
            self.bot._clear_current_plugin()

    def _run_plugin_function(self, func, bot, config):
        """在线程池中运行插件函数"""
        try:
            # 如果是异步函数，创建新的事件循环来运行
            if asyncio.iscoroutinefunction(func):
                # 创建新的事件循环
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(func(bot, config))
                finally:
                    loop.close()
                    # 重要：清理事件循环策略避免内存泄漏
                    asyncio.set_event_loop(None)
            else:
                # 同步函数直接调用
                func(bot, config)

        except Exception as e:
            self.logger.error(f"插件函数执行失败: {str(e)}")
            raise

    def _snapshot_plugin_state(self, plugin_name: str) -> Dict[str, Any]:
        """在热重载卸载前快照旧处理器与模块信息，供重载失败时自动回滚，避免插件变空壳不响应。"""
        with self.plugin_lock:
            old_info = dict(self.loaded_plugins[plugin_name]) if plugin_name in self.loaded_plugins else None
        handlers_snapshot: Dict[type, Set[Callable]] = {}
        if hasattr(self.bot, "_handler_lock") and hasattr(self.bot, "_plugin_handlers"):
            with self.bot._handler_lock:
                for et, hset in self.bot._plugin_handlers.get(plugin_name, {}).items():
                    handlers_snapshot[et] = set(hset)
        module_prefix = f"run.{plugin_name}"
        modules_snapshot = {
            k: v for k, v in list(sys.modules.items())
            if k == module_prefix or k.startswith(module_prefix + ".")
        }
        return {
            "plugin_info": old_info,
            "handlers": handlers_snapshot,
            "modules": modules_snapshot,
        }

    def _restore_plugin_state(self, plugin_name: str, snapshot: Dict[str, Any]) -> int:
        """重载失败时恢复旧模块与旧事件处理器，保证原有功能继续响应。"""
        restored_count = 0
        for mod_name, mod_obj in (snapshot.get("modules") or {}).items():
            sys.modules[mod_name] = mod_obj

        handlers_snapshot = snapshot.get("handlers") or {}
        if handlers_snapshot and hasattr(self.bot, "_handler_lock"):
            with self.bot._handler_lock:
                if plugin_name not in self.bot._plugin_handlers:
                    self.bot._plugin_handlers[plugin_name] = {}
                for et, hset in handlers_snapshot.items():
                    if et not in self.bot.event_bus.handlers:
                        self.bot.event_bus.handlers[et] = set()
                    if et not in self.bot._plugin_handlers[plugin_name]:
                        self.bot._plugin_handlers[plugin_name][et] = set()
                    for h in hset:
                        _evict_duplicate_handler_locked(self.bot, et, h)
                        self.bot.event_bus.handlers[et].add(h)
                        self.bot._plugin_handlers[plugin_name][et].add(h)
                        restored_count += 1

        old_info = snapshot.get("plugin_info")
        if old_info is not None:
            with self.plugin_lock:
                self.loaded_plugins[plugin_name] = old_info
        return restored_count

    async def reload_plugin(self, plugin_name: str):
        """重载指定插件（带插件级锁与失败自动回滚保护）"""
        async with self._get_plugin_op_lock(plugin_name):
            self.logger.info(f"开始重载插件: {plugin_name}")
            snapshot = self._snapshot_plugin_state(plugin_name)
            unloaded = False

            try:
                # 先卸载插件
                self.logger.info(f"插件 {plugin_name} 开始卸载...")
                await self.unload_plugin(plugin_name)
                unloaded = True

                # 短暂让出调度确保清理收尾
                await asyncio.sleep(0.1)

                # 重新加载插件
                success = await self.load_plugin(plugin_name, _locked=True)

                if success:
                    self.failed_plugins.pop(plugin_name, None)
                    self.logger.info(f"插件 {plugin_name} 重载成功")
                else:
                    self.logger.error(f"插件 {plugin_name} 重载失败，尝试回滚旧版处理器...")
                    restored = self._restore_plugin_state(plugin_name, snapshot)
                    if restored > 0:
                        self.logger.warning(f"插件 {plugin_name} 已回滚恢复 {restored} 个旧版事件处理器，原有功能保持可用")
                    else:
                        self.failed_plugins[plugin_name] = PluginLoadResult(
                            plugin_name=plugin_name, success=False, error="reload failed"
                        )

            except Exception as e:
                self.logger.error(f"重载插件 {plugin_name} 时发生错误: {str(e)}")
                if unloaded:
                    restored = self._restore_plugin_state(plugin_name, snapshot)
                    if restored > 0:
                        self.logger.warning(f"插件 {plugin_name} 异常回滚恢复 {restored} 个旧版事件处理器")
                    else:
                        self.failed_plugins[plugin_name] = PluginLoadResult(
                            plugin_name=plugin_name, success=False, error=str(e)
                        )

    async def unload_plugin(self, plugin_name: str):
        """卸载指定插件（避免持同步锁跨 await，且容忍模块已提前被清理）"""
        self.logger.debug(f"开始卸载插件: {plugin_name}")
        try:
            with self.plugin_lock:
                plugin_info = self.loaded_plugins.get(plugin_name)

            module_name = plugin_info['module_name'] if plugin_info else f"run.{plugin_name}"

            # 在不持有 threading.Lock 的前提下执行异步/同步清理钩子
            try:
                candidate_modules = []
                mod = sys.modules.get(module_name)
                if mod:
                    candidate_modules.append(mod)
                sub_prefix = f"{module_name}."
                for k, m in list(sys.modules.items()):
                    if k.startswith(sub_prefix) and m is not None and m not in candidate_modules:
                        candidate_modules.append(m)

                for m in candidate_modules:
                    for clean_name in ["plugin_cleanup", "cleanup", "close", "shutdown"]:
                        clean_fn = getattr(m, clean_name, None)
                        if clean_fn and callable(clean_fn):
                            if asyncio.iscoroutinefunction(clean_fn):
                                await clean_fn()
                            else:
                                clean_fn()
                            self.logger.info(f"已对插件 {plugin_name} 的模块 {getattr(m, '__name__', '')} 执行卸载清理 {clean_name} 钩子")
                            break
            except Exception as clean_err:
                self.logger.warning(f"执行插件 {plugin_name} 卸载清理异常: {clean_err}")

            # 无论 loaded_plugins 是否有记录，都确保清理掉处理器与模块缓存
            handler_count = self.bot._unload_plugin_handlers(plugin_name)
            self._clear_plugin_modules_from_cache(plugin_name)

            with self.plugin_lock:
                self.loaded_plugins.pop(plugin_name, None)

            self.logger.info(f"插件 {plugin_name} 已卸载，清理了 {handler_count} 个事件处理器")

            from framework_common.utils.memory_trim import trim_process_memory
            trim_process_memory(bot=self.bot, logger=self.logger)

        except Exception as e:
            self.logger.error(f"卸载插件 {plugin_name} 失败: {str(e)}")

    async def reload_all_plugins(self):
        """重载所有插件 - 最彻底的方案"""
        self.logger.info("开始全量重载所有插件...")

        try:
            # 记录当前加载的插件
            current_plugins = list(self.loaded_plugins.keys())
            total_handlers_before = sum(self.bot._get_plugin_handlers_count(name) for name in current_plugins)

            self.logger.info(f"准备重载 {len(current_plugins)} 个插件，当前总处理器数: {total_handlers_before}")

            # 第一步：卸载所有插件
            for plugin_name in current_plugins:
                try:
                    await self.unload_plugin(plugin_name)
                except Exception as e:
                    self.logger.error(f"卸载插件 {plugin_name} 失败: {e}")

            # 第二步：核弹式清理所有run模块
            self._nuclear_clear_all_run_modules()

            # 第三步：等待确保清理完成
            await asyncio.sleep(1)

            # 第四步：重新加载所有插件
            await self.load_all_plugins()

            # 统计结果
            reloaded_plugins = list(self.loaded_plugins.keys())
            total_handlers_after = sum(self.bot._get_plugin_handlers_count(name) for name in reloaded_plugins)

            success_count = len(reloaded_plugins)
            self.logger.info(f"全量重载完成: {success_count}/{len(current_plugins)} 个插件成功重载")
            self.logger.info(f"事件处理器: {total_handlers_before} -> {total_handlers_after}")

            if success_count < len(current_plugins):
                failed_plugins = set(current_plugins) - set(reloaded_plugins)
                self.logger.warning(f"重载失败的插件: {failed_plugins}")

        except Exception as e:
            self.logger.error(f"全量重载过程中发生错误: {str(e)}")

    def _nuclear_clear_all_run_modules(self):
        """核清理所有run模块"""
        import gc

        self.logger.debug("开始核清理所有run模块...")

        # 找出所有run模块
        run_modules = []
        for module_name in list(sys.modules.keys()):
            if module_name.startswith("run."):
                run_modules.append(module_name)

        self.logger.debug(f"发现 {len(run_modules)} 个run模块需要清理")

        # 按深度倒序清理（子模块先清理）
        run_modules.sort(key=lambda x: x.count('.'), reverse=True)

        # 清理所有run模块
        cleared_count = 0
        for module_name in run_modules:
            try:
                if module_name in sys.modules:
                    module = sys.modules[module_name]

                    # 清空模块内容
                    if hasattr(module, '__dict__'):
                        module.__dict__.clear()

                    # 从缓存删除
                    del sys.modules[module_name]
                    del module
                    cleared_count += 1

            except Exception as e:
                self.logger.debug(f"清理模块 {module_name} 时出错: {e}")

        # 清理importlib缓存
        try:
            if hasattr(importlib, 'invalidate_caches'):
                importlib.invalidate_caches()

            # 清理模块锁
            if hasattr(importlib, '_bootstrap') and hasattr(importlib._bootstrap, '_module_locks'):
                locks_to_clear = []
                for lock_name in list(importlib._bootstrap._module_locks.keys()):
                    if isinstance(lock_name, str) and lock_name.startswith("run."):
                        locks_to_clear.append(lock_name)

                for lock_name in locks_to_clear:
                    try:
                        del importlib._bootstrap._module_locks[lock_name]
                    except KeyError:
                        pass

        except Exception as e:
            self.logger.debug(f"清理importlib缓存时出错: {e}")

        # 强制垃圾回收并归还空闲堆内存
        collected = 0
        for i in range(3):
            round_collected = gc.collect()
            collected += round_collected
            if round_collected == 0:
                break
        try:
            from framework_common.utils.memory_trim import _malloc_trim
            _malloc_trim()
        except Exception:
            pass

        self.logger.info(f"核清理完成: 清理了 {cleared_count} 个模块，回收了 {collected} 个对象")

    def _schedule_reload(self, plugin_name: str):
        """
        按插件粒度非阻塞调度热重载：
        - 绝不在 self.executor 线程中阻塞等待 future.result()，彻底根除与 load_plugin run_in_executor 的线程池自锁死锁；
        - 通过事件循环级 asyncio.Semaphore 限制并发重载插件数，即使多插件同时更新也平滑分批完成；
        - 同插件重载期间的新变更合并为一次尾部补重载。
        """
        with self._reload_state_lock:
            if plugin_name in self._reloading_plugins:
                self._pending_reloads.add(plugin_name)
                self.logger.debug(f"插件 {plugin_name} 正在重载中，已记录待补重载")
                return
            self._reloading_plugins.add(plugin_name)

        async def _run_reload_loop():
            sem = self._get_reload_semaphore()
            try:
                while True:
                    async with sem:
                        await asyncio.wait_for(self.reload_plugin(plugin_name), timeout=120.0)

                    with self._reload_state_lock:
                        if plugin_name in self._pending_reloads:
                            self._pending_reloads.discard(plugin_name)
                            continue
                        self._reloading_plugins.discard(plugin_name)
                        break
            except Exception as e:
                err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                self.logger.error(f"插件 {plugin_name} 热重载调度失败: {err_detail}")
                with self._reload_state_lock:
                    self._pending_reloads.discard(plugin_name)
                    self._reloading_plugins.discard(plugin_name)

        bot_loop = getattr(self.bot, "loop", None)
        if bot_loop is not None and not bot_loop.is_closed() and bot_loop.is_running():
            def _spawn_on_bot_loop():
                try:
                    bot_loop.create_task(_run_reload_loop(), name=f"plugin-reload-{plugin_name}")
                except Exception as exc:
                    err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                    self.logger.error(f"插件 {plugin_name} 热重载任务投递失败: {err_detail}")
                    with self._reload_state_lock:
                        self._pending_reloads.discard(plugin_name)
                        self._reloading_plugins.discard(plugin_name)

            try:
                bot_loop.call_soon_threadsafe(_spawn_on_bot_loop)
                return
            except RuntimeError:
                pass

        # 兜底路径（仅主事件循环尚未启动时使用独立单线程执行器，绝不占用 self.executor）
        def _fallback_runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(_run_reload_loop())
            finally:
                try:
                    loop.close()
                finally:
                    asyncio.set_event_loop(None)

        with self.plugin_lock:
            if self._fallback_reload_executor is None:
                self._fallback_reload_executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="plugin-reload-fallback",
                )
            fb_exec = self._fallback_reload_executor
        fb_exec.submit(_fallback_runner)

    def get_loaded_plugins(self) -> List[str]:
        """获取已加载的插件列表"""
        with self.plugin_lock:
            return list(self.loaded_plugins.keys())

    async def get_plugin_status(self) -> Dict[str, Dict]:
        """获取插件状态信息"""
        status = {}

        # 只扫描run目录下第一层的插件目录
        plugin_dirs = [d for d in self.plugins_dir.iterdir()
                       if d.is_dir() and not d.name.startswith('.')]

        for plugin_dir in plugin_dirs:
            plugin_name = plugin_dir.name
            init_file = plugin_dir / "__init__.py"

            status[plugin_name] = {
                'loaded': plugin_name in self.loaded_plugins,
                'has_init': init_file.exists(),
                'path': str(plugin_dir),
                'event_handlers_count': self.bot._get_plugin_handlers_count(plugin_name)
            }

            if plugin_name in self.loaded_plugins:
                plugin_info = self.loaded_plugins[plugin_name]
                status[plugin_name]['entrance_func_count'] = len(plugin_info['entrance_func'])
                status[plugin_name]['load_time'] = plugin_info.get('load_time', 0)

        return status


# 完整的使用示例
class BotApplication:
    def __init__(self, bot: ExtendBot, config: YAMLManager):
        self.bot = bot
        self.config = config
        self.plugin_manager = PluginManager(bot, config)
        self.running = False

    async def start(self):
        """启动应用程序"""
        self.logger = logging.getLogger(__name__)
        self.logger.info("启动Bot应用程序...")

        # 启动插件管理器
        await self.plugin_manager.start()

        # 设置运行标志
        self.running = True

        # 启动bot（这里假设bot有start方法）
        if hasattr(self.bot, 'start'):
            await self.bot.start()

        self.logger.info("Bot应用程序启动完成")

    async def run(self):
        """运行应用程序主循环"""
        while self.running:
            try:
                # 这里可以添加其他定期任务
                await asyncio.sleep(1)

                # 如果bot断开连接，可以在这里处理重连逻辑
                if hasattr(self.bot, 'is_connected') and not self.bot.is_connected():
                    self.logger.warning("Bot连接断开，尝试重连...")
                    if hasattr(self.bot, 'reconnect'):
                        await self.bot.reconnect()

            except KeyboardInterrupt:
                self.logger.info("收到中断信号，正在停止...")
                break
            except Exception as e:
                self.logger.error(f"运行时错误: {str(e)}")
                await asyncio.sleep(5)  # 错误后等待5秒再继续

    async def stop(self):
        """停止应用程序"""
        self.logger.info("正在停止应用程序...")
        self.running = False

        # 停止插件管理器
        await self.plugin_manager.stop()

        # 停止bot
        if hasattr(self.bot, 'stop'):
            await self.bot.stop()

        self.logger.info("应用程序已停止")


# 使用示例
async def main():
    """使用示例"""
    # 设置日志
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    pass


if __name__ == "__main__":
    asyncio.run(main())
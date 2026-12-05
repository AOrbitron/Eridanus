"""
Live2D 桌宠与网页端插件主入口。

指令：
    /live2d on                  开启桌宠（持久化 desktop_enable=true）
    /live2d off                 关闭桌宠（持久化 desktop_enable=false）
    /live2d 模型 <folder|路径>   切换模型（更新配置并重启桌宠窗口）
    /live2d 导入 <wpk|lpk路径>   解包 Live2DViewerEX .wpk/.lpk 并接入模型库
    /live2d 状态                查看运行状态
"""

import atexit
import os
import threading

from developTools.event.events import GroupMessageEvent, PrivateMessageEvent, LifecycleMetaEvent
from framework_common.framework_util.live2d_webchat_state import set_runtime
from framework_common.framework_util.websocket_fix import ExtendBot
from framework_common.framework_util.yamlLoader import YAMLManager
from run.live2d.service.process_manager import Live2DProcessManager, MODELS_DIR, find_model_entry
from run.live2d.service.wpk_importer import import_wpk_or_lpk
from run.live2d.webchat import resolve_expr_endpoint, resolve_tts_endpoint


def _resolve_expr_endpoint(config):
    try:
        mai = config.core_reply.config
    except Exception:
        mai = {}
    return resolve_expr_endpoint(config.live2d.config, mai)


def _resolve_tts_endpoint(config):
    try:
        t2 = config.tts_v2.config
    except Exception:
        t2 = {}
    return resolve_tts_endpoint(config.live2d.config, t2)


def main(bot: ExtendBot, config: YAMLManager):
    manager = Live2DProcessManager(
        config.live2d.config,
        expression_endpoint=_resolve_expr_endpoint(config),
        tts_endpoint=_resolve_tts_endpoint(config),
    )

    atexit.register(manager.stop)

    def _is_desktop_enabled() -> bool:
        return bool(config.live2d.config["desktop_enable"]) if "desktop_enable" in config.live2d.config else False

    def _sync_manager():
        manager.config = config.live2d.config
        manager.expression_endpoint = _resolve_expr_endpoint(config)
        manager.tts_endpoint = _resolve_tts_endpoint(config)

    def _persist_enable(value: bool):
        new_data = dict(config.live2d.config)
        new_data["desktop_enable"] = value
        new_data.pop("enable", None)
        config.live2d.config = new_data
        _sync_manager()

    def _start_async():
        _sync_manager()
        threading.Thread(target=manager.start, name="Live2DStart", daemon=True).start()

    def _restart_async():
        _sync_manager()
        threading.Thread(target=manager.restart, name="Live2DRestart", daemon=True).start()

    if _is_desktop_enabled():
        try:
            _sync_manager()
            runtime = manager.build_runtime_config()
            set_runtime(
                runtime,
                model_dir=runtime.get("model_dir"),
                model_entry=runtime.get("model_entry"),
            )
        except Exception as e:
            bot.logger.warning(f"[Live2D] 运行时同步失败：{e}")
        bot.logger.server("🔧 Live2D 桌宠已启用，正在拉起桌面渲染窗口…")
        _start_async()
    else:
        bot.logger.info("[Live2D] 已加载（默认关闭，不启动桌面进程；发送 /live2d on 开启）")

    def _is_authorized(event):
        if not config.live2d.config.get("master_only", True):
            return True
        master = config.common_config.basic_config["master"]["id"]
        try:
            return int(event.user_id) == int(master)
        except (TypeError, ValueError):
            return str(event.user_id) == str(master)

    async def _handle(event):
        text = event.pure_text.strip()
        if not text.startswith("/live2d"):
            return
        if not _is_authorized(event):
            await bot.send(event, "你没有权限操作 Live2D 桌宠。")
            return

        args = text[len("/live2d"):].strip()

        if args in ("on", "开启", "启动"):
            _persist_enable(True)
            _start_async()
            await bot.send(event, "正在开启 Live2D 桌宠…")
            return

        if args in ("off", "关闭", "停止"):
            _persist_enable(False)
            manager.stop()
            await bot.send(event, "已关闭 Live2D 桌宠。")
            return

        if args in ("status", "状态"):
            running = manager.is_running()
            cur_model = config.live2d.config.get("model_path") or config.live2d.config.get("model")
            webui = config.live2d.config.get("webui", {}) or {}
            expr = _resolve_expr_endpoint(config)
            tts = _resolve_tts_endpoint(config)
            await bot.send(
                event,
                f"Live2D 桌宠状态：\n配置开关：{_is_desktop_enabled()}\n运行中：{running}\n当前模型：{cur_model}\n"
                f"对话后端：ws://{webui.get('host', '127.0.0.1')}:{webui.get('port', 5007)}/api/ws\n"
                f"表情控制：{'开启' if expr['enable'] and expr['base_url'] else '关闭'}（{expr['model']}）\n"
                f"语音引擎：{tts['provider']}（speaker={tts.get('speaker') or '默认'}）",
            )
            return

        if args.startswith("导入"):
            pkg_path = args[len("导入"):].strip().strip('"').strip("'")
            if not pkg_path or not os.path.isfile(pkg_path):
                await bot.send(event, "用法：/live2d 导入 <本地 .wpk 或 .lpk 文件路径>")
                return
            try:
                report = import_wpk_or_lpk(pkg_path, MODELS_DIR)
                await bot.send(
                    event,
                    f"已解包导入：{report.title}（写出 {report.extracted_files} 个文件）\n"
                    f"发送 /live2d 模型 {report.title} 即可切换使用。",
                )
            except Exception as e:
                await bot.send(event, f"导入失败：{e}")
            return

        if args.startswith("模型"):
            target = args[len("模型"):].strip()
            if not target:
                await bot.send(event, "用法：/live2d 模型 <内置文件夹名 或 自定义路径>")
                return
            if not find_model_entry(target):
                await bot.send(event, f"未找到模型：{target}（该目录下需有 *.model3.json）")
                return
            new_data = dict(config.live2d.config)
            if "/" in target or "\\" in target:
                new_data["model_path"] = target
            else:
                new_data["model_path"] = ""
                new_data["model"] = target
            config.live2d.config = new_data
            _sync_manager()
            runtime = manager.build_runtime_config()
            set_runtime(runtime, model_dir=runtime.get("model_dir"), model_entry=runtime.get("model_entry"))
            _restart_async()
            await bot.send(event, f"已切换模型并重启桌宠窗口：{target}")
            return

        await bot.send(
            event,
            "Live2D 指令：\n/live2d on | off | 状态\n/live2d 模型 <folder|路径>\n/live2d 导入 <wpk|lpk路径>",
        )

    @bot.on(LifecycleMetaEvent)
    async def _on_lifecycle(event: LifecycleMetaEvent):
        if _is_desktop_enabled():
            if not manager.is_running():
                _start_async()
        elif manager.is_running():
            manager.stop()

    @bot.on(GroupMessageEvent)
    async def _on_group(event: GroupMessageEvent):
        await _handle(event)

    @bot.on(PrivateMessageEvent)
    async def _on_private(event: PrivateMessageEvent):
        await _handle(event)

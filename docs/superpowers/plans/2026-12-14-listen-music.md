# Eridanus Bilibili 点歌插件实现计划

**目标：** 在 `run/streaming_media/` 下实现 Bilibili 单源点歌插件（`listen_music`），支持语音直听、候选选歌、文件下载、账号凭证复用/扫码登录，并通过 `listen_music.enable` 与网易云点歌严格双向互斥。

**架构：** 纯业务核心隔离于 `run/streaming_media/service/listen_music/`（零框架耦合），适配器胶水层位于 `run/streaming_media/listen_music.py`，跨插件互斥判断统一收敛在 `framework_common/framework_util/music_config.py`。

**技术栈：** Python 3.14、`aiohttp`、PyYAML、`ffmpeg`（无重编码封装 M4A）、`pytest`。

---

## 文件清单

### 新建文件
- `framework_common/framework_util/music_config.py`：`listen_music_enabled(config)`、互斥工具集常量与过滤函数。
- `run/streaming_media/service/listen_music/__init__.py`：核心包导出。
- `run/streaming_media/service/listen_music/models.py`：`BilibiliCandidate`、`ResolvedAudio`、`LocalMedia`、`SearchSnapshot`。
- `run/streaming_media/service/listen_music/matcher.py`：查询清理、时长与数量守卫、保序去重。
- `run/streaming_media/service/listen_music/bilibili.py`：WBI 签名、搜索/详情/DASH 选流/UPOS 镜像重排、AV/BV 解析、二维码登录。
- `run/streaming_media/service/listen_music/media.py`：有界下载、ffmpeg M4A 封装、并发信号量背压与清理。
- `run/streaming_media/service/listen_music/selection.py`：`SearchSnapshotStore` 与选歌回复解析语法。
- `run/streaming_media/service/listen_music/services.py`：`SearchService`、`DeliveryService`、结果格式化。
- `run/streaming_media/service/listen_music/selector.py`：快速选曲器（独立配置 -> `core_reply.trigger_llm` -> 主 LLM 回退）。
- `run/streaming_media/service/listen_music/accounts.py`：凭证优先级解析（`accounts.json` > `bili_dynamic` SQLite > 匿名）与扫码存储。
- `run/streaming_media/listen_music.py`：插件入口 `main(bot, config)`、事件路由、FC 工具（`find_music`、`deliver_music`、`search_music`）、90 秒选歌状态机、主人指令（`/听歌状态`、`/听歌登录`、`/听歌登出`）、`is_active_selection_message(event)`。
- `tests/listen_music/`：`test_matcher.py`、`test_bilibili.py`、`test_services_and_selection.py`、`test_media.py`、`test_accounts_and_selector.py`、`test_integration.py`。

### 修改文件
- `run/streaming_media/config.yaml`：新增 `listen_music` 配置段。
- `run/streaming_media/__init__.py`：注册 `find_music`、`deliver_music`、`search_music`。
- `run/streaming_media/Link_parsing.py`：`listen_music` 启用时跳过音乐指令前缀。
- `run/basic_plugin/basic_plugin.py`：`listen_music` 启用时跳过 `点歌 ` 与 `call_pick_music` 默认点歌。
- `framework_common/framework_util/func_map_loader.py`：`get_tool_declarations(config)` 与 `filter_tools_by_config(tools, config)` 接入音乐工具互斥过滤（同步覆盖旧 `ai_llm`）。
- `run/core_reply/service/reply_engine.py`：`_active_tools()` 动态应用互斥过滤；`handle()` 检测 `event._tool_terminated` 跳过空回复重试。
- `run/core_reply/service/llm_client.py`：OpenAI 与 Gemini 工具调用遇到 `_terminal: True` 时标记 `event._tool_terminated = True` 并停止后续轮次。
- `run/core_reply/main.py`：`handle_group` / `handle_private` 入口检查 `is_active_selection_message(event)`。
- `run/core_reply/trigger_filter.yaml`：`ignore_prefixes` 补充 `搜索歌曲`、`搜歌`、`下载歌曲`、`下载音乐`、`/听歌`。
- `developTools/adapters/websocket_adapter.py`：`upload_group_file` / `upload_private_file` 透传 `name=f.name or None`。
- `run/common_config/menu.yaml`：补充点歌/搜歌/下载歌曲指令说明。

---

## 执行任务

- [x] **任务 1：互斥配置工具模块** — 实现 `framework_common/framework_util/music_config.py`，支持 `YAMLManager` 与 dict 两种配置形态的开关读取与双向工具过滤。
- [x] **任务 2：纯业务核心包（models / matcher / selection / bilibili）** — 实现数据模型、查询清理与去重守卫、快照存储与选歌语法、WBI/DASH/UPOS/QR 协议客户端。
- [x] **任务 3：纯业务核心包（media / services / selector / accounts）** — 实现有界媒体生命周期、搜索与多 P 守卫、快速选曲回退链、凭证优先级解析与 Windows 兼容原子写盘。
- [x] **任务 4：Eridanus 插件入口 `listen_music.py`** — 实现事件监听（群聊/私聊）、指令与自然语言 FC 工具、90 秒选歌等待与 `EventBus` 无竞态消费标记、语音失败回退文件、热重载资源回收、主人管理指令。
- [x] **任务 5：现有模块与适配器最小改动** — 更新配置、工具声明、互斥拦截、`_terminal` 静默终止、防撞守卫、OneBot 文件名透传、菜单与触发过滤。
- [x] **任务 6：离线与不变量测试套件 + 全量验证** — 编写覆盖单元、集成、竞态与不变量的 6 个测试文件，运行 `pytest` 与 `py_compile` 全量校验通过后分步提交。

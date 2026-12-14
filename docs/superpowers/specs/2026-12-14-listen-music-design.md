# Eridanus Bilibili 点歌插件（listen_music）设计规格说明

- 日期：2026-12-14
- 目标项目：Eridanus（挂载于 `run/streaming_media/`，独立配置开关）
- 参考实现：服务器 AstrBot 插件 `astrbot_plugin_listen_music`（v0.1.3 及其自动选曲/并发增强）

---

## 1. 定位、范围与边界

本功能为 Eridanus 提供 Bilibili 单源搜歌、语音听歌与音频文件下载能力，并入 `run/streaming_media/`（媒体服务），通过独立配置项 `listen_music.enable` 与现有 `basic_plugin` 网易云点歌严格互斥。

### 1.1 核心行为契约
1. **单一音源**：Bilibili 为唯一搜索、详情、音频解析来源，不引入音源注册表、第二音源或跨源替换。
2. **不可替换的候选身份**：每个候选固定为具体视频分 P（`bvid:cid`）。选定后仅解析该页音频；解析或下载失败必须明确报错，禁止按标题重搜或偷偷换歌。
3. **查询清理原则**：去除“帮我点一首/无损/FLAC/原版”等语法与音质词，**绝不**自动向 B 站检索词追加“原版/原唱”；`Live`、`翻唱`、`AI`、`Remix`、`DJ`、`伴奏`、`MV` 等标题标签保留作语义证据，不做本地硬过滤。
4. **交付边界**：
   - **语音直听**：最长 15 分钟、最大 25 MiB、所有备用 CDN 共用 180 秒超时；
   - **文件下载**：不限时长、单文件最大 100 MiB、所有备用 CDN 共用 900 秒超时；下载必须由用户从候选列表中显式确认（`序号 下载`），LLM 绝不自动下载；
   - **精确视频引用**：识别原文中的 `AV` / `BV` 号及标准 `bilibili.com/video/...` 链接，直接拉取视频详情展开全部可交付分 P；失效时明确报错，绝不回退关键词搜索（不解析 `b23.tv` 短链）；
   - **候选上限**：隐藏候选与展示列表均最多 10 条，展示格式为 `序号. 标题 (分:秒)`，不显示 UP 主；超过 15 分钟的候选标注 `，仅可下载`。
5. **明确不做（YAGNI）**：不做歌词/封面卡片/评论/歌单/收藏/播放历史/音质选择；不移植服务器旧插件中强绑定 Linux 本地路径且已关闭的 `rhythm_game` 音游外链功能；不新增 WebUI 自定义账号前端页面（配置自动走 Eridanus 现有 `媒体服务.config` WebUI 面板）。

---

## 2. 模块架构与文件清单

### 2.1 新增文件
```text
framework_common/framework_util/
└── music_config.py                      # listen_music_enabled(config) 及互斥工具名常量

run/streaming_media/
├── listen_music.py                      # Eridanus 插件入口：事件注册、指令路由、FC 工具包装、选歌状态暴露
└── service/listen_music/                # 零框架耦合纯业务核心包
    ├── __init__.py
    ├── models.py                        # BilibiliCandidate, ResolvedAudio, LocalMedia, SearchSnapshot
    ├── matcher.py                       # 纯函数：查询清理、时长/去重/数量守卫
    ├── bilibili.py                      # WBI 签名、搜索、视频详情、DASH 选流、UPOS 镜像重排、二维码登录协议
    ├── media.py                         # 有界下载、ffmpeg 无重编码 M4A 封装、并发信号量、启动回收与即时删档
    ├── selection.py                     # SearchSnapshotStore（会话隔离、5 分钟 TTL、1024 上限）
    ├── services.py                      # SearchService（主搜/多 P 歌名守卫/不足 10 条补召回/AV·BV）与 DeliveryService
    ├── selector.py                      # 快速选曲器（支持独立配置或复用 core_reply.trigger_llm / 主 LLM）
    └── accounts.py                      # 凭证优先级解析（独立 accounts.json > bili_dynamic SQLite > 匿名）与扫码会话

tests/listen_music/
├── __init__.py
├── test_matcher.py
├── test_bilibili.py
├── test_services_and_selection.py
├── test_media.py
├── test_accounts_and_selector.py
└── test_integration.py
```

### 2.2 现有文件最小改动清单
| 文件 | 改动目的 |
| --- | --- |
| `run/streaming_media/config.yaml` | 新增 `listen_music` 独立配置段（含 `enable` 开关与并发/选曲/限制参数） |
| `run/streaming_media/__init__.py` | 在 `dynamic_imports` 与 `function_declarations` 注册 `find_music`、`deliver_music`、`search_music` |
| `run/streaming_media/Link_parsing.py` | `listen_music_enabled(config)` 开启时，跳过以 `点歌`、`搜索歌曲`、`搜歌`、`下载歌曲`、`下载音乐` 开头的消息，避免重复解析 B 站视频卡片 |
| `run/basic_plugin/basic_plugin.py` | 双向互斥：`listen_music_enabled(config)` 为 `true` 时，跳过 `点歌 ` 监听器并对直接调用的 `call_pick_music`（非网易云直链下载）返回提示 |
| `run/core_reply/service/reply_engine.py` | 双向互斥：`_active_tools()` 动态按 `listen_music_enabled(self.cfg)` 过滤 `call_pick_music` 与 B 站三工具；`handle()` 识别 `event._tool_terminated` 跳过空回复重试 |
| `run/core_reply/service/llm_client.py` | 工具调用结果包含 `{"_terminal": True}` 时，设置 `event._tool_terminated = True` 并终止后续工具轮次 |
| `run/core_reply/main.py` | 群聊/私聊入口增加 `is_active_selection_message(event)` 拦截，避免用户回复 `1`/`1 下载`/`取消` 时触发 AI 聊天双回复 |
| `run/core_reply/trigger_filter.yaml` | `ignore_prefixes` 补充 `搜索歌曲`、`搜歌`、`下载歌曲`、`下载音乐`、`/听歌` |
| `run/ai_llm/aiReply.py` / `aiReply_exp.py` / `service/aiReplyCore.py` | 兼容旧版 `ai_llm`：同步应用 `filter_music_tools` / `filter_music_declarations` 互斥过滤 |
| `developTools/adapters/websocket_adapter.py` | `send_to_server` 调用 `upload_group_file` / `upload_private_file` 时透传 `name=f.name or None`，确保 OneBot v11 下载文件名正确显示 |
| `run/common_config/menu.yaml` | 在帮助菜单补充点歌/搜歌/下载歌曲指令说明 |

---

## 3. 配置结构与双向互斥规则

### 3.1 `run/streaming_media/config.yaml` 新增段落
```yaml
listen_music:
  enable: true                      # 独立开关：true 启用 Bilibili 点歌并关闭网易云点歌；false 反之（热重载实时生效）
  max_concurrent_deliveries: 4      # 同时下载/封装/发送的并发上限（建议 2-4）
  interaction_timeout_seconds: 90   # 候选选歌等待超时（秒）
  snapshot_ttl_seconds: 300         # 搜索快照有效期（秒）
  voice_max_duration_minutes: 15    # 语音听歌时长上限（分钟）
  voice_max_size_mb: 25             # 语音听歌文件大小上限（MiB）
  download_max_size_mb: 100         # 文件下载大小上限（MiB，不限时长）
  use_proxy: false                  # 是否使用 basic_config.proxy.http_proxy
  selector:                         # 直听自动选曲模型（留空自动回退 core_reply.trigger_llm -> 主 LLM）
    enable: true
    api_key: ""
    base_url: ""
    model: ""
    timeout_seconds: 30
    confidence_threshold: 0.65
```

### 3.2 互斥契约（`framework_common/framework_util/music_config.py`）
- 定义统一读取函数 `listen_music_enabled(config) -> bool`：安全读取 `config.streaming_media.config.get("listen_music", {}).get("enable", False)`。
- 常量集合：
  - `BILIBILI_MUSIC_TOOLS = frozenset({"find_music", "deliver_music", "search_music"})`
  - `NETEASE_MUSIC_TOOLS = frozenset({"call_pick_music"})`
- 当 `listen_music_enabled(config) is True`：
  - `basic_plugin` 忽略 `点歌 ` 消息事件；
  - LLM 工具集自动隐藏 `call_pick_music`，仅暴露 `find_music`、`deliver_music`、`search_music`；
  - `streaming_media/cloud_music_parsing.py` 的显式 `网易云解析`/`网易云下载` 链接解析保留不受影响。
- 当 `listen_music_enabled(config) is False`：
  - `listen_music.py` 忽略全部点歌/搜歌/下载/账号指令；
  - LLM 工具集自动隐藏 `find_music`、`deliver_music`、`search_music`，自动恢复 `call_pick_music` 与 `basic_plugin` 的 `点歌 ` 指令。

---

## 4. 交互流程与数据流

### 4.1 会话键与并发安全
- **会话键（`session_id`）**：
  - 群聊：`group:{group_id}:{user_id}`
  - 私聊：`private:{user_id}`
- 同一会话的 90 秒选歌等待彼此独立：热闹群聊中其他群友发言不会误取消当前用户的选歌，也不能抢选他人序号；发起者本人发送非选歌新消息或发起新搜歌时，静默取消旧等待并清理定时器。
- **隐藏搜索租约**：每个会话的 LLM `find_music` 生成独立 `search_id`（5 分钟 TTL，全局最多 1024 条），跨会话不可访问。

### 4.2 路径一：自然语言直听（LLM FC：`find_music` + `deliver_music`）
1. 用户发 `@bot 来一首周杰伦的晴天` / `@bot 唱首歌` / 私聊 `我想听晴天`，主 LLM 提取 `title`（必填）、`artist`（可选）、`version`（仅用户明确提出时填写）调用 `find_music`。
2. `find_music` 执行 180 秒同会话同消息/同歌名去重；若命中重复，返回 `{"_terminal": True, "status": "delivered", "note": "刚刚已发送过"}`。
3. `SearchService.search(..., max_duration_ms=voice_limit)` 搜索 B 站视频（并发上限 4 拉详情）并展开分 P；若首轮候选不足 10 条且 `song_title` 与主查询不同，补充一次仅歌名查询并按 `bvid:cid` 保序去重合并。
4. **自动选曲（`selector.enable == true`）**：
   - 仅 1 条候选时直接选中；多条候选时取前 5 条送快速选曲器（优先 `listen_music.selector` 配置，留空依次回退 `core_reply.trigger_llm`、`core_reply.llm.openai` / `gemini`）输出 JSON `{"position": int, "confidence": float}`；
   - 若命中有效序号且 `confidence >= confidence_threshold`，按序最多尝试 3 条候选（首选 + 2 条备选）进行交付：下载封装后发送简短歌名前言（`《标题》`）+ 语音（失败回退文件）；
   - 成功返回 `{"_terminal": True, "status": "delivered", "title": "..."}`；全部尝试失败则向用户发送明确错误并返回 `{"_terminal": True, "status": "failed", "message": "..."}`。
5. **降级两步选曲**：若选曲器关闭、超时或置信度不足，返回受限候选列表（`{"status": "candidates", "search_id": "...", "candidates": [...]}`，不带 `_terminal`），由主 LLM 在集合内语义选定并调用 `deliver_music(search_id, position, note?)` 完成交付与终止。

### 4.3 路径二：纯指令智能直听（`点歌 <内容>`）
- 群聊/私聊直接发送 `点歌 <内容>`（不区分多余空格，自动剥离前导 `@bot`）：
  1. 若 `<内容>` 为空，提示用法；
  2. 若检测到 `AV`/`BV` 号或标准 B 站视频链接，走精确视频详情展开并进入**显式选歌列表**（路径三）；
  3. 否则执行关键词检索（≤15 分钟）+ 快速选曲器自动选曲并直发语音；若无高置信结果（或选曲器关闭），自动转为展示最多 10 条候选列表并开启 90 秒选歌等待。

### 4.4 路径三：显式搜歌与下载（指令 + LLM FC `search_music`）
- **触发方式**：
  - 纯指令：`搜索歌曲 <词>`、`搜歌 <词>`、`下载歌曲 <词>`、`下载音乐 <词>`（群聊/私聊均支持）；
  - LLM 工具：`search_music(title, artist?, version?)`（用于明确搜歌、下载，或原文包含 AV/BV 链接时；从 `event.pure_text` 自动解析 `video_ref` 精确展开分 P）。
- **交互规则**：
  - 展示最多 10 条候选（不限时长，>15 分钟标注 `，仅可下载`），启动 90 秒选歌等待，并返回 `{"_terminal": True, "status": "selection_prompted"}`；
  - 选歌语法支持阿拉伯数字 `1`-`10` 与中文 `一`-`十`，前缀/后缀动词 `听`/`播放`/`下载`，例如：`1`、`第1首`、`一`、`1 下载`、`下载第2首`、`取消`；
  - 命中 `取消`：发送 `已取消选歌。` 并结束等待；
  - 命中超 15 分钟候选且未带 `下载`：回复 `第 N 首时长超过 15 分钟，仅可下载；请回复“N 下载”。` 并**保留等待**；
  - 正常命中：从原 `SearchSnapshot` 取出对应 `bvid:cid` 执行交付（语音或文件），结束后关闭等待；
  - 等待满 90 秒无有效回复：发送 `没有收到选歌回复，本次搜索已结束。`；
  - 等待期间发起者发送任意非选歌消息：静默取消等待（不拦截该新消息，正常交给 `core_reply` 或其他插件处理）。

### 4.5 与 `core_reply` 防撞与终止静默
- `listen_music.py` 暴露同步函数 `is_active_selection_message(event) -> bool`，处理并发 `EventBus` 下处理器无序调度的竞态问题：
  1. `listen_music` 在处理选歌回复（`序号`、`序号 下载`、`取消`）时，在**首个 `await` 之前**同步标记 `event._listen_music_consumed = True` 并记录短生命周期已消费事件键；
  2. `is_active_selection_message(event)` 在以下任一条件成立时返回 `True`：
     - `getattr(event, "_listen_music_consumed", False)` 为真（`listen_music` 先于 `core_reply` 调度）；
     - `listen_music_enabled(config)` 为真、对应 `session_id` 存在未过期的活动选歌等待、且消息文本匹配选歌语法或 `取消`（`core_reply` 先于 `listen_music` 调度）。
  由此在两种协程调度顺序下均保证 100% 确定性防撞。
- `core_reply/main.py` 在 `handle_group` 与 `handle_private` 入口调用该函数，为 `True` 时直接 `return`，防止私聊或群聊插话回复数字。
- `llm_client.py` 在 OpenAI 与 Gemini 两条工具调用路径检查工具返回值：若 `isinstance(ret, dict) and ret.get("_terminal") is True`，将 `should_continue` 置为 `False` 并在 `event` 上标记 `_tool_terminated = True`；`reply_engine.py` 检测到该标记且 `raw_reply` 为空时直接正常返回，不触发空回复重试。

---

## 5. 音频交付、账号凭证与错误处理

### 5.1 Bilibili 协议与有界媒体存储
- **WBI 签名**：请求 `/x/web-interface/nav` 派生 32 位 mixin key，缓存 10 分钟；遇业务码 `-403`/`-352` 自动清空缓存并重试一次。
- **音频流选择与抗超时**：`playurl` (`fnval=16`, `qn=80`, `platform=pc`) 优先选取 DASH `audio` 中码率 `<= 192 kbps` 的最高码率流（均超过时取最低码率）；无 DASH 时回退单段 `durl` MP4。对 `/upgcxcode/` 路径自动降权 `upos-sz-mirrorcosov.bilivideo.com` 与 `upos-hz-mirrorakam.akamaized.net`，并附加稳定 UPOS 镜像作为备用 URL。
- **ffmpeg 无重编码封装**：`ffmpeg -hide_banner -loglevel error -y -i <in> -vn -c:a copy <out>.m4a`。无 `ffmpeg` 时直接抛出 `FfmpegUnavailableError`，不执行下载。
- **资源边界与临时文件生命周期**：
  - 临时目录位于 `data/listen_music/media/`；
  - 进程首次启动初始化运行态时执行 `MediaStore.reclaim_stale()` 清理上次异常退出遗留文件；插件热重载（再次调用 `main(bot, config)`）时安全取消旧选歌定时器、关闭旧 `MediaStore` 与旧 `aiohttp.ClientSession` 后重建运行态；
  - 下载前申请信号量（容量 `max_concurrent_deliveries`），持续持有至 `_send_delivery` 的 `finally: await media.release(result.media)` 删除临时文件并归还名额，慢发送自动背压排队，无磁盘堆积。

### 5.2 多适配器发送与语音回退
- **语音发送判定**：通过 `bot.send(event, Record(file=str(path)))` 发送；除捕获异常外，同时检查返回值：若返回 `None`，或为 `dict` 且 `status == "failed"` / `retcode` 非 0，即判定语音发送失败并自动回退到文件发送。
- **文件发送与 OneBot 文件名修复**：通过 `bot.send(event, [File(file=str(path), name=result.media.filename)])` 发送（文件名形如 `<标题> - <UP主>.m4a`，非法字符清洗且截断至 120 字符）；同步修复 `developTools/adapters/websocket_adapter.py` 在 `send_to_server` 中向 `upload_group_file` / `upload_private_file` 透传 `name=f.name or None`。

### 5.3 Bilibili 凭证优先级与主人管理指令
- **凭证解析顺序**（每次请求动态读取，仅在内存构造成 Cookie 头，绝不打印或返回给用户/LLM）：
  1. 插件独立凭证 `data/listen_music/accounts.json`（若存在且非空）；
  2. 回退读取 Eridanus 现有 `AsyncSQLiteDatabase` 中 `bili_dynamic` 记录的 `info.cookies`（字段映射 `sessdata -> SESSDATA`、`dedeuserid -> DedeUserID`、`bili_jct`、`buvid3`、`ac_time_value`）；
  3. 均不存在时以匿名模式运行。
- **主人指令**（校验 `basic_config.master.id`，非主人忽略或拒绝，群聊/私聊可用）：
  - `/听歌状态`：回报功能开关、`ffmpeg` 检测结果、当前凭证来源（独立登录 / 复用 `bili_dynamic` / 匿名）与账号昵称、活跃选歌会话数与媒体并发配置；
  - `/听歌登录`：拉取 Bilibili Web 登录二维码，用 `qrcode` 生成临时 PNG 发送并轮询（180 秒超时），登录成功后原子写入 `data/listen_music/accounts.json` 并尝试撤回二维码消息，结束后删除临时 PNG；
  - `/听歌登出`：删除 `data/listen_music/accounts.json`（不触碰 `bili_dynamic` 数据）。

### 5.4 错误处理原则
- 所有面向聊天用户的错误消息保持简短明确，不暴露 Cookie、API Key 或堆栈跟踪：
  - 缺少 `ffmpeg` → `宿主机未安装 ffmpeg，暂时无法听歌或下载歌曲`
  - 语音超 15 分钟 → `歌曲时长超过 15 分钟，请回复“序号 下载”发送文件`
  - 体积超限 → `音频文件超过 25 MiB 限制` / `音频文件超过 100 MiB 限制`
  - B 站请求失败 → `Bilibili 搜索暂时不可用，请稍后重试` / `Bilibili 音频下载失败`
  - AV/BV 无效 → `无法打开指定的 Bilibili 视频`
  - 快照过期 → `搜索结果已过期，请重新搜索。`

---

## 6. 验证与测试策略

全部核心逻辑与集成路径在 `tests/listen_music/` 下通过 `pytest` / `unittest` 离线验证（使用 fake HTTP session、fake ffmpeg runner、fake bot & event），不依赖真实 B 站网络、真实 `ffmpeg` 或在线 QQ 连接：

1. `test_matcher.py`：查询清理、不追加“原版”、保留版本标签、按 `bvid:cid` 去重、时长与数量守卫。
2. `test_bilibili.py`：WBI 签名确定性、`-403/-352` key 刷新重试、AV/BV 与链接解析（含拒绝 `b23.tv`）、DASH ≤192kbps 选流与 progressive 回退、UPOS 镜像降权与补充、二维码登录状态机。
3. `test_services_and_selection.py`：单 P/多 P 分 P 展开与歌名守卫、不足 10 条补召回与顺序保持、AV/BV 全分 P 展开且不回退关键词搜索、超 15 分钟标注“仅可下载”、快照会话隔离与 TTL/容量淘汰。
4. `test_media.py`：语音与下载双限制（时长/体积/共享备用 URL 超时）、并发信号量背压、启动遗留回收、异常/取消/释放时临时文件零残留。
5. `test_accounts_and_selector.py`：凭证优先级（独立 > `bili_dynamic` > 匿名）、Cookie 脱敏、选曲 JSON/Markdown 围栏解析与低置信度回退。
6. `test_integration.py`：`enable` 双向互斥（`basic_plugin` 与 `core_reply` 工具过滤热切换）、`点歌`/`搜索歌曲`/`下载歌曲` 端到端流程、90 秒超时与非选歌消息取消、超长曲目保留等待、语音失败自动回退文件、OneBot `upload_group_file`/`upload_private_file` 透传 `name`、`core_reply` 防撞与 `_terminal` 静默终止。

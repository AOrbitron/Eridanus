# Eridanus 架构说明

本文档说明 Eridanus 当前的多平台接入、双 Bot 桥接、Live2D 双通道联动以及核心插件与记忆体系架构。

---

## 1. 整体通信架构

```mermaid
flowchart TB
    subgraph Clients["多端接入层"]
        QQ["QQ 平台\nOneBot v11 (WS :3001)\nMilky 1.3 (HTTP+WS :3002)"]
        TG["Telegram Bot API\ntelegram_adapter.py\n长轮询 <-> OneBot 事件转换"]
        WEB["WebUI 管理台\nReact + Ant Design Pro\nREST + WebSocket"]
        AND["Android 悬浮窗应用\nEridanus-Android\n截屏 / 翻译 / 视觉建议"]
        L2D["Live2D 桌面宠 / 远程独立端\nElectron + PIXI + Cubism 4\n聊天 / 触摸 / 屏幕伴随 / 口型同步"]
    end

    subgraph Hub["Multi-Platform Hub (web/server_new.py :5007)"]
        WS_HUB["WebSocket 总线 (/api/ws)\n虚拟路由分发 + adapter_source 标记"]
        REST_HUB["REST API (/api/*)\n配置 / 插件管理 / Android HTTP 接入"]
        L2D_PROXY["Live2D 专属代理 (/live2dchat/*)\n模型热切换 & WPK 导入 / 流式 TTS\n表情导演 LLM / 前台窗口检测"]
    end

    subgraph Bridge["双 Bot 桥接层 (DualBotManager)"]
        BOT1["bot1 (主 Bot)\nQQ 原生协议直连"]
        BOT2["bot2 (副 Bot)\nWebSocketBot 连接 Hub"]
        BUS["统一事件总线 (bot1.event_bus)\n虚拟群路由 / 非 QQ 通道透传\nlive2d & copilot 标记转发"]
    end

    subgraph Core["Eridanus Bot Core & Plugins (run/)"]
        MAI["coreReply (core_reply)\n多模型 LLM / Function Calling\nMCP / 动态 Skills / 主动关怀"]
        MEM["记忆与知识体系\n跨平台上下文共享 (/bind & master.id)\n记忆槽 & 印象 / RAG 长期记忆 & 知识库"]
        MM["多模态与 Live2D 联动\n视觉理解 / Screen Copilot 桌面伴随\ntrigger_live2d_action 实时动作控制"]
        PLUG["插件与工具生态\ntts_v2 多引擎语音 / AI 绘图与音乐\n资源搜索与社媒解析 / CLI 编程助手 / 定时任务"]
    end

    subgraph Storage["持久化与外部服务"]
        DB["SQLite & Redis\nmai_rag_memory.db / context_store.db\nimpression_store.db / webui_chat_database.db"]
        EXT["外部模型与语音服务\nLLM / Embedding / Reranker\nBreeze-TTS 2 / GPT-SoVITS / VITS"]
    end

    QQ <-->|"原生协议直连"| BOT1
    TG <-->|"WS /api/ws"| WS_HUB
    WEB <-->|"WS /api/ws"| WS_HUB
    WEB <-->|"HTTP /api/*"| REST_HUB
    AND <-->|"HTTP /api/android/*"| REST_HUB
    L2D <-->|"WS /api/ws (聊天 / 动作帧)"| WS_HUB
    L2D <-->|"HTTP /live2dchat/*"| L2D_PROXY

    REST_HUB -.->|"封装 OneBot 事件并等待回包"| WS_HUB
    WS_HUB <-->|"WS /api/ws"| BOT2
    BOT1 <--> BUS
    BOT2 <--> BUS
    BUS <--> Core

    MAI <--> MEM
    MAI <--> MM
    MM -.->|"live2d_control 控制帧"| BUS
    Core <--> DB
    Core <--> EXT
    L2D_PROXY <--> EXT
```

---

## 2. 多平台虚拟路由

主进程（`main.py`）通过 `DualBotManager` 将 QQ 原生通道（`bot1`）与 Multi-Platform Hub 通道（`bot2`）统一汇聚到 `bot1.event_bus`，并按来源自动路由回复：

| 接入平台 | 接入方式 | `adapter_source` | 虚拟群 / 会话路由规则 | 上下文与记忆共享方式 |
| :--- | :--- | :--- | :--- | :--- |
| **QQ** | 直连 `bot1`（OneBot v11 WS `:3001` 或 Milky 1.3 HTTP+WS `:3002`） | 原生透传 | 真实 QQ 群号 / 私聊号 | 原生 QQ `user_id` / `group_id` |
| **WebUI 管理台** | `web/server_new.py`（React + AntD Pro，REST + `/api/ws`） | `webui` | 模拟群 `879886836` | 自动绑定主人 `master.id`（`bot2.fix_id`） |
| **Live2D 桌宠 / 远程端** | `web/server_new.py`（`/api/ws` + `/live2dchat/*`，远程支持 Token 鉴权） | `webui`（附带 `live2d` / `copilot` 标记） | 默认 `private` 私聊模式（也可切至 `879886836`） | 私聊模式直接共享主人 QQ 私聊上下文与记忆 |
| **Telegram** | `telegram_adapter.py` 长轮询 ↔ Hub `/api/ws` | `telegram` | `111110{id}` 超级群/频道、`111111{id}` 普通群、`111112{id}` 私聊 | 通过 `/bind <qq_id>` 绑定共享 QQ 用户记忆 |
| **Android 悬浮窗** | HTTP `/api/android/ask` 等接口 ↔ Hub `/api/ws` | `android` | 虚拟群 `222222` | 请求时直接透传 QQ `user_id` |

> **非 QQ 通道策略**：所有经由 `bot2`（`from_secondary=True`）进入的 `webui` / `telegram` / `android` 渠道，插件可据此自动关闭针对公共平台的图片混淆、灰度处理与 PDF 加密等限制。

---

## 3. Live2D 联动流程

Live2D 客户端（`run/live2d/desktop/`，基于 Electron + PIXI + Cubism 4）既可作为本地桌宠由 `Live2DProcessManager` 托管（`/live2d on|off|状态|模型|导入`），也支持通过 Token 作为远程独立客户端接入。

```mermaid
sequenceDiagram
    participant L2D as Live2D 客户端 (Electron/Cubism 4)
    participant HUB as Multi-Platform Hub (:5007)
    participant CORE as DualBotManager & core_reply
    participant EXT as 外部 LLM / TTS 服务

    Note over L2D: 触发来源: 聊天输入 / HitArea 触摸 / 手动看屏 / 前台窗口主动伴随
    L2D->>HUB: WS /api/ws (消息 + live2d / copilot / 截屏)
    HUB->>CORE: 封装为 Private/Group 事件经 bot2 注入 event_bus
    CORE->>CORE: 注入 Live2D 人设、可用动作表情表与 Screen Copilot 上下文
    CORE->>EXT: 调用主 LLM (含 Function Calling)

    opt LLM 主动触发动作/表情
        CORE-->>HUB: trigger_live2d_action -> live2d_control 控制帧
        HUB-->>L2D: WS 实时下发 motion / expression
    end

    CORE-->>HUB: 路由文本 / 图片回复经 bot2 返回
    HUB-->>L2D: WS 下发回复内容 (避脸气泡展示)

    par 流式语音与实时口型同步
        L2D->>HUB: POST /live2dchat/tts/stream (降级 /live2dchat/tts)
        HUB->>EXT: 代理 Breeze-TTS 2 (零落盘 PCM 流) / GPT-SoVITS
        EXT-->>L2D: 音频流 -> WebAudio AnalyserNode 驱动 ParamMouthOpenY
    and 表情导演联动
        L2D->>HUB: POST /live2dchat/llm (失败时本地关键词兜底)
        HUB->>EXT: 表情导演 LLM 判定情绪与动作
        EXT-->>L2D: 播放对应表情与动作
    end
```

---

## 4. 核心引擎、记忆与 RAG 体系

- **coreReply (`run/core_reply/`)**：支持 OpenAI / Gemini 等多模型流式对话、Function Calling、MCP stdio 工具接入、动态 Skills 加载、情绪与拟人化分句回复、主动关怀（Proactive）与多模态视觉理解。
- **短期上下文与结构化记忆**：基于 Redis + SQLite（`context_store.db`、`impression_store.db`）维护多轮上下文、记忆槽与用户印象。
- **RAG 长期记忆与知识库**：
  - 共用 SQLite 数据库（`data/dataBase/mai_rag_memory.db`），向量经 L2 归一化后以 `float32` `BLOB` 存储。
  - **长期记忆检索**（`rag_retrieval.py`）：按 `scope` 与 `namespace` 过滤后采用**精确暴力扫描**（`numpy.dot` 双查询 RRF）+ 纯 Python 现场 Okapi BM25 + 时间衰减与时间窗口加权。
  - **多知识库检索**（`rag_knowledge.py`）：同样采用 `numpy.dot` 精确余弦相似度扫描与 shingle 去重，可选接入外部 HTTP Reranker（如 `BAAI/bge-reranker-v2-m3`）精排。
- **插件生态 (`run/`)**：涵盖 `tts_v2` 多引擎语音合成、AI 绘图与音乐生成（SD / ComfyUI / NovelAI / Suno 等）、资源搜索与社媒解析、CLI 编程助手（`/codex`、`/claude`）、定时任务与游戏/ACG 工具。

<p align="center">
  <img src="https://github.com/AOrbitron/Eridanus/blob/master/web/dist/eridanus.svg" width="250" height="250" alt="Shiro">
</p>

<div align="center">

# Eridanus

_🎊 基于 [OneBot](https://github.com/howmanybots/onebot/blob/master/README.md) 协议的多功能bot兼python开发框架 🎊_<br>

</div>

<p align="center">
    <a href="https://github.com/AOrbitron/Eridanus/issues"><img src="https://img.shields.io/github/issues/AOrbitron/Eridanus?style=flat-square" alt="issues" /></a>
    <a href="https://github.com/AOrbitron/Eridanus/blob/master/LICENSE"><img src="https://img.shields.io/github/license/AOrbitron/Eridanus?style=flat-square" alt="license"></a>
    <a href="https://eridanus-doc.vercel.app"><img src="https://img.shields.io/badge/docs-Vercel-blue?style=flat-square" alt="docs" /></a>
    <a href="https://qm.qq.com/q/4iD3sVJNZe"><img src="https://img.shields.io/badge/QQ群-1050663831-brightgreen.svg?style=flat-square" alt="qq-group"></a>
    <a href="https://github.com/howmanybots/onebot"><img src="https://img.shields.io/badge/OneBot-v11-blue?style=flat-square&logo=data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABABAMAAABYR2ztAAAAIVBMVEUAAAAAAAADAwMHBwceHh4UFBQNDQ0ZGRkoKCgvLy8iIiLWSdWYAAAAAXRSTlMAQObYZgAAAQVJREFUSMftlM0RgjAQhV+0ATYK6i1Xb+iMd0qgBEqgBEuwBOxU2QDKsjvojQPvkJ/ZL5sXkgWrFirK4MibYUdE3OR2nEpuKz1/q8CdNxNQgthZCXYVLjyoDQftaKuniHHWRnPh2GCUetR2/9HsMAXyUT4/3UHwtQT2AggSCGKeSAsFnxBIOuAggdh3AKTL7pDuCyABcMb0aQP7aM4AnAbc/wHwA5D2wDHTTe56gIIOUA/4YYV2e1sg713PXdZJAuncdZMAGkAukU9OAn40O849+0ornPwT93rphWF0mgAbauUrEOthlX8Zu7P5A6kZyKCJy75hhw1Mgr9RAUvX7A3csGqZegEdniCx30c3agAAAABJRU5ErkJggg=="></a>
</p>

<p align="center">
  <a href="https://eridanus-doc.vercel.app">文档</a>
  ·
  <a href="https://github.com/AOrbitron/Eridanus/releases">下载</a>
  ·
  <a href="https://eridanus.netlify.app/getting-started/">快速开始</a>
  ·
  <a href="">参与贡献</a>
</p>

# 部署
[文档](https://eridanus-doc.vercel.app)   
[文档 备用站1](https://eridanus.netlify.app)      
[文档 备用站2](https://eridanus.apollodorus.xyz)   
 
## 签名服务
考虑到目前主要onebot实现(协议端)已全部停止维护，为确保项目正常使用，Eridanus提供闭源的**签名服务**。    
[签名服务文档](https://eridanus-doc.vercel.app/docs/getting-started/qsign)    
签名服务地址`https://qsign.apollodorus.xyz/`      
需前往 [Eridanus项目群](https://qm.qq.com/q/4iD3sVJNZe) 获取注册邀请码。邀请码及相关服务不收取任何费用，每个签名网关账号可绑定`2个`qq以调用签名服务。   
签名版本为`54395/55123`，均已通过多账号多日运行实测。     

# 交流
QQ群：1050663831  [点击加入](https://qm.qq.com/q/4iD3sVJNZe)
telegram群组：[点击加入](https://t.me/+BUcoYoUebgIzMWFl)

**如果您对此项目的开发工作感兴趣，欢迎加入我们🎉。**    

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
[ARCHITECTURE.md](./ARCHITECTURE.md)

# 派生项目
- [vits api](https://github.com/avilliai/vits_api) 本地部署vits语音合成服务端，已打包。
- [Eridanus-dep](https://github.com/AOrbitron/eridanus-dep) 一个轻量化、易于上手的onebot v11 python SDK。
- [material-dashboard](https://github.com/avilliai/material-dashboard) 基于原版material-dashboard项目修改而成的Eridanus webui。
- [Eridanus-Android](https://github.com/AOrbitron/Eridanus-Android) Eridanus Android 悬浮窗副驾驶与多模态屏幕翻译助理。
# 开源协议
Eridanus is licensed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) . Everyone is FREE to access, use, modify, and redistribute this project under the same license, but commercial use is strictly prohibited.  
Unauthorized commercial usage of Eridanus is explicitly forbidden under this license.   
If you like the project, please give it a star!    

[![License: CC BY-NC-SA 4.0](https://licensebuttons.net/l/by-nc-sa/4.0/88x31.png)](https://creativecommons.org/licenses/by-nc-sa/4.0/)

Eridanus 采用 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) 许可证。任何人均可免费获取、使用、修改，并以相同协议重新分发本项目，但仅限于非商业用途。   
未经授权的任何商业用途均被禁止。      
如果你喜欢这个项目，请给我们一个 Star！
# Thanks to all contributors for their efforts

<a href="https://github.com/AOrbitron/Eridanus/graphs/contributors" target="_blank">
  <img src="https://contrib.rocks/image?repo=AOrbitron/Eridanus" />
</a>

[![Star History Chart](https://api.star-history.com/svg?repos=AOrbitron/Eridanus&type=Date)](https://www.star-history.com/#AOrbitron/Eridanus&Date)

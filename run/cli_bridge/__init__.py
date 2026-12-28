# -*- coding: utf-8 -*-
plugin_description = "Codex / Claude CLI 双向交互式智能体桥接（支持多会话、工作区切换、运行中纠偏与审批）"

# 框架动态导入工具函数
dynamic_imports = {
    "run.cli_bridge.main": [
        "run_cli_tool",
        "cli_session_control",
    ]
}

# Gemini / OpenAI Function Calling 声明规范
function_declarations = [
    {
        "name": "run_cli_tool",
        "description": (
            "调用宿主机本地已配置的 AI 编程智能体（Codex 或 Claude CLI）执行编程、代码审查、脚本编写、系统运维等任务。"
            "支持延续会话上下文、运行中途纠偏、指定工作目录与权限档位；耗时较长的任务会自动转入后台执行并在完成或需要审批时主动汇报，不阻塞正常聊天。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "provider": {
                    "type": "string",
                    "enum": ["codex", "claude"],
                    "description": "要调用的 CLI 智能体类型：codex 或 claude",
                },
                "prompt": {
                    "type": "string",
                    "description": "需要交给代码智能体执行的完整任务描述、修改需求或补充纠偏指令",
                },
                "reset_session": {
                    "type": "boolean",
                    "description": "是否开启全新独立会话。默认 false（延续当前会话上下文）",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选：指定执行的工作目录绝对路径；留空则沿用当前会话目录或项目根目录",
                },
                "mode": {
                    "type": "string",
                    "enum": ["full-auto", "ask", "readonly"],
                    "description": "可选：权限档位。full-auto（全自动，默认）、ask（危险命令/修改前向用户审批）、readonly（只读分析）",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max", "default"],
                    "description": "可选：思考深度。Codex 支持 none/minimal/low/medium/high/xhigh；Claude 支持 low/medium/high/xhigh/max；default 表示跟随 CLI 默认",
                },
                "image_path": {
                    "type": "string",
                    "description": "可选：附带图片的本地路径或 URL",
                },
            },
            "required": ["provider", "prompt"],
        },
    },
    {
        "name": "cli_session_control",
        "description": (
            "管理当前用户正在运行或已保存的 Codex / Claude CLI 会话："
            "查询实时进度（status）、向运行中的任务中途纠偏（steer）、响应审批或追问（approve/always/deny/cancel/answer）、"
            "优雅中止任务（stop）、查看代码改动（diff）或列出历史会话（list）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "steer", "approve", "always", "deny", "cancel", "answer", "stop", "diff", "list"],
                    "description": "要执行的会话控制操作",
                },
                "provider": {
                    "type": "string",
                    "enum": ["codex", "claude"],
                    "description": "目标 CLI 引擎（默认 codex）",
                },
                "text": {
                    "type": "string",
                    "description": "当 action 为 steer（补充纠偏指令）或 answer（回答 Agent 提问）时传入的内容",
                },
                "session_id": {
                    "type": "string",
                    "description": "可选：指定操作的会话 ID；留空则作用于当前活跃会话",
                },
            },
            "required": ["action"],
        },
    },
]

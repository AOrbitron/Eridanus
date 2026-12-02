plugin_description = "live2d desktop pet"

dynamic_imports = {
    "run.live2d.service.live2d_bridge": [
        "trigger_live2d_action",
    ]
}

function_declarations = [
    {
        "name": "trigger_live2d_action",
        "description": (
            "驱动桌面或网页端正在展示的 Live2D 虚拟形象执行指定动作或切换表情。"
            "请严格使用系统提示词【Live2D 桌面形象动作控制】中列出的当前模型可用 motion 或 expression 名称。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "motion": {
                    "type": "string",
                    "description": "要播放的动作组名称（须为当前模型可用动作组之一），不需要动作时传空字符串。",
                },
                "expression": {
                    "type": "string",
                    "description": "要切换的表情名称（须为当前模型可用表情之一），不切换表情时传空字符串。",
                },
                "reset_expression": {
                    "type": "boolean",
                    "description": "是否清除当前持续表情恢复默认待机。",
                },
            },
        },
    }
]

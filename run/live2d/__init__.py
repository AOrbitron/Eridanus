plugin_description = "live2d"

dynamic_imports = {
    "run.live2d.service.live2d_bridge": [
        "trigger_live2d_action",
    ]
}

function_declarations = [
    {
        "name": "trigger_live2d_action",
        "description": "驱动Live2D模型做动作或换表情，名称须来自提示词【Live2D 桌面形象动作控制】",
        "parameters": {
            "type": "object",
            "properties": {
                "motion": {"type": "string", "description": "动作组名，空串跳过"},
                "expression": {"type": "string", "description": "表情名，空串跳过"},
                "reset_expression": {"type": "boolean", "description": "恢复默认表情"},
            },
        },
    }
]

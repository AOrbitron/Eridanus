# -*- coding: utf-8 -*-
plugin_description = "定时任务与智能调度"

dynamic_imports = {
    "run.scheduled_tasks.schedule_tool": [
        "schedule_task",
    ]
}

function_declarations = [
    {
        "name": "schedule_task",
        "description": "定时任务管理：create创建(单次/循环，支持文本提醒或定时调用已注册tool，自动按城市换算时区)、cancel取消、list查询生效任务",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "cancel", "list"],
                },
                "description": {
                    "type": "string",
                    "description": "任务描述(create必填)",
                },
                "time_str": {
                    "type": "string",
                    "description": "触发时间如08:30/30分钟后/10-24 08:30(create必填)",
                },
                "recur_type": {
                    "type": "string",
                    "enum": ["once", "daily", "weekly", "workday", "weekend", "yearly"],
                    "description": "循环模式，默认once",
                },
                "weekdays": {
                    "type": "string",
                    "description": "weekly星期如1,3,5",
                },
                "action_type": {
                    "type": "string",
                    "enum": ["message", "tool"],
                    "description": "message文本提醒，tool调用已注册函数",
                },
                "prompt_or_message": {
                    "type": "string",
                    "description": "message提示词",
                },
                "tool_name": {
                    "type": "string",
                    "description": "tool模式必填，可用工具准确名",
                },
                "tool_params": {
                    "type": "object",
                    "description": "tool业务参数(勿填bot/event/config)",
                },
                "city": {
                    "type": "string",
                    "description": "城市时区(可选)",
                },
                "task_id_or_keyword": {
                    "type": "string",
                    "description": "cancel必填：任务ID/序号/关键词/all",
                },
            },
            "required": ["action"],
        },
    }
]

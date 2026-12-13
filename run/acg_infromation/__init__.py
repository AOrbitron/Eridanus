plugin_description = "ACG相关信息查询插件"

"""
函数调用所需
"""
dynamic_imports = {
    "run.acg_infromation.func_collection": [
        "anime_game_service_func_collection",
    ],
}

function_declarations = [
    {
        "name": "anime_game_service_func_collection",
        "description": "ACG/游戏查询：碧蓝档案、Steam、Bangumi(番剧/书籍/游戏/音乐/三次元)",
        "parameters": {
            "type": "object",
            "properties": {
                "m_type": {"type": "string", "enum": ["blue_archive", "steam", "bangumi"]},
                "query_target": {"type": "string", "description": "关键词"},
                "cat": {"type": "string", "enum": ["全部", "动画", "书籍", "游戏", "音乐", "三次元"], "description": "bangumi分类"},
            },
            "required": ["m_type", "query_target"],
        },
    },
]

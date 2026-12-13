plugin_description = "基础功能集合"


dynamic_imports = {
    "run.basic_plugin.basic_plugin": [
        "call_weather_query", "call_setu","call_tarot", "call_pick_music",
        "call_fortune","call_menu"
    ],
    "run.basic_plugin.image_search":
        ["call_image_search"],
}
function_declarations=[
    {
        "name": "call_weather_query",
        "description": "查询天气。",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "可选，指定要查询的城市，未指定 location 时，自动读取当前用户数据库中城市数据"
                }
            },
            "required": []
        }
    },
    {
        "name": "call_setu",
        "description": "根据关键字发送一张图片（涩图图片）",
        "parameters": {
            "type": "object",
            "properties": {
                "tags": {
                    "type": "array",
                    "description": "想要的关键字。eg.黑丝 白丝",
                    "items": {
                        "type": "string"
                    }
                },
                "num": {
                    "type": "integer",
                    "description": "返回的图片数量，默认为1"
                }
            },
            "required": [
                "tags"
            ]
        }
    },
    {
        "name": "call_image_search",
        "description": "搜图(出处/作者/本子/番号)或识别动漫角色；未要求勿调用",
        "parameters": {
            "type": "object",
            "properties": {
                "image_url": {
                    "type": "string",
                    "description": "图片URL或本地路径"
                },
                "mode": {
                    "type": "string",
                    "enum": ["all", "character"],
                    "description": "all=综合搜图(默认), character=仅识别人物"
                }
            },
            "required": [
                "image_url"
            ]
        }
    },
    {
        "name": "call_pick_music",
        "description": "网易云点歌发卡片(card)或解析下载歌曲音频(download，支持歌名/链接/ID)",
        "parameters": {
            "type": "object",
            "properties": {
                "aim": {"type": "string", "description": "歌名/歌手/网易云链接或歌曲ID"},
                "action": {"type": "string", "enum": ["card", "download"], "description": "card点歌(默认)/download下载"},
                "level": {"type": "string", "enum": ["标准", "极高", "无损", "hires", "超清母带"], "description": "下载音质(可选)"}
            },
            "required": ["aim"]
        }
    },
    {
        "name": "call_tarot",
        "description": "抽取一张塔罗牌。"
    },
    {
        "name": "call_fortune",
        "description": "今日占卜（运势卡片）。"
    },

    {
        "name": "call_menu",
        "description": "发送功能列表/菜单/帮助指令。"
    },

]

plugin_description="资源搜集(r18)"


dynamic_imports = {
    "run.resource_collector.resource_search": [
        "jm_comic", "zlib_book", "call_asmr"
    ],
    "run.resource_collector.engine_search": ["web_search"],
    "run.resource_collector.func_collection": ["iwara_search", "iwara_tendency","telegram_stickers_download"],
}
function_declarations=[
    {
        "name": "jm_comic",
        "description": "JMComic漫画：search搜索、preview预览/验车(验车xxxx必用)、download下载PDF",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search", "preview", "download"]},
                "query": {"type": "string", "description": "搜索词(search)"},
                "comic_id": {"type": "integer", "description": "车牌号(preview/download)"}
            },
            "required": ["action"]
        }
    },
    {
        "name": "zlib_book",
        "description": "Z-Library搜书/下载小说(勿用于JM漫画)",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search", "download"]},
                "query": {"type": "string", "description": "书名/作者(search)"},
                "book_id": {"type": "string", "description": "书ID(download)"},
                "hash": {"type": "string", "description": "书hash(download)"}
            },
            "required": ["action"]
        }
    },
    {
        "name": "call_asmr",
        "description": "ASMR助眠音频：hotest热门、random随机、latest最新、search关键词搜索、download按RJ号或链接下载打包zip",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["hotest", "random", "latest", "search", "download"],
                    "description": "模式"
                },
                "query": {"type": "string", "description": "搜索关键词(search必填)"},
                "rj_id": {"type": "string", "description": "RJ号或asmr.one链接(download必填)"}
            },
            "required": ["mode"]
        }
    },
    {
        "name": "web_search",
        "description": "联网搜实时信息或读网页正文(勿用于点歌/搜图)；传query搜索，传url读网页(非下载链接)",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索词或网页提问"},
                "url": {"type": "string", "description": "网页URL(多个逗号分隔)"}
            }
        }
    },
    {
        "name": "iwara_search",
        "description": "根据关键词/视频id在iwara搜索/下载视频",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string", "enum": ["download", "search"],
                    "description": "操作类型"
                },

                "aim": {
                    "type": "string",
                    "description": "搜索关键字/要下载的视频id"
                }
            },
            "required": [
                "operation",
                "aim"
            ]
        }
    },
    {
        "name": "iwara_tendency",
        "description": "查询iwara的热门视频、当前趋势、最新视频的榜单",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string", "enum": ["hotest", "trending", "latest"], "description": "热门，当前趋势，最新"
                }
            },
            "required": [
                "mode"
            ]

        }
    },
    {
        "name": "telegram_stickers_download",
        "description": "telegram贴纸下载",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "贴纸的链接"
                }
            },
            "required": [
                "url",
            ]
        }
    },
]
plugin_description = "媒体服务"

dynamic_imports = {
    "run.streaming_media.youtube": ["download_video"],
    "run.streaming_media.listen_music": ["find_music", "deliver_music", "search_music"],
}
function_declarations = [
    {
        "name": "download_video",
        "description": "多平台媒体下载：支持B站、YouTube、X(Twitter)、抖音、小红书、微博、ASMR100的视频/音频/图片",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "链接或RJ号"},
                "type": {
                    "type": "string",
                    "enum": ["video", "audio", "image"],
                    "description": "video视频(默认)/audio音频(asmr100仅audio)/image图片",
                },
                "platform": {
                    "type": "string",
                    "enum": ["auto", "bilibili", "youtube", "x", "douyin", "xiaohongshu", "weibo", "asmr100"],
                    "description": "平台，默认auto自动识别",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "find_music",
        "description": "Bilibili 直接听歌一站式工具。传入具体歌名、歌手和版本偏好；“唱首歌”时先选定具体歌曲再调用。自动检索并直接发语音，返回 status=delivered 表示已发送，不要再输出确认或过程文字；仅返回 status=candidates 时从结果中选定 position 调用 deliver_music。不要用于明确搜歌或下载。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "具体歌曲名"},
                "artist": {"type": "string", "description": "歌手或演者，无明确线索时省略"},
                "version": {"type": "string", "description": "仅填写用户明确指定的版本偏好，未指定时省略"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "deliver_music",
        "description": "仅在 find_music 返回 status=candidates 后使用，传入其返回的 search_id 和 position 发送语音并结束流程。不要用于下载，不要编造序号或 search_id。",
        "parameters": {
            "type": "object",
            "properties": {
                "search_id": {"type": "string", "description": "find_music 返回的 search_id"},
                "position": {"type": "integer", "description": "find_music 返回的 1-based 候选序号"},
                "note": {"type": "string", "description": "可选简短预告，不写检索或发送过程"},
            },
            "required": ["search_id", "position"],
        },
    },
    {
        "name": "search_music",
        "description": "Bilibili 搜歌与下载工具。用于用户明确搜索、找歌、下载歌曲，或原文包含 AV/BV 号与 Bilibili 视频链接时。展示候选列表并等待用户回复序号听歌或“序号 下载”收文件；这是终止型工具，调用后不要输出额外文字。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "具体歌曲名或视频关键词"},
                "artist": {"type": "string", "description": "歌手或演者，无明确线索时省略"},
                "version": {"type": "string", "description": "仅填写用户明确指定的版本偏好，未指定时省略"},
            },
            "required": ["title"],
        },
    },
]

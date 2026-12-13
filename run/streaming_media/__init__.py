plugin_description = "媒体服务"

dynamic_imports = {
    "run.streaming_media.youtube": ["download_video"],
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
]

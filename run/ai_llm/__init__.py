plugin_description = "AI LLM 旧版ai对话"

# 联网搜索与网页读取已统一整合至 run.resource_collector.engine_search.web_search
# （当 google_search / url_context 开启时会自动内部路由至 run.ai_llm.service.official_search_tool）
dynamic_imports = {}
function_declarations = []

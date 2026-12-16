SEARCH_PARAMETERS = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 500, "description": "搜索关键词，尽量包含实体和日期"},
        "source": {"type": "string", "enum": ["auto", "generic", "football", "x", "grok"], "description": "auto 自动选源；generic 直接搜索网页；football 优先尝试足球专用来源；x 搜索原帖；grok 只使用实时桥接"},
        "domain": {"type": "string", "maxLength": 253, "description": "可选公网域名，如 arsenal.com；仅返回该域名及子域名的结果"},
        "freshness": {"type": "string", "enum": ["day", "week", "month", "year", "recent", "all"]},
        "max_results": {"type": "integer", "minimum": 1, "maximum": 8},
    },
    "required": ["query"],
}

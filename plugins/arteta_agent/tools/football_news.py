import asyncio

from ..context import ToolContext
from ..registry import ToolSpec, ensure_tool
from ..result import TOOL_STATUS_DISABLED, TOOL_STATUS_UNAVAILABLE
from ..tool_policy import search_block_status


def _get_arteta_tools():
    from plugins import arteta_tools

    return arteta_tools


async def search_football_news(ctx: ToolContext, query: str, category: str = "", days: int = 14) -> str:
    status = await search_block_status(ctx, "query_current_football_knowledge")
    if status == TOOL_STATUS_DISABLED:
        return "[ToolDisabled] 本地足球情报查询已被本群行为策略禁用。"
    if status == TOOL_STATUS_UNAVAILABLE:
        return "行为策略暂时不可用，未执行本地足球情报查询。"
    return await _get_arteta_tools()._search_football_news(query, category=category or None, days=days)


async def query_current_football_knowledge(
    ctx: ToolContext,
    query: str,
    event_types=None,
    teams=None,
    players=None,
    competitions=None,
    max_age_seconds: int = 0,
    min_source_level: str = "",
    max_results: int = 6,
) -> str:
    from plugins.arteta_football_news import DB_PATH
    from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore
    from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
    from plugins.arteta_football_intelligence.query import query_current_football_knowledge as query_service
    from plugins.arteta_football_intelligence.query import result_to_json

    request = FootballKnowledgeQuery(
        query=str(query or ""),
        event_types=list(event_types or []),
        teams=list(teams or []),
        players=list(players or []),
        competitions=list(competitions or []),
        max_age_seconds=int(max_age_seconds or 0),
        min_source_level=str(min_source_level or ""),
        max_results=max(1, min(int(max_results or 6), 10)),
    )

    def read_knowledge():
        store = FootballNewsSQLiteStore(DB_PATH)
        store.initialize()
        return result_to_json(query_service(store, request))

    return await asyncio.get_running_loop().run_in_executor(None, read_knowledge)


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="query_current_football_knowledge",
        description="先查询本地当前足球情报库，返回 fresh/stale/miss/conflict/unavailable 结构化状态；仅 fresh 可直接作为当前事实依据。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "当前足球事实问题", "maxLength": 300},
                "event_types": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "match_result",
                            "fixture",
                            "lineup",
                            "match_event",
                            "transfer",
                            "contract",
                            "injury",
                            "suspension",
                            "training",
                            "press_conference",
                            "manager_change",
                            "player_form",
                            "club_announcement",
                            "disciplinary",
                            "rumor",
                            "other",
                        ],
                    },
                    "maxItems": 5,
                    "description": "事件类型过滤",
                },
                "teams": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 80},
                    "maxItems": 6,
                },
                "players": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 80},
                    "maxItems": 6,
                },
                "competitions": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 80},
                    "maxItems": 4,
                },
                "max_age_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 604800,
                    "default": 0,
                },
                "min_source_level": {
                    "type": "string",
                    "enum": ["", "official", "authoritative_media", "trusted_reporter", "aggregator", "unknown"],
                    "default": "",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 6,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        handler=query_current_football_knowledge,
        category="football_news",
        parallel_safe=True,
        idempotent=True,
    ))

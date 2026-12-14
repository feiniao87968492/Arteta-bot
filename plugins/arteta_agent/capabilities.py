from dataclasses import dataclass
import re
from typing import FrozenSet


@dataclass(frozen=True)
class AgentCapabilities:
    tools: FrozenSet[str]
    live_qq: bool = False
    readonly: bool = False

    def __post_init__(self):
        object.__setattr__(self, "tools", frozenset(self.tools))


SIMULATION_TOOLS = frozenset({
    "get_arsenal_result", "get_pl_table", "get_arsenal_injuries",
    "search_news", "get_football_knowledge", "search_football_news",
    "query_current_football_knowledge", "web_search", "grok_search",
    "web_fetch", "fetch_x_post", "verify_recent_claim",
    "read_document", "analyze_links", "query_group_memory",
    "analyze_image", "generate_image", "solve_science_question",
    "render_markdown_to_image", "render_text_to_tactical_board",
    "show_behavior_policy", "update_behavior_policy", "show_agent_trace",
    "remember_user_preference",
})


def tool_allowed(ctx, spec) -> bool:
    capabilities = getattr(ctx, "capabilities", None)
    if capabilities is None:
        return True
    if not simulation_scope_allowed(ctx):
        return False
    if spec.name not in capabilities.tools:
        return False
    if spec.permission not in ("safe_read", "safe_write"):
        return False
    if capabilities.readonly and spec.name in {"read_document", "analyze_links"}:
        return False
    if capabilities.readonly and spec.permission != "safe_read":
        return spec.name == "solve_science_question"
    return True


def live_qq_allowed(ctx) -> bool:
    capabilities = getattr(ctx, "capabilities", None)
    return capabilities is None or capabilities.live_qq


def simulation_write_allowed(ctx, tool_name: str) -> bool:
    capabilities = getattr(ctx, "capabilities", None)
    if capabilities is None:
        return True
    return bool(
        not capabilities.readonly and tool_name in capabilities.tools
        and simulation_scope_allowed(ctx)
    )


def simulation_scope_allowed(ctx) -> bool:
    return getattr(ctx, "capabilities", None) is None or bool(
        re.fullmatch(r"dashboard:[0-9a-f]{64}", str(ctx.group_id))
    )

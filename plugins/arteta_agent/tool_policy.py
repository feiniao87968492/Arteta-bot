import asyncio
import re
import sqlite3
from typing import Dict, Set

from . import behavior_policy
from .behavior_policy import CHINESE_NUMBERS, MAX_POLICY_METADATA_CHARS, _parse_turns
from .result import TOOL_STATUS_DISABLED, TOOL_STATUS_UNAVAILABLE


TOOL_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)")
RETIRED_SCIENCE_TOOLS = {"solve_algorithm_problem", "solve_math_question", "solve_code_question"}


class PolicyToolBlocked(PermissionError):
    pass


def require_policy_writer_enabled(connection, group_id):
    rows = connection.execute(
        "SELECT policy_key,value_json,mode,reason,source,remaining_turns FROM behavior_policies "
        "WHERE group_id=? AND policy_key IN (?,?) AND (remaining_turns IS NULL OR remaining_turns>0)",
        (str(group_id or "global"), "tool.update_behavior_policy.disabled", "tool.update_ui_preference.disabled"),
    )
    for row in rows:
        if behavior_policy._policy_item_from_sqlite_row(row).get("value") is True:
            raise PolicyToolBlocked("[ToolDisabled] tool update_behavior_policy is temporarily disabled for this group.")


def parse_tool_block_instruction(text: str) -> Dict[str, object]:
    # Turn natural-language test commands into an enforceable policy. This is
    # intentionally outside prompts so the model cannot "agree" and bypass it.
    value = str(text or "").strip()
    if not value:
        return {}
    if not any(marker in value for marker in ("禁止调用", "禁用", "不要调用", "别调用")):
        return {}
    if "tool" not in value.lower() and "工具" not in value:
        return {}
    names = [name for name in TOOL_NAME_RE.findall(value) if "_" in name]
    if not names:
        return {}
    return {
        "tool_name": names[-1],
        "turns": _parse_turns(value),
        "reason": value[:MAX_POLICY_METADATA_CHARS],
    }


def set_group_tool_block(group_id: str, tool_name: str, turns: int = 10, reason: str = "") -> dict:
    item = behavior_policy.set_tool_disabled(group_id, tool_name, turns=turns, reason=reason)
    return {
        "remaining_turns": int(item.get("ttl_turns") or 0),
        "reason": str(item.get("reason") or ""),
    }


def get_group_tool_blocks(group_id: str) -> Dict[str, dict]:
    blocks = {}
    for name in behavior_policy.get_disabled_tools(group_id):
        item = behavior_policy.get_group_policy(group_id, "tool.{0}.disabled".format(name))
        blocks[name] = {
            "remaining_turns": int(item.get("ttl_turns") or 0),
            "reason": str(item.get("reason") or ""),
        }
    return blocks


def expand_disabled_tools(tool_names) -> Set[str]:
    disabled = set(tool_names or set())
    if disabled & RETIRED_SCIENCE_TOOLS:
        disabled.add("solve_science_question")
    if disabled & {"grok_search", "search_news", "search_football_news"}:
        disabled.add("web_search")
    if "web_search" in disabled:
        disabled.add("verify_recent_claim")
    if "search_football_news" in disabled:
        disabled.add("query_current_football_knowledge")
    if "update_ui_preference" in disabled:
        disabled.add("update_behavior_policy")
    return disabled


def get_disabled_tools(group_id: str) -> Set[str]:
    return expand_disabled_tools(behavior_policy.get_disabled_tools(group_id))


async def search_block_status(ctx, tool_name: str):
    if not ctx.group_id and (ctx.extra or {}).get("public_information_only"):
        return None
    try:
        disabled = await asyncio.get_running_loop().run_in_executor(None, get_disabled_tools, ctx.group_id)
    except (sqlite3.Error, OSError, ValueError):
        return TOOL_STATUS_UNAVAILABLE
    return TOOL_STATUS_DISABLED if tool_name in disabled else None


def consume_group_policy_turn(group_id: str) -> None:
    # Count down once per handled agent request. Expired tool blocks are removed
    # automatically so temporary test constraints do not become permanent.
    behavior_policy.consume_group_policy_turn(group_id)

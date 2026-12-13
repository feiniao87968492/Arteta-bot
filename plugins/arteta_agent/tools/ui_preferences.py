import json

from ..context import ToolContext
from ..permissions import policy_tool_recovery_allowed
from ..tool_policy import get_disabled_tools
from ..ui_preferences import get_group_preference
from ..behavior_policy import _policy_item_from_sqlite_row
from .behavior_policy import _require_policy_context, update_behavior_policy


def update_ui_preference(ctx: ToolContext, target: str, color: str = "", bold=None, font_size: str = "", font_scale=None) -> str:
    _require_policy_context(ctx)
    if "update_behavior_policy" in get_disabled_tools(ctx.group_id) and not policy_tool_recovery_allowed(ctx, "update_behavior_policy"):
        raise PermissionError("[ToolDisabled] tool update_behavior_policy is temporarily disabled for this group.")
    patch = {}
    if color:
        patch["color"] = color
    if bold is not None:
        patch["bold"] = bold
    if font_size:
        patch["font_size"] = font_size
    if font_scale is not None:
        patch["font_scale"] = font_scale
    write_guard = None
    if not policy_tool_recovery_allowed(ctx, "update_behavior_policy"):
        def write_guard(connection):
            rows = connection.execute(
                "SELECT policy_key,value_json,mode,reason,source,remaining_turns FROM behavior_policies "
                "WHERE group_id=? AND policy_key IN (?,?) AND (remaining_turns IS NULL OR remaining_turns>0)",
                (str(ctx.group_id or "global"), "tool.update_behavior_policy.disabled", "tool.update_ui_preference.disabled"),
            ).fetchall()
            for row in rows:
                item = _policy_item_from_sqlite_row(row)
                if item.get("value") is True:
                    raise PermissionError("[ToolDisabled] tool update_behavior_policy is temporarily disabled for this group.")

    saved = update_behavior_policy(
        ctx, key="render." + str(target), value_json=json.dumps(patch), _write_guard=write_guard,
        _return_item=True,
    )
    pref = saved.get("value", {}) if isinstance(saved, dict) else {}
    return "已更新本群 UI 偏好：{0} {1}".format(target, " ".join(
        "{0}={1}".format(key, pref[key]) for key in sorted(pref)
    ))


def register_tools() -> None:
    return None

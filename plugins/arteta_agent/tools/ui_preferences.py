import json

from ..context import ToolContext
from ..capabilities import simulation_write_allowed
from ..permissions import policy_tool_recovery_allowed
from ..tool_policy import get_disabled_tools
from ..ui_preferences import get_group_preference
from .behavior_policy import _require_policy_context, update_behavior_policy


def update_ui_preference(ctx: ToolContext, target: str, color: str = "", bold=None, font_size: str = "", font_scale=None) -> str:
    if not simulation_write_allowed(ctx, "update_ui_preference"):
        return "[PermissionDenied] Legacy UI writes are unavailable in simulation."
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
    saved = update_behavior_policy(
        ctx, key="render." + str(target), value_json=json.dumps(patch), _return_item=True,
    )
    pref = saved.get("value", {}) if isinstance(saved, dict) else {}
    return "已更新本群 UI 偏好：{0} {1}".format(target, " ".join(
        "{0}={1}".format(key, pref[key]) for key in sorted(pref)
    ))


def register_tools() -> None:
    return None

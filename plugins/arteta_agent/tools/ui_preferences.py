import json

from ..context import ToolContext
from ..ui_preferences import get_group_preference
from .behavior_policy import update_behavior_policy


def update_ui_preference(ctx: ToolContext, target: str, color: str = "", bold=None, font_size: str = "", font_scale=None) -> str:
    patch = {}
    if color:
        patch["color"] = color
    if bold is not None:
        patch["bold"] = bold
    if font_size:
        patch["font_size"] = font_size
    if font_scale is not None:
        patch["font_scale"] = font_scale
    update_behavior_policy(ctx, key="render." + str(target), value_json=json.dumps(patch))
    pref = get_group_preference(ctx.group_id, target)
    return "已更新本群 UI 偏好：{0} {1}".format(target, " ".join(
        "{0}={1}".format(key, pref[key]) for key in sorted(pref)
    ))


def register_tools() -> None:
    return None

from typing import Tuple

from .context import ToolContext
from .registry import ToolSpec


def group_scope_allowed(ctx: ToolContext, args: dict) -> bool:
    target_group = str(args.get("group_id") or ctx.group_id)
    return bool(ctx.is_admin) or target_group == str(ctx.group_id)


def check_permission(spec: ToolSpec, ctx: ToolContext, args: dict) -> Tuple[bool, str]:
    # Permission levels are intentionally coarse: read/generate tools can run,
    # state-changing tools need confirmation, and admin tools require admin +
    # second confirmation.
    if spec.permission == "safe_read":
        return True, ""
    if spec.permission == "safe_write":
        if spec.name == "remember_user_preference":
            from .routing.contextual_tools import detect_memory_preference_args

            request = str(ctx.raw_message or "").strip()
            requested = detect_memory_preference_args([{"role": "user", "content": request}])
            if not requested or requested["memory"] != str(args.get("memory") or "").strip():
                return False, "只能保存用户在当前消息中明确要求记住的内容。"
        return True, ""
    if spec.permission == "confirm_write":
        return False, "工具 {0} 会改变状态，需要用户确认。".format(spec.name)
    if spec.permission == "admin_action":
        if not ctx.is_admin:
            return False, "工具 {0} 需要管理员权限。".format(spec.name)
        return False, "管理员工具 {0} 需要二次确认。".format(spec.name)
    return False, "未知权限等级。"

from typing import Tuple

from .context import ToolContext
from .registry import ToolSpec


def group_scope_allowed(ctx: ToolContext, args: dict) -> bool:
    target_group = str(args.get("group_id") or ctx.group_id)
    return bool(ctx.is_admin) or target_group == str(ctx.group_id)


def policy_admin_allowed(ctx: ToolContext) -> bool:
    if ctx.is_admin:
        return True
    event = ctx.event
    if event is None or str(getattr(event, "user_id", "")) != str(ctx.user_id):
        return False
    if ctx.is_group and str(getattr(event, "group_id", "")) != str(ctx.group_id):
        return False
    try:
        from nonebot import get_driver

        if str(ctx.user_id) in {str(user_id) for user_id in get_driver().config.superusers}:
            return True
    except (ImportError, AttributeError, ValueError):
        pass
    sender = getattr(event, "sender", None)
    return bool(ctx.is_group and str(getattr(sender, "user_id", "")) == str(ctx.user_id)
                and str(getattr(sender, "role", "")).lower() in ("admin", "owner"))


def policy_tool_recovery_allowed(ctx: ToolContext, tool_name: str) -> bool:
    return tool_name in {"show_behavior_policy", "update_behavior_policy"} and policy_admin_allowed(ctx)


def check_permission(spec: ToolSpec, ctx: ToolContext, args: dict) -> Tuple[bool, str]:
    # Permission levels are intentionally coarse: read/generate tools can run,
    # state-changing tools need confirmation, and admin tools require admin +
    # second confirmation.
    if spec.permission == "safe_read":
        return True, ""
    if spec.permission == "safe_write":
        if spec.name == "update_behavior_policy":
            from .behavior_policy import parse_policy_value, policy_update_requires_admin

            try:
                value = parse_policy_value(args.get("value", ""), args.get("value_json", ""), key=args.get("key", ""))
                requires_admin = policy_update_requires_admin(ctx.group_id, args.get("key"), args.get("mode"), args.get("ttl_turns"), value=value)
            except (ValueError, TypeError):
                return False, "行为策略值或有效轮数无效。"
            if requires_admin and not policy_admin_allowed(ctx):
                return False, "运营开关、hard 行为策略和永久禁用工具需要管理员权限。"
        return True, ""
    if spec.permission == "confirm_write":
        return False, "工具 {0} 会改变状态，需要用户确认。".format(spec.name)
    if spec.permission == "admin_action":
        if not ctx.is_admin:
            return False, "工具 {0} 需要管理员权限。".format(spec.name)
        return False, "管理员工具 {0} 需要二次确认。".format(spec.name)
    return False, "未知权限等级。"

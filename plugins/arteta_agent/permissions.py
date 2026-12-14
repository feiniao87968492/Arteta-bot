from typing import Tuple

from .context import ToolContext
from .registry import ToolSpec


def group_scope_allowed(ctx: ToolContext, args: dict) -> bool:
    target_group = str(args.get("group_id") or ctx.group_id)
    return bool(ctx.is_admin) or target_group == str(ctx.group_id)


def management_authorization(spec: ToolSpec, ctx: ToolContext, args: dict) -> Tuple[bool, str]:
    if spec.name == "clear_group_memory" and not ctx.is_admin:
        return False, "只有管理员才能清除本群长期记忆。"
    if spec.name == "update_user_profile_by_llm" and str(args.get("group_id") or ctx.group_id) != str(ctx.group_id):
        return False, "档案刷新仅限当前群，管理员也不能跨群刷新。"
    if spec.name == "update_user_profile_by_llm" and not ctx.is_admin and (
        (str(args.get("user_id") or "").strip() or str(ctx.user_id)) != str(ctx.user_id)
    ):
        return False, "只有管理员才能更新本群其他成员的档案。"
    return True, ""


def check_permission(spec: ToolSpec, ctx: ToolContext, args: dict) -> Tuple[bool, str]:
    allowed, reason = management_authorization(spec, ctx, args)
    if not allowed:
        return allowed, reason
    if spec.permission == "safe_read":
        return True, ""
    if spec.permission == "safe_write":
        return True, ""
    if spec.permission == "confirm_write":
        return False, "工具 {0} 会改变状态，需要用户确认。".format(spec.name)
    if spec.permission == "admin_action":
        if not ctx.is_admin:
            return False, "工具 {0} 需要管理员权限。".format(spec.name)
        return False, "管理员工具 {0} 需要二次确认。".format(spec.name)
    return False, "未知权限等级。"

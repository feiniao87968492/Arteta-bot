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


def policy_admin_allowed(ctx: ToolContext) -> bool:
    if (ctx.extra or {}).get("dashboard_simulation"):
        return False
    event = ctx.event
    if event is None:
        return bool(ctx.is_admin)
    if not str(ctx.user_id or "") or str(getattr(event, "user_id", "")) != str(ctx.user_id):
        return False
    event_group = str(getattr(event, "group_id", "") or "")
    if ctx.is_group and (not event_group or event_group != str(ctx.group_id)):
        return False
    if not ctx.is_group and (event_group or str(ctx.group_id or "") not in {"", "private"}):
        return False
    sender = getattr(event, "sender", None)
    sender_id = getattr(sender, "user_id", None)
    if sender_id is not None and str(sender_id) != str(ctx.user_id):
        return False
    if ctx.is_admin:
        return True
    try:
        from nonebot import get_driver

        if str(ctx.user_id) in {str(user_id) for user_id in get_driver().config.superusers}:
            return True
    except (ImportError, AttributeError, ValueError):
        pass
    return bool(ctx.is_group and str(getattr(sender, "user_id", "")) == str(ctx.user_id)
                and str(getattr(sender, "role", "")).lower() in ("admin", "owner"))


def policy_tool_recovery_allowed(ctx: ToolContext, tool_name: str) -> bool:
    return tool_name in {"show_behavior_policy", "update_behavior_policy"} and policy_admin_allowed(ctx)


def policy_tool_context_denied(ctx: ToolContext, tool_name: str) -> bool:
    extra = ctx.extra or {}
    return tool_name in {"show_behavior_policy", "update_behavior_policy"} and (
        extra.get("public_information_only") or extra.get("dashboard_simulation")
    )


def check_permission(spec: ToolSpec, ctx: ToolContext, args: dict) -> Tuple[bool, str]:
    allowed, reason = management_authorization(spec, ctx, args)
    if not allowed:
        return allowed, reason
    # Permission levels are intentionally coarse: read/generate tools can run,
    # state-changing tools need confirmation, and admin tools require admin +
    # second confirmation.
    if policy_tool_context_denied(ctx, spec.name):
        return False, "当前上下文不能访问群行为策略。"
    if spec.permission == "safe_read":
        return True, ""
    if spec.permission == "safe_write":
        if spec.name == "remember_user_preference":
            from .routing.contextual_tools import detect_memory_preference_args

            request = str(ctx.raw_message or "").strip()
            requested = detect_memory_preference_args([{"role": "user", "content": request}])
            if not requested:
                return False, "只能保存用户在当前消息中明确要求记住的内容。"
        if spec.name == "update_behavior_policy":
            from .behavior_policy import parse_policy_value, policy_update_requires_admin, validate_policy_renewal

            try:
                key = args.get("key", "")
                value = parse_policy_value(args.get("value", ""), args.get("value_json", ""), key=key)
                if key == "render.phrase_style":
                    from .ui_preferences import detect_phrase_style_preference

                    requested_style = detect_phrase_style_preference(ctx.raw_message)
                    if not requested_style or value != requested_style:
                        return False, "短语样式必须与当前消息明确请求的样式一致。"
                validate_policy_renewal(args.get("renew", False), args.get("ttl_turns"))
                requires_admin = policy_update_requires_admin(ctx.group_id, key, args.get("mode"), args.get("ttl_turns"), value=value)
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

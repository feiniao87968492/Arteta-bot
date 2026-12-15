import json
import logging
import os

from .context import ToolContext


logger = logging.getLogger(__name__)


def can_manage_group(event, user_id, admin_qq):
    if not hasattr(event, "group_id"):
        return False, "该命令仅限群聊使用。"
    actual_user = str(event.get_user_id()) if hasattr(event, "get_user_id") else str(getattr(event, "user_id", user_id))
    if actual_user != str(user_id) or actual_user != str(admin_qq):
        return False, "只有管理员才能清除本群长期记忆。"
    return True, ""


def command_context(bot, event, admin_qq):
    user_id = str(event.get_user_id())
    db_path = os.environ.get("ARTETA_DB_PATH")
    request_id = str(getattr(event, "message_id", "") or "").strip()
    return ToolContext(bot=bot, event=event, user_id=user_id,
                       group_id=str(getattr(event, "group_id", "")),
                       is_group=hasattr(event, "group_id"), is_admin=user_id == str(admin_qq),
                       request_id=request_id,
                       extra={"pending_action_db_path": db_path, "audit_db_path": db_path} if db_path else {})


def record_command_denial(ctx, tool_name):
    from .audit import record_tool_audit

    try:
        record_tool_audit(ctx, tool_name, "permission_required", '{"event":"command_permission_denied"}')
    except Exception:
        logger.exception("Command denial audit failed for %s (actor %s, group %s)", tool_name, ctx.user_id, ctx.group_id)


async def request_management_action(ctx, tool_name, arguments):
    from .executor import execute_tool_call_result
    from .tools import admin, memory_actions, profile_actions

    admin.register_tools()
    memory_actions.register_tools()
    profile_actions.register_tools()
    return await execute_tool_call_result({"function": {
        "name": tool_name, "arguments": json.dumps(arguments, ensure_ascii=False),
    }}, ctx)


def format_management_result(result):
    text = result.content
    if result.pending_action_id:
        text += "\n尚未执行。请由同一人在本群发送 /确认 {0}，有效期5分钟。".format(result.pending_action_id)
    return text


async def confirm_management_action(ctx, action_id):
    from .runtime.confirmation import PENDING_ACTION_ID_RE, execute_explicit_pending_action_confirmation
    from .tools import register_phase4_tools, register_phase5_tools

    if not PENDING_ACTION_ID_RE.fullmatch(str(action_id)):
        return "请提供有效的 PendingAction ID：/确认 <ID>。"
    register_phase4_tools()
    register_phase5_tools()
    return await execute_explicit_pending_action_confirmation(str(action_id), ctx, None)

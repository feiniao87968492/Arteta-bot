import json
import os
from contextlib import contextmanager
from contextvars import ContextVar

from .audit import record_tool_audit


_execution = ContextVar("arteta_confirmed_management", default=None)


@contextmanager
def confirmed_management_execution(ctx, tool_name, arguments, action_id):
    receipt = {"ctx": ctx, "tool_name": str(tool_name), "arguments": dict(arguments),
               "action_id": str(action_id), "active": True}
    token = _execution.set(receipt)
    try:
        yield
    finally:
        receipt["active"] = False
        _execution.reset(token)


def require_confirmation(ctx, tool_name, group_id="", user_id="", admin=False):
    receipt = _execution.get()
    if not receipt or not receipt["active"] or receipt["ctx"] is not ctx or receipt["tool_name"] != tool_name:
        raise PermissionError("management action requires executor-consumed confirmation")
    target_group = str(group_id or ctx.group_id)
    if (admin and not ctx.is_admin) or (target_group != str(ctx.group_id) and not ctx.is_admin):
        raise PermissionError("management action requires administrator permission")
    expected_group = str(receipt["arguments"].get("group_id") or ctx.group_id)
    expected_user = str(receipt["arguments"].get("user_id") or ctx.user_id)
    if target_group != expected_group or (user_id and str(user_id) != expected_user):
        raise PermissionError("management target does not match confirmed action")
    return receipt


def _authorize(ctx, tool_name, group_id="", user_id="", admin=False):
    receipt = require_confirmation(ctx, tool_name, group_id, user_id, admin)
    record_tool_audit(ctx, tool_name, "authorized", json.dumps({
        "event": "management_authorized",
        "confirmed_action_id": receipt["action_id"],
        "target_group_id": str(group_id or ctx.group_id),
        "target_user_id": str(user_id),
    }, sort_keys=True))


def _get_memory_store():
    from plugins.arteta_memory import memory_store

    return memory_store


def _get_sqlite_service():
    from dashboard.api.config import get_settings
    from dashboard.api.services.sqlite_service import SQLiteService

    return SQLiteService(os.environ.get("ARTETA_DB_PATH") or get_settings().db_path)


def _get_profile_runtime():
    from plugins import arteta_chat

    return arteta_chat


def build_clear_memory_message(deleted_count):
    if deleted_count <= 0:
        return "本群当前没有可清除的长期对话记忆。"
    return "已清除本群 %d 条长期对话记忆。" % deleted_count


def clear_group_memory(ctx, group_id=""):
    target_group = str(group_id or ctx.group_id)
    _authorize(ctx, "clear_group_memory", target_group, admin=True)
    deleted_count = _get_memory_store().clear_group_memories(target_group, strict=True)
    record_tool_audit(ctx, "clear_group_memory", "ok",
                      "cleared group {0}: {1} memories".format(target_group, deleted_count))
    return build_clear_memory_message(deleted_count)


def _update_favor(group_id, user_id, favor=None, delta=None, nickname=""):
    return _get_sqlite_service().update_user_favor(
        group_id, user_id, favor=favor, delta=delta, nickname=str(nickname).strip() or None,
    )


def update_favor(ctx, user_id, favor=None, delta=None, group_id="", nickname=""):
    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id).strip()
    if not target_user:
        return "user_id 不能为空。"
    if (favor is None) == (delta is None):
        return "必须且只能提供 favor 或 delta 其中一个。"
    if delta is not None and int(delta) == 0:
        return "delta 不能为 0。"
    _authorize(ctx, "update_favor", target_group, target_user, admin=True)
    result = _update_favor(target_group, target_user, favor, delta, nickname)
    favor_value = int(result.get("favorability", 0) or 0)
    level = str(result.get("level", ""))
    record_tool_audit(ctx, "favor.set" if favor is not None else "favor.delta", "ok",
                      "{0} {1} favor={2} level={3}".format(target_group, target_user, favor_value, level))
    return "已更新 {0} 在群 {1} 的好感度：{2}，当前定位：{3}。".format(target_user, target_group, favor_value, level)


def _partial_mute_result(ctx, error_code, message):
    from .result import ToolResult

    try:
        record_tool_audit(ctx, "mute_member", "error", error_code)
    except Exception:
        pass
    return ToolResult(name="mute_member", permission="admin_action", status="error",
                      content=message, error_code=error_code)


async def mute_member(ctx, user_id, duration=600, group_id="", deduct_favor=False):
    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id).strip()
    _authorize(ctx, "mute_member", target_group, target_user, admin=True)
    if ctx.bot is None:
        raise RuntimeError("no bot available for mute")
    if not target_user.isascii() or not target_user.isdigit() or int(target_user) <= 0:
        raise ValueError("target must be an individual QQ id")
    safe_duration = max(1, min(int(duration or 600), 30 * 86400))
    if hasattr(ctx.bot, "set_group_ban"):
        await ctx.bot.set_group_ban(group_id=target_group, user_id=int(target_user), duration=safe_duration)
    else:
        await ctx.bot.call_api("set_group_ban", group_id=int(target_group), user_id=int(target_user), duration=safe_duration)
    try:
        record_tool_audit(ctx, "mute_member", "ok",
                          "muted user {0} in group {1} for {2}s".format(target_user, target_group, safe_duration))
    except Exception:
        return _partial_mute_result(ctx, "audit_failed_after_mute",
                                    "禁言已执行，但审计结果写入失败；未继续执行扣分。本次确认不能重复执行。")
    if deduct_favor:
        try:
            result = _update_favor(target_group, target_user, delta=-10)
        except Exception:
            return _partial_mute_result(ctx, "favor_update_failed_after_mute",
                                        "禁言已执行，但扣除10点信任度失败。请管理员检查数据；本次确认不能重复执行。")
        try:
            record_tool_audit(ctx, "favor.delta", "ok", "discipline favor={0}".format(result.get("favorability")))
        except Exception:
            return _partial_mute_result(ctx, "audit_failed_after_discipline",
                                        "禁言和扣除10点信任度已执行，但审计结果写入失败。本次确认不能重复执行。")
        return "执行纪律：已将该球员下放预备队反省{0}分钟，并扣除10点信任度！".format(safe_duration // 60)
    return "已禁言 {0} {1} 秒。".format(target_user, safe_duration)


async def update_user_profile(ctx, user_id="", group_id="", nickname=""):
    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id or ctx.user_id)
    if target_group != str(ctx.group_id):
        raise PermissionError("profile refresh is restricted to the current group for all callers")
    if target_user != str(ctx.user_id) and not ctx.is_admin:
        raise PermissionError("only administrators may update another user's profile")
    _authorize(ctx, "update_user_profile_by_llm", target_group, target_user)
    arteta_chat = _get_profile_runtime()

    target_nick = str(nickname or ctx.nickname or target_user)
    level = str((ctx.extra or {}).get("level", ""))
    favorability = int((ctx.extra or {}).get("favorability", 0))
    if target_user != str(ctx.user_id):
        profile = await arteta_chat.get_user_profile(target_user, target_group)
        target_nick = str(nickname or profile.get("current_nickname") or target_user)
        level = str(profile.get("level", ""))
        favorability = int(profile.get("favorability", 0))
    updated = await arteta_chat.update_user_profile(target_user, target_group, target_nick, level, favorability)
    if updated is not True:
        raise RuntimeError("profile updater did not complete a persisted update")
    record_tool_audit(ctx, "update_user_profile_by_llm", "ok",
                      "updated profile {0} in group {1}".format(target_user, target_group))
    return "已触发 {0} 在群 {1} 的档案更新。".format(target_user, target_group)

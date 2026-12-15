import asyncio
import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context

from .audit import record_tool_audit
from .result import ToolResult


_execution = ContextVar("arteta_confirmed_management", default=None)
logger = logging.getLogger(__name__)
QQ_MUTE_TIMEOUT = 18.0
CLEAR_MEMORY_TIMEOUT = 28.0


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


def _target_id(value, default):
    return str(value or "").strip() or str(default)


def require_confirmation(ctx, tool_name, group_id="", user_id="", admin=False):
    receipt = _execution.get()
    if not receipt or not receipt["active"] or receipt["ctx"] is not ctx or receipt["tool_name"] != tool_name:
        raise PermissionError("management action requires executor-consumed confirmation")
    target_group = str(group_id or ctx.group_id)
    if (admin and not ctx.is_admin) or (target_group != str(ctx.group_id) and not ctx.is_admin):
        raise PermissionError("management action requires administrator permission")
    expected_group = str(receipt["arguments"].get("group_id") or ctx.group_id)
    expected_user = _target_id(receipt["arguments"].get("user_id"), ctx.user_id)
    if target_group != expected_group or (user_id and _target_id(user_id, ctx.user_id) != expected_user):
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


def build_clear_memory_message(deleted_count, group_id=""):
    target_group = str(group_id or "本群")
    if deleted_count is None:
        return "已清除 {0} 的长期对话记忆。".format(target_group)
    if deleted_count <= 0:
        return "{0} 当前没有可清除的长期对话记忆。".format(target_group)
    return "已清除 {0} %d 条长期对话记忆。".format(target_group) % deleted_count


def _report_completed(ctx, tool_name, detail, message):
    try:
        record_tool_audit(ctx, tool_name, "ok", detail)
    except Exception:
        logger.exception("Management outcome audit failed for %s", tool_name)
        return message + "审计结果写入失败，本次确认已使用。"
    return message


def clear_group_memory(ctx, group_id="", *, deadline=None):
    _authorize(ctx, "clear_group_memory", group_id, admin=True)
    target_group = str(group_id or ctx.group_id)
    store = _get_memory_store()
    if deadline is not None and time.monotonic() >= deadline:
        raise asyncio.TimeoutError
    require_confirmation(ctx, "clear_group_memory", target_group, admin=True)
    deleted_count = store.clear_group_memories(target_group, strict=True)
    detail = "cleared group {0}: {1} memories".format(
        target_group, deleted_count if deleted_count is not None else "unknown count",
    )
    return _report_completed(
        ctx, "clear_group_memory", detail, build_clear_memory_message(deleted_count, target_group),
    )


async def clear_group_memory_async(ctx, group_id=""):
    deadline = time.monotonic() + CLEAR_MEMORY_TIMEOUT
    run_in_context = copy_context().run
    worker = asyncio.get_running_loop().run_in_executor(
        None, run_in_context, lambda: clear_group_memory(ctx, group_id, deadline=deadline),
    )
    try:
        return await asyncio.wait_for(worker, timeout=max(0.0, deadline - time.monotonic()))
    except asyncio.TimeoutError:
        return _management_error(
            ctx, "clear_group_memory", "clear_outcome_unknown",
            "清除尚未返回结果，可能仍在执行。本次确认已使用，请先核查目标群记忆再决定是否发起新请求。",
        )


def _update_favor(group_id, user_id, favor=None, delta=None, nickname="", *, update_last_seen=True):
    return _get_sqlite_service().update_user_favor(
        group_id, user_id, favor=favor, delta=delta, nickname=str(nickname).strip() or None,
        update_last_seen=update_last_seen, include_detail=False,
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
    return _report_completed(
        ctx, "favor.set" if favor is not None else "favor.delta",
        "{0} {1} favor={2} level={3}".format(target_group, target_user, favor_value, level),
        "已更新 {0} 在群 {1} 的好感度：{2}，当前定位：{3}。".format(target_user, target_group, favor_value, level),
    )


def _management_error(ctx, tool_name, error_code, message):
    try:
        record_tool_audit(ctx, tool_name, "error", error_code)
    except Exception:
        logger.exception("Management failure audit failed for %s", tool_name)
    return ToolResult(name=tool_name, permission="admin_action", status="error",
                      content=message, error_code=error_code)


async def mute_member(ctx, user_id, duration=600, group_id="", deduct_favor=False):
    from nonebot.adapters.onebot.v11.exception import NetworkError

    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id).strip()
    _authorize(ctx, "mute_member", target_group, target_user, admin=True)
    if ctx.bot is None:
        raise RuntimeError("no bot available for mute")
    for target in (target_group, target_user):
        if not target.isascii() or not target.isdigit() or target.startswith("0"):
            raise ValueError("mute requires positive decimal QQ group and user ids")
    if deduct_favor:
        profile = _get_sqlite_service().get_user_detail(target_group, target_user)
        if not profile.get("user"):
            raise LookupError("cannot discipline a user without a player record")
    safe_duration = max(1, min(int(duration or 600), 30 * 86400))
    ban_args = {"group_id": int(target_group), "user_id": int(target_user), "duration": safe_duration}
    if hasattr(ctx.bot, "set_group_ban"):
        ban_request = ctx.bot.set_group_ban(**ban_args)
    else:
        ban_request = ctx.bot.call_api("set_group_ban", **ban_args)
    try:
        await asyncio.wait_for(ban_request, timeout=QQ_MUTE_TIMEOUT)
    except (asyncio.TimeoutError, NetworkError):
        return _management_error(
            ctx, "mute_member", "mute_outcome_unknown",
            "未收到 QQ 的禁言确认，禁言可能已生效，好感度未扣除。本次确认已使用，请先在 QQ 核查禁言状态。",
        )
    except asyncio.CancelledError:
        return _management_error(
            ctx, "mute_member", "mute_outcome_unknown",
            "禁言请求因执行超时而取消，QQ 可能已执行，好感度未扣除。本次确认已使用，请先在 QQ 核查禁言状态。",
        )
    try:
        record_tool_audit(ctx, "mute_member", "ok",
                          "muted user {0} in group {1} for {2}s".format(target_user, target_group, safe_duration))
    except Exception:
        return _management_error(ctx, "mute_member", "audit_failed_after_mute",
                                    "禁言已执行，但审计结果写入失败；未继续执行扣分。本次确认不能重复执行。")
    if deduct_favor:
        try:
            result = _update_favor(target_group, target_user, delta=-10, update_last_seen=False)
        except Exception:
            return _management_error(ctx, "mute_member", "favor_update_failed_after_mute",
                                        "禁言已执行，但扣除10点信任度失败。请管理员检查数据；本次确认不能重复执行。")
        try:
            record_tool_audit(ctx, "favor.delta", "ok", "discipline favor={0}".format(result.get("favorability")))
        except Exception:
            return _management_error(ctx, "mute_member", "audit_failed_after_discipline",
                                        "禁言和扣除10点信任度已执行，但审计结果写入失败。本次确认不能重复执行。")
        return "执行纪律：已将该球员下放预备队反省{0}分钟，并扣除10点信任度！".format(safe_duration // 60)
    return "已禁言 {0} {1} 秒。".format(target_user, safe_duration)


async def update_user_profile(ctx, user_id="", group_id="", nickname=""):
    target_group = str(group_id or ctx.group_id)
    target_user = _target_id(user_id, ctx.user_id)
    if target_group != str(ctx.group_id):
        raise PermissionError("profile refresh is restricted to the current group for all callers")
    if target_user != str(ctx.user_id) and not ctx.is_admin:
        raise PermissionError("only administrators may update another user's profile")
    _authorize(ctx, "update_user_profile_by_llm", target_group, target_user)
    arteta_chat = _get_profile_runtime()

    profile = await arteta_chat.get_user_profile(target_user, target_group)
    own_nick = ctx.nickname if target_user == str(ctx.user_id) else ""
    target_nick = str(profile.get("current_nickname") or nickname or own_nick or target_user)
    level = str(profile.get("level") or "")
    favorability = int(profile.get("favorability") or 0)
    updated = await arteta_chat.update_user_profile(target_user, target_group, target_nick, level, favorability)
    if updated is not True:
        raise RuntimeError("profile updater did not complete a persisted update")
    return _report_completed(
        ctx, "update_user_profile_by_llm", "updated profile {0} in group {1}".format(target_user, target_group),
        "已触发 {0} 在群 {1} 的档案更新。".format(target_user, target_group),
    )

import asyncio
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from dashboard.api.config import ENV_WHITELIST, REPO_ROOT, get_settings
from dashboard.api.services.env_service import EnvService
from dashboard.api.services.verify_service import VerifyService, VerificationLaunchGate
from dashboard.api.services.sqlite_service import SQLiteService

from ..audit import record_tool_audit
from ..context import ToolContext
from ..developer_tools import redact_operational_text, require_developer_tools
from ..developer_logs import read_log_tail, require_local_controlled_path
from ..registry import ToolSpec, ensure_tool


_OPERATIONS = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arteta-developer")
_OPERATION_SLOT = threading.BoundedSemaphore(1)
_OPERATION_STATE = threading.local()


def _run_direct_operation(ctx, operation, *args):
    require_developer_tools(ctx)
    if not _OPERATION_SLOT.acquire(blocking=False):
        raise ValueError("Developer operation busy; inspect the existing operation before explicitly retrying")
    previous_gate = getattr(_OPERATION_STATE, "launch_gate", None)
    launch_gate = VerificationLaunchGate()
    previous_extra = ctx.extra
    ctx.extra = dict(previous_extra or {})
    ctx.extra["_developer_operation_state"] = launch_gate
    _OPERATION_STATE.launch_gate = launch_gate
    try:
        require_developer_tools(ctx)
        return operation(ctx, *args)
    finally:
        _OPERATION_STATE.launch_gate = previous_gate
        ctx.extra = previous_extra
        _OPERATION_SLOT.release()


async def _offload_operation(ctx, operation, *args):
    require_developer_tools(ctx)
    if not _OPERATION_SLOT.acquire(blocking=False):
        raise ValueError("Developer operation busy; inspect the existing operation before explicitly retrying")
    launch_gate = VerificationLaunchGate()
    ctx.extra = dict(ctx.extra or {})
    ctx.extra["_developer_operation_state"] = launch_gate

    def invoke():
        try:
            _OPERATION_STATE.launch_gate = launch_gate
            require_developer_tools(ctx)
            return operation(ctx, *args)
        finally:
            _OPERATION_STATE.launch_gate = None
            _OPERATION_SLOT.release()

    try:
        future = _OPERATIONS.submit(invoke)
    except BaseException:
        _OPERATION_SLOT.release()
        raise
    pending = asyncio.wrap_future(future)
    pending.add_done_callback(lambda completed: completed.exception() if not completed.cancelled() else None)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        launch_gate.cancel()
        raise


def _settings():
    return get_settings()


def _get_verify_service(repo_root: str) -> VerifyService:
    return VerifyService(REPO_ROOT)


async def mute_member(ctx: ToolContext, user_id: str, duration: int = 600, group_id: str = "") -> str:
    if ctx.bot is None:
        return "当前没有可用 bot，无法禁言。"
    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id)
    safe_duration = max(1, min(int(duration or 600), 30 * 86400))
    if hasattr(ctx.bot, "set_group_ban"):
        await ctx.bot.set_group_ban(group_id=target_group, user_id=int(target_user), duration=safe_duration)
    else:
        await ctx.bot.call_api("set_group_ban", group_id=int(target_group), user_id=int(target_user), duration=safe_duration)
    detail = "muted user {0} in group {1} for {2}s".format(target_user, target_group, safe_duration)
    record_tool_audit(ctx, "mute_member", "ok", detail)
    return "已禁言 {0} {1} 秒。".format(target_user, safe_duration)

async def delete_message(ctx: ToolContext, message_id: str) -> str:
    if ctx.bot is None:
        return "No bot is available, cannot delete message."
    target_message = str(message_id)
    await ctx.bot.call_api("delete_msg", message_id=int(target_message))
    record_tool_audit(ctx, "delete_message", "ok", "deleted message {0}".format(target_message))
    return "Deleted message {0}.".format(target_message)


def _read_logs(ctx: ToolContext, name: str, limit: int) -> str:
    require_developer_tools(ctx)
    logs_dir = _settings().logs_dir
    require_local_controlled_path(logs_dir)
    if not os.path.isdir(logs_dir):
        record_tool_audit(ctx, "read_logs", "error", "log storage unavailable")
        return "Log storage unavailable."
    try:
        lines = read_log_tail(logs_dir, name, limit)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError) or not os.path.isdir(logs_dir):
            record_tool_audit(ctx, "read_logs", "error", "log storage unavailable")
            return "Log storage unavailable."
        lines = []
    detail = "read log {0} ({1} lines)".format(name, len(lines))
    record_tool_audit(ctx, "read_logs", "ok", detail)
    if not lines:
        return "日志为空或不存在。"
    return redact_operational_text("\n".join(lines))


async def read_logs(ctx: ToolContext, name: str = "arteta_bot.log", limit: int = 100) -> str:
    require_developer_tools(ctx)
    return await _offload_operation(ctx, _read_logs, name, limit)


def _run_verify_suite(ctx: ToolContext, suite: str = "agent_registry", cases=None, online: bool = False, allow_side_effects: bool = False) -> str:
    require_developer_tools(ctx)
    case_list = cases if isinstance(cases, list) else []
    service = _get_verify_service(REPO_ROOT)
    launch_gate = getattr(_OPERATION_STATE, "launch_gate", None) or VerificationLaunchGate()
    ctx.extra = dict(ctx.extra or {})
    ctx.extra["_developer_operation_state"] = launch_gate

    def before_start():
        require_developer_tools(ctx)

    service.before_start = before_start
    service.launch_gate = launch_gate
    run_id = service.start_run([str(suite or "agent_registry")], case_list, bool(online), bool(allow_side_effects))
    try:
        status = service.get_run(run_id)["status"]
    except (AttributeError, KeyError, OSError, ValueError):
        status = "unknown"
    if status == "failed_to_start":
        message = "验证任务启动失败，保留检查 ID：{0}".format(run_id)
    elif status in {"cancelled", "access_denied"}:
        message = "验证任务未启动（{0}），保留检查 ID：{1}；确认未消耗不会自动恢复。".format(status, run_id)
    elif status == "unknown":
        message = "验证启动结果未知，保留检查 ID：{0}；请检查状态，不要重复启动。".format(run_id)
    else:
        message = "已提交验证任务：{0}。提交不代表任务已完成。".format(run_id)
    detail = "verify run {0} suite={1} status={2}".format(run_id, suite, status)
    try:
        record_tool_audit(ctx, "run_verify_suite", status, detail)
    except Exception as exc:
        logging.getLogger(__name__).warning("%s", type(exc).__name__)
        return message + "\n审计警告：audit_status=failed；审计未保存，请查看此任务，不要重复启动。"
    return message


async def run_verify_suite_async(ctx: ToolContext, suite: str = "agent_registry", cases=None, online: bool = False, allow_side_effects: bool = False) -> str:
    return await _offload_operation(ctx, _run_verify_suite, suite, cases, online, allow_side_effects)


def run_verify_suite(ctx: ToolContext, suite: str = "agent_registry", cases=None, online: bool = False, allow_side_effects: bool = False) -> str:
    return _run_direct_operation(ctx, _run_verify_suite, suite, cases, online, allow_side_effects)


def _check_config(ctx: ToolContext) -> str:
    require_developer_tools(ctx)
    env_file = str(_settings().env_file)
    require_local_controlled_path(env_file)
    items = EnvService(env_file, ENV_WHITELIST, allow_linked=False).list_masked()
    for item in items:
        item["masked"] = redact_operational_text(item["masked"], key=item["name"])
    record_tool_audit(ctx, "check_config", "ok", "checked config {0}".format(env_file))
    return json.dumps(items, ensure_ascii=False, indent=2)


async def check_config_async(ctx: ToolContext) -> str:
    return await _offload_operation(ctx, _check_config)


def check_config(ctx: ToolContext) -> str:
    return _run_direct_operation(ctx, _check_config)


def update_favor(ctx: ToolContext, user_id: str, favor: int = None, delta: int = None, group_id: str = "", nickname: str = "") -> str:
    target_group = str(group_id or ctx.group_id)
    target_user = str(user_id).strip()
    if not target_user:
        return "user_id 不能为空。"
    if (favor is None) == (delta is None):
        return "必须且只能提供 favor 或 delta 其中一个。"
    if delta is not None and int(delta) == 0:
        return "delta 不能为 0。"
    service = SQLiteService(_settings().db_path)
    result = service.update_user_favor(
        target_group,
        target_user,
        favor=int(favor) if favor is not None else None,
        delta=int(delta) if delta is not None else None,
        nickname=str(nickname).strip() or None,
    )
    favor_value = int(result.get("favorability", 0) or 0)
    level = str(result.get("level", ""))
    action = "favor.set" if favor is not None else "favor.delta"
    detail = "{0} {1} favor={2} level={3}".format(
        target_group,
        target_user,
        favor_value,
        level,
    )
    record_tool_audit(ctx, action, "ok", detail)
    return "已更新 {0} 在群 {1} 的好感度：{2}，当前定位：{3}。".format(target_user, target_group, favor_value, level)


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="mute_member",
        description="禁言指定群成员。管理员工具，必须管理员且二次确认后执行，并写入 audit log。",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号"},
                "duration": {"type": "integer", "description": "禁言秒数", "default": 600},
                "group_id": {"type": "string", "description": "目标群号，默认当前群"},
            },
            "required": ["user_id"],
        },
        handler=mute_member,
        permission="admin_action",
        category="admin",
        timeout_seconds=20.0,
    ))
    ensure_tool(ToolSpec(
        name="delete_message",
        description="Delete a QQ message by id. Admin-only and audited.",
        parameters={
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Message id to delete"},
            },
            "required": ["message_id"],
        },
        handler=delete_message,
        permission="admin_action",
        category="admin",
        timeout_seconds=20.0,
    ))
    ensure_tool(ToolSpec(
        name="read_logs",
        description="读取允许范围内的 bot/dashboard 日志尾部。管理员工具。",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "日志文件名"},
                "limit": {"type": "integer", "description": "返回末尾多少行", "default": 100},
            },
            "required": [],
        },
        handler=read_logs,
        permission="admin_action",
        category="admin",
        timeout_seconds=10.0,
    ))
    ensure_tool(ToolSpec(
        name="run_verify_suite",
        description="启动 tools/verify_features.py 验证任务。管理员工具。",
        parameters={
            "type": "object",
            "properties": {
                "suite": {"type": "string", "maxLength": 64, "description": "验证 suite"},
                "cases": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"type": "string", "maxLength": 256},
                    "description": "可选 case 列表",
                },
                "online": {"type": "boolean", "description": "是否允许 online checks", "default": False},
                "allow_side_effects": {"type": "boolean", "description": "是否允许副作用验证", "default": False},
            },
            "required": [],
        },
        handler=run_verify_suite_async,
        permission="admin_action",
        category="admin",
        timeout_seconds=10.0,
    ))
    ensure_tool(ToolSpec(
        name="check_config",
        description="读取白名单配置的脱敏状态。管理员工具。",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=check_config_async,
        permission="admin_action",
        category="admin",
        timeout_seconds=10.0,
    ))
    ensure_tool(ToolSpec(
        name="update_favor",
        description=(
            "修改群成员好感度。管理员工具，必须管理员且二次确认后执行，并写入 audit log。"
            "支持直接设定 favor，或用 delta 做增减。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号"},
                "group_id": {"type": "string", "description": "目标群号，默认当前群"},
                "nickname": {"type": "string", "description": "可选：目标昵称，默认当前昵称"},
                "favor": {"type": "integer", "description": "直接设定好感度"},
                "delta": {"type": "integer", "description": "增减好感度，不能为 0"},
            },
            "required": ["user_id"],
        },
        handler=update_favor,
        permission="admin_action",
        category="admin",
        timeout_seconds=20.0,
    ))

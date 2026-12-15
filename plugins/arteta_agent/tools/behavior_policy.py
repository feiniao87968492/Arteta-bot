import asyncio
import json
from functools import partial
from contextlib import contextmanager
from contextvars import ContextVar

from .. import behavior_policy
from ..policy import store
from ..policy.io import read_policy
from ..policy.write_guard import WriteGuard, guarded_write
from ..context import ToolContext
from ..capabilities import simulation_scope_allowed, simulation_write_allowed
from ..permissions import policy_admin_allowed, policy_tool_context_denied
from ..registry import ToolSpec, ensure_tool
from ..tool_policy import require_policy_writer_enabled


_WRITE_SCOPE = ContextVar("behavior_policy_write_scope", default=None)


@contextmanager
def policy_write_scope(ctx, actions):
    token = _WRITE_SCOPE.set((ctx, actions))
    try:
        yield
    finally:
        _WRITE_SCOPE.reset(token)


def _require_policy_context(ctx):
    if policy_tool_context_denied(ctx, "show_behavior_policy"):
        raise PermissionError("read-only public context cannot access scoped behavior policy tools")


def show_behavior_policy(ctx: ToolContext) -> str:
    if not simulation_scope_allowed(ctx):
        return "[PermissionDenied] Simulation cannot read live group policy."
    _require_policy_context(ctx)
    return behavior_policy.format_group_policies(ctx.group_id)


def update_behavior_policy(
    ctx: ToolContext,
    key: str,
    value: str = "",
    value_json: str = "",
    ttl_turns=None,
    reason: str = "",
    mode=None,
    renew: bool = False,
    _return_item: bool = False,
) -> str:
    if not simulation_write_allowed(ctx, "update_behavior_policy"):
        return "[PermissionDenied] Policy writes are unavailable in this simulation."
    if ctx.capabilities is not None and (
        str(key).startswith(("reports.", "entertainment.", "reply.autonomous_activation.", "reply.profile_refresh."))
        or any(part in str(key).lower() for part in ("developer", "permission", "admin"))
    ):
        return "[PermissionDenied] Protected policy requires a live administrator context."
    _require_policy_context(ctx)
    is_policy_admin = policy_admin_allowed(ctx)
    key = behavior_policy.validate_policy_key(key)
    parsed_value = behavior_policy.parse_policy_value(value=value, value_json=value_json, key=key)
    behavior_policy.validate_policy_renewal(renew, ttl_turns)
    if behavior_policy.policy_update_requires_admin(ctx.group_id, key, mode=mode, ttl_turns=ttl_turns, value=parsed_value) and not is_policy_admin:
        raise PermissionError("operational, hard and permanent tool-disable policies require administrator permission")
    item = behavior_policy.set_group_policy(
        ctx.group_id,
        key,
        parsed_value,
        mode=mode,
        ttl_turns=ttl_turns,
        reason=reason,
        source="agent_tool",
        merge=isinstance(parsed_value, dict) and key in {"render." + target for target in behavior_policy.ALLOWED_TARGETS} | {"render.reply_body.name_highlight"},
        allow_hard_override=is_policy_admin,
        renew=renew,
        write_guard=None if is_policy_admin else partial(require_policy_writer_enabled, group_id=ctx.group_id),
    )
    ttl = " ttl={0}".format(item["ttl_turns"]) if item.get("ttl_turns") else ""
    visible_value = item.get("value")
    if key == "render.phrase_style":
        visible_value = {name: field for name, field in visible_value.items() if name not in {"reason", "source"}}
    response = "已更新本群行为策略：{0}={1}{2}".format(
        item["key"],
        behavior_policy.format_policy_value(visible_value),
        ttl,
    )
    return item if _return_item else response


def _guarded_update(ctx, arguments, guard):
    with guarded_write(guard):
        return update_behavior_policy(ctx, **arguments)


async def _update_with_retry(ctx, arguments, guard):
    guard.check()
    try:
        return await read_policy(partial(_guarded_update, ctx, arguments, guard))
    except (asyncio.TimeoutError, asyncio.CancelledError):
        guard.cancelled.set()
        raise
    except store.sqlite3.OperationalError as error:
        if not store.is_busy_error(error):
            raise
        raise RuntimeError("behavior policy store busy; retry later") from None


async def update_behavior_policy_with_retry(ctx: ToolContext, **arguments) -> str:
    identity = (str(ctx.request_id or ""), json.dumps(arguments, sort_keys=True, ensure_ascii=False))
    scope = _WRITE_SCOPE.get()
    scoped = scope is not None and scope[0] is ctx
    if scoped:
        actions = scope[1]
    else:
        request_id, actions = getattr(ctx, "_unscoped_policy_writes", (None, {}))
        if request_id != identity[0]:
            actions = {}
            ctx._unscoped_policy_writes = (identity[0], actions)
    ctx._policy_write_actions = actions
    if identity not in actions:
        guard = WriteGuard()
        task = asyncio.create_task(_update_with_retry(ctx, arguments, guard))
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        actions[identity] = (guard, task)
    guard, task = actions[identity]
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        guard.cancelled.set()
        raise
    finally:
        if not scoped and task.done() and not guard.cancelled.is_set() and actions.get(identity) == (guard, task):
            actions.pop(identity, None)


async def show_behavior_policy_async(ctx: ToolContext) -> str:
    return await read_policy(partial(show_behavior_policy, ctx))


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="show_behavior_policy",
        description="查看当前群已生效的可持久化行为策略，例如表情、回复风格、trace、渲染样式和临时工具偏好。",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=show_behavior_policy_async,
        permission="safe_read",
        category="behavior_policy",
        timeout_seconds=5.0,
    ))
    ensure_tool(ToolSpec(
        name="update_behavior_policy",
        description=(
            "更新当前群的可持久化行为策略。普通成员可更新软行为偏好；管理员可更新 hard 策略及运营开关，所有更新均受权限校验。"
            "例如 emoji.enabled=false、progress.enabled=true、reply.default_detail_mode=expanded、"
            "tool.send_mood_emoji.disabled=true、render.reply_body={...}、"
            "render.phrase_style={phrase,color,bold,font_scale}。运营开关、hard 模式和永久禁用工具仅管理员可改。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "策略键；UI 使用 render.reply_body、render.agent_trace_title、render.agent_trace_tool_label、render.agent_trace_detail；短语使用 render.phrase_style；运营键需要管理员。",
                },
                "value": {
                    "type": "string",
                    "description": "普通字符串值；布尔值可填 true/false。复杂值请用 value_json",
                },
                "value_json": {
                    "type": "string",
                    "description": "JSON 编码的策略值，例如 false 或 {\"font_scale\":5}",
                },
                "ttl_turns": {
                    "type": "integer",
                    "description": "可选：策略保留的对话轮数，最多 100；普通成员禁用工具必须指定有限轮数，不传的永久禁用仅管理员可设。",
                },
                "renew": {
                    "type": "boolean",
                    "description": "显式续期：true 时必须提供正数 ttl_turns，并开始新的有效期；默认 false 保留同值策略的剩余轮数。不能绕过 hard/运营/工具禁用权限。",
                    "default": False,
                },
                "reason": {
                    "type": "string",
                    "description": "为什么修改该策略，简短填写",
                },
                "mode": {
                    "type": "string",
                    "enum": ["soft", "hard"],
                    "description": "策略模式；普通行为偏好用 soft",
                },
            },
            "required": ["key"],
        },
        handler=update_behavior_policy_with_retry,
        permission="safe_write",
        category="behavior_policy",
        timeout_seconds=5.0,
    ))

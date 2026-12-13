import asyncio
import sqlite3
from functools import partial

from .. import behavior_policy
from ..policy import store
from ..context import ToolContext
from ..permissions import policy_admin_allowed
from ..registry import ToolSpec, ensure_tool


def show_behavior_policy(ctx: ToolContext) -> str:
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
) -> str:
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
        merge=key in {"render." + target for target in behavior_policy.ALLOWED_TARGETS},
        allow_hard_override=is_policy_admin,
        renew=renew,
    )
    ttl = " ttl={0}".format(item["ttl_turns"]) if item.get("ttl_turns") else ""
    return "已更新本群行为策略：{0}={1}{2}".format(
        item["key"],
        behavior_policy.format_policy_value(item.get("value")),
        ttl,
    )


async def update_behavior_policy_with_retry(ctx: ToolContext, **arguments) -> str:
    for attempt in range(3):
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, partial(update_behavior_policy, ctx, **arguments))
        except sqlite3.OperationalError as error:
            if not store.is_busy_error(error):
                raise
            if attempt == 2:
                raise RuntimeError("behavior policy store busy; retry later") from None
            await asyncio.sleep(0.02 * (attempt + 1))


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="show_behavior_policy",
        description="查看当前群已生效的可持久化行为策略，例如表情、回复风格、trace、渲染样式和临时工具偏好。",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=show_behavior_policy,
        permission="safe_read",
        category="behavior_policy",
        timeout_seconds=5.0,
    ))
    ensure_tool(ToolSpec(
        name="update_behavior_policy",
        description=(
            "更新当前群的可持久化行为策略。只用于软行为偏好，不用于绕过权限。"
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

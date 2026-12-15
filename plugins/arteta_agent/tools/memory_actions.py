from ..context import ToolContext
from ..capabilities import simulation_write_allowed
from ..registry import ToolSpec, ensure_tool


def _get_arteta_chat():
    from plugins import arteta_chat

    return arteta_chat


def _get_arteta_memory():
    from plugins import arteta_memory

    return arteta_memory


def clear_group_memory(ctx: ToolContext, group_id: str = "") -> str:
    if ctx.capabilities is not None:
        return "[PermissionDenied] Simulation cannot clear group memory."
    target_group = str(group_id or ctx.group_id)
    return _get_arteta_chat().clear_group_memory_for_group(target_group)


def remember_user_preference(ctx: ToolContext, memory: str) -> str:
    if not simulation_write_allowed(ctx, "remember_user_preference"):
        return "[PermissionDenied] Memory writes are unavailable in this simulation."
    text = str(memory or "").strip()
    if not text:
        return "没有可写入的长期记忆。"
    store = ctx.services.get("memory_store")
    if store is None and ctx.capabilities is not None:
        return "[ToolError] Memory service is unavailable."
    store = store or _get_arteta_memory().memory_store
    saved = store.add_memory(
        ctx.group_id,
        ctx.user_id,
        text,
        "用户明确要求长期记住：{0}".format(text),
        nickname=ctx.nickname or ctx.user_id,
        aliases=[],
    )
    if saved is not True:
        return "[ToolError] 长期记忆写入失败。"
    return "已写入长期记忆：{0}".format(text)


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="clear_group_memory",
        description="清空当前群或指定群的长期对话记忆。会删除状态，必须用户确认后执行。",
        parameters={
            "type": "object",
            "properties": {
                "group_id": {"type": "string", "description": "目标群号，默认当前群"},
            },
            "required": [],
        },
        handler=clear_group_memory,
        permission="confirm_write",
        category="memory",
        timeout_seconds=30.0,
    ))
    ensure_tool(ToolSpec(
        name="remember_user_preference",
        description="把用户明确要求记住的个人事实和偏好写入当前群当前用户的长期记忆；可执行的渲染/工具行为请用 update_behavior_policy。",
        parameters={
            "type": "object",
            "properties": {
                "memory": {"type": "string", "description": "需要长期记住的用户偏好或规则"},
            },
            "required": ["memory"],
        },
        handler=remember_user_preference,
        permission="safe_write",
        category="memory",
        timeout_seconds=10.0,
    ))

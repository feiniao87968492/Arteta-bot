from ..context import ToolContext
from ..registry import ToolSpec, ensure_tool


def _get_arteta_chat():
    from plugins import arteta_chat

    return arteta_chat


async def update_user_profile_by_llm(ctx: ToolContext, user_id: str = "", group_id: str = "", nickname: str = "") -> str:
    target_user = str(user_id or ctx.user_id)
    target_group = str(group_id or ctx.group_id)
    if target_group != str(ctx.group_id) and not ctx.is_admin:
        return "只能更新当前群的个人档案。"
    if target_user != str(ctx.user_id) and not ctx.is_admin:
        return "只能更新自己的个人档案。"
    target_nick = str(nickname or ctx.nickname or target_user)
    level = str((ctx.extra or {}).get("level", ""))
    favorability = int((ctx.extra or {}).get("favorability", 0))
    updated = await _get_arteta_chat().update_user_profile(
        target_user, target_group, target_nick, level, favorability, explicit=True,
    )
    if not updated:
        return "档案未更新：最近已尝试更新，或没有可用发言/有效分析结果。"
    return "已更新你在当前群的个人档案。"


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="update_user_profile_by_llm",
        description="用户明确要求并确认后，使用现有 LLM 画像流程更新当前用户自己的档案。不可更新其他用户档案。",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号，默认当前用户"},
                "group_id": {"type": "string", "description": "目标群号，默认当前群"},
                "nickname": {"type": "string", "description": "目标昵称，默认当前昵称"},
            },
            "required": [],
        },
        handler=update_user_profile_by_llm,
        permission="confirm_write",
        category="profile",
        timeout_seconds=80.0,
    ))

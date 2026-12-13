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
    chat = _get_arteta_chat()
    if target_user == str(ctx.user_id) and target_group == str(ctx.group_id):
        target_nick = str(nickname or ctx.nickname or target_user)
        level = str((ctx.extra or {}).get("level", ""))
        favorability = int((ctx.extra or {}).get("favorability", 0))
    elif hasattr(chat, "get_profile_refresh_identity"):
        try:
            target_nick, level, favorability = await chat.get_profile_refresh_identity(
                target_user, target_group, nickname,
            )
        except Exception:
            return "鏃犳硶璇诲彇鐩爣鐢ㄦ埛璧勬枡锛岃绋嶅悗閲嶈瘯銆?"
    else:
        return "鏃犳硶瀹夊叏鑾峰彇鐩爣鐢ㄦ埛璧勬枡銆?"
    try:
        updated = await chat.update_user_profile(
            target_user, target_group, target_nick, level, favorability, explicit=True,
        )
    except Exception:
        updated = False
    if not updated:
        return "档案未更新：最近已尝试更新，或没有可用发言/有效分析结果。"
    if target_user == str(ctx.user_id):
        return "已更新你在当前群的个人档案。"
    return "已更新目标用户在当前群的个人档案。"


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="update_user_profile_by_llm",
        description="用户明确要求并确认后，使用现有 LLM 画像流程更新档案。普通用户仅限本人；管理员可指定当前群其他用户。",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号；普通用户仅能填写本人，默认当前用户"},
                "group_id": {"type": "string", "description": "目标群号；普通用户仅能填写当前群，默认当前群"},
                "nickname": {"type": "string", "description": "可选目标显示昵称覆盖"},
            },
            "required": [],
        },
        handler=update_user_profile_by_llm,
        permission="confirm_write",
        category="profile",
        timeout_seconds=80.0,
    ))

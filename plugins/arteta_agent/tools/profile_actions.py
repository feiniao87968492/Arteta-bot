from ..context import ToolContext
from .. import management
from ..registry import ToolSpec, ensure_tool


async def update_user_profile_by_llm(ctx: ToolContext, user_id: str = "", group_id: str = "", nickname: str = "") -> str:
    return await management.update_user_profile(ctx, user_id, group_id, nickname)


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="update_user_profile_by_llm",
        description="确认后刷新当前群用户档案；普通用户仅本人，管理员可指定本群成员；所有人均禁止跨群刷新。",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "description": "目标 QQ 号，默认当前用户"},
                "group_id": {"type": "string", "description": "仅限当前群，管理员也不能跨群"},
                "nickname": {"type": "string", "description": "目标昵称，默认当前昵称"},
            },
            "required": [],
        },
        handler=update_user_profile_by_llm,
        permission="confirm_write",
        category="profile",
        timeout_seconds=80.0,
    ))

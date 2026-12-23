from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent
from loguru import logger


update_profile_cmd = on_command("更新档案", aliases={"刷新我的档案"}, priority=5, block=True)


def _get_arteta_chat():
    from plugins import arteta_chat

    return arteta_chat


@update_profile_cmd.handle()
async def handle_update_profile(bot: Bot, event: MessageEvent):
    arteta_chat = _get_arteta_chat()
    user_id = event.get_user_id()
    group_id = str(event.group_id) if isinstance(event, GroupMessageEvent) else "private"
    nickname = event.sender.card or event.sender.nickname or "未知球员"
    try:
        level, favorability = await arteta_chat.get_player_data(user_id, group_id, nickname)
        updated = await arteta_chat.update_user_profile(
            user_id, group_id, nickname, level, favorability, explicit=True,
        )
    except Exception as exc:
        logger.warning("[Profile] explicit refresh failed: %s", type(exc).__name__)
        await update_profile_cmd.finish("档案更新失败，请稍后重试。")
        return
    if updated:
        await update_profile_cmd.finish("个人档案已更新，后续对话会采用新的画像。")
        return
    await update_profile_cmd.finish("档案暂未更新：本人或本群正在刷新/冷却，或暂时没有可用发言/新增内容，请稍后重试。")

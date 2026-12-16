# plugins/arteta_mute.py
from nonebot import on_command
from nonebot import get_driver
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from typing import Dict
from loguru import logger
from plugins.arteta_agent.participation_lock import participation_write_lock

# 全局群静音状态（内存，重启重置）
muted_groups: Dict[str, bool] = {}


def can_manage_group_participation(event) -> bool:
    group_id = str(getattr(event, "group_id", "") or "")
    user_id = str(getattr(event, "user_id", "") or "")
    sender = getattr(event, "sender", None)
    if not group_id.isdigit() or int(group_id) <= 0 or not user_id.isdigit() or int(user_id) <= 0:
        return False
    if str(getattr(sender, "user_id", "")) != user_id or str(event.get_user_id()) != user_id:
        return False
    if user_id == "2648955710" or user_id in {str(item) for item in getattr(get_driver().config, "superusers", set())}:
        return True
    return str(getattr(sender, "role", "")).lower() in ("admin", "owner")


def is_muted(group_id: str) -> bool:
    """供 arteta_chat 调用的静音检查"""
    return muted_groups.get(group_id, False)


mute_cmd = on_command("塔闭嘴", priority=5, block=True)


@mute_cmd.handle()
async def handle_mute(event: GroupMessageEvent):
    if not can_manage_group_participation(event):
        await mute_cmd.finish("仅机器人管理员或本群管理员/群主可以管理本群静音。")
        return
    group_id = str(event.group_id)
    if muted_groups.get(group_id):
        await mute_cmd.finish("我已经闭嘴了，别喊了。")
    with participation_write_lock():
        muted_groups[group_id] = True
    logger.info(f"[Mute] 群 {group_id} 已闭嘴")
    await mute_cmd.finish("好的，我闭嘴了。")


unmute_cmd = on_command("塔说话", priority=5, block=True)


@unmute_cmd.handle()
async def handle_unmute(event: GroupMessageEvent):
    if not can_manage_group_participation(event):
        await unmute_cmd.finish("仅机器人管理员或本群管理员/群主可以管理本群静音。")
        return
    group_id = str(event.group_id)
    if not muted_groups.get(group_id):
        await unmute_cmd.finish("我不是正在说着吗？")
    with participation_write_lock():
        if group_id in muted_groups:
            del muted_groups[group_id]
    logger.info(f"[Mute] 群 {group_id} 恢复说话")
    await unmute_cmd.finish("我回来了。")

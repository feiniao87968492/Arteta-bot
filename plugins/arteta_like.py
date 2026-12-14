"""QQ likes command and per-group entertainment settings adapters."""

import asyncio

from nonebot import on_command
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from plugins import arteta_entertainment as entertainment
from plugins.arteta_agent.context import ToolContext


MAX_NORMAL = entertainment.MAX_NORMAL
MAX_VIP = entertainment.MAX_VIP
ADMIN_QQ = "2648955710"


def get_daily_like_limit(is_vip: bool) -> int:
    return MAX_VIP if is_vip else MAX_NORMAL


def command_context(bot, event):
    user_id = str(event.get_user_id())
    group_id = str(getattr(event, "group_id", "") or "")
    return ToolContext(bot=bot, event=event, user_id=user_id, group_id=group_id,
                       is_group=bool(group_id), is_admin=user_id == ADMIN_QQ)


like_cmd = on_command("赞我", aliases={"点赞我", "like_me"}, priority=5, block=True)
settings_cmd = on_command("娱乐设置", aliases={"娱乐用量"}, priority=5, block=True)


@like_cmd.handle()
async def handle_like_me(bot: Bot, event: GroupMessageEvent):
    result = await entertainment.send_likes(command_context(bot, event))
    await like_cmd.finish(result)


@settings_cmd.handle()
async def handle_entertainment_settings(bot: Bot, event: GroupMessageEvent, args=CommandArg()):
    ctx = command_context(bot, event)
    fields = args.extract_plain_text().strip().split()

    def settings_text():
        entertainment.require_group(ctx)
        if fields:
            if len(fields) != 2 or fields[1].lower() not in ("true", "false"):
                raise ValueError("用法：/娱乐设置 [pack|oaths|likes|poke true|false]")
            entertainment.set_enabled(ctx, fields[0], fields[1].lower() == "true")
        text = "\n".join("{0}={1}".format(capability, str(entertainment.capability_enabled(ctx.group_id, capability)).lower())
                         for capability in entertainment.CAPABILITIES)
        return text + "\n最近30天成功用量（有界聚合，无消息原文）：" + str(entertainment.usage_counts(ctx.group_id))

    try:
        text = await asyncio.get_running_loop().run_in_executor(None, settings_text)
    except (PermissionError, ValueError) as exc:
        text = str(exc)
    await settings_cmd.finish(text)

# plugins/arteta_admin.py
from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent, Message
from nonebot.params import CommandArg
from plugins.arteta_agent.management_commands import (
    can_manage_group, command_context, confirm_management_action, format_management_result,
    record_command_denial, request_management_action,
)

# --- 球队纪律委员会配置 ---
ADMIN_QQ = "2648955710"  # 主教练特权账号

# 注册指令
ban_cmd = on_command("下放", aliases={"禁言", "红牌"}, priority=3, block=True)

@ban_cmd.handle()
async def handle_ban(bot: Bot, event: GroupMessageEvent):
    # 1. 权限核验
    allowed, _reason = can_manage_group(event, event.get_user_id(), ADMIN_QQ)
    if not allowed:
        record_command_denial(command_context(bot, event, ADMIN_QQ), "mute_member")
        await ban_cmd.finish("你没有权限干涉球队阵容！")
        return

    # 2. 战术识别：寻找消息里被艾特(@)的球员
    msg = event.get_message()
    target_qq = None
    for seg in msg:
        if seg.type == "at":
            target_qq = str(seg.data.get("qq"))
            break

    if not target_qq:
        await ban_cmd.finish("你需要明确艾特出要下放的球员！")
        return

    if not target_qq.isascii() or not target_qq.isdigit() or int(target_qq) <= 0:
        await ban_cmd.finish("你需要明确艾特出要下放的球员！")
        return

    result = await request_management_action(command_context(bot, event, ADMIN_QQ), "mute_member", {
        "user_id": target_qq, "duration": 600, "deduct_favor": True,
    })
    await ban_cmd.finish(format_management_result(result))


confirm_cmd = on_command("确认", aliases={"确认执行", "confirm"}, priority=2, block=True)


@confirm_cmd.handle()
async def handle_confirmation(bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    result = await confirm_management_action(command_context(bot, event, ADMIN_QQ), str(args).strip())
    await confirm_cmd.finish(result)

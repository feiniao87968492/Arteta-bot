# plugins/arteta_help.py
import re

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, MessageSegment
from loguru import logger
from plugins.arteta_render import text_to_tactical_board, html_to_image, needs_html_render

help_cmd = on_command("帮助", aliases={"help", "menu", "指令", "命令"}, priority=1, block=True)


def build_help_text() -> str:
    """构建帮助菜单文本。"""
    return (
        "[red]*━━ 阿森纳战术指令板 ━━*[/red]\n\n"
        "[blue]*--- 战术部署与实战 ---*[/blue]\n"
        "A/a/塔子/阿尔特塔 [内容]：跟阿尔特塔讨论战术、聊球、扯淡，任何话题都能扔过来。\n"
        "算法/代码/leetcode/战术演练/算法题/amath/物理/数学/计算 [题目]：现场解题。\n"
        "画图 [画面描述]：生成图片；图生图 [修改要求]：回复或附带一张参考图。\n"
        "主聊天使用 Cream 图片气泡，浏览器失败时使用 Cream PIL 气泡。\n\n"
        "[blue]*--- 更衣室纪律与信任度考核 ---*[/blue]\n"
        "发誓/我要发誓/立帖为证/备忘录 [内容]：本群启用后记录个人目标。\n"
        "我的誓言/誓言记录/查看备忘录/查誓言：查看本群自己的全部誓言。\n"
        "导出誓言/誓言导出：导出自己的誓言；关闭时仍可查看和导出。\n"
        "发誓 /CLEAR：只清除自己在当前群的誓言。\n"
        "好感度：查看你自己的队内定位和当前的信任度数值。\n"
        "好感度排行/排行/ranking/信任度排行：查看当前群信任度排行。\n"
        "信任度按确定性规则小幅变化，普通交流通常为 0；价值贡献 +2 优先于持续贡献 +3，两类都命中取 +2。旧模型标记不再评分。\n"
        "赞我/点赞我/like_me：本群启用后可用；名片赞每日上限普通用户 10，群主/群管理员/QQ VIP 50，跨群共享。\n"
        "娱乐设置/娱乐用量：查看本群开关与最近30天成功用量；管理员可用 pack|oaths|likes|poke true|false 设置。默认全关。\n"
        "档案/profile/个人档案 [@某人]：查看自己或队友的详细档案。\n"
        "盒 [@某位队友]：必须 @ 一位成员才能查看其更衣室档案。\n\n"
        "[blue]*--- 赛场与情报 ---*[/blue]\n"
        "实时积分榜/排名/赛程：直接问塔子，无独立积分榜命令。\n"
        "完整 Agent 联网核实需启用 Registry 并配置服务，已实现不代表当前已启用。\n"
        "同步足球情报/刷新情报/刷新足球新闻/足球新闻刷新（也可用 /同步足球情报）：同步全局足球资料，仅固定特权账号。\n"
        "足球情报维护 status/retry/rebuild：查看状态、重试失败索引或重建索引。\n"
        "[blue]*--- 球队管理（仅固定特权账号，非任意群管理员）---*[/blue]\n"
        "下放/禁言/红牌 [@某人]：当前群禁言 10 分钟；已有本群评分记录时另扣 10 点信任度，机器人需群管理权限。\n"
        "clear/清除记忆/清空记忆：清空当前群的长期对话记忆（仅固定特权账号）。\n"
        "今日总结/日报/daily：手动生成当前群当日总结。\n"
        "周报/weekly/weeklynews：手动目标为当前群；多个 bot 同在该群时可能重复发布，并尝试更新共享知识库（写入失败仍可能提示成功）。\n"
        "刷新足球新闻/足球新闻刷新：更新全局足球资料，不群发新闻。\n"
        "足球情报同步状态（也可用 /足球情报同步状态）：查看同步状态。\n"
        "同步足球情报（也可用 /同步足球情报）：更新全局足球资料。\n"
        "重试足球索引（也可用 /重试足球索引）：重试失败索引。\n"
        "重建足球新闻索引（也可用 /重建足球新闻索引）：重建共享新闻索引。\n\n"
        "[blue]*--- 定时任务与开关 ---*[/blue]\n"
        "日报每天 22:30 发当天有记录的群；固定 86400 秒日界在夏令时切换日可能错分消息。\n"
        "周报每周一 09:00 目标为机器人加入的所有群，多 bot 时可能漏发或重复。\n"
        "足球新闻每天 03:30、18:30 同步资料，不群发；新情报链路另需开启。\n"
        "时间以调度器时区为准；定时日报/周报需开关开启、全局电源开启及可用 bot。\n"
        "全局电源关闭不等于关闭画图、点赞、查档或特权手动日报/周报。\n"
        "帮助/help/menu/指令/命令：查看本菜单。\n\n"
        "完整指令表：https://github.com/feiniao87968492/Arteta-bot/blob/main/Docs/user/commands.md\n"
        "— 以上，去训练吧。"
    )


def _plain_help_text(text: str) -> str:
    text = re.sub(r"\[/?(?:red|blue)\]", "", text, flags=re.IGNORECASE)
    return text.replace("*", "").strip()


@help_cmd.handle()
async def handle_help(bot: Bot, event: MessageEvent):
    help_text = build_help_text()

    try:
        if needs_html_render(help_text):
            try:
                img_bytes = await html_to_image(help_text)
            except Exception as exc:
                logger.warning("[Help] HTML 渲染失败 ({})", type(exc).__name__)
                img_bytes = text_to_tactical_board(help_text)
        else:
            img_bytes = text_to_tactical_board(help_text)
    except Exception as exc:
        logger.warning("[Help] 图片渲染失败 ({})", type(exc).__name__)
        await help_cmd.finish(_plain_help_text(help_text))
        return

    await help_cmd.finish(MessageSegment.image(img_bytes))

"""每日群聊总结 - 阿尔特塔的更衣室日报

功能：
- 记录所有群消息到 daily_messages 表
- 每天 22:30 为明确订阅的群生成日报，按群设置发布或只存草稿
- 手动触发: /今日总结
- 自动清理 7 天前的消息记录
"""
import nonebot
import os
from nonebot import on_message, on_command, get_driver
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot_plugin_apscheduler import scheduler
import sqlite3
import aiosqlite
import httpx
import time
import asyncio
import logging
from datetime import datetime, timedelta
from dashboard.api.services.prompt_service import get_prompt
from plugins import arteta_reports as reports
from plugins.arteta_power import is_bot_enabled
from plugins.arteta_model_gateway import get_model_gateway

logger = logging.getLogger(__name__)

DB_PATH = __import__("os").environ.get("ARTETA_DB_PATH", "arsenal_data.db")
ADMIN_QQ = "2648955710"

# --- 1. 初始化数据库 ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS daily_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        nickname TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL,
        timestamp INTEGER NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_ts ON daily_messages(group_id, timestamp)")
    conn.commit()
    conn.close()

init_db()

# --- 2. 配置 ---
driver = get_driver()
try:
    config = driver.config.model_dump()
except AttributeError:
    config = driver.config.dict()

MODEL_GATEWAY = get_model_gateway(config)
DEEPSEEK_API_KEY = MODEL_GATEWAY.api_key
DEEPSEEK_API_URL = MODEL_GATEWAY.chat_url
DEEPSEEK_MODEL = MODEL_GATEWAY.model
SUMMARY_ENABLED = str(config.get("daily_summary_enabled", "true")).lower() in ("true", "1", "yes")

# --- 3. 消息记录器：捕获所有群消息 ---
# 优先级1确保在所有命令处理器之前运行（命令处理器 priority=3~11 且 block=True）
record_all = on_message(priority=1, block=False)


@record_all.handle()
async def record_message(bot: Bot, event: GroupMessageEvent):
    text = event.get_message().extract_plain_text().strip()
    if not text:
        return

    user_id = event.get_user_id()
    group_id = str(event.group_id)
    nickname = event.sender.card or event.sender.nickname or ""
    now = int(time.time())

    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO daily_messages (user_id, group_id, nickname, message, timestamp) VALUES (?, ?, ?, ?, ?)",
                (user_id, group_id, nickname, text, now),
            )
            await db.commit()
    except Exception as e:
        logger.error(f"[DailySummary] 保存消息失败: {e}")


# --- 4. DeepSeek 总结生成 ---
SUMMARY_PROMPT = """你是阿尔特塔，阿森纳主教练。现在是晚上，你在更衣室里对球员们做今天训练和聊天的总结。
以下是今天群里聊天记录（按时间排序）。

要求：
1. 点名最活跃的几名球员，点评他们的热情和表现
2. 提到今天聊的主要话题、热点
3. 语气要像在更衣室里讲话——激情、直接、有感染力
4. 控制在 300-500 字
5. 使用 [red] 和 [/red] 标记阿森纳相关内容，[blue] 和 [/blue] 标记其他内容
6. 最后用一句激励的话收尾
7. 不要列数据清单，用自然的段落表达

今日聊天记录：
{chat_log}

【统计数据】
总消息数：{total_msgs} 条
发言人数：{active_users} 人
最活跃球员：{top_users_str}

请输出你的总结："""


async def generate_summary(messages: list) -> str:
    """调用 DeepSeek 生成群聊总结"""
    if not messages or not DEEPSEEK_API_KEY or not is_bot_enabled():
        return None

    # 构建聊天记录文本
    chat_lines = []
    for nick, msg, ts in messages:
        time_str = datetime.fromtimestamp(ts).strftime("%H:%M")
        chat_lines.append(f"[{time_str}] {nick}: {msg}")
    chat_log = "\n".join(chat_lines)

    # 统计
    total_msgs = len(messages)
    user_counts = {}
    for nick, _msg, _ts in messages:
        user_counts[nick] = user_counts.get(nick, 0) + 1

    active_users = len(user_counts)
    top_users = sorted(user_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    top_users_str = "、".join(f"{nick}({count}条)" for nick, count in top_users)

    prompt = get_prompt(
        "daily.summary",
        SUMMARY_PROMPT,
        variables={
            "chat_log": chat_log[-4000:],  # 截断避免超 token
            "total_msgs": total_msgs,
            "active_users": active_users,
            "top_users_str": top_users_str,
        },
    )

    for attempt in range(2):
        if not is_bot_enabled():
            return None
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    DEEPSEEK_API_URL,
                    headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
                    json={
                        "model": DEEPSEEK_MODEL,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.7,
                        "max_tokens": 1000,
                    },
                )
                if not is_bot_enabled():
                    return ""
                if resp.status_code == 200:
                    summary = resp.json()["choices"][0]["message"]["content"].strip()
                    return summary
                else:
                    logger.warning(
                        f"[DailySummary] API 失败 (尝试 {attempt+1}/2): {resp.status_code}"
                    )
                    if attempt == 0:
                        await asyncio.sleep(2)
        except Exception as e:
            logger.warning(f"[DailySummary] API 异常 (尝试 {attempt+1}/2): {e}")
            if attempt == 0:
                await asyncio.sleep(2)

    return None


# --- 5. 定时任务：22:30 发布总结 ---
@scheduler.scheduled_job(
    "cron", hour=22, minute=30, id="daily_summary", misfire_grace_time=300
)
async def daily_summary_job():
    if not SUMMARY_ENABLED:
        logger.info("[DailySummary] 每日总结已禁用")
        return
    if not is_bot_enabled():
        logger.info("[DailySummary] 机器人电源已关闭，跳过")
        return

    started_at = datetime.now().astimezone()
    today = started_at.date()
    today_start, today_end = reports.day_window(today)
    routes = await reports.member_routes(nonebot.get_bots())

    # 获取当日有消息的所有群
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT DISTINCT group_id FROM daily_messages WHERE timestamp >= ? AND timestamp < ?",
                (today_start, today_end),
            ) as cursor:
                groups = [row[0] for row in await cursor.fetchall()]
    except Exception as e:
        logger.error(f"[DailySummary] 查询群列表失败: {e}")
        return

    for group_id in groups:
        group_id = str(group_id)
        try:
            if not is_bot_enabled() or not (await reports.report_io(reports.report_settings, group_id, "daily"))["subscribed"]:
                continue
            if group_id not in routes:
                logger.warning("[DailySummary] No member bot for subscribed group %s", group_id)
                continue
            draft = await generate_daily_draft(group_id, started_at=started_at, window=(today_start, today_end), scheduled=True)
            if draft:
                await reports.send_report(routes[group_id], group_id, "daily", reports.format_report("daily", draft.body, today))
        except Exception as e:
            logger.error(f"[DailySummary] 群 {group_id} 总结失败: {e}")

    # --- 数据清理：删除7天前的记录 ---
    try:
        week_ago = reports.day_window(today - timedelta(days=7))[0]
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM daily_messages WHERE timestamp < ?", (week_ago,))
            await db.commit()
        logger.info("[DailySummary] ✅ 已清理 7 天前的消息记录")
    except Exception as e:
        logger.error(f"[DailySummary] 数据清理失败: {e}")


# --- 6. 手动触发指令（管理员调试用） ---
manual_cmd = on_command("今日总结", aliases={"日报", "daily"}, priority=5, block=True)
settings_cmd = on_command("报告设置", aliases={"报表设置"}, priority=5, block=True)


async def generate_daily_draft(group_id, *, started_at=None, window=None, scheduled=False):
    if not is_bot_enabled():
        return None
    started_at = started_at or datetime.now().astimezone()
    today_start, today_end = window or reports.day_window(started_at.date())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT nickname, message, timestamp FROM daily_messages
               WHERE group_id = ? AND timestamp >= ? AND timestamp < ? ORDER BY timestamp ASC""",
            (str(group_id), today_start, today_end),
        ) as cursor:
            messages = await cursor.fetchall()
    if not messages or not is_bot_enabled():
        return None
    summary = await generate_summary(messages)
    if not summary or not is_bot_enabled():
        return None
    if scheduled and not (await reports.report_io(reports.report_settings, group_id, "daily"))["subscribed"]:
        return None
    if not is_bot_enabled():
        return None
    draft = reports.ReportDraft(summary, started_at)
    saved = await reports.report_io(reports.save_report_drafts, [group_id], "daily", draft, scheduled=scheduled)
    return draft if saved else None


@settings_cmd.handle()
async def handle_report_settings(bot: Bot, event: GroupMessageEvent, args=CommandArg()):
    ctx = reports.report_context(bot, event, ADMIN_QQ)
    fields = args.extract_plain_text().strip().split()
    try:
        if fields:
            if len(fields) != 3 or fields[2].lower() not in ("true", "false"):
                raise ValueError("用法：/报告设置 [日报|周报 订阅|仅草稿 true|false]")
            kind = {"日报": "daily", "周报": "weekly"}.get(fields[0], fields[0])
            setting = {"订阅": "subscribed", "仅草稿": "draft_only"}.get(fields[1], fields[1])
            await reports.report_io(reports.update_report_setting, ctx, kind, setting, fields[2].lower() == "true")
        text = await reports.report_io(reports.show_report_settings, ctx)
    except (PermissionError, ValueError) as exc:
        text = str(exc)
    await settings_cmd.finish(text)


@manual_cmd.handle()
async def handle_manual_summary(bot: Bot, event: GroupMessageEvent, args=CommandArg()):
    ctx = reports.report_context(bot, event, ADMIN_QQ)
    try:
        reports.require_current_group(ctx, admin=True)
    except PermissionError:
        await manual_cmd.finish("只有教练组可以手动发布总结！")
        return
    if not is_bot_enabled():
        await manual_cmd.finish("机器人电源已关闭。")
        return
    action = args.extract_plain_text().strip()
    if action not in ("", "草稿", "发布"):
        await manual_cmd.finish("用法：/日报 [草稿|发布]；发布只发送本群已保存的草稿。")
        return
    try:
        draft = reports.get_report_draft(ctx.group_id, "daily") if action == "发布" else await generate_daily_draft(ctx.group_id)
        if not draft:
            text = "没有可发布的日报草稿，或今天暂无记录/生成失败。"
        elif action == "草稿":
            text = "日报草稿已保存，未发布；可用 /日报 发布。"
        else:
            body = reports.format_report("daily", draft.body, draft.started_at.date())
            sent = await reports.send_report(bot, ctx.group_id, "daily", body, ctx=ctx)
            text = "日报已发布到本群。" if sent else "发布已停止，草稿已保留。"
    except Exception:
        logger.exception("[DailySummary] 手动报告失败")
        text = "日报生成或发布失败，已保存的草稿仍可用；请检查日志。"
    await manual_cmd.finish(text)

"""每日群聊总结 - 阿尔特塔的更衣室日报

功能：
- 记录所有群消息到 daily_messages 表
- 每天 22:30 自动发布当日群聊总结（阿尔特塔风格）
- 手动触发: /今日总结
- 自动清理 7 天前的消息记录
"""
import nonebot
import os
from nonebot import on_message, on_command, get_driver
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot_plugin_apscheduler import scheduler
import sqlite3
import aiosqlite
import httpx
import time
import asyncio
import logging
from datetime import datetime, date
from dashboard.api.services.prompt_service import get_prompt
from plugins.arteta_reply_delivery import send_cream_reply, send_reply_parts, report_incomplete_delivery
from plugins.arteta_power import is_bot_enabled
from plugins.arteta_mute import is_muted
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
    conn.execute("""CREATE TABLE IF NOT EXISTS daily_assistant_ids (
        user_id TEXT PRIMARY KEY
    )""")
    conn.commit()
    conn.close()

init_db()

# --- 2. 配置 ---
driver = get_driver()


async def record_daily_assistant_identity(bot):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO daily_assistant_ids (user_id) VALUES (?)", (str(bot.self_id),))
        await db.commit()


if callable(getattr(driver, "on_bot_connect", None)):
    driver.on_bot_connect(record_daily_assistant_identity)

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
    try:
        now = int(getattr(event, "time", None) or time.time())
    except (TypeError, ValueError):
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
    if not messages or not DEEPSEEK_API_KEY:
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


async def _fetch_human_summary_messages(db, group_id, start, end, bot_ids):
    assistant_ids = {str(bot_id) for bot_id in bot_ids if bot_id}
    await db.execute("BEGIN")
    try:
        for assistant_id in assistant_ids:
            await db.execute(
                "INSERT OR IGNORE INTO daily_assistant_ids (user_id) VALUES (?)",
                (assistant_id,),
            )
        query = """SELECT messages.nickname, messages.message, messages.timestamp
                   FROM daily_messages AS messages
                   WHERE messages.group_id = ?
                     AND messages.timestamp >= ? AND messages.timestamp < ?
                     AND messages.user_id != 'arteta_bot'
                     AND NOT EXISTS (
                         SELECT 1 FROM daily_assistant_ids AS assistants
                         WHERE assistants.user_id = messages.user_id
                     )
                   ORDER BY messages.timestamp ASC, messages.rowid ASC"""
        cursor = await db.execute(query, (str(group_id), start, end))
        try:
            rows = await cursor.fetchall()
        finally:
            await cursor.close()
        await db.commit()
        return [tuple(row) for row in rows]
    except BaseException:
        await db.rollback()
        raise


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

    bots = nonebot.get_bots()
    if not bots:
        logger.warning("[DailySummary] 无可用 bot 实例")
        return

    today = date.today()
    today_start = int(datetime(today.year, today.month, today.day).timestamp())
    today_end = today_start + 86400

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

    if not groups:
        logger.info("[DailySummary] 今日无消息，跳过总结")
        return

    date_str = today.strftime("%Y年%m月%d日")
    day_names = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    day_name = day_names[today.weekday()]
    assistant_ids = [getattr(candidate, "self_id", "") for candidate in bots.values()]

    for bot in bots.values():
        for group_id in groups:
            try:
                async with aiosqlite.connect(DB_PATH) as db:
                    messages = await _fetch_human_summary_messages(
                        db, group_id, today_start, today_end, assistant_ids
                    )

                if not messages:
                    continue

                summary_text = await generate_summary(messages)
                if not summary_text:
                    continue

                final_text = (
                    f"[red]阿尔特塔的更衣室日报[/red]\n"
                    f"[blue]{date_str} {day_name}[/blue]\n\n"
                    f"{summary_text}"
                )

                delivery = await send_cream_reply(
                    lambda message: bot.send_group_msg(group_id=int(group_id), message=message),
                    final_text,
                    group_id=group_id,
                    can_send=lambda: is_bot_enabled() and not is_muted(str(group_id)),
                )
                if delivery:
                    logger.info(f"[DailySummary] ✅ 已发送群 {group_id} 的每日总结")
                else:
                    logger.warning(f"[DailySummary] 群 {group_id} 总结未完整送达，不重发已发送内容")

            except Exception as e:
                logger.error(f"[DailySummary] 群 {group_id} 总结发送失败: {e}")

    # --- 数据清理：删除7天前的记录 ---
    try:
        week_ago = today_start - 7 * 86400
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM daily_messages WHERE timestamp < ?", (week_ago,))
            await db.commit()
        logger.info("[DailySummary] ✅ 已清理 7 天前的消息记录")
    except Exception as e:
        logger.error(f"[DailySummary] 数据清理失败: {e}")


# --- 6. 手动触发指令（管理员调试用） ---
manual_cmd = on_command("今日总结", aliases={"日报", "daily"}, priority=5, block=True)


@manual_cmd.handle()
async def handle_manual_summary(bot: Bot, event: GroupMessageEvent):
    user_id = event.get_user_id()
    if str(user_id) != ADMIN_QQ:
        await manual_cmd.finish("只有教练组可以手动发布总结！")

    today = date.today()
    today_start = int(datetime(today.year, today.month, today.day).timestamp())
    today_end = today_start + 86400
    group_id = str(event.group_id)
    assistant_ids = [
        getattr(connected_bot, "self_id", "")
        for connected_bot in nonebot.get_bots().values()
    ]
    assistant_ids.append(getattr(bot, "self_id", ""))

    try:
        async with aiosqlite.connect(DB_PATH) as db:
                messages = await _fetch_human_summary_messages(
                    db, group_id, today_start, today_end, assistant_ids
                )
    except Exception as e:
        await manual_cmd.finish(f"查询消息失败：{e}")
        return

    if not messages:
        await manual_cmd.finish("今天群里还没人说话呢，让球员们热起来！")
        return

    summary_text = await generate_summary(messages)
    if not summary_text:
        await manual_cmd.finish("总结生成失败（API 可能暂时离线）")
        return

    date_str = today.strftime("%Y年%m月%d日")
    day_names = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    day_name = day_names[today.weekday()]
    final_text = (
        f"[red]阿尔特塔的更衣室日报[/red]\n"
        f"[blue]{date_str} {day_name}[/blue]\n\n"
        f"{summary_text}"
    )

    from plugins.arteta_reply_delivery import reply_delivery_scope
    async with reply_delivery_scope(group_id):
        delivery = await send_cream_reply(
            lambda message: bot.call_api("send_group_msg", group_id=int(group_id), message=message), final_text,
            group_id=group_id,
            can_send=lambda: is_bot_enabled() and not is_muted(str(group_id)),
        )
        if not delivery:
            logger.warning(f"[DailySummary] 群 {group_id} 手动总结未完整送达，不重发已发送内容")
            await report_incomplete_delivery(
                lambda text: bot.call_api("send_group_msg", group_id=int(group_id), message=MessageSegment.text(text)),
                delivery, can_send=lambda: is_bot_enabled() and not is_muted(str(group_id)),
            )

    await manual_cmd.finish()

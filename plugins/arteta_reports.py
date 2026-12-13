import os
import sqlite3
from datetime import date, datetime, timedelta

from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.permissions import policy_admin_allowed
from plugins.arteta_power import is_bot_enabled


REPORT_KINDS = ("daily", "weekly")


def report_kind(kind):
    if kind not in REPORT_KINDS:
        raise ValueError("report kind must be daily or weekly")
    return kind


def day_window(today=None):
    today = today or date.today()
    tomorrow = today + timedelta(days=1)
    return (int(datetime.combine(today, datetime.min.time()).timestamp()),
            int(datetime.combine(tomorrow, datetime.min.time()).timestamp()))


def report_settings(group_id, kind):
    kind = report_kind(kind)
    subscribed = behavior_policy.get_group_policy(str(group_id), "reports.{0}.subscribed".format(kind))
    draft = behavior_policy.get_group_policy(str(group_id), "reports.{0}.draft_only".format(kind))
    return {"subscribed": subscribed.get("value") is True,
            "draft_only": bool(draft) and draft.get("value") is not False}


def report_context(bot, event, admin_qq):
    return ToolContext(bot=bot, event=event, user_id=str(event.get_user_id()),
                       group_id=str(getattr(event, "group_id", "")),
                       is_group=hasattr(event, "group_id"),
                       is_admin=str(event.get_user_id()) == str(admin_qq))


def require_current_group(ctx, admin=False):
    if not ctx.is_group or not str(ctx.group_id) or str(ctx.group_id) == "global":
        raise PermissionError("报告仅支持当前群。")
    if ctx.event is not None and str(getattr(ctx.event, "group_id", "")) != str(ctx.group_id):
        raise PermissionError("报告不允许跨群操作。")
    if admin and not policy_admin_allowed(ctx):
        raise PermissionError("只有教练组或本群管理员可以修改设置和发布报告。")


def show_report_settings(ctx):
    require_current_group(ctx)
    return "\n".join("{0}: subscribed={1}, draft_only={2}".format(
        kind, str(report_settings(ctx.group_id, kind)["subscribed"]).lower(),
        str(report_settings(ctx.group_id, kind)["draft_only"]).lower()) for kind in REPORT_KINDS)


def update_report_setting(ctx, kind, setting, value):
    require_current_group(ctx, admin=True)
    report_kind(kind)
    if setting not in ("subscribed", "draft_only") or type(value) is not bool:
        raise ValueError("报告设置仅支持 subscribed/draft_only 和 true/false。")
    return behavior_policy.set_group_policy(
        ctx.group_id, "reports.{0}.{1}".format(kind, setting), value,
        source="report_settings", reason="operator " + ctx.user_id,
    )


def _draft_connection():
    conn = sqlite3.connect(os.environ.get("ARTETA_DB_PATH", "arsenal_data.db"), timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS report_drafts (
        group_id TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY (group_id, kind))""")
    return conn


def save_report_draft(group_id, kind, body):
    report_kind(kind)
    if not body or not str(group_id) or str(group_id) == "global":
        raise ValueError("draft requires a group and nonempty body")
    conn = _draft_connection()
    try:
        with conn:
            conn.execute("""INSERT OR REPLACE INTO report_drafts
                (group_id, kind, body, created_at) VALUES (?, ?, ?, ?)""",
                         (str(group_id), kind, str(body), datetime.now().isoformat()))
    finally:
        conn.close()


def load_report_draft(group_id, kind):
    report_kind(kind)
    conn = _draft_connection()
    try:
        row = conn.execute("SELECT body FROM report_drafts WHERE group_id=? AND kind=?",
                           (str(group_id), kind)).fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


async def member_routes(bots):
    routes = {}
    for bot in bots.values():
        try:
            groups = await bot.call_api("get_group_list")
            for group in groups:
                group_id = str(group["group_id"])
                if group_id.isascii() and group_id.isdigit() and int(group_id) > 0:
                    routes.setdefault(group_id, bot)
        except Exception:
            continue
    return routes


def publication_allowed(group_id, kind, ctx=None):
    if not is_bot_enabled():
        return False
    if ctx is not None:
        try:
            require_current_group(ctx, admin=True)
        except PermissionError:
            return False
        return str(ctx.group_id) == str(group_id)
    settings = report_settings(group_id, kind)
    return settings["subscribed"] and not settings["draft_only"]


async def send_report(bot, group_id, kind, body, ctx=None):
    report_kind(kind)
    if ctx is not None and ctx.bot is not bot:
        raise PermissionError("manual publication requires the requesting bot")
    from nonebot.adapters.onebot.v11 import MessageSegment

    def allowed():
        return publication_allowed(group_id, kind, ctx)

    async def sender(message):
        if not allowed():
            raise PermissionError("report delivery permission changed")
        await bot.call_api("send_group_msg", group_id=int(group_id), message=message)

    if not allowed():
        return False
    try:
        from plugins.arteta_reply_delivery import send_cream_reply
    except ModuleNotFoundError as exc:
        if exc.name != "plugins.arteta_reply_delivery":
            raise
        for start in range(0, len(body), 200):
            if not allowed():
                return False
            await sender(MessageSegment.text(body[start:start + 200]))
        return True
    return await send_cream_reply(sender, body, can_send=allowed)


def format_report(kind, body):
    title = "日报" if report_kind(kind) == "daily" else "周报"
    return "阿尔特塔的更衣室{0}\n{1}\n\n{2}".format(title, date.today().isoformat(), body)

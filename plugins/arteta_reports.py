import asyncio
import logging
import os
import sqlite3
import inspect
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import partial

from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.permissions import policy_admin_allowed
from plugins.arteta_power import is_bot_enabled


REPORT_KINDS = ("daily", "weekly")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReportDraft:
    body: str
    started_at: datetime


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
    user_id = str(event.get_user_id())
    group_id = str(getattr(event, "group_id", "") or "")
    return ToolContext(bot=bot, event=event, user_id=user_id, group_id=group_id,
                       is_group=bool(group_id), is_admin=user_id == str(admin_qq))


def require_current_group(ctx, admin=False):
    if not ctx.is_group or not ctx.group_id or str(ctx.group_id) == "global":
        raise PermissionError("报告仅支持当前群。")
    if ctx.event is not None and str(getattr(ctx.event, "group_id", "") or "") != str(ctx.group_id):
        raise PermissionError("报告不允许跨群操作。")
    if admin:
        sender = getattr(ctx.event, "sender", None)
        if (not ctx.user_id or str(getattr(ctx.event, "user_id", "")) != str(ctx.user_id)
                or str(getattr(sender, "user_id", "")) != str(ctx.user_id) or not policy_admin_allowed(ctx)):
            raise PermissionError("只有教练组或本群管理员可以修改设置和发布报告。")


def show_report_settings(ctx):
    require_current_group(ctx)
    states = ((kind, report_settings(ctx.group_id, kind)) for kind in REPORT_KINDS)
    return "\n".join("{0}: subscribed={1}, draft_only={2}".format(
        kind, str(settings["subscribed"]).lower(), str(settings["draft_only"]).lower()
    ) for kind, settings in states)


def update_report_setting(ctx, kind, setting, value):
    require_current_group(ctx, admin=True)
    report_kind(kind)
    if setting not in ("subscribed", "draft_only") or type(value) is not bool:
        raise ValueError("报告设置仅支持 subscribed/draft_only 和 true/false。")
    return behavior_policy.set_group_policy(
        ctx.group_id, "reports.{0}.{1}".format(kind, setting), value,
        source="report_settings", reason="operator " + ctx.user_id,
    )


def _draft_connection(timeout=30):
    conn = sqlite3.connect(os.environ.get("ARTETA_DB_PATH", "arsenal_data.db"), timeout=timeout)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS report_drafts (
            group_id TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY (group_id, kind))""")
    except Exception:
        conn.close()
        raise
    return conn


def report_timestamp(value):
    return value.astimezone(timezone.utc).isoformat()


def save_report_drafts(group_ids, kind, draft, scheduled=False):
    report_kind(kind)
    groups = [str(group) for group in group_ids if group]
    if not draft.body or len(groups) != len(group_ids) or "global" in groups:
        raise ValueError("draft requires a group and nonempty body")
    conn = _draft_connection()
    saved = set()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for group in groups:
                if scheduled and (not is_bot_enabled() or not report_settings(group, kind)["subscribed"]):
                    continue
                previous = conn.execute("SELECT created_at FROM report_drafts WHERE group_id=? AND kind=?",
                                        (group, kind)).fetchone()
                created_at = report_timestamp(draft.started_at)
                if previous and report_timestamp(datetime.fromisoformat(previous[0])) >= created_at:
                    continue
                conn.execute("""INSERT INTO report_drafts (group_id, kind, body, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_id, kind) DO UPDATE SET body=excluded.body, created_at=excluded.created_at""",
                    (group, kind, draft.body, created_at))
                saved.add(group)
    finally:
        conn.close()
    return saved


def save_report_draft(group_id, kind, body, started_at=None):
    draft = ReportDraft(str(body) if body else "", started_at or datetime.now())
    return bool(save_report_drafts([group_id], kind, draft))


def get_report_draft(group_id, kind):
    report_kind(kind)
    conn = _draft_connection()
    try:
        row = conn.execute("SELECT body, created_at FROM report_drafts WHERE group_id=? AND kind=?",
                           (str(group_id), kind)).fetchone()
        return ReportDraft(row[0], datetime.fromisoformat(row[1]).astimezone()) if row else None
    finally:
        conn.close()


def load_report_draft(group_id, kind):
    draft = get_report_draft(group_id, kind)
    return draft.body if draft else ""


async def report_io(operation, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(None, partial(operation, *args, **kwargs))


async def member_routes(bots):
    routes = {}
    for bot_id, bot in bots.items():
        try:
            groups = await bot.call_api("get_group_list")
            for group in groups:
                group_id = str(group["group_id"])
                if group_id.isascii() and group_id.isdigit() and int(group_id) > 0:
                    routes.setdefault(group_id, bot)
        except Exception as exc:
            logger.warning("Report membership lookup failed for bot %s (%s)", bot_id, type(exc).__name__)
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


async def manual_publication_allowed(ctx):
    if ctx.is_admin:
        return True
    try:
        from nonebot import get_driver

        if str(ctx.user_id) in {str(user) for user in get_driver().config.superusers}:
            return True
        info = await asyncio.wait_for(ctx.bot.call_api(
            "get_group_member_info", group_id=int(ctx.group_id), user_id=int(ctx.user_id), no_cache=True,
        ), timeout=5.0)
        return (isinstance(info, dict) and info.get("status") != "failed" and info.get("retcode", 0) == 0
                and str(info.get("group_id", "")) == str(ctx.group_id)
                and str(info.get("user_id", "")) == str(ctx.user_id)
                and info.get("role") in ("admin", "owner"))
    except Exception:
        return False


async def send_report(bot, group_id, kind, body, ctx=None, before_send=None):
    report_kind(kind)
    if ctx is not None and ctx.bot is not bot:
        raise PermissionError("manual publication requires the requesting bot")
    from nonebot.adapters.onebot.v11 import MessageSegment

    async def allowed():
        if not is_bot_enabled():
            return False
        permitted = publication_allowed(group_id, kind, ctx) if ctx is not None else await report_io(
            publication_allowed, group_id, kind,
        )
        if permitted and ctx is not None:
            permitted = await manual_publication_allowed(ctx)
        return permitted and is_bot_enabled()

    async def sender(message):
        nonlocal before_send
        if not await allowed():
            raise _ReportDeliveryRevoked()
        if before_send is not None:
            prepared = await report_io(before_send)
            if inspect.isawaitable(prepared):
                await prepared
            before_send = None
            if not await allowed():
                raise _ReportDeliveryRevoked()
        await bot.call_api("send_group_msg", group_id=int(group_id), message=message)

    if not await allowed():
        return False
    try:
        try:
            from plugins.arteta_reply_delivery import send_cream_reply
        except ModuleNotFoundError as exc:
            if exc.name != "plugins.arteta_reply_delivery":
                raise
            for start in range(0, len(body), 200):
                await sender(MessageSegment.text(body[start:start + 200]))
            return True
        return await send_cream_reply(sender, body, can_send=allowed)
    except _ReportDeliveryRevoked:
        return False


class _ReportDeliveryRevoked(PermissionError):
    pass


def format_report(kind, body, report_date=None):
    title = "日报" if report_kind(kind) == "daily" else "周报"
    return "阿尔特塔的更衣室{0}\n{1}\n\n{2}".format(title, (report_date or date.today()).isoformat(), body)

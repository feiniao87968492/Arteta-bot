import os
import inspect
import sqlite3
import uuid
from datetime import date, timedelta

from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.permissions import policy_admin_allowed
from plugins.arteta_power import is_bot_enabled


CAPABILITIES = ("oaths", "likes", "poke")
MAX_USAGE_ROWS = 4096
MAX_USAGE_COUNT = 1000000
USAGE_DAYS = 30
SQLITE_TIMEOUT_SECONDS = 0.2
MAX_NORMAL = 10
MAX_VIP = 50


def capability_enabled(group_id, capability):
    if capability not in CAPABILITIES or not str(group_id or "") or str(group_id) == "global":
        return False
    item = behavior_policy.get_group_policy(str(group_id), "entertainment.{0}.enabled".format(capability))
    if item:
        return item.get("value") is True
    return behavior_policy.get_group_policy(str(group_id), "entertainment.enabled").get("value") is True


def disabled_message(capability):
    label = {"oaths": "誓言", "likes": "名片赞", "poke": "戳一戳"}.get(capability, "娱乐")
    return "本群{0}功能未启用。管理员可通过 /娱乐设置 {1} true 开启；历史誓言仍可查看和导出。".format(label, capability)


def require_group(ctx, admin=False):
    if not ctx.is_group or not str(ctx.group_id) or str(ctx.group_id) == "global":
        raise PermissionError("娱乐功能仅支持当前群。")
    if ctx.event is not None and (str(getattr(ctx.event, "group_id", "")) != str(ctx.group_id)
                                  or str(ctx.event.get_user_id()) != str(ctx.user_id)):
        raise PermissionError("娱乐功能不允许跨群或冒用身份。")
    if admin and not policy_admin_allowed(ctx):
        raise PermissionError("娱乐开关需要管理员权限。")


def set_enabled(ctx, capability, value):
    require_group(ctx, admin=True)
    if capability not in CAPABILITIES + ("pack",) or type(value) is not bool:
        raise ValueError("用法：/娱乐设置 [pack|oaths|likes|poke true|false]")
    key = "entertainment.enabled" if capability == "pack" else "entertainment.{0}.enabled".format(capability)
    return behavior_policy.set_group_policy(ctx.group_id, key, value, source="entertainment_settings",
                                            reason="operator " + ctx.user_id)


def _connect():
    conn = sqlite3.connect(os.environ.get("ARTETA_DB_PATH", "arsenal_data.db"), timeout=SQLITE_TIMEOUT_SECONDS)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS entertainment_usage (
            usage_date TEXT NOT NULL, group_id TEXT NOT NULL, capability TEXT NOT NULL,
            success_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (usage_date, group_id, capability))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_likes (
            user_id TEXT NOT NULL, like_date TEXT NOT NULL, count INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, like_date))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS entertainment_like_holds (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, like_date TEXT NOT NULL,
            remaining INTEGER NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_entertainment_like_holds_user ON entertainment_like_holds(user_id,like_date)")
    except Exception:
        conn.close()
        raise
    return conn


def _record_usage(conn, group_id, capability, amount):
    if capability not in CAPABILITIES or type(amount) is not int or amount <= 0:
        raise ValueError("invalid usage counter")
    today = date.today()
    conn.execute("DELETE FROM entertainment_usage WHERE usage_date < ?", ((today - timedelta(days=USAGE_DAYS - 1)).isoformat(),))
    conn.execute("""INSERT INTO entertainment_usage (usage_date,group_id,capability,success_count)
        VALUES (?,?,?,?) ON CONFLICT(usage_date,group_id,capability)
        DO UPDATE SET success_count=MIN(?,success_count+excluded.success_count)""",
                 (today.isoformat(), str(group_id), capability, min(amount, MAX_USAGE_COUNT), MAX_USAGE_COUNT))
    conn.execute("""DELETE FROM entertainment_usage WHERE rowid IN (
        SELECT rowid FROM entertainment_usage ORDER BY usage_date DESC,rowid DESC LIMIT -1 OFFSET ?)""", (MAX_USAGE_ROWS,))


def record_usage(group_id, capability, amount=1):
    conn = _connect()
    try:
        with conn:
            _record_usage(conn, group_id, capability, amount)
    finally:
        conn.close()


def usage_counts(group_id):
    conn = _connect()
    try:
        rows = conn.execute("""SELECT capability,SUM(success_count) FROM entertainment_usage
            WHERE group_id=? AND usage_date>=? GROUP BY capability""",
                            (str(group_id), (date.today() - timedelta(days=USAGE_DAYS - 1)).isoformat())).fetchall()
        return {capability: int(count) for capability, count in rows}
    finally:
        conn.close()


def _reserve_likes(user_id, maximum, requested):
    conn = _connect()
    today = date.today().isoformat()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM entertainment_like_holds WHERE like_date<?", (today,))
            used = conn.execute("SELECT count FROM daily_likes WHERE user_id=? AND like_date=?", (user_id, today)).fetchone()
            held = conn.execute("SELECT COALESCE(SUM(remaining),0) FROM entertainment_like_holds WHERE user_id=? AND like_date=?", (user_id, today)).fetchone()[0]
            remaining = max(0, maximum - max(0, int(used[0] if used else 0)) - max(0, int(held)))
            amount = min(remaining, requested)
            token = uuid.uuid4().hex
            if amount:
                conn.execute("INSERT INTO entertainment_like_holds (id,user_id,like_date,remaining) VALUES (?,?,?,?)",
                             (token, user_id, today, amount))
            return token, today, amount
    finally:
        conn.close()


def _settle_like(token, user_id, like_date, group_id):
    conn = _connect()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO daily_likes (user_id,like_date,count) VALUES (?,?,1)
                ON CONFLICT(user_id,like_date) DO UPDATE SET count=count+1""", (user_id, like_date))
            conn.execute("UPDATE entertainment_like_holds SET remaining=remaining-1 WHERE id=?", (token,))
            _record_usage(conn, group_id, "likes", 1)
    finally:
        conn.close()


def _release_hold(token, uncertain=False):
    conn = _connect()
    try:
        with conn:
            if uncertain:
                conn.execute("UPDATE entertainment_like_holds SET remaining=MIN(remaining,1) WHERE id=?", (token,))
            else:
                conn.execute("DELETE FROM entertainment_like_holds WHERE id=?", (token,))
    finally:
        conn.close()


async def send_likes(ctx, user_id="", times=None):
    require_group(ctx)
    if not capability_enabled(ctx.group_id, "likes"):
        return disabled_message("likes")
    if not await effects_allowed(ctx):
        return "机器人电源、群静音或当前请求权限已阻止点赞。"
    if ctx.bot is None:
        return "当前没有可用 bot，无法点赞。"
    target = str(user_id or ctx.user_id)
    if not target.isascii() or not target.isdigit() or int(target) <= 0:
        return "点赞目标必须是个人 QQ 号。"
    vip = False
    try:
        info = await ctx.bot.call_api("get_group_member_info", group_id=int(ctx.group_id), user_id=int(target), no_cache=True)
        vip = info.get("is_vip") is True or int(info.get("vip_level") or 0) > 0 or info.get("role") in ("admin", "owner")
    except Exception:
        pass
    sender = getattr(ctx.event, "sender", None)
    if target == str(ctx.user_id) and str(getattr(sender, "user_id", "")) == target:
        vip = vip or getattr(sender, "role", "") in ("admin", "owner")
    maximum = MAX_VIP if vip else MAX_NORMAL
    requested = maximum if times is None else max(1, min(int(times), 10))
    try:
        token, like_date, amount = _reserve_likes(target, maximum, requested)
    except sqlite3.Error:
        return "点赞额度暂不可用，未发送点赞；请稍后重试。"
    if not amount:
        return "今天的名片赞额度已用完或有待确认请求（每日上限 {0}）。".format(maximum)
    liked = 0
    settled = 0
    uncertain = False
    error = ""
    try:
        for unused in range(amount):
            if not await effects_allowed(ctx):
                error = "开关、静音或当前请求权限已阻止剩余点赞"
                break
            uncertain = True
            if hasattr(ctx.bot, "send_like"):
                response = await ctx.bot.send_like(user_id=int(target))
            else:
                response = await ctx.bot.call_api("send_like", user_id=int(target), times=1)
            if _api_rejected(response) or isinstance(response, dict) and response.get("liked", 1) == 0:
                uncertain = False
                error = "协议未确认点赞成功"
                break
            liked += 1
            _settle_like(token, target, like_date, ctx.group_id)
            settled += 1
            uncertain = False
    except Exception:
        error = "协议或计数保存失败；未结算请求保留额度，不自动重试"
    finally:
        try:
            _release_hold(token, uncertain)
        except sqlite3.Error:
            error += "；预留额度释放失败，已有配额与预留证据保留，不自动重试"
    if liked != settled:
        return "QQ已确认点赞 {0} 次，其中已记账 {1} 次；未完全结算（每日上限 {2}）。{3}".format(liked, settled, maximum, error)
    return "已为 {0} 点赞 {1} 次（每日上限 {2}）。{3}".format(target, liked, maximum, error)


def _api_rejected(response):
    return response is False or isinstance(response, dict) and (
        response.get("status") == "failed" or response.get("retcode", 0) != 0)


async def effects_allowed(ctx):
    from plugins.arteta_mute import is_muted

    try:
        require_group(ctx)
        for key in ("effect_allowed", "send_allowed"):
            callback = (ctx.extra or {}).get(key)
            if callback is not None:
                result = callback() if callable(callback) else callback
                if not bool(await result if inspect.isawaitable(result) else result):
                    return False
        return is_bot_enabled() and not is_muted(str(ctx.group_id)) and capability_enabled(ctx.group_id, "likes")
    except Exception:
        return False


async def handle_poke(bot, raw, admin_qq, can_send):
    group_id = str(raw.get("group_id") or "")
    actor = str(raw.get("user_id") or "")
    target = str(raw.get("target_id") or "")
    if raw.get("sub_type") not in ("poke", "pat") or not group_id.isascii() or not group_id.isdigit() or int(group_id) <= 0 or not capability_enabled(group_id, "poke"):
        return False
    if actor == str(bot.self_id):
        return False
    if actor == str(admin_qq) and target != str(bot.self_id):
        recipient, text = target, "（满意地点头）这名球员展现了惊人的能量，我们在关注他。"
    elif target == str(bot.self_id):
        recipient, text = actor, "保持你的专注度！在场上你需要自主做出正确的决策！"
    else:
        return False
    if not recipient.isascii() or not recipient.isdigit() or int(recipient) <= 0:
        return False
    if not can_send() or not is_bot_enabled() or not capability_enabled(group_id, "poke"):
        return False
    response = await bot.send_group_msg(group_id=int(group_id), message=text)
    if _api_rejected(response):
        return False
    if not can_send() or not is_bot_enabled() or not capability_enabled(group_id, "poke"):
        return False
    response = await bot.call_api("group_poke", group_id=int(group_id), user_id=int(recipient))
    if _api_rejected(response):
        return False
    record_usage(group_id, "poke")
    return True

"""阿森纳周报：逐群订阅、草稿生成、知识库保存与当前群手动发布。"""

import nonebot
from nonebot import on_command, get_driver
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot_plugin_apscheduler import scheduler
import httpx
import asyncio
import logging
import os
import re
import tempfile
from contextlib import closing
from datetime import datetime
from urllib.parse import urlsplit
from dashboard.api.services.prompt_service import get_prompt
from plugins import arteta_reports as reports
from plugins.arteta_agent.tools.web.fetch import _fetch_url
from plugins.arteta_power import is_bot_enabled
from plugins.arteta_knowledge import clear_cache
from plugins.arteta_model_gateway import get_model_gateway

logger = logging.getLogger(__name__)

# --- 1. 配置 ---
driver = get_driver()
try:
    config = driver.config.model_dump()
except AttributeError:
    config = driver.config.dict()

MODEL_GATEWAY = get_model_gateway(config)
DEEPSEEK_API_KEY = MODEL_GATEWAY.api_key
DEEPSEEK_API_URL = MODEL_GATEWAY.chat_url
DEEPSEEK_MODEL = MODEL_GATEWAY.model
WEEKLY_NEWS_ENABLED = str(config.get("weekly_news_enabled", "true")).lower() in ("true", "1", "yes")
ADMIN_QQ = "2648955710"
KNOWLEDGE_BASE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "knowledge_base")

# --- 2. 新闻源配置 ---
SOURCES = {
    "bbc": {
        "url": "https://www.bbc.com/sport/football/teams/arsenal",
        "label": "BBC Sport",
    },
    "sky": {
        "url": "https://www.skysports.com/arsenal",
        "label": "Sky Sports",
    },
    "guardian": {
        "url": "https://www.theguardian.com/football/arsenal",
        "label": "The Guardian",
    },
}
ARTICLE_HOSTS = frozenset({
    "bbc.com", "www.bbc.com", "bbc.co.uk", "www.bbc.co.uk",
    "skysports.com", "www.skysports.com", "theguardian.com", "www.theguardian.com",
})

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml",
}

WEEKLY_PROMPT = """你是阿尔特塔，阿森纳主教练。请根据以下本周足球新闻，生成一份给球员看的更衣室周报。

要求：
1. 每条新闻用 [red]（阿森纳相关）或 [blue]（其他）标记
2. 每条新闻要包括你的点评和态度，不少于50字
3. 语气激情、直接、像在更衣室里讲话
4. 对阿森纳表现给出你的真实评价
5. 对争冠对手的动向也要有所点评
6. 首行用"本周要点"作为标题
7. 总篇幅不少于3段，每条新闻单独一行

本周新闻：
{articles}"""


# ===== 新闻抓取 =====

async def fetch_bbc_news() -> list:
    """抓取 BBC Sport Arsenal 页面，提取新闻标题和链接"""
    results = []
    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            resp = await client.get(SOURCES["bbc"]["url"], headers=HEADERS, follow_redirects=True)
            if resp.status_code != 200:
                logger.warning(f"[WeeklyNews] BBC 返回状态码 {resp.status_code}")
                return results

            html = resp.text
            # BBC 可能有多链接 URL
            articles = re.findall(
                r'<a[^>]*href="(https?://[^"]*bbc[^"]*)"[^>]*>(.*?)</a>',
                html, re.DOTALL
            ) + re.findall(
                r'<a[^>]*href="(/sport/football[^"]+)"[^>]*>(.*?)</a>',
                html, re.DOTALL
            )
            seen = set()
            for href, text in articles:
                title = re.sub(r'<[^>]+>', '', text).strip()
                title = re.sub(r'\s+', ' ', title)
                full_url = f"https://www.bbc.com{href}" if href.startswith("/") else href
                if title and len(title) > 15 and title not in seen:
                    seen.add(title)
                    results.append((title, full_url))

            logger.info(f"[WeeklyNews] BBC 源抓取到 {len(results)} 条新闻")
    except Exception as e:
        logger.warning(f"[WeeklyNews] BBC 抓取异常: {type(e).__name__}: {e}")

    return results


async def fetch_sky_news() -> list:
    """抓取 Sky Sports Arsenal 页面，提取新闻标题和链接"""
    results = []
    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            resp = await client.get(SOURCES["sky"]["url"], headers=HEADERS, follow_redirects=True)
            if resp.status_code != 200:
                logger.warning(f"[WeeklyNews] Sky 返回状态码 {resp.status_code}")
                return results

            html = resp.text
            articles = re.findall(r'<h3[^>]*>(.*?)</h3>', html, re.DOTALL)
            for a in articles:
                link = re.search(r'<a[^>]*href="(/football/news/[^"]+)"[^>]*>(.*?)</a>', a, re.DOTALL)
                if link:
                    title = re.sub(r'<[^>]+>', '', link.group(2)).strip()
                    title = re.sub(r'\s+', ' ', title)
                    href = link.group(1)
                    if title and len(title) > 15:
                        full_url = f"https://www.skysports.com{href}"
                        results.append((title, full_url))

            logger.info(f"[WeeklyNews] Sky 源抓取到 {len(results)} 条新闻")
    except Exception as e:
        logger.warning(f"[WeeklyNews] Sky 抓取异常: {type(e).__name__}: {e}")

    return results


def is_weekly_article_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname in ARTICLE_HOSTS
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


async def fetch_article_content(url: str) -> str:
    """打开新闻正文页，提取 <p> 标签文本，最多 500 字"""
    try:
        page = await _fetch_url(url, timeout_seconds=15.0, url_allowed=is_weekly_article_url)
        paragraphs = re.findall(r'<p>(.*?)</p>', page["text"], re.DOTALL)
        content = []
        total_len = 0
        for paragraph in paragraphs:
            text = re.sub(r'<[^>]+>', '', paragraph).strip()
            text = re.sub(r'\s+', ' ', text)
            if text and len(text) > 30:
                content.append(text)
                total_len += len(text)
                if total_len >= 500:
                    break
        return "\n".join(content)[:500]
    except Exception as e:
        logger.warning("[WeeklyNews] 正文抓取失败 (%s)", type(e).__name__)
        return ""


async def fetch_guardian_news() -> list:
    """抓取 The Guardian Arsenal 页面，提取新闻标题和链接"""
    results = []
    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            resp = await client.get(SOURCES["guardian"]["url"], headers=HEADERS, follow_redirects=True)
            if resp.status_code != 200:
                logger.warning(f"[WeeklyNews] Guardian 返回状态码 {resp.status_code}")
                return results

            html = resp.text
            articles = re.findall(
                r'<a[^>]*href="(/football/[0-9]+/[^"]+)"[^>]*>(.*?)</a>',
                html, re.DOTALL,
            )
            seen = set()
            for href, text in articles:
                title = re.sub(r'<[^>]+>', "", text).strip()
                title = re.sub(r"\s+", " ", title)
                full_url = f"https://www.theguardian.com{href}" if href.startswith("/") else href
                if title and len(title) > 15 and title not in seen:
                    seen.add(title)
                    results.append((title, full_url))

            logger.info(f"[WeeklyNews] Guardian 源抓取到 {len(results)} 条新闻")
    except Exception as e:
        logger.warning(f"[WeeklyNews] Guardian 抓取异常: {type(e).__name__}: {e}")

    return results


async def fetch_arsenal_news() -> list:
    """从所有源抓取新闻，去重合并，返回 Top 8"""
    bbc_task = fetch_bbc_news()
    sky_task = fetch_sky_news()
    guardian_task = fetch_guardian_news()
    bbc_results, sky_results, guardian_results = await asyncio.gather(
        bbc_task, sky_task, guardian_task, return_exceptions=True
    )

    if isinstance(bbc_results, Exception):
        bbc_results = []
    if isinstance(sky_results, Exception):
        sky_results = []
    if isinstance(guardian_results, Exception):
        guardian_results = []

    # 去重合并（标题前20字去重）
    seen_titles = set()
    merged = []
    for title, url in bbc_results + sky_results + guardian_results:
        key = title[:20]
        if key not in seen_titles:
            seen_titles.add(key)
            merged.append((title, url))

    # 按标题长度排序（长标题通常信息更丰富）
    merged.sort(key=lambda x: len(x[0]), reverse=True)
    top8 = merged[:8]
    logger.info(f"[WeeklyNews] 合并后 {len(merged)} 条，选取 Top {len(top8)}")
    return top8


# ===== LLM 周报生成 =====


def _clean_color_tags(text: str) -> str:
    """清理颜色标记：确保 [red]/[blue] 标签在单行内闭合，否则去除。"""
    result = []
    for line in text.split('\n'):
        for tag in ('red', 'blue'):
            pattern = r'\[/?{0}\]'.format(tag)
            depth = 0
            for marker in re.findall(pattern, line):
                depth += -1 if marker.startswith('[/') else 1
                if depth < 0:
                    break
            if depth != 0:
                line = re.sub(pattern, '', line)
        result.append(line)
    return '\n'.join(result)

async def generate_weekly_report(articles: list) -> str:
    """调用 DeepSeek 生成阿尔特塔风格周报"""
    if not articles or not DEEPSEEK_API_KEY or not is_bot_enabled():
        return ""

    articles = [(title, url) for title, url in articles if is_weekly_article_url(url)][:8]
    if not articles:
        return ""
    # 构建文章输入
    article_lines = []
    for i, (title, url) in enumerate(articles, 1):
        if not is_bot_enabled():
            return ""
        content = await fetch_article_content(url)
        article_lines.append(f"{i}. 【{title}】")
        if content:
            article_lines.append(f"   {content[:300]}")
        else:
            article_lines.append(f"   （正文获取失败）")
    articles_text = "\n".join(article_lines)

    prompt = get_prompt("weekly.report", WEEKLY_PROMPT, variables={"articles": articles_text})

    for attempt in range(2):
        if not is_bot_enabled():
            return ""
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    DEEPSEEK_API_URL,
                    headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
                    json={
                        "model": DEEPSEEK_MODEL,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.7,
                        "max_tokens": 2500,
                    },
                )
                if not is_bot_enabled():
                    return ""
                if resp.status_code == 200:
                    report = resp.json()["choices"][0]["message"]["content"].strip()
                    report = _clean_color_tags(report)
                    logger.info(f"[WeeklyNews] LLM 周报生成成功")
                    return report
                else:
                    logger.warning(f"[WeeklyNews] API 失败 (尝试 {attempt+1}/2): {resp.status_code}")
                    if attempt == 0:
                        await asyncio.sleep(3)
        except Exception as e:
            logger.warning(f"[WeeklyNews] API 异常 (尝试 {attempt+1}/2): {e}")
            if attempt == 0:
                await asyncio.sleep(3)

    return ""


# ===== 知识库注入 =====

def save_to_knowledge_base(draft: reports.ReportDraft) -> bool:
    """将周报写入 knowledge_base/weekly-news.md"""
    if not draft.body:
        return False
    temporary_path = None
    try:
        year, week_num, _ = draft.started_at.isocalendar()
        content = (
            f"# 阿森纳周报 ({year}年第{week_num}周)\n\n"
            f"> 生成时间：{draft.started_at.isoformat()}\n\n"
            f"## 本周新闻\n{draft.body}\n"
        )
        os.makedirs(KNOWLEDGE_BASE_DIR, exist_ok=True)
        path = os.path.join(KNOWLEDGE_BASE_DIR, "weekly-news.md")
        with closing(reports._draft_connection(timeout=0)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as previous:
                    for _ in range(3):
                        line = previous.readline()
                        if line.startswith("> 生成时间："):
                            previous_run = datetime.fromisoformat(line.split("：", 1)[1].strip())
                            if previous_run >= draft.started_at:
                                return previous_run == draft.started_at and previous.read() == "\n## 本周新闻\n" + draft.body + "\n"
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=KNOWLEDGE_BASE_DIR,
                                             prefix=".weekly-news-", suffix=".tmp", delete=False) as target:
                temporary_path = target.name
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        logger.info(f"[WeeklyNews] 已更新知识库 {path}")
        return True
    except Exception as e:
        logger.error(f"[WeeklyNews] 知识库写入失败: {e}")
        return False
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


class WeeklyKnowledgePublication:
    def __init__(self, draft):
        self.draft = draft
        self.saved = False
        self.failed = False

    def __call__(self):
        if not self.saved:
            self.saved = save_to_knowledge_base(self.draft)
            self.failed = not self.saved
            if self.failed:
                raise ValueError("weekly knowledge publication failed or draft is stale")
            clear_cache()


# ===== 群发布 =====

async def publish_to_groups(report: str, group_ids: list = None, ctx=None, routes=None, *, report_date=None, before_send=None):
    """Compatibility adapter: scheduled subscriptions or an authorized current group."""
    if not report or not is_bot_enabled():
        return 0
    if ctx is not None:
        reports.require_current_group(ctx, admin=True)
        if group_ids is None or {str(group) for group in group_ids} != {str(ctx.group_id)}:
            raise PermissionError("manual weekly publication is current-group-only")
        routes = {str(ctx.group_id): ctx.bot}
    elif routes is None:
        routes = await reports.member_routes(nonebot.get_bots())
    targets = set(str(group) for group in group_ids) if group_ids is not None else set(routes)
    sent = 0
    for group_id, bot in routes.items():
        if group_id not in targets:
            continue
        try:
            if await reports.send_report(
                bot, group_id, "weekly", reports.format_report("weekly", report, report_date),
                ctx=ctx, before_send=before_send,
            ):
                sent += 1
        except Exception as exc:
            logger.warning(f"[WeeklyNews] 群 {group_id} 发送失败，停止该群且不重发: {exc}")
    return sent


async def generate_weekly_draft(group_id):
    started_at = datetime.now()
    if not is_bot_enabled():
        return None
    articles = await fetch_arsenal_news()
    if not articles or not is_bot_enabled():
        return None
    report = await generate_weekly_report(articles)
    if not report or not is_bot_enabled():
        return None
    draft = reports.ReportDraft(report, started_at)
    return draft if reports.save_report_drafts([group_id], "weekly", draft) else None


# ===== 定时任务 =====

@scheduler.scheduled_job(
    "cron", day_of_week="mon", hour=9, minute=0, id="weekly_news", misfire_grace_time=300
)
async def weekly_news_job():
    if not WEEKLY_NEWS_ENABLED:
        logger.info("[WeeklyNews] 周报功能已禁用")
        return
    if not is_bot_enabled():
        logger.info("[WeeklyNews] 机器人电源已关闭，跳过")
        return

    started_at = datetime.now()
    routes = await reports.member_routes(nonebot.get_bots())
    targets = {}
    for group, bot in routes.items():
        if (await reports.report_io(reports.report_settings, group, "weekly"))["subscribed"]:
            targets[group] = bot
    if not targets or not is_bot_enabled():
        return
    articles = await fetch_arsenal_news()
    if not articles or not is_bot_enabled():
        return
    report = await generate_weekly_report(articles)
    if not report or not is_bot_enabled():
        return
    subscribed = [group for group in targets
                  if (await reports.report_io(reports.report_settings, group, "weekly"))["subscribed"]]
    if not subscribed or not is_bot_enabled():
        return
    draft = reports.ReportDraft(report, started_at)
    saved = reports.save_report_drafts(subscribed, "weekly", draft)
    eligible_routes = {group: bot for group, bot in targets.items() if group in saved}
    await publish_to_groups(
        report, routes=eligible_routes, report_date=started_at.date(), before_send=WeeklyKnowledgePublication(draft),
    )


# ===== 手动触发命令 =====

weekly_cmd = on_command("周报", aliases={"weekly", "weeklynews"}, priority=5, block=True)


@weekly_cmd.handle()
async def handle_weekly_manual(bot: Bot, event: GroupMessageEvent, args=CommandArg()):
    ctx = reports.report_context(bot, event, ADMIN_QQ)
    try:
        reports.require_current_group(ctx, admin=True)
    except PermissionError:
        await weekly_cmd.finish("只有教练组可以手动发布周报！")
        return
    if not is_bot_enabled():
        await weekly_cmd.finish("机器人电源已关闭。")
        return
    action = args.extract_plain_text().strip()
    if action not in ("", "草稿", "发布"):
        await weekly_cmd.finish("用法：/周报 [草稿|发布]；发布只发送本群已保存的草稿。")
        return
    try:
        draft = reports.get_report_draft(ctx.group_id, "weekly") if action == "发布" else await generate_weekly_draft(ctx.group_id)
        if not draft:
            text = "没有可发布的周报草稿，或新闻/生成失败。"
        elif action == "草稿":
            text = "周报草稿已保存，未发布；可用 /周报 发布。"
        else:
            knowledge = WeeklyKnowledgePublication(draft)
            sent = await publish_to_groups(
                draft.body, group_ids=[ctx.group_id], ctx=ctx, report_date=draft.started_at.date(), before_send=knowledge,
            )
            if sent:
                text = "周报已发布到本群，知识库已更新。"
            elif knowledge.failed:
                text = "知识库更新失败或草稿已过期，草稿已保留，未发布。"
            else:
                text = "发布已停止或失败，草稿已保留。"
    except Exception:
        logger.exception("[WeeklyNews] 手动报告失败")
        text = "周报生成或发布失败，已保存的草稿仍可用；请检查日志。"
    await weekly_cmd.finish(text)

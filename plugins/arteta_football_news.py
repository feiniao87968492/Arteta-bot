"""Global football news sync and vector search."""

import asyncio
import html
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from nonebot import get_driver, on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.params import CommandArg
from nonebot_plugin_apscheduler import scheduler

from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore as BaseFootballNewsSQLiteStore
from plugins.arteta_football_intelligence.storage import build_content_hash, normalize_title
from plugins.arteta_football_intelligence.config import FOOTBALL_NEWS_RETENTION_DAYS, load_settings, storage_paths
from plugins.arteta_football_intelligence.vector_index import (
    FootballNewsChromaStore as BaseFootballNewsChromaStore,
)
from plugins.arteta_football_intelligence.scheduler import format_sync_status
from plugins.arteta_football_intelligence.sync_service import FootballSyncService, SyncResult

logger = logging.getLogger(__name__)

REPO_ROOT = os.path.dirname(os.path.dirname(__file__))
DB_PATH, CHROMA_DB_DIR = storage_paths()
COLLECTION_NAME = "football_news"
RETENTION_DAYS = FOOTBALL_NEWS_RETENTION_DAYS
SEARCH_DEFAULT_DAYS = 14
SEARCH_MAX_DAYS = FOOTBALL_NEWS_RETENTION_DAYS
ADMIN_QQ = "2648955710"

try:
    _config = get_driver().config
    try:
        _config_dict = _config.model_dump()
    except AttributeError:
        _config_dict = _config.dict()
except Exception:
    _config_dict = {}

FOOTBALL_NEWS_ENABLED = str(_config_dict.get("football_news_enabled", "true")).lower() in ("true", "1", "yes")

CATEGORY_QUOTAS = {
    "premier_league": 12,
    "champions_league": 6,
    "laliga": 4,
    "serie_a": 4,
    "bundesliga": 4,
    "ligue1": 4,
    "chinese_super_league": 6,
    "other": 4,
}

NEWS_SOURCES = [
    {
        "name": "新浪体育-英超",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/england/",
        "base_url": "https://sports.sina.com.cn",
        "category": "premier_league",
        "max_items": 12,
    },
    {
        "name": "网易体育-英超",
        "source": "网易体育",
        "url": "https://sports.163.com/yc/",
        "base_url": "https://sports.163.com",
        "category": "premier_league",
        "max_items": 12,
    },
    {
        "name": "新浪体育-欧冠",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/championsleague/",
        "base_url": "https://sports.sina.com.cn",
        "category": "champions_league",
        "max_items": 6,
    },
    {
        "name": "新浪体育-西甲",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/spain/",
        "base_url": "https://sports.sina.com.cn",
        "category": "laliga",
        "max_items": 4,
    },
    {
        "name": "新浪体育-意甲",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/italy/",
        "base_url": "https://sports.sina.com.cn",
        "category": "serie_a",
        "max_items": 4,
    },
    {
        "name": "新浪体育-德甲",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/germany/",
        "base_url": "https://sports.sina.com.cn",
        "category": "bundesliga",
        "max_items": 4,
    },
    {
        "name": "新浪体育-法甲",
        "source": "新浪体育",
        "url": "https://sports.sina.com.cn/global/france/",
        "base_url": "https://sports.sina.com.cn",
        "category": "ligue1",
        "max_items": 4,
    },
    {
        "name": "网易体育-国际足球",
        "source": "网易体育",
        "url": "https://sports.163.com/world/",
        "base_url": "https://sports.163.com",
        "category": "other",
        "max_items": 10,
    },
    {
        "name": "网易体育-中超",
        "source": "网易体育",
        "url": "https://sports.163.com/china/",
        "base_url": "https://sports.163.com",
        "category": "chinese_super_league",
        "max_items": 8,
    },
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml",
}


@dataclass
class NewsItem:
    title: str
    url: str
    source: str
    category: str
    summary: str
    published_at: int
    fetched_at: int
    content_hash: str = ""

    def with_hash(self):
        if self.content_hash:
            return self
        return NewsItem(
            title=self.title,
            url=self.url,
            source=self.source,
            category=self.category,
            summary=self.summary,
            published_at=self.published_at,
            fetched_at=self.fetched_at,
            content_hash=build_content_hash(self.title, self.source),
        )


def clean_text(text: str) -> str:
    value = html.unescape(text or "")
    value = re.sub(r"<[^>]+>", "", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def extract_link_title(raw_html: str) -> str:
    candidates = [raw_html or ""]
    for attr in ("alt", "title"):
        for match in re.finditer(r'%s=["\']([^"\']+)["\']' % attr, raw_html or "", re.I):
            candidates.append(match.group(1))
    for candidate in candidates:
        title = normalize_title(candidate)
        if title:
            return title
    return ""


def absolutize_url(url: str, base_url: str) -> str:
    value = html.unescape(url or "").strip()
    if value.startswith("http://") or value.startswith("https://"):
        return value
    if value.startswith("//"):
        return "https:" + value
    if value.startswith("/"):
        return base_url.rstrip("/") + value
    return base_url.rstrip("/") + "/" + value


def decode_html_response(content: bytes, content_type: str = "") -> str:
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    encodings = []
    if match:
        encodings.append(match.group(1))
    encodings.extend(["utf-8", "gb18030", "gbk"])
    for encoding in encodings:
        try:
            return content.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("utf-8", errors="replace")


def is_fresh_url(url: str, fetched_at: int) -> bool:
    current_year = datetime.fromtimestamp(fetched_at).year
    patterns = [
        r"/(20\d{2})[-/](\d{1,2})[-/](\d{1,2})/",
        r"/(20\d{2})(\d{2})(\d{2})/",
        r"/(20\d{2})-\d{2}-\d{2}/",
        r"doc-[^/]*(20\d{2})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return int(match.group(1)) >= current_year - 1
    return True


def is_relevant_news_link(title: str, url: str, category: str, fetched_at: Optional[int] = None) -> bool:
    lowered_url = (url or "").lower()
    if any(marker in lowered_url for marker in ("open.163.com", "mail.163.com", "sitemap.163.com", "reg1.vip.163.com", "epay.163.com", "globalpay.163.com", "<%", "#", "javascript:", "mailto:")):
        return False
    if fetched_at is not None and not is_fresh_url(lowered_url, fetched_at):
        return False
    if re.search(r"sohu\.com/(a|picture)/", lowered_url):
        return False
    category_keywords = {
        "premier_league": ["英超", "阿森纳", "曼城", "曼联", "利物浦", "切尔西", "热刺"],
        "champions_league": ["欧冠", "冠军联赛", "冠军杯", "欧联", "欧战", "梅西", "C罗", "皇马", "巴萨"],
        "laliga": ["西甲", "皇马", "巴萨", "马竞"],
        "serie_a": ["意甲", "国米", "米兰", "尤文", "罗马", "那不勒斯"],
        "bundesliga": ["德甲", "拜仁", "多特", "勒沃库森"],
        "ligue1": ["法甲", "巴黎", "马赛", "里昂", "摩纳哥"],
        "chinese_super_league": ["中超", "国安", "申花", "海港", "泰山", "蓉城", "浙江队", "三镇"],
    }
    keywords = category_keywords.get(category)
    if not keywords:
        return True
    return any(keyword in title for keyword in keywords)


def parse_source_html(html_text: str, base_url: str, source: str, category: str,
                      fetched_at: int, max_items: int) -> List[NewsItem]:
    if max_items <= 0:
        return []
    matches = re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text or "", re.I | re.S)
    items = []
    seen = set()
    for match in matches:
        href, raw_title = match.groups()
        title = extract_link_title(raw_title)
        if len(title) < 6:
            continue
        url = absolutize_url(href, base_url)
        if not url.startswith("http") or not is_relevant_news_link(title, url, category, fetched_at):
            continue
        key = url
        if key in seen:
            continue
        seen.add(key)
        summary = "%s 来自 %s。" % (title, source)
        item = NewsItem(
            title=title,
            url=url,
            source=source,
            category=category,
            summary=summary,
            published_at=fetched_at,
            fetched_at=fetched_at,
        ).with_hash()
        items.append(item)
        if len(items) >= max_items:
            break
    return items


def apply_category_quotas(items: List[NewsItem], quotas: Dict[str, int]) -> List[NewsItem]:
    counts = {}
    selected = []
    for item in items:
        limit = quotas.get(item.category, quotas.get("other", 4))
        current = counts.get(item.category, 0)
        if current >= limit:
            continue
        selected.append(item)
        counts[item.category] = current + 1
    return selected


def build_item_document(item: NewsItem) -> str:
    published = datetime.fromtimestamp(item.published_at).strftime("%Y-%m-%d %H:%M")
    fetched = datetime.fromtimestamp(item.fetched_at).strftime("%Y-%m-%d %H:%M")
    summary = item.summary or "%s 来自 %s。" % (item.title, item.source)
    return "\n".join([
        "Category: %s" % item.category,
        "Source: %s" % item.source,
        "Title: %s" % item.title,
        "Summary: %s" % summary,
        "URL: %s" % item.url,
        "Published At: %s" % published,
        "Fetched At: %s" % fetched,
    ])


def build_digest_document(items: List[NewsItem], fetched_at: int) -> str:
    date_text = datetime.fromtimestamp(fetched_at).strftime("%Y-%m-%d %H:%M")
    grouped = {}
    for item in items:
        grouped.setdefault(item.category, []).append(item)
    lines = ["Daily Football News Digest", "Fetched At: %s" % date_text]
    for category in sorted(grouped.keys()):
        lines.append("")
        lines.append("## %s" % category)
        for item in grouped[category]:
            summary = item.summary or "%s 来自 %s。" % (item.title, item.source)
            lines.append("- %s｜%s｜%s" % (item.title, item.source, summary[:160]))
    return "\n".join(lines)


class FootballNewsSQLiteStore(BaseFootballNewsSQLiteStore):
    def __init__(self, db_path: str):
        super(FootballNewsSQLiteStore, self).__init__(db_path, retention_days=RETENTION_DAYS)


class FootballNewsChromaStore(BaseFootballNewsChromaStore):
    def __init__(self, chroma_dir: str = CHROMA_DB_DIR, collection=None):
        super(FootballNewsChromaStore, self).__init__(
            chroma_dir=chroma_dir,
            collection=collection,
            collection_name=COLLECTION_NAME,
            retention_days=RETENTION_DAYS,
        )


async def fetch_source_html(source: Dict[str, object]) -> str:
    import httpx
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        resp = await client.get(str(source["url"]), headers=HEADERS, follow_redirects=True)
        if resp.status_code != 200:
            raise RuntimeError("%s returned HTTP %s" % (source.get("name"), resp.status_code))
        return decode_html_response(resp.content, resp.headers.get("content-type", ""))


async def sync_football_news(sources: List[Dict[str, object]], sqlite_store: FootballNewsSQLiteStore,
                             chroma_store: FootballNewsChromaStore, fetcher=fetch_source_html,
                             now: Optional[int] = None) -> SyncResult:
    service = build_sync_service(sources, sqlite_store, chroma_store, fetcher)
    return await service.run_sync(now=now)


def build_sync_service(sources, sqlite_store, chroma_store, fetcher=fetch_source_html):
    async def discover(source, request, fetched_at):
        items = parse_source_html(
            html_text=await fetcher(source),
            base_url=str(source["base_url"]),
            source=str(source["source"]),
            category=str(source["category"]),
            fetched_at=fetched_at,
            max_items=min(int(source.get("max_items", 10)), request.max_candidates),
        )
        if not items:
            raise RuntimeError("portal returned no parseable football news")
        return items

    return FootballSyncService(
        sqlite_store, chroma_store, sources, discover,
        select_items=lambda items: apply_category_quotas(items, CATEGORY_QUOTAS),
        retention_days=RETENTION_DAYS, write_digest=True,
        max_candidates=load_settings().max_candidates,
    )


def get_default_stores() -> Tuple[FootballNewsSQLiteStore, FootballNewsChromaStore]:
    sqlite_store = FootballNewsSQLiteStore(DB_PATH)
    sqlite_store.initialize()
    chroma_store = FootballNewsChromaStore(CHROMA_DB_DIR)
    chroma_store.initialize()
    return sqlite_store, chroma_store


def get_default_sqlite_store() -> FootballNewsSQLiteStore:
    with _default_sqlite_store_lock:
        sqlite_store = FootballNewsSQLiteStore(DB_PATH)
        sqlite_store.initialize()
        return sqlite_store


_default_sync_service = None
_default_sqlite_store_lock = threading.Lock()
_default_sync_service_lock = threading.Lock()


def get_default_sync_service() -> FootballSyncService:
    global _default_sync_service
    with _default_sync_service_lock:
        if _default_sync_service is None:
            sqlite_store = get_default_sqlite_store()
            chroma_store = FootballNewsChromaStore(CHROMA_DB_DIR)
            _default_sync_service = build_sync_service(NEWS_SOURCES, sqlite_store, chroma_store)
        return _default_sync_service


async def run_default_sync(job_type: str = "manual") -> SyncResult:
    service = await asyncio.get_running_loop().run_in_executor(None, get_default_sync_service)
    return await service.run_sync(job_type)


def get_football_intelligence_status_text() -> str:
    sqlite_store = get_default_sqlite_store()
    return format_sync_status(sqlite_store)


MAINTENANCE_ACTIONS = {
    "status": "status", "状态": "status",
    "retry": "retry", "重试": "retry",
    "rebuild": "rebuild", "重建": "rebuild",
}
MAINTENANCE_USAGE = "用法：足球情报维护 status|retry|rebuild（状态/重试/重建）"


class MaintenancePermissionError(PermissionError):
    pass


class MaintenanceActionError(ValueError):
    pass


async def run_authenticated_football_maintenance(action: str, user_id: str) -> str:
    if str(user_id) != ADMIN_QQ:
        raise MaintenancePermissionError("只有教练组可以维护足球情报。")
    validated_action = MAINTENANCE_ACTIONS.get(str(action).strip().lower())
    if validated_action is None:
        raise MaintenanceActionError(MAINTENANCE_USAGE)
    if validated_action == "status":
        return await asyncio.get_running_loop().run_in_executor(None, get_football_intelligence_status_text)
    service = await asyncio.get_running_loop().run_in_executor(None, get_default_sync_service)
    result = await service.maintain_index(validated_action)
    if result is None:
        return "足球情报同步或维护正在运行，请稍后重试。"
    errors = list(result.get("errors", [])) + list(result.get("digest_errors", []))
    detail = "\n诊断：" + "; ".join(errors[:5]) if errors else ""
    if validated_action == "retry":
        return "足球新闻索引重试完成：尝试 {attempted}，修复 {repaired}，失败 {failed}".format(**result) + detail
    return "足球新闻索引重建完成：尝试 {attempted}，重建 {rebuilt}，失败 {failed}".format(**result) + detail


run_football_maintenance = run_authenticated_football_maintenance


async def retry_football_news_index(user_id: str = "") -> str:
    return await run_football_maintenance("retry", user_id)


async def rebuild_football_news_index(user_id: str = "") -> str:
    return await run_football_maintenance("rebuild", user_id)


def format_sync_result(result: SyncResult) -> str:
    lines = [
        "足球情报同步%s" % ("完成" if result.run is None else {
            "success": "完成", "partial": "部分完成", "failed": "失败", "skipped": "跳过（已有任务运行）",
        }.get(result.run.status, result.run.status)),
        "源：%s/%s 成功" % (result.sources_succeeded, result.sources_attempted),
        "新增：%s 条" % result.inserted_items,
        "重复：%s 条" % result.duplicate_items,
        "总览：%s" % ("已写入" if result.digest_written else "未写入"),
        "清理：%s 条" % result.cleanup_deleted,
    ]
    if result.cleanup_warning:
        lines.append("清理警告：%s" % result.cleanup_warning)
    if result.failed_index_items:
        lines.append("索引失败：%s 条；可用「足球情报维护 retry」修复。" % result.failed_index_items)
    if result.digest_warning:
        lines.append("总览写入失败；原始新闻已保存在 SQLite。")
    if result.run and result.run.failed_source_count:
        lines.append("失败来源：%s 个" % result.run.failed_source_count)
    return "\n".join(lines)


@scheduler.scheduled_job("cron", hour=3, minute=30, id="football_news_morning", misfire_grace_time=300)
async def football_news_morning_job():
    if not FOOTBALL_NEWS_ENABLED:
        logger.info("[FootballNews] football news sync disabled")
        return
    result = await run_default_sync("morning")
    logger.info("[FootballNews] morning sync finished: %s", format_sync_result(result).replace("\n", " | "))


@scheduler.scheduled_job("cron", hour=18, minute=30, id="football_news_evening", misfire_grace_time=300)
async def football_news_evening_job():
    if not FOOTBALL_NEWS_ENABLED:
        logger.info("[FootballNews] football news sync disabled")
        return
    result = await run_default_sync("evening")
    logger.info("[FootballNews] evening sync finished: %s", format_sync_result(result).replace("\n", " | "))


sync_football_intelligence_cmd = on_command(
    "同步足球情报",
    aliases={"刷新情报", "刷新足球新闻", "足球新闻刷新", "/同步足球情报"},
    priority=5, block=True,
)
refresh_football_news_cmd = sync_football_intelligence_cmd
football_maintenance_cmd = on_command("足球情报维护", priority=5, block=True)
football_intelligence_status_cmd = on_command("足球情报同步状态", aliases={"/足球情报同步状态"}, priority=5, block=True)
retry_football_index_cmd = on_command("重试足球索引", aliases={"/重试足球索引"}, priority=5, block=True)
rebuild_football_index_cmd = on_command("重建足球新闻索引", aliases={"/重建足球新闻索引"}, priority=5, block=True)


@sync_football_intelligence_cmd.handle()
async def handle_sync_football_intelligence(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    user_id = event.get_user_id()
    if str(user_id) != ADMIN_QQ:
        await sync_football_intelligence_cmd.finish("只有教练组可以同步足球情报。")
        return
    if args.extract_plain_text().strip():
        await sync_football_intelligence_cmd.finish("同步足球情报不接受参数；维护请使用「足球情报维护 status|retry|rebuild」。")
        return
    await sync_football_intelligence_cmd.send("开始同步足球情报，请稍候...")
    try:
        result = await run_default_sync()
    except Exception as exc:
        logger.warning("[FootballNews] manual intelligence sync failed cause=%s", type(exc).__name__)
        await sync_football_intelligence_cmd.finish("足球情报同步失败，请检查日志。")
        return
    await sync_football_intelligence_cmd.finish(format_sync_result(result))


handle_refresh_football_news = handle_sync_football_intelligence


async def finish_maintenance_action(matcher, event, action):
    try:
        message = await run_football_maintenance(action, event.get_user_id())
    except (MaintenancePermissionError, MaintenanceActionError) as exc:
        message = str(exc)
    except Exception as exc:
        logger.warning("[FootballNews] maintenance failed cause=%s", type(exc).__name__)
        message = "足球情报维护失败，请检查日志；SQLite 原始数据保留。"
    await matcher.finish(message)


@football_maintenance_cmd.handle()
async def handle_football_maintenance(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    await finish_maintenance_action(football_maintenance_cmd, event, args.extract_plain_text())


@football_intelligence_status_cmd.handle()
async def handle_football_intelligence_status(bot: Bot, event: GroupMessageEvent):
    await finish_maintenance_action(football_intelligence_status_cmd, event, "status")


@retry_football_index_cmd.handle()
async def handle_retry_football_index(bot: Bot, event: GroupMessageEvent):
    await finish_maintenance_action(retry_football_index_cmd, event, "retry")


@rebuild_football_index_cmd.handle()
async def handle_rebuild_football_index(bot: Bot, event: GroupMessageEvent):
    await finish_maintenance_action(rebuild_football_index_cmd, event, "rebuild")

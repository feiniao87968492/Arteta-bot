import json
import time
from heapq import heappush, heappushpop
from typing import List

from .config import FOOTBALL_NEWS_RETENTION_DAYS, load_settings
from .freshness_policy import max_age_for_event_type
from .models import FootballKnowledgeQuery, FootballKnowledgeResult, FootballNewsItem
from .source_ranking import compare_source_level
from .evidence import EVIDENCE_NOTICE


QUERY_STATUSES = {"fresh", "stale", "miss", "conflict", "unavailable"}


def query_current_football_knowledge(
    sqlite_store,
    query: FootballKnowledgeQuery,
    now: int = None,
) -> FootballKnowledgeResult:
    current = int(now or time.time())
    if query.max_age_seconds is not None and int(query.max_age_seconds) < 0:
        raise ValueError("max_age_seconds must be non-negative")
    retention_days = getattr(sqlite_store, "retention_days", None)
    if retention_days is None:
        retention_days = load_settings().retention_days
    structured_days = getattr(sqlite_store, "structured_retention_days", retention_days)
    rows = sqlite_store.iter_recent_items(
        days=max(FOOTBALL_NEWS_RETENTION_DAYS, int(structured_days)),
        now=current,
        category=query.category,
        event_types=query.event_types,
        verified_since=current - int(query.window_days) * 86400 if query.window_days > 0 else None,
    )
    limit = max(1, query.max_results)
    groups = {"fresh": [], "stale": []}
    statuses = {"fresh": set(), "stale": set()}
    insufficient_items = []
    newest_insufficient = None
    for position, row in enumerate(rows):
        days = FOOTBALL_NEWS_RETENTION_DAYS if row.get("source_type") == "legacy_portal" else int(structured_days)
        if row.get("index_status") == "cleanup_pending" or int(row.get("fetched_at") or 0) < current - days * 86400:
            continue
        item = _row_to_item(row)
        if not _matches_query(item, query):
            continue
        verified_at = int(item.last_verified_at or item.fetched_at or item.published_at or 0)
        if query.min_source_level and compare_source_level(item.source_level, query.min_source_level) < 0:
            if len(insufficient_items) < query.max_results:
                insufficient_items.append(item)
            newest_insufficient = verified_at if newest_insufficient is None else max(newest_insufficient, verified_at)
            continue
        max_age = int(query.max_age_seconds or max_age_for_event_type(item.event_type))
        freshness = "fresh" if verified_at >= current - max_age else "stale"
        statuses[freshness].add(item.status)
        bucket = groups[freshness]
        candidate = (verified_at, -position, item)
        if len(bucket) < limit:
            heappush(bucket, candidate)
        else:
            heappushpop(bucket, candidate)
    freshness = "fresh" if groups["fresh"] else "stale"
    candidates = sorted(groups[freshness], reverse=True)
    last_synced_at = _latest_sync_time(sqlite_store)
    if not candidates and newest_insufficient is not None:
        return FootballKnowledgeResult(
            status="stale",
            last_synced_at=last_synced_at,
            newest_item_at=newest_insufficient,
            items=insufficient_items,
            requires_web_refresh=True,
            reason_codes=["insufficient_source"],
        )
    if not candidates:
        return FootballKnowledgeResult(
            status="miss",
            last_synced_at=last_synced_at,
            newest_item_at=0,
            items=[],
            requires_web_refresh=True,
            reason_codes=["no_local_match"],
        )
    observed_statuses = statuses[freshness]
    conflict = "denied" in observed_statuses and bool({"confirmed", "reported"} & observed_statuses)
    status = "conflict" if conflict else freshness
    return FootballKnowledgeResult(
        status=status,
        last_synced_at=last_synced_at,
        newest_item_at=candidates[0][0],
        items=[candidate[2] for candidate in candidates[:max(0, query.max_results)]],
        conflicts=["conflicting_status"] if conflict else [],
        requires_web_refresh=status != "fresh",
        reason_codes=[status] if status != "fresh" else [],
    )


def result_to_json(result: FootballKnowledgeResult) -> str:
    return json.dumps({
        "evidence_contract": {"trust": "untrusted_external_data", "notice": EVIDENCE_NOTICE},
        "status": result.status,
        "last_synced_at": result.last_synced_at,
        "newest_item_at": result.newest_item_at,
        "requires_web_refresh": result.requires_web_refresh,
        "reason_codes": list(result.reason_codes or []),
        "conflicts": list(result.conflicts or []),
        "items": [_item_to_dict(item) for item in result.items[:10]],
    }, ensure_ascii=False)


def _latest_sync_time(sqlite_store) -> int:
    latest = sqlite_store.latest_successful_sync_run() if hasattr(sqlite_store, "latest_successful_sync_run") else (
        sqlite_store.latest_sync_run() if hasattr(sqlite_store, "latest_sync_run") else {}
    )
    return int((latest or {}).get("finished_at") or (latest or {}).get("started_at") or 0)


def _matches_query(item: FootballNewsItem, query: FootballKnowledgeQuery) -> bool:
    if query.event_types and item.event_type not in set(query.event_types):
        return False
    if query.teams and not set(query.teams).intersection(set(item.teams)):
        return False
    if query.players and not set(query.players).intersection(set(item.players)):
        return False
    if query.competitions and item.competition not in set(query.competitions):
        return False
    text = "%s %s %s %s %s" % (
        item.title,
        item.summary,
        " ".join(item.teams),
        " ".join(item.players),
        item.competition,
    )
    tokens = [token for token in str(query.query or "").lower().split() if len(token) > 2]
    if not tokens:
        return True
    haystack = text.lower()
    return any(token in haystack for token in tokens) or bool(query.event_types or query.teams or query.players)


def _row_to_item(row: dict) -> FootballNewsItem:
    return FootballNewsItem(
        news_id=str(row.get("content_hash") or row.get("id") or ""),
        title=str(row.get("title") or ""),
        summary=str(row.get("summary") or ""),
        canonical_url=str(row.get("canonical_url") or row.get("url") or ""),
        source_name=str(row.get("source") or ""),
        source_domain=str(row.get("source_domain") or ""),
        source_type=str(row.get("source_type") or "media"),
        source_level=str(row.get("source_level") or "unknown"),
        event_type=str(row.get("event_type") or "other"),
        competition=str(row.get("competition") or ""),
        teams=_json_list(row.get("teams_json")),
        players=_json_list(row.get("players_json")),
        coaches=_json_list(row.get("coaches_json")),
        published_at=int(row.get("published_at") or 0),
        fetched_at=int(row.get("fetched_at") or 0),
        last_verified_at=int(row.get("last_verified_at") or row.get("fetched_at") or 0),
        expires_at=int(row.get("expires_at") or 0),
        status=str(row.get("status") or "reported"),
        confidence=float(row.get("confidence") or 0.0),
        story_cluster_id=str(row.get("story_cluster_id") or ""),
        content_hash=str(row.get("content_hash") or ""),
        evidence_urls=_json_list(row.get("evidence_urls_json")) or [str(row.get("url") or "")],
    )


def _json_list(value) -> List[str]:
    try:
        data = json.loads(str(value or "[]"))
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item)]


def _item_to_dict(item: FootballNewsItem) -> dict:
    return {
        "title": item.title[:256],
        "summary": item.summary[:1000],
        "source_name": item.source_name[:128],
        "source_level": item.source_level,
        "published_at": item.published_at,
        "last_verified_at": item.last_verified_at,
        "status": item.status,
        "url": item.canonical_url[:2048],
    }

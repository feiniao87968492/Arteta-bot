from pathlib import Path

import pytest

from plugins.arteta_football_intelligence.config import FOOTBALL_NEWS_RETENTION_DAYS
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery, FootballNewsItem
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore
from plugins.arteta_football_intelligence.vector_index import build_item_chroma_id


def _store_with_item(tmp_path, fetched_at=1780000000, event_type="injury", source_level="official", source_type="official_site", retention_days=None):
    store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"), retention_days=retention_days)
    store.initialize()
    item = FootballNewsItem(
        news_id="news-1",
        title="Arsenal confirm Saka injury update",
        summary="Bukayo Saka returned to training.",
        canonical_url="https://www.arsenal.com/news/saka-update",
        source_name="Arsenal",
        source_domain="arsenal.com",
        source_type=source_type,
        source_level=source_level,
        event_type=event_type,
        competition="Premier League",
        teams=["Arsenal"],
        players=["Bukayo Saka"],
        published_at=fetched_at,
        fetched_at=fetched_at,
        last_verified_at=fetched_at,
        status="confirmed",
        confidence=0.98,
        content_hash="hash-saka",
        evidence_urls=["https://www.arsenal.com/news/saka-update"],
    )
    chroma_id = build_item_chroma_id(item)
    assert store.insert_pending_item(item, chroma_id) is True
    store.mark_index_status(chroma_id, "ready")
    return store


def test_query_returns_fresh_for_recent_reliable_local_item(tmp_path):
    store = _store_with_item(tmp_path)
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(
            query="萨卡最近伤病怎么样",
            event_types=["injury"],
            players=["Bukayo Saka"],
            max_age_seconds=21600,
            min_source_level="authoritative_media",
        ),
        now=1780000100,
    )

    assert result.status == "fresh"
    assert result.requires_web_refresh is False
    assert result.items[0].title == "Arsenal confirm Saka injury update"
    assert result.reason_codes == []


def test_query_marks_stale_and_requires_web_refresh_for_old_item(tmp_path):
    store = _store_with_item(tmp_path, fetched_at=1780000000 - 10 * 3600)
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(query="萨卡伤病", event_types=["injury"], players=["Bukayo Saka"], max_age_seconds=21600),
        now=1780000000,
    )

    assert result.status == "stale"
    assert result.requires_web_refresh is True
    assert "stale" in result.reason_codes


def test_query_returns_miss_when_no_matching_item(tmp_path):
    store = _store_with_item(tmp_path, event_type="transfer")
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(query="萨卡伤病", event_types=["injury"], players=["Bukayo Saka"], max_age_seconds=21600),
        now=1780000100,
    )

    assert result.status == "miss"
    assert result.requires_web_refresh is True
    assert "no_local_match" in result.reason_codes


def test_query_excludes_cleanup_pending_facts_but_preserves_recovery_row(tmp_path):
    store = _store_with_item(tmp_path, fetched_at=1780000000 - 91 * 86400)
    row = store.list_recent_items(3650, now=1780000000)[0]
    store.mark_indexes_for_cleanup([row["chroma_id"]])
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(query="Saka injury", event_types=["injury"]),
        now=1780000000,
    )
    assert result.status == "miss" and result.requires_web_refresh
    assert result.items == []
    assert store.count_news_items() == 1
    assert store.list_items_by_index_status("cleanup_pending")[0]["chroma_id"] == row["chroma_id"]


@pytest.mark.parametrize("source_type, retention_days", [("legacy_portal", FOOTBALL_NEWS_RETENTION_DAYS), ("official_site", 120)])
@pytest.mark.parametrize("beyond_boundary, expected", [(0, "fresh"), (1, "miss")])
def test_query_enforces_retention_even_for_ready_rows_and_wide_requested_window(tmp_path, source_type, retention_days, beyond_boundary, expected):
    now = 1780000000
    fetched_at = now - retention_days * 86400 - beyond_boundary
    store = _store_with_item(tmp_path, fetched_at=fetched_at, source_type=source_type, retention_days=120)
    before = store.list_recent_items(3650, now=now)
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(query="Saka injury", event_types=["injury"], max_age_seconds=3650 * 86400),
        now=now,
    )
    assert result.status == expected
    assert bool(result.items) == (expected == "fresh")
    assert store.list_recent_items(3650, now=now) == before
    assert before[0]["index_status"] == "ready"
    assert before[0]["fetched_at"] == fetched_at


def test_query_window_does_not_return_older_retained_facts_as_stale(tmp_path):
    now = 1_800_000_000
    store = _store_with_item(tmp_path, fetched_at=now - 20 * 86400)
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(
            query="Saka injury", event_types=["injury"], window_days=14,
            max_age_seconds=3600,
        ),
        now=now,
    )

    assert result.status == "miss"
    assert result.items == []
    assert result.requires_web_refresh


def test_query_window_keeps_in_window_facts_available_as_stale(tmp_path):
    now = 1_800_000_000
    store = _store_with_item(tmp_path, fetched_at=now - 3 * 86400)
    result = query_current_football_knowledge(
        store,
        FootballKnowledgeQuery(
            query="Saka injury", event_types=["injury"], window_days=14,
            max_age_seconds=3600,
        ),
        now=now,
    )

    assert result.status == "stale"
    assert result.items[0].title == "Arsenal confirm Saka injury update"
    assert result.requires_web_refresh


def test_agent_tool_registers_current_football_knowledge_with_strict_schema():
    from plugins.arteta_agent.registry import clear_registry, get_tool
    from plugins.arteta_agent.tools.football_news import register_tools

    clear_registry()
    register_tools()

    spec = get_tool("query_current_football_knowledge")
    assert spec is not None
    assert spec.permission == "safe_read"
    assert spec.parameters["additionalProperties"] is False
    assert spec.parameters["properties"]["event_types"]["items"]["enum"]
    assert spec.parameters["properties"]["max_results"]["minimum"] == 1
    assert spec.parameters["properties"]["max_results"]["maximum"] == 10
    assert spec.parameters["properties"]["max_age_seconds"]["maximum"] == 604800

import tempfile
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from plugins.arteta_football_intelligence.storage import (
    DIGEST_RETRY_AFTER_ID_SQL,
    DIGEST_RETRY_AT_OR_BEFORE_ID_SQL,
    FootballNewsSQLiteStore,
    PENDING_DIGEST_SQL,
)
from plugins.arteta_football_intelligence.ingestion import FootballIngestionService
from plugins.arteta_football_intelligence.vector_index import build_item_chroma_id, repair_pending_indexes


class StorageItem(object):
    def __init__(self):
        self.title = "Arsenal confirm injury update"
        self.url = "https://www.arsenal.com/news/injury-update"
        self.source = "Arsenal"
        self.category = "premier_league"
        self.summary = "A first-team player has returned to training."
        self.published_at = 1716400000
        self.fetched_at = 1716400300
        self.content_hash = "abc123"

    def with_hash(self):
        return self


def test_sqlite_store_tracks_pending_ready_and_failed_index_status():
    item = StorageItem()
    chroma_id = build_item_chroma_id(item)

    with tempfile.TemporaryDirectory() as tmpdir:
        store = FootballNewsSQLiteStore(str(Path(tmpdir) / "news.db"))
        store.initialize()

        inserted = store.insert_pending_item(item, chroma_id)
        assert inserted is True
        rows = store.list_items_by_index_status("pending")
        assert [row["title"] for row in rows] == [item.title]

        store.mark_index_status(chroma_id, "ready")
        assert store.list_items_by_index_status("pending") == []
        assert [row["index_status"] for row in store.list_recent_items(days=90, now=1716400400)] == ["ready"]

        store.mark_index_status(chroma_id, "failed")
        assert [row["index_status"] for row in store.list_items_by_index_status("failed")] == ["failed"]


def test_build_item_chroma_id_is_stable_from_fetch_time_and_hash():
    item = StorageItem()

    assert build_item_chroma_id(item) == "football_news_item_1716400300_abc123"


def test_repair_pending_indexes_rebuilds_chroma_from_sqlite_rows():
    item = StorageItem()
    chroma_id = build_item_chroma_id(item)

    class RecordingChromaStore(object):
        def __init__(self):
            self.items = []

        def add_item(self, value):
            self.items.append(value)
            return build_item_chroma_id(value)

    with tempfile.TemporaryDirectory() as tmpdir:
        store = FootballNewsSQLiteStore(str(Path(tmpdir) / "news.db"))
        store.initialize()
        assert store.insert_pending_item(item, chroma_id) is True

        chroma = RecordingChromaStore()
        result = repair_pending_indexes(store, chroma)

        assert result == {"attempted": 1, "repaired": 1, "failed": 0}
        assert [value.title for value in chroma.items] == [item.title]
        assert store.list_items_by_index_status("pending") == []
        assert [row["index_status"] for row in store.list_recent_items(days=90, now=1716400400)] == ["ready"]


def test_content_hash_uniqueness_rejects_alternate_url_under_concurrent_ingestion(tmp_path):
    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    barrier = threading.Barrier(2)

    class Chroma(object):
        def __init__(self):
            self.items = []

        def add_item(self, item):
            self.items.append(item)

    chroma = Chroma()
    original = StorageItem()
    alternate = StorageItem()
    alternate.url = "https://www.arsenal.com/news/alternate-url"
    alternate.fetched_at += 60

    def ingest(item):
        barrier.wait(timeout=5)
        return FootballIngestionService(store, chroma).ingest_item(item)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(ingest, (original, alternate)))
    assert sum(result.inserted for result in results) == 1
    assert sum(result.duplicate for result in results) == 1
    assert store.count_news_items() == 1
    assert len(chroma.items) == 1
    row = store.list_recent_items(90, now=1716400400)[0]
    assert row["content_hash"] == original.content_hash
    assert row["url"] == chroma.items[0].url
    assert row["fetched_at"] == chroma.items[0].fetched_at
    assert row["chroma_id"] == build_item_chroma_id(chroma.items[0])
    assert all(result.chroma_id == row["chroma_id"] for result in results)
    assert not store.insert_pending_item(alternate, "another-id")


def test_pending_digest_query_uses_bounded_ordered_index(tmp_path):
    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    item = StorageItem()
    assert store.insert_item(item, "legacy-id")
    with sqlite3.connect(store.db_path) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN " + PENDING_DIGEST_SQL, (0, 100)).fetchall()
        details = " ".join(str(row[-1]) for row in plan)
        assert "idx_football_news_pending_digest" in details
        assert "TEMP B-TREE" not in details
        index_rows = conn.execute("PRAGMA index_list(football_news_items)").fetchall()
        assert any(row[1] == "idx_football_news_content_hash" and row[2] == 0 for row in index_rows)
    assert store.list_pending_digest_items(limit=1)[0]["chroma_id"] == "legacy-id"


def test_digest_retry_cursor_queries_use_ordered_cursor_index(tmp_path):
    store = FootballNewsSQLiteStore(str(tmp_path / "digest-retry-plan.db"))
    store.initialize()
    with sqlite3.connect(store.db_path) as conn:
        for sql in (DIGEST_RETRY_AFTER_ID_SQL, DIGEST_RETRY_AT_OR_BEFORE_ID_SQL):
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql, (0, 10, 0, 100)).fetchall()
            details = " ".join(str(row[-1]) for row in plan).upper()
            assert "IDX_FOOTBALL_NEWS_DIGEST_RETRY_CURSOR" in details
            assert "TEMP B-TREE" not in details


def test_retention_queries_use_fetched_at_range_index_for_each_source(tmp_path):
    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    now = 1_800_000_000
    portal_cutoff = now - 90 * 86400
    structured_cutoff = now - 120 * 86400
    with sqlite3.connect(store.db_path) as conn:
        conn.executemany(
            "INSERT INTO football_news_items "
            "(chroma_id,url,title,source,category,summary,published_at,fetched_at,content_hash,source_type) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("portal-expired", "https://e.test/p1", "p1", "portal", "other", "s", 1, portal_cutoff - 1, "p1", "legacy_portal"),
                ("portal-retained", "https://e.test/p2", "p2", "portal", "other", "s", 1, portal_cutoff, "p2", "legacy_portal"),
                ("structured-expired", "https://e.test/s1", "s1", "structured", "other", "s", 1, structured_cutoff - 1, "s1", "media"),
                ("structured-retained", "https://e.test/s2", "s2", "structured", "other", "s", 1, structured_cutoff, "s2", "media"),
                ("unknown-source", "https://e.test/u", "u", "legacy", "other", "s", 1, structured_cutoff - 1, "u", None),
            ],
        )
        plans = [
            conn.execute(
                "EXPLAIN QUERY PLAN SELECT chroma_id FROM football_news_items "
                "WHERE source_type = 'legacy_portal' AND fetched_at < ?",
                (portal_cutoff,),
            ).fetchall(),
            conn.execute(
                "EXPLAIN QUERY PLAN SELECT chroma_id FROM football_news_items "
                "WHERE (source_type IS NULL OR source_type != 'legacy_portal') AND fetched_at < ?",
                (structured_cutoff,),
            ).fetchall(),
        ]
        assert all("idx_football_news_fetched_at" in str(plan) for plan in plans)

    assert store.list_expired_chroma_ids(90, now=now, structured_days=120) == [
        "structured-expired", "unknown-source", "portal-expired",
    ]
    assert store.delete_older_than(
        90, now=now, structured_days=120,
        chroma_ids=["portal-expired", "structured-expired", "unknown-source"],
    ) == ["structured-expired", "unknown-source", "portal-expired"]
    with sqlite3.connect(store.db_path) as conn:
        remaining = {row[0] for row in conn.execute("SELECT chroma_id FROM football_news_items").fetchall()}
    assert remaining == {"portal-retained", "structured-retained"}


@pytest.mark.parametrize(
    "display_form,category_key",
    [("Premier League", "premier_league"), ("La Liga", "laliga"), ("Ligue 1", "ligue1")],
)
def test_sqlite_category_filter_normalizes_display_form_and_key(tmp_path, display_form, category_key):
    item = StorageItem()
    item.category = display_form
    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    assert store.insert_item(item, "premier-league-item")

    rows = store.list_recent_items(90, now=item.fetched_at + 1, category=category_key)

    assert [row["chroma_id"] for row in rows] == ["premier-league-item"]

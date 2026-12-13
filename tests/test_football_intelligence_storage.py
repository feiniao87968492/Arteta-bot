import tempfile
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore, PENDING_DIGEST_SQL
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

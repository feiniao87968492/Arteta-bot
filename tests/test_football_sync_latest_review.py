import asyncio
import logging
import sqlite3
import threading

import pytest

from plugins.arteta_football_intelligence import schema
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.run_lease import SyncRunLease
from plugins.arteta_football_intelligence.vector_index import StoredFootballNewsItem, repair_pending_indexes
from test_arteta_football_news import FakeFootballNewsCollection, load_module
from test_football_sync_recovery import news_item
from test_football_sync_service import NOW, make_service


@pytest.mark.parametrize("missing", ["digest_attempted_at", "lease_owner", "index"])
def test_old_v2_schema_with_triggers_is_upgraded_before_current_queries(tmp_path, missing):
    module = load_module()
    service = make_service(module, tmp_path)
    store = service.sqlite_store
    item = news_item(module, "retained-fact", NOW)
    assert store.insert_item(item, "retained-vector")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE football_schema_migrations SET version='football_intelligence_v2'")
        if missing == "digest_attempted_at":
            conn.execute("DROP INDEX idx_football_news_digest_retry")
            conn.execute("DROP INDEX idx_football_news_digest_watermark")
            conn.execute("ALTER TABLE football_news_items DROP COLUMN digest_attempted_at")
        elif missing == "lease_owner":
            conn.execute("ALTER TABLE football_sync_runs DROP COLUMN lease_owner")
        else:
            conn.execute("DROP INDEX idx_football_news_digest_retry")
        conn.execute("DROP TRIGGER football_news_index_status_insert")
        conn.execute("DROP TRIGGER football_news_index_status_update")
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0] == 4
        before = conn.execute("SELECT title,url,chroma_id,fetched_at,published_at,content_hash,index_status,digest_status FROM football_news_items").fetchall()
    store.initialize()
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT version FROM football_schema_migrations WHERE version=?", (schema.MIGRATION_VERSION,)).fetchone()
        assert "digest_attempted_at" in {row[1] for row in conn.execute("PRAGMA table_info(football_news_items)")}
        assert "lease_owner" in {row[1] for row in conn.execute("PRAGMA table_info(football_sync_runs)")}
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='idx_football_news_digest_retry'").fetchone()
        assert conn.execute("SELECT title,url,chroma_id,fetched_at,published_at,content_hash,index_status,digest_status FROM football_news_items").fetchall() == before
        statements = []
        conn.set_trace_callback(statements.append)
        schema.ensure_football_intelligence_schema(conn)
        assert not any("BEGIN IMMEDIATE" in statement.upper() for statement in statements)
    assert store.list_pending_digest_items()[0]["title"] == "retained-fact"
    assert store.has_unknown_running_sync_runs() is False


@pytest.mark.parametrize("blank_id", ["", "   "])
def test_retry_replaces_blank_ready_identity_and_writes_actual_vector(tmp_path, blank_id):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    item = news_item(module, "legacy-ready-with-blank-identity", NOW)
    assert store.insert_item(item, blank_id)
    before = store.list_recent_items(90, now=NOW)[0]
    assert before["index_status"] == "ready"
    assert chroma.collection.added == []
    result = asyncio.run(service.maintain_index("retry"))
    assert result["repaired"] == 1 and result["failed"] == 0
    after = store.list_recent_items(90, now=NOW)[0]
    assert after["chroma_id"].startswith("football_news_repair_")
    assert after["index_status"] == "ready"
    for field in ("id", "title", "url", "summary", "fetched_at", "published_at", "content_hash"):
        assert after[field] == before[field]
    vector = next(value for value in chroma.collection.added if value["id"] == after["chroma_id"])
    assert "Title: " + item.title in vector["document"]
    assert vector["metadata"]["url"] == item.url
    assert asyncio.run(service.maintain_index("retry"))["repaired"] == 0


def test_collision_retry_rewrites_both_original_and_reassigned_vector_with_correct_facts(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    first = news_item(module, "first-authoritative-row", NOW)
    later = news_item(module, "later-colliding-row", NOW)
    assert store.insert_item(first, "shared-legacy-vector")
    assert store.insert_item(later, "shared-legacy-vector")
    chroma.collection.add(["Title: later-colliding-row"], [{"fetched_at": NOW, "kind": "item"}], ["shared-legacy-vector"])
    before = store.list_recent_items(90, now=NOW)
    store.ensure_repair_identities()
    repaired_rows = store.list_recent_items(90, now=NOW)
    assert all(row["index_status"] == "pending" and row["digest_status"] == "pending" for row in repaired_rows)
    original = next(row for row in repaired_rows if row["title"] == first.title)
    assert original["chroma_id"] == "shared-legacy-vector"
    assert len({row["chroma_id"] for row in repaired_rows}) == 2
    result = repair_pending_indexes(store, chroma)
    assert result == {"attempted": 2, "repaired": 2, "failed": 0}
    after = store.list_recent_items(90, now=NOW)
    for row in after:
        prior = next(item for item in before if item["id"] == row["id"])
        for field in ("id", "title", "url", "summary", "fetched_at", "published_at", "content_hash"):
            assert row[field] == prior[field]
        vector = next(value for value in chroma.collection.added if value["id"] == row["chroma_id"])
        assert "Title: " + row["title"] in vector["document"]
        assert vector["metadata"]["url"] == row["url"] and row["index_status"] == "ready"
    assert repair_pending_indexes(store, chroma) == {"attempted": 0, "repaired": 0, "failed": 0}


class MissingMetadataStrictCollection(FakeFootballNewsCollection):
    def __init__(self):
        super().__init__()
        self.queries = []

    @staticmethod
    def matches(metadata, where):
        if not where:
            return True
        if "$and" in where:
            return all(MissingMetadataStrictCollection.matches(metadata, part) for part in where["$and"])
        if "$or" in where:
            return any(MissingMetadataStrictCollection.matches(metadata, part) for part in where["$or"])
        if any(key not in metadata for key in where):
            return False
        return FakeFootballNewsCollection.matches(metadata, where)

    def query(self, query_texts, n_results, where=None):
        self.queries.append(where)
        return super().query(query_texts, n_results, where)


class DistanceRankedStrictCollection(MissingMetadataStrictCollection):
    def __init__(self):
        super().__init__()
        self.distances = {}
        self.request_limits = []

    def query(self, query_texts, n_results, where=None):
        self.queries.append(where)
        self.request_limits.append(n_results)
        eligible = sorted(
            (item for item in self.added if self.matches(item["metadata"], where)),
            key=lambda item: self.distances[item["id"]],
        )[:n_results]
        return {
            "documents": [[item["document"] for item in eligible]],
            "metadatas": [[item["metadata"] for item in eligible]],
            "ids": [[item["id"] for item in eligible]],
            "distances": [[self.distances[item["id"]] for item in eligible]],
        }


@pytest.mark.parametrize("category", [None, "premier_league"])
@pytest.mark.parametrize("expired_source", ["legacy_portal", "mixed"])
def test_legacy_search_overfetches_before_discarding_known_expired_vectors(category, expired_source):
    module = load_module()
    collection = DistanceRankedStrictCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    chroma.structured_retention_days = 120
    for index in range(12):
        identity = "expired-%s" % index
        collection.add(["Title: " + identity], [{
            "fetched_at": NOW - 100 * 86400, "source_type": expired_source,
            "category": "premier_league",
        }], [identity])
        collection.distances[identity] = index / 100
    collection.add(["Title: eligible archive"], [{
        "fetched_at": NOW - 100 * 86400, "category": "premier_league",
    }], ["archive"])
    collection.distances["archive"] = 0.5
    before = list(collection.added)
    result = chroma.search("news", category=category, days=120, now=NOW, n_results=1)
    assert "eligible archive" in result and "expired-" not in result
    assert "unverified" in result and "需要联网核实" in result
    assert collection.request_limits == [1, 100]
    assert collection.added == before and collection.deleted_ids == []


@pytest.mark.parametrize("category", [None, "premier_league"])
def test_legacy_and_modern_vectors_compete_by_distance_before_final_limit(category):
    module = load_module()
    collection = DistanceRankedStrictCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    for identity, distance, extra in (
        ("modern", 0.8, {"source_type": "media"}),
        ("best-archive", 0.1, {}),
        ("worse-archive", 0.9, {}),
        ("different-category", 0.01, {"category": "other"}),
    ):
        metadata = {"fetched_at": NOW, "category": "premier_league"}
        metadata.update(extra)
        collection.add(["Title: " + identity], [metadata], [identity])
        collection.distances[identity] = distance
    before = list(collection.added)
    result = chroma.search("news", category=category, days=14, now=NOW, n_results=2)
    expected = ["best-archive", "modern"] if category else ["different-category", "best-archive"]
    assert result.count("• [") == 2
    assert result.index(expected[0]) < result.index(expected[1])
    assert "worse-archive" not in result
    if category:
        assert "different-category" not in result
    assert collection.request_limits == [2, 100]
    assert collection.added == before and collection.deleted_ids == []


@pytest.mark.parametrize("category", [None, "premier_league"])
@pytest.mark.parametrize("age", [10, 100])
def test_fallback_search_reads_legacy_vectors_without_source_metadata_with_strict_backend(category, age):
    module = load_module()
    collection = MissingMetadataStrictCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    chroma.structured_retention_days = 120
    metadata = {"fetched_at": NOW - age * 86400, "kind": "item", "category": "premier_league", "url": "https://example.test/legacy"}
    collection.add(["Title: retained legacy\nSummary: retained evidence"], [metadata], ["legacy"])
    collection.add(["Title: too old"], [dict(metadata, fetched_at=NOW - 121 * 86400)], ["expired"])
    collection.add(["Title: other league"], [dict(metadata, category="other")], ["other"])
    before = list(collection.added)
    result = chroma.search("news", category=category, days=120, now=NOW)
    assert "retained legacy" in result and "https://example.test/legacy" in result
    assert "unverified" in result and "需要联网核实" in result
    assert "too old" not in result
    if category:
        assert "other league" not in result
    assert len(collection.queries) == 2
    assert collection.added == before


def test_compatibility_vector_query_cannot_reintroduce_expired_known_portal_or_mixed_data():
    module = load_module()
    collection = MissingMetadataStrictCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    chroma.structured_retention_days = 120
    for identity, kind in (("expired-portal", "legacy_portal"), ("expired-mixed", "mixed"), ("retained-structured", "media")):
        collection.add(["Title: " + identity], [{"fetched_at": NOW - 100 * 86400, "source_type": kind}], [identity])
    result = chroma.search("news", days=120, now=NOW, n_results=1)
    assert "retained-structured" in result
    assert "expired-portal" not in result and "expired-mixed" not in result


@pytest.mark.parametrize("source_type", ["media", "unrecognized"])
def test_ambiguous_provenance_preserves_longer_retention_without_claiming_freshness(tmp_path, source_type):
    module = load_module()
    service = make_service(module, tmp_path)
    store = service.sqlite_store
    store.structured_retention_days = service.chroma_store.structured_retention_days = 120
    item = news_item(module, "ambiguous retained fact", NOW - 100 * 86400)
    item.source_type = source_type
    assert store.insert_item(item, "ambiguous")
    rows = store.list_recent_items(120, now=NOW)
    before = list(rows)
    service.chroma_store.add_item(StoredFootballNewsItem(rows[0]))
    result = query_current_football_knowledge(store, FootballKnowledgeQuery(query="ambiguous", max_age_seconds=3600), now=NOW)
    assert result.status == "stale" and result.requires_web_refresh and len(result.items) == 1
    assert "unverified" in service.chroma_store.search("ambiguous", days=120, now=NOW)
    expired = query_current_football_knowledge(store, FootballKnowledgeQuery(query="ambiguous"), now=NOW + 21 * 86400)
    assert expired.status == "miss" and expired.items == []
    assert store.list_recent_items(3650, now=NOW) == before


@pytest.mark.parametrize("action", ["retry", "rebuild"])
@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
def test_cancelled_maintenance_logs_late_safe_failure_and_holds_worker_lease(tmp_path, monkeypatch, caplog, action, interruption):
    module = load_module()
    service = make_service(module, tmp_path)
    entered, release = threading.Event(), threading.Event()
    secret = "token=private-test-secret https://private.example/path"

    def fail_after_cancel():
        entered.set()
        assert release.wait(timeout=5)
        raise RuntimeError(secret)

    monkeypatch.setattr(service, "_initialize_index", fail_after_cancel)

    async def run():
        task = asyncio.create_task(service.maintain_index(action))
        try:
            async def started():
                while not entered.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(started(), 2)
            if interruption == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(task, 0.01)
            lease = SyncRunLease(service.sqlite_store.db_path)
            assert not lease.acquire()
        finally:
            release.set()
        async def reported():
            while not any("maintenance failed" in record.message for record in caplog.records):
                await asyncio.sleep(0.001)

        await asyncio.wait_for(reported(), 2)
        lease = SyncRunLease(service.sqlite_store.db_path)
        assert lease.acquire()
        lease.release()

    with caplog.at_level(logging.WARNING, logger="plugins.arteta_football_intelligence.sync_service"):
        asyncio.run(run())
    messages = [record.message for record in caplog.records if "maintenance failed" in record.message]
    assert messages == ["[FootballSync] maintenance failed action=%s cause=RuntimeError" % action]
    assert secret not in caplog.text and "private-test-secret" not in caplog.text

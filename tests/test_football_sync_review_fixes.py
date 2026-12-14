import asyncio
import copy
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_arteta_football_news import load_module
from test_football_sync_service import NOW, make_service
from test_football_sync_recovery import news_item
from test_football_intelligence_write_through import source_result
from plugins.arteta_football_intelligence.config import load_settings, load_source_config
from plugins.arteta_football_intelligence.entities import load_entity_catalog
from plugins.arteta_football_intelligence.ingestion import candidate_to_item
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.run_lease import SyncRunLease
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest
from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore
from plugins.arteta_football_intelligence.vector_index import (
    DIGEST_BATCH_SIZE, DIGEST_MAX_PAGES, MAX_DIGEST_DOCUMENT_CHARS,
    FootballNewsChromaStore, build_digest_document, write_pending_digests,
)
from plugins.arteta_football_intelligence.write_through import _candidate_from_source, ingest_tool_observation


def test_digest_backlog_is_bounded_and_persisted_fairness_advances_past_bad_large_group(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    store = service.sqlite_store
    for index in range(400):
        assert store.insert_item(news_item(module, "bad-%s" % index, NOW - 60), "old-%s" % index)
    assert store.insert_item(news_item(module, "newer-good", NOW), "fresh")
    list_pending = store.list_pending_digest_items
    requested = []

    def bounded_pending(*args, **kwargs):
        requested.append(kwargs["limit"])
        assert kwargs["limit"] <= DIGEST_BATCH_SIZE
        return list_pending(*args, **kwargs)

    store.list_pending_digest_items = bounded_pending
    add_digest = service.chroma_store.add_digest
    sizes = []

    def fail_old(items, fetched_at):
        sizes.append(len(items))
        assert len(items) <= DIGEST_BATCH_SIZE
        if fetched_at < NOW:
            raise RuntimeError("persistent bad batch")
        return add_digest(items, fetched_at)

    service.chroma_store.add_digest = fail_old
    first = write_pending_digests(store, service.chroma_store)
    assert first["failed"] == DIGEST_MAX_PAGES - 1 and first["written"] == 0
    assert len(requested) == DIGEST_MAX_PAGES - 1
    restarted = module.FootballNewsSQLiteStore(store.db_path)
    restarted.initialize()
    second = write_pending_digests(restarted, service.chroma_store)
    assert second["written"] == 1
    assert any("newer-good" in vector["document"] for vector in service.chroma_store.collection.added)
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM football_news_items WHERE digest_status='pending'").fetchone()[0] == 400
        assert conn.execute("SELECT MIN(digest_attempted_at) FROM football_news_items").fetchone()[0] > 0
    assert max(sizes) == DIGEST_BATCH_SIZE
    assert store.count_news_items() == 401


def test_individual_digest_document_is_bounded_without_truncating_sqlite_facts(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    item = news_item(module, "long", NOW)
    item.title = "title" * 10000
    item.source = "source" * 10000
    item.summary = "summary" * 10000
    item.category = "category" * 10000
    assert service.sqlite_store.insert_item(item, "long-id")
    assert write_pending_digests(service.sqlite_store, service.chroma_store)["written"] == 1
    vector = service.chroma_store.collection.added[0]
    assert len(vector["document"]) <= MAX_DIGEST_DOCUMENT_CHARS
    row = service.sqlite_store.list_recent_items(90, now=NOW)[0]
    assert row["title"] == item.title and row["summary"] == item.summary
    assert len(build_digest_document([item] * 100, NOW)) <= MAX_DIGEST_DOCUMENT_CHARS


def test_rebuild_rewrites_existing_corrupt_digest_under_same_id(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW)).digest_written
    original = copy.deepcopy(service.chroma_store.collection.added)
    digest = next(vector for vector in service.chroma_store.collection.added if vector["metadata"]["kind"] == "daily_digest")
    digest["document"] = "corrupted"
    digest["metadata"] = {"kind": "daily_digest", "fetched_at": NOW, "source": "wrong"}
    rebuilt = asyncio.run(service.maintain_index("rebuild"))
    assert rebuilt["failed"] == 0 and rebuilt["digests_written"] == 1
    assert service.chroma_store.collection.added == original


@pytest.mark.parametrize("interrupted", [False, True])
def test_failed_or_interrupted_rebuild_is_repaired_with_digest_by_retry_alone(tmp_path, interrupted):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW)).digest_written
    original = copy.deepcopy(service.chroma_store.collection.added)
    service.chroma_store.collection.added = []
    add_item = service.chroma_store.add_item

    def fail_news(item):
        if interrupted:
            raise KeyboardInterrupt("simulated process interruption")
        raise RuntimeError("news unavailable")

    service.chroma_store.add_item = fail_news
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(service.maintain_index("rebuild"))
    else:
        assert asyncio.run(service.maintain_index("rebuild"))["failed"] == 1
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        index_status, digest_status = conn.execute("SELECT index_status,digest_status FROM football_news_items").fetchone()
        assert index_status in {"failed", "pending"} and digest_status == "pending"
    service.chroma_store.add_item = add_item
    retried = asyncio.run(service.maintain_index("retry"))
    assert retried["repaired"] == 1 and retried["failed"] == 0
    assert service.chroma_store.collection.added == original
    assert service.sqlite_store.list_pending_digest_items() == []


def test_interrupted_rebuild_premarks_unvisited_rows_for_retry(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)

    async def two_facts(*args):
        return [news_item(module, "one", NOW), news_item(module, "two", NOW)]

    service.discover = two_facts
    assert asyncio.run(service.run_sync(now=NOW)).inserted_items == 2
    original = {vector["id"]: copy.deepcopy(vector) for vector in service.chroma_store.collection.added}
    service.chroma_store.collection.added = []
    add_item = service.chroma_store.add_item

    def interrupt(item):
        raise KeyboardInterrupt("before visiting remaining rows")

    service.chroma_store.add_item = interrupt
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(service.maintain_index("rebuild"))
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        assert conn.execute("SELECT index_status,digest_status FROM football_news_items").fetchall() == [("pending", "pending"), ("pending", "pending")]
    service.chroma_store.add_item = add_item
    result = asyncio.run(service.maintain_index("retry"))
    assert result == {"attempted": 2, "repaired": 2, "failed": 0}
    assert {vector["id"]: vector for vector in service.chroma_store.collection.added} == original


@pytest.mark.parametrize("ids", [("legacy-first", "legacy-second"), ("shared", "shared"), ("", " ")])
def test_rebuild_preserves_distinct_legacy_facts_and_only_repairs_bad_ids(tmp_path, ids):
    module = load_module()
    service = make_service(module, tmp_path)
    store = service.sqlite_store
    first = news_item(module, "first", NOW)
    second = news_item(module, "second", NOW)
    second_id = "legacy-second" if ids[0] == ids[1] else ids[1]
    assert store.insert_item(first, ids[0])
    assert store.insert_item(second, second_id)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER football_news_dedupe_content_update")
        conn.execute("UPDATE football_news_items SET content_hash='same-legacy-hash'")
        if ids[0] == ids[1]:
            conn.execute("DROP TRIGGER football_news_chroma_id_update")
            conn.execute("UPDATE football_news_items SET chroma_id='shared'")
    store.initialize()
    before = store.list_recent_items(90, now=NOW)
    service.chroma_store.collection.add(documents=["unrelated"], metadatas=[{"kind": "item", "fetched_at": NOW}], ids=["unrelated-id"])
    result = asyncio.run(service.maintain_index("rebuild"))
    assert result["rebuilt"] == 2 and result["failed"] == 0
    after = store.list_recent_items(90, now=NOW)
    assert len({row["chroma_id"] for row in after}) == 2
    for row in after:
        assert service.chroma_store.contains_item(row["chroma_id"])
        vector = next(vector for vector in service.chroma_store.collection.added if vector["id"] == row["chroma_id"])
        assert "URL: " + row["url"] in vector["document"]
    if ids[0] != ids[1] and ids[0]:
        assert [row["chroma_id"] for row in after] == [row["chroma_id"] for row in before]
    if ids[0] == "shared":
        assert next(row for row in after if row["title"] == "first")["chroma_id"] == "shared"
    fact_keys = ("id", "url", "title", "summary", "content_hash", "fetched_at", "published_at")
    assert [[row[key] for key in fact_keys] for row in after] == [[row[key] for key in fact_keys] for row in before]
    assert service.chroma_store.contains_item("unrelated-id")
    repaired_ids = [row["chroma_id"] for row in after]
    assert asyncio.run(service.maintain_index("rebuild"))["rebuilt"] == 2
    assert [row["chroma_id"] for row in store.list_recent_items(90, now=NOW)] == repaired_ids


def test_unknown_legacy_running_audit_is_preserved_and_blocks_new_writes(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    run = service.sqlite_store.start_sync_run("old-orchestrator", "legacy-live", now=NOW)
    assert service.sqlite_store.latest_sync_run()["status"] == "running"
    result = asyncio.run(service.run_sync(now=NOW + 1))
    assert result.run.status == "skipped" and "legacy sync running" in result.run.error_summary
    assert asyncio.run(service.maintain_index("retry")) is None
    assert asyncio.run(service.maintain_index("rebuild")) is None
    assert service.sqlite_store.count_news_items() == 0
    options = dict(sqlite_store=service.sqlite_store, chroma_store=service.chroma_store, now=NOW)
    rejected = asyncio.run(ingest_tool_observation("web_search", source_result(), {"is_football": True}, **options))
    assert rejected.rejected == 1 and rejected.reason_codes == ["legacy_sync_running"]
    assert service.sqlite_store.latest_sync_run()["status"] == "running"
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        assert conn.execute("SELECT lease_owner,finished_at FROM football_sync_runs WHERE run_id='legacy-live'").fetchone() == ("", 0)
    run.status = "success"
    service.sqlite_store.finish_sync_run(run, now=NOW + 2)
    assert asyncio.run(service.run_sync(now=NOW + 3)).run.status == "success"


@pytest.mark.parametrize("days", [3, 120, 150])
def test_structured_retention_matches_sqlite_and_chroma_without_changing_freshness(tmp_path, days):
    module = load_module()
    store = FootballNewsSQLiteStore(str(tmp_path / "structured.db"), retention_days=days)
    store.initialize()
    from test_arteta_football_news import FakeFootballNewsCollection

    chroma = FootballNewsChromaStore("unused", collection=FakeFootballNewsCollection(), retention_days=days)
    timestamp = NOW - (days - 1) * 86400
    item = news_item(module, "Arsenal retained story", timestamp)
    item.source_type = "media"
    assert store.insert_item(item, chroma.add_item(item))
    query = FootballKnowledgeQuery(query="Arsenal retained story", max_age_seconds=3600)
    before = store.list_recent_items(3650, now=NOW)
    result = query_current_football_knowledge(store, query, now=NOW)
    assert result.status == "stale" and result.requires_web_refresh and len(result.items) == 1
    assert "Arsenal retained story" in chroma.search("Arsenal", days=3650, now=NOW)
    assert query_current_football_knowledge(store, query, now=timestamp + days * 86400 + 1).status == "miss"
    assert "没有找到" in chroma.search("Arsenal", days=3650, now=timestamp + days * 86400 + 1)
    assert store.list_recent_items(3650, now=NOW) == before
    assert module.FootballNewsSQLiteStore(str(tmp_path / "portal.db")).retention_days == 90
    assert module.FootballNewsChromaStore(collection=FakeFootballNewsCollection()).retention_days == 90


def test_default_structured_stores_use_configured_retention(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTETA_FOOTBALL_SYNC_RETENTION_DAYS", "150")
    assert load_settings().retention_days == 150
    assert FootballNewsSQLiteStore(str(tmp_path / "config.db")).retention_days == 150
    assert FootballNewsChromaStore("unused").retention_days == 150


def test_actual_agent_knowledge_tool_uses_structured_retention_and_stale_status(tmp_path, monkeypatch):
    from plugins.arteta_agent.context import ToolContext
    from plugins.arteta_agent.tools.football_news import query_current_football_knowledge as query_tool

    monkeypatch.setenv("ARTETA_FOOTBALL_SYNC_RETENTION_DAYS", "150")
    module = load_module()
    store = FootballNewsSQLiteStore(str(tmp_path / "agent.db"))
    store.initialize()
    item = news_item(module, "Arsenal retained story", NOW - 100 * 86400)
    item.source_type = "media"
    assert store.insert_item(item, "retained-item")
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", SimpleNamespace(DB_PATH=store.db_path))
    ctx = ToolContext(bot=None, event=None, user_id="reader", group_id="group")
    result = json.loads(asyncio.run(query_tool(ctx, query="Arsenal retained story", max_age_seconds=3600)))
    assert result["status"] == "stale" and result["requires_web_refresh"]
    assert result["newest_item_at"] == item.fetched_at
    assert result["items"][0]["last_verified_at"] == item.fetched_at


@pytest.mark.parametrize("backend", ["sqlite", "chroma"])
def test_actual_legacy_search_adapter_reads_retained_structured_facts(tmp_path, monkeypatch, backend):
    from plugins import arteta_tools
    from plugins.arteta_football_intelligence import vector_index
    from test_arteta_football_news import FakeFootballNewsCollection

    monkeypatch.setenv("ARTETA_FOOTBALL_SYNC_RETENTION_DAYS", "150")
    module = load_module()
    store = FootballNewsSQLiteStore(str(tmp_path / "search.db"))
    store.initialize()
    item = news_item(module, "Arsenal retained story", NOW - 100 * 86400)
    item.source_type = "media"
    chroma = FootballNewsChromaStore("unused", collection=FakeFootballNewsCollection())
    chroma.add_item(item)
    if backend == "sqlite":
        assert store.insert_item(item, "retained-item")

    def vector_store(*args, **kwargs):
        assert backend == "chroma", "SQLite result must not fall back to Chroma"
        return chroma

    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", SimpleNamespace(DB_PATH=store.db_path, CHROMA_DB_DIR="unused"))
    monkeypatch.setattr(vector_index, "FootballNewsChromaStore", vector_store)
    result = asyncio.run(arteta_tools._search_football_news("Arsenal retained story", days=120))
    assert "Arsenal retained story" in result and item.url in result


def test_write_through_waits_for_actual_cleanup_interleaving_then_stores_fresh_observation(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    observation = source_result()
    context = {"is_football": True, "is_group": True, "query": "Saka injury"}
    candidate = _candidate_from_source("web_search", observation.metadata["sources"][0], context)
    old = candidate_to_item(candidate, load_source_config(""), load_entity_catalog(""), NOW - (service.structured_retention_days + 1) * 86400)
    old_id = chroma.add_item(old)
    assert store.insert_item(old, old_id)
    marked, resume = threading.Event(), threading.Event()
    mark = store.mark_indexes_for_cleanup

    def pause_cleanup(ids):
        mark(ids)
        marked.set()
        assert resume.wait(timeout=5)

    monkeypatch.setattr(store, "mark_indexes_for_cleanup", pause_cleanup)
    with ThreadPoolExecutor(max_workers=1) as executor:
        syncing = executor.submit(lambda: asyncio.run(service.run_sync(now=NOW)))
        assert marked.wait(timeout=5)

        async def overlap():
            writing = asyncio.create_task(ingest_tool_observation("web_search", observation, context, sqlite_store=store, chroma_store=chroma, now=NOW))
            try:
                await asyncio.sleep(0.1)
                assert not writing.done()
            finally:
                resume.set()
            return await writing

        result = asyncio.run(overlap())
        assert syncing.result(timeout=5).cleanup_deleted == 1
    assert result.accepted == 1 and result.duplicate == 0 and result.rejected == 0
    rows = store.list_recent_items(90, now=NOW)
    fresh = next(row for row in rows if row["canonical_url"] == old.canonical_url)
    assert fresh["fetched_at"] == NOW and fresh["chroma_id"] != old_id
    assert chroma.contains_item(fresh["chroma_id"]) and not chroma.contains_item(old_id)


def test_write_through_before_sync_replaces_only_confirmed_expired_duplicate(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    observation = source_result()
    context = {"is_football": True, "is_group": True, "query": "Saka injury"}
    options = dict(sqlite_store=service.sqlite_store, chroma_store=service.chroma_store)
    assert asyncio.run(ingest_tool_observation("web_search", observation, context, now=NOW - (service.structured_retention_days + 1) * 86400, **options)).accepted == 1
    old_id = service.sqlite_store.list_recent_items(3650, now=NOW)[0]["chroma_id"]
    result = asyncio.run(ingest_tool_observation("web_search", observation, context, now=NOW, **options))
    assert result.accepted == 1 and result.rejected == 0
    assert not service.chroma_store.contains_item(old_id)
    assert asyncio.run(service.run_sync(now=NOW)).run.status == "success"
    assert any(row["canonical_url"] == observation.metadata["sources"][0]["url"] and row["fetched_at"] == NOW for row in service.sqlite_store.list_recent_items(90, now=NOW))


def test_write_through_failed_old_vector_delete_keeps_durable_replacement(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    observation = source_result()
    context = {"is_football": True, "is_group": True}
    options = dict(sqlite_store=service.sqlite_store, chroma_store=service.chroma_store)
    assert asyncio.run(ingest_tool_observation("web_search", observation, context, now=NOW - (service.structured_retention_days + 1) * 86400, **options)).accepted == 1
    before = service.sqlite_store.list_recent_items(3650, now=NOW)[0]

    delete_ids = service.chroma_store.delete_ids

    def cannot_delete(ids):
        raise RuntimeError("offline")

    monkeypatch.setattr(service.chroma_store, "delete_ids", cannot_delete)
    result = asyncio.run(ingest_tool_observation("web_search", observation, context, now=NOW, **options))
    assert result.rejected == 0 and result.index_failed == 1 and result.accepted == 1
    assert result.reason_codes == ["old_vector_cleanup_failed"]
    row = service.sqlite_store.list_recent_items(3650, now=NOW)[0]
    assert row["index_status"] == "ready"
    assert row["fetched_at"] == NOW and row["fetched_at"] > before["fetched_at"]
    assert row["chroma_id"] != before["chroma_id"]
    assert service.chroma_store.contains_item(row["chroma_id"])
    assert service.chroma_store.contains_item(before["chroma_id"])
    assert service.sqlite_store.list_pending_chroma_cleanup(10) == [before["chroma_id"]]

    monkeypatch.setattr(service.chroma_store, "delete_ids", delete_ids)
    async def empty_discovery(source, request, now):
        return []

    service.discover = empty_discovery
    cleanup = asyncio.run(service.run_sync(requests=[FootballSourceRequest(query="Arsenal")], now=NOW + 1))
    assert cleanup.run.status == "success"
    assert not service.chroma_store.contains_item(before["chroma_id"])
    assert service.sqlite_store.list_pending_chroma_cleanup(10) == []


def test_write_through_busy_is_bounded_reported_and_does_not_block_event_loop(tmp_path, monkeypatch):
    from plugins.arteta_football_intelligence import write_through

    module = load_module()
    service = make_service(module, tmp_path)
    lease = SyncRunLease(service.sqlite_store.db_path)
    assert lease.acquire()
    monkeypatch.setattr(write_through, "WRITE_LEASE_ATTEMPTS", 3)
    acquire = SyncRunLease.acquire
    attempts = []

    def tracked_acquire(candidate):
        attempts.append(candidate.path)
        return acquire(candidate)

    monkeypatch.setattr(SyncRunLease, "acquire", tracked_acquire)
    ticks = []

    async def invoke():
        async def heartbeat():
            for index in range(5):
                ticks.append(index)
                await asyncio.sleep(0.01)

        result, unused = await asyncio.gather(
            ingest_tool_observation("web_search", source_result(), {"is_football": True}, sqlite_store=service.sqlite_store, chroma_store=service.chroma_store, now=NOW),
            heartbeat(),
        )
        return result

    try:
        result = asyncio.run(invoke())
    finally:
        lease.release()
    assert result.rejected == 1 and result.accepted == 0 and result.reason_codes == ["sync_busy"]
    assert attempts == [lease.path] * 3
    assert ticks == list(range(5)) and service.sqlite_store.count_news_items() == 0

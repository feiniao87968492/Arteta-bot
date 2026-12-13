import asyncio
import copy
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

from test_arteta_football_news import load_module
from test_football_sync_service import NOW, make_service
from test_football_sync_recovery import news_item
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.run_lease import SyncRunLease
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest
from plugins.arteta_football_intelligence.vector_index import DIGEST_BATCH_SIZE, DIGEST_MAX_WORK_ROWS, write_pending_digests


@pytest.mark.parametrize("action", ["retry", "rebuild"])
@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
def test_actual_maintenance_offloads_work_and_lease_outlives_cancelled_waiter(tmp_path, monkeypatch, action, interruption):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    item = news_item(module, "repair-me", NOW)
    assert store.insert_pending_item(item, "repair-me-id")
    started, resume, finished = threading.Event(), threading.Event(), threading.Event()
    original = chroma.add_item
    thread_ids = []

    def slow_add(value):
        thread_ids.append(threading.get_ident())
        started.set()
        try:
            assert resume.wait(timeout=5)
            return original(value)
        finally:
            finished.set()

    monkeypatch.setattr(chroma, "add_item", slow_add)

    async def invoke():
        task = asyncio.create_task(service.maintain_index(action))
        try:
            async def wait_started():
                while not started.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(wait_started(), 2)
            assert len(thread_ids) == 1 and thread_ids[0] != threading.get_ident()
            ticks = []
            for index in range(3):
                ticks.append(index)
                await asyncio.sleep(0)
            assert ticks == [0, 1, 2]
            if interruption == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(task, 0.01)
            competing = SyncRunLease(store.db_path)
            assert not competing.acquire(), "cancelled waiter released worker-owned lease"
            assert await service.maintain_index(action) is None
            assert not finished.is_set()
        finally:
            resume.set()

    asyncio.run(invoke())
    assert finished.is_set()
    assert chroma.contains_item("repair-me-id")
    assert store.list_recent_items(90, now=NOW)[0]["index_status"] == "ready"
    lease = SyncRunLease(store.db_path)
    assert lease.acquire()
    lease.release()


def test_update_hash_uniqueness_preserves_rows_and_legacy_collision_migration(tmp_path):
    module = load_module()
    store = make_service(module, tmp_path).sqlite_store
    for name in ("first", "second"):
        assert store.insert_item(news_item(module, name, NOW), name)
    before = store.list_recent_items(90, now=NOW)
    with sqlite3.connect(store.db_path) as conn:
        rows = conn.execute("SELECT id,content_hash FROM football_news_items ORDER BY id").fetchall()
        with pytest.raises(sqlite3.IntegrityError, match="duplicate football content hash"):
            conn.execute("UPDATE football_news_items SET content_hash=? WHERE id=?", (rows[0][1], rows[1][0]))
        conn.execute("UPDATE football_news_items SET content_hash=content_hash WHERE id=?", (rows[0][0],))
    assert store.list_recent_items(90, now=NOW) == before
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER football_news_dedupe_content_update")
        conn.execute("UPDATE football_news_items SET content_hash='legacy-collision'")
    store.initialize()
    store.initialize()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE football_news_items SET content_hash=content_hash, summary='preserved' WHERE id=?", (rows[0][0],))
        assert conn.execute("SELECT COUNT(*) FROM football_news_items WHERE content_hash='legacy-collision'").fetchone()[0] == 2
        conn.execute("UPDATE football_news_items SET content_hash='independent' WHERE id=?", (rows[1][0],))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE football_news_items SET content_hash='legacy-collision' WHERE id=?", (rows[1][0],))
    assert store.count_news_items() == 2


@pytest.mark.parametrize("sparse", [False, True])
def test_digest_budget_counts_actual_candidates_expansion_and_vector_writes(tmp_path, monkeypatch, sparse):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    for index in range(320):
        fetched = NOW - index if sparse else NOW
        assert store.insert_item(news_item(module, "budget-%s" % index, fetched), "budget-%s" % index)
    original_pending, original_batch, original_digest = store.list_pending_digest_items, store.list_digest_batch, chroma.add_digest
    loaded, writes = [], []

    def pending(*args, **kwargs):
        rows = original_pending(*args, **kwargs)
        loaded.extend(row["id"] for row in rows)
        return rows

    def batch(*args, **kwargs):
        rows = original_batch(*args, **kwargs)
        loaded.extend(row["id"] for row in rows)
        return rows

    def digest(items, fetched_at):
        writes.append(len(items))
        return original_digest(items, fetched_at)

    monkeypatch.setattr(store, "list_pending_digest_items", pending)
    monkeypatch.setattr(store, "list_digest_batch", batch)
    monkeypatch.setattr(chroma, "add_digest", digest)
    result = write_pending_digests(store, chroma)
    assert result["written"] == len(writes) > 0 and not result["failed"]
    assert len(loaded) <= DIGEST_MAX_WORK_ROWS and len(writes) <= DIGEST_MAX_WORK_ROWS
    assert max(writes) <= DIGEST_BATCH_SIZE
    assert store.list_pending_digest_items()
    with sqlite3.connect(store.db_path) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT MAX(digest_attempted_at) FROM football_news_items").fetchall()
        assert "idx_football_news_digest_watermark" in str(plan)


def test_repaired_partial_bucket_overwrites_same_digest_and_preserves_unrelated_legacy(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    for index in range(2):
        item = news_item(module, "bucket-%s" % index, NOW)
        assert store.insert_pending_item(item, "bucket-%s" % index)
    store.mark_index_status("bucket-0", "ready")
    assert write_pending_digests(store, chroma)["written"] == 1
    digest = copy.deepcopy(chroma.collection.added[0])
    assert "bucket-0" in digest["document"] and "bucket-1" not in digest["document"]
    legacy_item = news_item(module, "unrelated legacy digest", NOW)
    legacy_id = chroma.add_digest([legacy_item], NOW)
    legacy = copy.deepcopy(next(value for value in chroma.collection.added if value["id"] == legacy_id))
    result = asyncio.run(service.maintain_index("retry"))
    assert result["repaired"] == 1 and result["failed"] == 0
    matching = [value for value in chroma.collection.added if value["id"] == digest["id"]]
    assert len(matching) == 1
    assert "bucket-0" in matching[0]["document"] and "bucket-1" in matching[0]["document"]
    assert next(value for value in chroma.collection.added if value["id"] == legacy_id) == legacy
    matching[0]["document"] = "corrupt"
    assert asyncio.run(service.maintain_index("rebuild"))["failed"] == 0
    assert "bucket-1" in next(value for value in chroma.collection.added if value["id"] == digest["id"])["document"]
    assert chroma.contains_item(legacy_id)


def test_fresh_query_filters_stale_candidates_and_conflicts_but_stale_fallback_remains(tmp_path):
    module = load_module()
    store = make_service(module, tmp_path).sqlite_store
    for name, age, status in (("fresh", 10, "reported"), ("old", 7200, "denied")):
        item = news_item(module, "Arsenal " + name, NOW - age)
        item.status = status
        assert store.insert_item(item, name)
    query = FootballKnowledgeQuery(query="Arsenal", max_age_seconds=3600)
    result = query_current_football_knowledge(store, query, now=NOW)
    assert result.status == "fresh" and not result.requires_web_refresh
    assert [item.title for item in result.items] == ["Arsenal fresh"]
    stale = query_current_football_knowledge(store, query, now=NOW + 10000)
    assert stale.status in {"stale", "conflict"} and stale.requires_web_refresh
    assert {item.title for item in stale.items} == {"Arsenal fresh", "Arsenal old"}


def test_actual_legacy_tool_labels_stale_sqlite_results(tmp_path, monkeypatch):
    from plugins import arteta_tools

    module = load_module()
    store = make_service(module, tmp_path).sqlite_store
    item = news_item(module, "Arsenal old news", NOW - 3 * 86400)
    assert store.insert_item(item, "old")
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", SimpleNamespace(DB_PATH=store.db_path, CHROMA_DB_DIR="unused"))
    text = asyncio.run(arteta_tools._search_football_news("Arsenal", days=1))
    assert "stale" in text and "不能视为最新消息" in text
    assert item.title in text and item.url in text


@pytest.mark.parametrize("cap", [0, -1])
@pytest.mark.parametrize("global_cap", [False, True])
def test_nonpositive_candidate_cap_does_not_fetch_ingest_or_initialize_vectors(tmp_path, monkeypatch, cap, global_cap):
    module = load_module()
    service = make_service(module, tmp_path)
    async def forbidden(*args):
        pytest.fail("zero budget fetched a source")

    if global_cap:
        service = type(service)(service.sqlite_store, service.chroma_store, service.sources, forbidden, max_candidates=cap)
    service.discover = forbidden
    monkeypatch.setattr(service, "_initialize_index", lambda: pytest.fail("zero budget initialized Chroma"))
    request = FootballSourceRequest(query="Arsenal", max_candidates=10 if global_cap else cap)
    result = asyncio.run(service.run_sync(requests=[request], now=NOW))
    assert result.run.status == "success"
    assert result.sources_attempted == result.fetched_items == result.inserted_items == 0
    assert service.sqlite_store.count_news_items() == 0


@pytest.mark.parametrize("source_request,expected", [(FootballSourceRequest("Arsenal", max_candidates=2), 2), (SimpleNamespace(query="Arsenal"), 3), (None, 3)])
def test_positive_caps_limit_oversupplying_source_and_preserve_untyped_request_adapter(tmp_path, source_request, expected):
    module = load_module()
    service = make_service(module, tmp_path)
    service.max_candidates = 3

    async def excessive(source, bounded, now):
        return [news_item(module, "positive-%s" % index, now) for index in range(5)]

    service.discover = excessive
    result = asyncio.run(service.run_sync(requests=[source_request], now=NOW))
    assert result.run.status == "success" and result.inserted_items == expected
    assert service.sqlite_store.count_news_items() == expected


@pytest.mark.parametrize("stage", ["initialize", "cleanup", "ingest", "digest", "audit"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_actual_sync_storage_keeps_heartbeats_provider_loop_and_lease_until_worker_done(tmp_path, monkeypatch, stage, cancelled):
    module = load_module()
    service = make_service(module, tmp_path)
    started, resume = threading.Event(), threading.Event()
    callbacks = []
    providers = []
    target, attribute = {
        "initialize": (service, "_initialize_index"),
        "cleanup": (service, "_cleanup_expired"),
        "ingest": (service.chroma_store, "add_item"),
        "digest": (service.chroma_store, "add_digest"),
        "audit": (service.sqlite_store, "finish_sync_run"),
    }[stage]
    original = getattr(target, attribute)

    def blocked(*args, **kwargs):
        callbacks.append(threading.get_ident())
        started.set()
        assert resume.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, attribute, blocked)

    async def invoke():
        provider_loop = asyncio.get_running_loop()
        event_thread = threading.get_ident()

        async def discover(source, request, now):
            assert asyncio.get_running_loop() is provider_loop
            assert threading.get_ident() == event_thread
            providers.append(source)
            await asyncio.sleep(0)
            return [news_item(module, "async-discovery", now)]

        service.discover = discover
        task = asyncio.create_task(service.run_sync(now=NOW))
        try:
            async def wait_started():
                while not started.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(wait_started(), 2)
            assert callbacks == [callbacks[0]] and callbacks[0] != event_thread
            ticks = []
            for index in range(3):
                ticks.append(index)
                await asyncio.sleep(0)
            assert ticks == [0, 1, 2]
            if cancelled:
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done(), "cancellation must drain the outstanding storage worker"
            lease = SyncRunLease(service.sqlite_store.db_path)
            assert not lease.acquire()
            assert (await service.run_sync(now=NOW)).run.status == "skipped"
            assert await service.maintain_index("retry") is None
        finally:
            resume.set()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).run.status == "success"

    asyncio.run(invoke())
    assert len(callbacks) == 1
    audit = service.sqlite_store.latest_sync_run()
    assert audit["status"] == ("failed" if cancelled and stage != "audit" else "success")
    assert len(providers) == (0 if cancelled and stage in {"initialize", "cleanup"} else 1)
    if stage in {"ingest", "digest", "audit"} or not cancelled:
        assert service.sqlite_store.count_news_items() == 1
        assert any(value["metadata"]["kind"] == "item" for value in service.chroma_store.collection.added)
    lease = SyncRunLease(service.sqlite_store.db_path)
    assert lease.acquire()
    lease.release()

import asyncio
import logging
import sqlite3
import sys
import threading

import pytest

from plugins.arteta_football_intelligence import schema
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.run_lease import SyncRunLease
from plugins.arteta_football_intelligence.vector_index import DIGEST_BATCH_SIZE, StoredFootballNewsItem, repair_pending_indexes
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest
from test_arteta_football_news import FakeFootballNewsCollection, load_module
from test_football_sync_recovery import news_item
from test_football_sync_service import NOW, make_service


@pytest.mark.parametrize("backend", ["sqlite", "chroma", "chroma_search"])
def test_actual_legacy_agent_search_keeps_heartbeat_during_storage_read(tmp_path, monkeypatch, backend):
    from plugins.arteta_agent.tools.football_news import search_football_news
    from plugins.arteta_agent.context import ToolContext
    from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    module = load_module()
    service = make_service(module, tmp_path)
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", module)
    monkeypatch.setattr(module, "DB_PATH", service.sqlite_store.db_path)
    monkeypatch.setattr(module, "CHROMA_DB_DIR", str(tmp_path / "unused-vectors"))
    entered, release = threading.Event(), threading.Event()
    threads = []
    target = FootballNewsSQLiteStore if backend == "sqlite" else FootballNewsChromaStore
    original = target.initialize
    if backend == "sqlite":
        monkeypatch.setattr(FootballNewsChromaStore, "initialize", lambda store: None)
    monkeypatch.setattr(FootballNewsChromaStore, "search", lambda *args, **kwargs: "fallback read")

    def paused(store):
        threads.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        if backend == "sqlite":
            return original(store)

    if backend == "chroma_search":
        monkeypatch.setattr(target, "initialize", lambda store: None)

        def paused_search(*args, **kwargs):
            paused(args[0])
            return "fallback read"

        monkeypatch.setattr(target, "search", paused_search)
    else:
        monkeypatch.setattr(target, "initialize", paused)

    async def invoke():
        task = asyncio.create_task(search_football_news(ToolContext(None, None, "user", "group"), query="Arsenal"))
        try:
            async def started():
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(started(), 2)
            assert threads and threads[0] != threading.get_ident()
            ticks = []
            for index in range(3):
                ticks.append(index)
                await asyncio.sleep(0)
            assert ticks == [0, 1, 2] and not task.done()
        finally:
            release.set()
        return await asyncio.wait_for(task, 2)

    result = asyncio.run(invoke())
    assert result and (backend == "sqlite" or result == "fallback read")


def test_categorized_portal_sqlite_search_preserves_freshness_without_chroma(tmp_path, monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    module = load_module()
    service = make_service(module, tmp_path)
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", module)
    monkeypatch.setattr(module, "DB_PATH", service.sqlite_store.db_path)
    wanted = news_item(module, "Arsenal portal category match", NOW)
    unrelated = news_item(module, "Arsenal different category", NOW)
    unrelated.category = "la_liga"
    assert service.sqlite_store.insert_item(wanted, "wanted")
    assert service.sqlite_store.insert_item(unrelated, "unrelated")
    monkeypatch.setattr(FootballNewsChromaStore, "initialize", lambda store: pytest.fail("valid SQLite category result fell through to Chroma"))
    result = asyncio.run(arteta_tools._search_football_news("Arsenal", category="premier_league"))
    assert wanted.title in result and unrelated.title not in result
    assert '"verification": "fresh"' in result and wanted.url in result
    rows = service.sqlite_store.list_recent_items(14, now=NOW)
    assert all(not row["competition"] for row in rows)


def test_chroma_category_search_matches_legacy_display_form(tmp_path):
    module = load_module()
    collection = FakeFootballNewsCollection()
    store = module.FootballNewsChromaStore(collection=collection)
    collection.add(
        documents=["Title: display-form league item\nSummary: matching fact"],
        metadatas=[{
            "kind": "item", "source_type": "media", "category": "Premier League",
            "source": "source", "url": "https://example.test/story", "fetched_at": NOW,
        }],
        ids=["legacy-display-category"],
    )
    collection.add(
        documents=["Title: unrelated league item\nSummary: unrelated fact"],
        metadatas=[{
            "kind": "item", "source_type": "media", "category": "La Liga",
            "source": "source", "url": "https://example.test/unrelated", "fetched_at": NOW,
        }],
        ids=["legacy-unrelated-category"],
    )

    result = store.search("football", category="premier_league", now=NOW)

    assert "display-form league item" in result
    assert "unrelated league item" not in result


@pytest.mark.parametrize("failure", [False, True])
def test_chroma_search_empty_and_count_failure_messages_are_readable(failure):
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    collection = FakeFootballNewsCollection()
    query_calls = []

    def empty_query(**kwargs):
        query_calls.append(kwargs)
        return {"distances": [[]], "documents": [[]], "metadatas": [[]]}

    collection.query = empty_query
    if failure:
        collection.count = lambda: (_ for _ in ()).throw(RuntimeError("count failed"))
    store = FootballNewsChromaStore("unused", collection=collection)

    result = store.search("Arsenal", now=NOW)

    if failure:
        assert result == "没有找到符合时间范围的足球新闻。"
        assert len(query_calls) == 2
        assert query_calls[0]["n_results"] == 8
        assert query_calls[1]["n_results"] > query_calls[0]["n_results"]
    else:
        assert result == "足球新闻库暂无可用内容。"
        assert query_calls == []


def test_football_search_logs_only_sanitized_exception_category(monkeypatch, caplog, tmp_path):
    from plugins import arteta_tools
    from plugins.arteta_football_intelligence import storage

    module = load_module()
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", module)
    monkeypatch.setattr(module, "DB_PATH", str(tmp_path / "football.db"))
    monkeypatch.setattr(module, "CHROMA_DB_DIR", str(tmp_path / "vectors"))
    secret_error = "password=private-review-secret at D:/private/db/path"

    def fail_initialization(self):
        raise RuntimeError(secret_error)

    monkeypatch.setattr(storage.FootballNewsSQLiteStore, "initialize", fail_initialization)
    caplog.set_level(logging.WARNING, logger=arteta_tools.LOGGER.name)

    result = arteta_tools._search_football_news_sync("Arsenal", days=14)

    assert result == "足球新闻库暂时不可用。"
    assert "RuntimeError" in caplog.text
    assert "private-review-secret" not in caplog.text
    assert "D:/private/db/path" not in caplog.text


def test_primary_vector_matches_survive_oversized_compatibility_query():
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    collection = FakeFootballNewsCollection()
    collection.count = lambda: (_ for _ in ()).throw(RuntimeError("count failed"))
    collection.add(
        documents=["Title: Arsenal injury report"],
        metadatas=[{"source_type": "official_site", "fetched_at": NOW}],
        ids=["arsenal-news"],
    )
    store = FootballNewsChromaStore("unused", collection=collection)

    assert "Arsenal injury report" in store.search("Arsenal", now=NOW, n_results=1)


def test_global_candidate_cap_rotates_topics_across_service_restarts(tmp_path):
    from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest

    module = load_module()
    service = make_service(module, tmp_path)
    service.max_candidates = 1
    requests = [FootballSourceRequest(query="topic-%s" % index, max_candidates=4) for index in range(3)]
    seen = []

    async def discover(source, request, now):
        seen.append(request.query)
        return [news_item(module, request.query + "-%s" % index, now) for index in range(4)]

    for index in range(3):
        service = type(service)(service.sqlite_store, service.chroma_store, service.sources, discover, max_candidates=1)
        result = asyncio.run(service.run_sync(requests=requests, now=NOW + index))
        assert result.run.status == "success" and result.run.query_count == 1
        assert result.fetched_items == result.inserted_items == 1
    assert seen == ["topic-0", "topic-1", "topic-2"]
    rows = service.sqlite_store.list_recent_items(90, now=NOW + 3)
    assert {row["title"] for row in rows} == {"topic-%s-0" % index for index in range(3)}
    assert all(request.max_candidates == 4 for request in requests)


def test_digest_cleanup_treats_malformed_bucket_without_stable_bucket_id_as_unknown(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    pending_calls = []
    deleted = []
    old_digest = {
        "id": "football_news_digest_%s_abcdef012345" % (NOW - 130 * 86400),
        "metadata": {"fetched_at": NOW - 130 * 86400, "digest_bucket": "broken"},
    }
    monkeypatch.setattr(service.chroma_store, "get_digest_page", lambda offset, limit: [old_digest] if offset == 0 else [])
    monkeypatch.setattr(service.chroma_store, "digest_is_expired", lambda metadata, cutoff, structured_cutoff: True)
    monkeypatch.setattr(service.chroma_store, "delete_ids", lambda ids: deleted.extend(ids))
    monkeypatch.setattr(
        service.sqlite_store,
        "mark_digest_bucket_pending",
        lambda fetched, bucket, *args: pending_calls.append((fetched, bucket)),
    )
    service._cleanup_expired_digests(NOW)
    assert pending_calls == [(NOW - 130 * 86400, None)]
    assert deleted == [old_digest["id"]]


def test_portal_service_uses_configured_candidate_cap(tmp_path, monkeypatch):
    module = load_module()
    monkeypatch.setenv("ARTETA_FOOTBALL_SYNC_MAX_CANDIDATES", "7")
    sqlite_store = module.FootballNewsSQLiteStore(str(tmp_path / "portal-cap.db"))
    sqlite_store.initialize()
    chroma_store = module.FootballNewsChromaStore(collection=FakeFootballNewsCollection())
    service = module.build_sync_service([{"id": "bounded-source"}], sqlite_store, chroma_store)
    assert service.max_candidates == 7

    observed_limits = []

    async def discover(source, request, now):
        observed_limits.append(request.max_candidates)
        return [news_item(module, "configured-cap-%s" % index, now) for index in range(20)]

    service.discover = discover
    result = asyncio.run(service.run_sync(
        requests=[FootballSourceRequest(query="Arsenal", max_candidates=100)], now=NOW,
    ))

    assert observed_limits == [7]
    assert result.fetched_items == result.inserted_items == 7
    assert service.sqlite_store.count_news_items() == 7


def test_lazy_source_timeout_advances_persisted_source_request_cursor(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    service.sources = [{"id": "cursor-source", "timeout_seconds": 0.02}]
    requests = [
        FootballSourceRequest(query="first-pair", max_candidates=1),
        FootballSourceRequest(query="later-pair", max_candidates=1),
    ]
    seen = []

    async def discover(source, request, now):
        seen.append(request.query)
        if request.query == "first-pair":
            def blocked_candidates():
                import time
                time.sleep(0.05)
                yield news_item(module, "late-first-pair", now)
            return blocked_candidates()
        return [news_item(module, "later-pair-result", now)]

    service.discover = discover
    first = asyncio.run(service.run_sync(requests=requests, now=NOW))
    second = asyncio.run(service.run_sync(requests=requests, now=NOW + 1))
    third = asyncio.run(service.run_sync(requests=requests, now=NOW + 2))

    assert first.run.status == "failed"
    assert second.inserted_items == 1
    assert seen[0:2] == ["first-pair", "later-pair"]
    assert seen[3] == "later-pair"
    assert third.sources_attempted == 2


def test_small_global_budget_visits_every_source_topic_pair_across_restarts(tmp_path):
    from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest

    module = load_module()
    service = make_service(module, tmp_path)
    sources = [{"id": "source-%s" % index} for index in range(3)]
    requests = [FootballSourceRequest(query="topic-%s" % index, max_candidates=4) for index in range(2)]
    seen = []

    async def discover(source, request, now):
        seen.append((source["id"], request.query))
        assert request.max_candidates == 1
        return [news_item(module, source["id"] + request.query, now)]

    for index in range(6):
        service = type(service)(service.sqlite_store, service.chroma_store, sources, discover, max_candidates=1)
        result = asyncio.run(service.run_sync(requests=requests, now=NOW + index))
        assert result.run.status == "success"
        assert result.fetched_items == result.inserted_items == 1
        assert result.sources_attempted == 1
    assert seen == [(source["id"], request.query) for request in requests for source in sources]
    assert service.sqlite_store.count_news_items() == 6
    assert all(request.max_candidates == 4 for request in requests)


def test_sync_consumes_lazy_source_iterables_off_event_loop(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    entered, release = threading.Event(), threading.Event()
    iterator_threads = []

    async def discover(source, request, now):
        def candidates():
            iterator_threads.append(threading.get_ident())
            entered.set()
            assert release.wait(5)
            yield news_item(module, "lazy candidate", now)
        return candidates()

    service.discover = discover

    async def invoke():
        task = asyncio.create_task(service.run_sync(now=NOW))
        try:
            async def started():
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(started(), 2)
            assert iterator_threads[0] != threading.get_ident()
            ticks = []
            for index in range(3):
                ticks.append(index)
                await asyncio.sleep(0)
            assert ticks == [0, 1, 2] and not task.done()
        finally:
            release.set()
        return await asyncio.wait_for(task, 2)

    result = asyncio.run(invoke())

    assert result.run.status == "success"
    assert result.run.failed_source_count == 0
    assert iterator_threads


def test_sync_ingests_candidates_yielded_before_lazy_source_failure(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)

    async def discover(source, request, now):
        def candidates():
            yield news_item(module, "candidate before source failure", now)
            raise RuntimeError("provider stream ended unexpectedly")
        return candidates()

    service.discover = discover
    result = asyncio.run(service.run_sync(now=NOW))

    assert result.run.status == "failed"
    assert result.run.failed_source_count == 1
    assert result.fetched_items == result.inserted_items == 1
    assert service.sqlite_store.count_news_items() == 1
    assert "RuntimeError" in result.run.error_summary


def test_lazy_source_timeout_keeps_worker_lease_until_iterator_finishes(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    entered, release_iterator = threading.Event(), threading.Event()
    iterator_finished, audit_entered, release_audit = threading.Event(), threading.Event(), threading.Event()
    finish_sync_run = service.sqlite_store.finish_sync_run

    def paused_finish_sync_run(*args, **kwargs):
        audit_entered.set()
        assert release_audit.wait(5)
        return finish_sync_run(*args, **kwargs)

    service.sqlite_store.finish_sync_run = paused_finish_sync_run

    async def discover(source, request, now):
        def candidates():
            entered.set()
            release_iterator.wait(5)
            iterator_finished.set()
            yield news_item(module, "timed-out lazy candidate", now)
        return candidates()

    service.discover = discover
    service.sources = [type("LazySource", (), {"timeout_seconds": 0.02})()]

    async def invoke():
        task = asyncio.create_task(service.run_sync(now=NOW))
        try:
            async def wait_for_events(*events):
                for event in events:
                    await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(None, event.wait, 2),
                        2,
                    )

            await wait_for_events(entered, audit_entered)
            lease = SyncRunLease(service.sqlite_store.db_path)
            assert not lease.acquire()
            release_iterator.set()
            await wait_for_events(iterator_finished)
            await asyncio.sleep(0.02)
            assert not lease.acquire(), "lease released before final run audit completed"
            release_audit.set()
            result = await asyncio.wait_for(task, 1)
            assert result.run.status == "failed"
            assert result.run.failed_source_count == 1
        finally:
            release_iterator.set()
            release_audit.set()
        for _ in range(200):
            lease = SyncRunLease(service.sqlite_store.db_path)
            if lease.acquire():
                lease.release()
                return
            await asyncio.sleep(0.001)
        pytest.fail("lazy discovery worker did not release its lease")

    asyncio.run(invoke())


def test_item_cleanup_deletes_expired_backlog_in_bounded_vector_batches(tmp_path, monkeypatch):
    from plugins.arteta_football_intelligence.sync_service import DIGEST_CLEANUP_PAGE_SIZE

    module = load_module()
    service = make_service(module, tmp_path)
    identities = []
    for index in range(DIGEST_CLEANUP_PAGE_SIZE * 2 + 7):
        identity = "expired-item-%s" % index
        item = news_item(module, identity, NOW - 130 * 86400)
        assert service.sqlite_store.insert_item(item, identity)
        identities.append(identity)
    delete_ids = service.chroma_store.delete_ids
    batches = []

    def bounded_delete(batch):
        batches.append(list(batch))
        assert len(batch) <= DIGEST_CLEANUP_PAGE_SIZE
        delete_ids(batch)

    monkeypatch.setattr(service.chroma_store, "delete_ids", bounded_delete)

    assert service._cleanup_expired(NOW) == len(identities)
    assert sum(len(batch) for batch in batches) == len(identities)
    assert max(map(len, batches)) <= DIGEST_CLEANUP_PAGE_SIZE
    assert service.sqlite_store.count_news_items() == 0


def test_digest_attempt_write_failure_stops_pass_and_later_retry_writes_digest(tmp_path, monkeypatch):
    from plugins.arteta_football_intelligence.vector_index import write_pending_digests

    module = load_module()
    service = make_service(module, tmp_path)
    assert service.sqlite_store.insert_item(news_item(module, "pending digest", NOW), "pending-digest")
    service.sqlite_store.mark_index_status("pending-digest", "ready")
    original = service.sqlite_store.mark_digest_attempted
    attempts = []

    def locked(identities, *unused, **unused_kwargs):
        attempts.append(identities)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(service.sqlite_store, "mark_digest_attempted", locked)
    result = write_pending_digests(service.sqlite_store, service.chroma_store)
    assert len(attempts) == 1
    assert result["failed"] == 1 and result["written"] == 0
    row = service.sqlite_store.list_recent_items(14, now=NOW)[0]
    assert row["digest_status"] == "pending" and row["digest_attempted_at"] == 0
    monkeypatch.setattr(service.sqlite_store, "mark_digest_attempted", original)
    retried = write_pending_digests(service.sqlite_store, service.chroma_store)
    assert retried["failed"] == 0 and retried["written"] == 1
    assert service.sqlite_store.list_recent_items(14, now=NOW)[0]["digest_status"] == "written"
    assert any(item["metadata"].get("kind") == "daily_digest" for item in service.chroma_store.collection.added)


def test_digest_persisted_cursor_retries_skipped_timestamp_under_continuous_arrivals(tmp_path, monkeypatch):
    import plugins.arteta_football_intelligence.vector_index as vector_index
    from plugins.arteta_football_intelligence.vector_index import write_pending_digests

    module = load_module()
    service = make_service(module, tmp_path)
    store, chroma = service.sqlite_store, service.chroma_store
    first_time, skipped_time = NOW - 60, NOW - 30
    for title, fetched_at, identity in (
        ("first bucket row", first_time, "bucket-first"),
        ("different timestamp in bucket", skipped_time, "bucket-middle"),
        ("later same timestamp", first_time, "bucket-later"),
    ):
        assert store.insert_item(news_item(module, title, fetched_at), identity)
    monkeypatch.setattr(vector_index, "DIGEST_BATCH_SIZE", 3)
    monkeypatch.setattr(vector_index, "DIGEST_MAX_WORK_ROWS", 4)
    first_pass = write_pending_digests(store, chroma)
    assert first_pass["written"] == 1
    assert store.digest_retry_position() == (1, 3)
    store = module.FootballNewsSQLiteStore(store.db_path)
    store.initialize()
    assert store.insert_item(news_item(module, "continuous high id arrival", NOW), "high-arrival")
    second_pass = write_pending_digests(store, chroma)
    assert second_pass["written"] == 1
    assert any("different timestamp in bucket" in item["document"] for item in chroma.collection.added)
    assert write_pending_digests(store, chroma)["written"] == 1
    assert any("continuous high id arrival" in item["document"] for item in chroma.collection.added)


def test_corrupt_digest_timestamp_is_recovered_from_stable_id_and_cleanup_continues(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - 130 * 86400
    item = news_item(module, "recoverable expired digest", old_time)
    item.source_type = "legacy_portal"
    assert service.sqlite_store.insert_item(item, "digest-member")
    service.sqlite_store.mark_index_status("digest-member", "ready")
    row = service.sqlite_store.list_recent_items(365, now=NOW)[0]
    bucket = (row["id"] - 1) // DIGEST_BATCH_SIZE
    record = {
        "id": "football_news_digest_%d_bucket_%d" % (old_time, bucket),
        "metadata": {"fetched_at": "corrupt", "digest_bucket": "corrupt", "source_type": "legacy_portal"},
    }
    deleted, requeued = [], []
    unknown = {"id": "unknown-digest", "metadata": {"fetched_at": "corrupt"}}
    monkeypatch.setattr(service.chroma_store, "get_digest_page", lambda offset, limit: [unknown, record] if offset == 0 else [])
    monkeypatch.setattr(service.chroma_store, "delete_ids", lambda ids: deleted.extend(ids))
    monkeypatch.setattr(
        service.sqlite_store, "mark_digest_bucket_pending",
        lambda fetched, row_bucket, *args: requeued.append((fetched, row_bucket)),
    )
    service._cleanup_expired_digests(NOW)
    assert requeued == [(old_time, bucket)]
    assert deleted == [record["id"]]


@pytest.mark.parametrize("action", ["retry", "rebuild"])
@pytest.mark.parametrize("failure", ["before_vector_delete", "after_vector_delete"])
def test_retention_increase_restores_cleanup_pending_facts_and_actual_vectors(tmp_path, monkeypatch, action, failure):
    module = load_module()
    service = make_service(module, tmp_path)
    service.structured_retention_days = 120
    retained = news_item(module, "retained after policy change", NOW - 130 * 86400)
    retained.source_type = "media"
    expired = news_item(module, "still expired portal", NOW - 130 * 86400)
    expired.source_type = "legacy_portal"
    for item, identity in [(retained, "retained"), (expired, "expired")]:
        assert service.sqlite_store.insert_item(item, identity)
        row = next(row for row in service.sqlite_store.list_recent_items(3650, now=NOW) if row["chroma_id"] == identity)
        service.chroma_store.add_item(StoredFootballNewsItem(row))
    before = next(row for row in service.sqlite_store.list_recent_items(3650, now=NOW) if row["chroma_id"] == "retained")

    def fail(*args, **kwargs):
        raise RuntimeError("cleanup failure")

    target, attribute = (service.chroma_store, "delete_ids") if failure == "before_vector_delete" else (service.sqlite_store, "delete_older_than")
    with monkeypatch.context() as patch:
        patch.setattr(target, attribute, fail)
        with pytest.raises(RuntimeError, match="cleanup failure"):
            service._cleanup_expired(NOW)
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 2
    assert service.chroma_store.contains_item("retained") is (failure == "before_vector_delete")
    service = type(service)(
        service.sqlite_store, service.chroma_store, service.sources, service.discover,
        retention_days=90, structured_retention_days=150,
    )
    result = asyncio.run(service.maintain_index(action))
    assert result["failed"] == 0
    rows = service.sqlite_store.list_recent_items(3650, now=NOW)
    assert len(rows) == 1 and rows[0]["chroma_id"] == "retained" and rows[0]["index_status"] == "ready"
    for field in ("id", "title", "url", "summary", "fetched_at", "published_at", "content_hash"):
        assert rows[0][field] == before[field]
    assert service.chroma_store.contains_item("retained") and not service.chroma_store.contains_item("expired")
    vector = next(value for value in service.chroma_store.collection.added if value["id"] == "retained")
    assert retained.title in vector["document"] and vector["metadata"]["url"] == retained.url
    visible = query_current_football_knowledge(service.sqlite_store, FootballKnowledgeQuery(query="retained"), now=NOW)
    assert visible.status == "stale" and visible.items[0].title == retained.title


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
            remove_fixture_column(conn, "football_news_items", "digest_attempted_at")
        elif missing == "lease_owner":
            remove_fixture_column(conn, "football_sync_runs", "lease_owner")
        else:
            conn.execute("DROP INDEX idx_football_news_digest_retry")
        conn.execute("DROP TRIGGER football_news_index_status_insert")
        conn.execute("DROP TRIGGER football_news_index_status_update")
        conn.execute("DROP TRIGGER football_news_chroma_id_insert")
        conn.execute("DROP TRIGGER football_news_chroma_id_update")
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


def remove_fixture_column(conn, table, missing):
    definitions = []
    columns = []
    for unused, name, column_type, not_null, default, primary in conn.execute("PRAGMA table_info(%s)" % table):
        if name == missing:
            continue
        columns.append(name)
        definition = name + " " + column_type
        if primary:
            definition += " PRIMARY KEY"
        if not_null:
            definition += " NOT NULL"
        if default is not None:
            definition += " DEFAULT " + default
        definitions.append(definition)
    if table == "football_news_items":
        definitions.append("UNIQUE(url)")
    objects = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL",
        (table,),
    ).fetchall()
    conn.execute("CREATE TABLE old_fixture (%s)" % ", ".join(definitions))
    names = ", ".join(columns)
    conn.execute("INSERT INTO old_fixture (%s) SELECT %s FROM %s" % (names, names, table))
    conn.execute("DROP TABLE " + table)
    conn.execute("ALTER TABLE old_fixture RENAME TO " + table)
    for name, statement in objects:
        if missing == "digest_attempted_at" and name == "idx_football_news_digest_retry_cursor":
            continue
        conn.execute(statement)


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
    assert store.insert_item(first, "first-legacy-vector")
    assert store.insert_item(later, "later-legacy-vector")
    with sqlite3.connect(store.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="duplicate football chroma id"):
            conn.execute("UPDATE football_news_items SET chroma_id = 'first-legacy-vector' WHERE url = ?", (later.url,))
        with pytest.raises(sqlite3.IntegrityError, match="duplicate football chroma id"):
            conn.execute(
                "INSERT INTO football_news_items (chroma_id, url, title, source, category, published_at, fetched_at, content_hash) "
                "VALUES ('first-legacy-vector', 'https://example.invalid/new', 'new fact', 'source', 'premier_league', ?, ?, 'new-hash')",
                (NOW, NOW),
            )
        conn.execute("DROP TRIGGER football_news_chroma_id_insert")
        conn.execute("DROP TRIGGER football_news_chroma_id_update")
        conn.execute("UPDATE football_news_items SET chroma_id = 'shared-legacy-vector'")
    store.initialize()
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


def test_ingestion_reassigns_occupied_deterministic_vector_id_without_losing_fact(tmp_path):
    from plugins.arteta_football_intelligence.ingestion import FootballIngestionService
    from plugins.arteta_football_intelligence.vector_index import build_item_chroma_id

    module = load_module()
    service = make_service(module, tmp_path)
    item = news_item(module, "new independent football fact", NOW)
    occupied_id = build_item_chroma_id(item)
    legacy_item = news_item(module, "unrelated legacy fact", NOW - 1)
    assert service.sqlite_store.insert_item(legacy_item, occupied_id)
    service.chroma_store.collection.add(
        ["Title: " + legacy_item.title],
        [{"kind": "item", "url": legacy_item.url, "fetched_at": legacy_item.fetched_at}],
        [occupied_id],
    )

    outcome = FootballIngestionService(service.sqlite_store, service.chroma_store).ingest_item(item)

    stored = service.sqlite_store.find_existing_item(item)
    assert outcome.inserted and outcome.index_status == "ready"
    assert stored["chroma_id"] != occupied_id
    vectors = service.chroma_store.collection.added
    vector = next(value for value in vectors if value["id"] == stored["chroma_id"])
    legacy_vector = next(value for value in vectors if value["id"] == occupied_id)
    assert "Title: " + item.title in vector["document"]
    assert "Title: " + legacy_item.title in legacy_vector["document"]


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
    assert collection.request_limits == [1, min(100, collection.count())]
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
    assert collection.request_limits == [2, min(100, collection.count())]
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

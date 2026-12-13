import asyncio
import copy
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_arteta_football_news import FakeFootballNewsCollection, load_module
from test_football_sync_service import NOW, SOURCE, args, event, fetch_news, make_service
from plugins.arteta_football_intelligence.config import load_source_config
from plugins.arteta_football_intelligence.entities import load_entity_catalog
from plugins.arteta_football_intelligence.orchestrator import FootballSyncOrchestrator
from plugins.arteta_football_intelligence.vector_index import repair_pending_indexes


def news_item(module, title, fetched_at):
    return module.NewsItem(
        title, "https://example.test/" + title, "source", "premier_league",
        "summary " + title, fetched_at, fetched_at,
    ).with_hash()


def test_retention_deletes_orphan_digest_even_after_sqlite_facts_are_gone(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = news_item(module, "expired-digest", old_time)
    digest_id = service.chroma_store.add_digest([old], old_time)
    assert service.sqlite_store.count_news_items() == 0
    assert service.chroma_store.contains_item(digest_id)
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "success"
    assert result.inserted_items == 1 and result.digest_written
    assert not service.chroma_store.contains_item(digest_id)
    digests = [
        item for item in service.chroma_store.collection.added
        if item["metadata"]["kind"] == "daily_digest"
    ]
    assert len(digests) == 1 and digests[0]["metadata"]["fetched_at"] == NOW


@pytest.mark.parametrize("failure_mode", ["exception", "incomplete"])
def test_expired_digest_and_facts_remain_recoverable_until_vector_deletion_confirmed(tmp_path, failure_mode):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    assert asyncio.run(service.run_sync(now=old_time)).inserted_items == 1
    old_vectors = {item["id"] for item in service.chroma_store.collection.added}
    assert len(old_vectors) == 2
    collection = service.chroma_store.collection
    delete = collection.delete

    def fail_delete(ids):
        if failure_mode == "exception":
            raise RuntimeError("vector deletion unavailable")

    collection.delete = fail_delete
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.run.status == "partial" and first.cleanup_warning
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 1
    assert old_vectors.issubset({item["id"] for item in collection.added})
    assert "没有找到" in service.chroma_store.search("news", now=NOW)
    collection.delete = delete
    retried = asyncio.run(service.run_sync(now=NOW + 60))
    assert retried.run.status == "success" and retried.cleanup_deleted == 1
    assert not old_vectors.intersection({item["id"] for item in collection.added})
    assert service.sqlite_store.count_news_items() == 1
    assert retried.inserted_items == 1 and retried.digest_written


def test_rebuild_restores_lost_digest_with_original_identity_and_facts(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW)).digest_written
    before_rows = service.sqlite_store.list_recent_items(90, now=NOW)
    before_vectors = list(service.chroma_store.collection.added)
    service.chroma_store.collection.added = []
    result = asyncio.run(service.maintain_index("rebuild"))
    assert result["rebuilt"] == 1 and result["digests_written"] == 1 and result["failed"] == 0
    assert service.chroma_store.collection.added == before_vectors
    after_rows = service.sqlite_store.list_recent_items(90, now=NOW)
    for key in ("chroma_id", "url", "title", "summary", "content_hash", "fetched_at", "published_at", "digest_status"):
        assert after_rows[0][key] == before_rows[0][key]
    assert not asyncio.run(service.run_sync(now=NOW + 60)).digest_written


def test_failed_rebuild_digest_is_retried_by_later_sync(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW)).digest_written
    service.chroma_store.collection.added = []
    add_digest = service.chroma_store.add_digest
    service.chroma_store.add_digest = lambda *unused: (_ for _ in ()).throw(RuntimeError("digest offline"))
    rebuilt = asyncio.run(service.maintain_index("rebuild"))
    assert rebuilt["rebuilt"] == 1 and rebuilt["failed"] == 1
    assert len(rebuilt["digest_errors"]) == 1
    assert "digest row=1 vector=" in rebuilt["digest_errors"][0]
    assert "cause=RuntimeError" in rebuilt["digest_errors"][0]
    assert "digest offline" not in str(rebuilt["digest_errors"])
    assert len(service.sqlite_store.list_pending_digest_items()) == 1
    service.chroma_store.add_digest = add_digest
    result = asyncio.run(service.run_sync(now=NOW + 60))
    assert result.run.status == "success" and result.digest_written
    assert service.sqlite_store.list_pending_digest_items() == []
    assert len(service.chroma_store.collection.added) == 2


def test_failed_digest_batch_does_not_starve_later_batches_beyond_default_page(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - 60
    for index in range(101):
        item = news_item(module, "older-" + str(index), old_time)
        assert service.sqlite_store.insert_item(item, service.chroma_store.add_item(item))
    fresh = news_item(module, "later", NOW - 1)
    assert service.sqlite_store.insert_item(fresh, service.chroma_store.add_item(fresh))
    add_digest = service.chroma_store.add_digest
    attempted_times = []

    def fail_old_batch(items, fetched_at):
        attempted_times.append(fetched_at)
        if fetched_at == old_time:
            raise RuntimeError("old batch cannot be written yet")
        return add_digest(items, fetched_at)

    service.chroma_store.add_digest = fail_old_batch
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.run.status == "partial" and first.digest_warning and first.digest_written
    assert attempted_times == [old_time] * 4 + [NOW - 1, NOW]
    assert len(service.sqlite_store.list_pending_digest_items(limit=None)) == 101
    digests = [
        item for item in service.chroma_store.collection.added
        if item["metadata"]["kind"] == "daily_digest"
    ]
    assert len(digests) == 2
    assert any("later" in item["document"] for item in digests)
    service.chroma_store.add_digest = add_digest
    second = asyncio.run(service.run_sync(now=NOW + 60))
    assert second.run.status == "success" and second.digest_written
    assert service.sqlite_store.list_pending_digest_items(limit=None) == []
    old_digests = [
        item for item in service.chroma_store.collection.added
        if item["metadata"]["kind"] == "daily_digest" and item["metadata"]["fetched_at"] == old_time
    ]
    assert len(old_digests) == 4
    assert all(sum(("older-%s｜" % index) in item["document"] for item in old_digests) == 1 for index in range(101))
    assert service.sqlite_store.count_news_items() == 103


def test_retry_rotates_past_persistent_failures_and_pending_rows_with_frozen_clock(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    monkeypatch.setattr("plugins.arteta_football_intelligence.storage.time.time", lambda: NOW)
    for index in range(5):
        item = news_item(module, "item-" + str(index), NOW - index)
        assert service.sqlite_store.insert_pending_item(item, "id-" + str(index))
        if index % 2:
            service.sqlite_store.mark_index_status("id-" + str(index), "failed")
    add_item = service.chroma_store.add_item
    attempted = []

    def fail_some(item):
        attempted.append(item.stored_chroma_id)
        if item.title in ("item-4", "item-3"):
            raise RuntimeError("persistent failure")
        return add_item(item)

    service.chroma_store.add_item = fail_some
    first = repair_pending_indexes(service.sqlite_store, service.chroma_store, limit=2)
    second = repair_pending_indexes(service.sqlite_store, service.chroma_store, limit=2)
    third = repair_pending_indexes(service.sqlite_store, service.chroma_store, limit=2)
    assert {key: first[key] for key in ("attempted", "repaired", "failed")} == {"attempted": 2, "repaired": 0, "failed": 2}
    assert len(first["errors"]) == 2 and all("cause=RuntimeError" in error for error in first["errors"])
    assert second == {"attempted": 2, "repaired": 2, "failed": 0}
    assert third["repaired"] == 1
    assert set(attempted[:5]) == {"id-" + str(index) for index in range(5)}
    assert service.sqlite_store.count_items_by_index_status("ready") == 3
    assert service.sqlite_store.count_items_by_index_status("failed") == 2
    assert all(service.chroma_store.contains_item("id-" + str(index)) for index in range(3))
    assert service.sqlite_store.count_news_items() == 5


@pytest.mark.parametrize("action", ["retry", "rebuild"])
def test_structured_maintenance_honors_configured_retention(tmp_path, action):
    module = load_module()
    portal_service = make_service(module, tmp_path)
    for title, fetched_at in (("expired", NOW - 4 * 86400), ("fresh", NOW)):
        item = news_item(module, title, fetched_at)
        item.source_type = "media"
        chroma_id = portal_service.chroma_store.add_item(item)
        assert portal_service.sqlite_store.insert_item(item, chroma_id)
        if title == "expired":
            portal_service.sqlite_store.mark_index_status(chroma_id, "failed")
    orchestrator = FootballSyncOrchestrator(
        portal_service.sqlite_store, portal_service.chroma_store, [],
        load_source_config(""), load_entity_catalog(""),
        settings=SimpleNamespace(max_candidates=20, retention_days=3),
    )
    result = asyncio.run(orchestrator.service.maintain_index(action))
    assert result["failed"] == 0
    rows = portal_service.sqlite_store.list_recent_items(90, now=NOW)
    assert [row["title"] for row in rows] == ["fresh"]
    assert all("expired" not in item["document"] for item in portal_service.chroma_store.collection.added)
    assert portal_service.chroma_store.contains_item(rows[0]["chroma_id"])


def test_initial_chroma_failure_is_audited_for_manual_and_scheduled_paths_then_recovers(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    store = service.sqlite_store
    index = service.chroma_store
    initialize = index.initialize
    offline = [True]

    def initialize_index():
        if offline[0]:
            raise RuntimeError("initial Chroma unavailable")
        initialize()

    index.initialize = initialize_index
    monkeypatch.setattr(module, "get_default_sqlite_store", lambda: store)
    monkeypatch.setattr(module, "FootballNewsChromaStore", lambda *unused: index)
    module._default_sync_service = None
    cached = module.get_default_sync_service()
    cached.sources = [SOURCE]
    cached.discover = service.discover
    assert store.latest_sync_run() == {}
    run_ids = []
    for handler in (
        lambda: module.handle_sync_football_intelligence(None, event(module.ADMIN_QQ), args()),
        module.football_news_morning_job, module.football_news_evening_job,
    ):
        asyncio.run(handler())
        latest = store.latest_sync_run()
        assert latest["status"] == "failed" and "RuntimeError" in latest["error_summary"]
        run_ids.append(latest["run_id"])
    assert len(set(run_ids)) == 3 and store.count_news_items() == 0
    assert "足球情报同步失败" in module.sync_football_intelligence_cmd.messages[-1]
    offline[0] = False
    recovered = asyncio.run(module.run_default_sync())
    assert recovered.run.status == "success" and recovered.inserted_items == 1 and recovered.digest_written
    assert store.latest_successful_sync_run()["run_id"] == recovered.run.run_id


def test_empty_explicit_requests_are_audited_noop_without_index_or_source_access(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW)).inserted_items == 1
    old_time = NOW - (service.retention_days + 1) * 86400
    expired = news_item(module, "expired-noop", old_time)
    expired_id = service.chroma_store.add_item(expired)
    assert service.sqlite_store.insert_pending_item(expired, expired_id)
    digest_id = service.chroma_store.add_digest([expired], old_time)
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        rows = conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall()
    vectors = copy.deepcopy(service.chroma_store.collection.added)
    monkeypatch.setattr(service.chroma_store, "initialize", lambda: pytest.fail("no-op index initialization"))
    monkeypatch.setattr(service, "discover", lambda *unused: pytest.fail("no-op source access"))
    result = asyncio.run(service.run_sync(requests=[], now=NOW + 60))
    assert result.run.status == "success" and result.run.query_count == 0
    assert result.sources_attempted == 0 and result.inserted_items == 0
    assert service.sqlite_store.latest_sync_run()["run_id"] == result.run.run_id
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        assert conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall() == rows
    assert service.chroma_store.collection.added == vectors
    assert service.chroma_store.contains_item(expired_id)
    assert service.chroma_store.contains_item(digest_id)


def test_direct_structured_import_applies_sqlite_compat_before_lazy_chroma_import():
    script = """
import builtins, sqlite3, sys, types
patched = types.ModuleType('pysqlite3')
patched.__dict__.update(vars(sqlite3))
patched.sqlite_version_info = (3, 45, 0)
old = types.ModuleType('sqlite3')
old.sqlite_version_info = (3, 34, 0)
sys.modules['sqlite3'] = old
sys.modules['pysqlite3'] = patched
original_import = builtins.__import__
chroma_imports = []
def controlled_import(name, *args, **kwargs):
    if name in ('chromadb', 'chromadb.config'):
        assert sys.modules['sqlite3'] is patched
        chroma_imports.append(name)
        if name == 'chromadb':
            return types.SimpleNamespace(PersistentClient=lambda **options: types.SimpleNamespace(
                get_collection=lambda name: object()))
        return types.SimpleNamespace(Settings=lambda **options: None)
    return original_import(name, *args, **kwargs)
builtins.__import__ = controlled_import
from plugins.arteta_football_intelligence.orchestrator import FootballSyncOrchestrator
from plugins.arteta_football_intelligence.storage import sqlite3 as storage_sqlite
from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore
assert storage_sqlite is patched
assert chroma_imports == []
store = FootballNewsChromaStore('unused-no-real-client')
store.initialize()
assert chroma_imports == ['chromadb', 'chromadb.config']
assert store.collection is not None
"""
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stdout + completed.stderr

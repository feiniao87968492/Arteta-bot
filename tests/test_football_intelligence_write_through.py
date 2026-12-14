import asyncio
import inspect
import json
import logging
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.result import TOOL_STATUS_ERROR, TOOL_STATUS_OK, ToolResult
from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore


class RecordingChromaStore(object):
    def __init__(self):
        self.items = []

    def add_item(self, item):
        self.items.append(item)
        return "ok"


def make_context(**kwargs):
    data = {
        "bot": None,
        "event": None,
        "user_id": "user-1",
        "group_id": "group-1",
        "nickname": "Tester",
        "raw_message": "Arsenal Saka injury latest",
        "reply_text": "",
        "is_group": True,
        "is_admin": False,
        "request_id": "req-1",
        "extra": {},
    }
    data.update(kwargs)
    return ToolContext(**data)


def source_result(url="https://www.arsenal.com/news/saka-update"):
    return ToolResult(
        name="web_search",
        permission="safe_read",
        status=TOOL_STATUS_OK,
        content="visible text is not the write-through API",
        metadata={
            "tool": "web_search",
            "sources": [{
                "title": "Arsenal confirm Saka injury update",
                "url": url,
                "snippet": "Bukayo Saka returned to training after injury.",
                "published_time": "2026-05-23T12:30:00Z",
                "source_name": "Arsenal",
                "backend": "grok",
                "fetched": True,
            }],
        },
    )


@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
@pytest.mark.parametrize("fails", [False, True])
def test_cancelled_write_through_observes_worker_outcome_and_keeps_lease(tmp_path, monkeypatch, caplog, interruption, fails):
    from plugins.arteta_football_intelligence import write_through
    from plugins.arteta_football_intelligence.run_lease import SyncRunLease

    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    chroma = RecordingChromaStore()
    entered, release = threading.Event(), threading.Event()
    secret = "token=private-test-secret https://private.example/path"

    def default_stores():
        entered.set()
        assert release.wait(timeout=5)
        if fails:
            raise RuntimeError(secret)
        return store, chroma

    monkeypatch.setattr(write_through, "storage_paths", lambda: (store.db_path, "unused"))
    monkeypatch.setattr(write_through, "_default_stores", default_stores)
    loop_errors = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: loop_errors.append(context))
        task = asyncio.create_task(write_through.ingest_tool_observation(
            "web_search", source_result(), {"is_football": True, "is_group": True}, now=1780000000,
        ))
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
            assert not SyncRunLease(store.db_path).acquire()
        finally:
            release.set()

        async def completed():
            while True:
                outcome = any("worker failed" in record.message for record in caplog.records) if fails else bool(chroma.items)
                lease = SyncRunLease(store.db_path)
                if lease.acquire():
                    lease.release()
                    if outcome:
                        return
                await asyncio.sleep(0.001)

        await asyncio.wait_for(completed(), 2)
        await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger=write_through.__name__):
        asyncio.run(run())
    messages = [record.message for record in caplog.records if "worker failed" in record.message]
    assert messages == (["[FootballWriteThrough] worker failed cause=RuntimeError"] if fails else [])
    assert "private-test-secret" not in caplog.text and secret not in caplog.text
    assert store.count_news_items() == (0 if fails else 1)
    assert loop_errors == []


def test_sync_lease_uses_same_lock_for_symlinked_database_paths(tmp_path):
    from plugins.arteta_football_intelligence.run_lease import SyncRunLease

    target = tmp_path / "canonical.db"
    target.touch()
    alias = tmp_path / "alias.db"
    try:
        os.symlink(str(target), str(alias))
    except (OSError, NotImplementedError) as exc:
        pytest.skip("symlink creation is unavailable: %s" % type(exc).__name__)
    canonical_lease = SyncRunLease(str(target))
    alias_lease = SyncRunLease(str(alias))
    assert canonical_lease.path == alias_lease.path
    assert canonical_lease.acquire()
    try:
        assert not alias_lease.acquire()
    finally:
        canonical_lease.release()


def test_write_through_ingests_structured_football_web_source(tmp_path):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    sqlite_store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    sqlite_store.initialize()
    chroma_store = RecordingChromaStore()

    result = asyncio.run(ingest_tool_observation(
        "web_search",
        source_result(),
        {"is_football": True, "query": "Saka injury", "request_id": "req-1"},
        sqlite_store=sqlite_store,
        chroma_store=chroma_store,
        now=1780000000,
    ))

    rows = sqlite_store.list_recent_items(days=90, now=1780000100)
    assert result.accepted == 1
    assert result.rejected == 0
    assert rows[0]["canonical_url"] == "https://www.arsenal.com/news/saka-update"
    assert rows[0]["event_type"] == "injury"
    assert rows[0]["index_status"] == "ready"
    assert chroma_store.items[0].title == "Arsenal confirm Saka injury update"


@pytest.mark.parametrize(("url", "fetched", "reason"), [
    ("https://attacker.example/news/injected", True, "source_below_trust_threshold"),
    ("https://unlisted.arsenal.com/news/injected", True, "source_below_trust_threshold"),
    ("https://www.arsenal.com/news/injected", False, "article_not_fetched"),
])
def test_write_through_rejects_untrusted_public_source_before_shared_persistence(tmp_path, url, fetched, reason):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    sqlite_store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    sqlite_store.initialize()
    chroma_store = RecordingChromaStore()
    observation = source_result(url=url)
    observation.metadata["sources"][0]["fetched"] = fetched
    result = asyncio.run(ingest_tool_observation(
        "web_search",
        observation,
        {"is_football": True, "query": "Saka injury", "is_group": True},
        sqlite_store=sqlite_store,
        chroma_store=chroma_store,
        now=1780000000,
    ))

    assert result.accepted == 0
    assert result.rejected == 1
    assert reason in result.reason_codes
    assert sqlite_store.list_recent_items(days=120, now=1780000100) == []
    assert chroma_store.items == []


@pytest.mark.parametrize("missing_store", ["sqlite", "chroma"])
def test_write_through_rejects_partial_store_injection_before_defaults(tmp_path, monkeypatch, missing_store):
    from plugins.arteta_football_intelligence import write_through
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    sqlite_store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    sqlite_store.initialize()
    chroma_store = RecordingChromaStore()
    monkeypatch.setattr(write_through, "_default_stores", lambda: pytest.fail("partial injection must fail closed"))
    options = {"sqlite_store": sqlite_store, "chroma_store": chroma_store}
    options[missing_store + "_store"] = None

    result = asyncio.run(ingest_tool_observation(
        "web_search", source_result(), {"is_football": True, "query": "Saka injury"},
        now=1780000000, **options
    ))

    assert result.accepted == 0 and result.rejected == 1
    assert result.reason_codes == ["partial_store_configuration"]
    assert sqlite_store.count_news_items() == 0
    assert chroma_store.items == []


@pytest.mark.parametrize("status", ["ready", "pending", "failed"])
def test_write_through_duplicate_reports_unready_index_without_mutating_original_fact(tmp_path, status):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    chroma = RecordingChromaStore()
    options = dict(sqlite_store=store, chroma_store=chroma, now=1780000000)
    context = {"is_football": True, "query": "Saka injury", "is_group": True}
    assert asyncio.run(ingest_tool_observation("web_search", source_result(), context, **options)).accepted == 1
    row = store.list_recent_items(90, now=1780000000)[0]
    store.mark_index_status(row["chroma_id"], status)
    before = store.list_recent_items(90, now=1780000000)
    options["now"] += 60
    result = asyncio.run(ingest_tool_observation("web_search", source_result(), context, **options))
    assert result.duplicate == 1 and result.accepted == 0 and result.rejected == 0
    assert result.index_failed == (0 if status == "ready" else 1)
    assert result.reason_codes == ([] if status == "ready" else [
        "index_failed" if status == "failed" else "index_not_ready",
    ])
    assert store.list_recent_items(90, now=1780000060) == before
    assert len(chroma.items) == 1


def test_write_through_restores_retained_cleanup_pending_duplicate_and_reindexes(tmp_path):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    chroma = RecordingChromaStore()
    options = dict(sqlite_store=store, chroma_store=chroma, now=1780000000)
    context = {"is_football": True, "query": "Saka injury", "is_group": True}
    assert asyncio.run(ingest_tool_observation("web_search", source_result(), context, **options)).accepted == 1
    row = store.list_recent_items(90, now=1780000000)[0]
    store.mark_index_status(row["chroma_id"], "cleanup_pending")
    before = store.list_recent_items(90, now=1780000000)[0]

    options["now"] += 60
    result = asyncio.run(ingest_tool_observation("web_search", source_result(), context, **options))

    restored = store.list_recent_items(90, now=1780000060)[0]
    assert result.duplicate == 1 and result.accepted == 0 and result.index_failed == 0
    assert restored["id"] == before["id"] and restored["fetched_at"] == before["fetched_at"]
    assert restored["title"] == before["title"] and restored["url"] == before["url"]
    assert restored["index_status"] == "ready" and restored["digest_status"] == "pending"
    assert len(chroma.items) == 2
    assert chroma.items[-1].title == before["title"]


@pytest.mark.parametrize("fail_new_vector", [False, True])
def test_write_through_replaces_expired_cleanup_pending_fact_with_fresh_observation(
    tmp_path, monkeypatch, fail_new_vector,
):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore, repair_pending_indexes
    from test_arteta_football_news import FakeFootballNewsCollection

    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    chroma = FootballNewsChromaStore(str(tmp_path / "chroma"), collection=FakeFootballNewsCollection())
    old_now = 1780000000
    context = {"is_football": True, "query": "Saka injury", "is_group": True}
    initial = asyncio.run(ingest_tool_observation(
        "web_search", source_result(), context,
        sqlite_store=store, chroma_store=chroma, now=old_now,
    ))
    assert initial.accepted == 1
    old = store.list_recent_items(365, now=old_now)[0]
    store.mark_index_status(old["chroma_id"], "cleanup_pending")
    expired_now = old_now + 121 * 86400
    add_item = chroma.add_item
    if fail_new_vector:
        def fail_add(item):
            raise RuntimeError("temporary index outage")
        monkeypatch.setattr(chroma, "add_item", fail_add)

    refreshed = asyncio.run(ingest_tool_observation(
        "web_search", source_result(), context,
        sqlite_store=store, chroma_store=chroma, now=expired_now,
    ))

    fresh = store.list_recent_items(365, now=expired_now)[0]
    assert refreshed.accepted == 1 and refreshed.duplicate == 0
    assert refreshed.index_failed == int(fail_new_vector)
    assert fresh["fetched_at"] == expired_now
    assert fresh["chroma_id"] != old["chroma_id"]
    assert not chroma.contains_item(old["chroma_id"])
    assert store.count_news_items() == 1
    if fail_new_vector:
        assert fresh["index_status"] == "failed"
        monkeypatch.setattr(chroma, "add_item", add_item)
        assert repair_pending_indexes(store, chroma) == {"attempted": 1, "repaired": 1, "failed": 0}
    assert store.list_recent_items(365, now=expired_now)[0]["index_status"] == "ready"
    assert chroma.contains_item(fresh["chroma_id"])


def test_write_through_rejects_url_hash_conflict_with_explicit_reason_and_preserves_both_rows(tmp_path):
    from plugins.arteta_football_intelligence.config import load_source_config
    from plugins.arteta_football_intelligence.entities import load_entity_catalog
    from plugins.arteta_football_intelligence.ingestion import candidate_to_item
    from plugins.arteta_football_intelligence.write_through import _candidate_from_source, ingest_tool_observation

    store = FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    store.initialize()
    observation = source_result()
    source_config, entities = load_source_config(""), load_entity_catalog("")
    context = {"is_football": True, "query": "Saka injury", "is_group": True}
    candidate = _candidate_from_source("web_search", observation.metadata["sources"][0])
    item = candidate_to_item(candidate, source_config, entities, fetched_at=1780000000)
    hash_owner = replace(item, canonical_url="https://www.arsenal.com/news/legacy-url")
    url_owner = replace(item, title="Another stored fact", content_hash="different-hash")
    assert store.insert_item(hash_owner, "hash-owner")
    assert store.insert_item(url_owner, "url-owner")
    before = store.list_recent_items(90, now=1780000000)
    chroma = RecordingChromaStore()
    result = asyncio.run(ingest_tool_observation(
        "web_search", observation, context, sqlite_store=store, chroma_store=chroma,
        source_config=source_config, entity_catalog=entities, now=1780000060,
    ))
    assert result.rejected == 1 and result.reason_codes == ["identity_conflict"]
    assert result.accepted == result.duplicate == result.index_failed == 0
    assert store.list_recent_items(90, now=1780000060) == before
    assert chroma.items == []


def test_write_through_rejects_visible_text_url_without_structured_metadata(tmp_path):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    sqlite_store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    sqlite_store.initialize()

    result = asyncio.run(ingest_tool_observation(
        "web_search",
        ToolResult(
            name="web_search",
            permission="safe_read",
            status=TOOL_STATUS_OK,
            content="Found https://www.arsenal.com/news/saka-update in visible text only.",
        ),
        {"is_football": True, "query": "Saka injury"},
        sqlite_store=sqlite_store,
        chroma_store=RecordingChromaStore(),
        now=1780000000,
    ))

    assert result.accepted == 0
    assert result.rejected == 1
    assert "no_structured_sources" in result.reason_codes
    assert sqlite_store.list_recent_items(days=90, now=1780000100) == []


def test_write_through_rejects_error_and_non_football_observations(tmp_path):
    from plugins.arteta_football_intelligence.write_through import ingest_tool_observation

    sqlite_store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    sqlite_store.initialize()

    error_result = asyncio.run(ingest_tool_observation(
        "web_search",
        ToolResult(
            name="web_search",
            permission="safe_read",
            status=TOOL_STATUS_ERROR,
            content="search failed",
            metadata={"sources": [{"url": "https://www.arsenal.com/news/saka-update"}]},
        ),
        {"is_football": True, "query": "Saka injury"},
        sqlite_store=sqlite_store,
        chroma_store=RecordingChromaStore(),
        now=1780000000,
    ))
    non_football_result = asyncio.run(ingest_tool_observation(
        "web_search",
        source_result(),
        {"is_football": False, "query": "weather"},
        sqlite_store=sqlite_store,
        chroma_store=RecordingChromaStore(),
        now=1780000000,
    ))

    assert error_result.accepted == 0
    assert "tool_status_not_ok" in error_result.reason_codes
    assert non_football_result.accepted == 0
    assert "not_football_context" in non_football_result.reason_codes
    assert sqlite_store.list_recent_items(days=90, now=1780000100) == []


def test_write_through_queue_drains_enqueued_items():
    from plugins.arteta_football_intelligence.write_through import FootballWriteThroughQueue

    processed = []

    async def processor(tool_name, tool_result, query_context):
        processed.append((tool_name, tool_result.metadata["sources"][0]["url"], query_context["query"]))

    async def run_queue():
        queue = FootballWriteThroughQueue(processor=processor)
        await queue.enqueue("web_search", source_result(), {"is_football": True, "query": "Saka injury"})
        await queue.drain()

    asyncio.run(run_queue())

    assert processed == [("web_search", "https://www.arsenal.com/news/saka-update", "Saka injury")]


def test_runtime_observer_enqueues_only_successful_football_web_observations(monkeypatch):
    from plugins.arteta_agent.runtime import service
    from plugins.arteta_agent.runtime.state import AgentState
    from plugins.arteta_football_intelligence import write_through

    enqueued = []

    class FakeQueue(object):
        async def enqueue(self, tool_name, tool_result, query_context):
            enqueued.append((tool_name, tool_result, query_context))

    async def run_observer(tool_result, raw_message):
        monkeypatch.setenv("ARTETA_FOOTBALL_WRITE_THROUGH_ENABLED", "true")
        monkeypatch.setattr(write_through, "get_write_through_queue", lambda: FakeQueue())
        observer = service._observe_runtime_tool_result([])
        state = AgentState(
            messages=[{"role": "user", "content": raw_message}],
            ctx=make_context(raw_message=raw_message),
            allowed_permissions={"safe_read"},
            freshness_mode="required",
        )
        observed = observer(tool_result, state)
        if inspect.isawaitable(observed):
            await observed

    asyncio.run(run_observer(source_result(), "Arsenal Saka injury latest"))
    asyncio.run(run_observer(
        ToolResult(
            name="web_search",
            permission="safe_read",
            status=TOOL_STATUS_ERROR,
            content="failed",
            metadata={"sources": [{"url": "https://www.arsenal.com/news/saka-update"}]},
        ),
        "Arsenal Saka injury latest",
    ))
    asyncio.run(run_observer(source_result("https://example.com/weather"), "weather tomorrow"))

    assert len(enqueued) == 1
    tool_name, tool_result, query_context = enqueued[0]
    assert tool_name == "web_search"
    assert tool_result.metadata["sources"][0]["url"] == "https://www.arsenal.com/news/saka-update"
    assert query_context["is_football"] is True
    assert query_context["query"] == "Arsenal Saka injury latest"

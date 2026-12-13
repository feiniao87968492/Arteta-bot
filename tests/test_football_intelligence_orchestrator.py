import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.arteta_football_intelligence.config import load_source_config
from plugins.arteta_football_intelligence.entities import load_entity_catalog
from plugins.arteta_football_intelligence.orchestrator import FootballSyncOrchestrator
from plugins.arteta_football_intelligence.scheduler import format_sync_status
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest, RawFootballCandidate
from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore


class StaticSource(object):
    def __init__(self, key, candidates=None, fail=False, delay=0):
        self.key = key
        self.candidates = candidates or []
        self.fail = fail
        self.delay = delay
        self.requests = []

    async def discover(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("source failed")
        return list(self.candidates)


class RecordingChromaStore(object):
    def __init__(self):
        self.items = []

    def add_item(self, item):
        self.items.append(item)
        return "ok"


def _candidate(title="Arsenal confirm Saka injury update", url="https://www.arsenal.com/news/saka-update"):
    return RawFootballCandidate(
        title=title,
        url=url,
        source_name="Arsenal",
        source_key="official",
        snippet="Bukayo Saka returned to training after injury.",
        published_time="2026-05-23T12:30:00Z",
        event_types=["injury"],
    )


def _orchestrator(tmp_path, sources):
    store = FootballNewsSQLiteStore(str(Path(tmp_path) / "news.db"))
    store.initialize()
    return FootballSyncOrchestrator(
        sqlite_store=store,
        chroma_store=RecordingChromaStore(),
        sources=sources,
        source_config=load_source_config(""),
        entity_catalog=load_entity_catalog(""),
    ), store


def test_orchestrator_records_sync_run_and_continues_after_single_source_failure(tmp_path):
    orchestrator, store = _orchestrator(tmp_path, [
        StaticSource("bad", fail=True),
        StaticSource("good", [_candidate()]),
    ])
    request = FootballSourceRequest(query="Arsenal injury latest", event_types=["injury"], max_candidates=5)

    result = asyncio.run(orchestrator.run_sync("manual", [request], now=1780000000))

    assert result.status == "partial"
    assert result.failed_source_count == 1
    assert result.inserted_count == 1
    assert store.latest_sync_run()["status"] == "partial"
    assert store.latest_successful_sync_run() == {}
    assert "最后成功时间" in format_sync_status(store)
    assert "新增/更新：1" in format_sync_status(store)


@pytest.mark.parametrize("limit_fields", [{}, {"max_candidates": None}])
def test_legacy_request_without_candidate_limit_keeps_candidates_with_service_cap(tmp_path, limit_fields):
    source = StaticSource("legacy", [_candidate("Arsenal candidate %s" % index, "https://example.test/%s" % index) for index in range(4)])
    orchestrator, store = _orchestrator(tmp_path, [source])
    orchestrator.service.max_candidates = 2
    request = SimpleNamespace(query="Arsenal", event_types=[], **limit_fields)
    result = asyncio.run(orchestrator.run_sync("manual", [request], now=1780000000))
    assert result.status == "success" and result.failed_source_count == 0
    assert result.fetched_count == result.inserted_count == 2
    assert store.count_news_items() == 2 and len(source.requests) == 1
    submitted = source.requests[0]
    assert submitted.query == request.query and submitted.event_types == request.event_types
    assert submitted.max_candidates == 2
    assert vars(request) == dict(query="Arsenal", event_types=[], **limit_fields)


def test_direct_structured_discovery_with_null_limit_uses_service_cap(tmp_path):
    source = StaticSource("legacy", [_candidate("Arsenal candidate %s" % index, "https://example.test/%s" % index) for index in range(4)])
    orchestrator, _store = _orchestrator(tmp_path, [source])
    orchestrator.service.max_candidates = 2
    request = SimpleNamespace(query="Arsenal", event_types=[], max_candidates=None)
    items = list(asyncio.run(orchestrator._discover_items(source, request, 1780000000)))
    assert len(items) == 2 and request.max_candidates is None


@pytest.mark.parametrize("limit_fields", [{}, {"max_candidates": None}])
def test_legacy_source_receives_remaining_cap_before_materializing_candidates(tmp_path, limit_fields):
    generated = []

    class BoundedSource(StaticSource):
        async def discover(self, request):
            self.requests.append(request)
            candidates = [_candidate("Arsenal " + self.key + str(index), "https://example.test/" + self.key + str(index)) for index in range(min(2, request.max_candidates))]
            generated.append(len(candidates))
            return candidates

    sources = [BoundedSource("first"), BoundedSource("second")]
    orchestrator, store = _orchestrator(tmp_path, sources)
    orchestrator.service.max_candidates = 3
    request = SimpleNamespace(query="Arsenal", event_types=[], **limit_fields)
    result = asyncio.run(orchestrator.run_sync("manual", [request], now=1780000000))
    assert generated == [2, 1]
    assert result.status == "success" and result.inserted_count == 3
    assert store.count_news_items() == 3
    assert vars(request) == dict(query="Arsenal", event_types=[], **limit_fields)


def test_structured_lazy_candidate_conversion_does_not_block_event_loop(tmp_path):
    import threading

    entered = threading.Event()
    release = threading.Event()

    class LazySource:
        async def discover(self, request):
            def candidates():
                entered.set()
                assert release.wait(timeout=3)
                yield _candidate()
            return candidates()

    orchestrator, store = _orchestrator(tmp_path, [LazySource()])
    orchestrator.service.max_candidates = 1

    async def exercise():
        task = asyncio.create_task(orchestrator.run_sync("manual", [SimpleNamespace(query="Arsenal")], now=1780000000))
        while not entered.is_set():
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        return await asyncio.wait_for(task, 2)

    result = asyncio.run(exercise())
    assert result.status == "success" and result.inserted_count == 1
    assert store.count_news_items() == 1


def test_orchestrator_rejects_concurrent_sync_run(tmp_path):
    orchestrator, _store = _orchestrator(tmp_path, [StaticSource("slow", [_candidate()], delay=0.05)])
    request = FootballSourceRequest(query="Arsenal injury latest", event_types=["injury"], max_candidates=5)

    async def run_both():
        first = asyncio.create_task(orchestrator.run_sync("manual", [request], now=1780000000))
        await asyncio.sleep(0.01)
        second = await orchestrator.run_sync("manual", [request], now=1780000000)
        return await first, second

    first, second = asyncio.run(run_both())

    assert first.status == "success"
    assert second.status == "skipped"
    assert "already running" in second.error_summary


def test_orchestrator_default_requests_use_existing_topic_packs(tmp_path):
    source = StaticSource("official", [_candidate()])
    orchestrator, store = _orchestrator(tmp_path, [source])

    result = asyncio.run(orchestrator.run_sync("deep", now=1780000000))

    assert result.status == "success"
    assert result.query_count == sum(len(pack.queries) for pack in orchestrator.source_config.topic_packs)
    assert result.inserted_count == 1
    assert result.duplicate_count == result.query_count - 1
    assert store.count_news_items() == 1
    expected = [
        (query, list(pack.event_types))
        for pack in orchestrator.source_config.topic_packs for query in pack.queries
    ]
    assert [(request.query, request.event_types) for request in source.requests] == expected


def test_empty_structured_search_is_a_legitimate_success(tmp_path):
    source = StaticSource("official")
    orchestrator, store = _orchestrator(tmp_path, [source])
    result = asyncio.run(orchestrator.run_sync("manual", [FootballSourceRequest(query="no current results")], now=1780000000))
    assert result.status == "success"
    assert result.failed_source_count == 0
    assert result.fetched_count == 0
    assert store.count_news_items() == 0


def test_orchestrator_returns_failed_run_on_processing_error(tmp_path, monkeypatch):
    orchestrator, store = _orchestrator(tmp_path, [StaticSource("official", [_candidate()])])
    def fail_ingestion(*args):
        raise RuntimeError("SQLite unavailable")
    monkeypatch.setattr(store, "insert_pending_item", fail_ingestion)
    result = asyncio.run(orchestrator.run_sync("manual", [FootballSourceRequest(query="Arsenal")], now=1780000000))
    assert result.status == "failed"
    assert "sync: RuntimeError" in result.error_summary
    assert store.latest_sync_run()["status"] == "failed"


@pytest.mark.parametrize("maximum", [1, 3, 7, 22])
def test_global_candidate_cap_bounds_source_query_cross_product(tmp_path, monkeypatch, maximum):
    monkeypatch.setenv("ARTETA_FOOTBALL_SYNC_MAX_CANDIDATES", str(maximum))
    sources = [StaticSource("official", [
        _candidate(str(index), "https://www.arsenal.com/news/%s-%s" % (source_number, index))
        for index in range(50)
    ]) for source_number in range(3)]
    orchestrator, store = _orchestrator(tmp_path, sources)
    result = asyncio.run(orchestrator.run_sync("deep", now=1780000000))
    assert result.status == "success"
    assert result.fetched_count == maximum
    requests = [request for source in sources for request in source.requests]
    assert requests
    assert all(0 < request.max_candidates <= min(20, maximum) for request in requests)
    assert sum(request.max_candidates for request in requests) <= maximum
    assert store.count_news_items() == maximum
    assert result.inserted_count == maximum
    assert len(orchestrator.chroma_store.items) == maximum

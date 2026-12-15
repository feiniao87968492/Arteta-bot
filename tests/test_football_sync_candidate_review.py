import asyncio
import copy
import sys
from types import SimpleNamespace

import pytest

from plugins.arteta_football_intelligence.models import FootballNewsItem
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest
from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore, build_item_chroma_id, repair_pending_indexes
from test_arteta_football_news import load_module
from test_football_intelligence_orchestrator import _candidate, _orchestrator
from test_football_sync_latest_review import MissingMetadataStrictCollection
from test_football_sync_recovery import news_item
from test_football_sync_service import NOW, SOURCE, make_service


@pytest.mark.parametrize("source_request", [
    None,
    SimpleNamespace(query="Arsenal", event_types=["injury"], window_start=10, window_end=20),
    FootballSourceRequest(query="Arsenal", max_candidates=None),
])
def test_direct_sync_bounds_each_discovery_before_generation_and_iterates_only_remaining(tmp_path, source_request):
    module = load_module()
    service = make_service(module, tmp_path)
    service.max_candidates = 3
    service.sources = [dict(SOURCE, name="first"), dict(SOURCE, name="second")]
    original = copy.deepcopy(vars(source_request)) if source_request is not None else None
    submitted = []
    consumed = []

    class CandidateStream:
        def __init__(self, name, count):
            self.name = name
            self.count = count

        def __len__(self):
            pytest.fail("candidate stream must not be materialized or length-probed")

        def __iter__(self):
            for position in range(self.count):
                consumed.append((self.name, position))
                yield news_item(module, self.name + str(position), NOW)
            if self.name == "second":
                pytest.fail("candidate consumption exceeded the remaining global limit")

    async def discover(source, bounded, now):
        submitted.append((source["name"], bounded))
        assert bounded is not source_request
        assert bounded.query == getattr(source_request, "query", "")
        assert bounded.event_types == getattr(source_request, "event_types", [])
        assert bounded.window_start == getattr(source_request, "window_start", 0)
        assert bounded.window_end == getattr(source_request, "window_end", 0)
        return CandidateStream(source["name"], 1 if source["name"] == "first" else bounded.max_candidates)

    service.discover = discover
    result = asyncio.run(service.run_sync(requests=[source_request], now=NOW))
    assert result.run.status == "success"
    assert result.inserted_items == result.run.fetched_count == service.sqlite_store.count_news_items() == 3
    assert [(name, bounded.max_candidates) for name, bounded in submitted] == [("first", 3), ("second", 2)]
    assert consumed == [("first", 0), ("second", 0), ("second", 1)]
    assert len([entry for entry in service.chroma_store.collection.added if entry["metadata"]["kind"] == "item"]) == 3
    if source_request is not None:
        assert vars(source_request) == original


def test_structured_orchestrator_bounds_lazy_candidate_conversion(tmp_path):
    generated = []

    class Source:
        async def discover(self, request):
            assert request.max_candidates == 2

            def candidates():
                for index in range(2):
                    generated.append(index)
                    yield _candidate("Arsenal injury " + str(index), "https://example.test/news/" + str(index))
                pytest.fail("orchestrator consumed beyond its requested candidate limit")

            return candidates()

    orchestrator, store = _orchestrator(tmp_path, [Source()])
    orchestrator.service.max_candidates = 2
    result = asyncio.run(orchestrator.run_sync("manual", [SimpleNamespace(query="Arsenal")], now=NOW))
    assert result.status == "success" and result.inserted_count == 2
    assert store.count_news_items() == 2 and generated == [0, 1]


def test_default_portal_adapter_passes_remaining_limit_to_parser(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    service.max_candidates = 2
    parser_limits = []

    def parse(**kwargs):
        parser_limits.append(kwargs["max_items"])
        return [news_item(module, "Arsenal portal " + str(index), NOW) for index in range(kwargs["max_items"])]

    monkeypatch.setattr(module, "parse_source_html", parse)
    result = asyncio.run(service.run_sync(now=NOW))
    assert parser_limits == [2]
    assert result.run.status == "success" and result.inserted_items == service.sqlite_store.count_news_items() == 2


def structured_item(competition, suffix):
    return FootballNewsItem(
        news_id=suffix, title="Arsenal archived " + suffix, summary="retained evidence",
        canonical_url="https://example.test/" + suffix, source_name="Fixture", source_domain="example.test",
        source_type="media", source_level="trusted_reporter", event_type="injury", competition=competition,
        fetched_at=NOW, published_at=NOW, last_verified_at=NOW, content_hash=(suffix * 40)[:40],
    )


@pytest.mark.parametrize("phase", ["add", "update", "repair", "rebuild"])
def test_actual_agent_fallback_filters_structured_vectors_by_league_without_changing_event_type(tmp_path, monkeypatch, phase):
    from plugins import arteta_tools

    module = load_module()
    collection = MissingMetadataStrictCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    service = make_service(module, tmp_path, chroma_store=chroma)
    wanted = structured_item("Premier League", "wanted")
    unrelated = structured_item("Champions League", "other")
    for item in (wanted, unrelated):
        chroma.add_item(item)
    wanted_id = build_item_chroma_id(wanted)
    if phase in {"update", "repair", "rebuild"}:
        stored = next(entry for entry in collection.added if entry["id"] == wanted_id)
        stored["metadata"].pop("league_category")
        if phase == "update":
            chroma.update_item(wanted)
        elif phase == "repair":
            assert service.sqlite_store.insert_pending_item(wanted, wanted_id)
            assert repair_pending_indexes(service.sqlite_store, chroma)["repaired"] == 1
        else:
            assert service.sqlite_store.insert_item(wanted, wanted_id)
            result = asyncio.run(service.maintain_index("rebuild"))
            assert result["rebuilt"] == 1 and result["failed"] == 0
        if phase in {"repair", "rebuild"}:
            row = service.sqlite_store.list_recent_items(14, now=NOW)[0]
            assert (row["event_type"], row["competition"], row["fetched_at"], row["chroma_id"]) == (
                "injury", "Premier League", NOW, wanted_id,
            )
    metadata = next(entry["metadata"] for entry in collection.added if entry["id"] == wanted_id)
    assert metadata["league_category"] == "premier_league"
    if phase in {"add", "update"}:
        assert metadata["category"] == "injury"
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", SimpleNamespace(
        DB_PATH=str(tmp_path / "empty-query.db"), CHROMA_DB_DIR=str(tmp_path / "vectors"),
    ))
    monkeypatch.setattr(FootballNewsChromaStore, "initialize", lambda store: setattr(store, "collection", collection) or setattr(store, "_ready", True))
    before = copy.deepcopy(collection.added)
    result = asyncio.run(arteta_tools._search_football_news("Arsenal", category="premier_league", days=14))
    assert wanted.title in result and wanted.canonical_url in result
    assert unrelated.title not in result
    assert "unverified" in result
    assert collection.added == before

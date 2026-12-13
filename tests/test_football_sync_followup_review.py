import asyncio
import json
import sqlite3
import subprocess
import sys

import pytest

from plugins.arteta_football_intelligence import storage
from plugins.arteta_football_intelligence.config import load_source_config
from plugins.arteta_football_intelligence.entities import load_entity_catalog
from plugins.arteta_football_intelligence.ingestion import candidate_to_item
from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
from plugins.arteta_football_intelligence.query import query_current_football_knowledge
from plugins.arteta_football_intelligence.sources.base import FootballSourceRequest
from plugins.arteta_football_intelligence.vector_index import build_item_chroma_id
from plugins.arteta_football_intelligence.write_through import _candidate_from_source, ingest_tool_observation
from test_arteta_football_news import load_module
from test_football_intelligence_write_through import source_result
from test_football_sync_candidate_review import structured_item
from test_football_sync_recovery import news_item
from test_football_sync_service import NOW, make_service


def replacement_setup(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    observation = source_result()
    context = {"is_football": True, "is_group": True}
    options = dict(sqlite_store=service.sqlite_store, chroma_store=service.chroma_store)
    before = NOW - (service.structured_retention_days + 1) * 86400
    assert asyncio.run(ingest_tool_observation("web_search", observation, context, now=before, **options)).accepted == 1
    candidate = _candidate_from_source("web_search", observation.metadata["sources"][0], context)
    incoming = candidate_to_item(candidate, load_source_config(""), load_entity_catalog(""), NOW)
    return service, observation, context, options, incoming


def test_replacement_process_crash_during_transaction_keeps_old_recovery_fact(tmp_path):
    service, unused, context, options, incoming = replacement_setup(tmp_path)
    store = service.sqlite_store
    old = store.find_existing_item(incoming)
    store.mark_indexes_for_cleanup([old["chroma_id"]])
    script = """
import json, os, sqlite3, sys
from plugins.arteta_football_intelligence import storage
from plugins.arteta_football_intelligence.models import FootballNewsItem
from plugins.arteta_football_intelligence.vector_index import build_item_chroma_id
connect = sqlite3.connect
class CrashingConnection(sqlite3.Connection):
    def execute(self, statement, *args):
        result = super().execute(statement, *args)
        if statement.startswith('UPDATE football_news_items SET chroma_id'):
            os._exit(37)
        return result
storage.sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=CrashingConnection, **kwargs)
store = storage.FootballNewsSQLiteStore(sys.argv[1])
item = FootballNewsItem(**json.loads(sys.argv[2]))
store.replace_expired_pending_item(item, build_item_chroma_id(item), store.find_existing_item(item))
"""
    child = subprocess.run([sys.executable, "-c", script, store.db_path, json.dumps(vars(incoming))], timeout=10, capture_output=True)
    assert child.returncode == 37, child.stderr.decode(errors="replace")
    restored = store.find_existing_item(incoming)
    assert restored["chroma_id"] == old["chroma_id"] and restored["fetched_at"] == old["fetched_at"]
    assert restored["index_status"] == "cleanup_pending"
    result = asyncio.run(ingest_tool_observation("web_search", source_result(), context, now=NOW, **options))
    assert result.accepted == 1 and result.index_failed == 0
    assert store.find_existing_item(incoming)["fetched_at"] == NOW
    assert service.chroma_store.contains_item(build_item_chroma_id(incoming))


def test_replacement_insert_failure_rolls_back_old_row(tmp_path, monkeypatch):
    from plugins.arteta_football_intelligence import storage

    service, unused, context, options, incoming = replacement_setup(tmp_path)
    store = service.sqlite_store
    old = store.find_existing_item(incoming)
    store.mark_indexes_for_cleanup([old["chroma_id"]])
    calls = []
    connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.create_function("record_replacement_trigger", 0, lambda: calls.append(True) or 0)
        return conn

    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER reject_replacement BEFORE UPDATE OF chroma_id ON football_news_items "
            "BEGIN SELECT record_replacement_trigger(); SELECT RAISE(ABORT, 'fixture'); END"
        )
    monkeypatch.setattr(storage.sqlite3, "connect", tracked_connect)
    assert not store.replace_expired_pending_item(incoming, build_item_chroma_id(incoming), old)
    assert len(calls) == 1
    assert store.find_existing_item(incoming)["id"] == old["id"]
    assert store.find_existing_item(incoming)["fetched_at"] == old["fetched_at"]


def test_committed_replacement_survives_failed_vector_and_retry_writes_fresh_observation(tmp_path, monkeypatch):
    service, observation, context, options, incoming = replacement_setup(tmp_path)
    old = service.sqlite_store.find_existing_item(incoming)
    add = service.chroma_store.add_item

    def failed(item):
        raise RuntimeError("fixture vector unavailable")

    monkeypatch.setattr(service.chroma_store, "add_item", failed)
    result = asyncio.run(ingest_tool_observation("web_search", observation, context, now=NOW, **options))
    assert result.accepted == 1 and result.index_failed == 1
    row = service.sqlite_store.find_existing_item(incoming)
    assert row["fetched_at"] == NOW and row["index_status"] == "failed"
    assert not service.chroma_store.contains_item(old["chroma_id"])
    monkeypatch.setattr(service.chroma_store, "add_item", add)
    assert asyncio.run(service.maintain_index("retry"))["repaired"] == 1
    assert service.sqlite_store.find_existing_item(incoming)["index_status"] == "ready"
    assert service.chroma_store.contains_item(row["chroma_id"])


@pytest.mark.parametrize("cap", [0, 1, 2])
def test_portal_parser_consumes_only_needed_anchor_matches(monkeypatch, cap):
    module = load_module()
    finditer = module.re.finditer
    visited = []

    def lazy(pattern, text, flags=0):
        for match in finditer(pattern, text, flags):
            visited.append(match.group(1))
            if len(visited) > cap:
                pytest.fail("portal parser consumed excess anchor matches")
            yield match

    monkeypatch.setattr(module.re, "finditer", lazy)
    html = ''.join('<a href="/news/%s">Arsenal report number %s</a>' % (index, index) for index in range(50))
    items = module.parse_source_html(html, "https://example.test", "Fixture", "other", NOW, cap)
    assert len(items) == len(visited) == cap
    assert [item.url for item in items] == ["https://example.test/news/%s" % index for index in range(cap)]


@pytest.mark.parametrize("category", ["premier_league", "Premier League", "PREMIER-LEAGUE"])
def test_normalized_league_search_returns_sqlite_structured_facts_without_chroma(tmp_path, monkeypatch, category):
    from plugins import arteta_tools
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    module = load_module()
    service = make_service(module, tmp_path)
    wanted = structured_item("Premier League", "wanted")
    other = structured_item("Champions League", "other")
    for item in (wanted, other):
        assert service.sqlite_store.insert_item(item, build_item_chroma_id(item))
    before = service.sqlite_store.list_recent_items(14, now=NOW)
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", module)
    monkeypatch.setattr(module, "DB_PATH", service.sqlite_store.db_path)
    monkeypatch.setattr(module, "CHROMA_DB_DIR", str(tmp_path / "isolated-vectors"))
    monkeypatch.setattr(FootballNewsChromaStore, "initialize", lambda store: pytest.fail("SQLite matching fact must not use vectors"))
    result = asyncio.run(arteta_tools._search_football_news("Arsenal", category=category, days=14))
    assert wanted.title in result and wanted.canonical_url in result and other.title not in result
    assert '"verification": "fresh"' in result
    assert service.sqlite_store.list_recent_items(14, now=NOW) == before


def test_legacy_search_window_does_not_make_old_injury_fresh(tmp_path, monkeypatch):
    from plugins import arteta_tools
    from plugins.arteta_football_intelligence.vector_index import FootballNewsChromaStore

    module = load_module()
    service = make_service(module, tmp_path)
    old = structured_item("Premier League", "old")
    old.fetched_at = old.published_at = old.last_verified_at = NOW - 13 * 86400
    outside = structured_item("Premier League", "outside")
    outside.fetched_at = outside.published_at = outside.last_verified_at = NOW - 15 * 86400
    for item in (old, outside):
        assert service.sqlite_store.insert_item(item, build_item_chroma_id(item))
    monkeypatch.setitem(sys.modules, "plugins.arteta_football_news", module)
    monkeypatch.setattr(module, "DB_PATH", service.sqlite_store.db_path)
    monkeypatch.setattr(module, "CHROMA_DB_DIR", str(tmp_path / "isolated-vectors"))
    monkeypatch.setattr(FootballNewsChromaStore, "initialize", lambda store: pytest.fail("retained SQLite fallback is available"))
    result = asyncio.run(arteta_tools._search_football_news("Arsenal", days=14))
    assert old.title in result and '"verification": "stale"' in result and "联网核实" in result
    recent = structured_item("Premier League", "recent")
    assert service.sqlite_store.insert_item(recent, build_item_chroma_id(recent))
    result = asyncio.run(arteta_tools._search_football_news("Arsenal", days=14))
    assert recent.title in result and old.title not in result and '"verification": "fresh"' in result


def test_default_freshness_uses_each_event_type_in_mixed_results(tmp_path):
    service = make_service(load_module(), tmp_path)
    injury = structured_item("Premier League", "injury")
    announcement = structured_item("Premier League", "announcement")
    for item in (injury, announcement):
        item.fetched_at = item.published_at = item.last_verified_at = NOW - 86400
    announcement.event_type = "club_announcement"
    for item in (injury, announcement):
        assert service.sqlite_store.insert_item(item, build_item_chroma_id(item))
    result = query_current_football_knowledge(service.sqlite_store, FootballKnowledgeQuery(query="Arsenal", window_days=14), now=NOW)
    assert result.status == "fresh" and [item.title for item in result.items] == [announcement.title]
    short_window = query_current_football_knowledge(
        service.sqlite_store,
        FootballKnowledgeQuery(query="Arsenal", window_days=1),
        now=NOW + 2 * 86400,
    )
    assert short_window.status == "miss" and short_window.requires_web_refresh
    assert short_window.items == []


def test_pair_cursor_advances_by_actual_attempts_across_restarts(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    sources = [{"id": "first"}, {"id": "second"}]
    requests = [FootballSourceRequest(query="topic-%s" % index, max_candidates=1) for index in range(3)]
    seen = []

    async def discover(source, request, now):
        seen.append((source["id"], request.query))
        return [news_item(module, source["id"] + request.query, now)]

    for index in range(3):
        service = type(service)(service.sqlite_store, service.chroma_store, sources, discover, max_candidates=2)
        result = asyncio.run(service.run_sync(requests=requests, now=NOW + index))
        assert result.fetched_items == result.inserted_items == result.sources_attempted == 2
    assert seen == [(source["id"], request.query) for request in requests for source in sources]
    assert service.sqlite_store.count_news_items() == 6
    assert all(request.max_candidates == 1 for request in requests)


def test_empty_source_configuration_finishes_without_discovery(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    service.sources = []

    async def forbidden(*args):
        pytest.fail("empty source configuration must not call discovery")

    service.discover = forbidden
    result = asyncio.run(service.run_sync(requests=[FootballSourceRequest(query="Arsenal")], now=NOW))
    assert result.run.status == "success"
    assert result.sources_attempted == result.fetched_items == result.inserted_items == 0

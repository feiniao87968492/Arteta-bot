import asyncio
import ast
import time
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_arteta_football_news import FakeFootballNewsCollection, load_module
from plugins.arteta_football_intelligence.scheduler import register_scheduled_jobs
from plugins.arteta_football_intelligence.ingestion import FootballIngestionService
from plugins.arteta_football_intelligence.vector_index import StoredFootballNewsItem, build_item_document


NOW = int(time.time())
SOURCE = {
    "name": "fixture", "source": "新浪体育",
    "url": "https://example.com/news", "base_url": "https://example.com",
    "category": "premier_league", "max_items": 10,
}


async def fetch_news(source):
    return '<a href="/arsenal.html">阿森纳继续追逐英超冠军</a>'


def event(user_id):
    return SimpleNamespace(get_user_id=lambda: user_id)


def args(text=""):
    return SimpleNamespace(extract_plain_text=lambda: text)


def make_service(module, tmp_path, chroma_store=None, fetcher=fetch_news):
    sqlite_store = module.FootballNewsSQLiteStore(str(tmp_path / "news.db"))
    sqlite_store.initialize()
    if chroma_store is None:
        chroma_store = module.FootballNewsChromaStore(collection=FakeFootballNewsCollection())
    service = module.build_sync_service([SOURCE], sqlite_store, chroma_store, fetcher)
    module._default_sync_service = service
    return service


def test_old_sync_names_share_one_handler_and_chat_no_longer_shadows_it():
    module = load_module()
    matcher = module.sync_football_intelligence_cmd
    assert matcher.name == "同步足球情报"
    assert {"刷新情报", "刷新足球新闻", "足球新闻刷新"} <= matcher.options["aliases"]
    assert matcher.handlers == [module.handle_sync_football_intelligence]
    assert module.refresh_football_news_cmd is matcher
    assert module.handle_refresh_football_news is module.handle_sync_football_intelligence
    chat = Path(__file__).resolve().parents[1] / "plugins" / "arteta_chat.py"
    tree = ast.parse(chat.read_text(encoding="utf-8"))
    registrations = [
        node.args[0].value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "on_command" and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    assert "刷新情报" not in registrations


def test_football_sync_help_and_user_docs_describe_admin_surface():
    root = Path(__file__).resolve().parents[1]
    help_tree = ast.parse((root / "plugins" / "arteta_help.py").read_text(encoding="utf-8"))
    builder = next(node for node in help_tree.body if isinstance(node, ast.FunctionDef) and node.name == "build_help_text")
    help_text = ast.literal_eval(next(node.value for node in builder.body if isinstance(node, ast.Return)))
    for command in ("同步足球情报", "刷新情报", "刷新足球新闻", "足球情报维护"):
        assert command in help_text
        for path in ("Docs/user/features.md", "Docs/user/commands.md"):
            assert command in (root / path).read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "Docs/user/commands.md" in readme
    assert "Docs/user/features.md" in readme
    assert "固定特权账号" in help_text
    assert "status/retry/rebuild" in help_text


def test_rejected_canonical_maintenance_command_does_not_open_stores(monkeypatch):
    module = load_module()
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("invalid command opened stores"))
    monkeypatch.setattr(module, "get_default_sqlite_store", lambda: pytest.fail("invalid command opened SQLite"))
    asyncio.run(module.handle_football_maintenance(None, event(module.ADMIN_QQ), args("delete all")))
    assert "用法" in module.football_maintenance_cmd.messages[0]


@pytest.mark.parametrize("user_id, text, expected", [
    ("ordinary", "", "只有教练组"),
    ("ordinary", "rebuild", "只有教练组"),
    ("2648955710", "rebuild", "不接受参数"),
])
def test_sync_denies_unauthorized_users_and_maintenance_arguments(monkeypatch, user_id, text, expected):
    module = load_module()

    async def unexpected_sync(*unused):
        pytest.fail("rejected command must not sync")

    monkeypatch.setattr(module, "run_default_sync", unexpected_sync)
    asyncio.run(module.handle_sync_football_intelligence(None, event(user_id), args(text)))
    assert len(module.sync_football_intelligence_cmd.messages) == 1
    assert expected in module.sync_football_intelligence_cmd.messages[0]


def test_private_admin_event_can_invoke_canonical_sync_handler(monkeypatch):
    module = load_module()
    assert module.handle_sync_football_intelligence.__annotations__["event"] is module.MessageEvent
    started = []

    async def sync():
        started.append(True)
        raise RuntimeError("test failure after authorization")

    monkeypatch.setattr(module, "run_default_sync", sync)
    private_event = SimpleNamespace(get_user_id=lambda: module.ADMIN_QQ)

    asyncio.run(module.handle_sync_football_intelligence(None, private_event, args()))

    assert started == [True]
    assert len(module.sync_football_intelligence_cmd.messages) == 2


def test_manual_and_both_schedules_share_service_and_run_history(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    service_calls = []
    service_run_sync = service.run_sync

    async def record_call(job_type="manual", *args, **kwargs):
        service_calls.append((service, job_type))
        return await service_run_sync(job_type, *args, **kwargs)

    service.run_sync = record_call

    async def run_commands():
        await module.handle_sync_football_intelligence(None, event(module.ADMIN_QQ), args())
        assert service.sqlite_store.latest_sync_run()["job_type"] == "manual"
        await module.football_news_morning_job()
        assert service.sqlite_store.latest_sync_run()["job_type"] == "morning"
        await module.football_news_evening_job()
        assert service.sqlite_store.latest_sync_run()["job_type"] == "evening"

    asyncio.run(run_commands())
    assert module.get_default_sync_service() is service
    assert [entry[0] for entry in service_calls] == [service, service, service]
    assert [entry[1] for entry in service_calls] == ["manual", "morning", "evening"]
    assert service.sqlite_store.count_news_items() == 1
    assert service.sqlite_store.latest_sync_run()["status"] == "success"
    assert "新增：1" in module.sync_football_intelligence_cmd.messages[-1]


def test_discovery_cursor_advances_only_after_discovered_items_are_ingested(tmp_path):
    import sqlite3

    module = load_module()
    service = make_service(module, tmp_path)
    second_source = dict(SOURCE, name="second-source", url="https://example.com/second")
    service.sources = [SOURCE, second_source]
    service.max_candidates = 1
    discovered_sources = []

    async def discover(source, request, now):
        discovered_sources.append(source["name"])
        return [module.NewsItem(
            source["name"], source["url"], source["source"], source["category"],
            "summary", now, now,
        ).with_hash()]

    service.discover = discover
    ingest = service._ingest_sync_items

    def interrupted_ingest(*unused):
        raise RuntimeError("simulated failure before persistence")

    service._ingest_sync_items = interrupted_ingest
    failed = asyncio.run(service.run_sync(now=NOW))
    assert failed.run.status == "failed"
    assert discovered_sources == ["fixture"]
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        assert conn.execute(
            "SELECT continuation_token FROM football_sync_cursors "
            "WHERE source_key='canonical_sync_pairs'",
        ).fetchone() is None

    service._ingest_sync_items = ingest
    recovered = asyncio.run(service.run_sync(now=NOW + 60))
    assert recovered.run.status == "success"
    assert discovered_sources == ["fixture", "fixture"]
    with sqlite3.connect(service.sqlite_store.db_path) as conn:
        assert conn.execute(
            "SELECT continuation_token FROM football_sync_cursors "
            "WHERE source_key='canonical_sync_pairs'",
        ).fetchone() == ("1",)

    next_pair = asyncio.run(service.run_sync(now=NOW + 120))
    assert next_pair.run.status == "success"
    assert discovered_sources == ["fixture", "fixture", "second-source"]


def test_disabled_schedules_do_not_open_stores(monkeypatch):
    module = load_module()
    monkeypatch.setattr(module, "FOOTBALL_NEWS_ENABLED", False)
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("disabled job opened stores"))
    asyncio.run(module.football_news_morning_job())
    asyncio.run(module.football_news_evening_job())


@pytest.mark.parametrize("action", ["status", "retry", "rebuild", "状态", "重试", "重建"])
def test_maintenance_rejects_non_admin_before_any_store_access(monkeypatch, action):
    module = load_module()
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("unauthorized vector access"))
    monkeypatch.setattr(module, "get_default_sqlite_store", lambda: pytest.fail("unauthorized SQLite access"))
    with pytest.raises(PermissionError):
        asyncio.run(module.run_football_maintenance(action, "ordinary"))


@pytest.mark.parametrize("action", ["", "delete", "rebuild all", "retry 999999", "status; DROP TABLE", "../config"])
def test_maintenance_rejects_unknown_or_extra_arguments_before_store_access(monkeypatch, action):
    module = load_module()
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("invalid action opened stores"))
    monkeypatch.setattr(module, "get_default_sqlite_store", lambda: pytest.fail("invalid action opened SQLite"))
    with pytest.raises(ValueError, match="用法"):
        asyncio.run(module.run_football_maintenance(action, module.ADMIN_QQ))


@pytest.mark.parametrize("handler_name, matcher_name", [
    ("handle_football_intelligence_status", "football_intelligence_status_cmd"),
    ("handle_retry_football_index", "retry_football_index_cmd"),
    ("handle_rebuild_football_index", "rebuild_football_index_cmd"),
])
def test_legacy_maintenance_adapters_enforce_same_admin_boundary(handler_name, matcher_name):
    module = load_module()
    asyncio.run(getattr(module, handler_name)(None, event("ordinary")))
    assert getattr(module, matcher_name).messages == ["只有教练组可以维护足球情报。"]


def test_status_works_without_chroma_and_does_not_claim_failed_run_succeeded(monkeypatch, tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    run = service.sqlite_store.start_sync_run("manual", "failed-run", now=NOW)
    run.status = "failed"
    service.sqlite_store.finish_sync_run(run, now=NOW)
    monkeypatch.setattr(module, "get_default_sqlite_store", lambda: service.sqlite_store)
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("status initialized Chroma"))
    text = asyncio.run(module.run_football_maintenance("状态", module.ADMIN_QQ))
    assert "任务状态：failed" in text
    assert "最近任务时间" in text
    assert "最后成功时间：从未成功" in text


def test_failed_index_survives_dedupe_then_retry_and_rebuild_preserve_sqlite(tmp_path):
    module = load_module()

    class RecoveringChroma(object):
        failing = True

        def __init__(self):
            self.items = {}

        def add_item(self, item):
            if self.failing:
                self.items[item.content_hash] = item
                raise RuntimeError("index unavailable")
            self.items[item.content_hash] = item

        def add_digest(self, items, fetched_at):
            pass

        def delete_ids(self, ids):
            pass

    chroma = RecoveringChroma()
    service = make_service(module, tmp_path, chroma)
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.failed_index_items == 1
    assert first.run.status == "partial"
    assert service.chroma_store.items
    assert "索引失败：1" in module.format_sync_result(first)
    old_row = service.sqlite_store.list_recent_items(90, now=NOW)[0]
    second = asyncio.run(service.run_sync(now=NOW + 60))
    assert second.duplicate_items == 1
    assert second.failed_index_items == 1
    assert second.run.status == "partial"
    assert service.sqlite_store.count_items_by_index_status("failed") == 1
    assert "失败 1" in asyncio.run(module.run_football_maintenance("retry", module.ADMIN_QQ))
    chroma.failing = False
    assert "修复 1" in asyncio.run(module.run_football_maintenance("重试", module.ADMIN_QQ))
    assert "重建 1" in asyncio.run(module.run_football_maintenance("rebuild", module.ADMIN_QQ))
    row = service.sqlite_store.list_recent_items(90, now=NOW + 60)[0]
    for key in ("id", "chroma_id", "content_hash", "title", "url", "fetched_at"):
        assert row[key] == old_row[key]
    assert row["index_status"] == "ready"
    assert service.sqlite_store.count_news_items() == 1


def test_manual_failure_is_reported_without_leaking_exception(monkeypatch):
    module = load_module()

    async def fail_sync():
        raise RuntimeError("internal details")

    monkeypatch.setattr(module, "run_default_sync", fail_sync)
    asyncio.run(module.handle_sync_football_intelligence(None, event(module.ADMIN_QQ), args()))
    assert module.sync_football_intelligence_cmd.messages[-1] == "足球情报同步失败，请检查日志。"


def test_sync_and_index_maintenance_cannot_overlap(tmp_path):
    module = load_module()

    async def run_overlapping():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_fetch(source):
            started.set()
            await finish.wait()
            return await fetch_news(source)

        service = make_service(module, tmp_path, fetcher=slow_fetch)
        first_task = asyncio.create_task(module.run_default_sync("manual"))
        await started.wait()
        second = await module.run_default_sync("morning")
        assert second.run.status == "skipped"
        assert "已有任务" in module.format_sync_result(second)
        assert "正在运行" in await module.run_football_maintenance("retry", module.ADMIN_QQ)
        finish.set()
        first = await first_task
        assert first.run.status == "success"
        assert service.sqlite_store.count_news_items() == 1

    asyncio.run(run_overlapping())


def test_cancelled_sync_records_failure_and_releases_lock(tmp_path):
    module = load_module()

    async def run_cancellation():
        started = asyncio.Event()

        async def cancelled_fetch(source):
            started.set()
            await asyncio.Event().wait()

        service = make_service(module, tmp_path, fetcher=cancelled_fetch)
        task = asyncio.create_task(service.run_sync())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.sqlite_store.latest_sync_run()["status"] == "failed"
        assert await service.maintain_index("retry") == {"attempted": 0, "repaired": 0, "failed": 0}

    asyncio.run(run_cancellation())


def test_all_sources_failing_records_failed_run_and_preserves_existing_items(tmp_path):
    module = load_module()

    async def failed_fetch(source):
        raise RuntimeError("source offline")

    service = make_service(module, tmp_path)
    asyncio.run(service.run_sync(now=NOW))
    original = service.sqlite_store.list_recent_items(90, now=NOW)
    assert original
    service.discover = module.build_sync_service(
        [SOURCE], service.sqlite_store, service.chroma_store, failed_fetch,
    ).discover
    result = asyncio.run(service.run_sync(now=NOW + 60))
    assert result.run.status == "failed"
    assert result.run.failed_source_count == 1
    assert "同步失败" in module.format_sync_result(result)
    assert service.sqlite_store.list_recent_items(90, now=NOW + 60) == original


def test_cancellation_still_propagates_if_final_audit_cannot_be_written(tmp_path):
    module = load_module()

    async def cancel_with_failed_audit():
        started = asyncio.Event()

        async def blocked_fetch(source):
            started.set()
            await asyncio.Event().wait()

        service = make_service(module, tmp_path, fetcher=blocked_fetch)

        def fail_audit(*args, **kwargs):
            raise RuntimeError("audit store unavailable")

        service.sqlite_store.finish_sync_run = fail_audit
        task = asyncio.create_task(service.run_sync())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not service._lock.locked()

    asyncio.run(cancel_with_failed_audit())


def test_digest_failure_keeps_news_and_reports_partial_result(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)

    def fail_digest(*unused):
        raise RuntimeError("digest unavailable")

    service.chroma_store.add_digest = fail_digest
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "partial"
    assert result.digest_warning
    assert service.sqlite_store.count_items_by_index_status("ready") == 1
    assert "总览写入失败" in module.format_sync_result(result)


@pytest.mark.parametrize("failure_stage", ["before_vector", "after_vector", "sqlite_ack"])
def test_pending_digest_is_reconstructed_after_restart_without_new_items(tmp_path, failure_stage):
    module = load_module()
    service = make_service(module, tmp_path)
    collection = service.chroma_store.collection
    add_digest = service.chroma_store.add_digest

    def failed_digest(items, fetched_at):
        if failure_stage == "after_vector":
            add_digest(items, fetched_at)
        raise RuntimeError("digest not acknowledged")

    if failure_stage == "sqlite_ack":
        service.sqlite_store.mark_digest_written = lambda ids: (_ for _ in ()).throw(RuntimeError("SQLite digest ack failed"))
    else:
        service.chroma_store.add_digest = failed_digest
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.run.status == "partial" and first.digest_warning
    pending = service.sqlite_store.list_pending_digest_items()
    assert len(pending) == 1 and pending[0]["index_status"] == "ready"
    original_row = pending[0]

    restarted_store = module.FootballNewsSQLiteStore(service.sqlite_store.db_path)
    restarted_store.initialize()
    restarted_chroma = module.FootballNewsChromaStore(collection=collection)
    restarted = module.build_sync_service([SOURCE], restarted_store, restarted_chroma, fetch_news)
    retried = asyncio.run(restarted.run_sync(now=NOW + 60))
    assert retried.run.status == "success" and retried.digest_written
    assert retried.inserted_items == 0 and retried.duplicate_items == 1
    assert restarted_store.list_pending_digest_items() == []
    row = restarted_store.list_recent_items(90, now=NOW + 60)[0]
    assert row["chroma_id"] == original_row["chroma_id"]
    assert row["fetched_at"] == original_row["fetched_at"]
    assert row["digest_status"] == "written"
    digests = [item for item in collection.added if item["metadata"]["kind"] == "daily_digest"]
    assert len(digests) == 1
    assert "阿森纳继续追逐英超冠军" in digests[0]["document"]
    assert digests[0]["metadata"]["fetched_at"] == NOW
    assert not asyncio.run(restarted.run_sync(now=NOW + 120)).digest_written
    assert len([item for item in collection.added if item["metadata"]["kind"] == "daily_digest"]) == 1


def test_digest_retry_does_not_recreate_expired_content_when_cleanup_marking_fails(tmp_path):
    from plugins.arteta_football_intelligence.models import FootballKnowledgeQuery
    from plugins.arteta_football_intelligence.query import query_current_football_knowledge

    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("expired digest", "https://example.com/old", "source", "other", "", old_time, old_time).with_hash()
    old_id = service.chroma_store.add_item(old)
    service.sqlite_store.insert_item(old, old_id)
    original_mark = service.sqlite_store.mark_indexes_for_cleanup
    service.sqlite_store.mark_indexes_for_cleanup = lambda ids: (_ for _ in ()).throw(RuntimeError("cleanup marking failed"))
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.cleanup_warning
    digests = [item for item in service.chroma_store.collection.added if item["metadata"]["kind"] == "daily_digest"]
    assert len(digests) == 1
    assert "expired digest" not in digests[0]["document"]
    query = query_current_football_knowledge(
        service.sqlite_store, FootballKnowledgeQuery(query="expired digest", max_age_seconds=3650 * 86400), now=NOW,
    )
    assert query.status == "miss" and query.items == []
    assert "expired digest" not in service.chroma_store.search("expired digest", days=3650, now=NOW)
    rows = service.sqlite_store.list_recent_items(3650, now=NOW)
    retained = next(row for row in rows if row["chroma_id"] == old_id)
    assert retained["fetched_at"] == old_time and retained["index_status"] == "ready"
    assert service.chroma_store.contains_item(old_id)
    service.sqlite_store.mark_indexes_for_cleanup = original_mark
    recovered = asyncio.run(service.run_sync(now=NOW + 60))
    assert recovered.cleanup_deleted == 1
    assert not service.chroma_store.contains_item(old_id)


@pytest.mark.parametrize("action", ["retry", "rebuild"])
def test_maintenance_cleans_old_failed_rows_without_restoring_vectors(tmp_path, action):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("legacy expired failure", "https://example.com/old", "source", "other", "", old_time, old_time).with_hash()
    assert service.sqlite_store.insert_pending_item(old, "old-id")
    service.sqlite_store.mark_index_status("old-id", "failed")
    result = asyncio.run(service.maintain_index(action))
    assert result["attempted"] == 0
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 0
    assert not service.chroma_store.contains_item("old-id")
    assert service.sqlite_store.count_news_items() == 0


def test_cleanup_vector_failure_keeps_expired_sqlite_for_retry(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem(
        "阿森纳旧新闻保留", "https://example.com/old", "新浪体育",
        "premier_league", "历史数据", old_time, old_time,
    ).with_hash()
    service.sqlite_store.insert_item(old, "legacy-chroma-id")
    collection = service.chroma_store.collection
    collection.added.append({"id": "legacy-chroma-id", "document": "expired", "metadata": {"kind": "item"}})
    original_delete = service.chroma_store.delete_ids

    def fail_delete(ids):
        raise RuntimeError("vector cleanup unavailable")

    service.chroma_store.delete_ids = fail_delete
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "partial"
    assert result.cleanup_warning
    assert result.cleanup_deleted == 0
    assert service.sqlite_store.count_news_items() == 2
    service.chroma_store.delete_ids = original_delete
    result = asyncio.run(service.run_sync(now=NOW + 60))
    assert result.cleanup_deleted == 1
    assert "legacy-chroma-id" in collection.deleted_ids
    assert not any(item["id"] == "legacy-chroma-id" for item in collection.added)
    assert service.sqlite_store.count_news_items() == 1


def test_empty_portal_is_a_failed_source_and_keeps_success_history(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    successful = asyncio.run(service.run_sync(now=NOW))
    assert successful.run.status == "success"
    prior = service.sqlite_store.latest_sync_run()
    old_success = service.sqlite_store.latest_successful_sync_run()
    service.discover = module.build_sync_service(
        [SOURCE], service.sqlite_store, service.chroma_store,
        lambda source: asyncio.sleep(0, result="<html>access denied</html>"),
    ).discover
    service.sources = [dict(SOURCE, source_id="portal-primary"), dict(SOURCE, name="second-empty")]
    empty = asyncio.run(service.run_sync(now=NOW + 60))
    assert empty.sources_succeeded == 0
    assert empty.run.status == "failed"
    assert empty.run.failed_source_count == 2
    assert "source[portal-primary]" in empty.run.error_summary
    assert "source[configured-2]" in empty.run.error_summary
    assert service.sqlite_store.count_news_items() == 1
    assert service.sqlite_store.latest_sync_run()["run_id"] != prior["run_id"]
    assert service.sqlite_store.latest_successful_sync_run() == old_success
    from plugins.arteta_football_intelligence.query import _latest_sync_time
    assert _latest_sync_time(service.sqlite_store) == old_success["finished_at"]


def test_mixed_empty_and_valid_portals_succeeds_with_failed_source_audit(tmp_path):
    module = load_module()
    async def mixed_fetch(source):
        if source.get("name") == "empty":
            return "<html>Access denied</html>"
        return await fetch_news(source)

    service = make_service(module, tmp_path, fetcher=mixed_fetch)
    successful = asyncio.run(service.run_sync(now=NOW - 60))
    assert successful.run.status == "success"
    previous_success = service.sqlite_store.latest_successful_sync_run()
    service.sources = [SOURCE, dict(SOURCE, name="empty", max_items=5)]
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.sources_succeeded == 1
    assert result.run.failed_source_count == 1
    assert result.run.status == "partial"
    assert service.sqlite_store.latest_sync_run()["status"] == "partial"
    assert service.sqlite_store.latest_successful_sync_run() == previous_success
    assert service.sqlite_store.count_news_items() == 1


def test_uninitialized_chroma_keeps_expired_sqlite_rows_for_cleanup_retry(tmp_path, monkeypatch):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("preserved expired record", "https://example.com/expired", "source", "other", "", old_time, old_time).with_hash()
    service.sqlite_store.insert_item(old, "expired-id")
    unavailable = module.FootballNewsChromaStore(chroma_dir=str(tmp_path / "missing"))
    monkeypatch.setattr(unavailable, "initialize", lambda: (_ for _ in ()).throw(RuntimeError("Chroma offline")))
    service.chroma_store = unavailable
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "failed" and "RuntimeError" in result.run.error_summary
    assert service.sqlite_store.latest_sync_run()["status"] == "failed"
    assert service.sqlite_store.count_news_items() == 1
    assert service.sqlite_store.list_recent_items(3650, now=NOW)[0]["chroma_id"] == "expired-id"


def test_sqlite_cleanup_failure_keeps_expired_vector_out_of_index_retry(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("preserved expired record", "https://example.com/expired", "source", "other", "", old_time, old_time).with_hash()
    service.sqlite_store.insert_item(old, "expired-id")
    collection = service.chroma_store.collection
    collection.added.append({"id": "expired-id", "document": "expired", "metadata": {"kind": "item"}})
    delete_older_than = service.sqlite_store.delete_older_than
    calls = []
    def fail_once(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("sqlite cleanup unavailable")
        return delete_older_than(*args, **kwargs)
    service.sqlite_store.delete_older_than = fail_once
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.cleanup_warning
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 1
    assert not any(item["id"] == "expired-id" for item in collection.added)
    assert asyncio.run(service.maintain_index("retry"))["attempted"] == 0
    assert not any(item["id"] == "expired-id" for item in collection.added)
    assert asyncio.run(service.maintain_index("rebuild"))["rebuilt"] == 1
    assert not any(item["id"] == "expired-id" for item in collection.added)
    second = asyncio.run(service.run_sync(now=NOW + 60))
    assert second.cleanup_deleted == 0
    assert service.sqlite_store.count_news_items() == 1


@pytest.mark.parametrize("duplicate_behavior", ["ignore", "reject"])
def test_retry_reconciles_partial_vector_persistence_without_duplicate_add(tmp_path, duplicate_behavior):
    module = load_module()

    class PartialCollection(FakeFootballNewsCollection):
        def __init__(self):
            super(PartialCollection, self).__init__()
            self.fail_once = True
            self.add_calls = []
            self.update_calls = []

        def add(self, documents, metadatas, ids):
            self.add_calls.extend(ids)
            if self.get(ids)["ids"]:
                if duplicate_behavior == "reject":
                    raise ValueError("duplicate id")
                return
            super(PartialCollection, self).add(documents, metadatas, ids)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("write persisted before response failure")

        def update(self, ids, documents, metadatas):
            self.update_calls.extend(ids)
            super(PartialCollection, self).update(ids, documents, metadatas)

    collection = PartialCollection()
    chroma = module.FootballNewsChromaStore(collection=collection)
    service = make_service(module, tmp_path, chroma)
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.failed_index_items == 1
    assert collection.added
    row = service.sqlite_store.list_recent_items(90, now=NOW)[0]
    assert row["index_status"] == "failed"
    assert asyncio.run(service.maintain_index("retry")) == {"attempted": 1, "repaired": 1, "failed": 0}
    assert collection.add_calls.count(row["chroma_id"]) == 1
    assert collection.update_calls == [row["chroma_id"]]
    assert service.sqlite_store.list_recent_items(90, now=NOW)[0]["index_status"] == "ready"
    assert chroma.contains_item(row["chroma_id"])
    expected = dict(collection.added[0], metadata=dict(collection.added[0]["metadata"]))
    collection.added[0]["document"] = "stale document"
    collection.added[0]["metadata"] = {"kind": "item", "source": "stale source", "fetched_at": 1}
    assert asyncio.run(service.maintain_index("rebuild"))["rebuilt"] == 1
    assert len(collection.added) == 2
    assert collection.added[0] == expected
    assert collection.added[0]["document"] == build_item_document(StoredFootballNewsItem(row))
    assert collection.added[1]["metadata"]["kind"] == "daily_digest"


def test_incomplete_vector_deletion_keeps_recovery_rows(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("preserved expired record", "https://example.com/expired", "source", "other", "", old_time, old_time).with_hash()
    service.sqlite_store.insert_item(old, "expired-id")
    collection = service.chroma_store.collection
    collection.added.append({"id": "expired-id", "document": "expired", "metadata": {"kind": "item"}})
    collection.delete = lambda ids: None
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.cleanup_warning
    assert "RuntimeError" in result.cleanup_warning
    assert service.sqlite_store.count_news_items() == 2
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 1


@pytest.mark.parametrize("index_status", ["pending", "failed"])
def test_duplicate_index_status_uses_existing_row_id_not_rediscovery_time(tmp_path, index_status):
    module = load_module()
    service = make_service(module, tmp_path)
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.inserted_items == 1
    row = service.sqlite_store.list_recent_items(90, now=NOW)[0]
    service.sqlite_store.mark_index_status(row["chroma_id"], index_status)
    duplicate = asyncio.run(service.run_sync(now=NOW + 60))
    assert duplicate.run.status == "partial"
    assert duplicate.duplicate_items == 1
    assert duplicate.failed_index_items == 1
    assert service.sqlite_store.count_news_items() == 1
    rediscovered = service.sqlite_store.list_recent_items(90, now=NOW + 60)[0]
    assert rediscovered["chroma_id"] == row["chroma_id"]
    assert rediscovered["fetched_at"] == row["fetched_at"]
    assert rediscovered["url"] == row["url"]
    assert rediscovered["content_hash"] == row["content_hash"]
    assert rediscovered["title"] == row["title"]


@pytest.mark.parametrize("failed_row", ["first-id", "second-id"])
def test_url_hash_identity_conflict_does_not_hide_either_row_index_failure(tmp_path, failed_row):
    module = load_module()
    service = make_service(module, tmp_path)
    first = module.NewsItem("same hash", "https://example.com/one", "source", "other", "", NOW, NOW).with_hash()
    second = module.NewsItem("second", "https://example.com/two", "source", "other", "", NOW, NOW).with_hash()
    assert service.sqlite_store.insert_item(first, "first-id")
    assert service.sqlite_store.insert_item(second, "second-id")
    service.sqlite_store.mark_index_status(failed_row, "failed")
    before = service.sqlite_store.list_recent_items(90, now=NOW)
    conflict = module.NewsItem("same hash", "https://example.com/two", "source", "other", "", NOW + 60, NOW + 60).with_hash()
    ingested = FootballIngestionService(service.sqlite_store, service.chroma_store).ingest_item(conflict)
    assert ingested.duplicate and not ingested.inserted
    assert ingested.index_status == "conflict"
    assert ingested.chroma_id == ""
    assert ingested.error_summary == "DuplicateIdentityConflict"
    assert service.sqlite_store.list_recent_items(90, now=NOW) == before

    async def conflicting_discover(*args):
        return [conflict]

    service.discover = conflicting_discover
    result = asyncio.run(service.run_sync(now=NOW + 60))
    assert result.run.status == "partial"
    assert result.failed_index_items == 1 and result.duplicate_items == 1
    assert "DuplicateIdentityConflict" in result.run.error_summary
    after = service.sqlite_store.list_recent_items(90, now=NOW + 60)
    assert [{key: value for key, value in row.items() if key not in {"digest_status", "digest_attempted_at"}} for row in after] == [
        {key: value for key, value in row.items() if key not in {"digest_status", "digest_attempted_at"}} for row in before
    ]


def test_unexpected_ingestion_error_returns_audited_failed_run(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    original_insert = service.sqlite_store.insert_pending_item
    service.sqlite_store.insert_pending_item = lambda *args: (_ for _ in ()).throw(RuntimeError("sqlite write failed"))
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "failed"
    assert "sync: RuntimeError" in result.run.error_summary
    assert service.sqlite_store.latest_sync_run()["status"] == "failed"
    service.sqlite_store.insert_pending_item = original_insert


def test_configured_scheduler_reuses_one_service_for_both_jobs():
    jobs = {}
    factory_calls = []
    sync_calls = []

    class Scheduler(object):
        def scheduled_job(self, *unused, **options):
            def decorate(function):
                jobs[options["id"]] = (function, options)
                return function
            return decorate

    class Service(object):
        async def run_sync(self, job_type):
            sync_calls.append(job_type)

    def factory():
        factory_calls.append(True)
        return Service()

    settings = SimpleNamespace(
        enabled=True, deep_sync_cron="15 6 * * *",
        incremental_sync_cron="15 18 * * *", timezone="Asia/Shanghai",
    )
    assert len(register_scheduled_jobs(Scheduler(), factory, settings)) == 2
    for job, options in jobs.values():
        asyncio.run(job())
        assert options["timezone"] == settings.timezone
    assert factory_calls == [True]
    assert sync_calls == ["deep", "incremental"]


@pytest.mark.parametrize("action", ["retry", "rebuild"])
def test_maintenance_retries_failed_expired_vector_cleanup(tmp_path, action):
    module = load_module()
    service = make_service(module, tmp_path)
    old_time = NOW - (service.retention_days + 1) * 86400
    old = module.NewsItem("expired", "https://example.test/old", "source", "other", "", old_time, old_time).with_hash()
    assert service.sqlite_store.insert_item(old, "expired-id")
    collection = service.chroma_store.collection
    collection.added.append({"id": "expired-id", "document": "expired", "metadata": {"kind": "item"}})
    delete = service.chroma_store.delete_ids
    service.chroma_store.delete_ids = lambda ids: (_ for _ in ()).throw(RuntimeError("offline"))
    first = asyncio.run(service.run_sync(now=NOW))
    assert first.cleanup_warning and service.chroma_store.contains_item("expired-id")
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 1
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(service.maintain_index(action))
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 1
    service.chroma_store.delete_ids = delete
    result = asyncio.run(service.maintain_index(action))
    assert result["failed"] == 0
    assert not service.chroma_store.contains_item("expired-id")
    assert service.sqlite_store.count_items_by_index_status("cleanup_pending") == 0
    assert service.sqlite_store.count_news_items() == 1


@pytest.mark.parametrize("changed_url", [False, True])
def test_rediscovery_replaces_expired_duplicate_only_after_confirmed_cleanup(tmp_path, changed_url):
    module = load_module()
    service = make_service(module, tmp_path)
    assert asyncio.run(service.run_sync(now=NOW - (service.retention_days + 1) * 86400)).inserted_items == 1
    old = service.sqlite_store.list_recent_items(3650, now=NOW)[0]
    assert service.chroma_store.contains_item(old["chroma_id"])
    if changed_url:
        async def alternate_fetch(source):
            return '<a href="/another.html">阿森纳继续追逐英超冠军</a>'
        service.discover = module.build_sync_service([SOURCE], service.sqlite_store, service.chroma_store, alternate_fetch).discover
    result = asyncio.run(service.run_sync(now=NOW))
    assert result.run.status == "success"
    assert result.cleanup_deleted == 1 and result.inserted_items == 1
    row = service.sqlite_store.list_recent_items(90, now=NOW)[0]
    assert row["fetched_at"] == NOW and row["chroma_id"] != old["chroma_id"]
    assert not service.chroma_store.contains_item(old["chroma_id"])
    assert service.chroma_store.contains_item(row["chroma_id"])


def test_status_recovers_crashed_run_but_does_not_misclassify_other_process(tmp_path):
    module = load_module()
    service = make_service(module, tmp_path)
    script = (
        "import os,sys; "
        "from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore; "
        "from plugins.arteta_football_intelligence.run_lease import SyncRunLease; "
        "store=FootballNewsSQLiteStore(sys.argv[1]); "
        "lease=SyncRunLease(store.db_path); assert lease.acquire(); "
        "store.start_sync_run('manual','crashed-worker',lease_owned=True); "
        "print('ready',flush=True); input(); os._exit(0)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, service.sqlite_store.db_path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        assert service.sqlite_store.latest_sync_run()["status"] == "running"
        assert asyncio.run(service.run_sync()).run.status == "skipped"
        assert asyncio.run(service.maintain_index("retry")) is None
        child.communicate("exit\n", timeout=10)
        assert child.returncode == 0
        restarted = module.FootballNewsSQLiteStore(service.sqlite_store.db_path)
        restarted.initialize()
        latest = restarted.latest_sync_run()
        assert latest["status"] == "failed" and latest["finished_at"] > 0
        assert "interrupted" in latest["error_summary"]
        assert asyncio.run(service.run_sync()).run.status == "success"
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize("name,action", [
    ("retry_football_news_index", "retry"), ("rebuild_football_news_index", "rebuild"),
])
def test_importable_maintenance_helpers_require_explicit_admin_and_delegate(monkeypatch, name, action):
    module = load_module()
    helper = getattr(module, name)
    monkeypatch.setattr(module, "get_default_sync_service", lambda: pytest.fail("unauthorized store access"))
    with pytest.raises(PermissionError):
        asyncio.run(helper())
    with pytest.raises(PermissionError):
        asyncio.run(helper("ordinary"))
    calls = []

    async def dispatch(selected, user_id):
        calls.append((selected, user_id))
        return "delegated"

    monkeypatch.setattr(module, "run_football_maintenance", dispatch)
    assert asyncio.run(helper(module.ADMIN_QQ)) == "delegated"
    assert calls == [(action, module.ADMIN_QQ)]

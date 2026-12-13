import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from plugins.arteta_football_intelligence.schema import (
    FOOTBALL_NEWS_NEW_COLUMNS,
    INDEX_STATUSES,
    MIGRATION_VERSION,
    ensure_football_intelligence_schema,
)
from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore


def _columns(conn, table_name):
    return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table_name)}


@pytest.mark.parametrize("invalid_status", [None, "", "unknown", "READY", 0])
def test_v4_index_state_upgrade_preserves_facts_and_enforces_store_and_sql_writes(tmp_path, invalid_status):
    path = str(tmp_path / "index-states.db")
    store = FootballNewsSQLiteStore(path)
    store.initialize()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER football_news_index_status_insert")
        conn.execute("DROP TRIGGER football_news_index_status_update")
        conn.execute("UPDATE football_schema_migrations SET version='football_intelligence_v4'")
        for identity, status in [("invalid", invalid_status)] + [(status, status) for status in INDEX_STATUSES]:
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,summary,published_at,fetched_at,content_hash,index_status,digest_status,updated_at) "
                "VALUES (?,?,?,'source','other','original summary',100,200,?,?,'written',300)",
                (identity, "https://example.test/" + identity, identity, identity, status),
            )
        conn.commit()
        fields = "id,chroma_id,url,title,source,category,summary,published_at,fetched_at,content_hash,digest_status,updated_at"
        before = conn.execute("SELECT " + fields + " FROM football_news_items ORDER BY id").fetchall()
        ensure_football_intelligence_schema(conn)
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT " + fields + " FROM football_news_items ORDER BY id").fetchall() == before
        assert conn.execute("SELECT index_status FROM football_news_items ORDER BY id").fetchall() == [
            ("pending",), *[(status,) for status in INDEX_STATUSES],
        ]
        for retry_attempt in (False, True):
            with pytest.raises(ValueError, match="invalid football index status"):
                store.mark_index_status("invalid", invalid_status, retry_attempt=retry_attempt)
        assert conn.execute("SELECT index_status,updated_at FROM football_news_items WHERE chroma_id='invalid'").fetchone() == ("pending", 300)
        with pytest.raises(sqlite3.IntegrityError, match="invalid football index status"):
            conn.execute("UPDATE football_news_items SET index_status=? WHERE chroma_id='invalid'", (invalid_status,))
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="invalid football index status"):
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash,index_status) "
                "VALUES ('new','https://example.test/new','new','source','other',100,200,'new',?)",
                (invalid_status,),
            )
        conn.rollback()
        for status in INDEX_STATUSES:
            store.mark_index_status("invalid", status)
            assert conn.execute("SELECT index_status FROM football_news_items WHERE chroma_id='invalid'").fetchone() == (status,)
        conn.execute("DROP TRIGGER football_news_index_status_update")
        conn.execute("UPDATE football_news_items SET index_status=? WHERE chroma_id='invalid'", (invalid_status,))
        conn.commit()
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT index_status FROM football_news_items WHERE chroma_id='invalid'").fetchone() == ("pending",)
    assert "invalid" in [row["chroma_id"] for row in store.list_index_repair_items()]


def _indexes(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_football_news_%'"
    ).fetchall()
    return {row[0] for row in rows}


def test_schema_initializes_empty_database_with_legacy_and_new_columns(tmp_path):
    db_path = tmp_path / "news.db"
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_football_intelligence_schema(conn)

        columns = _columns(conn, "football_news_items")
        assert {"id", "chroma_id", "url", "title", "source", "category", "content_hash"}.issubset(columns)
        for name, _ddl in FOOTBALL_NEWS_NEW_COLUMNS:
            assert name in columns

        assert _columns(conn, "football_story_clusters")
        assert _columns(conn, "football_sync_runs")
        assert _columns(conn, "football_sync_cursors")
        assert _columns(conn, "football_ingestion_failures")
        versions = conn.execute("SELECT version FROM football_schema_migrations").fetchall()
        assert (MIGRATION_VERSION,) in versions
    finally:
        conn.close()


def test_concurrent_cold_migrations_recheck_columns_after_database_writer_lock(tmp_path):
    db_path = str(tmp_path / "concurrent.db")
    ready = threading.Barrier(4)

    def initialize():
        with sqlite3.connect(db_path) as conn:
            ready.wait(timeout=5)
            ensure_football_intelligence_schema(conn)
            return _columns(conn, "football_news_items")

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda unused: initialize(), range(4)))
    assert all({name for name, unused in FOOTBALL_NEWS_NEW_COLUMNS}.issubset(result) for result in results)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM football_schema_migrations WHERE version = ?", (MIGRATION_VERSION,)).fetchone()[0] == 1


def test_repeated_initialization_does_not_normalize_entire_fact_table(tmp_path):
    with sqlite3.connect(str(tmp_path / "already-migrated.db")) as conn:
        ensure_football_intelligence_schema(conn)
        statements = []
        conn.set_trace_callback(statements.append)
        ensure_football_intelligence_schema(conn)
        ensure_football_intelligence_schema(conn)
        assert not any("UPDATE FOOTBALL_NEWS_ITEMS SET DIGEST_STATUS" in statement.upper() for statement in statements)
        assert not any("BEGIN IMMEDIATE" in statement.upper() for statement in statements)


def test_current_migration_marker_repairs_missing_columns_and_indexes(tmp_path):
    with sqlite3.connect(str(tmp_path / "partial-current.db")) as conn:
        ensure_football_intelligence_schema(conn)
        conn.execute(
            "INSERT INTO football_news_items "
            "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash) "
            "VALUES ('preserved','https://example.test/preserved','title','source','other',10,20,'hash')",
        )
        conn.execute("DROP INDEX idx_football_news_index_repair")
        conn.execute("DROP INDEX idx_football_news_event_time")
        conn.execute("ALTER TABLE football_news_items DROP COLUMN event_type")
        conn.execute("ALTER TABLE football_sync_runs DROP COLUMN lease_owner")
        conn.commit()

        ensure_football_intelligence_schema(conn)

        assert "event_type" in _columns(conn, "football_news_items")
        assert "lease_owner" in _columns(conn, "football_sync_runs")
        assert {"idx_football_news_index_repair", "idx_football_news_event_time"} <= _indexes(conn)
        assert conn.execute(
            "SELECT chroma_id,url,title,fetched_at FROM football_news_items",
        ).fetchone() == ("preserved", "https://example.test/preserved", "title", 20)


def test_current_migration_marker_recreates_missing_chroma_cleanup_table(tmp_path):
    path = str(tmp_path / "missing-chroma-cleanup.db")
    store = FootballNewsSQLiteStore(path)
    store.initialize()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE football_chroma_cleanup")
        conn.commit()

        ensure_football_intelligence_schema(conn)

        assert "football_chroma_cleanup" in {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'",
            ).fetchall()
        }
        conn.execute(
            "INSERT INTO football_chroma_cleanup(chroma_id, created_at) VALUES (?, ?)",
            ("recoverable-vector", 123),
        )
        conn.commit()
        assert store.list_pending_chroma_cleanup() == ["recoverable-vector"]


def test_current_migration_marker_normalizes_digest_status_when_trigger_is_missing(tmp_path):
    with sqlite3.connect(str(tmp_path / "partial-digest-triggers.db")) as conn:
        ensure_football_intelligence_schema(conn)
        conn.execute(
            "INSERT INTO football_news_items "
            "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash) "
            "VALUES ('item','https://example.test/item','title','source','other',10,20,'hash')",
        )
        conn.execute("DROP TRIGGER football_news_digest_status_update")
        conn.execute("UPDATE football_news_items SET digest_status='invalid'")
        conn.commit()

        ensure_football_intelligence_schema(conn)

        assert conn.execute("SELECT digest_status FROM football_news_items").fetchone() == ("pending",)
        trigger_names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'",
            ).fetchall()
        }
        assert "football_news_digest_status_insert" in trigger_names
        assert "football_news_digest_status_update" in trigger_names


def test_v3_upgrade_adds_ordered_partial_repair_index_without_changing_facts(tmp_path):
    from plugins.arteta_football_intelligence.storage import FootballNewsSQLiteStore

    path = str(tmp_path / "repair-index.db")
    store = FootballNewsSQLiteStore(path)
    store.initialize()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX idx_football_news_index_repair")
        conn.execute("UPDATE football_schema_migrations SET version='football_intelligence_v3'")
        for identity, status, updated in (("ready", "ready", 0), ("failed", "failed", 30), ("pending", "pending", 10), ("cleanup", "cleanup_pending", 1)):
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash,index_status,updated_at) "
                "VALUES (?,?,?,'source','other',100,200,?,?,?)",
                (identity, "https://example.test/" + identity, identity, identity, status, updated),
            )
        conn.commit()
        before = conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall()
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall() == before
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM football_news_items WHERE index_status IN ('pending', 'failed') "
            "ORDER BY updated_at, fetched_at, id LIMIT ?", (2,),
        ).fetchall()
        assert "idx_football_news_index_repair" in str(plan)
        assert "TEMP B-TREE" not in str(plan).upper()
        statements = []
        conn.set_trace_callback(statements.append)
        ensure_football_intelligence_schema(conn)
        assert not any("BEGIN IMMEDIATE" in statement.upper() for statement in statements)
    assert [row["chroma_id"] for row in store.list_index_repair_items(1)] == ["pending"]
    assert [row["chroma_id"] for row in store.list_index_repair_items(2)] == ["pending", "failed"]


def test_schema_migrates_legacy_table_idempotently(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE football_news_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chroma_id TEXT NOT NULL,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                category TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                published_at INTEGER NOT NULL,
                fetched_at INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                UNIQUE(url)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO football_news_items
            (chroma_id, url, title, source, category, summary, published_at, fetched_at, content_hash)
            VALUES ('old-chroma', 'https://example.com/a', 'Old item', 'Legacy', 'premier_league', 'summary', 100, 200, 'hash-a')
            """
        )
        conn.commit()

        ensure_football_intelligence_schema(conn)
        ensure_football_intelligence_schema(conn)

        row = conn.execute("SELECT title, event_type, source_level, index_status, digest_status, chroma_id, fetched_at FROM football_news_items").fetchone()
        assert row == ("Old item", "other", "unknown", "pending", "pending", "old-chroma", 200)
        assert conn.execute("SELECT source_type FROM football_news_items").fetchone() == ("legacy_portal",)
        conn.execute("UPDATE football_news_items SET digest_status = 'written', index_status = 'cleanup_pending'")
        conn.commit()
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT digest_status, index_status, chroma_id, fetched_at FROM football_news_items").fetchone() == (
            "written", "cleanup_pending", "old-chroma", 200,
        )
        assert "idx_football_news_event_time" in _indexes(conn)
        assert "idx_football_news_source_level" in _indexes(conn)
        migration_rows = conn.execute(
            "SELECT COUNT(*) FROM football_schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        ).fetchone()[0]
        assert migration_rows == 1
        conn.execute("UPDATE football_news_items SET source_type = 'media'")
        conn.commit()
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT source_type, chroma_id, fetched_at FROM football_news_items").fetchone() == (
            "media", "old-chroma", 200,
        )
    finally:
        conn.close()


def test_schema_preserves_legacy_duplicate_hashes_and_blocks_new_duplicates(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "legacy-duplicates.db"))
    try:
        ensure_football_intelligence_schema(conn)
        conn.execute("DROP TRIGGER football_news_dedupe_content")
        for suffix in ("one", "two"):
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash) "
                "VALUES (?,?, 'same title','source','other',100,200,'same-hash')",
                ("legacy-" + suffix, "https://example.test/" + suffix),
            )
        conn.commit()
        before = conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall()
        ensure_football_intelligence_schema(conn)
        ensure_football_intelligence_schema(conn)
        assert conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall() == before
        try:
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash) "
                "VALUES ('new','https://example.test/three','same title','source','other',100,300,'same-hash')"
            )
        except sqlite3.IntegrityError:
            conn.rollback()
        else:
            raise AssertionError("new duplicate hash was accepted")
        assert conn.execute("SELECT * FROM football_news_items ORDER BY id").fetchall() == before
    finally:
        conn.close()


@pytest.mark.parametrize("invalid_status", [None, "", "failed", "WRITTEN"])
def test_digest_status_migration_recovers_unknown_states_and_validates_future_writes(tmp_path, invalid_status):
    conn = sqlite3.connect(str(tmp_path / "digest-states.db"))
    try:
        ensure_football_intelligence_schema(conn)
        conn.execute("DROP TRIGGER football_news_digest_status_insert")
        conn.execute("DROP TRIGGER football_news_digest_status_update")
        conn.execute("DELETE FROM football_schema_migrations WHERE version = ?", (MIGRATION_VERSION,))
        for suffix, status in (("invalid", invalid_status), ("done", "written"), ("todo", "pending")):
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,summary,published_at,fetched_at,content_hash,index_status,digest_status) "
                "VALUES (?,?,'legacy title','source','other','preserved summary',100,200,?,'ready',?)",
                (suffix, "https://example.test/" + suffix, suffix, status),
            )
        conn.commit()
        before = conn.execute(
            "SELECT chroma_id,url,title,summary,published_at,fetched_at,content_hash,index_status FROM football_news_items ORDER BY id"
        ).fetchall()
        ensure_football_intelligence_schema(conn)
        ensure_football_intelligence_schema(conn)
        assert conn.execute(
            "SELECT chroma_id,url,title,summary,published_at,fetched_at,content_hash,index_status FROM football_news_items ORDER BY id"
        ).fetchall() == before
        assert conn.execute("SELECT digest_status FROM football_news_items ORDER BY id").fetchall() == [
            ("pending",), ("written",), ("pending",),
        ]
        with pytest.raises(sqlite3.IntegrityError, match="invalid football digest status"):
            conn.execute("UPDATE football_news_items SET digest_status = ? WHERE chroma_id = 'invalid'", (invalid_status,))
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="invalid football digest status"):
            conn.execute(
                "INSERT INTO football_news_items "
                "(chroma_id,url,title,source,category,published_at,fetched_at,content_hash,digest_status) "
                "VALUES ('new','https://example.test/new','new title','source','other',100,200,'new',?)",
                (invalid_status,),
            )
        conn.rollback()
        conn.execute("UPDATE football_news_items SET digest_status = 'written' WHERE chroma_id = 'invalid'")
        conn.commit()
        assert conn.execute("SELECT digest_status FROM football_news_items WHERE chroma_id = 'invalid'").fetchone() == ("written",)
    finally:
        conn.close()

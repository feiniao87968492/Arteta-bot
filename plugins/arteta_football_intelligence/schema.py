import sqlite3
import time
from typing import Iterable, Set, Tuple


MIGRATION_VERSION = "football_intelligence_v5"
INDEX_STATUSES = ("pending", "ready", "failed", "cleanup_pending")

FOOTBALL_NEWS_NEW_COLUMNS = [
    ("canonical_url", "TEXT DEFAULT ''"),
    ("source_domain", "TEXT DEFAULT ''"),
    ("source_type", "TEXT DEFAULT 'legacy_portal'"),
    ("source_level", "TEXT DEFAULT 'unknown'"),
    ("event_type", "TEXT DEFAULT 'other'"),
    ("competition", "TEXT DEFAULT ''"),
    ("teams_json", "TEXT DEFAULT '[]'"),
    ("players_json", "TEXT DEFAULT '[]'"),
    ("coaches_json", "TEXT DEFAULT '[]'"),
    ("status", "TEXT DEFAULT 'reported'"),
    ("confidence", "REAL DEFAULT 0.0"),
    ("story_cluster_id", "TEXT DEFAULT ''"),
    ("last_verified_at", "INTEGER DEFAULT 0"),
    ("expires_at", "INTEGER DEFAULT 0"),
    ("evidence_urls_json", "TEXT DEFAULT '[]'"),
    ("updated_at", "INTEGER DEFAULT 0"),
    ("index_status", "TEXT DEFAULT 'pending'"),
    ("digest_status", "TEXT DEFAULT 'pending'"),
    ("digest_attempted_at", "INTEGER NOT NULL DEFAULT 0"),
]
FOOTBALL_NEWS_BASE_COLUMNS = {
    "id", "chroma_id", "url", "title", "source", "category", "summary",
    "published_at", "fetched_at", "content_hash",
}
FOOTBALL_SCHEMA_TRIGGER_NAMES = {
    "football_news_digest_status_insert",
    "football_news_digest_status_update",
    "football_news_dedupe_content",
    "football_news_dedupe_content_update",
    "football_news_index_status_insert",
    "football_news_index_status_update",
    "football_news_chroma_id_insert",
    "football_news_chroma_id_update",
}
FOOTBALL_SCHEMA_INDEX_NAMES = {
    "idx_football_news_index_repair",
    "idx_football_news_fetched_at",
    "idx_football_news_chroma_identity",
    "idx_football_news_category",
    "idx_football_news_pending_digest",
    "idx_football_news_digest_retry",
    "idx_football_news_digest_retry_cursor",
    "idx_football_news_digest_watermark",
    "idx_football_news_content_hash",
    "idx_football_news_event_time",
    "idx_football_news_story",
    "idx_football_news_verified",
    "idx_football_news_source_level",
    "idx_football_chroma_cleanup_created_at",
}


def _table_columns(conn: sqlite3.Connection, table_name: str) -> Set[str]:
    return set(row[1] for row in conn.execute("PRAGMA table_info(%s)" % table_name).fetchall())


def _has_current_schema_shape(conn: sqlite3.Connection) -> bool:
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'",
        ).fetchall()
    }
    required_tables = {
        "football_news_items", "football_story_clusters", "football_sync_runs",
        "football_sync_cursors", "football_ingestion_failures", "football_chroma_cleanup",
    }
    if not required_tables.issubset(tables):
        return False
    required_news_columns = FOOTBALL_NEWS_BASE_COLUMNS | {
        name for name, _ddl in FOOTBALL_NEWS_NEW_COLUMNS
    }
    if not required_news_columns.issubset(_table_columns(conn, "football_news_items")):
        return False
    if "lease_owner" not in _table_columns(conn, "football_sync_runs"):
        return False
    trigger_names = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'",
        ).fetchall()
    }
    if not FOOTBALL_SCHEMA_TRIGGER_NAMES.issubset(trigger_names):
        return False
    index_names = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'",
        ).fetchall()
    }
    return FOOTBALL_SCHEMA_INDEX_NAMES.issubset(index_names)


def _create_base_news_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_news_items (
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


def _create_migration_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_schema_migrations (
            version TEXT PRIMARY KEY,
            applied_at INTEGER NOT NULL
        )
        """
    )


def _create_story_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_story_clusters (
            story_cluster_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            competition TEXT DEFAULT '',
            current_status TEXT DEFAULT 'reported',
            current_summary TEXT DEFAULT '',
            confidence REAL DEFAULT 0.0,
            source_level TEXT DEFAULT 'unknown',
            latest_news_id TEXT DEFAULT '',
            first_seen_at INTEGER NOT NULL,
            last_verified_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )


def _create_sync_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_sync_runs (
            run_id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            started_at INTEGER NOT NULL,
            finished_at INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            query_count INTEGER DEFAULT 0,
            fetched_count INTEGER DEFAULT 0,
            inserted_count INTEGER DEFAULT 0,
            updated_count INTEGER DEFAULT 0,
            duplicate_count INTEGER DEFAULT 0,
            failed_source_count INTEGER DEFAULT 0,
            error_summary TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_sync_cursors (
            source_key TEXT PRIMARY KEY,
            last_success_at INTEGER NOT NULL,
            last_published_at INTEGER DEFAULT 0,
            continuation_token TEXT DEFAULT '',
            updated_at INTEGER NOT NULL
        )
        """
    )
    if "lease_owner" not in _table_columns(conn, "football_sync_runs"):
        conn.execute("ALTER TABLE football_sync_runs ADD COLUMN lease_owner TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_ingestion_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT DEFAULT '',
            source_key TEXT DEFAULT '',
            url TEXT DEFAULT '',
            reason_code TEXT NOT NULL,
            error_summary TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS football_chroma_cleanup (
            chroma_id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL
        )
        """
    )


def _add_missing_columns(conn: sqlite3.Connection, columns: Iterable[Tuple[str, str]]) -> None:
    existing = _table_columns(conn, "football_news_items")
    for name, ddl in columns:
        if name in existing:
            continue
        conn.execute("ALTER TABLE football_news_items ADD COLUMN %s %s" % (name, ddl))
        existing.add(name)


def _ensure_digest_status(conn: sqlite3.Connection, normalize_existing: bool) -> None:
    if normalize_existing:
        conn.execute(
            "UPDATE football_news_items SET digest_status = 'pending' "
            "WHERE digest_status IS NULL OR digest_status NOT IN ('pending', 'written')"
        )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_digest_status_insert BEFORE INSERT ON football_news_items "
        "WHEN NEW.digest_status IS NULL OR NEW.digest_status NOT IN ('pending', 'written') "
        "BEGIN SELECT RAISE(ABORT, 'invalid football digest status'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_digest_status_update BEFORE UPDATE OF digest_status ON football_news_items "
        "WHEN NEW.digest_status IS NULL OR NEW.digest_status NOT IN ('pending', 'written') "
        "BEGIN SELECT RAISE(ABORT, 'invalid football digest status'); END"
    )


def _ensure_index_status(conn: sqlite3.Connection) -> None:
    conn.execute(
        "UPDATE football_news_items SET index_status = 'pending' "
        "WHERE index_status IS NULL OR index_status NOT IN ('pending', 'ready', 'failed', 'cleanup_pending')"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_index_status_insert BEFORE INSERT ON football_news_items "
        "WHEN NEW.index_status IS NULL OR NEW.index_status NOT IN ('pending', 'ready', 'failed', 'cleanup_pending') "
        "BEGIN SELECT RAISE(ABORT, 'invalid football index status'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_index_status_update BEFORE UPDATE OF index_status ON football_news_items "
        "WHEN NEW.index_status IS NULL OR NEW.index_status NOT IN ('pending', 'ready', 'failed', 'cleanup_pending') "
        "BEGIN SELECT RAISE(ABORT, 'invalid football index status'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_chroma_id_insert BEFORE INSERT ON football_news_items "
        "WHEN EXISTS (SELECT 1 FROM football_news_items WHERE chroma_id = NEW.chroma_id) "
        "BEGIN SELECT RAISE(ABORT, 'duplicate football chroma id'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_chroma_id_update BEFORE UPDATE OF chroma_id ON football_news_items "
        "WHEN NEW.chroma_id IS NOT OLD.chroma_id AND EXISTS "
        "(SELECT 1 FROM football_news_items WHERE chroma_id = NEW.chroma_id AND id != OLD.id) "
        "BEGIN SELECT RAISE(ABORT, 'duplicate football chroma id'); END"
    )


def _create_indexes(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_chroma_cleanup_created_at "
        "ON football_chroma_cleanup(created_at, chroma_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_index_repair "
        "ON football_news_items(updated_at, fetched_at, id) "
        "WHERE index_status IN ('pending', 'failed')"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_fetched_at ON football_news_items(fetched_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_chroma_identity ON football_news_items(chroma_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_category ON football_news_items(category)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_pending_digest "
        "ON football_news_items(digest_status, index_status, fetched_at, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_digest_retry "
        "ON football_news_items(digest_status, index_status, digest_attempted_at, fetched_at, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_digest_retry_cursor "
        "ON football_news_items(digest_status, index_status, id, digest_attempted_at, fetched_at)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_digest_watermark ON football_news_items(digest_attempted_at)")
    indexes = conn.execute("PRAGMA index_list(football_news_items)").fetchall()
    if any(row[1] == "idx_football_news_content_hash" and row[2] for row in indexes):
        conn.execute("DROP INDEX idx_football_news_content_hash")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_content_hash ON football_news_items(content_hash)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_dedupe_content BEFORE INSERT ON football_news_items "
        "WHEN EXISTS (SELECT 1 FROM football_news_items WHERE content_hash = NEW.content_hash) "
        "BEGIN SELECT RAISE(ABORT, 'duplicate football content hash'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS football_news_dedupe_content_update BEFORE UPDATE OF content_hash ON football_news_items "
        "WHEN NEW.content_hash IS NOT OLD.content_hash AND EXISTS "
        "(SELECT 1 FROM football_news_items WHERE content_hash = NEW.content_hash AND id != OLD.id) "
        "BEGIN SELECT RAISE(ABORT, 'duplicate football content hash'); END"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_event_time "
        "ON football_news_items(event_type, published_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_story "
        "ON football_news_items(story_cluster_id, published_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_football_news_verified ON football_news_items(last_verified_at DESC)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_football_news_source_level "
        "ON football_news_items(source_level, published_at DESC)"
    )


def ensure_football_intelligence_schema(conn: sqlite3.Connection) -> None:
    migration_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'football_schema_migrations'",
    ).fetchone()
    if migration_table and conn.execute(
        "SELECT 1 FROM football_schema_migrations WHERE version = ?", (MIGRATION_VERSION,),
    ).fetchone():
        if _has_current_schema_shape(conn):
            return
    existing_triggers = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'",
        ).fetchall()
    }
    digest_triggers = {
        "football_news_digest_status_insert", "football_news_digest_status_update",
    }
    normalize_digest_status = not digest_triggers.issubset(existing_triggers)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    _create_base_news_table(conn)
    _create_migration_table(conn)
    migrated = conn.execute(
        "SELECT 1 FROM football_schema_migrations WHERE version = ?", (MIGRATION_VERSION,),
    ).fetchone() is not None
    _add_missing_columns(conn, FOOTBALL_NEWS_NEW_COLUMNS)
    _ensure_digest_status(conn, normalize_existing=not migrated or normalize_digest_status)
    _ensure_index_status(conn)
    _create_story_table(conn)
    _create_sync_tables(conn)
    _create_indexes(conn)
    conn.execute(
        "INSERT OR IGNORE INTO football_schema_migrations(version, applied_at) VALUES (?, ?)",
        (MIGRATION_VERSION, int(time.time())),
    )
    conn.commit()


def migrate_database(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        ensure_football_intelligence_schema(conn)
    finally:
        conn.close()

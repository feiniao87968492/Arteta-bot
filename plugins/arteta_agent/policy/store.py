import os
import sqlite3
import time
from pathlib import Path


def sqlite_path() -> Path:
    configured = os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH")
    if configured:
        return Path(configured)
    legacy = os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_PATH")
    if legacy:
        return Path(legacy).with_suffix(".db")
    for variable in ("ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        if os.environ.get(variable):
            return Path(os.environ[variable]).with_name("agent_behavior_policy.db")
    return Path.cwd() / "config" / "agent_behavior_policy.db"


def legacy_paths():
    root = Path.cwd() / "config"
    return [
        ("behavior", Path(os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_PATH") or root / "agent_behavior_policy.json")),
        ("ui", Path(os.environ.get("ARTETA_AGENT_UI_PREFS_PATH") or root / "agent_ui_preferences.json")),
        ("tool", Path(os.environ.get("ARTETA_AGENT_TOOL_POLICY_PATH") or root / "agent_tool_policy.json")),
    ]


def legacy_primary_path():
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        if os.environ.get(variable):
            return Path(os.environ[variable])
    return Path.cwd() / "config" / "agent_behavior_policy.json"


def _enable_wal(conn):
    deadline = time.monotonic() + 30.0
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as error:
            if "locked" not in str(error).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def connect():
    path = sqlite_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        _enable_wal(conn)
        conn.execute("BEGIN IMMEDIATE")
        had_policies = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='behavior_policies'").fetchone())
        had_migrations = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='behavior_policy_migrations'").fetchone())
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_policies (
            group_id TEXT NOT NULL, policy_key TEXT NOT NULL, value_json TEXT NOT NULL,
            mode TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
            remaining_turns INTEGER NULL, PRIMARY KEY (group_id, policy_key))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_phrase_styles (
            group_id TEXT NOT NULL, phrase TEXT NOT NULL, value_json TEXT NOT NULL,
            remaining_turns INTEGER NULL, PRIMARY KEY (group_id, phrase))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_policy_migrations (
            source_path TEXT PRIMARY KEY, rejected_count INTEGER NOT NULL DEFAULT 0)""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_phrase_styles)")}
        if "remaining_turns" not in columns:
            conn.execute("ALTER TABLE behavior_phrase_styles ADD COLUMN remaining_turns INTEGER NULL")
        source = legacy_primary_path()
        if had_policies and not had_migrations and source.with_name(source.name + ".bak").exists():
            conn.execute("INSERT OR IGNORE INTO behavior_policy_migrations (source_path) VALUES (?)", (str(source.resolve()),))
        conn.execute("COMMIT")
        return conn
    except BaseException:
        conn.close()
        raise

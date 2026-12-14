import hashlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path


LOCK_TIMEOUT_SECONDS = 0.05
LEGACY_SOURCE_MAX_BYTES = 4 * 1024 * 1024


def read_legacy_bytes(path):
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > LEGACY_SOURCE_MAX_BYTES:
            raise OSError("legacy policy source exceeds byte limit")
        content = stream.read(LEGACY_SOURCE_MAX_BYTES + 1)
    if len(content) > LEGACY_SOURCE_MAX_BYTES:
        raise OSError("legacy policy source exceeds byte limit")
    return content


def is_busy_error(error):
    return "locked" in str(error).lower() or "busy" in str(error).lower()


def configured_path(value):
    path = Path(value)
    return path if path.is_absolute() else Path(__file__).resolve().parents[3] / path


def sqlite_path() -> Path:
    configured = os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH")
    if configured:
        lowered = str(configured).strip().lower()
        if lowered == ":memory:" or (lowered.startswith("file:") and (
                lowered.startswith("file::memory:") or "mode=memory" in lowered)):
            raise OSError("in-memory policy databases are unsupported")
        candidate = configured_path(configured)
    elif os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_PATH"):
        legacy = configured_path(os.environ["ARTETA_AGENT_BEHAVIOR_POLICY_PATH"])
        candidate = legacy.with_suffix(".db")
        if candidate == legacy:
            candidate = legacy.with_name(legacy.name + ".sqlite3")
    else:
        candidate = Path(__file__).resolve().parents[3] / "config" / "agent_behavior_policy.db"
        for variable in ("ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
            if os.environ.get(variable):
                candidate = configured_path(os.environ[variable]).with_name("agent_behavior_policy.db")
                break
    resolved = os.path.normcase(str(candidate.resolve()))
    if any(resolved == os.path.normcase(str(source.resolve())) for kind, source in legacy_paths()):
        raise OSError("policy database path conflicts with a legacy JSON source")
    return candidate


def legacy_paths():
    root = Path(__file__).resolve().parents[3] / "config"
    paths = [
        ("behavior", configured_path(os.environ.get("ARTETA_AGENT_BEHAVIOR_POLICY_PATH") or root / "agent_behavior_policy.json")),
        ("ui", configured_path(os.environ.get("ARTETA_AGENT_UI_PREFS_PATH") or root / "agent_ui_preferences.json")),
        ("tool", configured_path(os.environ.get("ARTETA_AGENT_TOOL_POLICY_PATH") or root / "agent_tool_policy.json")),
    ]
    if not any(os.environ.get(variable) for variable in (
            "ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH")):
        for kind, primary in list(paths):
            former_default = Path.cwd() / "config" / primary.name
            if os.path.normcase(str(former_default.resolve())) != os.path.normcase(str(primary.resolve())):
                paths.append((kind, former_default))
    return paths


def legacy_primary_path():
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        if os.environ.get(variable):
            return configured_path(os.environ[variable])
    return Path.cwd() / "config" / "agent_behavior_policy.json"


def _enable_wal(conn):
    deadline = time.monotonic() + 0.25
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as error:
            if "locked" not in str(error).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _schema_ready(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"behavior_policies", "behavior_phrase_styles", "behavior_policy_migrations", "behavior_policy_pending_sources"} <= tables:
        return False
    columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_phrase_styles)")}
    policy_columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_policies)")}
    triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    return ({"remaining_turns", "mode", "revision"} <= columns and "revision" in policy_columns
            and {"behavior_policy_insert_revision", "behavior_phrase_insert_revision"} <= triggers)


def sync_backup_directory(directory):
    if os.name == "nt":
        return
    descriptor = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def preserve_legacy_backup(path, content):
    backup = path.with_name(path.name + ".bak")
    if backup.exists():
        if read_legacy_bytes(backup) == content:
            sync_backup_directory(path.parent)
            return backup
        backup = path.with_name(path.name + ".bak." + hashlib.sha256(content).hexdigest())
        if backup.exists():
            if read_legacy_bytes(backup) != content:
                raise OSError("legacy content-addressed backup does not match source")
            sync_backup_directory(path.parent)
            return backup
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=path.name + ".backup-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if read_legacy_bytes(temporary) != content:
            raise OSError("legacy backup verification failed")
        try:
            os.link(str(temporary), str(backup))
        except FileExistsError:
            if read_legacy_bytes(backup) != content:
                return preserve_legacy_backup(path, content)
        if read_legacy_bytes(backup) != content:
            raise OSError("legacy backup verification failed")
        sync_backup_directory(path.parent)
        return backup
    finally:
        if temporary is not None:
            temporary.unlink()


def connect():
    path = sqlite_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=LOCK_TIMEOUT_SECONDS, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=50")
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            _enable_wal(conn)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "behavior_policy_pending_sources" in tables:
            pending_columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_policy_pending_sources)")}
            if "observed_hash" not in pending_columns:
                conn.execute("BEGIN IMMEDIATE")
                pending_columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_policy_pending_sources)")}
                if "observed_hash" not in pending_columns:
                    conn.execute("ALTER TABLE behavior_policy_pending_sources ADD COLUMN observed_hash TEXT NOT NULL DEFAULT ''")
                conn.execute("COMMIT")
        if _schema_ready(conn):
            _migrate_legacy_phrase_rows(conn)
            return conn
        conn.execute("BEGIN IMMEDIATE")
        if _schema_ready(conn):
            _migrate_legacy_phrase_rows(conn)
            conn.execute("COMMIT")
            return conn
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_policies (
            group_id TEXT NOT NULL, policy_key TEXT NOT NULL, value_json TEXT NOT NULL,
            mode TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
            remaining_turns INTEGER NULL, PRIMARY KEY (group_id, policy_key))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_phrase_styles (
            group_id TEXT NOT NULL, phrase TEXT NOT NULL, value_json TEXT NOT NULL,
            remaining_turns INTEGER NULL, mode TEXT NOT NULL DEFAULT 'soft', PRIMARY KEY (group_id, phrase))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_policy_migrations (
            source_path TEXT PRIMARY KEY, rejected_count INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS behavior_policy_pending_sources (
            source_path TEXT PRIMARY KEY, backup_path TEXT NOT NULL, content_hash TEXT NOT NULL,
            observed_hash TEXT NOT NULL DEFAULT '')""")
        pending_columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_policy_pending_sources)")}
        if "observed_hash" not in pending_columns:
            conn.execute("ALTER TABLE behavior_policy_pending_sources ADD COLUMN observed_hash TEXT NOT NULL DEFAULT ''")
        policy_columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_policies)")}
        if "revision" not in policy_columns:
            _split_legacy_highlight_names(conn)
            conn.execute("ALTER TABLE behavior_policies ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(behavior_phrase_styles)")}
        if "revision" not in columns:
            conn.execute("ALTER TABLE behavior_phrase_styles ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
        if "remaining_turns" not in columns:
            conn.execute("ALTER TABLE behavior_phrase_styles ADD COLUMN remaining_turns INTEGER NULL")
        if "mode" not in columns:
            conn.execute("ALTER TABLE behavior_phrase_styles ADD COLUMN mode TEXT NOT NULL DEFAULT 'soft'")
            for group_id, phrase, value_json in conn.execute("SELECT group_id, phrase, value_json FROM behavior_phrase_styles").fetchall():
                try:
                    value = json.loads(value_json)
                    mode = value.get("mode", "soft") if isinstance(value, dict) else "hard"
                    mode = "soft" if mode == "soft" else "hard"
                except (ValueError, TypeError, RecursionError):
                    mode = "hard"
                conn.execute("UPDATE behavior_phrase_styles SET mode=? WHERE group_id=? AND phrase=?", (mode, group_id, phrase))
        _migrate_legacy_phrase_rows(conn)
        conn.execute("UPDATE behavior_policies SET revision=lower(hex(randomblob(16))) WHERE revision=''")
        conn.execute("UPDATE behavior_phrase_styles SET revision=lower(hex(randomblob(16))) WHERE revision=''")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS behavior_policy_insert_revision
            AFTER INSERT ON behavior_policies WHEN NEW.revision=''
            BEGIN
                UPDATE behavior_policies SET revision=lower(hex(randomblob(16)))
                WHERE group_id=NEW.group_id AND policy_key=NEW.policy_key;
            END""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS behavior_phrase_insert_revision
            AFTER INSERT ON behavior_phrase_styles WHEN NEW.revision=''
            BEGIN
                UPDATE behavior_phrase_styles SET revision=lower(hex(randomblob(16)))
                WHERE group_id=NEW.group_id AND phrase=NEW.phrase;
            END""")
        conn.execute("COMMIT")
        return conn
    except BaseException:
        conn.close()
        raise


def _split_legacy_highlight_names(conn):
    from ..behavior_policy import _normalize_value

    for group_id, value_json, mode, reason, source, remaining in conn.execute(
        """SELECT group_id, value_json, mode, reason, source, remaining_turns
        FROM behavior_policies WHERE policy_key='render.reply_body.name_highlight'"""
    ).fetchall():
        try:
            value = json.loads(value_json)
            if not isinstance(value, dict) or "target_names" not in value:
                continue
            names = _normalize_value("render.reply_body.target_names", value.pop("target_names"))
            style = _normalize_value("render.reply_body.name_highlight", value)
        except (TypeError, ValueError, OverflowError, RecursionError):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO behavior_policies
            (group_id, policy_key, value_json, mode, reason, source, remaining_turns)
            VALUES (?, 'render.reply_body.target_names', ?, ?, ?, ?, ?)""",
            (group_id, json.dumps(names, ensure_ascii=False), mode, reason, source, remaining),
        )
        conn.execute(
            """UPDATE behavior_policies SET value_json=?
            WHERE group_id=? AND policy_key='render.reply_body.name_highlight'""",
            (json.dumps(style, ensure_ascii=False), group_id),
        )


def _legacy_phrase_rows(conn):
    rows = []
    for group_id, value_json, mode, reason, source, remaining, revision in conn.execute(
        "SELECT group_id,value_json,mode,reason,source,remaining_turns,revision FROM behavior_policies WHERE policy_key='render.phrase_style'"
    ).fetchall():
        try:
            value = json.loads(value_json)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(value, dict) or not isinstance(value.get("phrase"), str) or not value["phrase"].strip():
            continue
        value["phrase"] = value["phrase"].strip()
        value.setdefault("mode", mode)
        value.setdefault("reason", reason)
        value.setdefault("source", source)
        try:
            serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError):
            continue
        rows.append((group_id, value["phrase"], serialized, remaining, mode, revision))
    return rows


def _migrate_legacy_phrase_rows(conn):
    rows = _legacy_phrase_rows(conn)
    if not rows:
        return
    from ..behavior_policy import _repair_stored_style
    from .styles import merge_style

    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if owned:
            rows = _legacy_phrase_rows(conn)
        for row in rows:
            current = conn.execute("""SELECT value_json, remaining_turns, mode FROM behavior_phrase_styles
                WHERE group_id=? AND phrase=?""", row[:2]).fetchone()
            if current is None:
                conn.execute("""INSERT INTO behavior_phrase_styles
                    (group_id,phrase,value_json,remaining_turns,mode,revision) VALUES (?,?,?,?,?,?)""", row)
            else:
                legacy = row[2:5]
                current_active = current[1] is None or (type(current[1]) is int and current[1] > 0)
                legacy_active = legacy[1] is None or (type(legacy[1]) is int and legacy[1] > 0)
                use_legacy = legacy_active and (not current_active or (legacy[2] != "soft" and current[2] == "soft"))
                preferred, alternate = (legacy, current) if use_legacy else (current, legacy)
                style = _repair_stored_style(preferred[0], allow_metadata=True)
                if current_active and legacy_active:
                    style = merge_style(_repair_stored_style(alternate[0], allow_metadata=True), style)
                style["mode"] = "soft" if preferred[2] == "soft" else "hard"
                style["phrase"] = row[1]
                conn.execute("""UPDATE behavior_phrase_styles SET value_json=?, remaining_turns=?, mode=?,
                    revision=lower(hex(randomblob(16))) WHERE group_id=? AND phrase=?""",
                    (json.dumps(style, ensure_ascii=False), preferred[1], style["mode"], *row[:2]))
            conn.execute("DELETE FROM behavior_policies WHERE group_id=? AND policy_key='render.phrase_style'", (row[0],))
        if owned:
            conn.execute("COMMIT")
    except BaseException:
        if owned and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

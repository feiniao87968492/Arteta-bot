import json
import sqlite3

import pytest

from plugins.arteta_agent import behavior_policy as policy, tool_policy, ui_preferences
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.service import finish_agent_run, prepare_agent_run
from test_policy_consolidation import context, write_json


@pytest.mark.parametrize("package_sources", [False, True])
def test_cwd_ui_and_tool_migrate_with_package_precedence_and_no_resurrection(tmp_path, monkeypatch, package_sources):
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        monkeypatch.delenv(variable, raising=False)
    package = tmp_path / "package"
    monkeypatch.setattr(store, "__file__", str(package / "plugins/arteta_agent/policy/store.py"))
    launch = tmp_path / "launch"
    (launch / "config").mkdir(parents=True)
    monkeypatch.chdir(launch)
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "shared.db"))
    ui_source = launch / "config/agent_ui_preferences.json"
    tool_source = launch / "config/agent_tool_policy.json"
    write_json(ui_source, {"groups": {"one": {"reply_body": {"color": "red", "bold": True}}}})
    write_json(tool_source, {"groups": {"one": {"tools": {
        "solve_math_question": {"remaining_turns": 2}, "send_mood_emoji": {"remaining_turns": 1},
    }}}})
    originals = {path: path.read_bytes() for path in (ui_source, tool_source)}
    if package_sources:
        (package / "config").mkdir(parents=True)
        write_json(package / "config/agent_ui_preferences.json", {"groups": {"one": {"reply_body": {"color": "blue"}}}})
        write_json(package / "config/agent_tool_policy.json", {"groups": {"one": {"tools": {
            "solve_math_question": {"remaining_turns": 3},
        }}}})
    assert ui_preferences.get_group_preference("one", "reply_body")["color"] == ("blue" if package_sources else "red")
    assert tool_policy.get_disabled_tools("one") == {"solve_math_question", "solve_science_question", "send_mood_emoji"}
    assert tool_policy.get_group_tool_blocks("one")["solve_math_question"]["remaining_turns"] == (3 if package_sources else 2)
    assert ui_preferences.get_group_preference("two", "reply_body") == {}
    assert tool_policy.get_disabled_tools("two") == set()
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        markers = {row[0] for row in conn.execute("SELECT source_path FROM behavior_policy_migrations")}
    for path, original in originals.items():
        assert path.read_bytes() == path.with_name(path.name + ".bak").read_bytes() == original
        assert any(str(path.resolve()) in marker for marker in markers)
    assert policy.delete_group_policy("one", "render.reply_body")
    for _ in range(3):
        policy.consume_group_policy_turn("one")
    for _ in range(2):
        assert ui_preferences.get_group_preference("one", "reply_body") == {}
        assert tool_policy.get_disabled_tools("one") == set()


@pytest.mark.parametrize("source_override", [False, True])
def test_cwd_source_discovery_deduplicates_root_and_respects_explicit_source(tmp_path, monkeypatch, source_override):
    for variable in ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "ARTETA_AGENT_UI_PREFS_PATH", "ARTETA_AGENT_TOOL_POLICY_PATH"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(store, "__file__", str(tmp_path / "plugins/arteta_agent/policy/store.py"))
    launch = tmp_path / "launch" if source_override else tmp_path
    launch.mkdir(exist_ok=True)
    monkeypatch.chdir(launch)
    if source_override:
        monkeypatch.setenv("ARTETA_AGENT_UI_PREFS_PATH", str(tmp_path / "explicit-ui.json"))
    paths = store.legacy_paths()
    assert len(paths) == 3
    assert len({(kind, str(path.resolve())) for kind, path in paths}) == 3
    if source_override:
        assert paths[1][1] == tmp_path / "explicit-ui.json"


@pytest.mark.parametrize("phrase", [False, True])
def test_old_sqlite_replacements_receive_new_revision_and_survive_older_completion(phrase):
    key = "render.phrase_style" if phrase else "render.reply_body"
    value = {"phrase": "focus", "color": "red"} if phrase else {"color": "red"}
    policy.set_group_policy("one", key, value, ttl_turns=2)
    sql = """INSERT OR REPLACE INTO behavior_phrase_styles
        (group_id,phrase,value_json,remaining_turns,mode) VALUES (?,?,?,?,?)""" if phrase else """INSERT OR REPLACE INTO behavior_policies
        (group_id,policy_key,value_json,mode,reason,source,remaining_turns) VALUES (?,?,?,?,?,?,?)"""
    args = ("one", "focus", json.dumps(value), 2, "soft") if phrase else (
        "one", key, json.dumps(value), "soft", "old writer", "compatibility", 2)
    revisions = []
    for attempt in range(2):
        ctx = context()
        prepared = prepare_agent_run([], ctx, None, set())
        before = policy.snapshot_expiring_policies("one")
        with sqlite3.connect(str(store.sqlite_path())) as conn:
            conn.execute(sql, args)
        after = policy.snapshot_expiring_policies("one")
        bucket = "phrases" if phrase else "policies"
        revision = after[bucket][0][1]
        assert revision and len(revision) == 32 and revision != before[bucket][0][1]
        revisions.append(revision)
        finish_agent_run("focus", ctx, prepared)
        remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
        assert remaining["ttl_turns"] == 2
    assert revisions[0] != revisions[1]
    next_ctx = context()
    prepared = prepare_agent_run([], next_ctx, None, set())
    finish_agent_run("focus", next_ctx, prepared)
    remaining = policy.get_phrase_styles("one")[0] if phrase else policy.get_group_policy("one", key)
    assert remaining["ttl_turns"] == 1
    assert policy.list_group_policies("two") == {}


def test_schema_upgrade_backfills_empty_revisions_and_preserves_current_revisions():
    path = store.sqlite_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        conn.execute("""CREATE TABLE behavior_policies (
            group_id TEXT, policy_key TEXT, value_json TEXT, mode TEXT, reason TEXT,
            source TEXT, remaining_turns INTEGER, PRIMARY KEY(group_id,policy_key))""")
        conn.execute("""CREATE TABLE behavior_phrase_styles (
            group_id TEXT, phrase TEXT, value_json TEXT, PRIMARY KEY(group_id,phrase))""")
        conn.execute("INSERT INTO behavior_policies VALUES ('one','emoji.enabled','false','soft','','old',2)")
        conn.execute("INSERT INTO behavior_phrase_styles VALUES ('one','focus',?)",
                     (json.dumps({"phrase": "focus", "bold": True}),))
    conn = store.connect()
    try:
        policy_revision = conn.execute("SELECT revision FROM behavior_policies").fetchone()[0]
        phrase_revision = conn.execute("SELECT revision FROM behavior_phrase_styles").fetchone()[0]
        assert len(policy_revision) == len(phrase_revision) == 32
        assert policy_revision != phrase_revision
        assert store._schema_ready(conn)
    finally:
        conn.close()
    assert policy.get_group_policy("one", "emoji.enabled")["ttl_turns"] == 2
    assert policy.get_phrase_styles("one") == [{"phrase": "focus", "bold": True}]
    conn = store.connect()
    try:
        assert conn.execute("SELECT revision FROM behavior_policies").fetchone()[0] == policy_revision
        assert conn.execute("SELECT revision FROM behavior_phrase_styles").fetchone()[0] == phrase_revision
    finally:
        conn.close()


@pytest.mark.parametrize("names_first", [False, True])
@pytest.mark.parametrize("invalid", [
    None,
    {"value": 1},
    {"value": {"names": ["wrong"]}},
    {"value": ["wrong"], "ttl_turns": True},
    {"value": ["wrong"], "ttl_turns": "2"},
    {"value": ["wrong"], "mode": "invalid"},
    {"value": ["wrong"], "source": "x" * (policy.MAX_POLICY_METADATA_CHARS + 1)},
])
def test_invalid_canonical_names_cannot_suppress_valid_embedded_migration(tmp_path, monkeypatch, names_first, invalid):
    source = tmp_path / "legacy.json"
    names_key = "render.reply_body.target_names"
    highlight_key = "render.reply_body.name_highlight"
    entries = [(highlight_key, {"value": {"color": "red", "target_names": ["player"]}, "ttl_turns": 2}),
               (names_key, invalid)]
    write_json(source, {"groups": {"one": {"policies": dict(reversed(entries) if names_first else entries)}}})
    original = source.read_bytes()
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(source))
    assert ui_preferences.apply_text_preferences("player wrong", "one") == "[red]player[/red] wrong"
    names = policy.get_group_policy("one", names_key)
    assert names["value"] == ["player"] and names["ttl_turns"] == 2
    assert policy.list_group_policies("two") == {}
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", names_key)["ttl_turns"] == 1
    policy.consume_group_policy_turn("one")
    assert ui_preferences.apply_text_preferences("player", "one") == "player"
    assert source.read_bytes() == source.with_name(source.name + ".bak").read_bytes() == original
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT SUM(rejected_count) FROM behavior_policy_migrations").fetchone()[0] == 1


@pytest.mark.parametrize("remaining", [None, 2])
def test_phrase_key_mismatch_is_excluded_from_direct_read_snapshot_and_expiry(remaining):
    policy.set_group_policy("one", "render.phrase_style", {"phrase": "focus", "color": "red"}, ttl_turns=remaining)
    policy.set_group_policy("one", "render.phrase_style", {"phrase": "valid", "bold": True}, ttl_turns=1)
    policy.set_group_policy("two", "render.phrase_style", {"phrase": "other", "color": "blue"})
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        conn.execute("UPDATE behavior_phrase_styles SET value_json=? WHERE group_id='one' AND phrase='focus'",
                     (json.dumps({"phrase": "other", "color": "red"}),))
        before = conn.execute("SELECT * FROM behavior_phrase_styles WHERE group_id='one' AND phrase='focus'").fetchone()
    assert [rule["phrase"] for rule in policy.get_phrase_styles("one")] == ["valid"]
    snapshot = policy.snapshot_policy_state("one")
    assert [rule["phrase"] for rule in snapshot["phrase_styles"]] == ["valid"]
    assert [entry[0] for entry in snapshot["expiring"]["phrases"]] == ["valid"]
    render_snapshot = ui_preferences.snapshot_text_preferences("one", policy_snapshot=snapshot)
    assert ui_preferences.apply_text_preferences("focus other valid", "one", snapshot=render_snapshot) == "focus other [bold]valid[/bold]"
    assert ui_preferences.apply_text_preferences("other", "two") == "[blue]other[/blue]"
    policy.consume_group_policy_turn("one", snapshot["expiring"])
    assert policy.get_phrase_styles("one") == []
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT * FROM behavior_phrase_styles WHERE group_id='one' AND phrase='focus'").fetchone() == before

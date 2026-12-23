import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from plugins.arteta_agent.profile_refresh import (
    ProfileRefreshPolicy,
    ProfileRefreshError,
    ProfileRefreshService,
    SCHEMA,
    has_displayable_profile,
    merge_profile,
    meaningful_fact_hashes,
    parse_profile,
    resolve_profile_refresh_policy,
)


NOW = 1800000000


def make_db(path, profile=None, messages=None):
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE players (user_id TEXT, group_id TEXT, nickname TEXT, level TEXT DEFAULT '青训生', "
        "favorability INTEGER DEFAULT 0, last_seen INTEGER, profile_json TEXT DEFAULT '{}', "
        "PRIMARY KEY (user_id, group_id))"
    )
    connection.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, message TEXT, timestamp INTEGER)"
    )
    connection.execute(
        "CREATE TABLE profile_updates (id INTEGER PRIMARY KEY, user_id TEXT, group_id TEXT, old_profile TEXT, "
        "new_profile TEXT, trigger_message TEXT, timestamp INTEGER)"
    )
    connection.execute(
        "INSERT INTO players (user_id, group_id, nickname, profile_json) VALUES (?, ?, ?, ?)",
        ("u1", "g1", "球员", json.dumps(profile or {}, ensure_ascii=False)),
    )
    for index, message in enumerate(messages or [], 1):
        connection.execute(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?)",
            (index, "u1", "g1", message, NOW - index),
        )
    connection.commit()
    connection.close()


def service(path, clock=None, policy=None):
    return ProfileRefreshService(
        str(path), policy=policy or ProfileRefreshPolicy(), clock=clock or (lambda: NOW),
    )


@pytest.mark.parametrize("chatter", ["我现在是在看比赛", "我目前是在吃饭", "我是在等车", "我最近是很开心"])
def test_transient_first_person_chatter_is_not_background(chatter):
    assert meaningful_fact_hashes([chatter], {}, ProfileRefreshPolicy()) == []


def test_private_refresh_claims_are_isolated_per_user(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["我叫张三"])
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("UPDATE players SET group_id='private'")
        connection.execute("UPDATE messages SET group_id='private'")
        connection.execute("INSERT INTO players(user_id,group_id,nickname) VALUES('u2','private','球员二')")
        connection.execute("INSERT INTO messages VALUES(2,'u2','private','我叫李四',?)", (NOW,))

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first(snapshot):
            entered.set()
            await release.wait()
            return {"real_name": "张三"}

        async def second(snapshot):
            return {"real_name": "李四"}

        running = asyncio.create_task(service(db_path).refresh("u1", "private", first, explicit=True))
        await entered.wait()
        try:
            assert await service(db_path).refresh("u2", "private", second, explicit=True)
            assert not await service(db_path).refresh("u1", "private", second, explicit=True)
        finally:
            release.set()
        assert await running

    asyncio.run(run())


def test_clear_disables_automatic_daily_and_fact_refresh_until_explicit_request(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"_profile_cleared": True}, ["我叫张三"])
    profile_service = service(db_path)
    assert not asyncio.run(profile_service.eligible("u1", "g1"))
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("UPDATE profile_refresh_state SET fact_hashes_json='[\"interests:obsolete\"]'")
    future = service(db_path, clock=lambda: NOW + 86401)
    assert not asyncio.run(future.eligible("u1", "g1"))
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"real_name": "张三"}

    assert not asyncio.run(future.refresh("u1", "g1", generate))
    assert calls == []
    assert asyncio.run(future.refresh("u1", "g1", generate, explicit=True))
    assert len(calls) == 1
    with sqlite3.connect(str(db_path)) as connection:
        stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
        hashes = json.loads(connection.execute("SELECT fact_hashes_json FROM profile_refresh_state").fetchone()[0])
    assert "_profile_cleared" not in stored
    assert "interests:obsolete" not in hashes


def test_refresh_preserves_effective_history_profile_and_raw_cas_baseline(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["我平时喜欢摄影"])
    prior = {"real_name": "张三", "background": "程序员", "last_profile_update": NOW}
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO profile_updates VALUES(1,'u1','g1','{}',?,'legacy',?)",
            (json.dumps(prior), NOW - 1),
        )

    async def generate(snapshot):
        assert snapshot["raw_profile"] == "{}"
        assert snapshot["profile"] == prior
        return {"interests": "摄影"}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
        history = connection.execute("SELECT old_profile FROM profile_updates ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert stored["real_name"] == "张三"
    assert stored["background"] == "程序员"
    assert history == "{}"


def test_manual_correction_excludes_old_messages_but_allows_new_facts(tmp_path, monkeypatch):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"real_name": "张三", "last_profile_update": NOW - 86401}, ["我叫张三"])
    monkeypatch.setattr("dashboard.api.services.sqlite_service.time.time", lambda: NOW)
    dashboard = SQLiteService(str(db_path))
    monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})
    baseline = {"real_name": "张三", "last_profile_update": NOW - 86401}
    dashboard.update_user_profile("g1", "u1", {**baseline, "real_name": "李四"}, base_profile=baseline)
    profile_service = service(db_path)
    assert not asyncio.run(profile_service.eligible("u1", "g1"))
    assert not asyncio.run(service(db_path, clock=lambda: NOW + 86401).eligible("u1", "g1"))
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("INSERT INTO messages VALUES(2,'u1','g1','我平时喜欢摄影',?)", (NOW,))

    async def generate(snapshot):
        assert [row[0] for row in snapshot["rows"]] == ["我平时喜欢摄影"]
        assert snapshot["profile"]["real_name"] == "李四"
        return {"interests": "摄影"}

    assert asyncio.run(profile_service.refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    assert stored["real_name"] == "李四"


def test_manual_correction_resets_fact_baseline_for_later_restatements(tmp_path, monkeypatch):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    baseline = {"real_name": "张三", "last_profile_update": NOW}
    make_db(db_path, baseline, ["我叫张三"])
    assert not asyncio.run(service(db_path).eligible("u1", "g1"))
    with sqlite3.connect(str(db_path)) as connection:
        previous_hashes = meaningful_fact_hashes(["我叫张三"], {}, ProfileRefreshPolicy())
        connection.execute("UPDATE profile_refresh_state SET fact_hashes_json=?", (json.dumps(previous_hashes),))
    dashboard = SQLiteService(str(db_path))
    monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})
    monkeypatch.setattr("dashboard.api.services.sqlite_service.time.time", lambda: NOW)
    dashboard.update_user_profile("g1", "u1", {**baseline, "real_name": "李四"}, base_profile=baseline)
    assert not asyncio.run(service(db_path).eligible("u1", "g1"))
    with sqlite3.connect(str(db_path)) as connection:
        assert json.loads(connection.execute("SELECT fact_hashes_json FROM profile_refresh_state").fetchone()[0]) == []
        connection.execute("INSERT INTO messages VALUES(2,'u1','g1','我叫张三',?)", (NOW + 1,))
    assert asyncio.run(service(db_path, clock=lambda: NOW + 1).eligible("u1", "g1"))


@pytest.mark.parametrize("background", [
    "今年28岁；住在北京；20岁时去过伦敦",
    ["今年28岁", "住在北京", "20岁时去过伦敦"],
])
@pytest.mark.parametrize("provider_age", ["今年29岁", "今年29岁了"])
def test_current_age_replaces_obsolete_age_without_losing_other_background(tmp_path, background, provider_age):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"background": background}, ["我今年29岁"])

    async def generate(snapshot):
        return {"background": provider_age}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        profile = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    saved_background = json.dumps(profile["background"], ensure_ascii=False)
    assert "28岁" not in saved_background
    assert "29岁" in saved_background
    assert "住在北京" in saved_background
    assert "20岁时去过伦敦" in saved_background
    assert not asyncio.run(service(db_path, clock=lambda: NOW + 601).eligible("u1", "g1"))


def test_schema_migration_handles_duplicate_column_race_and_preserves_real_errors(tmp_path):
    import aiosqlite

    db_path = tmp_path / "profiles.db"
    make_db(db_path)
    old_schema = SCHEMA.replace("    last_explicit_attempt_at INTEGER NOT NULL DEFAULT 0,\n", "")
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute(old_schema)

    class MigratingConnection:
        def __init__(self, connection, fail=False):
            self.connection = connection
            self.fail = fail

        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE"):
                if self.fail:
                    raise sqlite3.OperationalError("disk I/O error")
                with sqlite3.connect(str(db_path)) as concurrent:
                    concurrent.execute(sql)
            return self.connection.execute(sql, *args)

    async def run():
        async with aiosqlite.connect(str(db_path)) as connection:
            with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
                await service(db_path)._ensure_schema(MigratingConnection(connection, fail=True))
            await service(db_path)._ensure_schema(MigratingConnection(connection))
            await service(db_path)._ensure_schema(connection)

    asyncio.run(run())


def test_existing_current_age_does_not_manufacture_a_success(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"background": "今年29岁；住在北京"}, ["普通闲聊"])

    async def generate(snapshot):
        return {"background": "今年29岁"}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", generate, explicit=True))
    with sqlite3.connect(str(db_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
        assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0


def test_display_profile_bounds_each_field_total_and_internal_metadata():
    from plugins.arteta_agent.profile_refresh import bounded_display_profile

    profile = {key: "长" * 5000 for key in ("real_name", "personality", "interests", "background", "notable_events")}
    profile["nicknames"] = ["名" * 80] * 32
    profile["_profile_manual_edit_at"] = NOW
    bounded = bounded_display_profile(profile)
    assert all(len(json.dumps(value, ensure_ascii=False)) <= 502 for value in bounded.values())
    assert len(json.dumps(bounded, ensure_ascii=False)) <= 4000
    assert "_profile_manual_edit_at" not in bounded
    assert bounded_display_profile({"_profile_cleared": True}) == {}
    assert len(profile["background"]) == 5000


@pytest.mark.parametrize("historical", ['{"real_name":"张三"}', "not-json", "[]", "{}"])
def test_sync_and_async_effective_profile_readers_use_same_validation(tmp_path, historical):
    import aiosqlite
    from dashboard.api.services.sqlite_service import SQLiteService
    from plugins.arteta_agent.profile_refresh import load_effective_profile

    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["普通闲聊"])
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("INSERT INTO profile_updates VALUES(1,'u1','g1','{}',?,'legacy',1)", (historical,))
        synchronous = SQLiteService(str(db_path))._effective_profile(connection, "g1", "u1", "{}")

    async def read():
        async with aiosqlite.connect(str(db_path)) as connection:
            return await load_effective_profile(connection, "u1", "g1", "{}")

    assert asyncio.run(read()) == synchronous
    assert synchronous == ({"real_name": "张三"} if historical.startswith('{"real_name"') else {})


def test_agent_profile_formatter_hides_clear_markers_and_bounds_large_fields():
    from plugins.arteta_agent.tools.profile import _format_profile

    profile = {"current_nickname": "球员", "personality_profile": {"_profile_cleared": True}}
    assert json.loads(_format_profile(profile))["personality_profile"] == {}
    profile["personality_profile"] = {"background": "长" * 50000}
    assert json.loads(_format_profile(profile))["personality_profile"] == {"background": "长" * 500}


def test_chatter_and_message_volume_do_not_trigger_profile_refresh(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗"}, ["哈哈", "今晚比赛真精彩", "收到", "加油", "又赢了" * 200])
    policy = ProfileRefreshPolicy(interval_seconds=86400, cooldown_seconds=600)
    assert not asyncio.run(service(db_path, policy=policy).eligible("u1", "g1"))


@pytest.mark.parametrize("message_count", [1, 2, 3, 4, 5])
def test_each_chatter_message_count_stays_ineligible(tmp_path, message_count):
    db_path = tmp_path / "profiles.db"
    messages = ["第%d次普通聊天" % index for index in range(message_count)]
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW}, messages)
    connection = sqlite3.connect(str(db_path))
    assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == message_count
    connection.close()
    assert not asyncio.run(service(db_path).eligible("u1", "g1"))


@pytest.mark.parametrize("fact", [
    "我叫张三",
    "我今年28岁",
    "我目前是上海的程序员",
    "我平时喜欢摄影",
    "我一直支持阿森纳",
])
def test_new_explicit_personal_facts_are_bounded_and_trigger_refresh(tmp_path, fact):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗"}, [fact])
    assert asyncio.run(service(db_path).eligible("u1", "g1"))


@pytest.mark.parametrize("chatter", [
    "我觉得张三是个好名字",
    "你记得我叫李四吗？",
    "今天我叫张三（开玩笑）",
    "我叫张三，但他说自己叫李四",
    "你说我喜欢曼联",
    "【引用】：我叫张三",
])
def test_quoted_hypothetical_and_third_party_facts_do_not_trigger(tmp_path, chatter):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗"}, [chatter])
    assert not asyncio.run(service(db_path).eligible("u1", "g1"))


def test_daily_refresh_uses_existing_profile_timestamp_and_keeps_stored_profile(tmp_path):
    db_path = tmp_path / "profiles.db"
    old_profile = {"personality": "谨慎", "favorite_team": "阿森纳", "last_profile_update": NOW - 86401}
    make_db(db_path, old_profile, ["普通闲聊"])
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"interests": "摄影"}

    refreshed = asyncio.run(service(db_path).refresh("u1", "g1", generate))
    assert refreshed is True
    profile = json.loads(sqlite3.connect(str(db_path)).execute(
        "SELECT profile_json FROM players WHERE user_id='u1' AND group_id='g1'"
    ).fetchone()[0])
    assert profile["personality"] == "谨慎"
    assert profile["favorite_team"] == "阿森纳"
    assert profile["interests"] == "摄影"
    assert profile["last_profile_update"] == NOW
    assert len(calls) == 1
    assert sqlite3.connect(str(db_path)).execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 1


def test_meaningful_fact_refresh_records_success_and_deduplicates_fact(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "谨慎"}, ["我叫张三"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"real_name": "张三"}

    assert asyncio.run(profile_service.refresh("u1", "g1", generate))
    assert len(calls) == 1
    connection = sqlite3.connect(str(db_path))
    stored_hashes = json.loads(connection.execute(
        "SELECT fact_hashes_json FROM profile_refresh_state"
    ).fetchone()[0])
    assert stored_hashes == meaningful_fact_hashes(["我叫张三"], {"personality": "谨慎"}, ProfileRefreshPolicy())
    connection.close()
    current[0] += 601
    assert not asyncio.run(profile_service.eligible("u1", "g1"))


def test_fact_hash_is_confirmed_only_in_the_final_merged_profile(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"interests": "x" * 3999}, ["我平时喜欢徒步"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])

    async def drop_new_value_at_merge_limit(snapshot):
        return {"interests": "徒步", "personality": "稳重"}

    assert asyncio.run(profile_service.refresh("u1", "g1", drop_new_value_at_merge_limit))
    with sqlite3.connect(str(db_path)) as connection:
        assert json.loads(connection.execute(
            "SELECT fact_hashes_json FROM profile_refresh_state"
        ).fetchone()[0]) == []
    current[0] += 601
    assert asyncio.run(profile_service.eligible("u1", "g1"))


def test_unincorporated_fact_remains_eligible_after_cooldown(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "谨慎"}, ["我平时喜欢摄影"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])

    async def omit_fact(snapshot):
        return {"interests": "听音乐"}

    assert asyncio.run(profile_service.refresh("u1", "g1", omit_fact))
    current[0] += 601
    assert asyncio.run(profile_service.eligible("u1", "g1"))


def test_fact_fingerprint_requires_exact_generated_value_confirmation():
    from plugins.arteta_agent.profile_refresh import _confirms_fact, _safe_failure_detail

    assert _confirms_fact("摄影", "摄影")
    assert not _confirms_fact("不喜欢摄影", "摄影")
    assert _confirms_fact("摄影、徒步", "摄影")
    safe_detail = _safe_failure_detail(RuntimeError("request https://api.example/v1?token=sk-secret123456789"))
    assert "sk-secret123456789" not in safe_detail
    assert "https://" not in safe_detail


def test_explicit_refresh_bypasses_daily_interval_but_respects_short_cooldown(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW}, ["普通聊天"])
    profile_service = service(db_path)
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"interests": "音乐"}

    assert asyncio.run(profile_service.refresh("u1", "g1", generate, explicit=True))
    assert not asyncio.run(profile_service.refresh("u1", "g1", generate, explicit=True))
    assert len(calls) == 1


def test_automatic_attempt_does_not_suppress_explicit_refresh(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "谨慎"}, ["我叫张三"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])

    async def omit_new_fact(snapshot):
        return {"interests": "摄影"}

    assert asyncio.run(profile_service.refresh("u1", "g1", omit_new_fact))
    current[0] += 100
    assert asyncio.run(profile_service.eligible("u1", "g1", explicit=True))

    async def explicit_update(snapshot):
        return {"personality": "沉稳"}

    assert asyncio.run(profile_service.refresh("u1", "g1", explicit_update, explicit=True))
    connection = sqlite3.connect(str(db_path))
    automatic_at, explicit_at = connection.execute(
        "SELECT last_attempt_at, last_explicit_attempt_at FROM profile_refresh_state"
    ).fetchone()
    connection.close()
    assert automatic_at == NOW
    assert explicit_at == NOW + 100


def test_provider_failure_does_not_mark_success_and_can_retry_after_cooldown(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW - 90000}, ["普通聊天"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])
    attempts = []

    async def fail(snapshot):
        attempts.append(snapshot)
        raise RuntimeError("provider timeout")

    assert not asyncio.run(profile_service.refresh("u1", "g1", fail))
    connection = sqlite3.connect(str(db_path))
    state = connection.execute(
        "SELECT last_attempt_at, last_success_at, lease_until FROM profile_refresh_state"
    ).fetchone()
    assert state == (NOW, 0, 0)
    assert not asyncio.run(profile_service.eligible("u1", "g1"))
    current[0] += 601
    assert not asyncio.run(profile_service.refresh("u1", "g1", fail))
    assert len(attempts) == 2
    assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
    assert connection.execute("SELECT profile_json FROM players").fetchone()[0] != ""
    connection.close()


def test_invalid_or_empty_model_profile_does_not_mark_success(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW - 90000}, ["普通聊天"])
    profile_service = service(db_path)

    async def generate(snapshot):
        return {"unknown": "not a supported profile field"}

    assert not asyncio.run(profile_service.refresh("u1", "g1", generate))
    connection = sqlite3.connect(str(db_path))
    assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
    connection.close()


def test_profile_prompt_context_is_bounded(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW - 90000}, ["闲聊内容" * 1000 for _ in range(50)])
    policy = ProfileRefreshPolicy(max_messages=5, max_message_chars=20, max_context_chars=70)
    snapshot_service = service(db_path, policy=policy)
    snapshots = []

    async def generate(snapshot):
        snapshots.append(snapshot)
        return {"interests": "测试"}

    assert asyncio.run(snapshot_service.refresh("u1", "g1", generate))
    assert len(snapshots[0]["rows"]) <= 5
    assert all(len(message) <= 20 for message, _ in snapshots[0]["rows"])
    assert sum(len(message) + 32 for message, _ in snapshots[0]["rows"]) + len(snapshots[0]["prompt_profile"]) <= 70
    assert len(snapshots[0]["prompt_profile"]) <= 2


def test_profile_refresh_policy_uses_common_policy_keys_and_rejects_bad_values(monkeypatch):
    from plugins.arteta_agent import behavior_policy

    assert behavior_policy.parse_policy_value(value="000000", key="render.reply_body.name_highlight") == "000000"
    assert behavior_policy.parse_policy_value(
        value="3600", key="reply.profile_refresh.interval_seconds",
    ) == 3600

    values = {
        "reply.profile_refresh.interval_seconds": {"value": 172800},
        "reply.profile_refresh.cooldown_seconds": {"value": 1200},
    }
    monkeypatch.setattr(behavior_policy, "get_group_policy", lambda group_id, key: values.get(key, {}))
    resolved = resolve_profile_refresh_policy("g1")
    assert resolved.interval_seconds == 172800
    assert resolved.cooldown_seconds == 1200
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("g1", "reply.profile_refresh.interval_seconds", 30)
    with pytest.raises(ValueError):
        behavior_policy.set_group_policy("g1", "reply.profile_refresh.cooldown_seconds", True)
    monkeypatch.setattr(
        behavior_policy, "get_group_policy",
        lambda group_id, key: {"value": "invalid"} if key.endswith("interval_seconds") else {},
    )
    assert resolve_profile_refresh_policy("g1").interval_seconds == 86400
    failed = resolve_profile_refresh_policy(
        "g1", reader=lambda group_id, key: (_ for _ in ()).throw(RuntimeError("policy unavailable")),
    )
    assert (failed.interval_seconds, failed.cooldown_seconds) == (86400, 600)
    for invalid in (True, "3600", -1, 2592001):
        resolved = resolve_profile_refresh_policy("g1", reader=lambda group_id, key: {"value": invalid})
        assert (resolved.interval_seconds, resolved.cooldown_seconds) == (86400, 600)


def test_profile_refresh_policy_updates_use_shared_persisted_policy_store(tmp_path, monkeypatch):
    from plugins.arteta_agent import behavior_policy

    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", raising=False)
    behavior_policy.set_group_policy("g1", "reply.profile_refresh.interval_seconds", 172800)
    behavior_policy.set_group_policy("g1", "reply.profile_refresh.cooldown_seconds", 1200)
    behavior_policy.set_group_policy("g1", "reply.profile_refresh.group_cooldown_seconds", 300)
    policy = resolve_profile_refresh_policy("g1")
    assert (policy.interval_seconds, policy.cooldown_seconds) == (172800, 1200)
    assert policy.group_cooldown_seconds == 300
    with sqlite3.connect(str(tmp_path / "policy.db")) as connection:
        stored = connection.execute(
            "SELECT value_json FROM behavior_policies WHERE group_id=? AND policy_key=?",
            ("g1", "reply.profile_refresh.interval_seconds"),
        ).fetchone()
    assert json.loads(stored[0]) == 172800


def test_refresh_policy_changes_require_admin(monkeypatch):
    from plugins.arteta_agent.tools import behavior_policy as policy_tools
    from plugins.arteta_agent.context import ToolContext

    calls = []
    monkeypatch.setattr(
        policy_tools.behavior_policy,
        "set_group_policy",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"key": args[1], "value": args[2]},
    )
    member = ToolContext(bot=None, event=None, user_id="u1", group_id="g1", is_admin=False, extra={})
    for key, value in (
        ("reply.profile_refresh.interval_seconds", "3600"),
        ("reply.profile_refresh.cooldown_seconds", "60"),
        ("reply.profile_refresh.group_cooldown_seconds", "60"),
    ):
        with pytest.raises(PermissionError):
            policy_tools.update_behavior_policy(member, key, value=value)
    assert not calls

    admin = ToolContext(bot=None, event=None, user_id="admin", group_id="g1", is_admin=True, extra={})
    assert "已更新" in policy_tools.update_behavior_policy(
        admin, "reply.profile_refresh.interval_seconds", value="86400",
    )
    assert len(calls) == 1


@pytest.mark.parametrize("field", ["interests", "background", "notable_events", "favorite_team"])
def test_refresh_preserves_supported_legacy_list_fields(tmp_path, field):
    db_path = tmp_path / "profiles.db"
    original = {field: ["原有细节", "保留信息"], "last_profile_update": NOW - 90000}
    make_db(db_path, original, ["普通聊天"])

    async def generate(snapshot):
        return {field: "新增信息"}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    assert stored[field] == ["原有细节", "保留信息", "新增信息"]


@pytest.mark.parametrize("generated", ["喜欢徒步", "爱好是徒步", "摄影、喜欢徒步"])
def test_affirmative_interest_wrappers_are_saved_and_deduplicated(tmp_path, generated):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "稳重"}, ["我平时喜欢徒步"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])

    async def generate(snapshot):
        return {"interests": generated}

    assert asyncio.run(profile_service.refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        hashes = json.loads(connection.execute("SELECT fact_hashes_json FROM profile_refresh_state").fetchone()[0])
        stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    assert hashes == meaningful_fact_hashes(["我平时喜欢徒步"], {}, ProfileRefreshPolicy())
    assert meaningful_fact_hashes(["我平时喜欢徒步"], stored, ProfileRefreshPolicy()) == []
    current[0] += 601
    assert not asyncio.run(profile_service.eligible("u1", "g1"))


@pytest.mark.parametrize("value", ["不喜欢徒步", "曾经喜欢徒步", "并非喜欢徒步", "喜欢徒步但已经不喜欢了", "不喜欢摄影和徒步", ["不喜欢摄影和徒步"]])
def test_affirmative_wrapper_confirmation_rejects_negation_or_unbounded_suffix(value):
    from plugins.arteta_agent.profile_refresh import _confirms_fact

    assert not _confirms_fact(value, "徒步", "interests")


def test_cleared_profile_marker_is_not_displayed_as_profile_content():
    assert parse_profile('{"_profile_cleared": true}') == {}


@pytest.mark.parametrize("failure", ["provider", "validation", "database"])
def test_explicit_refresh_failures_are_distinct_from_ineligibility(tmp_path, monkeypatch, failure):
    from plugins.arteta_agent import profile_refresh

    db_path = tmp_path / "profiles.db"
    original = {"personality": "稳重"}
    make_db(db_path, original, ["普通聊天"])

    async def generate(snapshot):
        if failure == "provider":
            raise RuntimeError("provider failed token=private-value")
        return {"unknown": "invalid response"}

    if failure == "database":
        monkeypatch.setattr(
            profile_refresh.aiosqlite, "connect",
            lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("db unavailable")),
        )
    with pytest.raises(ProfileRefreshError, match="profile refresh failed") as captured:
        asyncio.run(service(db_path).refresh("u1", "g1", generate, explicit=True))
    assert "private-value" not in str(captured.value)
    with sqlite3.connect(str(db_path)) as connection:
        assert json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0]) == original
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0


def test_explicit_tool_reports_provider_failure_separately(monkeypatch):
    from types import SimpleNamespace
    from plugins.arteta_agent.tools import profile_actions
    from plugins.arteta_agent.context import ToolContext

    async def failed_update(*args, **kwargs):
        raise ProfileRefreshError("provider")

    monkeypatch.setattr(profile_actions, "_get_arteta_chat", lambda: SimpleNamespace(update_user_profile=failed_update))
    context = ToolContext(bot=None, event=None, user_id="u1", group_id="g1", extra={})
    result = asyncio.run(profile_actions.update_user_profile_by_llm(context))
    assert "刷新失败" in result
    assert "未记录成功" in result
    assert "冷却" not in result


def test_group_refresh_budget_serializes_independent_workers_and_isolates_groups(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "稳重", "last_profile_update": NOW - 90000}, ["普通聊天"])
    with sqlite3.connect(str(db_path)) as connection:
        for user_id, group_id in [("u2", "g1"), ("u3", "g1"), ("u4", "g2")]:
            connection.execute(
                "INSERT INTO players (user_id, group_id, nickname, profile_json) VALUES (?, ?, ?, '{}')",
                (user_id, group_id, user_id),
            )
            connection.execute(
                "INSERT INTO messages (user_id, group_id, message, timestamp) VALUES (?, ?, '普通聊天', ?)",
                (user_id, group_id, NOW),
            )
    started = threading.Event()
    release = threading.Event()
    calls = []

    async def blocking_generate(snapshot):
        calls.append(snapshot["nickname"])
        started.set()
        await asyncio.get_running_loop().run_in_executor(None, release.wait, 5)
        return {"interests": "摄影"}

    async def generate(snapshot):
        calls.append(snapshot["nickname"])
        return {"interests": "徒步"}

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(lambda: asyncio.run(service(db_path).refresh("u1", "g1", blocking_generate)))
        try:
            assert started.wait(5)
            assert not asyncio.run(service(db_path, clock=lambda: NOW + 61).refresh("u2", "g1", generate, explicit=True))
            assert asyncio.run(service(db_path).refresh("u4", "g2", generate, explicit=True))
        finally:
            release.set()
        assert first.result(timeout=5)
    assert not asyncio.run(service(db_path, clock=lambda: NOW + 59).refresh("u3", "g1", generate, explicit=True))
    assert asyncio.run(service(db_path, clock=lambda: NOW + 60).refresh("u3", "g1", generate, explicit=True))
    assert calls == ["球员", "u4", "u3"]


def test_group_failed_provider_claim_is_not_refunded(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {}, ["普通聊天"])

    async def fail(snapshot):
        raise RuntimeError("provider failed")

    with pytest.raises(ProfileRefreshError):
        asyncio.run(service(db_path).refresh("u1", "g1", fail, explicit=True))
    with sqlite3.connect(str(db_path)) as connection:
        assert connection.execute("SELECT last_attempt_at, lease_until FROM profile_refresh_group_state").fetchone() == (NOW, 0)

    async def recovered(snapshot):
        return {"interests": "摄影"}

    assert asyncio.run(service(db_path, clock=lambda: NOW + 60).refresh("u1", "g1", recovered, explicit=True))


def test_profile_refresh_merges_only_known_fields_and_limits_values():
    current = {"real_name": "张三", "personality": "热情", "last_profile_update": 10}
    updated = merge_profile(
        current,
        {"interests": "摄影" * 2000, "nicknames": ["阿森纳球迷"] * 40, "last_profile_update": 1,
         "admin": True},
        NOW, 25,
    )
    assert updated["real_name"] == "张三"
    assert updated["personality"] == "热情"
    assert len(updated["interests"]) == 2000
    assert len(updated["nicknames"]) <= 32
    assert "阿森纳球迷" in updated["nicknames"]
    assert updated["last_profile_update"] == NOW
    assert updated["message_count_at_update"] == 25
    assert "admin" not in updated
    assert merge_profile({"nicknames": ["旧别名", "重复"]}, {"nicknames": ["新别名", "重复"]}, NOW, 25)["nicknames"] == ["旧别名", "重复", "新别名"]
    preserved = merge_profile({"background": "住在上海并在当地工作"}, {"background": "程序员"}, NOW, 25)
    assert "住在上海并在当地工作" in preserved["background"]
    assert "程序员" in preserved["background"]
    assert merge_profile({"real_name": "张三"}, {"real_name": "李四"}, NOW, 25)["real_name"] == "李四"
    with pytest.raises(ValueError):
        merge_profile(current, {"admin": True}, NOW, 25)


def test_fact_detection_prefers_favorite_team_and_detects_new_combined_interest():
    from plugins.arteta_agent.profile_refresh import _meaningful_fact_details

    policy = ProfileRefreshPolicy()
    team = _meaningful_fact_details(["我喜欢的球队是阿森纳"], {}, policy)
    combined = _meaningful_fact_details(["我平时喜欢摄影和徒步"], {"interests": "摄影"}, policy)

    assert team[0][1:] == ("favorite_team", "阿森纳")
    assert combined[0][1:] == ("interests", "徒步")
    assert _meaningful_fact_details(["我喜欢的球队是阿森纳"], {"favorite_team": "阿森纳"}, policy) == []


def test_richer_generated_profile_text_is_a_meaningful_update():
    from plugins.arteta_agent.profile_refresh import _has_generated_update

    assert _has_generated_update(
        {"personality": "热情稳重"},
        {"personality": "热情稳重，也愿意帮助队友"},
    )


def test_legacy_nicknames_are_sanitized_and_full_lists_reject_new_aliases():
    from plugins.arteta_agent.profile_refresh import normalize_profile_nicknames

    legacy = ["别名%d" % index for index in range(40)] + [{"unexpected": True}, None]
    normalized = normalize_profile_nicknames(legacy)
    assert len(normalized) == 32
    assert normalized == ["别名%d" % index for index in range(32)]
    assert not _has_update_for_nicknames(normalized, ["新别名"])

    updated = merge_profile(
        {"nicknames": legacy, "personality": "旧画像"},
        {"personality": "新画像"},
        NOW,
        2,
    )
    assert updated["nicknames"] == normalized


def test_alias_at_capacity_does_not_record_refresh_success(tmp_path):
    db_path = tmp_path / "profiles.db"
    profile = {"nicknames": ["别名%d" % index for index in range(32)], "last_profile_update": NOW - 90000}
    make_db(db_path, profile, ["普通聊天"])

    async def generate(snapshot):
        return {"nicknames": ["无法保存的新别名"]}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", generate))
    connection = sqlite3.connect(str(db_path))
    assert json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0]) == profile
    assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
    connection.close()


def test_richer_string_profile_is_committed_with_success_metadata(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "沉稳", "last_profile_update": NOW - 90000}, ["普通聊天"])

    async def generate(snapshot):
        return {"personality": "沉稳，也乐意帮助队友"}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate))
    connection = sqlite3.connect(str(db_path))
    assert json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])["personality"] == "沉稳，也乐意帮助队友"
    assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == NOW
    connection.close()


def test_merge_that_preserves_only_existing_profile_text_is_not_success(tmp_path):
    db_path = tmp_path / "profiles.db"
    existing_interest = "摄影" + ("x" * 3998)
    make_db(db_path, {"interests": existing_interest, "last_profile_update": NOW - 90000}, ["我平时喜欢徒步"])

    async def overflow_existing_field(snapshot):
        return {"interests": "徒步"}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", overflow_existing_field))
    connection = sqlite3.connect(str(db_path))
    profile = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    assert profile["interests"] == existing_interest
    assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
    connection.close()


def _has_update_for_nicknames(current, generated):
    from plugins.arteta_agent.profile_refresh import _has_generated_update

    return _has_generated_update({"nicknames": current}, {"nicknames": generated})


def test_profile_refresh_schema_migrates_explicit_attempt_timestamp_idempotently(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗"}, ["普通聊天"])
    connection = sqlite3.connect(str(db_path))
    connection.execute(
        "CREATE TABLE profile_refresh_state (user_id TEXT NOT NULL, group_id TEXT NOT NULL, observed_at INTEGER NOT NULL, "
        "last_attempt_at INTEGER NOT NULL DEFAULT 0, last_success_at INTEGER NOT NULL DEFAULT 0, "
        "fact_hashes_json TEXT NOT NULL DEFAULT '[]', lease_until INTEGER NOT NULL DEFAULT 0, attempt_token TEXT NOT NULL DEFAULT '', "
        "PRIMARY KEY (user_id, group_id))"
    )
    connection.commit()
    connection.close()

    profile_service = service(db_path)
    assert asyncio.run(profile_service.eligible("u1", "g1")) is False
    assert asyncio.run(profile_service.eligible("u1", "g1")) is False
    connection = sqlite3.connect(str(db_path))
    columns = {row[1] for row in connection.execute("PRAGMA table_info(profile_refresh_state)")}
    connection.close()
    assert "last_explicit_attempt_at" in columns


def test_noop_nickname_output_does_not_count_as_generated_update():
    from plugins.arteta_agent.profile_refresh import _has_generated_update

    assert not _has_generated_update({"nicknames": ["旧名"]}, {"nicknames": []})
    assert not _has_generated_update({"nicknames": ["旧名"]}, {"nicknames": ["旧名"]})
    assert _has_generated_update({"nicknames": ["旧名"]}, {"nicknames": ["新名"]})


def test_profile_content_is_displayable_without_personality_field():
    assert has_displayable_profile({"real_name": "张三"})
    assert not has_displayable_profile({"personality": "", "real_name": ""})
    legacy = parse_profile(json.dumps({"personality": "稳重", "nicknames": [None, {}]}))
    assert has_displayable_profile(legacy)
    assert legacy["nicknames"] == []


def test_large_legacy_profile_and_message_history_index(tmp_path):
    import aiosqlite

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "background": "背景信息" * 5000}, ["普通消息"])
    profile_service = service(db_path)

    async def read_snapshot():
        await profile_service.eligible("u1", "g1")
        async with aiosqlite.connect(str(db_path)) as db:
            snapshot = await profile_service._snapshot(db, "u1", "g1", NOW)
            async with db.execute("PRAGMA index_list(messages)") as cursor:
                index_names = [row[1] for row in await cursor.fetchall()]
            async with db.execute("PRAGMA index_info(idx_messages_user_group_id)") as cursor:
                index_columns = [row[2] for row in await cursor.fetchall()]
            return snapshot, index_names, index_columns

    snapshot, index_names, index_columns = asyncio.run(read_snapshot())
    assert len(snapshot["prompt_profile"]) <= 4000
    assert isinstance(json.loads(snapshot["prompt_profile"]), dict)
    assert "idx_messages_user_group_id" in index_names
    assert index_columns == ["user_id", "group_id", "id"]


def test_explicit_refresh_can_create_missing_player_but_requires_saved_messages(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path)
    connection = sqlite3.connect(str(db_path))
    connection.execute("DELETE FROM players")
    connection.execute(
        "INSERT INTO messages (user_id, group_id, message, timestamp) VALUES (?, ?, ?, ?)",
        ("u1", "g1", "我喜欢摄影", NOW),
    )
    connection.commit()
    connection.close()
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"interests": "摄影"}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate, explicit=True, nickname="显示名"))
    assert sqlite3.connect(str(db_path)).execute("SELECT nickname FROM players").fetchone()[0] == "显示名"

    no_history_path = tmp_path / "empty.db"
    make_db(no_history_path)
    connection = sqlite3.connect(str(no_history_path))
    connection.execute("DELETE FROM messages")
    connection.commit()
    connection.close()
    assert not asyncio.run(service(no_history_path).refresh("u1", "g1", generate, explicit=True))
    assert len(calls) == 1


def test_refresh_database_setup_failure_returns_false(monkeypatch, tmp_path):
    from plugins.arteta_agent import profile_refresh

    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(profile_refresh.aiosqlite, "connect", fail_connect)
    async def generate(snapshot):
        raise AssertionError("provider should not run")

    assert not asyncio.run(service(tmp_path / "missing.db").refresh("u1", "g1", generate))
    assert not asyncio.run(service(tmp_path / "missing.db").eligible("u1", "g1"))


def test_profile_tool_cannot_update_another_users_profile(monkeypatch):
    from types import SimpleNamespace
    from plugins.arteta_agent.tools import profile_actions
    from plugins.arteta_agent.context import ToolContext

    calls = []

    async def updater(*args, **kwargs):
        calls.append(args)
        return True

    monkeypatch.setattr(profile_actions, "_get_arteta_chat", lambda: SimpleNamespace(update_user_profile=updater))
    context = ToolContext(
        bot=None, event=None, user_id="u1", group_id="g1", nickname="球员",
        is_admin=False, extra={},
    )
    result = asyncio.run(profile_actions.update_user_profile_by_llm(context, user_id="u2"))
    assert result == "只能更新自己的个人档案。"
    assert calls == []
    result = asyncio.run(profile_actions.update_user_profile_by_llm(context, group_id="g2"))
    assert result == "只能更新当前群的个人档案。"
    assert calls == []
    result = asyncio.run(profile_actions.update_user_profile_by_llm(context))
    assert "已更新" in result
    assert calls == [("u1", "g1", "球员", "", 0)]


def test_admin_profile_tool_loads_target_identity(monkeypatch):
    from types import SimpleNamespace
    from plugins.arteta_agent.tools import profile_actions
    from plugins.arteta_agent.context import ToolContext

    calls = []

    async def load_identity(user_id, group_id, nickname):
        assert (user_id, group_id, nickname) == ("u2", "g1", "")
        return "目标昵称", "一线队", 150

    async def updater(*args, **kwargs):
        calls.append((args, kwargs))
        return True

    chat = SimpleNamespace(
        get_profile_refresh_identity=load_identity,
        update_user_profile=updater,
    )
    monkeypatch.setattr(profile_actions, "_get_arteta_chat", lambda: chat)
    context = ToolContext(
        bot=None, event=None, user_id="admin", group_id="g1", nickname="管理员",
        is_admin=True, extra={"level": "传奇队长", "favorability": 999},
    )

    cross_group = asyncio.run(
        profile_actions.update_user_profile_by_llm(context, user_id="u2", group_id="g2")
    )
    assert cross_group == "只能更新当前群的个人档案。"
    assert calls == []

    result = asyncio.run(profile_actions.update_user_profile_by_llm(context, user_id="u2"))

    assert "已更新" in result
    assert calls == [(("u2", "g1", "目标昵称", "一线队", 150), {"explicit": True})]


def test_profile_tool_still_requires_explicit_confirmation():
    from plugins.arteta_agent.context import ToolContext
    from plugins.arteta_agent.permissions import check_permission
    from plugins.arteta_agent.registry import get_tool
    from plugins.arteta_agent.tools import profile_actions

    profile_actions.register_tools()
    spec = get_tool("update_user_profile_by_llm")
    context = ToolContext(
        bot=None, event=None, user_id="u1", group_id="g1", nickname="球员",
        is_admin=False, extra={},
    )
    allowed, reason = check_permission(spec, context, {})

    assert not allowed
    assert "需要用户确认" in reason


def test_failed_profile_tool_refresh_reports_failure(monkeypatch):
    from types import SimpleNamespace
    from plugins.arteta_agent.tools import profile_actions
    from plugins.arteta_agent.context import ToolContext

    async def updater(*args, **kwargs):
        return False

    monkeypatch.setattr(profile_actions, "_get_arteta_chat", lambda: SimpleNamespace(update_user_profile=updater))
    context = ToolContext(
        bot=None, event=None, user_id="u1", group_id="g1", nickname="球员",
        is_admin=False, extra={},
    )

    result = asyncio.run(profile_actions.update_user_profile_by_llm(context))

    assert "未更新" in result


def test_profile_tool_reports_readable_identity_failure(monkeypatch):
    from types import SimpleNamespace
    from plugins.arteta_agent.tools import profile_actions
    from plugins.arteta_agent.context import ToolContext

    async def fail_identity(*args):
        raise RuntimeError("db error")

    monkeypatch.setattr(
        profile_actions,
        "_get_arteta_chat",
        lambda: SimpleNamespace(get_profile_refresh_identity=fail_identity),
    )
    context = ToolContext(bot=None, event=None, user_id="admin", group_id="g1", is_admin=True, extra={})

    result = asyncio.run(profile_actions.update_user_profile_by_llm(context, user_id="u2"))

    assert result == "无法读取目标用户资料，请稍后重试。"


def test_concurrent_profile_refresh_uses_lease_to_call_provider_once(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "开朗", "last_profile_update": NOW - 90000}, ["普通闲聊"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0], policy=ProfileRefreshPolicy(cooldown_seconds=60))
    provider_calls = []

    async def run_both():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def generate(snapshot):
            provider_calls.append(snapshot)
            entered.set()
            await release.wait()
            return {"interests": "音乐"}

        running = asyncio.create_task(profile_service.refresh("u1", "g1", generate))
        await entered.wait()
        current[0] += 61
        try:
            assert not await profile_service.refresh("u1", "g1", generate)
            assert not await profile_service.eligible("u1", "g1")
        finally:
            release.set()
        return [False, await running]

    results = asyncio.run(run_both())
    assert sorted(results) == [False, True]
    assert len(provider_calls) == 1


@pytest.mark.parametrize("statement", ["我平时喜欢摄影和不喜欢徒步", "我平时喜欢摄影和讨厌跑步", "我喜欢摄影和不爱游泳", "我平时喜欢摄影和不喜欢徒步和跑步"])
def test_negated_interest_items_do_not_trigger_refresh(statement):
    assert meaningful_fact_hashes([statement], {"interests": "摄影"}, ProfileRefreshPolicy()) == []


def test_historical_quick_deploy_fails_before_any_import_or_network():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-I", "deploy/deploy_quick.py"],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "image-only quick deploy is disabled" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr


def test_profile_service_provider_and_dashboard_reader_import_without_nonebot():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", "import sys; import plugins.arteta_agent.profile_refresh; import plugins.arteta_agent.profile_provider; import dashboard.api.services.sqlite_service; assert 'nonebot' not in sys.modules; assert 'plugins.arteta_chat' not in sys.modules"],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_profile_policy_contention_has_short_shared_busy_budget(tmp_path, monkeypatch):
    import time
    from plugins.arteta_agent import behavior_policy

    path = tmp_path / "policy.db"
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(path))
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "absent.json"))
    behavior_policy.set_group_policy("g1", "reply.profile_refresh.interval_seconds", 3600)
    with sqlite3.connect(str(path)) as connection:
        connection.execute("BEGIN EXCLUSIVE")
        connection.execute("UPDATE behavior_policies SET value_json='3600'")
        started = time.monotonic()
        policy = resolve_profile_refresh_policy("g1")
        assert time.monotonic() - started < 0.5
        assert policy.interval_seconds in (3600, 86400)
        connection.rollback()


@pytest.mark.parametrize("old", ["曾经20岁，刚去伦敦；今年28岁", "回忆过去20岁；今年28岁", "20岁时，第一次去北京；今年28岁", "以前20岁。住在上海；今年28岁"])
def test_historical_ages_followed_by_punctuation_are_preserved(old):
    saved = merge_profile({"background": old}, {"background": "今年29岁"}, NOW, 1)["background"]
    assert "20岁" in saved
    assert "28岁" not in saved
    assert "29岁" in saved


def test_repeated_clear_invalidates_explicit_refresh_from_clear_marker(tmp_path, monkeypatch):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"_profile_cleared": True}, ["我叫张三"])
    dashboard = SQLiteService(str(db_path))
    monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})
    dashboard.delete_user_profile("g1", "u1")
    with sqlite3.connect(str(db_path)) as connection:
        first_marker = connection.execute("SELECT profile_json FROM players").fetchone()[0]

    async def generate(snapshot):
        assert snapshot["raw_profile"] == first_marker
        dashboard.delete_user_profile("g1", "u1")
        return {"real_name": "张三"}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", generate, explicit=True))
    with sqlite3.connect(str(db_path)) as connection:
        second_marker = connection.execute("SELECT profile_json FROM players").fetchone()[0]
        assert second_marker != first_marker
        assert json.loads(second_marker)["_profile_cleared"] is True
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
        assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0


def test_group_cooldown_rejection_does_not_create_missing_player(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["我叫张三"])

    async def generate(snapshot):
        return {"real_name": "张三"}

    assert asyncio.run(service(db_path).refresh("u1", "g1", generate, explicit=True))
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("INSERT INTO messages VALUES(2,'u2','g1','我叫李四',?)", (NOW,))
    assert not asyncio.run(service(db_path).refresh("u2", "g1", generate, explicit=True))
    with sqlite3.connect(str(db_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM players WHERE user_id='u2'").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM profile_refresh_state WHERE user_id='u2'").fetchone()[0] == 0


def test_automatic_refresh_persists_initial_daily_baseline_without_precheck(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["普通闲聊"])
    current = [NOW]
    calls = []

    async def generate(snapshot):
        calls.append(snapshot)
        return {"personality": "稳重"}

    profile_service = service(db_path, clock=lambda: current[0])
    assert not asyncio.run(profile_service.refresh("u1", "g1", generate))
    assert calls == []
    with sqlite3.connect(str(db_path)) as connection:
        assert connection.execute("SELECT observed_at FROM profile_refresh_state").fetchone()[0] == NOW
    current[0] += 86400
    assert asyncio.run(profile_service.refresh("u1", "g1", generate))
    assert len(calls) == 1


@pytest.mark.parametrize("manual_change", ["", "edit", "clear"])
def test_concurrent_new_fact_gets_one_bounded_recheck_after_cooldown(tmp_path, monkeypatch, manual_change):
    from plugins.arteta_agent import profile_refresh

    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["我叫张三"])
    current = [NOW]
    profile_service = service(db_path, clock=lambda: current[0])
    calls = []

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        timer_entered = asyncio.Event()
        timer_release = asyncio.Event()

        async def bounded_sleep(delay):
            assert delay == 600
            timer_entered.set()
            await timer_release.wait()

        monkeypatch.setattr(profile_refresh.asyncio, "sleep", bounded_sleep)

        async def generate(snapshot):
            calls.append(snapshot)
            if len(calls) == 1:
                entered.set()
                await release.wait()
                return {"real_name": "张三"}
            assert current[0] >= NOW + 600
            assert any("摄影" in row[0] for row in snapshot["rows"])
            return {"interests": "摄影"}

        running = asyncio.create_task(profile_service.refresh("u1", "g1", generate))
        await entered.wait()
        with sqlite3.connect(str(db_path)) as connection:
            connection.execute("INSERT INTO messages VALUES(2,'u1','g1','我平时喜欢摄影',?)", (NOW,))
        for _ in range(4):
            assert not await profile_service.refresh("u1", "g1", generate)
        await timer_entered.wait()
        assert len(profile_refresh._PENDING_RECHECKS) == 1
        pending = next(iter(profile_refresh._PENDING_RECHECKS.values()))["task"]
        with sqlite3.connect(str(db_path)) as connection:
            for index in range(3, 35):
                connection.execute("INSERT INTO messages VALUES(?,'u1','g1','普通闲聊',?)", (index, NOW))
        release.set()
        assert await running
        assert len(calls) == 1
        if manual_change:
            from dashboard.api.services.sqlite_service import SQLiteService

            dashboard = SQLiteService(str(db_path))
            monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})
            if manual_change == "clear":
                dashboard.delete_user_profile("g1", "u1")
            else:
                with sqlite3.connect(str(db_path)) as connection:
                    baseline = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
                dashboard.update_user_profile("g1", "u1", {**baseline, "interests": "音乐"}, base_profile=baseline)
        current[0] += 600
        timer_release.set()
        await pending
        assert len(calls) == (1 if manual_change else 2)
        assert not profile_refresh._PENDING_RECHECKS

    asyncio.run(run())
    with sqlite3.connect(str(db_path)) as connection:
        saved = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
        if manual_change == "clear":
            assert saved["_profile_cleared"] is True
        else:
            assert saved["interests"] == ("音乐" if manual_change else "摄影")


def test_retained_fact_rechecks_after_longer_group_cooldown(tmp_path, monkeypatch):
    from plugins.arteta_agent import profile_refresh

    db_path = tmp_path / "profiles.db"
    make_db(db_path, messages=["我叫张三"])
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("INSERT INTO players (user_id, group_id, nickname) VALUES ('u2','g1','球员二')")
        connection.execute("INSERT INTO messages VALUES (2,'u2','g1','我平时喜欢摄影',?)", (NOW,))
    current = [NOW]
    policy = ProfileRefreshPolicy(group_cooldown_seconds=1200)
    profile_service = service(db_path, clock=lambda: current[0], policy=policy)

    async def run():
        started, release_first, timer_elapsed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        delays = []

        async def wait_for_recheck(delay):
            delays.append(delay)
            await timer_elapsed.wait()

        async def first_profile(snapshot):
            started.set()
            await release_first.wait()
            return {"real_name": "张三"}

        async def second_profile(snapshot):
            assert any("摄影" in row[0] for row in snapshot["rows"])
            return {"interests": "摄影"}

        monkeypatch.setattr(profile_refresh.asyncio, "sleep", wait_for_recheck)
        first = asyncio.create_task(profile_service.refresh("u1", "g1", first_profile))
        await started.wait()
        assert not await profile_service.refresh("u2", "g1", second_profile)
        pending = next(iter(profile_refresh._PENDING_RECHECKS.values()))["task"]
        with sqlite3.connect(str(db_path)) as connection:
            connection.executemany(
                "INSERT INTO messages VALUES(?,'u2','g1','普通闲聊',?)",
                [(index, NOW) for index in range(3, 35)],
            )
        release_first.set()
        assert await first
        current[0] += 1200
        timer_elapsed.set()
        await pending
        assert delays == [1200]

    asyncio.run(run())
    with sqlite3.connect(str(db_path)) as connection:
        profile = json.loads(connection.execute("SELECT profile_json FROM players WHERE user_id='u2'").fetchone()[0])
    assert profile["interests"] == "摄影"


def test_dashboard_edit_during_generation_rejects_stale_refresh_and_keeps_history(tmp_path, monkeypatch):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    original = {"personality": "沉稳", "last_profile_update": NOW - 90000}
    make_db(db_path, original, ["普通聊天"])
    dashboard = SQLiteService(str(db_path))
    monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})

    async def generate(snapshot):
        dashboard.update_user_profile(
            "g1", "u1", {"personality": "手动编辑"}, base_profile=original,
        )
        return {"personality": "后台过时结果"}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", generate))
    connection = sqlite3.connect(str(db_path))
    stored = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
    history = connection.execute("SELECT old_profile, new_profile FROM profile_updates").fetchall()
    assert {key: value for key, value in stored.items() if not key.startswith("_profile_")} == {"personality": "手动编辑"}
    assert stored["_profile_manual_message_rowid"] == 1
    assert isinstance(stored["_profile_manual_edit_at"], int)
    assert len(history) == 1
    assert json.loads(history[0][0]) == original
    assert json.loads(history[0][1]) == stored
    assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0
    connection.close()


def test_dashboard_clear_during_generation_rejects_stale_refresh(tmp_path, monkeypatch):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "稳重", "last_profile_update": NOW - 90000}, ["普通聊天"])
    dashboard = SQLiteService(str(db_path))
    monkeypatch.setattr(dashboard, "get_user_detail", lambda *args: {})

    async def generate(snapshot):
        dashboard.delete_user_profile("g1", "u1")
        return {"interests": "过时输出"}

    assert not asyncio.run(service(db_path).refresh("u1", "g1", generate))
    with sqlite3.connect(str(db_path)) as connection:
        assert parse_profile(connection.execute("SELECT profile_json FROM players").fetchone()[0]) == {}
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0
        assert connection.execute("SELECT last_success_at FROM profile_refresh_state").fetchone()[0] == 0


def test_group_lease_is_renewed_while_provider_call_is_active(tmp_path):
    db_path = tmp_path / "profiles.db"
    profile = {"personality": "沉稳", "last_profile_update": NOW - 90000}
    make_db(db_path, profile, ["普通聊天"])
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO players (user_id, group_id, nickname, profile_json) VALUES ('u2','g1','队友',?)",
            (json.dumps(profile),),
        )
        connection.execute("INSERT INTO messages VALUES (2,'u2','g1','普通聊天',?)", (NOW,))
    current = [NOW]
    profile_service = service(
        db_path, clock=lambda: current[0],
        policy=ProfileRefreshPolicy(group_cooldown_seconds=60, lease_seconds=3),
    )

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def first(snapshot):
            calls.append(snapshot)
            entered.set()
            await release.wait()
            return {"personality": "更沉稳"}

        async def second(snapshot):
            calls.append(snapshot)
            return {"personality": "另一档案"}

        running = asyncio.create_task(profile_service.refresh("u1", "g1", first))
        await entered.wait()
        try:
            await asyncio.sleep(1.1)
            current[0] += 2
            with sqlite3.connect(str(db_path)) as connection:
                lease = connection.execute(
                    "SELECT lease_until FROM profile_refresh_group_state WHERE group_id='g1'",
                ).fetchone()[0]
                assert lease > current[0]
                connection.execute(
                    "UPDATE profile_refresh_group_state SET last_attempt_at=? WHERE group_id='g1'",
                    (NOW - 600,),
                )
            assert not await profile_service.refresh("u2", "g1", second)
            assert len(calls) == 1
        finally:
            release.set()
        assert await running

    asyncio.run(run())


def test_profile_result_requires_current_group_lease_owner(tmp_path):
    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "沉稳", "last_profile_update": NOW - 90000}, ["普通聊天"])
    profile_service = service(db_path)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate(snapshot):
            entered.set()
            await release.wait()
            return {"personality": "结果"}

        running = asyncio.create_task(profile_service.refresh("u1", "g1", generate))
        await entered.wait()
        with sqlite3.connect(str(db_path)) as connection:
            connection.execute(
                "UPDATE profile_refresh_group_state SET attempt_token='replacement' WHERE group_id='g1'",
            )
        release.set()
        assert not await running

    asyncio.run(run())
    with sqlite3.connect(str(db_path)) as connection:
        profile = json.loads(connection.execute("SELECT profile_json FROM players").fetchone()[0])
        assert profile["personality"] == "沉稳"
        assert connection.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0


def test_dashboard_profile_detail_projects_only_supported_bounded_fields(tmp_path):
    from dashboard.api.services.sqlite_service import SQLiteService

    db_path = tmp_path / "profiles.db"
    make_db(db_path, {"personality": "沉稳", "unknown_secret": "private", "background": "x" * 10000})
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute(
            "CREATE TABLE nicknames(user_id TEXT, group_id TEXT, nickname TEXT, first_seen INTEGER, last_seen INTEGER)",
        )
    detail = SQLiteService(str(db_path)).get_user_detail("g1", "u1")

    assert set(detail["profile"]) == {"personality", "background"}
    assert len(json.dumps(detail["profile"], ensure_ascii=False)) <= 4000
    assert "unknown_secret" not in json.dumps(detail, ensure_ascii=False)

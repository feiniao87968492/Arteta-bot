import ast
import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from functools import partial
from types import SimpleNamespace
from unittest.mock import mock_open

import pytest

from plugins.arteta_agent import behavior_policy as policy, executor, planner, service, ui_preferences
from plugins.arteta_agent.policy import io, store
from plugins.arteta_agent.registry import clear_registry
from plugins.arteta_agent.tools import behavior_policy as tools
from test_policy_consolidation import context, write_json
from test_chat_historical_properties import wrapped_body


@pytest.fixture(autouse=True)
def isolated_policy_workers(monkeypatch):
    pool = io.PolicyIO(workers=2)
    monkeypatch.setattr(io, "_IO", pool)
    yield pool
    pool.executor.shutdown(wait=True)


@pytest.mark.parametrize("field,value", [
    ("mode", "hard"), ("mode", "soft"), ("ttl_turns", 3), ("source", "injected"),
    ("reason", "injected"), ("revision", "injected"), ("phrase", "other"),
    ("remaining_turns", 2), ("unknown", True),
])
def test_public_phrase_values_reject_all_metadata_before_writing(field, value):
    policy.list_group_policies("one")
    with pytest.raises(ValueError):
        policy.set_phrase_style("one", "focus", {"color": "red", field: value})
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute("SELECT COUNT(*) FROM behavior_phrase_styles").fetchone()[0] == 0
    assert policy.get_phrase_styles("two") == []


def test_canonical_phrase_metadata_is_explicit_and_requires_trusted_hard_authority():
    with pytest.raises(PermissionError):
        policy.set_phrase_style("one", "focus", {"bold": True}, mode="hard")
    clear_registry()
    tools.register_tools()
    tools.update_behavior_policy(context(admin=True), "render.phrase_style", value_json='{"phrase":"focus","bold":true}', mode="hard", ttl_turns=3)
    with pytest.raises(PermissionError):
        policy.set_phrase_style("one", "focus", {"color": "red"})
    rule = policy.set_phrase_style("one", "focus", {"color": "red"}, source="trusted-adapter", allow_hard_override=True)
    assert rule["mode"] == "hard" and rule["ttl_turns"] == 3
    assert rule["source"] == "trusted-adapter"


@pytest.mark.parametrize("addressed", [False, True])
def test_orphan_backup_after_publication_before_pending_commit_fails_closed(tmp_path, monkeypatch, addressed):
    source = tmp_path / "policy.json"
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    original = source.read_bytes()
    if addressed:
        source.with_name(source.name + ".bak").write_bytes(b"older evidence")
    preserve = store.preserve_legacy_backup

    def interrupted(*args):
        backup = preserve(*args)
        assert backup.read_bytes() == original
        source.unlink()
        raise OSError("crash after publication")

    with monkeypatch.context() as local:
        local.setattr(store, "preserve_legacy_backup", interrupted)
        with pytest.raises(OSError):
            policy.list_group_policies("one")
    with pytest.raises(OSError, match="unavailable.*reconcile"):
        policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute("SELECT backup_path,content_hash FROM behavior_policy_pending_sources").fetchall() == [("", "")]
        assert connection.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0
    assert any(backup.read_bytes() == original for backup in tmp_path.glob("policy.json.bak*"))
    source.write_bytes(original)
    assert policy.get_group_policy("one", "emoji.enabled")["value"] is False
    policy.delete_group_policy("one", "emoji.enabled")
    source.unlink()
    assert policy.list_group_policies("one") == {}


def test_backup_changed_after_publication_is_not_certified_by_migration(tmp_path, monkeypatch):
    source = tmp_path / "late-change.json"
    write_json(source, {"groups": {"one": {"policies": {"emoji.enabled": {"value": False}}}}})
    importer = policy._import_legacy_groups
    backup_path = source.with_name(source.name + ".bak")

    def corrupt_before_marker(connection, kind, groups):
        result = importer(connection, kind, groups)
        backup_path.write_bytes(b"changed after publication")
        return result

    monkeypatch.setattr(policy, "_import_legacy_groups", corrupt_before_marker)
    monkeypatch.setattr(store, "legacy_paths", lambda: [("behavior", source)])
    with pytest.raises(OSError, match="backup changed before migration marker"):
        policy.list_group_policies("one")
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute("SELECT COUNT(*) FROM behavior_policy_migrations").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM behavior_policies").fetchone()[0] == 0


@pytest.mark.parametrize("cancel", [False, True])
def test_timed_out_or_cancelled_reads_hold_capacity_until_real_completion(monkeypatch, cancel):
    monkeypatch.setattr(io, "POLICY_IO_TIMEOUT_SECONDS", 0.04)
    release = threading.Event()
    entered = []

    def blocked():
        entered.append(threading.get_ident())
        assert release.wait(2)
        return "done"

    async def run():
        tasks = [asyncio.create_task(io.read_policy(blocked)) for unused in range(2)]
        try:
            for unused in range(100):
                if len(entered) == 2:
                    break
                await asyncio.sleep(0.001)
            assert len(entered) == 2
            if cancel:
                for task in tasks:
                    task.cancel()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError if cancel else asyncio.TimeoutError) for result in outcomes)
            started = time.monotonic()
            for unused in range(20):
                with pytest.raises(io.PolicyIOCapacityError):
                    await io.read_policy(lambda: pytest.fail("saturated policy I/O queued more work"))
            assert time.monotonic() - started < 0.2
            assert await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, lambda: "unrelated worker"), timeout=0.2) == "unrelated worker"
            assert len(entered) == 2
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        for unused in range(100):
            try:
                assert await io.read_policy(lambda: "recovered") == "recovered"
                break
            except io.PolicyIOCapacityError:
                await asyncio.sleep(0.002)
        else:
            pytest.fail("capacity was not released after the actual futures completed")

    asyncio.run(run())


def test_completion_timeout_retains_answer_snapshot_and_rolls_back_late_real_write(monkeypatch):
    policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=2)
    ctx = context()
    prepared = service.prepare_agent_run([], ctx, None)
    release, entered, finished = threading.Event(), threading.Event(), threading.Event()
    transaction = policy._transaction

    class BlockBeforeCommit:
        def __enter__(self):
            self.inner = transaction()
            return self.inner.__enter__()

        def __exit__(self, *args):
            entered.set()
            assert release.wait(2)
            try:
                return self.inner.__exit__(*args)
            finally:
                finished.set()

    monkeypatch.setattr(policy, "_transaction", BlockBeforeCommit)
    monkeypatch.setattr(io, "POLICY_IO_TIMEOUT_SECONDS", 0.08)

    async def run():
        started = time.monotonic()
        try:
            assert await service.complete_agent_run("already generated", ctx, prepared) == "already generated"
            assert entered.is_set() and not finished.is_set()
            assert time.monotonic() - started < 0.5
            assert ctx.extra["policy_turn_consumption"] == "not_confirmed_timeout"
            assert ui_preferences.apply_text_preferences("already generated", "one", snapshot=ctx.extra["render_policy_snapshot"]) == "[bold]already generated[/bold]"
        finally:
            release.set()
        for unused in range(100):
            if finished.is_set():
                break
            await asyncio.sleep(0.002)
        assert finished.is_set()

    asyncio.run(run())
    assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_highlight_name_aliases_have_one_selection_in_both_write_orders(reverse):
    color = "render.reply_body.name_highlight"
    names = "render.reply_body.target_names"
    if reverse:
        tools.update_behavior_policy(context(), names, value_json='["old"]')
    tools.update_behavior_policy(context(), color, value_json='{"color":"red","target_names":["first"]}')
    tools.update_behavior_policy(context(), names, value_json='["second"]')
    tools.update_behavior_policy(context(), color, value_json='{"bold":true}')
    assert policy.get_group_policy("one", color)["value"] == {"color": "red", "bold": True, "target_names": ["second"]}
    rendered = ui_preferences.apply_text_preferences("first second old", "one")
    assert rendered == "first [red][bold]second[/bold][/red] old"
    assert ui_preferences.apply_text_preferences("second", "two") == "second"
    tools.update_behavior_policy(context(), names, value_json="[]")
    assert ui_preferences.apply_text_preferences("first second", "one") == "first second"
    tools.update_behavior_policy(context(), color, value_json='{"target_names":["third"]}')
    assert policy.get_group_policy("one", names)["value"] == ["third"]
    assert policy.delete_group_policy("one", names)
    assert ui_preferences.apply_text_preferences("third", "one") == "third"


@pytest.mark.parametrize("hard_key", ["render.reply_body.name_highlight", "render.reply_body.target_names"])
def test_highlight_alias_cannot_bypass_hard_authority_and_keeps_metadata(hard_key):
    clear_registry()
    tools.register_tools()
    color = "render.reply_body.name_highlight"
    names = "render.reply_body.target_names"
    tools.update_behavior_policy(context(admin=True), color, value_json='{"color":"red","target_names":["first"]}', ttl_turns=3)
    tools.update_behavior_policy(context(admin=True), hard_key, value_json='["first"]' if hard_key == names else '{"color":"red"}', mode="hard")
    snapshot = policy.snapshot_policy_state("one")
    args = {"key": color if hard_key == names else names, "value_json": '{"target_names":["second"]}' if hard_key == names else '["second"]'}
    with pytest.raises(PermissionError):
        tools.update_behavior_policy(context(), **args)
    result = asyncio.run(executor.execute_tool_call_result({"function": {"name": "update_behavior_policy", "arguments": json.dumps(args)}}, context()))
    assert result.status == "permission_required"
    assert policy.snapshot_policy_state("one")["expiring"] == snapshot["expiring"]
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        before = connection.execute("SELECT mode,remaining_turns FROM behavior_policies WHERE policy_key=?", (hard_key,)).fetchone()
    tools.update_behavior_policy(context(admin=True), **args)
    with sqlite3.connect(str(store.sqlite_path())) as connection:
        assert connection.execute("SELECT mode,remaining_turns FROM behavior_policies WHERE policy_key=?", (hard_key,)).fetchone() == before
    assert policy.get_group_policy("one", names)["value"] == ["second"]


def test_expired_names_do_not_resurrect_from_combined_value_and_renew_is_revision_safe():
    color = "render.reply_body.name_highlight"
    names = "render.reply_body.target_names"
    tools.update_behavior_policy(context(), color, value_json='{"color":"red","target_names":["focus"]}')
    tools.update_behavior_policy(context(), names, value_json='["focus"]', ttl_turns=1)
    old = policy.snapshot_policy_state("one")
    tools.update_behavior_policy(context(), color, value_json='{"target_names":["focus"]}', ttl_turns=3, renew=True)
    policy.consume_group_policy_turn("one", old["expiring"])
    assert policy.get_group_policy("one", names)["ttl_turns"] == 3
    for unused in range(3):
        policy.consume_group_policy_turn("one")
    assert ui_preferences.apply_text_preferences("focus", "one") == "focus"


def test_expired_name_selection_does_not_resurrect_under_permanent_combined_style():
    tools.update_behavior_policy(context(), "render.reply_body.name_highlight", value_json='{"color":"red","target_names":["focus"]}')
    tools.update_behavior_policy(context(), "render.reply_body.target_names", value_json='["focus"]', ttl_turns=1)
    policy.consume_group_policy_turn("one")
    assert policy.get_group_policy("one", "render.reply_body.name_highlight")["value"] == {"color": "red"}
    assert ui_preferences.apply_text_preferences("focus", "one") == "focus"


def test_request_mood_and_trace_preferences_use_start_snapshot_without_new_reads(monkeypatch):
    policy.set_group_policy("one", "emoji.enabled", False, ttl_turns=1)
    policy.set_group_policy("one", "render.agent_trace_title", {"bold": True}, ttl_turns=1)
    ctx = context()

    async def run_loop(*args, **kwargs):
        def forbidden():
            pytest.fail("finalizer or trace reopened policy storage")

        monkeypatch.setattr(policy, "_with_sqlite", forbidden)
        assert kwargs["emoji_enabled"]("one") is False
        from plugins.arteta_agent.tools.trace import show_agent_trace_async

        ctx.extra["agent_trace"] = {"group_id": "one", "mode": "agent_registry", "tools": []}
        assert "[bold]【Agent 调度】[/bold]" in await show_agent_trace_async(ctx)
        return "generated"

    monkeypatch.setattr(service, "run_loop_from_state", run_loop)
    monkeypatch.setattr(service, "consume_policy_turn_if_needed", lambda *args, **kwargs: None)
    assert asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused")) == "generated"


def chat_policy_preparation(namespace, process):
    preparation = next(index for index, node in enumerate(process.body)
                       if isinstance(node, ast.Try) and any(isinstance(child, ast.Name) and child.id == "initial_policy_snapshot" for child in ast.walk(node)))
    body = process.body[preparation:preparation + 2]
    result = ast.Tuple(elts=[ast.Name(id="initial_policy_snapshot", ctx=ast.Load()), ast.Name(id="runtime_context", ctx=ast.Load())], ctx=ast.Load())
    initial_context = ast.Assign(targets=[ast.Name(id="runtime_context", ctx=ast.Store())], value=ast.Constant(value="server context"))
    wrapper = wrapped_body("prepare_chat_policy", [initial_context] + body + [ast.Return(value=result)], asynchronous=True)
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), "actual_chat_policy_preparation", "exec"), namespace)
    return namespace["prepare_chat_policy"]


@pytest.mark.parametrize("prepared_snapshot", [False, True])
def test_actual_delayed_chat_uses_prepared_snapshot_or_delivers_outage_without_store_retry(monkeypatch, prepared_snapshot):
    ctx = context()
    sent = []

    def unavailable(*args):
        raise OSError("private path")

    async def no_op(*args, **kwargs):
        return None

    async def no_profile(*args, **kwargs):
        return False

    async def favor(*args, **kwargs):
        return "level", 0

    async def allowed():
        return True

    async def delivery(bot, event, answer, artifacts, send_allowed=None):
        sent.append(answer)
        return SimpleNamespace(mode="text", reason="test")

    namespace = {
        "asyncio": asyncio, "print": lambda *args, **kwargs: None, "open": mock_open(),
        "response_allowed": allowed,
        "group_id": "one", "user_id": "user", "nickname": "player", "msg_count": 1,
        "prompt": "hello", "user_message": "hello", "messages": [{"role": "user", "content": "hello"}],
        "event": None, "bot": SimpleNamespace(send=lambda *args: pytest.fail("unexpected error reply")),
        "tool_context": ctx, "ADMIN_QQ": "user", "agent_visual_trace_enabled": lambda *args: False,
        "policy_store": store,
        "USE_AGENT_REGISTRY": True, "direct_football_news_answer": "", "run_agent_loop": planner.run_agent_loop,
        "initial_policy_snapshot": None,
        "DEEPSEEK_MODEL": "unused", "DEEPSEEK_API_KEY": "", "DEEPSEEK_API_URL": "",
        "DEEPSEEK_TEMPERATURE": 0.5, "AGENT_RESPONSE_TIMEOUT": 2, "AGENT_MODEL_CALL_TIMEOUT": 1,
        "allow_no_reply": False, "strip_legacy_favor_markers": lambda answer: (answer, None),
        "evaluate_favorability": lambda *args, **kwargs: SimpleNamespace(delta=0, reason=""),
        "apply_favor_change": favor, "should_update_profile": no_profile, "get_known_aliases": no_op,
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: None),
        "format_favorability_notice": lambda *args: "", "apply_text_preferences": ui_preferences.apply_text_preferences,
        "extract_agent_image_artifacts": lambda *args: [], "send_agent_answer_message": delivery,
        "save_bot_reply_to_daily_messages": no_op, "send_pending_mood_emojis": no_op,
    }
    tree = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    if prepared_snapshot:
        policy.set_group_policy("one", "render.reply_body", {"bold": True}, ttl_turns=2)
        policy.set_group_policy("one", "emoji.enabled", False)
        policy.set_group_policy("one", "tool.search_news.disabled", True, ttl_turns=2)
        namespace.update({"read_policy": io.read_policy, "partial": partial, "snapshot_policy_state": policy.snapshot_policy_state,
                          "runtime_context": "server context", "policy_read_snapshot": policy.policy_read_snapshot,
                          "format_group_policies": policy.format_group_policies, "AGENT_TOOL_PRINCIPLES": "principles"})
        initial, prompt_context = asyncio.run(chat_policy_preparation(namespace, process)())
        assert "render.reply_body" in prompt_context and "emoji.enabled" in prompt_context
        namespace["initial_policy_snapshot"] = initial
        policy.set_group_policy("one", "render.reply_body", {"color": "red"}, ttl_turns=5, renew=True)
        policy.set_group_policy("one", "emoji.enabled", True)
        policy.delete_group_policy("one", "tool.search_news.disabled")
        ctx.extra["policy_request_snapshot"] = {"group_id": "other", "items": {}}

        async def generate(*args, **kwargs):
            assert ctx.extra["policy_request_snapshot"] is initial
            assert "search_news" in args[6] and "search_news" in args[7]
            assert kwargs["emoji_enabled"]("one") is False
            return "generated"

        monkeypatch.setattr(service, "run_loop_from_state", generate)
    monkeypatch.setattr(service, "snapshot_policy_state", unavailable)
    original_open = policy._with_sqlite
    completion_opens = []

    def completion_only():
        from plugins.arteta_agent.policy.write_guard import _WRITE_GUARD

        assert prepared_snapshot and _WRITE_GUARD.get() is not None, "request preparation or rendering reread storage"
        completion_opens.append(True)
        return original_open()

    monkeypatch.setattr(policy, "_with_sqlite", completion_only)
    delayed = next(node for node in ast.walk(process) if isinstance(node, ast.AsyncFunctionDef) and node.name == "delayed_response")
    wrapper = wrapped_body("make_reply", [delayed, ast.Return(value=ast.Name(id="delayed_response", ctx=ast.Load()))], arguments=("lvl", "fav"))
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), "actual_chat_delayed", "exec"), namespace)
    from test_historical_properties import selected_functions

    selected_functions("plugins/arteta_chat.py", ["should_skip_agent_reply"], namespace)
    asyncio.run(namespace["make_reply"]("level", 0)())
    if prepared_snapshot:
        assert sent == ["[bold]generated[/bold]"]
        assert completion_opens == [True]
        assert ctx.extra["render_policy_snapshot"]["body"] == {"bold": True}
        monkeypatch.setattr(policy, "_with_sqlite", original_open)
        assert policy.get_group_policy("one", "render.reply_body")["ttl_turns"] == 5
    else:
        assert len(sent) == 1 and "策略暂时不可用" in sent[0]
        assert ctx.extra["render_policy_snapshot"] == {"group_id": "one", "rules": [], "body": {}}


def test_actual_chat_preparation_outage_stops_before_policy_prompt_or_agent(monkeypatch):
    sent, reads = [], []

    def unavailable(group):
        reads.append(group)
        raise OSError("private path")

    async def send(event, message):
        sent.append(message)

    async def allowed():
        return True

    tree = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    namespace = {"read_policy": io.read_policy, "partial": partial, "snapshot_policy_state": unavailable, "policy_store": store,
                 "group_id": "one", "sqlite3": sqlite3, "asyncio": asyncio, "response_allowed": allowed,
                 "logger": SimpleNamespace(warning=lambda *args: None), "bot": SimpleNamespace(send=send), "event": None, "Message": str,
                 "USE_AGENT_REGISTRY": True, "format_group_policies": lambda *args: pytest.fail("outage prompt reread storage")}
    assert asyncio.run(chat_policy_preparation(namespace, process)()) is None
    assert reads == ["one"] and len(sent) == 1 and "策略暂时不可用" in sent[0]


@pytest.mark.parametrize("supplied", [None, {"group_id": "two", "items": {}, "phrase_styles": [], "expiring": {"policies": [], "phrases": []}}])
def test_request_ignores_extra_snapshot_and_rejects_cross_group_internal_snapshot(monkeypatch, supplied):
    policy.set_group_policy("one", "emoji.enabled", False)
    ctx = context()
    ctx.extra["policy_request_snapshot"] = {"group_id": "one", "items": {"emoji.enabled": {"value": True}}}
    calls = []

    async def generate(*args, **kwargs):
        calls.append(True)
        assert kwargs["emoji_enabled"]("one") is False
        return "generated"

    monkeypatch.setattr(service, "run_loop_from_state", generate)
    result = asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hello"}], ctx, "unused", "unused", policy_snapshot=supplied))
    if supplied is None:
        assert calls == [True] and result == "generated"
    else:
        assert calls == [] and "策略暂时不可用" in result
        assert ctx.extra["render_policy_snapshot"] == {"group_id": "one", "rules": [], "body": {}}

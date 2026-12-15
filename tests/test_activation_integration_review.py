import asyncio
import subprocess
import sys
import threading
from types import SimpleNamespace

import aiosqlite
import pytest

from plugins.arteta_agent import behavior_policy as policy, registry
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.participation import (
    ParticipationGate, autonomous_policy_token, commit_participating,
)
from plugins.arteta_agent.participation_lock import participation_write_lock
from plugins.arteta_agent.runtime.config import AgentRunConfig
from plugins.arteta_agent.runtime.runner import AgentRuntimeRunner
from plugins.arteta_agent.runtime.state import AgentState
from plugins.arteta_agent.result import ToolResult
from plugins.arteta_agent.tools import image, render


KEY = "reply.autonomous_activation.enabled"


def test_autonomous_off_on_invalidates_old_gate_and_ignores_request_snapshot():
    policy.set_group_policy("one", KEY, True, ttl_turns=4)
    snapshot = policy.snapshot_policy_state("one")
    gate = ParticipationGate(lambda: True, lambda: autonomous_policy_token("one"))
    assert asyncio.run(gate())
    policy.set_group_policy("one", KEY, False)
    policy.set_group_policy("one", KEY, True)
    with policy.policy_read_snapshot(snapshot):
        assert not asyncio.run(gate())
        assert asyncio.run(ParticipationGate(lambda: True, lambda: autonomous_policy_token("one"))())
    assert policy.get_group_policy("one", KEY)["ttl_turns"] == 4
    assert not asyncio.run(ParticipationGate(lambda: True, lambda: autonomous_policy_token("two"))())


def test_policy_read_error_closes_gate_permanently(caplog):
    def broken():
        raise OSError("credential must remain private")

    gate = ParticipationGate(lambda: True, broken)
    assert not asyncio.run(gate())
    gate.token_reader = lambda: "new"
    assert not asyncio.run(gate())
    assert "OSError" in caplog.text
    assert "credential" not in caplog.text


@pytest.mark.parametrize("revoke_during", ["model", "tool"])
def test_runtime_stops_before_safe_reads_and_later_models(revoke_during):
    allowed = [True]
    calls = []

    async def gate():
        return allowed[0]

    async def model(messages, state):
        calls.append("model")
        if revoke_during == "model":
            allowed[0] = False
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": "read", "function": {"name": "read", "arguments": "{}"}},
        ]}

    async def tool(call, ctx):
        calls.append("tool")
        allowed[0] = False
        return ToolResult("read", "safe_read", "ok", "result")

    state = AgentState([], ToolContext(None, None, "user", "one", tool_effects_allowed=gate))
    result = asyncio.run(AgentRuntimeRunner(model, tool_executor=tool).run(state, AgentRunConfig()))
    assert result.content == "[NO_REPLY]"
    assert result.stop_reason == "participation_blocked"
    assert calls == (["model"] if revoke_during == "model" else ["model", "tool"])


def test_executor_denies_safe_reads_and_failing_gate(monkeypatch):
    calls = []

    async def broken():
        raise OSError("private detail")

    spec = registry.ToolSpec("read", "read", {"type": "object"},
                             lambda ctx: calls.append(True), permission="safe_read")
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {"read": spec})
    ctx = ToolContext(None, None, group_id="one", user_id="user", tool_effects_allowed=broken)
    result = asyncio.run(execute_tool_call_result({"function": {"name": "read", "arguments": "{}"}}, ctx))
    assert result.status == "disabled"
    assert result.error_code == "participation_blocked"
    assert calls == []


@pytest.mark.parametrize("kind", ["image", "render"])
def test_artifact_tools_do_not_persist_after_await_revocation(kind, monkeypatch):
    allowed = [True]
    writes = []
    work = []

    async def gate():
        return allowed[0]

    async def generate(*args, **kwargs):
        work.append(kind)
        allowed[0] = False
        return b"image"

    ctx = ToolContext(None, None, "user", "one", tool_effects_allowed=gate)
    if kind == "image":
        monkeypatch.setattr(image, "_request_generated_image", generate)
        monkeypatch.setattr(image, "_write_image", lambda *args: writes.append(args))
        result = asyncio.run(image.generate_image(ctx, "prompt"))
    else:
        monkeypatch.setattr(render, "_get_arteta_render", lambda: SimpleNamespace(html_to_image=generate))
        monkeypatch.setattr(render, "_write_artifact", lambda *args: writes.append(args))
        result = asyncio.run(render.render_markdown_to_image(ctx, "markdown"))
    assert work == [kind]
    assert writes == []
    assert result == "[NO_REPLY]"


def test_commit_worker_rechecks_after_queued_revocation(tmp_path):
    async def exercise():
        path = tmp_path / "commit.db"
        async with aiosqlite.connect(str(path)) as db:
            await db.execute("CREATE TABLE changes (value TEXT)")
            await db.commit()
            await db.execute("INSERT INTO changes VALUES ('uncommitted')")
            entered = threading.Event()
            release = threading.Event()

            def hold_worker():
                entered.set()
                release.wait(2)

            blocker = asyncio.create_task(db._execute(hold_worker))
            while not entered.is_set():
                await asyncio.sleep(0)
            allowed = [True]
            gate = ParticipationGate(lambda: allowed[0])
            commit_task = asyncio.create_task(commit_participating(db, gate))
            await asyncio.sleep(0)
            with participation_write_lock():
                allowed[0] = False
            release.set()
            await blocker
            assert not await commit_task
            async with db.execute("SELECT COUNT(*) FROM changes") as cursor:
                assert (await cursor.fetchone())[0] == 0

    asyncio.run(exercise())


def test_allowed_atomic_commit_persists(tmp_path):
    async def exercise():
        async with aiosqlite.connect(str(tmp_path / "allowed.db")) as db:
            await db.execute("CREATE TABLE changes (value TEXT)")
            await db.execute("INSERT INTO changes VALUES ('allowed')")
            assert await commit_participating(db, ParticipationGate(lambda: True))
            async with db.execute("SELECT value FROM changes") as cursor:
                assert (await cursor.fetchone())[0] == "allowed"

    asyncio.run(exercise())


def test_policy_write_guard_rechecks_inside_commit_lock():
    from plugins.arteta_agent.policy.write_guard import PolicyWriteCancelled, WriteGuard
    from plugins.arteta_agent.tools.behavior_policy import _guarded_update

    gate = ParticipationGate(lambda: False)
    ctx = ToolContext(None, None, "user", "one", tool_effects_allowed=gate)
    guard = WriteGuard()
    with pytest.raises(PolicyWriteCancelled):
        _guarded_update(ctx, {"key": "emoji.enabled", "value_json": "false"}, guard)
    assert guard.cancelled.is_set()
    assert policy.get_group_policy("one", "emoji.enabled") == {}


@pytest.mark.parametrize("payload", ['{"enabled":"false"}', '[]', '{"enabled":null}', '{broken'])
def test_invalid_power_state_fails_closed(tmp_path, monkeypatch, payload):
    from plugins import arteta_power

    path = tmp_path / "power.json"
    path.write_text(payload, encoding="utf-8")
    monkeypatch.setenv("ARTETA_POWER_FILE", str(path))
    monkeypatch.setattr(arteta_power, "_cache", None)
    assert not arteta_power.is_bot_enabled()


def test_participation_lock_serializes_other_processes():
    script = (
        "from plugins.arteta_agent.participation_lock import participation_write_lock\n"
        "try:\n"
        "    with participation_write_lock():\n"
        "        print('acquired')\n"
        "except OSError:\n"
        "    print('blocked')\n"
    )
    with participation_write_lock():
        blocked = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=10)
    acquired = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=10)
    assert blocked.returncode == acquired.returncode == 0
    assert blocked.stdout.strip() == "blocked"
    assert acquired.stdout.strip() == "acquired"

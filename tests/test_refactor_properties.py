import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import given, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.pending import PendingActionStore
from plugins.arteta_agent.registry import ToolArgumentError, ToolSpec, parse_and_validate_arguments
from plugins.arteta_agent.response.favorability import evaluate_favorability
from plugins.arteta_agent.runtime.config import AgentRunConfig
from plugins.arteta_agent.runtime.loop_guard import tool_call_signature
from plugins.arteta_agent.runtime.runner import AgentRuntimeRunner
from plugins.arteta_agent.runtime.state import AgentState
from plugins.arteta_agent.result import ToolResult
from test_arteta_memory import FakeMemoryCollection, load_arteta_memory_module


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda children: st.lists(children, max_size=5) | st.dictionaries(st.text(), children, max_size=5),
    max_leaves=15,
)


@given(
    user=st.text(min_size=1, max_size=4000),
    answer=st.text(min_size=1, max_size=4000),
    nickname=st.text(max_size=2000),
    aliases=st.lists(st.text(max_size=1500), max_size=4),
)
def test_memory_budget_preserves_both_speakers(user, answer, nickname, aliases):
    module = load_arteta_memory_module()
    document = module.build_bounded_memory_document("user", nickname, aliases, user, answer)
    assert len(document) <= module.MAX_DOC_LENGTH
    assert "User: " + user[0] in document
    assert "Assistant: " + answer[0] in document
    if len(module.build_memory_document("user", nickname, aliases, user, answer)) <= module.MAX_DOC_LENGTH:
        assert document == module.build_memory_document("user", nickname, aliases, user, answer)


@given(count=st.integers(min_value=2, max_value=50), group=st.text(), user=st.text())
def test_memory_ids_do_not_collide_at_identical_timestamps(count, group, user):
    module = load_arteta_memory_module()
    module.time = SimpleNamespace(time=lambda: 1234.5)
    store = module.MemoryStore()
    store._ready = True
    store.collection = FakeMemoryCollection()
    for _ in range(count):
        store.add_memory(group, user, "hello", "reply")
    assert len({row["id"] for row in store.collection.rows}) == count
    assert all(row["metadata"]["timestamp"] == 1234.5 for row in store.collection.rows)


@given(groups=st.lists(st.text(min_size=1), min_size=2, max_size=8, unique=True))
def test_memory_read_and_clear_remain_group_scoped(groups):
    module = load_arteta_memory_module()
    store = module.MemoryStore()
    store._ready = True
    store.collection = FakeMemoryCollection()
    for group in groups:
        store.add_memory(group, "user", group, "reply")
    expected = store.collection.rows[0]["document"]
    assert expected in store.query_memories(groups[0], "anything")[0]
    assert len(store.query_memories(groups[0], "anything")) == 1
    assert store.clear_group_memories(groups[0]) == 1
    assert store.query_memories(groups[0], "anything") == []
    assert len(store.collection.rows) == len(groups) - 1


@given(arguments=st.dictionaries(st.text(), json_values, max_size=8))
def test_tool_signature_is_independent_of_object_key_order(arguments):
    def call(value):
        return {"function": {"name": "read", "arguments": json.dumps(value, ensure_ascii=False)}}

    reversed_arguments = dict(reversed(list(arguments.items())))
    assert tool_call_signature(call(arguments)) == tool_call_signature(call(reversed_arguments))


@given(message=st.text(), answer=st.text())
def test_administrator_favorability_never_changes(message, answer):
    assert evaluate_favorability(message, answer, is_admin=True).delta == 0


@given(value=st.booleans())
def test_tool_integer_schema_rejects_booleans(value):
    spec = ToolSpec(
        name="read",
        description="read",
        parameters={"type": "object", "properties": {"index": {"type": "integer"}}},
        handler=lambda **kwargs: "",
    )
    with pytest.raises(ToolArgumentError):
        parse_and_validate_arguments(spec, json.dumps({"index": value}))


@given(limit=st.integers(1, 12), count=st.integers(1, 20), parallelism=st.integers(1, 10))
def test_parallel_runtime_never_exceeds_tool_budget(limit, count, parallelism):
    executed = []

    async def execute(call, ctx):
        executed.append(call["id"])
        return ToolResult(name="read", permission="safe_read", status="ok", content="ok")

    async def model(messages, state):
        return {"role": "assistant", "content": "done"}

    calls = [
        {"id": str(index), "function": {"name": "read", "arguments": json.dumps({"index": index})}}
        for index in range(count)
    ]
    runner = AgentRuntimeRunner(model, tool_executor=execute)
    runner._is_parallel_safe_read_call = lambda call: True
    runner._concurrency_group = lambda call: ""
    state = AgentState(messages=[], ctx=ToolContext(bot=None, event=None, user_id="u", group_id="g"))
    config = AgentRunConfig(
        max_tool_calls=limit, max_parallel_tools=parallelism,
        max_same_tool_call_repeats=0, stop_after_initial_tools=True,
    )
    asyncio.run(runner.run(state, config, calls))
    assert len(executed) == min(limit, count)
    assert state.tool_call_count == len(executed)


@given(parallelism=st.integers(1, 10), dependency=st.text(min_size=1))
def test_missing_dependencies_cannot_execute(parallelism, dependency):
    executed = []

    async def execute(call, ctx):
        executed.append(call)
        return ToolResult(name="read", permission="safe_read", status="ok", content="ok")

    async def model(messages, state):
        return {"role": "assistant", "content": "done"}

    runner = AgentRuntimeRunner(model, tool_executor=execute)
    state = AgentState(messages=[], ctx=ToolContext(bot=None, event=None, user_id="u", group_id="g"))
    config = AgentRunConfig(max_parallel_tools=parallelism, tool_call_dependencies={"target": [dependency]})
    call = {"id": "target", "function": {"name": "read", "arguments": "{}"}}
    result = asyncio.run(runner.run(state, config, [call]))
    assert executed == []
    assert result.stop_reason == "loop_guard"


class PendingActionsMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        from plugins.arteta_agent import pending

        self.directory = tempfile.TemporaryDirectory(prefix="arteta-pending-property-")
        self.store = PendingActionStore(str(Path(self.directory.name) / "pending.db"))
        self.now = 1000
        self.clock = patch.object(pending, "time", SimpleNamespace(time=lambda: self.now))
        self.clock.start()
        self.actions = []
        self.consumed = set()

    @rule(user=st.integers(0, 2), group=st.integers(0, 2), ttl=st.integers(0, 10), value=json_values)
    def create(self, user, group, ttl, value):
        arguments = {"value": value}
        action_id = self.store.create_action(str(user), str(group), "write", arguments, ttl)
        self.actions.append((action_id, str(user), str(group), self.now + ttl, arguments))

    @rule(seconds=st.integers(0, 10))
    def advance(self, seconds):
        self.now += seconds

    @rule(index=st.integers(0, 100), user=st.integers(0, 2), group=st.integers(0, 2), correct_tool=st.booleans())
    def consume(self, index, user, group, correct_tool):
        if not self.actions:
            return
        action_id, owner, scope, expiry, arguments = self.actions[index % len(self.actions)]
        allowed = (
            action_id not in self.consumed and self.now <= expiry
            and str(user) == owner and str(group) == scope and correct_tool
        )
        result = self.store.consume_matching_action(
            action_id, str(user), str(group), "write" if correct_tool else "other",
        )
        assert (result is not None) == allowed
        if allowed:
            assert result["arguments"] == arguments
            self.consumed.add(action_id)

    @invariant()
    def consumed_actions_stay_consumed(self):
        for action_id in self.consumed:
            assert self.store.get_action(action_id) is None

    def teardown(self):
        self.clock.stop()
        self.directory.cleanup()


TestPendingActions = PendingActionsMachine.TestCase


@given(
    groups=st.lists(st.text(min_size=1), min_size=2, max_size=2, unique=True),
    admin=st.booleans(), confirmed=st.booleans(), cross_group=st.booleans(),
)
def test_executor_enforces_group_scope_for_normal_and_confirmed_calls(groups, admin, confirmed, cross_group):
    from plugins.arteta_agent import registry

    executed = []

    def handler(ctx, group_id):
        executed.append(group_id)
        return "group data"

    spec = ToolSpec(
        "scoped_read", "scoped read",
        {"type": "object", "properties": {"group_id": {"type": "string"}}},
        handler, permission="safe_read",
    )
    target = groups[1] if cross_group else groups[0]
    arguments = {"group_id": target}
    with tempfile.TemporaryDirectory(prefix="arteta-scope-property-") as directory:
        db_path = str(Path(directory) / "actions.db")
        ctx = ToolContext(
            bot=None, event=None, user_id="user", group_id=groups[0],
            is_admin=admin, extra={"pending_action_db_path": db_path},
        )
        if confirmed:
            ctx.extra["confirmed_action_id"] = PendingActionStore(db_path).create_action(
                "user", groups[0], spec.name, arguments,
            )
        with patch.object(registry, "_TOOL_REGISTRY", {spec.name: spec}):
            result = asyncio.run(execute_tool_call_result({
                "id": "scope", "function": {"name": spec.name, "arguments": json.dumps(arguments)},
            }, ctx))
        allowed = admin or not cross_group
        assert executed == ([target] if allowed else [])
        assert (result.status == "ok") == allowed
        if not allowed:
            assert result.error_code == "group_scope_denied"

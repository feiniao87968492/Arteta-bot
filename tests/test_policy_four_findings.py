import asyncio
import json
import sqlite3

import pytest

from plugins import arteta_tools
from plugins.arteta_agent import behavior_policy as policy, executor, service
from plugins.arteta_agent.policy import store
from plugins.arteta_agent.tools import behavior_policy as tools
from test_policy_consolidation import context


@pytest.mark.parametrize("ttl", [1, 2])
@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("hard", [False, True])
def test_clear_names_preserves_highlight_revision_and_original_turn_consumption(ttl, embedded, hard):
    policy.set_group_policy("one", "render.reply_body.name_highlight", {"color": "red", "target_names": ["player"]},
                            ttl_turns=ttl, mode="hard" if hard else "soft", allow_hard_override=hard)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        if embedded:
            conn.execute("UPDATE behavior_policies SET value_json=? WHERE group_id='one' AND policy_key='render.reply_body.name_highlight'",
                         (json.dumps({"color": "red", "target_names": ["player"]}),))
        before = conn.execute("SELECT * FROM behavior_policies WHERE policy_key='render.reply_body.name_highlight'").fetchone()
    snapshot = policy.snapshot_policy_state("one")["expiring"]
    assert policy.delete_group_policy("one", "render.reply_body.target_names", allow_hard_override=hard)
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        after = conn.execute("SELECT * FROM behavior_policies WHERE policy_key='render.reply_body.name_highlight'").fetchone()
    assert after[-1] == before[-1]
    if not embedded:
        assert before == after
    else:
        assert json.loads(after[2]) == {"color": "red"}
        assert before[:2] == after[:2] and before[3:] == after[3:]
    policy.consume_group_policy_turn("one", snapshot=snapshot)
    highlight = policy.get_group_policy("one", "render.reply_body.name_highlight")
    assert highlight.get("ttl_turns", 0) == ttl - 1
    policy.set_group_policy("one", "render.reply_body.target_names", ["new player"], allow_hard_override=hard)
    assert bool(policy.get_group_policy("one", "render.reply_body.name_highlight")) == (ttl > 1)


@pytest.mark.parametrize("group,expected", [("one", 1.7), ("two", 0.9)])
def test_ordinary_legacy_http_payload_uses_bounded_trusted_snapshot_temperature_for_every_round(monkeypatch, group, expected):
    policy.set_group_policy("one", "reply.temperature", 1.7, ttl_turns=2)
    snapshot = policy.snapshot_policy_state(group)
    policy.set_group_policy("one", "reply.temperature", 0.2, ttl_turns=7, renew=True)
    ctx = context(group)
    turn = service.PolicyTurnCompletion(group, "user", snapshot=snapshot, deferred=True)
    payloads = []

    class Response:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "" if len(payloads) == 1 else "legacy answer"}}]}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            payloads.append(kwargs["json"])
            return Response()

    monkeypatch.setattr(arteta_tools.httpx, "AsyncClient", Client)
    monkeypatch.setattr(arteta_tools, "DEEPSEEK_TEMPERATURE", 0.9)
    monkeypatch.setattr(policy, "_with_sqlite", lambda: pytest.fail("ordinary legacy temperature reread policy storage"))
    answer = asyncio.run(arteta_tools.run_tool_loop([{"role": "user", "content": "hello"}], ctx=ctx, policy_snapshot=snapshot, policy_turn=turn))
    assert answer == "legacy answer"
    assert [payload["temperature"] for payload in payloads] == [expected, expected]


@pytest.mark.parametrize("field,value", [("mode", "soft"), ("mode", "hard"), ("source", "agent"), ("reason", "reason"), ("ttl_turns", 2), ("unknown", True)])
def test_unknown_phrase_fields_are_already_rejected_through_real_public_boundaries(field, value):
    payload = {"phrase": "focus", "bold": True, field: value}
    args = {"key": "render.phrase_style", "value_json": json.dumps(payload)}
    tools.register_tools()
    with pytest.raises(ValueError, match="unsupported render style field"):
        tools.update_behavior_policy(context(), **args)
    with pytest.raises(ValueError, match="unsupported render style field"):
        policy.set_group_policy("one", "render.phrase_style", payload)
    result = asyncio.run(executor.execute_tool_call_result({"function": {
        "name": "update_behavior_policy", "arguments": json.dumps(args),
    }}, context()))
    assert result.status == "error" and result.error_code == "ValueError"
    assert policy.get_phrase_styles("one") == []
    with sqlite3.connect(str(store.sqlite_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_phrase_styles").fetchone()[0] == 0


def test_allowed_phrase_fields_and_explicit_admin_metadata_remain_supported():
    result = tools.update_behavior_policy(context(), "render.phrase_style",
                                          value_json=json.dumps({"phrase": "focus", "color": "red", "bold": True, "font_scale": 2}), ttl_turns=2)
    assert "已更新" in result
    policy.set_phrase_style("one", "focus", {"color": "blue"}, mode="hard", source="trusted admin",
                            allow_hard_override=True, ttl_turns=3)
    rule = policy.get_phrase_styles("one")[0]
    assert rule["mode"] == "hard" and rule["source"] == "trusted admin" and rule["color"] == "blue"

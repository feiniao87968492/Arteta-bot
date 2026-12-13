import asyncio
import json
from types import SimpleNamespace

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.developer_tools import DEVELOPER_MODE_ENV, DEVELOPER_TOOLS
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.pending import store_from_context
from plugins.arteta_agent.registry import build_openai_tools, clear_registry, get_tool
from plugins.arteta_agent.tools import admin


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch):
    monkeypatch.delenv(DEVELOPER_MODE_ENV, raising=False)
    clear_registry()
    admin.register_tools()
    yield
    clear_registry()


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(
        bot=object(), event=SimpleNamespace(user_id="admin", group_id="g1"), user_id="admin", group_id="g1", is_admin=True,
        extra={
            "audit_db_path": str(tmp_path / "audit.db"),
            "pending_action_db_path": str(tmp_path / "pending.db"),
            "env_file": str(tmp_path / ".env"),
            "logs_dir": str(tmp_path),
        },
    )


def call(name, args=None):
    return {"id": "test-call", "type": "function", "function": {"name": name, "arguments": json.dumps(args or {})}}


def schema_names(ctx=None):
    return {item["function"]["name"] for item in build_openai_tools(tool_context=ctx)}


@pytest.mark.parametrize("mode", [None, "false", "1", "yes", "garbage", ""])
def test_default_and_invalid_modes_hide_and_deny(mode, ctx, monkeypatch):
    if mode is not None:
        monkeypatch.setenv(DEVELOPER_MODE_ENV, mode)
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    assert {"mute_member", "delete_message", "update_favor"} <= schema_names(ctx)
    for name in DEVELOPER_TOOLS:
        result = asyncio.run(execute_tool_call_result(call(name), ctx))
        assert result.error_code == "developer_tools_denied"
        assert not result.pending_action_id
        with pytest.raises(PermissionError):
            getattr(admin, name)(ctx)
    assert store_from_context(ctx).list_actions() == []


@pytest.mark.parametrize("boundary", ["nonadmin", "no_bot", "no_event", "dashboard", "public", "actor", "group", "missing_actor", "missing_group", "wrong_kind"])
def test_dev_mode_alone_never_grants_access(boundary, ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    if boundary == "nonadmin":
        ctx.is_admin = False
    elif boundary == "no_bot":
        ctx.bot = None
    elif boundary == "no_event":
        ctx.event = None
    elif boundary in {"actor", "missing_actor"}:
        ctx.event.user_id = "someone-else" if boundary == "actor" else ""
    elif boundary in {"group", "missing_group"}:
        ctx.event.group_id = "other-group" if boundary == "group" else ""
    elif boundary == "wrong_kind":
        ctx.is_group = False
    else:
        ctx.extra["dashboard_simulation" if boundary == "dashboard" else "public_information_only"] = True
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    for name in DEVELOPER_TOOLS:
        result = asyncio.run(execute_tool_call_result(call(name), ctx))
        assert result.status in {"disabled", "error"}
        assert not result.pending_action_id
        with pytest.raises(PermissionError):
            getattr(admin, name)(ctx)


def test_contextless_schemas_fail_closed_even_in_dev_mode(monkeypatch, ctx):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    assert not DEVELOPER_TOOLS & schema_names()
    assert DEVELOPER_TOOLS <= schema_names(ctx)


def test_private_admin_requires_matching_actor_and_private_scope(monkeypatch, ctx):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    ctx.is_group = False
    ctx.group_id = "private"
    ctx.event = SimpleNamespace(user_id="admin")
    assert DEVELOPER_TOOLS <= schema_names(ctx)
    ctx.group_id = "g1"
    assert not DEVELOPER_TOOLS & schema_names(ctx)


@pytest.mark.parametrize("name", sorted(DEVELOPER_TOOLS))
@pytest.mark.parametrize("changed_field", ["event_actor", "event_group", "ctx_actor", "ctx_group"])
def test_confirmation_rejects_changed_identity(name, changed_field, ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    calls = []
    get_tool(name).handler = lambda **kwargs: calls.append(kwargs) or "done"
    pending = asyncio.run(execute_tool_call_result(call(name), ctx))
    ctx.extra["confirmed_action_id"] = pending.pending_action_id
    target = ctx.event if changed_field.startswith("event_") else ctx
    setattr(target, "user_id" if changed_field.endswith("actor") else "group_id", "changed")
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    assert asyncio.run(execute_tool_call_result(call(name), ctx)).error_code == "developer_tools_denied"
    with pytest.raises(PermissionError):
        getattr(admin, name)(ctx)
    assert not calls
    assert store_from_context(ctx).get_action(pending.pending_action_id)


@pytest.mark.parametrize("name", sorted(DEVELOPER_TOOLS))
def test_admin_still_confirms_and_toggle_rechecks_before_consumption(name, ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    calls = []
    get_tool(name).handler = lambda **kwargs: calls.append(kwargs) or "done"
    pending = asyncio.run(execute_tool_call_result(call(name), ctx))
    assert pending.status == "permission_required"
    assert pending.pending_action_id
    assert not calls
    ctx.extra["confirmed_action_id"] = pending.pending_action_id
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    denied = asyncio.run(execute_tool_call_result(call(name), ctx))
    assert denied.error_code == "developer_tools_denied"
    assert store_from_context(ctx).get_action(pending.pending_action_id)
    assert not calls
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    ctx.is_admin = False
    assert asyncio.run(execute_tool_call_result(call(name), ctx)).error_code == "developer_tools_denied"
    ctx.is_admin = True
    ctx.extra["dashboard_simulation"] = True
    assert asyncio.run(execute_tool_call_result(call(name), ctx)).error_code == "developer_tools_denied"
    ctx.extra.pop("dashboard_simulation")
    allowed = asyncio.run(execute_tool_call_result(call(name), ctx))
    assert allowed.status == "ok"
    assert len(calls) == 1
    assert store_from_context(ctx).get_action(pending.pending_action_id) is None
    assert asyncio.run(execute_tool_call_result(call(name), ctx)).status == "permission_required"


@pytest.mark.parametrize("mode,is_admin", [(False, True), (True, False), (True, True)])
def test_real_service_provider_schema_boundary(mode, is_admin, ctx, monkeypatch):
    from plugins.arteta_agent import planner
    from plugins.arteta_agent.providers import chat_completion

    monkeypatch.setenv(DEVELOPER_MODE_ENV, str(mode).lower())
    ctx.is_admin = is_admin
    seen = []

    class FakeProvider:
        def __init__(self, **kwargs):
            pass

        async def chat(self, **kwargs):
            seen.append({item["function"]["name"] for item in kwargs["tools"]})
            return {"content": "done", "tool_calls": []}

    monkeypatch.setattr(chat_completion, "OpenAICompatibleProvider", FakeProvider)
    monkeypatch.setattr(chat_completion, "get_shared_async_client", lambda: object())
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "管理员检查配置"}], ctx, "test", "unused", max_rounds=1,
    ))
    assert "done" in answer
    assert seen
    assert (DEVELOPER_TOOLS <= seen[0]) == (mode and is_admin)
    if not (mode and is_admin):
        assert not DEVELOPER_TOOLS & seen[0]


def test_model_hallucination_cannot_create_operational_pending_action(ctx, monkeypatch):
    from plugins.arteta_agent import planner

    calls = []

    async def fake_model(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            assert DEVELOPER_TOOLS <= kwargs["disabled_tools"]
            return {"content": "", "tool_calls": [call("read_logs")]}
        return {"content": "denied", "tool_calls": []}

    monkeypatch.setattr(planner, "call_llm_with_tools", fake_model)
    asyncio.run(planner.run_agent_loop([{"role": "user", "content": "你好"}], ctx, "test", "unused"))
    assert store_from_context(ctx).list_actions() == []


def test_service_confirmation_rechecks_current_mode_without_model(ctx, monkeypatch):
    from plugins.arteta_agent import planner

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    pending = asyncio.run(execute_tool_call_result(call("check_config"), ctx))
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")

    async def unexpected_model(*args, **kwargs):
        raise AssertionError("Explicit confirmation must not call a model")

    monkeypatch.setattr(planner, "call_llm_with_tools", unexpected_model)
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "确认执行 " + pending.pending_action_id}], ctx, "test", "unused",
    ))
    assert "PermissionDenied" in answer
    assert store_from_context(ctx).get_action(pending.pending_action_id)


@pytest.mark.parametrize("suffix", ["plain", 'escaped"value', "line\nbreak", "path\\part"])
def test_historical_json_log_value_is_redacted(suffix):
    from plugins.arteta_agent.developer_tools import redact_operational_text

    historical = "fixture-history-" + suffix
    result = redact_operational_text(json.dumps({"api_key": historical}))
    assert historical not in result
    assert "fixture-history-" not in result
    assert suffix not in result
    assert "<masked>" in result
    assert result == '{"api_key": <masked>}'


def test_config_is_readonly_and_masked(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    path = tmp_path / ".env"
    original = "IMAGE_API_KEY=very-private-secret\nARTETA_MAGPIE_URL=http://localhost/v1\n"
    path.write_text(original, encoding="utf-8")
    result = admin.check_config(ctx)
    assert "very-private-secret" not in result
    assert "****" in result
    assert "http://localhost/v1" in result
    assert path.read_text(encoding="utf-8") == original
    assert get_tool("update_config") is None
    assert not hasattr(admin, "update_config")
    assert asyncio.run(execute_tool_call_result(call("update_config", {"key": DEVELOPER_MODE_ENV, "value": "true"}), ctx)).status == "error"


def test_runtime_hides_schemas_when_mode_turns_off_between_rounds(ctx, monkeypatch):
    from plugins.arteta_agent import planner
    from plugins.arteta_agent.providers import chat_completion
    from plugins.arteta_agent.registry import ToolSpec, register_tool

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    register_tool(ToolSpec("ping", "ping", {"type": "object", "properties": {}}, lambda ctx: "pong", category="admin"))
    seen = []

    class FakeProvider:
        def __init__(self, **kwargs):
            pass

        async def chat(self, **kwargs):
            seen.append({item["function"]["name"] for item in kwargs["tools"]})
            if len(seen) == 1:
                monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")
                return {"content": "", "tool_calls": [call("ping")]}
            return {"content": "done", "tool_calls": []}

    monkeypatch.setattr(chat_completion, "OpenAICompatibleProvider", FakeProvider)
    monkeypatch.setattr(chat_completion, "get_shared_async_client", lambda: object())
    asyncio.run(planner.run_agent_loop([{"role": "user", "content": "管理员检查配置"}], ctx, "test", "unused"))
    assert len(seen) == 2
    assert DEVELOPER_TOOLS <= seen[0]
    assert not DEVELOPER_TOOLS & seen[1]


def test_confirmed_handler_failure_is_sanitized(ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")

    def fail(**kwargs):
        raise RuntimeError("sensitive internal failure detail")

    get_tool("run_verify_suite").handler = fail
    pending = asyncio.run(execute_tool_call_result(call("run_verify_suite"), ctx))
    ctx.extra["confirmed_action_id"] = pending.pending_action_id
    result = asyncio.run(execute_tool_call_result(call("run_verify_suite"), ctx))
    assert result.status == "error"
    assert result.error_code == "RuntimeError"
    assert "sensitive internal" not in result.content


def test_log_output_redacts_historical_secrets_and_limits_paths(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setenv("EXAMPLE_API_KEY", "runtime-value-123")
    (tmp_path / "arteta_bot.log").write_text(
        'old\nIMAGE_API_KEY=file-value-456\n{"api_key": "historical-value-789"}\n'
        "Authorization: Bearer bearer-value-000\nnormal runtime-value-123\nlast\n",
        encoding="utf-8",
    )
    result = admin.read_logs(ctx, limit=5)
    for secret in ("file-value-456", "historical-value-789", "bearer-value-000", "runtime-value-123", "old"):
        assert secret not in result
    assert "<masked>" in result
    assert "last" in result
    (tmp_path / "private.env").write_text("private", encoding="utf-8")
    for path in ("private.env", "../private.env", str(tmp_path / "private.env")):
        with pytest.raises(ValueError):
            admin.read_logs(ctx, name=path)


def test_behavior_policy_cannot_enable_developer_mode(ctx):
    from plugins.arteta_agent.tools.behavior_policy import update_behavior_policy

    with pytest.raises(ValueError):
        update_behavior_policy(ctx, key="developer.enabled", value="true")
    update_behavior_policy(ctx, key="reply.developer_mode", value="true")
    update_behavior_policy(ctx, key="tool.read_logs.disabled", value="false")
    ctx.extra["developer_mode"] = True
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    assert asyncio.run(execute_tool_call_result(call("read_logs"), ctx)).error_code == "developer_tools_denied"


def test_dev_admin_does_not_bypass_group_tool_block(ctx, monkeypatch):
    from plugins.arteta_agent.tool_policy import set_group_tool_block

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    set_group_tool_block(ctx.group_id, "read_logs", turns=2)
    result = asyncio.run(execute_tool_call_result(call("read_logs"), ctx))
    assert result.status == "disabled"
    assert not result.pending_action_id
    assert "ToolDisabled" in result.content

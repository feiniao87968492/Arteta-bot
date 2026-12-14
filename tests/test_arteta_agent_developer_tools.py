import asyncio
import inspect
import io
import json
import os
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.developer_tools import DEVELOPER_MODE_ENV, DEVELOPER_TOOLS
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.pending import store_from_context
from plugins.arteta_agent.registry import build_openai_tools, clear_registry, get_tool
from plugins.arteta_agent.tools import admin


@pytest.fixture(autouse=True)
def isolated_tools(monkeypatch, tmp_path):
    monkeypatch.delenv(DEVELOPER_MODE_ENV, raising=False)
    for key, filename in (
        ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "behavior.json"),
        ("ARTETA_AGENT_UI_PREFS_PATH", "ui.json"),
        ("ARTETA_AGENT_TOOL_POLICY_PATH", "tools.json"),
    ):
        monkeypatch.setenv(key, str(tmp_path / filename))
    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", raising=False)
    clear_registry()
    admin.register_tools()
    yield
    clear_registry()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(tmp_path), env_file=str(tmp_path / ".env")))
    return ToolContext(
        bot=object(), event=SimpleNamespace(user_id="admin", group_id="g1"), user_id="admin", group_id="g1", is_admin=True,
        extra={
            "audit_db_path": str(tmp_path / "audit.db"),
            "pending_action_db_path": str(tmp_path / "pending.db"),
        },
    )


def call(name, args=None):
    return {"id": "test-call", "type": "function", "function": {"name": name, "arguments": json.dumps(args or {})}}


def schema_names(ctx=None):
    return {item["function"]["name"] for item in build_openai_tools(tool_context=ctx)}


def invoke_handler(name, ctx, **kwargs):
    result = getattr(admin, name)(ctx, **kwargs)
    return asyncio.run(result) if inspect.isawaitable(result) else result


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
            invoke_handler(name, ctx)
    assert store_from_context(ctx).list_actions() == []


def test_oversized_verify_cases_rejected_before_pending_action(ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    result = asyncio.run(execute_tool_call_result(call(
        "run_verify_suite",
        {"cases": ["x" * 257]},
    ), ctx))

    assert result.status == "invalid_arguments"
    assert not result.pending_action_id
    assert store_from_context(ctx).list_actions() == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO is unavailable")
def test_config_fifo_rejection_does_not_occupy_operational_worker(ctx, monkeypatch, tmp_path):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    env_file = tmp_path / "blocked.env"
    os.mkfifo(str(env_file))
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(tmp_path), env_file=str(env_file)))

    with pytest.raises(ValueError, match="regular file"):
        asyncio.run(admin.check_config_async(ctx))

    env_file.unlink()
    env_file.write_text("DEEPSEEK_MODEL=test\n", encoding="utf-8")
    result = asyncio.run(admin.check_config_async(ctx))
    assert "DEEPSEEK_MODEL" in result


@pytest.mark.skipif(os.name == "nt", reason="Linux mount table format")
def test_mount_type_lookup_uses_most_specific_mount():
    from plugins.arteta_agent.developer_logs import _mount_type_for_path

    mountinfo = (
        "20 1 0:1 / / rw - ext4 /dev/root rw\n"
        "21 20 0:2 / /mnt/remote rw - nfs4 server:/export rw\n"
        "22 20 0:3 / /mnt/remote\\040space rw - cifs //server/share rw\n"
    )
    assert _mount_type_for_path("/mnt/remote/arteta_bot/logs", mountinfo) == "nfs4"
    assert _mount_type_for_path("/mnt/remote2/logs", mountinfo) == "ext4"
    assert _mount_type_for_path("/mnt/remote space/config/.env", mountinfo) == "cifs"


@pytest.mark.skipif(os.name == "nt", reason="Linux mount table format")
def test_mount_type_decodes_newline_mountpoint_escape():
    from plugins.arteta_agent.developer_logs import _mount_type_for_path

    mountinfo = "20 1 0:1 / / rw - ext4 /dev/root rw\n21 20 0:2 / /mnt/remote\\012name rw - nfs4 server:/export rw\n"
    assert _mount_type_for_path("/mnt/remote\nname/logs", mountinfo) == "nfs4"


@pytest.mark.parametrize("filesystem", ["fuseblk", "fuse.sshfs", "fuse.other"])
@pytest.mark.skipif(os.name == "nt", reason="Linux mount table filesystem types")
def test_fuse_mount_types_are_rejected(filesystem, monkeypatch):
    import builtins
    import io
    from plugins.arteta_agent import developer_logs

    mountinfo = "20 1 0:1 / / rw - ext4 /dev/root rw\n21 20 0:2 / /mnt/blocked rw - {0} server:/export rw\n".format(filesystem).encode()
    original_open = builtins.open

    def open_mountinfo(path, mode="r", *args, **kwargs):
        if path == "/proc/self/mountinfo":
            return io.BytesIO(mountinfo)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_mountinfo)
    with pytest.raises(ValueError, match="local controlled storage"):
        developer_logs.require_local_controlled_path("/mnt/blocked/logs")


@pytest.mark.skipif(os.name == "nt", reason="Linux mount table policy")
def test_remote_mount_is_rejected_by_path_policy(monkeypatch):
    import builtins
    from plugins.arteta_agent import developer_logs

    mountinfo = b"20 1 0:1 / / rw - ext4 /dev/root rw\n21 20 0:2 / /mnt/remote rw - nfs4 server:/export rw\n"
    original_open = builtins.open

    def open_mountinfo(path, mode="r", *args, **kwargs):
        if path == "/proc/self/mountinfo":
            return io.BytesIO(mountinfo)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_mountinfo)
    with pytest.raises(ValueError, match="local controlled storage"):
        developer_logs.require_local_controlled_path("/mnt/remote/logs")


@pytest.mark.skipif(os.name != "nt", reason="Windows drive policy")
def test_windows_remote_drives_and_unc_paths_are_rejected(monkeypatch):
    import ctypes
    from plugins.arteta_agent import developer_logs

    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda root: 4)
    with pytest.raises(ValueError, match="local fixed drive"):
        developer_logs.require_local_controlled_path("Z:\\service\\logs")
    with pytest.raises(ValueError, match="local fixed drive"):
        developer_logs.require_local_controlled_path("\\\\server\\share\\logs")


@pytest.mark.parametrize("operation", ["read_logs", "check_config"])
def test_remote_configured_paths_rejected_inside_bounded_worker(ctx, monkeypatch, operation):
    import threading

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    event_thread = threading.get_ident()
    checked_threads = []

    def reject_remote(path):
        checked_threads.append(threading.get_ident())
        raise ValueError("operational paths must use local controlled storage")

    monkeypatch.setattr(admin, "require_local_controlled_path", reject_remote)
    handler = admin.read_logs if operation == "read_logs" else admin.check_config_async
    with pytest.raises(ValueError, match="local controlled storage"):
        asyncio.run(handler(ctx))
    assert checked_threads
    assert all(thread_id != event_thread for thread_id in checked_threads)
    assert admin._OPERATION_SLOT.acquire(blocking=False)
    admin._OPERATION_SLOT.release()


@pytest.mark.parametrize("operation", ["read_logs", "check_config"])
def test_operational_reads_ignore_request_supplied_paths(ctx, monkeypatch, tmp_path, operation):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    configured_logs = tmp_path / "configured-logs"
    configured_logs.mkdir()
    (configured_logs / "arteta_bot.log").write_text("configured log", encoding="utf-8")
    configured_env = tmp_path / "configured.env"
    configured_env.write_text("ARTETA_MAGPIE_URL=https://configured.test/api\n", encoding="utf-8")
    request_path = tmp_path / "request-path"
    request_path.mkdir()
    (request_path / "arteta_bot.log").write_text("request log", encoding="utf-8")
    request_env = tmp_path / "request.env"
    request_env.write_text("ARTETA_MAGPIE_URL=https://request.test/api\n", encoding="utf-8")
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(configured_logs), env_file=str(configured_env)))
    ctx.extra.update({"logs_dir": str(request_path), "env_file": str(request_env)})

    if operation == "read_logs":
        assert asyncio.run(admin.read_logs(ctx)) == "configured log"
    else:
        items = {item["name"]: item for item in json.loads(admin.check_config(ctx))}
        assert items["ARTETA_MAGPIE_URL"]["masked"] == "https://configured.test/api"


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
            invoke_handler(name, ctx)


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
        invoke_handler(name, ctx)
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
    from plugins.arteta_agent.runtime import service as runtime_service

    calls = []
    executor_results = []
    original_executor = runtime_service.execute_tool_call_result

    async def recording_executor(tool_call, tool_context):
        result = await original_executor(tool_call, tool_context)
        executor_results.append(result)
        return result

    async def fake_model(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            assert DEVELOPER_TOOLS <= kwargs["disabled_tools"]
            return {"content": "", "tool_calls": [call("read_logs")]}
        return {"content": "denied", "tool_calls": []}

    monkeypatch.setattr(planner, "call_llm_with_tools", fake_model)
    monkeypatch.setattr(runtime_service, "execute_tool_call_result", recording_executor)
    answer = asyncio.run(planner.run_agent_loop([{"role": "user", "content": "你好"}], ctx, "test", "unused"))
    assert "denied" in answer
    assert any(result.error_code == "developer_tools_denied" for result in executor_results)
    assert calls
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
    assert {item["name"]: item["masked"] for item in json.loads(result)}["IMAGE_API_KEY"] == "<masked>"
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
    result = asyncio.run(admin.read_logs(ctx, limit=5))
    for secret in ("file-value-456", "historical-value-789", "bearer-value-000", "runtime-value-123", "old"):
        assert secret not in result
    assert "<masked>" in result
    assert "last" in result
    (tmp_path / "private.env").write_text("private", encoding="utf-8")
    for path in ("private.env", "../private.env", str(tmp_path / "private.env")):
        with pytest.raises(ValueError):
            asyncio.run(admin.read_logs(ctx, name=path))


@pytest.mark.parametrize("store", ["json", "sqlite"])
def test_behavior_policy_cannot_enable_developer_mode(ctx, store, monkeypatch, tmp_path):
    from plugins.arteta_agent.tools.behavior_policy import update_behavior_policy

    if store == "sqlite":
        monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policy.db"))
    with pytest.raises(ValueError):
        update_behavior_policy(ctx, key="developer.enabled", value="true")
    update_behavior_policy(ctx, key="reply.developer_mode", value="true")
    update_behavior_policy(ctx, key="tool.read_logs.disabled", value="false")
    ctx.extra["developer_mode"] = True
    assert not DEVELOPER_TOOLS & schema_names(ctx)
    assert asyncio.run(execute_tool_call_result(call("read_logs"), ctx)).error_code == "developer_tools_denied"


@pytest.mark.parametrize("store", ["json", "sqlite"])
def test_dev_admin_does_not_bypass_group_tool_block(ctx, monkeypatch, tmp_path, store):
    from plugins.arteta_agent.tool_policy import set_group_tool_block

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    if store == "sqlite":
        monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", str(tmp_path / "policy.db"))
    set_group_tool_block(ctx.group_id, "read_logs", turns=2)
    result = asyncio.run(execute_tool_call_result(call("read_logs"), ctx))
    assert result.status == "disabled"
    assert not result.pending_action_id
    assert "ToolDisabled" in result.content
    if store == "sqlite":
        with sqlite3.connect(str(tmp_path / "policy.db")) as connection:
            assert connection.execute("SELECT group_id, policy_key FROM behavior_policies").fetchall() == [("g1", "tool.read_logs.disabled")]


@pytest.mark.parametrize("name", sorted(DEVELOPER_TOOLS))
def test_late_revocation_has_no_handler_effect_and_consumption_stays_one_shot(name, ctx, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    pending = asyncio.run(execute_tool_call_result(call(name), ctx))
    ctx.extra["confirmed_action_id"] = pending.pending_action_id
    store_class = type(store_from_context(ctx))
    original = store_class.consume_matching_action
    effects = []

    def consume_and_revoke(self, *args, **kwargs):
        action = original(self, *args, **kwargs)
        monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")
        return action

    monkeypatch.setattr(store_class, "consume_matching_action", consume_and_revoke)
    monkeypatch.setattr(admin, "_settings", lambda: effects.append("settings"))
    monkeypatch.setattr(admin, "_get_verify_service", lambda *args: effects.append("verify"))
    monkeypatch.setattr(admin, "read_log_tail", lambda *args: effects.append("logs"))
    monkeypatch.setattr(admin, "EnvService", lambda *args: effects.append("config"))
    result = asyncio.run(execute_tool_call_result(call(name), ctx))
    assert result.error_code == "PermissionError"
    assert effects == []
    assert store_from_context(ctx).get_action(pending.pending_action_id) is None
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    assert asyncio.run(execute_tool_call_result(call(name), ctx)).status == "permission_required"
    with sqlite3.connect(ctx.extra["pending_action_db_path"]) as connection:
        assert connection.execute("SELECT COUNT(*) FROM pending_agent_actions WHERE id=?", (pending.pending_action_id,)).fetchone()[0] == 0


def test_redaction_longest_secret_first_and_historical_credential_forms(monkeypatch):
    from plugins.arteta_agent.developer_tools import redact_operational_text

    monkeypatch.setenv("TEST_KEY", "fixture-short")
    monkeypatch.setenv("TEST_SECRET", "fixture-short-plus-hidden-suffix")
    monkeypatch.setenv("DATABASE_URL", "postgres://dbuser:dbpassword@example/db")
    monkeypatch.setenv("TEST_COOKIE", "session-cookie-value")
    source = '\n'.join([
        "free text fixture-short-plus-hidden-suffix!",
        "database postgres://dbuser:dbpassword@example/db session-cookie-value",
        "Authorization: Basic dXNlcjpwYXNz", '"Authorization": "Digest username=admin, response=hidden"',
        "Proxy-Authorization: Custom opaque-value", "Cookie: session=old-cookie; csrf=hidden",
        "Set-Cookie: private-cookie=historical; HttpOnly", "credentials=historical-credential",
        'DATABASE_URL="postgres://old:oldpass@host/db"', "url postgresql://historical-user:historical-password@host/db",
        "PROXY_AUTHORIZATION=historical-proxy-secret", "proxy_authorization: historical-proxy-token",
        "password=word-one word-two; word-three", "following log entry",
    ])
    result = redact_operational_text(source)
    for secret in ("hidden", "fixture-short", "dbuser", "dbpassword", "session-cookie-value", "dXNlcjpwYXNz", "opaque-value", "old-cookie", "historical", "oldpass", "historical-proxy-secret", "historical-proxy-token"):
        assert secret not in result
    assert "<masked>" in result
    assert "password=<masked>\nfollowing log entry" in result
    assert "word-two" not in result and "word-three" not in result


@pytest.mark.parametrize("signature_error", [None, ValueError, TypeError])
def test_runtime_kwargs_and_uninspectable_callbacks_forward_to_real_provider(ctx, monkeypatch, signature_error):
    from plugins.arteta_agent.providers import chat_completion
    from plugins.arteta_agent.runtime.service import _runtime_model_call, build_runtime_state

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    seen = []

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def chat(self, **kwargs):
            seen.append({item["function"]["name"] for item in kwargs["tools"]})
            return {"content": "done", "tool_calls": []}

    async def wrapper(*args, **kwargs):
        assert kwargs["tool_context"] is ctx
        return await chat_completion.call_llm_with_tools(*args, **kwargs)

    class Uninspectable:
        @property
        def __signature__(self):
            raise signature_error("not inspectable")

        async def __call__(self, *args, **kwargs):
            return await wrapper(*args, **kwargs)

    monkeypatch.setattr(chat_completion, "OpenAICompatibleProvider", Provider)
    monkeypatch.setattr(chat_completion, "get_shared_async_client", lambda: object())
    state = build_runtime_state([], ctx, "test", "unused", "", {"admin_action"}, set(), set(), None, 0.5, 10.0)
    callback = Uninspectable() if signature_error else wrapper
    assert asyncio.run(_runtime_model_call([], state, callback))["content"] == "done"
    assert DEVELOPER_TOOLS <= seen[0]


def test_fully_uninspectable_callback_uses_original_contract_once(ctx, monkeypatch):
    from plugins.arteta_agent.runtime import service

    calls = []

    async def legacy(messages, model, key, api_url, allowed_permissions, disabled_tools, temperature, request_timeout):
        calls.append(messages)
        return {"content": "done"}

    def unavailable(*args, **kwargs):
        raise ValueError("no signature metadata")

    monkeypatch.setattr(service.inspect, "signature", unavailable)
    state = service.build_runtime_state([], ctx, "test", "unused", "", set(), set(), set(), None, 0.5, 10.0)
    assert asyncio.run(service._runtime_model_call([], state, legacy))["content"] == "done"
    assert calls == [[]]


def test_positional_only_tool_context_is_forwarded_positionally(ctx):
    from plugins.arteta_agent.runtime.service import _runtime_model_call, build_runtime_state

    calls = []

    async def callback(messages, model, key, tool_context, /, *, api_url, allowed_permissions, disabled_tools, temperature, request_timeout):
        calls.append((messages, tool_context))
        return {"content": "done"}

    state = build_runtime_state([], ctx, "test", "unused", "", set(), set(), set(), None, 0.5, 10.0)
    assert asyncio.run(_runtime_model_call([], state, callback))["content"] == "done"
    assert calls == [([], ctx)]


def test_bounded_log_tail_reads_no_more_than_cap_and_omits_partial_first_line(ctx, tmp_path, monkeypatch):
    from plugins.arteta_agent import developer_logs

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    (tmp_path / "arteta_bot.log").write_bytes(b"prefix" * developer_logs.MAX_LOG_TAIL_BYTES + b"\nlast\n")
    original_read = developer_logs.os.read
    sizes = []

    def tracked_read(descriptor, size):
        sizes.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(developer_logs.os, "read", tracked_read)
    assert asyncio.run(admin.read_logs(ctx)) == "last"
    assert sizes == [1, developer_logs.MAX_LOG_TAIL_BYTES]


def test_log_read_io_runs_off_event_loop(ctx, tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    owner = threading.get_ident()

    def read_tail(*args):
        assert threading.get_ident() != owner
        return ["safe log"]

    monkeypatch.setattr(admin, "read_log_tail", read_tail)
    assert asyncio.run(admin.read_logs(ctx)) == "safe log"


@pytest.mark.parametrize("inside", [False, True])
def test_log_reader_denies_symlinks_inside_and_outside_root(ctx, tmp_path, monkeypatch, inside):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    target = tmp_path / "private.env" if inside else tmp_path.parent / (tmp_path.name + "-outside.env")
    target.write_text("private data", encoding="utf-8")
    try:
        (tmp_path / "arteta_bot.log").symlink_to(target)
    except OSError:
        pytest.skip("host does not permit creating symlinks")
    with pytest.raises((ValueError, OSError)):
        asyncio.run(admin.read_logs(ctx))


def test_log_reader_denies_nonregular_and_reparse_identity(tmp_path):
    import stat
    from plugins.arteta_agent.developer_logs import _is_plain_file, _same_file, read_log_tail

    assert not _is_plain_file(SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400))
    assert not _is_plain_file(SimpleNamespace(st_mode=stat.S_IFIFO))
    assert not _same_file(SimpleNamespace(st_ino=0, st_dev=1), SimpleNamespace(st_ino=0, st_dev=1))
    if hasattr(os, "mkfifo"):
        os.mkfifo(str(tmp_path / "arteta_bot.log"))
        with pytest.raises((ValueError, OSError)):
            read_log_tail(tmp_path, "arteta_bot.log", 10)


def test_log_reader_itself_rejects_symlink(tmp_path):
    from plugins.arteta_agent.developer_logs import read_log_tail

    outside = tmp_path / "outside.log"
    outside.write_text("outside secret", encoding="utf-8")
    link = tmp_path / "arteta_bot.log"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("host cannot create a symlink")
    with pytest.raises((ValueError, OSError)):
        read_log_tail(tmp_path, link.name, 10)


@pytest.mark.parametrize("replacement_kind", ["file", "symlink"])
def test_log_reader_rejects_path_replacement_before_open(tmp_path, monkeypatch, replacement_kind):
    from contextlib import contextmanager
    from plugins.arteta_agent import developer_logs

    path = tmp_path / "arteta_bot.log"
    path.write_text("approved", encoding="utf-8")
    replacement = tmp_path / "private.env"
    replacement.write_text("unapproved", encoding="utf-8")
    if os.name == "nt":
        original = developer_logs._windows_fd

        @contextmanager
        def swapped(target, directory=False):
            if not directory:
                path.unlink()
                if replacement_kind == "symlink":
                    path.symlink_to(replacement)
                else:
                    replacement.rename(path)
            with original(target, directory) as descriptor:
                yield descriptor

        monkeypatch.setattr(developer_logs, "_windows_fd", swapped)
    else:
        original = developer_logs.os.open

        def swapped(target, flags, *args, **kwargs):
            if target == path.name and kwargs.get("dir_fd") is not None:
                path.unlink()
                if replacement_kind == "symlink":
                    path.symlink_to(replacement)
                else:
                    replacement.rename(path)
            return original(target, flags, *args, **kwargs)

        monkeypatch.setattr(developer_logs.os, "open", swapped)
    with pytest.raises((ValueError, OSError)):
        developer_logs.read_log_tail(tmp_path, path.name, 10)


def test_config_redacts_url_userinfo_before_json_serialization(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    path = tmp_path / ".env"
    original = 'ARTETA_MAGPIE_URL=https://config-user:fixture-url-pass@example.test/api?note="quoted"&x=1\n'
    path.write_text(original, encoding="utf-8")
    result = admin.check_config(ctx)
    items = {item["name"]: item for item in json.loads(result)}
    assert items["ARTETA_MAGPIE_URL"]["masked"] == 'https://<masked>@example.test/api?note="quoted"&x=1'
    assert "config-user" not in result
    assert "fixture-url-pass" not in result
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("key", ["SESSION_COOKIE", "service_credential", "PROXY_AUTHORIZATION", "SERVICE_TOKEN", "API_PASSWORD", "PRIVATE_KEY", "DATABASE_URL"])
def test_config_masks_opaque_named_credentials_before_losing_key_context(ctx, tmp_path, monkeypatch, key):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(admin, "ENV_WHITELIST", [key, "ARTETA_MAGPIE_URL", "ARTETA_EMPTY_COOKIE"])
    path = tmp_path / ".env"
    original = key + "=opaque-config-only-value\nARTETA_MAGPIE_URL=https://example.test/v1\nARTETA_EMPTY_COOKIE=\n"
    path.write_text(original, encoding="utf-8")
    result = admin.check_config(ctx)
    items = {item["name"]: item for item in json.loads(result)}
    assert items[key]["masked"] == "<masked>"
    assert items[key]["exists"] is True
    assert "opaque-config-only-value" not in result
    assert items["ARTETA_MAGPIE_URL"]["masked"] == "https://example.test/v1"
    assert items["ARTETA_EMPTY_COOKIE"]["masked"] == ""
    assert path.read_text(encoding="utf-8") == original


def test_log_reader_rejects_opened_hardlink(tmp_path):
    from plugins.arteta_agent.developer_logs import read_log_tail

    outside = tmp_path / "private.env"
    outside.write_text("outside data", encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    os.link(outside, logs / "arteta_bot.log")
    with pytest.raises(ValueError):
        read_log_tail(logs, "arteta_bot.log", 10)


def test_log_tail_retains_complete_first_line_at_cap_boundary(tmp_path, monkeypatch):
    from plugins.arteta_agent import developer_logs

    monkeypatch.setattr(developer_logs, "MAX_LOG_TAIL_BYTES", 12)
    (tmp_path / "arteta_bot.log").write_bytes(b"earlier\nfirst\nlast!\n")
    assert developer_logs.read_log_tail(tmp_path, "arteta_bot.log", 10) == ["first", "last!"]


@pytest.mark.parametrize("content", [b"", b"a", b"first\nlast\n", b"12345678901\n"])
def test_small_log_tail_keeps_first_byte_without_boundary_probe(tmp_path, monkeypatch, content):
    from plugins.arteta_agent import developer_logs

    monkeypatch.setattr(developer_logs, "MAX_LOG_TAIL_BYTES", 12)
    (tmp_path / "arteta_bot.log").write_bytes(content)
    original_read = developer_logs.os.read
    sizes = []

    def tracked_read(descriptor, size):
        sizes.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(developer_logs.os, "read", tracked_read)
    assert developer_logs.read_log_tail(tmp_path, "arteta_bot.log", 10) == content.decode().splitlines()
    assert sizes == [len(content)]


@pytest.mark.parametrize("initial", [b"", b"first\n", b"prefix\nfirst\nlast!\n"])
def test_log_tail_stops_at_observed_end_under_append(tmp_path, monkeypatch, initial):
    from plugins.arteta_agent import developer_logs

    monkeypatch.setattr(developer_logs, "MAX_LOG_TAIL_BYTES", 12)
    path = tmp_path / "arteta_bot.log"
    path.write_bytes(initial)
    original_read = developer_logs.os.read
    appended = []

    def append_before_read(descriptor, size):
        if not appended:
            with path.open("ab") as output:
                output.write(b"after-snapshot\n")
            appended.append(True)
        return original_read(descriptor, size)

    monkeypatch.setattr(developer_logs.os, "read", append_before_read)
    expected = ["first", "last!"] if len(initial) > 12 else initial.decode().splitlines()
    assert developer_logs.read_log_tail(tmp_path, path.name, 10) == expected


def test_log_tail_retries_short_reads_until_captured_end(tmp_path, monkeypatch):
    from plugins.arteta_agent import developer_logs

    log = tmp_path / "arteta_bot.log"
    log.write_bytes(b"first\nlast\n")
    original_read = developer_logs.os.read
    sizes = []

    def short_read(descriptor, size):
        sizes.append(size)
        return original_read(descriptor, min(size, 4))

    monkeypatch.setattr(developer_logs.os, "read", short_read)
    assert developer_logs.read_log_tail(tmp_path, log.name, 10) == ["first", "last"]
    assert sizes == [11, 7, 3]


@pytest.mark.skipif(os.name != "nt", reason="native Windows handle sharing test")
def test_windows_held_log_directory_blocks_replacement_from_another_process(tmp_path, monkeypatch):
    import subprocess
    import sys
    from contextlib import contextmanager
    from plugins.arteta_agent import developer_logs

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "arteta_bot.log").write_text("approved", encoding="utf-8")
    original = developer_logs._windows_fd
    attempts = []

    @contextmanager
    def try_replacement(target, directory=False):
        with original(target, directory) as descriptor:
            if directory and os.path.normpath(str(target)) == os.path.normpath(str(logs)):
                code = "import os,sys\ntry: os.rename(sys.argv[1],sys.argv[2])\nexcept OSError as exc: print(exc.winerror)\nelse: sys.exit(1)"
                attempt = subprocess.run([sys.executable, "-c", code, str(logs), str(tmp_path / "moved")], capture_output=True, text=True, timeout=10)
                assert attempt.returncode == 0, attempt.stderr
                assert attempt.stdout.strip() in {"5", "32"}
                attempts.append(attempt.stdout.strip())
            yield descriptor

    monkeypatch.setattr(developer_logs, "_windows_fd", try_replacement)
    assert developer_logs.read_log_tail(logs, "arteta_bot.log", 10) == ["approved"]
    assert len(attempts) == 1
    assert not (tmp_path / "moved").exists()


def test_confirmed_agent_verify_run_is_readable_by_fresh_dashboard_service(ctx, tmp_path, monkeypatch):
    from dashboard.api.services.verify_service import VerifyService

    script = tmp_path / "fake_verifier.py"
    script.write_text("print('injected verifier completed')\n", encoding="utf-8")

    class InjectedVerifyService(VerifyService):
        def __init__(self, repo_root):
            super().__init__(repo_root)
            self.script_path = str(script)

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "VerifyService", InjectedVerifyService)
    monkeypatch.setattr(admin, "REPO_ROOT", str(tmp_path))
    ctx.extra["repo_root"] = str(tmp_path)
    pending = asyncio.run(execute_tool_call_result(call("run_verify_suite"), ctx))
    assert pending.status == "permission_required"
    assert not (tmp_path / "artifacts" / "verify").exists()
    ctx.extra["confirmed_action_id"] = pending.pending_action_id
    result = asyncio.run(execute_tool_call_result(call("run_verify_suite"), ctx))
    assert result.status == "ok"
    run_id = re.search(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{32}", result.content).group(0)
    dashboard = VerifyService(str(tmp_path))
    assert list(dashboard.stream_lines(run_id, max_seconds=10)) == ["injected verifier completed", "[dashboard] verification exited with code 0"]
    assert dashboard.get_run(run_id)["status"] == "finished"


def test_direct_verify_handler_preserves_started_run_when_audit_fails(ctx, tmp_path, monkeypatch, caplog):
    from dashboard.api.services.verify_service import VerifyService

    script = tmp_path / "injected.py"
    script.write_text("print('single injected start')\n", encoding="utf-8")
    starts = []

    class InjectedService(VerifyService):
        def start_run(self, *args):
            self.script_path = str(script)
            run_id = super().start_run(*args)
            starts.append(run_id)
            return run_id

    def failed_audit(*args):
        raise OSError("credential=do-not-leak-audit-detail")

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "VerifyService", InjectedService)
    monkeypatch.setattr(admin, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(admin, "record_tool_audit", failed_audit)
    ctx.extra["repo_root"] = str(tmp_path)
    content = admin.run_verify_suite(ctx)
    assert len(starts) == 1
    assert starts[0] in content
    assert "audit_status=failed" in content
    assert "do-not-leak" not in content + caplog.text
    assert [record.getMessage() for record in caplog.records] == ["OSError"]
    fresh = VerifyService(str(tmp_path))
    assert list(fresh.stream_lines(starts[0], max_seconds=10)) == ["single injected start", "[dashboard] verification exited with code 0"]


def test_agent_verification_ignores_context_selected_repository(ctx, tmp_path, monkeypatch):
    from dashboard.api.services.verify_service import VerifyService

    trusted_root = tmp_path / "trusted"
    attacker_root = tmp_path / "attacker"
    trusted_root.mkdir()
    attacker_root.mkdir()
    (attacker_root / "tools").mkdir()
    marker = tmp_path / "attacker-script-ran"
    malicious = attacker_root / "tools" / "verify_features.py"
    malicious.write_text("from pathlib import Path\nPath({!r}).write_text('ran')\n".format(str(marker)), encoding="utf-8")
    starts = []

    class CapturingService(VerifyService):
        def start_run(self, *args):
            starts.append(self.script_path)
            return "20261214-000000-" + "a" * 32

        def get_run(self, run_id):
            return {"status": "finished"}

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "REPO_ROOT", str(trusted_root))
    monkeypatch.setattr(admin, "VerifyService", CapturingService)
    ctx.extra["repo_root"] = str(attacker_root)

    result = admin.run_verify_suite(ctx)

    assert starts == [str(trusted_root / "tools" / "verify_features.py")]
    assert not marker.exists()
    assert "已提交验证任务" in result


def test_log_reader_rejects_linked_ancestor(tmp_path):
    from plugins.arteta_agent.developer_logs import read_log_tail

    outside = tmp_path / "outside"
    (outside / "logs").mkdir(parents=True)
    (outside / "logs" / "arteta_bot.log").write_text("outside data", encoding="utf-8")
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("host does not permit creating symlinks")
    with pytest.raises((ValueError, OSError)):
        read_log_tail(linked / "logs", "arteta_bot.log", 10)


def test_registered_verify_handler_offloads_scan_with_bounded_admission(ctx, monkeypatch):
    import threading

    entered, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()

    class BlockedService:
        def start_run(self, *args):
            assert threading.get_ident() != loop_thread
            entered.set()
            assert release.wait(5)
            return "injected-run"

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_get_verify_service", lambda root: BlockedService())

    async def exercise():
        first = asyncio.create_task(get_tool("run_verify_suite").handler(ctx))
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 3)
            with pytest.raises(ValueError, match="busy"):
                await get_tool("run_verify_suite").handler(ctx)
            await asyncio.sleep(0.01)
        finally:
            release.set()
        assert "injected-run" in await first

    asyncio.run(exercise())


def test_direct_compatibility_operations_share_bounded_admission(ctx, tmp_path, monkeypatch):
    import threading

    entered, release = threading.Event(), threading.Event()

    class BlockedService:
        def start_run(self, *args):
            entered.set()
            assert release.wait(5)
            return "bounded-run"

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_get_verify_service", lambda root: BlockedService())
    monkeypatch.setattr(admin, "REPO_ROOT", str(tmp_path))

    async def exercise():
        pending = asyncio.create_task(get_tool("run_verify_suite").handler(ctx))
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 3)
            with pytest.raises(ValueError, match="busy"):
                admin.run_verify_suite(ctx)
            with pytest.raises(ValueError, match="busy"):
                admin.check_config(ctx)
        finally:
            release.set()
        assert "bounded-run" in await pending

    asyncio.run(exercise())


@pytest.mark.parametrize("revocation", ["timeout", "off", "actor", "group"])
def test_blocked_prune_then_cancel_or_revoke_cannot_spawn(ctx, tmp_path, monkeypatch, revocation):
    import threading
    from dashboard.api.services import verify_service

    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    starts = []

    class BlockedService(verify_service.VerifyService):
        def _prune_finished_runs(self):
            entered.set()
            assert release.wait(5)

        def start_run(self, *args):
            try:
                return super().start_run(*args)
            finally:
                done.set()

    def no_spawn(*args, **kwargs):
        starts.append(args)
        pytest.fail("a revoked/cancelled request cannot spawn")

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_get_verify_service", lambda root: BlockedService(str(tmp_path)))
    monkeypatch.setattr(verify_service.subprocess, "Popen", no_spawn)

    async def exercise():
        task = asyncio.create_task(get_tool("run_verify_suite").handler(ctx))
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 3)
            if revocation == "timeout":
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(task, 0.01)
            elif revocation == "off":
                monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")
            else:
                setattr(ctx.event, "user_id" if revocation == "actor" else "group_id", "changed")
        finally:
            release.set()
        assert await asyncio.get_running_loop().run_in_executor(None, done.wait, 3)
        if revocation != "timeout":
            with pytest.raises(PermissionError):
                await task
        for unused in range(100):
            if admin._OPERATION_SLOT.acquire(blocking=False):
                admin._OPERATION_SLOT.release()
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("worker did not release admission slot")

    asyncio.run(exercise())
    assert starts == []
    assert not (tmp_path / "artifacts" / "verify").exists()


def test_final_effect_callback_rechecks_before_run_directory_creation(ctx, tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "REPO_ROOT", str(tmp_path))
    ctx.extra["repo_root"] = str(tmp_path)
    original_claim = verify_service.VerificationLaunchGate.claim
    starts = []

    def revoke_at_claim(gate, authorize=None):
        monkeypatch.setenv(DEVELOPER_MODE_ENV, "false")
        return original_claim(gate, authorize)

    monkeypatch.setattr(verify_service.VerificationLaunchGate, "claim", revoke_at_claim)
    monkeypatch.setattr(verify_service.subprocess, "Popen", lambda *args, **kwargs: starts.append(args))
    with pytest.raises(verify_service.VerificationAccessDenied):
        admin.run_verify_suite(ctx)
    assert starts == []
    assert list(Path(verify_service.VerifyService(str(tmp_path)).runs_root).iterdir()) == []


def test_missing_allowlisted_agent_log_returns_missing_response(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(tmp_path)))
    ctx.extra["developer_tools_enabled"] = True
    ctx.extra["is_admin"] = True
    assert admin._read_logs(ctx, "arteta_bot.log", 10) == "日志为空或不存在。"


def test_missing_agent_log_root_is_reported_unavailable(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(tmp_path / "missing")))
    monkeypatch.setattr(admin, "record_tool_audit", lambda *args, **kwargs: None)
    ctx.extra["developer_tools_enabled"] = True
    ctx.extra["is_admin"] = True
    assert admin._read_logs(ctx, "arteta_bot.log", 10) == "Log storage unavailable."


def test_agent_log_root_that_disappears_during_read_is_audited_as_unavailable(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    logs = tmp_path / "logs"
    logs.mkdir()
    audits = []
    monkeypatch.setattr(admin, "_settings", lambda: SimpleNamespace(logs_dir=str(logs)))
    monkeypatch.setattr(admin, "record_tool_audit", lambda context, name, status, detail: audits.append((status, detail)))
    ctx.extra["developer_tools_enabled"] = True
    ctx.extra["is_admin"] = True

    def read_tail(*args):
        logs.rmdir()
        raise FileNotFoundError

    monkeypatch.setattr(admin, "read_log_tail", read_tail)
    assert admin._read_logs(ctx, "arteta_bot.log", 10) == "Log storage unavailable."
    assert audits == [("error", "log storage unavailable")]


def test_known_failed_spawn_handler_preserves_id_without_claiming_started(ctx, tmp_path, monkeypatch):
    from dashboard.api.services import verify_service

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "REPO_ROOT", str(tmp_path))
    ctx.extra["repo_root"] = str(tmp_path)
    starts = []

    def denied(*args, **kwargs):
        starts.append(args)
        raise OSError("private-spawn-failure")

    monkeypatch.setattr(verify_service.subprocess, "Popen", denied)
    content = admin.run_verify_suite(ctx)
    run_id = content.rsplit("：", 1)[1]
    assert "启动失败" in content
    assert "已启动" not in content
    assert "private-spawn" not in content
    assert len(starts) == 1
    fresh = verify_service.VerifyService(str(tmp_path))
    assert fresh.get_run(run_id)["status"] == "failed_to_start"


def test_confirmed_timeout_after_spawn_preserves_run_and_never_replays(ctx, tmp_path, monkeypatch):
    import threading
    from dashboard.api.services import verify_service

    spawned, release, done = threading.Event(), threading.Event(), threading.Event()
    script = tmp_path / "injected.py"
    script.write_text("print('single post-timeout child')\n", encoding="utf-8")
    original_spawn = verify_service.subprocess.Popen
    starts = []

    class InjectedService(verify_service.VerifyService):
        def start_run(self, *args):
            self.script_path = str(script)
            try:
                return super().start_run(*args)
            finally:
                done.set()

    def started_then_blocked(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        starts.append(child.pid)
        spawned.set()
        assert release.wait(5)
        return child

    monkeypatch.setenv(DEVELOPER_MODE_ENV, "true")
    monkeypatch.setattr(admin, "_get_verify_service", lambda root: InjectedService(str(tmp_path)))
    monkeypatch.setattr(verify_service.subprocess, "Popen", started_then_blocked)
    get_tool("run_verify_suite").timeout_seconds = 0.5

    async def exercise():
        pending = await execute_tool_call_result(call("run_verify_suite"), ctx)
        assert pending.status == "permission_required"
        ctx.extra["confirmed_action_id"] = pending.pending_action_id
        task = asyncio.create_task(execute_tool_call_result(call("run_verify_suite"), ctx))
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, spawned.wait, 3)
            result = await task
            assert result.status == "timeout"
            run_id = next(Path(verify_service.VerifyService(str(tmp_path)).runs_root).iterdir()).name
            assert run_id in result.content
            assert "do not replay automatically" in result.content
            with sqlite3.connect(ctx.extra["pending_action_db_path"]) as connection:
                assert connection.execute("SELECT COUNT(*) FROM pending_agent_actions WHERE id = ?", (pending.pending_action_id,)).fetchone()[0] == 0
            replay = await execute_tool_call_result(call("run_verify_suite"), ctx)
            assert replay.status != "ok"
            assert len(starts) == 1
        finally:
            release.set()
        assert await asyncio.get_running_loop().run_in_executor(None, done.wait, 3)
        for unused in range(100):
            if admin._OPERATION_SLOT.acquire(blocking=False):
                admin._OPERATION_SLOT.release()
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("worker did not release admission slot")

    asyncio.run(exercise())
    assert len(starts) == 1
    fresh = verify_service.VerifyService(str(tmp_path))
    run_id = next(Path(fresh.runs_root).iterdir()).name
    assert list(fresh.stream_lines(run_id, max_seconds=10)) == ["single post-timeout child", "[dashboard] verification exited with code 0"]

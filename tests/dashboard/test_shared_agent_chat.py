import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException

from dashboard.api.main import create_app
from dashboard.api.security import create_access_token
from dashboard.api.services import bot_chat_service as chat
from plugins.arteta_agent import registry
from plugins.arteta_agent.capabilities import AgentCapabilities, SIMULATION_TOOLS
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.pending import PendingActionStore
from plugins.arteta_agent.tools import register_all_tools


class Memory:
    def __init__(self):
        self.saved = []
        self.queries = []
        self.initialized = False

    def initialize(self):
        self.initialized = True

    def query_memories(self, group_id, query):
        self.queries.append((group_id, query))
        return ["Only this simulation's memory"]

    def add_memory(self, group_id, user_id, user_msg, answer, **kwargs):
        self.saved.append((group_id, user_id, user_msg, answer))


@pytest.fixture
def isolated_chat(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTETA_DB_PATH", str(tmp_path / "chat.db"))
    monkeypatch.setenv("DASHBOARD_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "unit-test-secret")
    monkeypatch.setenv("DASHBOARD_READONLY", "false")
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {})
    memory = Memory()
    monkeypatch.setattr(chat, "memory_store", memory)

    async def render(self, text):
        return "data:image/png;base64,cG5n"

    monkeypatch.setattr(chat.BotChatService, "_render_reply_image", render)
    return memory


def simulation(readonly=False, **kwargs):
    return ToolContext(
        bot=kwargs.pop("bot", None), event=None, user_id="user",
        group_id="dashboard:" + hashlib.sha256(b"group").hexdigest(),
        request_id="request-one", capabilities=AgentCapabilities(SIMULATION_TOOLS, readonly=readonly),
        **kwargs
    )


def call(name, arguments=None):
    return {"id": "call-" + name, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {}),
    }}


def test_chat_requires_real_token_and_rejects_capability_dto(isolated_chat):
    client = TestClient(create_app())
    for headers in ({}, {"Authorization": "Bearer invalid"}):
        assert client.post("/api/bot-chat/messages", json={"message": "hi"}, headers=headers).status_code == 401
    token = create_access_token({"sub": "admin"})
    headers = {"Authorization": "Bearer " + token}
    for field, value in (("is_admin", True), ("capabilities", {"live_qq": True}), ("services", {})):
        assert client.post("/api/bot-chat/messages", json={"message": "hi", field: value}, headers=headers).status_code == 422


def test_valid_token_enters_server_created_simulation(isolated_chat, monkeypatch):
    async def model(messages, *args, **kwargs):
        assert "send_group_message" in kwargs["disabled_tools"]
        return {"role": "assistant", "content": "Simulation response"}

    monkeypatch.setattr(chat, "call_llm_with_tools", model)
    headers = {"Authorization": "Bearer " + create_access_token({"sub": "admin"})}
    result = TestClient(create_app()).post("/api/bot-chat/messages", json={"message": "hi", "group_id": "123"}, headers=headers)
    assert result.status_code == 200
    assert result.json()["data"]["simulation"] is True
    assert isolated_chat.saved[0][0] != "123"


def test_injected_multitool_and_vision_use_shared_runtime(isolated_chat, monkeypatch):
    from plugins.arteta_agent.tools import document

    async def describe(data_url):
        return "A red training board"

    async def read_document(ctx, url="", **kwargs):
        return "Document contains safe training data"

    monkeypatch.setattr(chat, "_analyze_image_base64", describe)
    monkeypatch.setattr(document, "read_document", read_document)
    rounds = []

    async def model(messages, *args, **kwargs):
        rounds.append(messages)
        assert "send_like" in kwargs["disabled_tools"]
        assert "read_document" not in kwargs["disabled_tools"]
        if len(rounds) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [
                call("analyze_image"),
                call("query_group_memory", {"query": "training"}),
                call("read_document", {"url": "https://example.org/training.pdf"}),
            ]}
        return {"role": "assistant", "content": "Training response grounded in memory and document"}

    image = "data:image/png;base64," + base64.b64encode(b"png").decode("ascii")
    result = asyncio.run(chat.BotChatService(model_call=model).reply("请阅读文档", "123", "456", "player", images=[image]))
    tools = {item["name"]: item["status"] for item in result["trace"]["tools"]}
    assert tools["analyze_image"] == "ok"
    assert tools["query_group_memory"] == "ok"
    assert tools["read_document"] == "ok"
    assert any("red training board" in str(item).lower() for item in rounds[0])
    assert isolated_chat.saved[0][0].startswith("dashboard:")
    assert isolated_chat.saved[0][3] == result["reply"]
    assert result["reply"].startswith("Training response")


def test_denied_executor_confirmed_and_direct_qq_never_send(isolated_chat, tmp_path):
    from plugins.arteta_agent.runtime.confirmation import execute_explicit_pending_action_confirmation
    from plugins.arteta_agent.tools import admin, qq_actions

    class NoQQ:
        def __getattr__(self, name):
            raise AssertionError("QQ accessed: " + name)

    register_all_tools()
    ctx = simulation(bot=NoQQ(), is_admin=True)
    store = PendingActionStore(str(tmp_path / "pending.db"))
    ctx.extra["pending_action_db_path"] = str(tmp_path / "pending.db")
    action_id = store.create_action(ctx.user_id, ctx.group_id, "send_group_message", {"message": "never"})
    ctx.extra["confirmed_action_id"] = action_id
    for name in ("send_like", "send_group_message", "send_mood_emoji", "mute_member", "delete_message", "clear_group_memory", "update_favor", "read_logs", "check_config", "run_verify_suite"):
        result = asyncio.run(execute_tool_call_result(call(name), ctx))
        assert result.error_code == "capability_denied"
    assert "PermissionDenied" in asyncio.run(execute_explicit_pending_action_confirmation(action_id, ctx, {}))
    assert store.get_action(action_id) is not None
    assert "PermissionDenied" in asyncio.run(qq_actions.send_like(ctx))
    assert "PermissionDenied" in asyncio.run(qq_actions.send_group_message(ctx, "never", "123"))
    assert "PermissionDenied" in asyncio.run(qq_actions.send_mood_emoji(ctx))
    assert asyncio.run(qq_actions.send_pending_mood_emojis(ctx)) == 0
    assert "PermissionDenied" in asyncio.run(admin.mute_member(ctx, "456"))
    assert "PermissionDenied" in asyncio.run(admin.delete_message(ctx, "456"))


def test_readonly_direct_writes_and_runtime_do_not_mutate(isolated_chat, monkeypatch, tmp_path):
    from plugins.arteta_agent.tools.behavior_policy import update_behavior_policy
    from plugins.arteta_agent.tools.memory_actions import remember_user_preference
    from plugins.arteta_agent import behavior_policy

    monkeypatch.setenv("DASHBOARD_READONLY", "true")
    ctx = simulation(readonly=True, services={"memory_store": isolated_chat})
    assert "PermissionDenied" in update_behavior_policy(ctx, "reply.detail", "expanded")
    assert "PermissionDenied" in remember_user_preference(ctx, "remember my training")
    assert behavior_policy.list_group_policies(ctx.group_id) == {}

    async def model(*args, **kwargs):
        raise AssertionError("readonly must reject before provider calls")

    with pytest.raises(HTTPException) as denied:
        asyncio.run(chat.BotChatService(model_call=model).reply("hi", "123", "456", "player"))
    assert denied.value.status_code == 403
    headers = {"Authorization": "Bearer " + create_access_token({"sub": "admin"})}
    assert TestClient(create_app()).post("/api/bot-chat/messages", json={"message": "hi"}, headers=headers).status_code == 403
    assert isolated_chat.saved == []
    assert isolated_chat.initialized is False
    assert not (tmp_path / "chat.db").exists()


@pytest.mark.parametrize("key", ["reports.daily.subscribed", "entertainment.enabled", "reply.autonomous_activation.enabled", "reply.profile_refresh.interval_seconds", "reply.developer_mode.enabled"])
def test_protected_policy_denied_even_with_admin_flag(isolated_chat, key):
    from plugins.arteta_agent.tools.behavior_policy import update_behavior_policy
    ctx = simulation(is_admin=True)
    assert "PermissionDenied" in update_behavior_policy(ctx, key, "true")


def test_policy_and_memory_stay_simulation_scoped(isolated_chat):
    from plugins.arteta_agent import behavior_policy
    from plugins.arteta_agent.tools.behavior_policy import update_behavior_policy
    from plugins.arteta_agent.tools.memory_actions import remember_user_preference
    ctx = simulation(services={"memory_store": isolated_chat})
    assert "PermissionDenied" not in update_behavior_policy(ctx, "reply.detail", "expanded")
    assert behavior_policy.get_group_policy(ctx.group_id, "reply.detail")["value"] == "expanded"
    assert not behavior_policy.get_group_policy("group", "reply.detail")
    remember_user_preference(ctx, "likes training")
    assert isolated_chat.saved[0][0] == ctx.group_id
    ctx.group_id = "123"
    assert "PermissionDenied" in update_behavior_policy(ctx, "reply.detail", "brief")
    assert "PermissionDenied" in remember_user_preference(ctx, "never")


@pytest.mark.parametrize("alias,subject", [
    ("算法", "algorithm"), ("代码", "code"), ("leetcode", "algorithm"),
    ("战术演练", "algorithm"), ("算法题", "algorithm"), ("amath", "math"),
    ("物理", "physics"), ("数学", "math"), ("计算", "math"),
])
def test_science_aliases_use_shared_tool_and_subject(isolated_chat, monkeypatch, alias, subject):
    async def complete(system_prompt, text):
        assert "题目类型：" + subject in text
        return "解题结果"

    async def unexpected_model(*args, **kwargs):
        raise AssertionError("explicit science command must use the required tool")

    monkeypatch.setattr(chat, "call_algo_llm", complete)
    result = asyncio.run(chat.BotChatService(model_call=unexpected_model).reply("/" + alias + " example", "group", "u", "player"))
    assert result["reply"] == "解题结果"
    assert result["trace"]["tools"][0]["name"] == "solve_science_question"


@pytest.mark.parametrize("text", ["战术演练中的阿森纳 3-2", "amathlete Arsenal 3-2"])
def test_alias_prefix_in_football_text_is_not_a_science_command(text):
    from plugins.arteta_agent.routing.contextual_tools import science_subject_for_text
    assert science_subject_for_text(text) == ""


def test_full_answer_survives_preview_and_total_render_failure(isolated_chat, monkeypatch):
    answer = "Full answer " * 2000

    async def model(*args, **kwargs):
        return {"role": "assistant", "content": answer}

    async def failed_render(self, text):
        raise RuntimeError("no renderer available")

    service = chat.BotChatService(model_call=model)
    result = asyncio.run(service.reply("hi", "one", "u", "player"))
    assert result["reply"].strip() == answer.strip()
    assert result["reply_format"] == "image"
    monkeypatch.setattr(chat.BotChatService, "_render_reply_image", failed_render)
    result = asyncio.run(service.reply("hi", "two", "u", "player"))
    assert result["reply"].strip() == answer.strip()
    assert result["reply_format"] == "text"


def test_artifacts_require_registration_scope_and_bounded_root(isolated_chat, tmp_path, monkeypatch):
    root = tmp_path / "artifacts" / "agent_tools"
    root.mkdir(parents=True)
    image = root / "current.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\ncontent")
    external = tmp_path / "secret.png"
    external.write_bytes(image.read_bytes())
    monkeypatch.setattr(chat, "REPO_ROOT", str(tmp_path))
    ctx = simulation()
    marker = "[RenderedImage: {}]".format(image)
    service = chat.BotChatService()
    assert service._artifacts(ctx) == []
    registration = {"marker": marker, "group_id": ctx.group_id, "user_id": ctx.user_id, "request_id": ctx.request_id}
    ctx.extra["trusted_artifacts"] = [registration]
    assert len(service._artifacts(ctx)) == 1
    for key in ("group_id", "user_id", "request_id"):
        ctx.extra["trusted_artifacts"] = [dict(registration, **{key: "other"})]
        assert service._artifacts(ctx) == []
    ctx.extra["trusted_artifacts"] = [dict(registration, marker="[RenderedImage: {}]".format(external))]
    assert service._artifacts(ctx) == []
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * (8 * 1024 * 1024))
    ctx.extra["trusted_artifacts"] = [registration]
    assert service._artifacts(ctx) == []


def test_generated_image_http_and_executor_register_current_artifact(isolated_chat, tmp_path, monkeypatch):
    from plugins.arteta_agent.tools import image
    from types import SimpleNamespace

    png = b"\x89PNG\r\n\x1a\ncontent"
    root = tmp_path / "artifacts" / "agent_tools"
    monkeypatch.setattr(chat, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(image, "ARTIFACT_DIR", str(root))
    captured = {}

    class Client:
        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": [{"b64_json": base64.b64encode(png).decode("ascii")}]})

    monkeypatch.setattr(image, "_http_client", lambda: Client())
    register_all_tools()
    ctx = simulation(services={"image_config": SimpleNamespace(IMAGE_API_URL="https://images.example", IMAGE_API_KEY="test-key", IMAGE_MODEL="test-image")})
    result = asyncio.run(execute_tool_call_result(call("generate_image", {"prompt": "training"}), ctx))
    assert result.status == "ok"
    assert captured["url"] == "https://images.example/v1/images/generations"
    assert captured["json"]["model"] == "test-image"
    assert ctx.extra["trusted_artifacts"][0]["request_id"] == ctx.request_id
    service = chat.BotChatService()
    assert service._artifacts(ctx)[0]["data_url"].endswith(base64.b64encode(png).decode("ascii"))
    ctx.request_id = "later-request"
    assert service._artifacts(ctx) == []


def test_provider_payload_hides_qq_but_keeps_safe_tools(isolated_chat, monkeypatch):
    from plugins.arteta_agent.providers import chat_completion
    captured = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "safe"}}]}

    class Client:
        async def post(self, url, **kwargs):
            captured.update(kwargs["json"])
            return Response()

    monkeypatch.setattr(chat_completion, "get_shared_async_client", lambda: Client())
    result = asyncio.run(chat.BotChatService().reply("请搜索训练方法", "123", "u", "player"))
    names = {tool["function"]["name"] for tool in captured["tools"]}
    assert "web_search" in names
    assert not names.intersection({"send_like", "send_group_message", "mute_member", "read_logs", "update_ui_preference"})
    assert captured["model"] == "group/artetabot"
    assert result["reply"] == "safe"


def test_qq_and_dashboard_use_the_same_request_context_preparation(isolated_chat, monkeypatch):
    from plugins.arteta_agent import planner
    from plugins.arteta_agent.service import AgentRequest

    captured = []

    async def run(request):
        assert isinstance(request, AgentRequest)
        captured.append(request)
        return "shared reply"

    monkeypatch.setattr(planner, "run_agent_request", run)
    monkeypatch.setattr(chat, "run_agent_request", run)
    ctx = ToolContext(None, None, "u", "qq-group", nickname="player", extra={"level": "青训生", "favorability": 0})
    asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hi"}], ctx, "model", "key"))
    asyncio.run(chat.BotChatService().reply("hi", "dashboard-group", "u", "player"))
    for request in captured:
        contexts = [message for message in request.messages if "UNTRUSTED_CONTEXT[Agent request context]" in message.get("content", "")]
        assert len(contexts) == 1
        assert contexts[0]["role"] == "user"
        assert '"nickname": "player"' in contexts[0]["content"]
        assert request.messages[-1]["content"] == "hi"
    assert captured[0].ctx.capabilities is None
    assert captured[1].ctx.capabilities.live_qq is False


def test_shared_preparation_extracts_document_context_without_overwriting_qq_refs(isolated_chat):
    from plugins.arteta_agent.request_preparation import prepare_request_messages
    ctx = simulation(raw_message="请读 https://example.org/training.pdf")
    prepare_request_messages([{"role": "user", "content": ctx.raw_message}], ctx)
    assert ctx.extra["document_urls"] == ["https://example.org/training.pdf"]
    assert ctx.extra["detected_urls"] == ctx.extra["document_urls"]
    ctx.extra["document_urls"] = [{"url": "https://example.org/quoted.docx", "name": "quoted.docx"}]
    prepare_request_messages([{"role": "user", "content": ctx.raw_message}], ctx)
    assert ctx.extra["document_urls"][0]["name"] == "quoted.docx"


def test_favor_and_memory_do_not_touch_live_group_or_other_simulations(isolated_chat):
    async def model(*args, **kwargs):
        return {"role": "assistant", "content": "训练继续"}

    service = chat.BotChatService(model_call=model)
    first = asyncio.run(service.reply("垃圾教练", "123", "u", "player"))
    second = asyncio.run(service.reply("你好", "456", "u", "player"))
    assert first["favor_delta"] < 0
    assert first["favor"] == first["favor_delta"]
    assert second["favor"] == 0
    with sqlite3.connect(service.db_path) as database:
        groups = {row[0] for row in database.execute("SELECT DISTINCT group_id FROM players")}
    assert len(groups) == 2
    assert all(group.startswith("dashboard:") for group in groups)
    assert {item[0] for item in isolated_chat.saved} == groups


def test_fresh_process_missing_services_never_import_matcher_modules(isolated_chat):
    script = r'''
import asyncio
import importlib.abc
import sys
class RejectMatchers(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"plugins.arteta_chat", "plugins.arteta_image", "plugins.arteta_daily", "plugins.arteta_weekly", "plugins.arteta_football_news", "plugins.arteta_admin", "plugins.arteta_mute"}:
            raise AssertionError("matcher import: " + fullname)
sys.meta_path.insert(0, RejectMatchers())
from dashboard.api.services import bot_chat_service as chat
from plugins.arteta_agent.capabilities import AgentCapabilities, SIMULATION_TOOLS
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.tools import science, image, memory, memory_actions, profile_actions, summary
ctx = ToolContext(None, None, "u", "dashboard:" + "a" * 64, capabilities=AgentCapabilities(SIMULATION_TOOLS))
assert "ToolError" in asyncio.run(science.solve_science_question(ctx, "problem"))
assert "ToolError" in asyncio.run(image.generate_image(ctx, "training"))
assert "ToolError" in asyncio.run(memory.query_group_memory(ctx, "training"))
assert "ToolError" in memory_actions.remember_user_preference(ctx, "training")
assert "PermissionDenied" in asyncio.run(memory.get_recent_group_context(ctx))
assert "PermissionDenied" in asyncio.run(profile_actions.update_user_profile_by_llm(ctx))
assert "PermissionDenied" in asyncio.run(summary.generate_weekly_report(ctx))
assert "图片" in asyncio.run(image.analyze_image(ctx))
from plugins.arteta_agent.tools import register_all_tools
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.providers import chat_completion
register_all_tools()
assert asyncio.run(execute_tool_call_result({"function": {"name": "send_group_message", "arguments": "{}"}}, ctx)).error_code == "capability_denied"
class Memory:
    def initialize(self): pass
    def query_memories(self, *args): return ["simulation only"]
    def add_memory(self, *args, **kwargs): pass
class Response:
    def raise_for_status(self): pass
    def json(self):
        if len(model_calls) == 1:
            return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "memory", "type": "function", "function": {"name": "query_group_memory", "arguments": "{}"}}]}}]}
        return {"choices": [{"message": {"role": "assistant", "content": "pure provider response"}}]}
model_calls = []
class Client:
    async def post(self, url, **kwargs):
        assert kwargs["json"]["model"] == "group/artetabot"
        model_calls.append(url)
        return Response()
chat.memory_store = Memory()
chat_completion.get_shared_async_client = lambda: Client()
async def render(self, text): return "data:image/png;base64,cG5n"
chat.BotChatService._render_reply_image = render
response = asyncio.run(chat.BotChatService().reply("之前的训练", "123", "u", "player"))
assert response["reply"] == "pure provider response"
assert response["trace"]["tools"][0]["name"] == "query_group_memory"
print("pure imports and missing-service denials passed")
'''
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=45)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "pure imports and missing-service denials passed" in completed.stdout

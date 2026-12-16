import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx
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
        return True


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
        request_id=kwargs.pop("request_id", "request-one"), capabilities=AgentCapabilities(SIMULATION_TOOLS, readonly=readonly),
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
        assert {"send_group_message", "delete_message"} <= set(kwargs["disabled_tools"])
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
    observations = [item["content"] for item in rounds[1] if item.get("role") == "tool" and item.get("tool_call_id") == "call-analyze_image"]
    assert observations == ["A red training board"]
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
    assert "PermissionDenied" not in update_behavior_policy(ctx, "reply.default_detail_mode", "expanded")
    assert behavior_policy.get_group_policy(ctx.group_id, "reply.default_detail_mode")["value"] == "expanded"
    assert not behavior_policy.get_group_policy("group", "reply.default_detail_mode")
    remember_user_preference(ctx, "likes training")
    assert isolated_chat.saved[0][0] == ctx.group_id
    ctx.group_id = "123"
    assert "PermissionDenied" in update_behavior_policy(ctx, "reply.default_detail_mode", "concise")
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
    monkeypatch.setattr(chat.agent_artifacts, "AGENT_ARTIFACT_DIR", root)
    ctx = simulation()
    marker = "[RenderedImage: {}]".format(image)
    service = chat.BotChatService()
    assert service._artifacts(ctx) == []
    registration = {"marker": marker, "group_id": ctx.group_id, "user_id": ctx.user_id, "request_id": ctx.request_id}
    ctx.extra["trusted_artifacts"] = [registration]
    assert len(service._artifacts(ctx)) == 1
    relative_marker = "[RenderedImage: artifacts/agent_tools/current.png]"
    ctx.extra["trusted_artifacts"] = [dict(registration, marker=relative_marker)]
    monkeypatch.chdir(tmp_path.parent)
    assert len(service._artifacts(ctx)) == 1
    monkeypatch.chdir(tmp_path)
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
    monkeypatch.setattr(chat.agent_artifacts, "AGENT_ARTIFACT_DIR", root)
    monkeypatch.setattr(image, "ARTIFACT_DIR", str(root))
    captured = {}

    class Client:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            assert method == "POST"
            captured["url"] = url
            captured.update(kwargs)
            yield httpx.Response(
                200, request=httpx.Request(method, url),
                json={"data": [{"b64_json": base64.b64encode(png).decode("ascii")}]},
            )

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
    assert names <= SIMULATION_TOOLS
    assert "delete_message" not in names
    assert captured["model"] == "group/artetabot"
    assert result["reply"] == "safe"


def test_simulation_capabilities_cannot_be_changed_through_input_set():
    grants = {"web_search"}
    capabilities = AgentCapabilities(grants)
    grants.add("delete_message")
    assert capabilities.tools == frozenset({"web_search"})


@pytest.mark.parametrize("encoded", ["?!", "eHh4eHh4eHh4", "eHh4eHh4eHh4eHh4"])
def test_generated_image_rejects_invalid_or_oversized_base64(monkeypatch, encoded):
    from plugins.arteta_agent.tools import image

    class Client:
        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            yield httpx.Response(200, request=httpx.Request(method, url), json={"data": [{"b64_json": encoded}]})

    monkeypatch.setattr(image, "_http_client", Client)
    monkeypatch.setattr(image, "MAX_GENERATED_IMAGE_BYTES", 8)
    monkeypatch.setattr(image, "MAX_ENCODED_IMAGE_BYTES", 12)
    config = SimpleNamespace(IMAGE_API_URL="https://images.example", IMAGE_API_KEY="test", IMAGE_MODEL="test")
    with pytest.raises(ValueError):
        asyncio.run(image._request_generated_image("training", config=config))


def test_chat_returns_a_clear_storage_error_before_model_execution(isolated_chat, monkeypatch):
    def unavailable(*args):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(chat.BotChatService, "_get_player_data", unavailable)
    monkeypatch.setattr(chat, "run_agent_request", lambda *args: pytest.fail("chat must stop before running the model"))
    headers = {"Authorization": "Bearer " + create_access_token({"sub": "admin"})}
    response = TestClient(create_app()).post("/api/bot-chat/messages", json={"message": "hello"}, headers=headers)
    assert response.status_code == 503
    assert response.json()["detail"] == "Dashboard chat storage unavailable."
    assert isolated_chat.saved == []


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
    image_context = "\n\n【用户发送的图片内容】：A red training board"

    async def describe(data_url):
        return "A red training board"

    monkeypatch.setattr(chat, "_analyze_image_base64", describe)
    ctx = ToolContext(None, None, "u", "qq-group", nickname="player", image_analysis=image_context, reply_text="quoted training", extra={"level": "青训生", "favorability": 0})
    asyncio.run(planner.run_agent_loop([{"role": "user", "content": "hi"}], ctx, "model", "key"))
    asyncio.run(chat.BotChatService().reply("hi", "dashboard-group", "u", "player", images=["data:image/png;base64,cG5n"], quoted_text="quoted training"))
    payloads = []
    for request in captured:
        contexts = [message for message in request.messages if "UNTRUSTED_CONTEXT[Agent request context]" in message.get("content", "")]
        assert len(contexts) == 1
        assert contexts[0]["role"] == "user"
        payloads.append(json.loads(contexts[0]["content"].split("\n", 1)[1]))
    assert payloads[0] == {"group_id": "qq-group", "user_id": "u", "nickname": "player", "level": "青训生", "favorability": 0, "quoted_text": "quoted training", "image_analysis": image_context}
    assert payloads[1] == dict(payloads[0], group_id="dashboard:" + hashlib.sha256(b"dashboard-group").hexdigest())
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


def test_encoded_image_limit_precedes_decode(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("oversized image decoded")

    monkeypatch.setattr(chat.base64, "b64decode", forbidden)
    with pytest.raises(HTTPException) as rejected:
        chat._validate_image_data_url("data:image/png;base64," + "A" * (chat.MAX_IMAGE_ENCODED_BYTES + 129))
    assert rejected.value.status_code == 413


@pytest.mark.parametrize("headers", [[], [(b"content-length", b"1")], [(b"transfer-encoding", b"chunked")], [(b"content-length", b"17")]])
def test_http_body_limit_before_downstream(isolated_chat, monkeypatch, headers):
    from dashboard.api import body_limit

    monkeypatch.setattr(body_limit, "MAX_BOT_CHAT_BODY_BYTES", 16)
    headers = headers + [(b"authorization", ("Bearer " + create_access_token({"sub": "admin"})).encode())]
    sent = []
    chunks = iter([{"type": "http.request", "body": b"a" * 10, "more_body": True}, {"type": "http.request", "body": b"b" * 10}])

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    async def downstream(*args):
        raise AssertionError("oversized body reached parser/provider")

    asyncio.run(body_limit.BotChatBodyLimitMiddleware(downstream)({"type": "http", "method": "POST", "path": "/api/bot-chat/messages", "headers": headers}, receive, send))
    assert sent[0]["status"] == 413


def test_http_body_limit_replays_valid_chunks(isolated_chat, monkeypatch):
    from dashboard.api import body_limit

    monkeypatch.setattr(body_limit, "MAX_BOT_CHAT_BODY_BYTES", 16)
    headers = [(b"authorization", ("Bearer " + create_access_token({"sub": "admin"})).encode())]
    chunks = iter([{"type": "http.request", "body": b"first", "more_body": True}, {"type": "http.request", "body": b"second"}])
    received = []

    async def receive():
        return next(chunks)

    async def downstream(scope, receive, send):
        received.append(await receive())

    asyncio.run(body_limit.BotChatBodyLimitMiddleware(downstream)({"type": "http", "method": "POST", "path": "/api/bot-chat/messages", "headers": headers}, receive, None))
    assert received == [{"type": "http.request", "body": b"firstsecond", "more_body": False}]


def test_missing_auth_rejects_before_reading_body():
    from dashboard.api.body_limit import BotChatBodyLimitMiddleware

    async def unexpected(*args):
        raise AssertionError("unauthenticated body reached receive or downstream")

    responses = []

    async def send(message):
        responses.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/bot-chat/messages", "headers": []}
    asyncio.run(BotChatBodyLimitMiddleware(unexpected)(scope, unexpected, send))
    assert responses[0]["status"] == 401



@pytest.mark.parametrize("failure", ["initialize", "unavailable", "query", "write", "none", "success"])
def test_memory_failure_is_best_effort_and_success_truthful(isolated_chat, monkeypatch, caplog, failure):
    async def model(*args, **kwargs):
        return {"role": "assistant", "content": "memory-independent answer"}

    def failed(*args, **kwargs):
        raise RuntimeError("private-token-and-path")

    if failure == "initialize":
        monkeypatch.setattr(isolated_chat, "initialize", failed)
    if failure == "unavailable":
        monkeypatch.setattr(isolated_chat, "initialize", lambda: False)
    if failure == "query":
        monkeypatch.setattr(isolated_chat, "query_memories", failed)
    if failure == "write":
        monkeypatch.setattr(isolated_chat, "add_memory", failed)
    if failure == "none":
        monkeypatch.setattr(isolated_chat, "add_memory", lambda *args, **kwargs: None)
    result = asyncio.run(chat.BotChatService(model_call=model).reply("hi", "123", "u", "player"))
    assert result["reply"] == "memory-independent answer"
    assert result["memory_saved"] is (failure in {"query", "success"})
    assert "private-token-and-path" not in caplog.text
    if failure in {"initialize", "query", "write"}:
        assert "RuntimeError" in caplog.text


def test_alias_failure_precedes_favor_mutation(isolated_chat, monkeypatch):
    async def model(*args, **kwargs):
        raise AssertionError("aliases must load before model")

    service = chat.BotChatService(model_call=model)
    monkeypatch.setattr(service, "_known_aliases", lambda *args: (_ for _ in ()).throw(RuntimeError("aliases failed")))
    with pytest.raises(RuntimeError, match="aliases failed"):
        asyncio.run(service.reply("垃圾教练", "123", "u", "player"))
    with sqlite3.connect(service.db_path) as database:
        assert database.execute("SELECT favorability FROM players").fetchall() == []
    assert isolated_chat.saved == []


def test_serialized_threshold_turns_report_one_atomic_transition(isolated_chat, monkeypatch):
    notices = []

    async def model(*args, **kwargs):
        return {"role": "assistant", "content": "训练继续"}

    async def render(self, text):
        notices.append(text)
        return ""

    monkeypatch.setattr(chat, "evaluate_favorability", lambda *args: SimpleNamespace(delta=1))
    monkeypatch.setattr(chat.BotChatService, "_render_reply_image", render)
    service = chat.BotChatService(model_call=model)
    scope = "dashboard:" + hashlib.sha256(b"123").hexdigest()
    service._get_player_data("u", scope, "player")
    with sqlite3.connect(service.db_path) as database:
        database.execute("INSERT INTO players(user_id,group_id,nickname,favorability,level) VALUES('u',?,'player',49,'青训生')", (scope,))

    async def run():
        return [await service.reply("hi", "123", "u", "player") for _ in range(2)]

    results = asyncio.run(run())
    assert sorted(item["favor"] for item in results) == [50, 51]
    assert sum("定位更新：一线队" in item for item in notices) == 1


def test_vision_failure_preserves_text_and_successful_images(isolated_chat, monkeypatch, caplog):
    seen = []

    async def describe(data):
        if data.endswith("YmFk"):
            raise RuntimeError("private-vision-secret")
        return "red board"

    async def run(request):
        seen.append(request)
        assert request.ctx.services["image_descriptions"][1] == "red board"
        return "partial vision answer"

    monkeypatch.setattr(chat, "_analyze_image_base64", describe)
    monkeypatch.setattr(chat, "run_agent_request", run)
    images = ["data:image/png;base64,YmFk", "data:image/png;base64,b2s="]
    result = asyncio.run(chat.BotChatService().reply("keep this text", "123", "u", "player", images=images))
    assert result["reply"] == "partial vision answer"
    assert seen[0].ctx.raw_message == "keep this text"
    assert "VisionUnavailable" in seen[0].ctx.image_analysis
    assert "private-vision-secret" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_image_only_total_vision_failure_never_enters_agent_or_storage(isolated_chat, monkeypatch, tmp_path):
    async def describe(data):
        raise RuntimeError("unavailable")

    async def forbidden(*args, **kwargs):
        raise AssertionError("empty image request reached Agent")

    monkeypatch.setattr(chat, "_analyze_image_base64", describe)
    monkeypatch.setattr(chat, "run_agent_request", forbidden)
    with pytest.raises(HTTPException) as failed:
        asyncio.run(chat.BotChatService().reply("", "123", "u", "player", images=["data:image/png;base64,YmFk"]))
    assert failed.value.status_code == 503
    assert "Image recognition unavailable" in failed.value.detail
    with sqlite3.connect(str(tmp_path / "chat.db")) as database:
        assert database.execute("SELECT name FROM sqlite_master WHERE name='players'").fetchall() == []


def test_stable_request_replays_answer_without_any_duplicate_turn_effects(isolated_chat, monkeypatch):
    calls = []

    async def model(*args, **kwargs):
        calls.append(True)
        return {"role": "assistant", "content": "accepted once"}

    service = chat.BotChatService(model_call=model)
    first = asyncio.run(service.reply("垃圾教练", "123", "u", "player", request_id="stable-request-1", actor_id="admin"))
    second = asyncio.run(chat.BotChatService(model_call=model).reply("垃圾教练", "123", "u", "player", request_id="stable-request-1", actor_id="admin"))
    assert second == first
    assert len(calls) == len(isolated_chat.saved) == 1
    assert first["favor"] == first["favor_delta"] < 0
    with pytest.raises(HTTPException) as conflict:
        asyncio.run(service.reply("changed", "123", "u", "player", request_id="stable-request-1", actor_id="admin"))
    assert conflict.value.status_code == 409
    assert len(calls) == 1


def test_concurrent_scope_turn_is_rejected_before_model_and_claim_can_retry(isolated_chat):
    calls = []

    async def model(*args, **kwargs):
        calls.append(True)
        entered.set()
        await release.wait()
        return {"role": "assistant", "content": "accepted"}

    service = chat.BotChatService(model_call=model)

    async def run():
        nonlocal entered, release
        entered, release = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(service.reply("first", "123", "u", "player", request_id="scope-request-1"))
        await entered.wait()
        for message, request_id in (("first", "scope-request-1"), ("second", "scope-request-2")):
            with pytest.raises(HTTPException) as rejected:
                await service.reply(message, "123", "u", "player", request_id=request_id)
            assert rejected.value.status_code == 409
        release.set()
        await first
        await service.reply("second", "123", "u", "player", request_id="scope-request-2")

    entered = release = None
    asyncio.run(run())
    assert len(calls) == len(isolated_chat.saved) == 2


def test_unknown_outcome_is_not_reexecuted(isolated_chat, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("after tool side effect")

    monkeypatch.setattr(chat, "run_agent_request", fail)
    service = chat.BotChatService()
    with pytest.raises(RuntimeError):
        asyncio.run(service.reply("hello", "123", "u", "player", request_id="unknown-request"))
    with pytest.raises(HTTPException) as rejected:
        asyncio.run(service.reply("hello", "123", "u", "player", request_id="unknown-request"))
    assert rejected.value.status_code == 409
    assert "unknown" in rejected.value.detail


def test_http_request_id_is_forwarded_and_replayed(isolated_chat, monkeypatch):
    calls = []

    async def model(*args, **kwargs):
        calls.append(True)
        return {"role": "assistant", "content": "one HTTP turn"}

    monkeypatch.setattr(chat, "call_llm_with_tools", model)
    client = TestClient(create_app())
    headers = {"Authorization": "Bearer " + create_access_token({"sub": "admin"})}
    payload = {"message": "垃圾教练", "request_id": "http-request-one"}
    first = client.post("/api/bot-chat/messages", json=payload, headers=headers)
    second = client.post("/api/bot-chat/messages", json=payload, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["data"]["request_id"] == "http-request-one"
    assert len(calls) == len(isolated_chat.saved) == 1


def test_completion_storage_failure_does_not_reapply_committed_effects(isolated_chat, monkeypatch):
    calls = []

    async def model(*args, **kwargs):
        calls.append(True)
        return {"role": "assistant", "content": "persisted effects"}

    def fail(*args):
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(chat.ChatTurnStore, "complete", fail)
    service = chat.BotChatService(model_call=model)
    for expected in (503, 409):
        with pytest.raises(HTTPException) as unavailable:
            asyncio.run(service.reply("垃圾教练", "123", "u", "player", request_id="completion-request"))
        assert unavailable.value.status_code == expected
        assert "private database path" not in unavailable.value.detail
    assert len(calls) == len(isolated_chat.saved) == 1


@pytest.mark.parametrize("cancel_twice,cleanup_failure", [(False, False), (True, False), (False, True)])
def test_cancellation_during_claim_releases_only_unstarted_request(isolated_chat, monkeypatch, cancel_twice, cleanup_failure):
    import threading

    entered = threading.Event()
    release = threading.Event()
    original = chat.ChatTurnStore.claim
    calls = []

    def slow_claim(store, *args):
        result = original(store, *args)
        entered.set()
        assert release.wait(10)
        return result

    async def model(*args, **kwargs):
        calls.append(True)
        return {"role": "assistant", "content": "unexpected"}

    monkeypatch.setattr(chat.ChatTurnStore, "claim", slow_claim)
    if cleanup_failure:
        def fail_release(*args):
            raise sqlite3.OperationalError("private storage path")

        monkeypatch.setattr(chat.ChatTurnStore, "release_unstarted", fail_release)
    service = chat.BotChatService(model_call=model)

    async def run():
        request = asyncio.create_task(service.reply("hello", "123", "u", "player", request_id="cancel-claim-request"))
        assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
        request.cancel()
        if cancel_twice:
            await asyncio.sleep(0)
            request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request

    asyncio.run(run())
    assert calls == []
    store = chat.ChatTurnStore(service.db_path)
    fingerprint = hashlib.sha256(json.dumps(["hello", "123", "u", "player", [], ""], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    scope = "dashboard:" + hashlib.sha256(b"123").hexdigest()
    if cleanup_failure:
        with pytest.raises(HTTPException) as blocked:
            store.claim("internal", "cancel-claim-request", fingerprint, scope)
        assert blocked.value.status_code == 409
    else:
        assert store.claim("internal", "cancel-claim-request", fingerprint, scope) is None


@pytest.mark.parametrize("failure", ["vision", "invalid-image", "empty", "cancel"])
def test_preflight_failure_releases_scope_before_agent_or_storage(isolated_chat, monkeypatch, failure):
    calls = []

    async def describe(images):
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "invalid-image":
            raise HTTPException(status_code=400, detail="invalid image")
        return ["[VisionUnavailable]"] if images else []

    async def model(*args, **kwargs):
        calls.append(True)
        return {"role": "assistant", "content": "retry accepted"}

    monkeypatch.setattr(chat, "_describe_images", describe)
    service = chat.BotChatService(model_call=model)
    expected = asyncio.CancelledError if failure == "cancel" else HTTPException
    with pytest.raises(expected):
        asyncio.run(service.reply("", "123", "u", "player", images=["image"] if failure != "empty" else [], request_id="preflight-request"))
    assert calls == []
    assert isolated_chat.saved == []

    async def available(images):
        return ["recognized image"]

    monkeypatch.setattr(chat, "_describe_images", available)
    asyncio.run(service.reply("hello", "123", "u", "player", request_id="following-request"))
    assert len(calls) == len(isolated_chat.saved) == 1


def test_render_uses_start_snapshot_and_raw_reply_memory_stay_unstyled(isolated_chat, monkeypatch):
    from plugins.arteta_agent import behavior_policy

    scope = "dashboard:" + hashlib.sha256(b"123").hexdigest()
    behavior_policy.set_group_policy(scope, "render.reply_body", {"color": "red"}, source="test")
    captured = []

    async def model(*args, **kwargs):
        behavior_policy.set_group_policy(scope, "render.reply_body", {"color": "blue"}, source="test")
        return {"role": "assistant", "content": "plain answer"}

    async def render(self, text):
        captured.append(text)
        return "image"

    monkeypatch.setattr(chat.BotChatService, "_render_reply_image", render)
    result = asyncio.run(chat.BotChatService(model_call=model).reply("hi", "123", "u", "player"))
    assert result["reply"] == isolated_chat.saved[0][3] == "plain answer"
    assert captured == ["[red]plain answer[/red]"]


def test_upload_admission_bounds_aggregate_and_releases_after_cancellation(isolated_chat, monkeypatch):
    from dashboard.api import body_limit

    monkeypatch.setattr(body_limit, "MAX_ACTIVE_CHAT_BODIES", 1)
    headers = [(b"authorization", ("Bearer " + create_access_token({"sub": "admin"})).encode())]
    scope = {"type": "http", "method": "POST", "path": "/api/bot-chat/messages", "headers": headers}
    responses = []

    async def send(message):
        responses.append(message)

    async def downstream(scope, receive, send):
        await receive()
        entered.set()
        await asyncio.Future()

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def run():
        nonlocal entered
        entered = asyncio.Event()
        middleware = body_limit.BotChatBodyLimitMiddleware(downstream)
        first = asyncio.create_task(middleware(scope, receive, send))
        await entered.wait()
        await middleware(scope, receive, send)
        assert responses[0]["status"] == 503
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert body_limit._ACTIVE_CHAT_BODIES == 0

    entered = None
    asyncio.run(run())


def test_body_budget_covers_json_unicode_escapes_for_all_fields():
    payload = {"message": "😀" * 32000, "quoted_text": "😀" * 32000,
               "group_id": "😀" * 128, "user_id": "😀" * 128, "nickname": "😀" * 128,
               "request_id": "x" * 128,
               "images": ["data:image/png;base64," + "A" * chat.MAX_IMAGE_ENCODED_BYTES] * 4}
    assert len(json.dumps(payload, ensure_ascii=True).encode("ascii")) <= chat.MAX_BOT_CHAT_BODY_BYTES


def test_cancelled_upload_holds_admission_until_blocked_spool_write_finishes(isolated_chat, monkeypatch):
    import threading
    from dashboard.api import body_limit

    original = body_limit.tempfile.TemporaryFile
    entered = threading.Event()
    release = threading.Event()
    closed = []

    class SlowSpool:
        def __init__(self):
            self.stream = original()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(True)
            self.stream.close()

        def write(self, content):
            entered.set()
            assert release.wait(10)
            assert not self.stream.closed
            return self.stream.write(content)

    monkeypatch.setattr(body_limit.tempfile, "TemporaryFile", SlowSpool)
    scope = {"type": "http", "method": "POST", "path": "/api/bot-chat/messages",
             "headers": [(b"authorization", ("Bearer " + create_access_token({"sub": "admin"})).encode())]}

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def unexpected(*args):
        pytest.fail("cancelled upload reached downstream")

    async def run():
        task = asyncio.create_task(body_limit.BotChatBodyLimitMiddleware(unexpected)(scope, receive, unexpected))
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0.02)
            assert body_limit._ACTIVE_CHAT_BODIES == 1
            assert not closed
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert body_limit._ACTIVE_CHAT_BODIES == 0
        assert closed == [True]

    asyncio.run(run())


def test_unique_artifact_writers_and_scoped_delivery_under_frozen_time(isolated_chat, monkeypatch, tmp_path):
    from plugins.arteta_agent.tools import image, render, link_analysis
    from plugins.arteta_agent.response.artifacts import AGENT_ARTIFACT_DIR

    assert AGENT_ARTIFACT_DIR == Path(chat.REPO_ROOT) / "artifacts" / "agent_tools"
    assert Path(image.ARTIFACT_DIR) == Path(render.ARTIFACT_DIR) == AGENT_ARTIFACT_DIR
    assert Path(link_analysis.SNAPSHOT_DIR).parent == AGENT_ARTIFACT_DIR
    root = tmp_path / "artifacts" / "agent_tools"
    monkeypatch.setattr(chat, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(chat.agent_artifacts, "AGENT_ARTIFACT_DIR", root)
    monkeypatch.setattr(image, "ARTIFACT_DIR", str(root))
    monkeypatch.setattr(render, "ARTIFACT_DIR", str(root))
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(root / "link_snapshots"))
    monkeypatch.setattr(chat.time, "time", lambda: 1000)
    monkeypatch.chdir(tmp_path)
    pngs = [b"\x89PNG\r\n\x1a\nfirst", b"\x89PNG\r\n\x1a\nsecond"]
    for writer in (image._write_image, lambda content: render._write_artifact("render", content)):
        with ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(writer, pngs))
        assert len(set(paths)) == 2
        assert [Path(path).read_bytes() for path in paths] == pngs
        assert all(Path(path).is_absolute() for path in paths)
        service = chat.BotChatService()
        for index, path in enumerate(paths):
            ctx = simulation(request_id="request-" + str(index))
            ctx.extra["trusted_artifacts"] = [{"marker": "[RenderedImage: {}]".format(path), "group_id": ctx.group_id, "user_id": ctx.user_id, "request_id": ctx.request_id}]
            assert service._artifacts(ctx)[0]["data_url"].endswith(base64.b64encode(pngs[index]).decode("ascii"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(lambda value: link_analysis._write_snapshot({"text": value}, "https://example.org"), ["first", "second"]))
    assert len(set(paths)) == 2
    assert "first" in Path(paths[0]).read_text(encoding="utf-8")
    assert "second" in Path(paths[1]).read_text(encoding="utf-8")
    async def screenshot(url):
        return pngs[int(url[-1])]

    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", screenshot)

    async def snapshots():
        return await asyncio.gather(*[link_analysis._write_snapshot_image({"url": "https://example.org/" + str(index)}, "https://example.org") for index in range(2)])

    paths = asyncio.run(snapshots())
    assert len(set(paths)) == 2
    assert [Path(path).read_bytes() for path in paths] == pngs


def test_all_live_inventory_sources_exclude_simulations_without_deleting(isolated_chat):
    from dashboard.api.services.sqlite_service import SQLiteService

    service = chat.BotChatService()
    service._ensure_db()
    with sqlite3.connect(service.db_path) as database:
        database.execute("CREATE TABLE messages(group_id TEXT,user_id TEXT,message TEXT,timestamp INTEGER)")
        database.execute("CREATE TABLE daily_messages(group_id TEXT,user_id TEXT,nickname TEXT,message TEXT,timestamp INTEGER)")
        database.execute("CREATE TABLE member_relations(group_id TEXT,user_id TEXT,target_user_id TEXT)")
        for scope in ("123", "dashboard:simulation"):
            database.execute("INSERT INTO players(user_id,group_id,nickname) VALUES('p',?,'p')", (scope,))
            database.execute("INSERT INTO messages VALUES(?,'m','hi',1)", (scope,))
            database.execute("INSERT INTO daily_messages VALUES(?,'d','d','hi',1)", (scope,))
            database.execute("INSERT INTO nicknames(user_id,group_id,nickname) VALUES('n',?,'n')", (scope,))
            database.execute("INSERT INTO member_relations VALUES(?,'actor','target')", (scope,))
    inventory = SQLiteService(service.db_path)
    assert {item["group_id"] for item in inventory.list_groups()} == {"123"}
    assert {item["user_id"] for item in inventory.list_users("123")} == {"p", "m", "d", "n", "actor", "target"}
    assert inventory.list_users("dashboard:simulation") == []
    with sqlite3.connect(service.db_path) as database:
        assert database.execute("SELECT COUNT(*) FROM players WHERE group_id='dashboard:simulation'").fetchone()[0] == 1


def test_audit_failure_after_success_preserves_answer_and_single_mutation(isolated_chat, monkeypatch, caplog):
    from dashboard.api.routers import bot_chat

    async def model(*args, **kwargs):
        return {"role": "assistant", "content": "accepted answer"}

    def failed(*args, **kwargs):
        raise RuntimeError("private-audit-path")

    monkeypatch.setattr(chat, "call_llm_with_tools", model)
    monkeypatch.setattr(bot_chat.AuditService, "record", failed)
    response = TestClient(create_app()).post("/api/bot-chat/messages", json={"message": "hi"}, headers={"Authorization": "Bearer " + create_access_token({"sub": "admin"})})
    assert response.status_code == 200
    assert response.json()["data"]["reply"] == "accepted answer"
    assert response.json()["data"]["audit_status"] == "failed"
    assert len(isolated_chat.saved) == 1
    assert "private-audit-path" not in caplog.text

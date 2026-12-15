import ast
import asyncio
import base64
import io
import importlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from datetime import date, datetime
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import mock_open, patch

import aiosqlite
import pytest
from hypothesis import given, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from PIL import Image

from plugins.arteta_agent import behavior_policy
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.emoji.gate import decide_emoji_gate
from plugins.arteta_agent.emoji.models import EmojiGateContext
from plugins.arteta_agent.planning.plan_builder import build_plan
from plugins.arteta_agent.progress.reporter import DebugProgressReporter, ProgressReporterConfig
from plugins.arteta_agent.registry import ToolSpec, parse_and_validate_arguments
from plugins.arteta_agent.response.composer import compose_final_response
from plugins.arteta_agent.response.style import detect_response_style_profile
from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
from plugins.arteta_agent.routing.heuristic_router import route_message
from plugins.arteta_agent.tools.web.parsers.bing import _normalize_bing_href, _parse_bing_html
from plugins.arteta_agent.tools.web.security import _safe_url
from plugins.arteta_vision import _normalize_image_data_url
from tools.bridge_env import _load_env_file
from test_arteta_memory import load_arteta_memory_module


ROOT = Path(__file__).resolve().parents[1]


def selected_functions(relative_path, names, namespace):
    tree = ast.parse((ROOT / relative_path).read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    assert {node.name for node in functions} == set(names)
    for node in functions:
        node.decorator_list = []
    exec(compile(ast.Module(body=functions, type_ignores=[]), relative_path, "exec"), namespace)
    return namespace


@given(path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/-_", min_size=1))
def test_bing_redirect_roundtrip_preserves_public_result(path):
    target = "https://example.com/" + path
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    redirect = "https://www.bing.com/ck/a?u=a1" + encoded
    assert _normalize_bing_href(redirect) == target
    html = '<li class="b_algo"><h2><a href="{0}">Title</a></h2><p>Source</p></li>'.format(redirect)
    results = _parse_bing_html(html + html, 5)
    assert [result["href"] for result in results] == [target]


@given(address=st.sampled_from(["127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "[::1]"]))
def test_bing_redirect_cannot_introduce_private_result(address):
    encoded = base64.urlsafe_b64encode(("http://" + address).encode()).decode()
    redirect = "https://www.bing.com/ck/a?u=a1" + encoded
    html = '<li class="b_algo"><h2><a href="{0}">Private</a></h2></li>'.format(redirect)
    assert _parse_bing_html(html, 5) == []
    assert _safe_url("http://" + address) == ""


@given(
    question=st.sampled_from(["萨卡怎么没上", "阿森纳下一场踢谁", "阿森纳想买谁", "阿森纳最近一场比分"]),
    available=st.sets(st.sampled_from(["web_search", "grok_search", "verify_recent_claim"]), min_size=1),
)
def test_current_football_fact_always_has_available_verification(question, available):
    ctx = ToolContext(bot=None, event=None, user_id="u", group_id="g", raw_message=question)
    route = route_message([{"role": "user", "content": question}], ctx)
    plan = build_plan(route, ctx, is_tool_available=lambda name: name in available)
    assert plan.constraints.get("current_information_required") is True
    assert plan.required_tools
    assert all(tool.name in available for tool in plan.required_tools)


@given(home=st.integers(0, 20), away=st.integers(0, 20))
def test_result_announcement_does_not_become_a_forced_lookup(home, away):
    text = "阿森纳上一场比分{0}-{1}".format(home, away)
    ctx = ToolContext(bot=None, event=None, user_id="u", group_id="g", raw_message=text)
    route = route_message([{"role": "user", "content": text}], ctx)
    assert route.freshness.mode != "required"


@given(body=st.text(), trace=st.dictionaries(st.text(), st.text(), max_size=5))
def test_normal_composition_does_not_add_trace_to_body(body, trace):
    assert compose_final_response(body, trace=trace) == body


@given(body=st.text(min_size=1), tag=st.sampled_from(["red", "blue", "bold", "large", "scale=5", "color=#ff0000"]))
def test_rich_style_reply_requires_image_transport(body, tag):
    decision = choose_reply_transport("[{0}]{1}".format(tag, body))
    assert decision.mode == "image"


@given(body=st.text(min_size=1), artifact=st.booleans())
def test_explicit_image_or_image_artifact_never_selects_text(body, artifact):
    assert choose_reply_transport(body, has_image_artifact=artifact, user_requested_image=not artifact).mode == "image"


@given(
    user=st.sampled_from(["你好", "早上好", "在吗", "谢谢", "好的"]),
    answer=st.sampled_from(["你好。", "我在。", "收到。", "不客气。"]),
    group=st.text(),
)
def test_neutral_chat_never_forces_mood_emoji(user, answer, group):
    context = EmojiGateContext(
        user_text=user, assistant_text=answer, group_id=group,
        profile=detect_response_style_profile(user), has_assets=True,
    )
    assert not decide_emoji_gate(context).should_send


@given(short_side=st.integers(1, 8), long_side=st.integers(2049, 5000), vertical=st.booleans())
def test_vision_downscale_keeps_both_dimensions_positive(short_side, long_side, vertical):
    size = (short_side, long_side) if vertical else (long_side, short_side)
    original = Image.new("RGB", size)
    buffer = io.BytesIO()
    original.save(buffer, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    normalized = _normalize_image_data_url(data_url)
    resized = Image.open(io.BytesIO(base64.b64decode(normalized.split(",", 1)[1])))
    assert min(resized.size) >= 1
    assert max(resized.size) <= 2048


@given(
    value=st.text(alphabet="abc XYZ中='\"", max_size=60),
    existing=st.one_of(st.none(), st.text(alphabet=st.characters(blacklist_characters="\x00"), max_size=30)),
    quote=st.sampled_from(["", "'", '"']),
)
def test_bridge_env_loader_preserves_existing_values(value, existing, quote):
    key = "ARTETA_PROPERTY_ENV_VALUE"
    with tempfile.TemporaryDirectory(prefix="arteta-env-property-") as directory, patch.dict(os.environ):
        os.environ.pop(key, None)
        if existing is not None:
            os.environ[key] = existing
        path = Path(directory) / ".env"
        path.write_text(key + "=" + quote + value + quote + "\n", encoding="utf-8")
        _load_env_file(str(path))
        parsed = (quote + value + quote).strip()
        if len(parsed) >= 2 and parsed[0] == parsed[-1] and parsed[0] in {"'", '"'}:
            parsed = parsed[1:-1]
        assert os.environ[key] == (existing if existing is not None else parsed)


@given(
    groups=st.lists(st.integers(1, 100), min_size=1, max_size=6, unique=True),
    manual=st.booleans(), fallback=st.booleans(),
    body=st.text(alphabet="abc中文 *\n", min_size=1, max_size=200),
)
def test_weekly_publish_targets_and_text_fallback(groups, manual, fallback, body):
    from plugins import arteta_reports as reports
    from nonebot.adapters.onebot.v11 import MessageSegment

    sent = []
    queried = []

    class Bot:
        async def call_api(self, name, **kwargs):
            if name == "get_group_list":
                queried.append(name)
                return [{"group_id": group} for group in groups]
            sent.append(kwargs)

    async def cream(sender, text, can_send):
        if await can_send():
            await sender(MessageSegment.image(b"image"))
        return await can_send()

    namespace = selected_functions("plugins/arteta_weekly.py", ["publish_to_groups"], {
        "nonebot": SimpleNamespace(get_bots=lambda: {"bot": Bot()}),
        "date": date, "logger": logging.getLogger("weekly-property"),
        "reports": reports, "is_bot_enabled": lambda: True,
    })
    targets = [groups[0]] if manual else None
    event = SimpleNamespace(group_id=groups[0], user_id="admin", sender=SimpleNamespace(user_id="admin"))
    ctx = ToolContext(bot=Bot(), event=event, group_id=str(groups[0]), user_id="admin", is_admin=True) if manual else None
    delivery = None if fallback else SimpleNamespace(send_cream_reply=cream)
    with patch.dict(sys.modules, {"plugins.arteta_reply_delivery": delivery}), \
            patch.object(reports, "is_bot_enabled", return_value=True), \
            patch.object(reports, "report_settings", return_value={"subscribed": True, "draft_only": False}):
        asyncio.run(namespace["publish_to_groups"](body, group_ids=targets, ctx=ctx))
    expected = targets if manual else groups
    assert list(dict.fromkeys(message["group_id"] for message in sent)) == expected
    assert len(queried) == (0 if manual else 1)
    for group in expected:
        messages = [entry["message"] for entry in sent if entry["group_id"] == group]
        if fallback:
            assert "".join(message.data["text"] for message in messages) == reports.format_report("weekly", body)
        else:
            assert len(messages) == 1
            assert all(message.type == "image" for message in messages)


@given(group=st.integers(1, 100000), authorized=st.booleans())
def test_manual_weekly_handler_can_only_publish_to_the_requesting_group(group, authorized):
    from plugins import arteta_reports as reports

    class Finished(Exception):
        pass

    published = []

    async def no_op(*args, **kwargs):
        return None

    async def finish(message):
        raise Finished()

    async def report(group_id):
        return reports.ReportDraft("report", datetime.now())

    async def publish(body, group_ids=None, ctx=None, **kwargs):
        assert ctx is not None and ctx.event is event and ctx.is_admin
        assert ctx.group_id == str(group) and ctx.user_id == "admin"
        published.append((body, group_ids))
        return 1

    namespace = selected_functions("plugins/arteta_weekly.py", ["handle_weekly_manual"], {
        "Bot": object, "GroupMessageEvent": object, "ADMIN_QQ": "admin",
        "weekly_cmd": SimpleNamespace(send=no_op, finish=finish),
        "generate_weekly_draft": report, "publish_to_groups": publish,
        "CommandArg": lambda: None, "reports": reports, "is_bot_enabled": lambda: True,
        "WeeklyKnowledgePublication": lambda draft: SimpleNamespace(failed=False),
    })
    user = "admin" if authorized else "other"
    event = SimpleNamespace(group_id=group, get_user_id=lambda: user, user_id=user,
                            sender=SimpleNamespace(user_id=user))
    with patch.object(reports, "is_bot_enabled", return_value=True), pytest.raises(Finished):
        asyncio.run(namespace["handle_weekly_manual"](None, event, SimpleNamespace(extract_plain_text=lambda: "")))
    assert published == ([("report", [str(group)])] if authorized else [])


@given(text=st.text(min_size=1), command=st.sampled_from(["", "/周报 ", "/日报 ", "A ", "塔子 "]))
def test_daily_recorder_keeps_command_and_regular_messages(text, command):
    payload = command + text
    with tempfile.TemporaryDirectory(prefix="arteta-daily-property-") as directory:
        db_path = str(Path(directory) / "daily.db")
        event = SimpleNamespace(
            get_message=lambda: SimpleNamespace(extract_plain_text=lambda: payload),
            get_user_id=lambda: "user", group_id=123,
            sender=SimpleNamespace(card="card", nickname="nickname"),
        )
        namespace = selected_functions("plugins/arteta_daily.py", ["init_db", "record_message"], {
            "sqlite3": sqlite3, "aiosqlite": aiosqlite, "DB_PATH": db_path, "time": time,
            "Bot": object, "GroupMessageEvent": object, "logger": logging.getLogger("daily-property"),
        })
        namespace["init_db"]()
        asyncio.run(namespace["record_message"](None, event))
        with closing(sqlite3.connect(db_path)) as connection:
            rows = connection.execute("SELECT message, group_id FROM daily_messages").fetchall()
        assert rows == ([(payload.strip(), "123")] if payload.strip() else [])


@given(group=st.integers(1, 100000), body=st.text(alphabet="abc中文 ", min_size=1, max_size=100),
       fallback=st.booleans())
def test_manual_daily_summary_sends_one_result_without_redundant_text(group, body, fallback):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins import arteta_reports as reports

    class Finished(Exception):
        pass

    sent = []
    finishes = []

    async def finish(message=None):
        finishes.append(message)
        raise Finished()

    async def send(name, **kwargs):
        assert name == "send_group_msg"
        sent.append(kwargs)

    async def generate(messages):
        return body

    async def cream(sender, text, can_send):
        assert await can_send()
        await sender(MessageSegment.image(b"image"))
        return True

    with tempfile.TemporaryDirectory(prefix="arteta-summary-property-") as directory:
        db_path = str(Path(directory) / "daily.db")
        namespace = selected_functions("plugins/arteta_daily.py", [
            "init_db", "generate_daily_draft", "handle_manual_summary",
        ], {
            "sqlite3": sqlite3, "aiosqlite": aiosqlite, "DB_PATH": db_path,
            "datetime": datetime, "ADMIN_QQ": "admin", "Bot": object,
            "GroupMessageEvent": object, "generate_summary": generate, "CommandArg": lambda: None,
            "manual_cmd": SimpleNamespace(finish=finish), "is_bot_enabled": lambda: True,
            "reports": reports,
        })
        namespace["init_db"]()
        with closing(sqlite3.connect(db_path)) as connection:
            connection.execute(
                "INSERT INTO daily_messages (user_id, group_id, nickname, message, timestamp) VALUES (?, ?, ?, ?, ?)",
                ("user", str(group), "user", "hello", int(time.time())),
            )
            connection.commit()
        event = SimpleNamespace(group_id=group, user_id="admin", get_user_id=lambda: "admin",
                                sender=SimpleNamespace(user_id="admin"))
        delivery = None if fallback else SimpleNamespace(send_cream_reply=cream)
        with patch.dict(os.environ, {"ARTETA_DB_PATH": db_path}), \
                patch.dict(sys.modules, {"plugins.arteta_reply_delivery": delivery}), \
                patch.object(reports, "is_bot_enabled", return_value=True), pytest.raises(Finished):
            asyncio.run(namespace["handle_manual_summary"](SimpleNamespace(call_api=send), event,
                                                            SimpleNamespace(extract_plain_text=lambda: "")))
        assert finishes == ["日报已发布到本群。"]
        assert len(sent) == 1
        assert sent[0]["group_id"] == group
        assert sent[0]["message"].type == ("text" if fallback else "image")


@given(token=st.text(alphabet="abcXYZ012", min_size=1, max_size=30))
def test_offline_web_verifier_ignores_and_restores_configured_providers(token):
    from tools import verify_features
    from plugins.arteta_agent.tools import web_access

    values = {
        "ARTETA_GROKSEARCH_API_URL": "https://configured.invalid",
        "ARTETA_GROKSEARCH_API_KEY": token, "ARTETA_GROKSEARCH_MODEL": token,
        "ARTETA_X_FETCH_API_URL": "https://configured.invalid",
        "ARTETA_X_FETCH_API_KEY": token,
    }

    def forbidden_network():
        raise AssertionError("offline verifier attempted network access")

    with patch.dict(os.environ, values), patch.object(verify_features, "import_module", importlib.import_module), patch.object(web_access, "get_shared_async_client", forbidden_network):
        result = verify_features.agent_registry_web_access_offline(SimpleNamespace())
        assert result.status == "passed", result
        assert all(os.environ[key] == value for key, value in values.items())


@given(body=st.text(alphabet="abc中文 \n", min_size=1, max_size=1000), browser_fails=st.booleans())
def test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image(body, browser_fails):
    sent = []
    rendered = []

    async def send(event, message):
        sent.append(message)

    async def render_html(text, **kwargs):
        rendered.append("cream_html")
        if browser_fails:
            raise RuntimeError("browser unavailable")
        return b"image"

    def render_fallback(text):
        rendered.append("cream_pil")
        return b"image"

    def forbidden_legacy(text):
        raise AssertionError("old tactical board must not render normal replies")

    namespace = selected_functions("plugins/arteta_chat.py", ["send_agent_answer_message"], {
        "asyncio": asyncio,
        "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision,
        "needs_html_render": lambda text: False,
        "html_to_image": render_html,
        "style_tags_to_html": lambda text: text,
        "text_to_reply_bubble": render_fallback,
        "text_to_tactical_board": forbidden_legacy,
        "open": mock_open(),
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data)),
    })
    result = asyncio.run(namespace["send_agent_answer_message"](SimpleNamespace(send=send), None, body, []))
    assert result.mode == "image"
    assert sent == [("image", b"image")]
    assert rendered == (["cream_html", "cream_pil"] if browser_fails else ["cream_html"])


@given(actions=st.lists(st.sampled_from(["get", "close"]), min_size=1, max_size=30))
def test_shared_http_client_is_lazy_reused_and_closed_once(actions):
    from plugins.arteta_agent.providers import http_client

    created = []

    class Client:
        closed = 0

        async def aclose(self):
            self.closed += 1

    def factory():
        client = Client()
        created.append(client)
        return client

    async def run():
        active = None
        for action in actions:
            if action == "get":
                client = http_client.get_shared_async_client()
                if active is not None:
                    assert client is active
                active = client
            else:
                count = len(created)
                await http_client.close_shared_async_client()
                assert len(created) == count
                if active is not None:
                    assert active.closed == 1
                active = None
        await http_client.close_shared_async_client()
        assert all(client.closed == 1 for client in created)

    with patch.object(http_client, "_shared_async_client", None), patch.object(http_client, "_shared_async_client_factory", factory):
        asyncio.run(run())


@given(missing=st.sets(st.sampled_from([
    "connect", "DatabaseError", "Error", "IntegrityError", "NotSupportedError",
    "OperationalError", "ProgrammingError", "Row", "Warning", "sqlite_version_info",
])))
def test_sqlite_monkey_patch_requires_a_complete_provider(missing):
    provider = types.ModuleType("pysqlite3")
    for name in (
        "connect", "DatabaseError", "Error", "IntegrityError", "NotSupportedError",
        "OperationalError", "ProgrammingError", "Row", "Warning", "sqlite_version_info",
    ):
        if name not in missing:
            setattr(provider, name, getattr(sqlite3, name))
    with patch.dict(sys.modules, {"pysqlite3": provider, "sqlite3": sqlite3}):
        load_arteta_memory_module()
        assert sys.modules["sqlite3"] is (sqlite3 if missing else provider)


@given(ids=st.lists(st.integers(1, 100000), min_size=1, max_size=10, unique=True),
       fail_mask=st.lists(st.booleans(), min_size=1, max_size=10))
def test_progress_recall_retries_failures_without_recalling_successes_twice(ids, fail_mask):
    attempts = []
    failed_once = set()
    failing = {message_id for index, message_id in enumerate(ids) if fail_mask[index % len(fail_mask)]}

    async def recall(message_id):
        attempts.append(message_id)
        if message_id in failing and message_id not in failed_once:
            failed_once.add(message_id)
            raise RuntimeError("recall failed")

    async def run():
        reporter = DebugProgressReporter(
            send_message=lambda text: None, recall_message=recall,
            config=ProgressReporterConfig(recall_timeout_seconds=1),
        )
        for message_id in ids:
            reporter._record_message_id({"message_id": message_id})
        first = await reporter.recall_sent_messages()
        second = await reporter.recall_sent_messages()
        third = await reporter.recall_sent_messages()
        assert first.succeeded + first.failed == len(ids)
        assert second.attempted == len(set(ids) & failing)
        assert second.failed == third.attempted == 0

    asyncio.run(run())
    assert attempts == ids + [message_id for message_id in ids if message_id in failing]


@given(ttl=st.integers(1, 20), consumers=st.integers(1, 6))
def test_concurrent_policy_consumption_is_serializable(ttl, consumers):
    with tempfile.TemporaryDirectory(prefix="arteta-policy-concurrency-") as directory, patch.dict(os.environ, {
        "ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH": str(Path(directory) / "policy.db"),
        "ARTETA_AGENT_BEHAVIOR_POLICY_PATH": str(Path(directory) / "missing.json"),
    }):
        behavior_policy.set_group_policy("g", "emoji.enabled", False, ttl_turns=ttl)
        behavior_policy.set_group_policy("other", "emoji.enabled", True)
        with ThreadPoolExecutor(max_workers=consumers) as pool:
            list(pool.map(lambda _: behavior_policy.consume_group_policy_turn("g"), range(consumers)))
        result = behavior_policy.get_group_policy("g", "emoji.enabled")
        assert result.get("ttl_turns", 0) == max(0, ttl - consumers)
        assert behavior_policy.get_group_policy("other", "emoji.enabled")["value"] is True


@given(content=st.text(), topic=st.text())
def test_knowledge_personality_material_remains_optional(content, topic):
    namespace = selected_functions("plugins/arteta_agent/tools/football.py", ["get_football_knowledge"], {
        "ToolContext": ToolContext, "query_knowledge": lambda topic, max_chars: content,
    })
    result = namespace["get_football_knowledge"](None, topic)
    if content.strip():
        assert result.endswith(content)
        assert all(marker in result for marker in ("可选素材", "不要逐字复述", "近期已使用则跳过", "解释用户问题"))
    else:
        assert result == content


@given(
    bbc=st.lists(st.tuples(st.text(min_size=1, max_size=40), st.text()), max_size=5),
    sky=st.lists(st.tuples(st.text(min_size=1, max_size=40), st.text()), max_size=5),
    guardian=st.lists(st.tuples(st.text(min_size=1, max_size=40), st.text()), max_size=5),
    failed=st.integers(0, 3),
)
def test_weekly_sources_merge_deduplicates_and_survives_one_source_failure(bbc, sky, guardian, failed):
    async def fetch(index):
        if failed == index + 1:
            raise RuntimeError("source unavailable")
        return [bbc, sky, guardian][index]

    namespace = selected_functions("plugins/arteta_weekly.py", ["fetch_arsenal_news"], {
        "asyncio": asyncio, "logger": logging.getLogger("weekly-merge-property"),
        "fetch_bbc_news": lambda: fetch(0), "fetch_sky_news": lambda: fetch(1),
        "fetch_guardian_news": lambda: fetch(2),
    })
    expected = {}
    for index, articles in enumerate([bbc, sky, guardian]):
        if failed != index + 1:
            for title, url in articles:
                expected.setdefault(title[:20], (title, url))
    result = asyncio.run(namespace["fetch_arsenal_news"]())
    assert result == sorted(expected.values(), key=lambda article: len(article[0]), reverse=True)[:8]


@given(parts=st.lists(st.sampled_from(["[red]", "[/red]", "[blue]", "[/blue]", "abc", "\n"]), max_size=30))
def test_weekly_color_markers_are_balanced_on_each_line(parts):
    namespace = selected_functions("plugins/arteta_weekly.py", ["_clean_color_tags"], {"re": re})
    result = namespace["_clean_color_tags"]("".join(parts))
    assert namespace["_clean_color_tags"](result) == result
    for line in result.split("\n"):
        for tag in ("red", "blue"):
            depth = 0
            for marker in re.findall(r"\[/?{0}\]".format(tag), line):
                depth += -1 if marker.startswith("[/") else 1
                assert depth >= 0
            assert depth == 0


@given(text=st.text(), timeout=st.booleans(), enabled=st.booleans())
def test_legacy_news_search_enforces_timeout_and_handles_unavailable_sources(text, timeout, enabled):
    timeouts = []

    class DDGS:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, *args, **kwargs):
            return [{"title": "title", "body": "body"}]

    def execute(pool, function):
        future = asyncio.get_running_loop().create_future()
        future.set_result(function())
        return future

    async def wait_for(future, timeout):
        timeouts.append(timeout)
        if timeout_flag:
            future.cancel()
            raise asyncio.TimeoutError()
        return await future

    timeout_flag = timeout
    namespace = selected_functions("plugins/arteta_tools.py", ["_search_news"], {
        "HAS_WEB_SEARCH": enabled, "asyncio": SimpleNamespace(
            wait_for=wait_for, TimeoutError=asyncio.TimeoutError,
            get_event_loop=lambda: SimpleNamespace(run_in_executor=execute),
        ),
    })
    with patch.dict(sys.modules, {"duckduckgo_search": SimpleNamespace(DDGS=DDGS)}):
        result = asyncio.run(namespace["_search_news"](text))
    if not enabled or not text:
        assert timeouts == []
        assert result == "搜索功能不可用或关键词为空。"
    else:
        assert timeouts == [5.0]
        assert result == ("[搜索超时]" if timeout else "• title：body")


@given(text=st.text(), value=st.booleans(), scale=st.floats(min_value=.1, max_value=10, allow_nan=False))
def test_verifier_schemas_accept_the_arguments_used_by_smoke_tools(text, value, scale):
    from tools.verify_features import (
        MEMORY_PREFERENCE_VERIFY_SCHEMA, UI_PREFERENCE_VERIFY_SCHEMA, VERIFY_RECENT_CLAIM_VERIFY_SCHEMA,
    )

    for schema, arguments in (
        (MEMORY_PREFERENCE_VERIFY_SCHEMA, {"memory": text}),
        (UI_PREFERENCE_VERIFY_SCHEMA, {"target": text, "bold": value, "font_scale": scale}),
        (VERIFY_RECENT_CLAIM_VERIFY_SCHEMA, {"claim": text, "preferred_sources": text, "max_results": 3}),
    ):
        spec = ToolSpec("verify", "verify", schema, lambda **kwargs: "")
        assert parse_and_validate_arguments(spec, json.dumps(arguments)) == arguments


@given(source=st.sampled_from(["bot.py", "plugins/arteta_chat.py"]), message=st.text())
def test_logger_is_explicitly_imported_and_declared_as_a_dependency(source, message):
    tree = ast.parse((ROOT / source).read_text(encoding="utf-8"))
    imports = [
        node for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "loguru"
        and any(name.name == "logger" for name in node.names)
    ]
    assert imports
    received = []
    stub = SimpleNamespace(logger=SimpleNamespace(info=lambda value: received.append(value)))
    namespace = {}
    with patch.dict(sys.modules, {"loguru": stub}):
        exec(compile(ast.Module(body=imports, type_ignores=[]), source, "exec"), namespace)
        namespace["logger"].info(message)
    assert received == [message]
    dependency_list = re.search(r"^dependencies\s*=\s*(\[.*?^\])", (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.S | re.M)
    assert "loguru" in ast.literal_eval(dependency_list.group(1))


@given(group=st.integers(1, 1000), actions=st.lists(st.booleans(), min_size=1, max_size=30))
def test_mute_toggle_removes_stale_keys_and_preserves_other_groups(group, actions):
    class Finished(Exception):
        pass

    async def finish(message):
        raise Finished()

    muted = {"other": True}
    namespace = selected_functions("plugins/arteta_mute.py", ["is_muted", "handle_mute", "handle_unmute"], {
        "GroupMessageEvent": object, "muted_groups": muted,
        "mute_cmd": SimpleNamespace(finish=finish), "unmute_cmd": SimpleNamespace(finish=finish),
        "logger": logging.getLogger("mute-property"),
    })
    for should_mute in actions:
        handler = namespace["handle_mute" if should_mute else "handle_unmute"]
        try:
            asyncio.run(handler(SimpleNamespace(group_id=group)))
        except Finished:
            pass
        assert namespace["is_muted"](str(group)) == should_mute
        assert (str(group) in muted) == should_mute
        assert muted["other"] is True


class PolicyTurnsMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.directory = tempfile.TemporaryDirectory(prefix="arteta-policy-property-")
        root = Path(self.directory.name)
        self.environment = patch.dict(os.environ, {
            "ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH": str(root / "policy.db"),
            "ARTETA_AGENT_BEHAVIOR_POLICY_PATH": str(root / "missing.json"),
        })
        self.environment.start()
        self.expected = {}

    @rule(group=st.integers(0, 2), ttl=st.one_of(st.none(), st.integers(1, 8)), value=st.booleans())
    def set_policy(self, group, ttl, value):
        behavior_policy.set_group_policy(str(group), "emoji.enabled", value, ttl_turns=ttl)
        self.expected[group] = (ttl, value)

    @rule(group=st.integers(0, 2))
    def consume(self, group):
        behavior_policy.consume_group_policy_turn(str(group))
        if group in self.expected:
            ttl, value = self.expected[group]
            if ttl == 1:
                del self.expected[group]
            elif ttl is not None:
                self.expected[group] = (ttl - 1, value)

    @invariant()
    def sqlite_matches_reference_model(self):
        for group in range(3):
            actual = behavior_policy.get_group_policy(str(group), "emoji.enabled")
            if group not in self.expected:
                assert actual == {}
            else:
                ttl, value = self.expected[group]
                assert actual["value"] == value
                assert actual.get("ttl_turns") == ttl

    def teardown(self):
        self.environment.stop()
        self.directory.cleanup()


TestPolicyTurns = PolicyTurnsMachine.TestCase


@given(expired=st.text(alphabet="abcXYZ012_-", min_size=1, max_size=20),
       fresh=st.text(alphabet="defUVW345_-", min_size=1, max_size=20))
def test_dashboard_login_and_config_recovery_with_generated_tokens(expired, fresh):
    web_root = ROOT / "dashboard" / "web"
    if not shutil.which("node") or not (web_root / "node_modules" / "esbuild").exists():
        pytest.skip("Node and dashboard node_modules are required for frontend runtime checks")
    tree = ast.parse((ROOT / "tests/dashboard/test_dashboard_frontend_runtime.py").read_text(encoding="utf-8"))
    script = next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "RUNTIME_CHECK" for target in node.targets
        )
    )
    script = script.replace("'expired-token'", json.dumps(expired)).replace("'fresh-token'", json.dumps("fresh-" + fresh))
    result = subprocess.run(["node", "-e", script], cwd=str(web_root), capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@given(secret=st.text(), key=st.sampled_from(["api_key", "VISION_API_KEY", "auth_token", "secret", "password"]))
def test_log_sanitization_masks_repr_and_json_quoted_secrets(secret, key):
    source = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    pattern = next(node for node in source.body if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "_SECRET_LOG_KEY_RE" for target in node.targets
    ))
    namespace = {"re": re}
    exec(compile(ast.Module(body=[pattern], type_ignores=[]), "bot.py", "exec"), namespace)
    selected_functions("bot.py", ["sanitize_log_message"], namespace)
    value = {key: secret, "public": "visible"}
    repr_result = ast.literal_eval(namespace["sanitize_log_message"](repr(value)))
    json_result = json.loads(namespace["sanitize_log_message"](json.dumps(value)))
    assert repr_result == json_result == {key: "<masked>", "public": "visible"}


@given(model=st.text(min_size=1), timeout=st.floats(1, 180, allow_nan=False), failure=st.booleans())
def test_vision_configured_provider_priority_and_timeout(model, timeout, failure):
    from plugins import arteta_vision as vision

    calls = []

    async def call(url, key, chosen_model, data_url, chosen_timeout):
        calls.append((url, chosen_model, chosen_timeout))
        return "[图片识别失败：HTTP 500]" if failure and len(calls) == 1 else "description"

    config = vision.VisionConfig(
        vision_api_url="https://primary.example/v1", vision_api_key="primary",
        vision_model=model, vision_timeout=timeout,
    )
    with patch.object(vision, "_normalize_image_data_url", lambda value: value), patch.object(vision, "_call_vision_api", call):
        result = asyncio.run(vision.analyze_image_base64("image", config))
    assert result.startswith("[图片识别失败") if failure else result == "description"
    assert calls[0] == ("https://primary.example/v1", model, timeout)
    assert len(calls) == 1


def test_shutdown_imports_agent_client_only_inside_the_hook():
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    assert not any(
        isinstance(node, ast.ImportFrom) and "arteta_agent" in str(node.module)
        for node in tree.body
    )
    hook = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "close_agent_shared_async_client")
    assert any(
        isinstance(node, ast.ImportFrom) and node.module == "plugins.arteta_agent.providers.http_client"
        for node in ast.walk(hook)
    )

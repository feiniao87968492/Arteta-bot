import ast
import asyncio
import inspect
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import mock_open, patch

import pytest
from hypothesis import given, strategies as st

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_reply_delivery import ReplyDeliveryResult, send_reply_parts, iter_reply_text_chunks
from plugins.arteta_agent.response.artifacts import extract_render_text_artifacts, strip_render_text_artifacts
from plugins.arteta_agent.response.favorability import evaluate_favorability, strip_legacy_favor_markers
from test_historical_properties import selected_functions


CHAT_PATH = Path(__file__).resolve().parents[1] / "plugins" / "arteta_chat.py"


def wrapped_body(name, body, arguments=(), asynchronous=False):
    constructor = ast.AsyncFunctionDef if asynchronous else ast.FunctionDef
    return ast.fix_missing_locations(constructor(
        name=name,
        args=ast.arguments(posonlyargs=[], args=[ast.arg(arg=value) for value in arguments],
                           vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]),
        body=body, decorator_list=[],
    ))


@pytest.mark.parametrize("score_text,expected_delta", [
    ("", 0), ("来源", 2), ("长期整理", 3), ("废物教练", -8),
])
@given(
    old_level=st.sampled_from(["青训生", "核心首发", "看台内鬼"]),
    new_level=st.sampled_from(["青训生", "核心首发", "传奇队长"]),
    favor=st.integers(-100, 1000), progress_enabled=st.booleans(),
    body=st.text(alphabet="abc中文 ", min_size=1, max_size=100),
)
def test_delayed_reply_preserves_level_without_progress_messages(old_level, new_level, favor, progress_enabled, body, score_text, expected_delta):
    body += score_text + "【好感度+++】"
    events = []
    notices = []
    applied_deltas = []
    delivered_answers = []

    class Reporter:
        def __init__(self, *args, **kwargs):
            raise AssertionError("QQ replies must not construct a progress reporter")

    async def answer_model(*args, **kwargs):
        await asyncio.sleep(0)
        return body

    async def no_op(*args, **kwargs):
        return None

    async def dont_update(*args, **kwargs):
        return False

    async def aliases(*args, **kwargs):
        return []

    async def apply_favor(*args, **kwargs):
        applied_deltas.append(args[3])
        return new_level, favor

    async def send_answer(*args, **kwargs):
        delivered_answers.append(args[2])
        events.append("final")
        result = kwargs["on_text_sent"](args[2])
        if inspect.isawaitable(result):
            await result
        return SimpleNamespace(mode="image", reason="default_ui_image", delivery=ReplyDeliveryResult(images_sent=1))

    async def unexpected_send(*args, **kwargs):
        events.append("error")

    def notice(delta, previous, current, value):
        notices.append((previous, current, value))
        return ""

    namespace = {
        "asyncio": asyncio, "print": lambda *args, **kwargs: None, "open": mock_open(),
        "group_id": "group", "user_id": "user", "nickname": "player", "msg_count": 1,
        "prompt": "hello", "user_message": "hello", "messages": [],
        "event": None, "bot": SimpleNamespace(send=unexpected_send),
        "tool_context": ToolContext(None, None, "user", "group"), "ADMIN_QQ": "admin",
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False,
        "_resolve_agent_image_artifact": lambda path: None,
        "MessageSegment": SimpleNamespace(image=lambda value: value, text=lambda value: value),
        "initial_policy_snapshot": {"group_id": "group", "items": {}, "phrase_styles": [], "expiring": {"policies": [], "phrases": []}},
        "agent_visual_trace_enabled": lambda group: False,
        "agent_progress_enabled": lambda group: progress_enabled,
        "USE_AGENT_REGISTRY": True, "AGENT_PROGRESS_RECALL_ENABLED": True,
        "DebugProgressReporter": Reporter, "ProgressReporterConfig": SimpleNamespace,
        "ProgressFormatterPolicy": SimpleNamespace, "progress_show_observations": lambda group: False,
        "Message": str, "direct_football_news_answer": "", "run_agent_loop": answer_model,
        "DEEPSEEK_MODEL": "model", "DEEPSEEK_API_KEY": "", "DEEPSEEK_API_URL": "",
        "DEEPSEEK_TEMPERATURE": .9, "AGENT_RESPONSE_TIMEOUT": 1, "AGENT_MODEL_CALL_TIMEOUT": 1,
        "allow_no_reply": False, "strip_legacy_favor_markers": strip_legacy_favor_markers,
        "evaluate_favorability": evaluate_favorability, "apply_favor_change": apply_favor,
        "should_update_profile": dont_update, "get_known_aliases": aliases,
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: None),
        "format_favorability_notice": notice, "apply_text_preferences": lambda text, group, **kwargs: text,
        "extract_agent_image_artifacts": lambda text, ctx=None: [], "send_agent_answer_message": send_answer,
        "extract_render_text_artifacts": extract_render_text_artifacts, "strip_render_text_artifacts": strip_render_text_artifacts,
        "send_render_text_artifacts": no_op,
        "save_bot_reply_to_daily_messages": no_op, "send_pending_mood_emojis": no_op,
    }
    for name in (
        "AGENT_PROGRESS_INITIAL_DELAY", "AGENT_PROGRESS_MIN_INTERVAL", "AGENT_PROGRESS_HEARTBEAT",
        "AGENT_SYNTHESIS_HEARTBEAT", "AGENT_PROGRESS_MAX_MESSAGES", "AGENT_PROGRESS_RECALL_TIMEOUT",
    ):
        namespace[name] = 0
    selected_functions("plugins/arteta_chat.py", ["should_skip_agent_reply"], namespace)
    tree = ast.parse(CHAT_PATH.read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    delayed = next(node for node in ast.walk(process) if isinstance(node, ast.AsyncFunctionDef) and node.name == "delayed_response")
    wrapper = wrapped_body("make_reply", [
        delayed, ast.Return(value=ast.Name(id="delayed_response", ctx=ast.Load())),
    ], arguments=("lvl", "fav"))
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), str(CHAT_PATH), "exec"), namespace)
    asyncio.run(namespace["make_reply"](old_level, favor)())
    clean_body, _marker = strip_legacy_favor_markers(body)
    assert evaluate_favorability("hello", clean_body).delta == expected_delta
    assert applied_deltas == [expected_delta]
    assert notices == [(old_level, new_level, favor)]
    assert events == ["final"]
    assert delivered_answers == [clean_body.strip()]
    assert "【好感度" not in delivered_answers[0]


@pytest.mark.parametrize("stop_after", [0, 1, 2, 4, 100])
@pytest.mark.parametrize("transport_failure", [False, True])
def test_actual_delayed_chat_persists_only_delivered_main_and_scoped_text(
    tmp_path, monkeypatch, stop_after, transport_failure,
):
    case = run_delayed_chat_case(tmp_path, monkeypatch, stop_after, transport_failure)
    actual_text, saved, memories, sent = [case[key] for key in ("actual_text", "saved", "memories", "sent")]
    assert "".join(saved) == actual_text
    assert "TextArtifact:" not in "".join(saved)
    assert len(saved) <= 1
    expected_parts = [("image", b"preview")]
    expected_parts.extend(("text", chunk) for chunk in iter_reply_text_chunks(case["main_body"]))
    artifact_body = case["artifact_body"]
    for offset in range(0, len(artifact_body), 1600):
        expected_parts.extend(("text", chunk) for chunk in iter_reply_text_chunks(artifact_body[offset:offset + 1600]))
    expected_text = "".join(payload for kind, payload in expected_parts[:stop_after] if kind == "text")
    assert actual_text == expected_text
    if stop_after in (2, 4):
        assert actual_text
    if stop_after == 0:
        assert saved == memories == sent == []
    if stop_after == 100:
        assert actual_text == case["main_body"] + artifact_body
        assert memories == [case["main_body"]]
        assert actual_text.endswith("ARTIFACT_END")


def run_delayed_chat_case(tmp_path, monkeypatch, stop_after=100, transport_failure=False,
                          image_failure=None, history_error=False, cancel_after=None,
                          main_body=None, history_writer=None, artifact_body=None, history_reader=None,
                          fail_once=False, trace_text=""):
    from plugins import arteta_reply_delivery
    from plugins.arteta_agent.response.artifacts import register_render_text_artifact
    from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
    from plugins.arteta_agent.trace import new_trace

    monkeypatch.chdir(tmp_path)
    artifact_root = tmp_path / "artifacts" / "agent_tools"
    artifact_root.mkdir(parents=True)
    artifact_path = artifact_root / "continuation.txt"
    artifact_body = artifact_body if artifact_body is not None else "工具正文&[CQ:at,qq=all]🚀\r\n" * 240 + "ARTIFACT_END"
    artifact_path.write_bytes(artifact_body.encode("utf-8"))
    ctx = ToolContext(None, None, "user", "group", request_id="request")
    register_render_text_artifact(ctx, artifact_path, artifact_root)
    main_body = main_body if main_body is not None else "主回复正文" * 500
    answer = main_body + "\n[TextArtifact: " + str(artifact_path) + "]"
    sent = []
    saved = []
    memories = []
    attempts = []
    logs = []
    observations = []
    failures = []

    async def no_op(*args, **kwargs):
        return None

    async def dont_update(*args, **kwargs):
        return False

    async def model(*args, **kwargs):
        return answer

    async def apply_favor(*args, **kwargs):
        return "青训生", 0

    async def aliases(*args, **kwargs):
        return []

    async def save(bot_id, group, nickname, text, row_id=0, timestamp=None):
        if history_error:
            raise OSError("private database detail must not enter logs")
        if history_writer:
            await history_writer(bot_id, group, nickname, text, row_id=row_id, timestamp=timestamp)
        if not row_id:
            saved.append(text)
        else:
            saved[0] += text
        return 1

    async def unavailable(*args, **kwargs):
        raise RuntimeError("force PIL")

    async def send(event, message):
        attempts.append(message)
        observations.append(list(saved))
        if history_reader:
            await history_reader()
        if cancel_after is not None and len(sent) >= cancel_after:
            raise asyncio.CancelledError()
        if image_failure and message == ("image", b"artifact"):
            if image_failure == "rejected":
                return False
            raise OSError("image acceptance unknown")
        if transport_failure and len(sent) >= stop_after and (not fail_once or not failures):
            failures.append(True)
            raise OSError("ambiguous failure")
        sent.append(message)

    namespace = {
        "asyncio": asyncio, "print": lambda *args, **kwargs: logs.append(args), "open": mock_open(),
        "group_id": "group", "user_id": "user", "nickname": "player", "msg_count": 1,
        "prompt": "hello", "user_message": "hello", "messages": [],
        "event": None, "bot": SimpleNamespace(send=send, self_id="bot"), "tool_context": ctx,
        "ADMIN_QQ": "admin", "USE_AGENT_REGISTRY": True,
        "initial_policy_snapshot": {"group_id": "group", "items": {}, "phrase_styles": [], "expiring": {"policies": [], "phrases": []}},
        "agent_visual_trace_enabled": lambda group: bool(trace_text),
        "new_trace": new_trace,
        "agent_progress_enabled": lambda group: False,
        "Message": str, "direct_football_news_answer": "", "run_agent_loop": model,
        "DEEPSEEK_MODEL": "model", "DEEPSEEK_API_KEY": "", "DEEPSEEK_API_URL": "",
        "DEEPSEEK_TEMPERATURE": .9, "AGENT_RESPONSE_TIMEOUT": 1, "AGENT_MODEL_CALL_TIMEOUT": 1,
        "allow_no_reply": False, "strip_legacy_favor_markers": strip_legacy_favor_markers,
        "evaluate_favorability": evaluate_favorability, "apply_favor_change": apply_favor,
        "should_update_profile": dont_update, "get_known_aliases": aliases,
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append(args[3])),
        "format_favorability_notice": lambda *args: "", "apply_text_preferences": lambda text, group, **kwargs: text,
        "extract_agent_image_artifacts": lambda text, ctx=None: ["image-artifact"] if image_failure else [],
        "strip_agent_image_artifact_markers": lambda text: text,
        "_resolve_agent_image_artifact": lambda path, ctx=None: SimpleNamespace(read_bytes=lambda: b"artifact"),
        "extract_render_text_artifacts": extract_render_text_artifacts, "strip_render_text_artifacts": strip_render_text_artifacts,
        "send_render_text_artifacts": arteta_reply_delivery.send_render_text_artifacts,
        "save_bot_reply_to_daily_messages": save, "send_pending_mood_emojis": no_op,
        "is_bot_enabled": lambda: transport_failure or len(sent) < stop_after,
        "is_muted": lambda group: False, "format_trace_block": lambda trace: trace_text,
        "policy_read_snapshot": lambda snapshot: __import__("contextlib").nullcontext(),
        "append_agent_visual_trace": lambda text, trace: text + trace_text,
        "choose_reply_transport": choose_reply_transport, "ReplyTransportDecision": ReplyTransportDecision,
        "html_to_image": unavailable, "style_tags_to_html": lambda text: text,
        "render_reply_bubble_fallback": lambda text: (b"preview", text),
        "send_reply_parts": send_reply_parts,
        "MessageSegment": SimpleNamespace(image=lambda value: ("image", value), text=lambda value: ("text", value)),
    }
    selected_functions(str(CHAT_PATH), ["should_skip_agent_reply", "send_agent_answer_message"], namespace)
    tree = ast.parse(CHAT_PATH.read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    delayed = next(node for node in ast.walk(process) if isinstance(node, ast.AsyncFunctionDef) and node.name == "delayed_response")
    wrapper = wrapped_body("make_reply", [
        delayed, ast.Return(value=ast.Name(id="delayed_response", ctx=ast.Load())),
    ], arguments=("lvl", "fav"))
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), str(CHAT_PATH), "exec"), namespace)
    if cancel_after is None:
        asyncio.run(namespace["make_reply"]("青训生", 0)())
    else:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(namespace["make_reply"]("青训生", 0)())
    actual_text = "".join(value for kind, value in sent if kind == "text")
    return {"actual_text": actual_text, "saved": saved, "memories": memories, "sent": sent,
            "main_body": main_body, "artifact_body": artifact_body, "ctx": ctx,
            "attempts": attempts, "logs": logs, "observations": observations}


@given(html=st.booleans(), fallback=st.booleans(), omitted=st.booleans(), answer=st.text(min_size=1))
def test_algorithm_finished_exception_is_never_replied_to_again(html, fallback, omitted, answer):
    class Finished(Exception):
        pass

    calls = []
    sent = []
    finished = Finished()

    async def finish(message=None):
        calls.append(message)
        raise finished

    async def render(*args, **kwargs):
        if fallback:
            raise RuntimeError("render unavailable")
        return b"image"

    async def send(event, message):
        sent.append(message)

    tree = ast.parse(CHAT_PATH.read_text(encoding="utf-8"))
    algorithm_handler = next(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_algo"
    )
    protected = next(
        node for node in ast.walk(algorithm_handler)
        if isinstance(node, ast.Try) and any(
            isinstance(handler.type, ast.Name) and handler.type.id == "FinishedException"
            for handler in node.handlers
        )
    )
    wrapper = wrapped_body("render_and_finish", [protected], asynchronous=True)

    class Message(list):
        def __iadd__(self, segment):
            self.append(segment)
            return self

    namespace = {
        "asyncio": asyncio, "answer": answer, "needs_html_render": lambda text: html,
        "style_tags_to_html": lambda text: text, "html_to_image": render,
        "render_reply_bubble_fallback": lambda text: (b"image", text if omitted else None),
        "send_reply_parts": send_reply_parts, "bot": SimpleNamespace(send=send), "event": None,
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False,
        "text_to_tactical_board": lambda text: b"image",
        "algo_cmd": SimpleNamespace(finish=finish), "Message": Message,
        "MessageSegment": SimpleNamespace(
            image=lambda data: ("image", data),
            text=lambda text: ("text", text),
        ),
        "FinishedException": Finished,
        "tool_context": SimpleNamespace(group_id="group", user_id="user", nickname="player"),
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: None),
        "user_text": "question",
    }
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), str(CHAT_PATH), "exec"), namespace)
    with pytest.raises(Finished) as raised:
        asyncio.run(namespace["render_and_finish"]())
    assert raised.value is finished
    assert calls == [None]
    assert sent[0] == ("image", b"image")
    assert "".join(segment[1] for segment in sent[1:]) == (answer if fallback and omitted else "")


@given(text=st.text(), whitespace=st.sampled_from(["", " ", "\n", "\t"]))
def test_explicit_bot_mention_cannot_be_filtered_out(text, whitespace):
    namespace = selected_functions("plugins/arteta_chat.py", ["should_consider_agent_response"], {
        "PENDING_ACTION_CONFIRMATION_RE": re.compile(r"^confirm [A-Za-z0-9_-]{12,}$", re.I),
    })
    event = SimpleNamespace(is_tome=lambda: True)
    assert namespace["should_consider_agent_response"](event, whitespace + text, has_image=False)


def test_chat_schedules_the_delayed_response_as_a_background_task():
    tree = ast.parse(CHAT_PATH.read_text(encoding="utf-8"))
    process = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    last = process.body[-1]
    assert isinstance(last, ast.Expr)
    assert isinstance(last.value, ast.Call)
    assert isinstance(last.value.func, ast.Attribute)
    assert isinstance(last.value.func.value, ast.Name)
    assert last.value.func.value.id == "asyncio"
    assert last.value.func.attr == "create_task"
    assert isinstance(last.value.args[0], ast.Call)
    assert isinstance(last.value.args[0].func, ast.Name)
    assert last.value.args[0].func.id == "delayed_response"


@given(quoted=st.text(min_size=1), group=st.integers(1, 100000))
def test_algorithm_reply_preserves_quoted_context_and_long_term_memory(quoted, group):
    class Finished(Exception):
        pass

    class Message(list):
        def extract_plain_text(self):
            return "算法"

    class Event:
        group_id = group
        sender = SimpleNamespace(card="player", nickname="player")
        reply = None

        def get_message(self):
            return Message([SimpleNamespace(type="reply", data={"id": "123"})])

        def get_user_id(self):
            return "user"

    questions = []
    memories = []

    async def quote_chain(bot, message_id):
        assert message_id == 123
        return quoted

    async def solve(ctx, question):
        questions.append((ctx, question))
        return "assistant-answer"

    rendered = []

    async def render(text):
        rendered.append(text)
        return b"cream-html"

    async def finish(message=None):
        raise Finished()

    async def send(event, message):
        return None

    async def save_history(*args, **kwargs):
        return 1

    namespace = selected_functions("plugins/arteta_chat.py", ["handle_algo"], {
        "asyncio": asyncio, "Bot": object, "MessageEvent": Event, "GroupMessageEvent": Event, "ToolContext": ToolContext,
        "is_bot_enabled": lambda: True, "is_muted": lambda group: False, "fetch_quoted_chain": quote_chain, "ADMIN_QQ": "admin",
        "_capture_request_timestamp": lambda event: 100,
        "algo_cmd": SimpleNamespace(finish=finish), "Message": str,
        "style_tags_to_html": lambda text: "cream:" + text, "html_to_image": render,
        "send_reply_parts": send_reply_parts,
        "save_bot_reply_to_daily_messages": save_history,
        "text_to_reply_bubble": lambda text: b"cream-pil", "text_to_tactical_board": lambda text: b"legacy",
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data)),
        "FinishedException": Finished,
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append((args, kwargs))),
    })
    with patch.dict(sys.modules, {
        "plugins.arteta_agent.tools.science": SimpleNamespace(solve_algorithm_problem=solve),
    }), pytest.raises(Finished):
        asyncio.run(namespace["handle_algo"](SimpleNamespace(send=send), Event()))
    assert len(questions) == 1
    ctx, question = questions[0]
    assert question.endswith(quoted)
    assert ctx.reply_text.endswith(quoted)
    assert ctx.group_id == str(group)
    assert rendered == ["cream:assistant-answer"]
    assert len(memories) == 1
    assert memories[0][0][:4] == (str(group), "user", question, "assistant-answer")


def test_reply_order_timestamp_uses_incoming_event_time_with_safe_fallback():
    namespace = selected_functions("plugins/arteta_chat.py", ["_capture_request_timestamp"], {
        "time": SimpleNamespace(time=lambda: 999.8),
    })
    capture = namespace["_capture_request_timestamp"]
    assert capture(SimpleNamespace(time=123)) == 123
    assert capture(SimpleNamespace(time=None)) == 999
    assert capture(SimpleNamespace(time="invalid")) == 999

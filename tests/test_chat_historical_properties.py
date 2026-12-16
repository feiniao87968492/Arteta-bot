import ast
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import mock_open, patch

import pytest
from hypothesis import given, strategies as st

from plugins.arteta_agent.context import ToolContext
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

    async def response_allowed():
        return True

    async def aliases(*args, **kwargs):
        return []

    async def apply_favor(*args, **kwargs):
        applied_deltas.append(args[3])
        return new_level, favor

    async def send_answer(*args, **kwargs):
        delivered_answers.append(args[2])
        events.append("final")
        return SimpleNamespace(mode="image", reason="default_ui_image")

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
        "tool_context": SimpleNamespace(extra={}), "ADMIN_QQ": "admin",
        "initial_policy_snapshot": None,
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
        "extract_agent_image_artifacts": lambda text: [], "send_agent_answer_message": send_answer,
        "save_bot_reply_to_daily_messages": no_op, "send_pending_mood_emojis": no_op,
        "response_allowed": response_allowed,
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
    assert delivered_answers == [clean_body]
    assert "【好感度" not in delivered_answers[0]


@given(html=st.booleans(), fallback=st.booleans(), answer=st.text(min_size=1))
def test_algorithm_finished_exception_is_never_replied_to_again(html, fallback, answer):
    class Finished(Exception):
        pass

    calls = []
    finished = Finished()

    async def finish(message):
        calls.append(message)
        raise finished

    async def render(*args, **kwargs):
        if fallback:
            raise RuntimeError("render unavailable")
        return b"image"

    tree = ast.parse(CHAT_PATH.read_text(encoding="utf-8"))
    protected = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.Try) and any(
            isinstance(handler.type, ast.Name) and handler.type.id == "FinishedException"
            for handler in node.handlers
        )
    )
    wrapper = wrapped_body("render_and_finish", [protected], asynchronous=True)
    namespace = {
        "answer": answer, "needs_html_render": lambda text: html,
        "style_tags_to_html": lambda text: text, "html_to_image": render,
        "text_to_tactical_board": lambda text: b"image",
        "algo_cmd": SimpleNamespace(finish=finish), "Message": str,
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data)),
        "FinishedException": Finished,
        "is_chat_entry_allowed": lambda event: True, "event": None,
    }
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), str(CHAT_PATH), "exec"), namespace)
    with pytest.raises(Finished) as raised:
        asyncio.run(namespace["render_and_finish"]())
    assert raised.value is finished
    assert calls == [("image", b"image")]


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

    async def quote_chain(bot, message_id, response_allowed=None):
        assert message_id == 123
        assert await response_allowed()
        return quoted

    async def solve(ctx, question):
        questions.append((ctx, question))
        return "assistant-answer"

    async def finish(message):
        raise Finished()

    namespace = selected_functions("plugins/arteta_chat.py", ["handle_algo"], {
        "Bot": object, "MessageEvent": Event, "GroupMessageEvent": Event, "ToolContext": ToolContext,
        "is_chat_entry_allowed": lambda event: True, "fetch_quoted_chain": quote_chain, "ADMIN_QQ": "admin",
        "algo_cmd": SimpleNamespace(finish=finish), "Message": str,
        "needs_html_render": lambda text: False, "text_to_tactical_board": lambda text: b"image",
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data)),
        "FinishedException": Finished,
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append((args, kwargs))),
    })
    with patch.dict(sys.modules, {
        "plugins.arteta_agent.tools.science": SimpleNamespace(solve_algorithm_problem=solve),
    }), pytest.raises(Finished):
        asyncio.run(namespace["handle_algo"](None, Event()))
    assert len(questions) == 1
    ctx, question = questions[0]
    assert question.endswith(quoted)
    assert ctx.reply_text.endswith(quoted)
    assert ctx.group_id == str(group)
    assert len(memories) == 1
    assert memories[0][0][:4] == (str(group), "user", question, "assistant-answer")

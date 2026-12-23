import asyncio
import importlib.util
import sys
import sqlite3
import threading
import types
from pathlib import Path

import pytest

from plugins.arteta_agent import executor, planner, registry
from plugins.arteta_agent.tools import profile_actions
from test_arteta_chat_commands import load_arteta_chat_module, restore_modules
from test_arteta_chat_vision import FakeEvent, FakeSegment, _load_chat_trigger_helpers


@pytest.fixture
def chat(monkeypatch):
    module, previous = load_arteta_chat_module({"arteta_use_agent_registry": True})
    Path("/tmp").mkdir(exist_ok=True)
    state = {"power": True, "mute": False, "policy": True}
    record = {"sent": [], "memory": [], "favor": [], "tasks": [], "models": 0}
    record["apply_favor_change"] = module.apply_favor_change

    class Event(module.GroupMessageEvent):
        group_id = 10001
        group_name = "Test Group"
        sender = types.SimpleNamespace(user_id=20002, card="Tester", nickname="Tester")
        reply = None
        original_message = None

        def get_user_id(self):
            return "20002"

        def get_message(self):
            class Message(list):
                def extract_plain_text(self):
                    return "A explain this"
            return Message([FakeSegment("text", {"text": "A explain this"})])

    class Bot:
        self_id = "99999"

        async def send(self, event, message):
            record["sent"].append(message)

    async def nothing(*args, **kwargs):
        return None

    async def empty(*args, **kwargs):
        return ""

    async def rows(*args, **kwargs):
        return []

    async def player(*args, **kwargs):
        return "Academy", 0

    async def count(*args, **kwargs):
        return 1

    async def no_profile(*args, **kwargs):
        return False

    async def favor(*args, **kwargs):
        record["favor"].append(args)
        return "Academy", 0

    async def answer(*args, **kwargs):
        record["models"] += 1
        return "A useful answer."

    module.is_bot_enabled = lambda: state["power"]
    module.is_muted = lambda group: state["mute"]
    module.is_autonomous_activation_enabled = lambda group: state["policy"]
    module.autonomous_policy_token = lambda group: "enabled" if state["policy"] else None
    module.MessageSegment = types.SimpleNamespace(image=lambda data: data)
    module.refresh_group_name = nothing
    module.save_message = nothing
    module.get_player_data = player
    module.get_message_count = count
    module.get_profile_section = empty
    module.get_active_members_snapshot = lambda *args: ""
    module.get_recent_group_messages = rows
    module.find_recent_messages_by_alias = lambda *args: []
    module.maybe_answer_football_news_directly = empty
    module.maybe_search_football_news_for_prompt = empty
    module.memory_store.query_memories = lambda *args: []
    module.memory_store.add_memory = lambda *args, **kwargs: record["memory"].append(args)
    module.run_agent_loop = answer
    module.apply_favor_change = favor
    module.should_update_profile = no_profile
    module.get_known_aliases = rows
    module.save_bot_reply_to_daily_messages = nothing
    module.send_pending_mood_emojis = nothing
    original_create_task = asyncio.create_task

    def create_task(coro):
        task = original_create_task(coro)
        record["tasks"].append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", create_task)
    try:
        yield module, Event(), Bot(), state, record
    finally:
        restore_modules(previous)


def run_chat(chat, autonomous=False):
    module, event, bot, state, record = chat

    async def exercise():
        await module.process_chat(bot, event, allow_no_reply=autonomous)
        await asyncio.gather(*record["tasks"])

    asyncio.run(exercise())


def test_accepted_reply_history_and_memory_finish_after_send_revocation(chat):
    module, event, bot, state, record = chat
    history = []

    async def send(event, message):
        record["sent"].append(message)
        state["mute"] = True

    async def save(*args):
        history.append(args)

    bot.send = send
    module.save_bot_reply_to_daily_messages = save
    run_chat(chat)
    assert len(record["sent"]) == 1
    assert len(history) == 1
    assert len(record["memory"]) == 1
    assert history[0][3] == record["memory"][0][3]


@pytest.mark.parametrize("switch", ["power", "mute", "policy"])
def test_chat_runtime_blocks_tool_effect_after_model_wait(chat, monkeypatch, tmp_path, switch):
    module, event, bot, state, record = chat
    observed = []
    effects = []
    model_calls = []

    async def effect(ctx):
        effects.append(ctx.group_id)
        return "effect"

    async def model(messages, *args, **kwargs):
        model_calls.append(True)
        if messages[-1]["role"] == "tool":
            observed.append(messages[-1]["content"])
            return {"role": "assistant", "content": "answer"}
        await asyncio.sleep(0)
        state[switch] = switch == "mute"
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "effect", "function": {"name": "send_mood_emoji", "arguments": "{}"}}],
        }

    spec = registry.ToolSpec("send_mood_emoji", "Queue an emoji", {"type": "object"}, effect,
                             permission="safe_write")
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {spec.name: spec})
    monkeypatch.setattr(planner, "call_llm_with_tools", model)
    monkeypatch.setattr(executor, "_record_executor_audit", lambda *args, **kwargs: None)
    monkeypatch.setenv("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", raising=False)
    module.run_agent_loop = planner.run_agent_loop

    run_chat(chat, autonomous=switch == "policy")

    assert len(model_calls) == 1
    assert observed == []
    assert effects == []
    assert record["sent"] == []


@pytest.mark.parametrize("switch,phase", [
    (switch, phase) for switch in ("power", "mute", "policy")
    for phase in ("model", "retry", "render", "aliases", "profile", "favor")
    if (switch, phase) != ("policy", "retry")
])
def test_deferred_rechecks_after_awaits(chat, switch, phase):
    module, event, bot, state, record = chat

    def close():
        state[switch] = switch == "mute"

    async def model(*args, **kwargs):
        record["models"] += 1
        if phase == "model" or phase == "retry" and record["models"] == 2:
            await asyncio.sleep(0)
            close()
        return "[NO_REPLY]" if phase == "retry" and record["models"] == 1 else "A useful answer."

    async def render(*args, **kwargs):
        await asyncio.sleep(0)
        close()
        return b"rendered"

    async def aliases(*args, **kwargs):
        await asyncio.sleep(0)
        close()
        return []

    async def profile(*args, **kwargs):
        await asyncio.sleep(0)
        close()
        return True

    async def favor(*args, **kwargs):
        await asyncio.sleep(0)
        close()
        return "Academy", 0

    module.run_agent_loop = model
    if phase == "render":
        module.html_to_image = render
    if phase == "aliases":
        module.get_known_aliases = aliases
    if phase == "profile":
        module.should_update_profile = profile
    if phase == "favor":
        module.apply_favor_change = favor
    run_chat(chat, autonomous=switch == "policy")
    assert record["sent"] == []
    assert record["memory"] == []
    if phase in ("model", "retry"):
        assert record["favor"] == []
    assert record["models"] == (2 if phase == "retry" else 1)


@pytest.mark.parametrize("switch", ["power", "mute", "policy"])
@pytest.mark.parametrize("phase", [
    "refresh_group_name", "save_message", "analyze_image", "get_player_data",
    "get_message_count", "get_profile_section", "get_recent_group_messages",
    "maybe_answer_football_news_directly", "maybe_search_football_news_for_prompt",
])
def test_preparation_revocation_stops_later_work(chat, switch, phase):
    module, event, bot, state, record = chat
    calls = []
    logged = []

    class Message(list):
        def extract_plain_text(self):
            return "A explain this"

    event.get_message = lambda: Message([
        FakeSegment("text", {"text": "A explain this"}),
        FakeSegment("image", {"url": "https://example.test/image"}),
    ])
    module.USE_AGENT_REGISTRY = False

    async def save_message(*args):
        logged.append(args)

    async def analyze_image(url):
        return "image description"

    module.save_message = save_message
    module.analyze_image = analyze_image
    phases = [
        "refresh_group_name", "save_message", "analyze_image", "get_player_data",
        "get_message_count", "get_profile_section", "get_recent_group_messages",
        "maybe_answer_football_news_directly", "maybe_search_football_news_for_prompt",
    ]

    def wrap(name, original):
        async def invoke(*args, **kwargs):
            result = await original(*args, **kwargs)
            calls.append(name)
            if name == phase:
                state[switch] = switch == "mute"
            return result
        return invoke

    for name in phases:
        setattr(module, name, wrap(name, getattr(module, name)))
    run_chat(chat, autonomous=switch == "policy")

    assert calls == phases[:max(2, phases.index(phase) + 1)]
    assert len(logged) == 1
    assert record["tasks"] == []
    assert record["models"] == 0
    assert record["sent"] == []


@pytest.mark.parametrize("phase", ["get_msg", "get_image", "analyze_image"])
@pytest.mark.parametrize("route", ["chat", "solver"])
def test_quote_revocation_stops_before_later_quote_work(chat, phase, route):
    module, event, bot, state, record = chat
    calls = []

    class Message(list):
        def extract_plain_text(self):
            return "A explain this"

    event.get_message = lambda: Message([
        FakeSegment("reply", {"id": "123"}),
        FakeSegment("text", {"text": "A explain this"}),
    ])
    module.USE_AGENT_REGISTRY = False

    async def get_msg(*args, **kwargs):
        calls.append("get_msg")
        if phase == "get_msg":
            state["mute"] = True
        return {
            "sender": {"user_id": "30003", "nickname": "Quoted"},
            "message": [
                {"type": "image", "data": {"file": "file-1"}},
                {"type": "reply", "data": {"id": "456"}},
            ],
        }

    async def get_image(*args, **kwargs):
        calls.append("get_image")
        if phase == "get_image":
            state["mute"] = True
        return {"url": "https://example.test/quoted-image"}

    async def analyze_image(url):
        calls.append("analyze_image")
        state["mute"] = True
        return "image description"

    bot.get_msg = get_msg
    bot.get_image = get_image
    module.analyze_image = analyze_image
    if route == "solver":
        asyncio.run(module.handle_algo(bot, event))
    else:
        run_chat(chat)

    phases = ["get_msg", "get_image", "analyze_image"]
    assert calls == phases[:phases.index(phase) + 1]
    assert record["tasks"] == []
    assert record["models"] == 0
    assert record["sent"] == []


def test_relationship_gate_failure_stops_later_mentions(chat):
    module, event, bot, state, record = chat
    calls = []

    class Message(list):
        def extract_plain_text(self):
            return "A explain this"

    event.get_message = lambda: Message([
        FakeSegment("text", {"text": "A explain this"}),
        FakeSegment("at", {"qq": "30003"}),
        FakeSegment("at", {"qq": "30004"}),
    ])

    async def track(*args, **kwargs):
        calls.append(args[1])
        return False

    module.track_member_interaction = track
    run_chat(chat)

    assert calls == ["30003"]
    assert record["models"] == 0
    assert record["sent"] == []


def test_favor_rollback_sentinel_stops_after_gate_reopens(chat):
    module, event, bot, state, record = chat

    async def favor(*args, **kwargs):
        state["mute"] = True
        await asyncio.sleep(0)
        state["mute"] = False
        return None

    module.apply_favor_change = favor
    run_chat(chat)

    assert record["memory"] == []
    assert record["sent"] == []


@pytest.mark.parametrize("switch", ["power", "mute", "policy"])
def test_secondary_artifacts_stop_before_next_send(chat, tmp_path, switch):
    module, event, bot, state, record = chat
    artifact = tmp_path / "artifact.png"
    artifact.write_bytes(b"artifact")
    module.extract_agent_image_artifacts = lambda answer: [str(artifact), str(artifact)]
    module._resolve_agent_image_artifact = lambda path: artifact
    emoji_calls = []

    async def emojis(*args, **kwargs):
        emoji_calls.append(True)

    async def send(event, message):
        record["sent"].append(message)
        if len(record["sent"]) == 2:
            state[switch] = switch == "mute"

    bot.send = send
    module.send_pending_mood_emojis = emojis
    run_chat(chat, autonomous=switch == "policy")
    assert len(record["sent"]) == 2
    assert emoji_calls == []


def test_cream_fallback_rechecks_before_send(chat):
    module, event, bot, state, record = chat

    async def fail_render(*args, **kwargs):
        raise RuntimeError("injected")

    def fallback(answer):
        state["mute"] = True
        return b"fallback"

    module.html_to_image = fail_render
    module.text_to_reply_bubble = fallback
    run_chat(chat)
    assert record["sent"] == []


@pytest.mark.parametrize("phase", ["entry", "vision", "solver", "render"])
@pytest.mark.parametrize("switch", ["power", "mute"])
def test_algorithm_gate_across_waits(chat, monkeypatch, phase, switch):
    module, event, bot, state, record = chat
    calls = []

    def close():
        state[switch] = switch == "mute"

    async def analyze(*args):
        calls.append("vision")
        if phase == "vision":
            close()
        return "description"

    async def solver(*args, **kwargs):
        calls.append("solver")
        if phase == "solver":
            close()
        return "answer"

    async def render(*args):
        calls.append("render")
        close()
        return b"image"

    async def finish(message):
        record["sent"].append(message)

    event.get_message = lambda: type("Message", (list,), {"extract_plain_text": lambda self: "算法 question"})([
        FakeSegment("text", {"text": "算法 question"}), FakeSegment("image", {"url": "fake://image"})])
    monkeypatch.setitem(sys.modules, "plugins.arteta_agent.tools.science", types.SimpleNamespace(solve_algorithm_problem=solver))
    module.analyze_image = analyze
    module.algo_cmd.finish = finish
    module.needs_html_render = lambda answer: True
    module.html_to_image = render
    if phase == "entry":
        close()
    asyncio.run(module.handle_algo(bot, event))
    assert record["sent"] == []
    assert calls == {
        "entry": [], "vision": ["vision"], "solver": ["vision", "solver"],
        "render": ["vision", "solver", "render"],
    }[phase]
    assert state[switch] is (switch == "mute")
    if phase in ("entry", "vision", "solver"):
        assert record["memory"] == []


def test_candidate_filter_avoids_policy_io_and_policy_read_runs_off_loop():
    namespace = _load_chat_trigger_helpers()
    main_thread = threading.get_ident()
    calls = []

    def read(group):
        calls.append(threading.get_ident())
        assert calls[-1] != main_thread
        return False

    namespace["is_autonomous_activation_enabled"] = read
    trigger = namespace["_message_should_trigger_agent"]
    assert not asyncio.run(trigger(FakeEvent([FakeSegment("text", {"text": "今晚吃饭"})])))
    assert calls == []
    assert not asyncio.run(trigger(FakeEvent([FakeSegment("text", {"text": "最近阿森纳怎么样"})])))
    assert len(calls) == 1


def test_slow_activation_policy_read_times_out_without_judging(caplog):
    namespace = _load_chat_trigger_helpers()
    release_reader = threading.Event()
    started_reading = threading.Event()

    def read(group):
        started_reading.set()
        return release_reader.wait(2)

    async def judge(*args, **kwargs):
        pytest.fail("The activation judge must wait for a positive opt-in")

    namespace.update(
        is_autonomous_activation_enabled=read, decide_activation_with_agent=judge,
        ACTIVATION_POLICY_READ_TIMEOUT=0.05,
    )

    async def exercise():
        try:
            event = FakeEvent([FakeSegment("text", {"text": "最近阿森纳怎么样"})])
            assert not await namespace["_message_should_trigger_agent"](event)
            assert started_reading.is_set()
            assert "Participation read unavailable (TimeoutError)" in caplog.text
        finally:
            release_reader.set()

    asyncio.run(exercise())


@pytest.mark.parametrize("switch,phase", [
    ("power", "entry"), ("mute", "entry"), ("power", "after_send"), ("mute", "after_send"),
    (None, None),
])
def test_group_poke_checks_power_and_mute_before_each_effect(chat, switch, phase):
    module, event, bot, state, record = chat
    notice = types.SimpleNamespace(group_id=10001, user_id=20002, target_id=bot.self_id, sub_type="poke")
    calls = []
    state["policy"] = False

    async def send_group_msg(**kwargs):
        calls.append(("send", kwargs["group_id"]))
        if phase == "after_send":
            state[switch] = switch == "mute"

    async def call_api(name, **kwargs):
        calls.append((name, kwargs["group_id"], kwargs["user_id"]))

    bot.send_group_msg = send_group_msg
    bot.call_api = call_api
    if phase == "entry":
        state[switch] = switch == "mute"
    asyncio.run(module.handle_notices(bot, notice))

    assert calls == {
        "entry": [],
        "after_send": [("send", 10001)],
        None: [("send", 10001), ("group_poke", 10001, 20002)],
    }[phase]


def test_opt_out_during_judgement_discards_decision():
    namespace = _load_chat_trigger_helpers()
    enabled = [True]
    namespace["is_autonomous_activation_enabled"] = lambda group: enabled[0]

    async def judge(*args, **kwargs):
        await asyncio.sleep(0)
        enabled[0] = False
        return types.SimpleNamespace(should_reply=True, reason="task")

    namespace["decide_activation_with_agent"] = judge
    assert not asyncio.run(namespace["_message_should_trigger_agent"](
        FakeEvent([FakeSegment("text", {"text": "最近阿森纳怎么样"})])))


@pytest.mark.parametrize("text,to_me,image", [
    ("塔子回答一下", False, False), ("hello", True, False),
    ("这张图片是什么？", False, True), ("确认 0123456789abcdef", False, False),
])
def test_explicit_requests_work_without_policy_io(text, to_me, image):
    namespace = _load_chat_trigger_helpers()

    def forbidden(group):
        raise AssertionError("Explicit paths do not read opt-in")

    namespace["is_autonomous_activation_enabled"] = forbidden
    message = [FakeSegment("text", {"text": text})]
    if image:
        message.append(FakeSegment("image", {"url": "fake://image"}))
    assert asyncio.run(namespace["_message_should_trigger_agent"](FakeEvent(message, to_me=to_me)))


@pytest.fixture
def mute_module(monkeypatch):
    class Matcher:
        def handle(self):
            return lambda func: func

        async def finish(self, message):
            return message

    monkeypatch.setitem(sys.modules, "nonebot", types.SimpleNamespace(
        on_command=lambda *args, **kwargs: Matcher(),
        get_driver=lambda: types.SimpleNamespace(config=types.SimpleNamespace(superusers={"999"}))))
    monkeypatch.setitem(sys.modules, "nonebot.adapters.onebot.v11", types.SimpleNamespace(GroupMessageEvent=object))
    spec = importlib.util.spec_from_file_location("mute_under_test", "plugins/arteta_mute.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("user,role,allowed", [
    ("123", "member", False), ("123", "admin", True), ("123", "owner", True),
    ("2648955710", "member", True), ("999", "member", True),
])
def test_mute_commands_authorize_current_group(mute_module, user, role, allowed):
    module = mute_module
    event = types.SimpleNamespace(group_id=456, user_id=user, get_user_id=lambda: user,
                                  sender=types.SimpleNamespace(user_id=user, role=role))
    asyncio.run(module.handle_mute(event))
    assert module.is_muted("456") is allowed
    module.muted_groups["456"] = True
    module.muted_groups["789"] = True
    asyncio.run(module.handle_unmute(event))
    assert module.is_muted("456") is (not allowed)
    assert module.is_muted("789")


def test_mute_denies_spoofed_identity_and_missing_group(mute_module):
    module = mute_module
    event = types.SimpleNamespace(group_id=456, user_id="123", get_user_id=lambda: "123",
                                  sender=types.SimpleNamespace(user_id="999", role="owner"))
    module.muted_groups["456"] = True
    asyncio.run(module.handle_unmute(event))
    assert module.is_muted("456")
    event.sender.user_id = "123"
    event.group_id = None
    asyncio.run(module.handle_mute(event))
    assert module.muted_groups == {"456": True}


def test_emoji_queue_rechecks_before_every_send(tmp_path):
    source = Path("plugins/arteta_agent/tools/qq_actions.py").read_text(encoding="utf-8")
    start = source.index("async def send_pending_mood_emojis")
    end = source.index("async def send_mood_emoji", start)
    namespace = {"ToolContext": object, "Path": Path,
                 "_resize_image_to_one_third": lambda data: data,
                 "_build_image_segment": lambda data: data}
    exec(source[start:end], namespace)
    image = tmp_path / "emoji.png"
    image.write_bytes(b"emoji")
    sent = []
    allowed = [True]

    async def send(event, message):
        sent.append(message)
        allowed[0] = False

    async def gate():
        return allowed[0]

    ctx = types.SimpleNamespace(extra={"pending_mood_emojis": [{"path": str(image)}] * 2},
                                event=object(), bot=types.SimpleNamespace(send=send))
    assert asyncio.run(namespace["send_pending_mood_emojis"](ctx, send_allowed=gate)) == 1
    assert ctx.extra["pending_mood_emojis"] == []
    assert sent == [b"emoji"]


def test_authorized_mute_blocks_explicit_chat_and_solver(chat, mute_module):
    module, event, bot, state, record = chat
    event.user_id = 20002
    event.sender.role = "admin"
    asyncio.run(mute_module.handle_mute(event))
    module.is_muted = mute_module.is_muted
    assert not asyncio.run(module._message_should_trigger_agent(event))
    run_chat(chat)
    asyncio.run(module.handle_algo(bot, event))
    assert record["models"] == 0
    assert record["sent"] == []
    state["power"] = False
    asyncio.run(mute_module.handle_unmute(event))
    assert not mute_module.is_muted(str(event.group_id))
    assert not module.is_chat_entry_allowed(event)


@pytest.mark.parametrize("error", [RuntimeError, asyncio.TimeoutError])
@pytest.mark.parametrize("switch", ["power", "mute", "policy"])
def test_blocked_turn_does_not_send_error_fallback(chat, error, switch):
    module, event, bot, state, record = chat

    async def failed(*args, **kwargs):
        await asyncio.sleep(0)
        state[switch] = switch == "mute"
        raise error("injected")

    module.run_agent_loop = failed
    run_chat(chat, autonomous=switch == "policy")
    assert record["sent"] == []
    assert record["favor"] == []
    assert record["memory"] == []


def install_async_sqlite(module, path, on_execute, on_rollback=None):
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def __await__(self):
            async def ready():
                await asyncio.sleep(0)
                return self
            return ready().__await__()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.cursor.close()

        async def fetchone(self):
            return self.cursor.fetchone()

        async def fetchall(self):
            return self.cursor.fetchall()

    class Connection:
        async def __aenter__(self):
            self.connection = sqlite3.connect(str(path))
            return self

        async def __aexit__(self, *args):
            self.connection.close()

        def execute(self, sql, params=()):
            cursor = self.connection.execute(sql, params)
            on_execute(sql)
            return Cursor(cursor)

        async def commit(self):
            self.connection.commit()

        async def rollback(self):
            self.connection.rollback()
            if on_rollback is not None:
                on_rollback()

    module.aiosqlite = types.SimpleNamespace(connect=lambda *args: Connection())


@pytest.mark.parametrize("source", ["reply", "mention"])
@pytest.mark.parametrize("existing", [True, False])
def test_relationship_write_rolls_back_and_stops_after_reopening(chat, tmp_path, source, existing):
    module, event, bot, state, record = chat
    path = tmp_path / "relations.db"
    with sqlite3.connect(str(path)) as db:
        db.execute("CREATE TABLE member_relations (user_id TEXT, target_user_id TEXT, group_id TEXT, interaction_count INTEGER, last_interaction_time INTEGER, UNIQUE(user_id,target_user_id,group_id))")
        if existing:
            db.execute("INSERT INTO member_relations VALUES ('20002','30003','10001',4,1)")
    writes = []
    rollbacks = []

    def on_execute(sql):
        if "INSERT INTO member_relations" in sql:
            writes.append(sql)
            state["mute"] = True

    def reopen():
        rollbacks.append(True)
        state["mute"] = False

    install_async_sqlite(module, path, on_execute, on_rollback=reopen)

    class Message(list):
        def extract_plain_text(self):
            return "A explain this"

    segments = [FakeSegment("text", {"text": "A explain this"})]
    if source == "reply":
        event.reply = types.SimpleNamespace(user_id="30003")
    else:
        segments.append(FakeSegment("at", {"qq": "30003"}))
    segments.append(FakeSegment("at", {"qq": "30004"}))
    event.get_message = lambda: Message(segments)
    run_chat(chat)

    assert len(writes) == 1
    assert rollbacks == [True]
    assert state["mute"] is False
    assert record["tasks"] == []
    assert record["models"] == 0
    with sqlite3.connect(str(path)) as db:
        rows = db.execute("SELECT target_user_id, interaction_count, last_interaction_time FROM member_relations").fetchall()
    assert rows == ([("30003", 4, 1)] if existing else [])


@pytest.mark.parametrize("admin", [True, False])
def test_favor_real_rollback_aborts_deferred_reply_after_reopening(chat, tmp_path, admin):
    module, event, bot, state, record = chat
    path = tmp_path / "favor.db"
    with sqlite3.connect(str(path)) as db:
        db.execute("CREATE TABLE players (user_id TEXT, group_id TEXT, nickname TEXT, favorability INTEGER, level TEXT, last_seen INTEGER, UNIQUE(user_id,group_id))")
        db.execute("INSERT INTO players VALUES ('20002','10001','Tester',10,'Academy',0)")
    writes = []
    rollbacks = []

    def on_execute(sql):
        if "INSERT INTO players" in sql or "UPDATE players" in sql:
            writes.append(sql)
            state["mute"] = True

    def reopen():
        rollbacks.append(True)
        state["mute"] = False

    install_async_sqlite(module, path, on_execute, on_rollback=reopen)
    module.apply_favor_change = record["apply_favor_change"]
    module.ADMIN_QQ = "20002" if admin else "other"
    module.should_update_profile = lambda *args: pytest.fail("rolled-back favor reached profile")
    module.format_favorability_notice = lambda *args: pytest.fail("rolled-back favor formatted")
    run_chat(chat)

    assert writes
    assert rollbacks == [True]
    assert record["models"] == 1
    assert state["mute"] is False
    assert record["memory"] == []
    assert record["sent"] == []
    with sqlite3.connect(str(path)) as db:
        assert db.execute("SELECT favorability, level, last_seen FROM players").fetchone() == (10, "Academy", 0)


@pytest.mark.parametrize("admin", [True, False])
def test_favor_transaction_rolls_back_when_blocked_during_write(chat, tmp_path, admin):
    module, event, bot, state, record = chat
    path = tmp_path / "test.db"
    with sqlite3.connect(str(path)) as db:
        db.execute("CREATE TABLE players (user_id TEXT, group_id TEXT, nickname TEXT, favorability INTEGER, level TEXT, last_seen INTEGER, UNIQUE(user_id,group_id))")
        db.execute("INSERT INTO players VALUES ('20002','10001','Tester',10,'Academy',0)")

    def on_execute(sql):
        if "UPDATE players" in sql or "INSERT INTO players" in sql:
            state["mute"] = True

    install_async_sqlite(module, path, on_execute)

    async def gate():
        return module.is_chat_entry_allowed(event)

    result = asyncio.run(
        record["apply_favor_change"](
            "20002", "10001", "Tester", 5, is_admin=admin, response_allowed=gate
        )
    )
    assert result is None
    assert state["mute"]
    with sqlite3.connect(str(path)) as db:
        assert db.execute("SELECT favorability, last_seen FROM players").fetchone() == (10, 0)


@pytest.mark.parametrize("phase", ["model", "write"])
@pytest.mark.parametrize("route", ["direct", "tool"])
def test_profile_transaction_discards_blocked_result(chat, monkeypatch, tmp_path, phase, route):
    module, event, bot, state, record = chat
    path = tmp_path / "profile.db"
    with sqlite3.connect(str(path)) as db:
        db.execute("CREATE TABLE players (user_id TEXT, group_id TEXT, profile_json TEXT)")
        db.execute("INSERT INTO players VALUES ('20002','10001','{}')")
        db.execute("CREATE TABLE messages (user_id TEXT, group_id TEXT, message TEXT, timestamp INTEGER)")
        db.execute("INSERT INTO messages VALUES ('20002','10001','hello',1)")
        db.execute("CREATE TABLE profile_updates (user_id TEXT, group_id TEXT, old_profile TEXT, new_profile TEXT, trigger_message TEXT, timestamp INTEGER)")

    def on_execute(sql):
        if phase == "write" and "UPDATE players" in sql:
            state["mute"] = True

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            await asyncio.sleep(0)
            if phase == "model":
                state["mute"] = True
            return types.SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": '{"updated":true}'}}]})

    install_async_sqlite(module, path, on_execute)
    module.httpx = types.SimpleNamespace(AsyncClient=lambda **kwargs: Client())

    async def gate():
        return module.is_chat_entry_allowed(event)

    if route == "tool":
        from plugins.arteta_agent.context import ToolContext

        monkeypatch.setattr(profile_actions, "_get_arteta_chat", lambda: module)
        context = ToolContext(
            user_id="20002", group_id="10001", nickname="Tester",
            tool_effects_allowed=gate,
            extra={"level": "Academy", "favorability": 0},
        )
        asyncio.run(profile_actions.update_user_profile_by_llm(context))
    else:
        asyncio.run(module.update_user_profile("20002", "10001", "Tester", "Academy", 0, response_allowed=gate))
    assert state["mute"]
    with sqlite3.connect(str(path)) as db:
        assert db.execute("SELECT profile_json FROM players").fetchone()[0] == "{}"
        assert db.execute("SELECT COUNT(*) FROM profile_updates").fetchone()[0] == 0

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.arteta_agent import registry
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.executor import execute_tool_call_result
from plugins.arteta_agent.planning.plan_builder import build_plan
from plugins.arteta_agent.routing.contextual_tools import (
    detect_contextual_tool_exclusions,
    science_subject_for_text,
)
from plugins.arteta_agent.routing.heuristic_router import route_message
from plugins.arteta_agent.tools import science
from plugins.arteta_agent.trace import new_trace


TOOL_NAME = "solve_science_question"
RETIRED_TOOLS = ("solve_algorithm_problem", "solve_code_question", "solve_math_question")


@pytest.fixture(autouse=True)
def science_registry(monkeypatch):
    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {})
    science.register_tools()


@pytest.fixture
def model_calls(monkeypatch):
    calls = []

    async def solve(system_prompt, user_text):
        calls.append((system_prompt, user_text))
        return "已完成推导与校验。"

    monkeypatch.setattr(science, "_get_arteta_chat", lambda: SimpleNamespace(call_algo_llm=solve))
    return calls


def context(**kwargs):
    values = dict(bot=None, event=None, user_id="user", group_id="group")
    values.update(kwargs)
    return ToolContext(**values)


def tool_call(arguments=None, name=TOOL_NAME):
    return {
        "id": "science-call",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments or {}, ensure_ascii=False)},
    }


def test_only_one_science_schema_with_constrained_subject_and_optional_language():
    science.register_tools()
    tools = registry.build_openai_tools()
    assert [tool["function"]["name"] for tool in tools] == [TOOL_NAME]
    spec = registry.get_tool(TOOL_NAME)
    assert spec.permission == "safe_write"
    assert spec.category == "science"
    assert spec.timeout_seconds == 100.0
    assert spec.parameters["properties"]["subject"]["enum"] == list(science.SCIENCE_SUBJECTS)
    assert spec.parameters["properties"]["subject"]["default"] == "general"
    assert spec.parameters["properties"]["language"]["type"] == "string"
    assert spec.parameters["required"] == []
    assert spec.parameters["additionalProperties"] is False
    assert all(registry.get_tool(name) is None for name in RETIRED_TOOLS)
    assert not hasattr(science, "solve_code_question")
    assert not hasattr(science, "solve_math_question")


@pytest.mark.parametrize("subject", science.SCIENCE_SUBJECTS)
def test_subject_and_language_reach_shared_solver_as_user_data(subject, model_calls):
    ctx = context(raw_message="原始问题", reply_text="引用条件", image_analysis="图中电路")
    result = asyncio.run(execute_tool_call_result(
        tool_call({"question": "求解指定问题", "subject": subject, "language": "Python"}),
        ctx,
    ))
    assert result.status == "ok"
    assert result.permission == "safe_write"
    assert result.pending_action_id == ""
    assert result.content == "已完成推导与校验。"
    system_prompt, user_text = model_calls[0]
    assert "求解指定问题" not in system_prompt
    assert "引用条件" not in system_prompt
    assert "图中电路" not in system_prompt
    assert "题目类型：{0}".format(subject) in user_text
    assert "编程语言：Python" in user_text
    assert "求解指定问题" in user_text
    assert "【引用消息】\n引用条件" in user_text
    assert "【图片内容】\n图中电路" in user_text


@pytest.mark.parametrize("kwargs", [
    {"raw_message": "原始问题"},
    {"reply_text": "引用图片的题目"},
    {"image_analysis": "图片中的题目"},
])
def test_default_subject_and_question_fallbacks(kwargs, model_calls):
    result = asyncio.run(science.solve_science_question(context(**kwargs)))
    assert result == "已完成推导与校验。"
    assert model_calls[0][1].startswith("题目类型：general\n\n")
    assert next(iter(kwargs.values())) in model_calls[0][1]
    assert "编程语言" not in model_calls[0][1]


def test_empty_question_requests_input_without_calling_model(model_calls):
    assert asyncio.run(science.solve_science_question(context())) == "请提供要解答的题目。"
    assert model_calls == []


@pytest.mark.parametrize("question", ["", " ", "\n\t", "\u3000"])
def test_blank_question_uses_raw_message_before_appending_quoted_images(question, model_calls):
    result = asyncio.run(execute_tool_call_result(
        tool_call({"question": question}),
        context(raw_message="计算 x+1", reply_text="条件 x=2", image_analysis="示意图"),
    ))
    assert result.status == "ok"
    assert model_calls[0][1] == "题目类型：general\n\n计算 x+1\n\n【引用消息】\n条件 x=2\n\n【图片内容】\n示意图"


@pytest.mark.parametrize("retired", RETIRED_TOOLS)
def test_retired_disable_blocks_unified_schema_and_executor_until_original_ttl_expires(retired, model_calls):
    from plugins.arteta_agent import behavior_policy, tool_policy

    tool_policy.set_group_tool_block("group", retired, turns=1, reason="temporary science block")
    disabled = tool_policy.get_disabled_tools("group")
    assert retired in disabled and TOOL_NAME in disabled
    assert registry.build_openai_tools(exclude_names=disabled) == []
    assert TOOL_NAME not in tool_policy.get_disabled_tools("other-group")
    assert TOOL_NAME not in behavior_policy.get_disabled_tools("group")
    for subject in science.SCIENCE_SUBJECTS:
        result = asyncio.run(execute_tool_call_result(
            tool_call({"question": "求导 x^2", "subject": subject}), context(),
        ))
        assert result.status == "disabled"
    assert model_calls == []
    tool_policy.consume_group_policy_turn("group")
    assert tool_policy.get_disabled_tools("group") == set()
    assert len(registry.build_openai_tools(exclude_names=tool_policy.get_disabled_tools("group"))) == 1
    result = asyncio.run(execute_tool_call_result(tool_call({"question": "求导 x^2"}), context()))
    assert result.status == "ok"


@pytest.mark.parametrize("retired", RETIRED_TOOLS)
def test_retired_disable_prevents_required_tool_and_model_selected_bypass(retired, monkeypatch, model_calls):
    from plugins.arteta_agent import planner, tool_policy

    tool_policy.set_group_tool_block("group", retired, turns=2)
    calls = []

    async def reply(*args, **kwargs):
        assert TOOL_NAME in kwargs["disabled_tools"]
        calls.append(True)
        if len(calls) == 1:
            return {"role": "assistant", "content": "", "tool_calls": [tool_call({"question": "求导 x^2"})]}
        return {"role": "assistant", "content": "理科工具暂时停用。"}

    monkeypatch.setattr(planner, "call_llm_with_tools", reply)
    trace = new_trace("agent_registry")
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "计算 x+1"}], context(extra={"agent_trace": trace}), "model", "key",
    ))
    assert answer == "理科工具暂时停用。"
    assert model_calls == []
    assert len(trace["tools"]) == 1
    assert trace["tools"][0]["status"] == "disabled"


@pytest.mark.parametrize("arguments", [
    {"subject": "chemistry"},
    {"subject": "algorithm / Python"},
    {"subject": None},
    {"language": 123},
    {"question": []},
    {"group_id": "other-group"},
    {"is_admin": True},
])
def test_invalid_arguments_and_scope_override_are_rejected(arguments, model_calls):
    result = asyncio.run(execute_tool_call_result(tool_call(arguments), context()))
    assert result.status == "invalid_arguments"
    assert model_calls == []


@pytest.mark.parametrize("name", RETIRED_TOOLS)
def test_retired_tools_cannot_bypass_executor(name, model_calls):
    result = asyncio.run(execute_tool_call_result(tool_call(name=name), context()))
    assert result.status == "error"
    assert model_calls == []


def test_public_information_entrypoint_denies_science(model_calls):
    result = asyncio.run(execute_tool_call_result(
        tool_call({"question": "求导"}),
        context(extra={"public_information_only": True}),
    ))
    assert result.status == "error"
    assert result.error_code == "public_information_only"
    assert model_calls == []


def test_disabled_science_tool_is_enforced_for_required_and_model_calls(monkeypatch, model_calls):
    from plugins.arteta_agent import planner

    monkeypatch.setattr("plugins.arteta_agent.executor.get_disabled_tools", lambda group: {TOOL_NAME})
    result = asyncio.run(execute_tool_call_result(tool_call({"question": "求导"}), context()))
    assert result.status == "disabled"
    monkeypatch.setattr("plugins.arteta_agent.service.get_disabled_tools", lambda group: {TOOL_NAME})

    async def reply(*args, **kwargs):
        assert TOOL_NAME in kwargs["disabled_tools"]
        return {"role": "assistant", "content": "理科工具当前停用，请稍后重试。"}

    monkeypatch.setattr(planner, "call_llm_with_tools", reply)
    answer = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "求解 x=1"}], context(), "model", "key",
    ))
    assert answer == "理科工具当前停用，请稍后重试。"
    assert model_calls == []


@pytest.mark.parametrize("text,subject", [
    ("理科解题：请解释这个实验", "general"),
    ("这题怎么解", "general"),
    ("物理题：计算电路中的电压", "physics"),
    ("求解 x^2-1=0", "math"),
    ("x^2-1=0", "math"),
    ("∫ x dx", "math"),
    ("$x^2 + 1$", "math"),
    ("$2+3$", "math"),
    ("$100$", "math"),
    ("$x+y$的结果", "math"),
    ("$a$and $b$", "math"),
    ("$$x^2 + 1$$", "math"),
    (r"\(x+1\)", "math"),
    (r"\[2^3\]", "math"),
    (r"求值 $\frac{1}{2}$", "math"),
    ("计算 2^3", "math"),
    ("计算 x+1", "math"),
    ("计算 x + y", "math"),
    ("算一下 2.5^3", "math"),
    ("计算 2**3", "math"),
    ("计算 -2^3", "math"),
    ("计算 (x+1)/2", "math"),
    ("计算 3−1", "math"),
    ("计算 1-0 等于多少", "math"),
    ("这道题 1-0 怎么算", "math"),
    ("这道题怎么做", "general"),
    ("LeetCode 两数之和，用 Python", "algorithm"),
    ("分析动态规划的复杂度", "algorithm"),
    ("Python 代码报错", "code"),
    ("```javascript\nthrow Error()\n```", "code"),
])
def test_all_science_routes_share_subject_detection_and_direct_required_tool(text, subject):
    messages = [{"role": "user", "content": text}]
    ctx = context(raw_message=text)
    assert science_subject_for_text(text) == subject
    decision = route_message(messages, ctx)
    plan = build_plan(decision, ctx)
    assert [call.name for call in plan.required_tools] == [TOOL_NAME]
    assert plan.required_tools[0].arguments == {"question": text, "subject": subject}
    assert plan.constraints["execute_single_required_tool"] is True
    assert plan.constraints["direct_tool_response"] is True
    assert TOOL_NAME not in detect_contextual_tool_exclusions(messages, ctx)
    visible = registry.build_openai_tools(exclude_names=detect_contextual_tool_exclusions(messages, ctx))
    assert [tool["function"]["name"] for tool in visible] == [TOOL_NAME]
    assert visible[0]["function"]["parameters"]["properties"]["subject"]["enum"] == list(science.SCIENCE_SUBJECTS)


@pytest.mark.parametrize("text", [
    "1-0", "2:1", "3比0", "@阿尔特塔 老子1-0",
    "阿森纳 3比0 赢几个", "比分 2:1 你觉得怎么样",
    "阿森纳 3比0，奖金 $100",
    "阿森纳 3比0，奖金 $100 和 $200",
    "阿森纳 3比0，奖金 $100.50、$200.75。",
    "阿森纳 3比0，奖金 $100,$200;$300!",
    "阿森纳 3比0，奖金 $ 100 和 $ 200",
    "阿森纳 3比0，奖金 $100 和 $-200",
    "阿森纳 3比0，奖金 $.50 和 $.75",
    "阿森纳 3比0，奖金 $100 和 $ +200",
    "Arsenal 3:0, bonuses $100 and $200.",
    "Arsenal 3:0, bonuses US$1,000.50, US$2,000.75.",
    r"Arsenal 3:0, bonuses \$100 and \$200.",
    "这题阿森纳 3比0，你觉得呢", "这道题比分 2:1，太简单了", "题目公布的比分是 1-0",
])
def test_scorelines_neither_force_nor_expose_science(text, monkeypatch, model_calls):
    from plugins.arteta_agent import planner

    messages = [{"role": "user", "content": text}]
    ctx = context(extra={"agent_trace": new_trace("agent_registry")})
    assert science_subject_for_text(text) == ""
    assert TOOL_NAME not in [call.name for call in route_message(messages, ctx).required_tools]
    assert TOOL_NAME in detect_contextual_tool_exclusions(messages, ctx)
    assert registry.build_openai_tools(exclude_names=detect_contextual_tool_exclusions(messages, ctx)) == []

    async def reply(*args, **kwargs):
        assert TOOL_NAME in kwargs["disabled_tools"]
        return {"role": "assistant", "content": "这是比分聊天。"}

    monkeypatch.setattr(planner, "call_llm_with_tools", reply)
    result = asyncio.run(planner.run_agent_loop(messages, ctx, "model", "key"))
    assert result == "这是比分聊天。"
    assert ctx.extra["agent_trace"]["tools"] == []
    assert model_calls == []


@pytest.mark.parametrize("text", [
    "奖金 $100 和 $200", "$100 $200", "$100.50，$200.75！", "$100, $200, $300",
    "这个多少钱？$100 or $200?", "Bonuses: $100 and $200.", "I paid $1,000.50; she paid $2,000.75.",
    "这题太简单了", "这道题真有趣", "题目今天公布了",
])
def test_casual_question_references_and_currency_do_not_force_direct_science_plan(text):
    messages = [{"role": "user", "content": text}]
    ctx = context(raw_message=text)
    assert science_subject_for_text(text) == ""
    decision = route_message(messages, ctx)
    assert TOOL_NAME not in [call.name for call in decision.required_tools]
    assert not build_plan(decision, ctx).constraints.get("direct_tool_response")


@pytest.mark.parametrize("subject,text", [
    ("general", "这题怎么解"),
    ("physics", "物理电路题"),
    ("math", "求导 x^2"),
    ("math", "计算 2^3"),
    ("math", "计算 x+1"),
    ("algorithm", "LeetCode 两数之和"),
    ("code", "Python 报错"),
])
def test_required_tool_returns_shared_solver_answer_and_records_subject(subject, text, monkeypatch, model_calls):
    from plugins.arteta_agent import planner

    async def unexpected_model(*args, **kwargs):
        raise AssertionError("Required science tool should answer directly")

    monkeypatch.setattr(planner, "call_llm_with_tools", unexpected_model)
    trace = new_trace("agent_registry")
    ctx = context(reply_text="引用图片：已知条件", image_analysis="示意图", extra={"agent_trace": trace})
    result = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": text}], ctx, "model", "key",
    ))
    assert result == "已完成推导与校验。"
    assert len(model_calls) == 1
    assert "题目类型：{0}".format(subject) in model_calls[0][1]
    assert "引用图片：已知条件" in model_calls[0][1]
    assert "示意图" in model_calls[0][1]
    assert len(trace["tools"]) == 1
    assert trace["tools"][0]["name"] == TOOL_NAME
    assert trace["tools"][0]["arg_keys"] == ["question", "subject"]
    assert trace["tools"][0]["permission"] == "safe_write"
    assert trace["tools"][0]["status"] == "ok"


@pytest.mark.parametrize("failure,status", [
    (RuntimeError("private detail"), "error"),
    (asyncio.TimeoutError(), "timeout"),
])
def test_solver_failures_are_typed_and_do_not_leak_exception_details(failure, status, monkeypatch):
    async def fail(*args):
        raise failure

    monkeypatch.setattr(science, "_get_arteta_chat", lambda: SimpleNamespace(call_algo_llm=fail))
    trace = new_trace("agent_registry")
    result = asyncio.run(execute_tool_call_result(
        tool_call({"question": "求导", "subject": "math"}),
        context(extra={"agent_trace": trace}),
    ))
    assert result.status == status
    assert "private detail" not in result.content
    assert trace["tools"][0]["status"] == status


def test_required_solver_failure_returns_visible_error_without_second_model_call(monkeypatch):
    from plugins.arteta_agent import planner

    async def fail(*args):
        raise RuntimeError("private detail")

    async def unexpected_model(*args, **kwargs):
        raise AssertionError("A failed required tool must not silently change solving paths")

    monkeypatch.setattr(science, "_get_arteta_chat", lambda: SimpleNamespace(call_algo_llm=fail))
    monkeypatch.setattr(planner, "call_llm_with_tools", unexpected_model)
    trace = new_trace("agent_registry")
    result = asyncio.run(planner.run_agent_loop(
        [{"role": "user", "content": "求解 x=1"}],
        context(extra={"agent_trace": trace}), "model", "key",
    ))
    assert result.startswith("[ToolError] solve_science_question failed")
    assert "private detail" not in result
    assert trace["tools"][0]["status"] == "error"


def test_science_timeout_still_cancels_shared_solver(monkeypatch):
    from plugins.arteta_agent import executor

    cancelled = []

    async def allowed(*args):
        return None

    async def wait(*args):
        try:
            await asyncio.Future()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(science, "_get_arteta_chat", lambda: SimpleNamespace(call_algo_llm=wait))
    monkeypatch.setattr(executor, "_recheck_disabled_tool", allowed)
    registry.get_tool(TOOL_NAME).timeout_seconds = 0.01
    result = asyncio.run(execute_tool_call_result(
        tool_call({"question": "物理题", "subject": "physics"}), context(),
    ))
    assert result.status == "timeout"
    assert cancelled == [True]


def test_legacy_algorithm_adapter_forwards_language_to_only_implementation(model_calls):
    result = asyncio.run(science.solve_algorithm_problem(context(), question="two sum", language="C++"))
    assert result == "已完成推导与校验。"
    assert "题目类型：algorithm\n编程语言：C++" in model_calls[0][1]
    assert registry.get_tool("solve_algorithm_problem") is None


@pytest.mark.parametrize("command", ["算法", "代码", "leetcode", "战术演练", "算法题", "amath", "物理", "数学", "计算"])
@pytest.mark.parametrize("reply_object", [False, True])
def test_legacy_command_aliases_keep_quoted_images_and_memory(command, reply_object, model_calls):
    class Finished(Exception):
        pass

    class Message(list):
        def extract_plain_text(self):
            return command

    class Event:
        group_id = 123
        sender = SimpleNamespace(card="player", nickname="player")
        reply = SimpleNamespace(message_id=456) if reply_object else None

        def get_message(self):
            return Message([] if reply_object else [SimpleNamespace(type="reply", data={"id": "456"})])

        def get_user_id(self):
            return "user"

    memories = []
    quoted_requests = []

    async def quoted_chain(bot, message_id):
        quoted_requests.append(message_id)
        return "【图片内容】图中给定题目条件"

    async def finish(message):
        raise Finished()

    tree = ast.parse(Path("plugins/arteta_chat.py").read_text(encoding="utf-8"))
    registration = next(
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "algo_cmd" for target in node.targets)
    )
    assert ast.literal_eval(registration.args[0]) == "算法"
    aliases = ast.literal_eval(next(item.value for item in registration.keywords if item.arg == "aliases"))
    assert command == "算法" or command in aliases
    handler = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_algo")
    handler.decorator_list = []
    namespace = {
        "Bot": object, "MessageEvent": Event, "GroupMessageEvent": Event, "ToolContext": ToolContext,
        "is_bot_enabled": lambda: True, "fetch_quoted_chain": quoted_chain, "ADMIN_QQ": "admin",
        "algo_cmd": SimpleNamespace(finish=finish), "Message": str,
        "needs_html_render": lambda text: False, "text_to_tactical_board": lambda text: b"image",
        "MessageSegment": SimpleNamespace(image=lambda data: ("image", data)),
        "FinishedException": Finished, "logger": logging.getLogger(__name__),
        "memory_store": SimpleNamespace(add_memory=lambda *args, **kwargs: memories.append((args, kwargs))),
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "plugins/arteta_chat.py", "exec"), namespace)
    with pytest.raises(Finished):
        asyncio.run(namespace["handle_algo"](None, Event()))
    assert quoted_requests == [456]
    assert len(model_calls) == 1
    assert "图中给定题目条件" in model_calls[0][1]
    assert len(memories) == 1
    assert memories[0][0][:2] == ("123", "user")
    assert "图中给定题目条件" in memories[0][0][2]
    assert memories[0][0][3] == "已完成推导与校验。"

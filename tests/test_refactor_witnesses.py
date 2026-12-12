import ast
import asyncio
import logging
import subprocess
import re
from pathlib import Path
from types import SimpleNamespace

from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.result import ToolResult
from plugins.arteta_agent.runtime.config import AgentRunConfig
from plugins.arteta_agent.runtime.state import AgentState
from test_arteta_memory import FakeMemoryCollection
from tools.prove_agent_invariants import obligations


ROOT = Path(__file__).resolve().parents[1]


def baseline_source(relative_path):
    return subprocess.check_output(
        ["git", "show", "f6da0d7:" + relative_path], cwd=str(ROOT),
    ).decode("utf-8")


def test_baseline_memory_reproduces_duplicate_id_and_lost_reply():
    tree = ast.parse(baseline_source("plugins/arteta_memory.py"))
    selected = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        and node.name in {"_dedupe_aliases", "build_memory_document", "MemoryStore"}
    ]
    namespace = {
        "MAX_DOC_LENGTH": 1000, "time": SimpleNamespace(time=lambda: 1234.5),
        "logger": logging.getLogger("baseline-memory"),
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), "<baseline-memory>", "exec"), namespace)
    store = namespace["MemoryStore"]()
    store._ready = True
    store.collection = FakeMemoryCollection()
    for _ in range(2):
        store.add_memory("group", "user", "hello", "reply")
    assert store.collection.rows[0]["id"] == store.collection.rows[1]["id"]
    store.add_memory("group", "user", "hello", "reply", nickname="x" * 1200)
    assert "Assistant:" not in store.collection.rows[-1]["document"]


def test_baseline_parallel_runtime_reproduces_budget_counterexample():
    namespace = {"__package__": "plugins.arteta_agent.runtime"}
    exec(compile(baseline_source("plugins/arteta_agent/runtime/runner.py"), "<baseline-runner>", "exec"), namespace)
    executed = []

    async def model(messages, state):
        return {"role": "assistant", "content": "done"}

    async def execute(call, ctx):
        executed.append(call["id"])
        return ToolResult(name="read", permission="safe_read", status="ok", content="ok")

    runner = namespace["AgentRuntimeRunner"](model, tool_executor=execute)
    runner._is_parallel_safe_read_call = lambda call: True
    runner._concurrency_group = lambda call: ""
    calls = [
        {"id": str(index), "function": {"name": "read", "arguments": '{"index": ' + str(index) + "}"}}
        for index in range(2)
    ]
    state = AgentState(messages=[], ctx=ToolContext(bot=None, event=None, user_id="u", group_id="g"))
    config = AgentRunConfig(max_tool_calls=1, max_parallel_tools=2, stop_after_initial_tools=True)
    asyncio.run(runner.run(state, config, calls))
    assert len(executed) == 2
    assert state.tool_call_count > config.max_tool_calls


def test_formal_obligations_have_expected_results():
    results = obligations()
    assert len(results) == 11
    for result in results:
        expected = "counterexample" if result["name"].startswith("historical.") else "proved_model"
        assert result["status"] == expected, result


def test_historical_fix_ledger_names_real_checks_for_every_baseline_fix():
    commits = set(subprocess.check_output([
        "git", "log", "f6da0d7", "--format=%h", "--grep=^fix", "--regexp-ignore-case",
    ], cwd=str(ROOT)).decode("utf-8").splitlines())
    ledger = (ROOT / "Docs/dev/refactor-evidence.md").read_text(encoding="utf-8")
    rows = {}
    for line in ledger.splitlines():
        cells = line.split("|")
        if len(cells) >= 5 and re.fullmatch(r"[a-f0-9]{7}", cells[1].strip()):
            rows[cells[1].strip()] = re.findall(r"\btest_[A-Za-z0-9_]+\b", cells[3])
    assert commits <= set(rows)
    checks = {
        node.name for path in (ROOT / "tests").rglob("test_*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for commit in commits:
        assert rows[commit], commit
        assert set(rows[commit]) <= checks, (commit, rows[commit])

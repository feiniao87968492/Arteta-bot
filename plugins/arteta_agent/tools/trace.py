from functools import partial

from ..context import ToolContext
from ..behavior_policy import policy_read_snapshot
from ..policy.io import read_policy
from ..registry import ToolSpec, ensure_tool
from ..trace import format_trace_block


def show_agent_trace(ctx: ToolContext) -> str:
    # Trace is exposed as a read-only tool so testers can ask the agent to
    # reveal the current sanitized execution timeline on demand.
    trace = (ctx.extra or {}).get("agent_trace")
    snapshot = (ctx.extra or {}).get("policy_request_snapshot")
    with policy_read_snapshot(snapshot):
        block = format_trace_block(trace)
    return block or "[Agent Trace]\n当前请求还没有可展示的工具调用记录。"


async def show_agent_trace_async(ctx: ToolContext) -> str:
    return await read_policy(partial(show_agent_trace, ctx))


def register_tools() -> None:
    # Test visualization tool: lets the agent answer "show trace" requests
    # without exposing prompts, secrets, raw args, or full tool results.
    ensure_tool(ToolSpec(
        name="show_agent_trace",
        description="展示当前请求的脱敏 Agent Trace，用于测试可视化；不会输出 prompt、密钥、完整参数或完整工具结果。",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=show_agent_trace_async,
        permission="safe_read",
        category="debug",
        timeout_seconds=5.0,
    ))

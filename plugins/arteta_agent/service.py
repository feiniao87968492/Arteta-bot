import asyncio
import logging
import sqlite3
from dataclasses import dataclass, field
from functools import partial
from typing import List, Optional, Set

from .context import ToolContext
from .behavior_policy import snapshot_policy_state, policy_read_snapshot
from .ui_preferences import snapshot_text_preferences
from .permissions import policy_tool_recovery_allowed
from .planning.execution import (
    initial_tool_calls_from_plan,
    initial_tool_dependencies_from_plan,
    should_execute_initial_plan,
)
from .planning.plan_builder import build_plan
from .policy.service import consume_policy_turn_if_needed, should_consume_policy_turn
from .policy.service import mood_emoji_enabled
from .policy import store
from .policy.io import read_policy
from .registry import get_tool, list_enabled_tools
from .response.composer import compose_final_response, compose_trace_response
from .response.contract import append_reply_contract, effective_temperature
from .runtime.confirmation import (
    detect_pending_action_confirmation_id,
    execute_explicit_pending_action_confirmation,
)
from .runtime.service import run_loop_from_state, run_runtime_loop_from_state
from .routing.contextual_tools import detect_contextual_tool_exclusions
from .routing.heuristic_router import route_message
from .tool_policy import get_disabled_tools


logger = logging.getLogger(__name__)


@dataclass
class PreparedAgentRun:
    state: List[dict]
    trace: Optional[dict]
    disabled_tools: Set[str]
    consume_policy_turn: bool
    artifact_markers: List[str] = field(default_factory=list)
    expiring_policy_snapshot: dict = field(default_factory=dict)
    policy_snapshot: dict = field(default_factory=dict)


@dataclass
class AgentRequest:
    messages: List[dict]
    ctx: ToolContext
    model: str
    api_key: str
    api_url: str
    max_rounds: int
    trace: Optional[dict]
    temperature: float
    request_timeout: float
    model_call_timeout: float
    max_tool_calls: int
    max_same_tool_call_repeats: int
    max_total_observation_chars: int
    chat_model_call: object
    progress_observer: object = None


def prepare_agent_run(
    messages,
    ctx: ToolContext,
    trace,
    disabled_tools=None,
    policy_snapshot=None,
) -> PreparedAgentRun:
    state = append_reply_contract(messages)
    ctx.extra = dict(ctx.extra or {})
    policy_snapshot = policy_snapshot or snapshot_policy_state(ctx.group_id)
    if trace is None:
        trace = (getattr(ctx, "extra", {}) or {}).get("agent_trace")
    if trace is not None:
        ctx.extra = dict(ctx.extra or {})
        ctx.extra["agent_trace"] = trace
        trace.setdefault("group_id", ctx.group_id)
    with policy_read_snapshot(policy_snapshot):
        disabled = {name for name in get_disabled_tools(ctx.group_id) if not policy_tool_recovery_allowed(ctx, name)}
    disabled.update(disabled_tools or set())
    return PreparedAgentRun(
        state=state,
        trace=trace,
        disabled_tools=disabled,
        consume_policy_turn=bool(policy_snapshot["expiring"]["policies"] or policy_snapshot["expiring"]["phrases"]),
        expiring_policy_snapshot=policy_snapshot["expiring"],
        policy_snapshot=policy_snapshot,
    )


def finish_agent_run(value: str, ctx: ToolContext, prepared: PreparedAgentRun, consume=True) -> str:
    ctx.extra = dict(ctx.extra or {})
    ctx.extra["render_policy_snapshot"] = snapshot_text_preferences(ctx.group_id, prepared.policy_snapshot)
    if consume:
        try:
            consume_policy_turn_if_needed(ctx.group_id, prepared.consume_policy_turn, snapshot=prepared.expiring_policy_snapshot)
            ctx.extra["policy_turn_consumption"] = "consumed" if prepared.consume_policy_turn else "not_needed"
        except (sqlite3.Error, OSError) as error:
            ctx.extra["policy_turn_consumption"] = "not_consumed_busy" if store.is_busy_error(error) else "not_consumed_unavailable"
            logger.warning("Policy turn not consumed (%s); generated reply retained", type(error).__name__)
    return compose_final_response(
        value,
        artifacts=prepared.artifact_markers,
        trace=prepared.trace,
    )


async def complete_agent_run(value: str, ctx: ToolContext, prepared: PreparedAgentRun) -> str:
    ctx.extra = dict(ctx.extra or {})
    ctx.extra["policy_turn_consumption"] = "not_needed"
    if prepared.consume_policy_turn:
        consume = partial(consume_policy_turn_if_needed, ctx.group_id, True, snapshot=prepared.expiring_policy_snapshot)
        for attempt in range(3):
            try:
                await asyncio.get_running_loop().run_in_executor(None, consume)
                ctx.extra["policy_turn_consumption"] = "consumed"
                break
            except (sqlite3.Error, OSError) as error:
                if not store.is_busy_error(error) or attempt == 2:
                    ctx.extra["policy_turn_consumption"] = "not_consumed_busy" if store.is_busy_error(error) else "not_consumed_unavailable"
                    logger.warning("Policy turn not consumed (%s); generated reply retained", type(error).__name__)
                    break
                else:
                    await asyncio.sleep(0.02 * (attempt + 1))
    return finish_agent_run(value, ctx, prepared, consume=False)


def required_current_information_call_ids(plan, planned_calls) -> List[str]:
    if not (getattr(plan, "constraints", {}) or {}).get("current_information_required"):
        return []
    required_names = set((getattr(plan, "constraints", {}) or {}).get("required_current_information_tool_names") or [])
    if not required_names:
        return []
    result = []
    for call in list(planned_calls or []):
        function = (call or {}).get("function") or {}
        if str(function.get("name") or "") in required_names:
            call_id = str((call or {}).get("id") or "")
            if call_id:
                result.append(call_id)
    return result


async def run_agent_request(request: AgentRequest) -> str:
    allowed = {"safe_read", "safe_write", "confirm_write", "admin_action"}
    ctx = request.ctx
    ctx.extra = dict(ctx.extra or {})
    ctx._policy_write_actions = {}
    try:
        policy_snapshot = await read_policy(partial(snapshot_policy_state, ctx.group_id))
    except (sqlite3.Error, OSError, asyncio.TimeoutError) as error:
        ctx.extra["policy_store_status"] = "unavailable"
        logger.warning("Policy snapshot unavailable (%s); request stopped before execution", type(error).__name__)
        return "行为策略暂时不可用，请稍后重试。此次未执行工具或生成回复。"
    with policy_read_snapshot(policy_snapshot):
        request.temperature = effective_temperature(ctx.group_id, request.temperature)
    disabled_tools = set()
    if (ctx.extra or {}).get("public_information_only"):
        allowed = {"safe_read"}
        disabled_tools = set(disabled_tools) | {
            tool.name for tool in list_enabled_tools()
            if tool.permission != "safe_read" or tool.category not in {"web", "football"}
        }
    prepared = prepare_agent_run(request.messages, ctx, request.trace, disabled_tools, policy_snapshot=policy_snapshot)
    state = prepared.state
    trace = prepared.trace
    disabled_tools = prepared.disabled_tools

    confirmed_action_id = detect_pending_action_confirmation_id(state)
    if confirmed_action_id:
        return await execute_explicit_pending_action_confirmation(confirmed_action_id, ctx, trace)

    schema_excluded_tools = set(disabled_tools) | detect_contextual_tool_exclusions(state, ctx)

    route_decision = route_message(state, ctx)
    is_tool_available = lambda name: get_tool(name) is not None
    with policy_read_snapshot(policy_snapshot):
        initial_plan = build_plan(
            route_decision,
            ctx,
            disabled_tools=disabled_tools,
            is_tool_available=is_tool_available,
        )
    planned_initial_calls = initial_tool_calls_from_plan(initial_plan, disabled_tools, is_tool_available)
    planned_tool_dependencies = initial_tool_dependencies_from_plan(initial_plan, planned_initial_calls)
    required_current_call_ids = required_current_information_call_ids(initial_plan, planned_initial_calls)
    if planned_initial_calls and should_execute_initial_plan(initial_plan, disabled_tools, is_tool_available):
        initial_result = await run_runtime_loop_from_state(
            state,
            ctx,
            request.model,
            request.api_key,
            request.api_url,
            allowed,
            schema_excluded_tools,
            disabled_tools,
            request.max_rounds,
            trace,
            request.temperature,
            request.request_timeout,
            request.model_call_timeout,
            prepared.artifact_markers,
            max_tool_calls=request.max_tool_calls,
            max_same_tool_call_repeats=request.max_same_tool_call_repeats,
            max_total_observation_chars=request.max_total_observation_chars,
            initial_tool_calls=planned_initial_calls,
            stop_after_initial_tools=bool(
                initial_plan.constraints.get("direct_trace_response")
                or initial_plan.constraints.get("direct_tool_response")
            ),
            tool_call_dependencies=planned_tool_dependencies,
            current_information_required=bool(initial_plan.constraints.get("current_information_required")),
            freshness_mode=str(getattr(route_decision.freshness, "mode", "") or "none"),
            freshness_reason_codes=list(getattr(route_decision.freshness, "reason_codes", []) or []),
            required_current_information_tool_call_ids=required_current_call_ids,
            chat_model_call=request.chat_model_call,
            emoji_enabled=mood_emoji_enabled,
            progress_observer=request.progress_observer,
        )
        if initial_plan.constraints.get("direct_trace_response"):
            return await complete_agent_run(compose_trace_response(trace), ctx, prepared)
        return await complete_agent_run(initial_result, ctx, prepared)

    return await complete_agent_run(await run_loop_from_state(
        state,
        ctx,
        request.model,
        request.api_key,
        request.api_url,
        allowed,
        schema_excluded_tools,
        disabled_tools,
        request.max_rounds,
        trace,
        request.temperature,
        request.request_timeout,
        request.model_call_timeout,
        prepared.artifact_markers,
        max_tool_calls=request.max_tool_calls,
        max_same_tool_call_repeats=request.max_same_tool_call_repeats,
        max_total_observation_chars=request.max_total_observation_chars,
        chat_model_call=request.chat_model_call,
        emoji_enabled=mood_emoji_enabled,
        progress_observer=request.progress_observer,
    ), ctx, prepared)

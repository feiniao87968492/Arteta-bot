import asyncio
import logging
from dataclasses import dataclass, field
from functools import partial
from typing import List, Optional, Set

from .context import ToolContext, is_context_free_public_read
from .behavior_policy import (
    MAX_POLICY_METADATA_CHARS,
    snapshot_policy_state,
    policy_read_snapshot,
    validate_policy_key,
    validate_policy_value,
)
from .policy.styles import normalize_style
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
from .policy.write_guard import WriteGuard, guarded_write
from .registry import get_tool, list_enabled_tools
from .response.composer import compose_final_response, compose_trace_response, compose_current_information_unavailable_response
from .response.contract import append_reply_contract, effective_temperature
from .runtime.confirmation import (
    detect_pending_action_confirmation_id,
    execute_explicit_pending_action_confirmation,
)
from .runtime.service import run_loop_from_state, run_runtime_loop_from_state
from .routing.contextual_tools import detect_contextual_tool_exclusions
from .routing.heuristic_router import route_message
from .tool_policy import get_disabled_tools
from .tools.behavior_policy import policy_write_scope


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
    policy_turn: object = None


@dataclass
class PolicyTurnCompletion:
    group_id: str
    user_id: str
    snapshot: Optional[dict] = None
    deferred: bool = False
    attempted: bool = False
    status: str = "not_needed"
    write_actions: dict = field(default_factory=dict)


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
    policy_snapshot: Optional[dict] = None
    policy_turn: Optional[PolicyTurnCompletion] = None


def validate_request_policy_snapshot(snapshot):
    for key, item in list(snapshot["items"].items()):
        if not isinstance(key, str):
            raise ValueError("Invalid internal policy key")
        validate_policy_key(key)
        if not isinstance(item, dict) or "value" not in item or item.get("key", key) != key:
            raise ValueError("Invalid internal policy item")
        if set(item) - {"key", "value", "mode", "reason", "source", "ttl_turns"}:
            raise ValueError("Invalid internal policy fields")
        item["value"] = validate_policy_value(key, item["value"])
        if item.get("mode", "soft") not in ("soft", "hard"):
            raise ValueError("Invalid internal policy mode")
        for name in ("reason", "source"):
            metadata = item.get(name, "")
            if not isinstance(metadata, str) or len(metadata) > MAX_POLICY_METADATA_CHARS:
                raise ValueError("Invalid internal policy metadata")
        if "ttl_turns" in item and (type(item["ttl_turns"]) is not int or not 1 <= item["ttl_turns"] <= 100):
            raise ValueError("Invalid internal policy expiry")
    for index, rule in enumerate(snapshot["phrase_styles"]):
        if not isinstance(rule, dict) or not isinstance(rule.get("phrase"), str) or not rule["phrase"].strip():
            raise ValueError("Invalid internal phrase rule")
        allowed = {"phrase", "color", "bold", "font_size", "font_scale", "mode", "source", "reason", "ttl_turns"}
        if set(rule) - allowed:
            raise ValueError("Invalid internal phrase fields")
        normalized = normalize_style(rule, allow_metadata=True)
        normalized["phrase"] = rule["phrase"]
        snapshot["phrase_styles"][index] = normalized
        if rule.get("mode", "soft") not in ("soft", "hard"):
            raise ValueError("Invalid internal phrase mode")
        for name in ("reason", "source"):
            metadata = rule.get(name, "")
            if not isinstance(metadata, str) or len(metadata) > MAX_POLICY_METADATA_CHARS:
                raise ValueError("Invalid internal phrase metadata")
        if "ttl_turns" in rule and (type(rule["ttl_turns"]) is not int or not 1 <= rule["ttl_turns"] <= 100):
            raise ValueError("Invalid internal phrase expiry")
    if set(snapshot["expiring"]) != {"policies", "phrases"}:
        raise ValueError("Invalid internal policy revision fields")
    for kind, rows in snapshot["expiring"].items():
        if not isinstance(rows, list) or any(
                not isinstance(row, (list, tuple)) or len(row) != 2
                or not all(isinstance(field, str) for field in row) for row in rows):
            raise ValueError("Invalid internal policy revisions")
        if kind == "policies":
            for key, revision in rows:
                if not key:
                    raise ValueError("Invalid internal policy key")
                validate_policy_key(key)
        elif any(not phrase for phrase, revision in rows):
            raise ValueError("Invalid internal phrase revision")
    return snapshot


async def load_request_policy_snapshot(ctx, snapshot=None, policy_turn=None):
    group_id = str(ctx.group_id or "global")
    if policy_turn is not None:
        if policy_turn.group_id != str(ctx.group_id) or policy_turn.user_id != str(ctx.user_id):
            raise ValueError("Policy completion state belongs to another request scope")
        snapshot = policy_turn.snapshot if policy_turn.snapshot is not None else snapshot
    if snapshot is None:
        if is_context_free_public_read(ctx):
            snapshot = {"group_id": group_id, "items": {}, "phrase_styles": [], "expiring": {"policies": [], "phrases": []}}
        else:
            snapshot = await read_policy(partial(snapshot_policy_state, ctx.group_id))
    if (not isinstance(snapshot, dict) or snapshot.get("group_id") != group_id
            or not isinstance(snapshot.get("items"), dict)
            or not isinstance(snapshot.get("phrase_styles"), list)
            or not isinstance(snapshot.get("expiring"), dict)):
        raise ValueError("Invalid internal request policy snapshot")
    snapshot = validate_request_policy_snapshot(snapshot)
    if policy_turn is not None:
        policy_turn.snapshot = snapshot
    return snapshot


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


def _policy_turn_is_simulation(ctx):
    return bool((ctx.extra or {}).get("public_information_only") or (ctx.extra or {}).get("dashboard_simulation"))


def finish_agent_run(value: str, ctx: ToolContext, prepared: PreparedAgentRun, consume=True) -> str:
    ctx.extra = dict(ctx.extra or {})
    ctx.extra["render_policy_snapshot"] = snapshot_text_preferences(ctx.group_id, prepared.policy_snapshot)
    if consume and _policy_turn_is_simulation(ctx):
        ctx.extra["policy_turn_consumption"] = "not_consumed_simulation"
    elif consume:
        try:
            consume_policy_turn_if_needed(ctx.group_id, prepared.consume_policy_turn, snapshot=prepared.expiring_policy_snapshot)
            ctx.extra["policy_turn_consumption"] = "consumed" if prepared.consume_policy_turn else "not_needed"
        except (store.sqlite3.Error, OSError, ValueError) as error:
            ctx.extra["policy_turn_consumption"] = "not_consumed_busy" if store.is_busy_error(error) else "not_consumed_unavailable"
            logger.warning("Policy turn not consumed (%s); generated reply retained", type(error).__name__)
    return compose_final_response(
        value,
        artifacts=prepared.artifact_markers,
        trace=prepared.trace,
    )


async def complete_agent_run(value: str, ctx: ToolContext, prepared: PreparedAgentRun) -> str:
    if prepared.policy_turn is not None and prepared.policy_turn.deferred:
        return finish_agent_run(value, ctx, prepared, consume=False)
    await complete_policy_turn(ctx, prepared.policy_snapshot, prepared.policy_turn)
    return finish_agent_run(value, ctx, prepared, consume=False)


async def complete_policy_turn(ctx, snapshot, policy_turn=None):
    ctx.extra = dict(ctx.extra or {})
    if policy_turn is not None:
        if policy_turn.group_id != str(ctx.group_id) or policy_turn.user_id != str(ctx.user_id):
            raise ValueError("Policy completion state belongs to another request scope")
        if policy_turn.attempted:
            ctx.extra["policy_turn_consumption"] = policy_turn.status
            return
        policy_turn.attempted = True
    ctx.extra["policy_turn_consumption"] = "not_needed"
    if _policy_turn_is_simulation(ctx):
        ctx.extra["policy_turn_consumption"] = "not_consumed_simulation"
        if policy_turn is not None:
            policy_turn.status = ctx.extra["policy_turn_consumption"]
        return
    expiring = snapshot["expiring"]
    if expiring["policies"] or expiring["phrases"]:
        guard = WriteGuard()

        def consume():
            with guarded_write(guard):
                consume_policy_turn_if_needed(ctx.group_id, True, snapshot=expiring)

        try:
            await read_policy(consume)
            ctx.extra["policy_turn_consumption"] = "consumed"
        except (asyncio.TimeoutError, asyncio.CancelledError) as error:
            guard.cancelled.set()
            ctx.extra["policy_turn_consumption"] = "not_confirmed_cancelled" if isinstance(error, asyncio.CancelledError) else "not_confirmed_timeout"
            if policy_turn is not None:
                policy_turn.status = ctx.extra["policy_turn_consumption"]
            if isinstance(error, asyncio.CancelledError):
                raise
            logger.warning("Policy consumption outcome unknown (%s); generated reply retained, no automatic replay", type(error).__name__)
        except (store.sqlite3.Error, OSError, ValueError) as error:
            ctx.extra["policy_turn_consumption"] = "not_consumed_busy" if store.is_busy_error(error) else "not_consumed_unavailable"
            logger.warning("Policy turn not consumed (%s); generated reply retained", type(error).__name__)
    if policy_turn is not None:
        policy_turn.status = ctx.extra["policy_turn_consumption"]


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
    actions = request.policy_turn.write_actions if request.policy_turn is not None else {}
    with policy_write_scope(request.ctx, actions):
        return await _run_agent_request(request)


async def _run_agent_request(request: AgentRequest) -> str:
    allowed = {"safe_read", "safe_write", "confirm_write", "admin_action"}
    ctx = request.ctx
    ctx.extra = dict(ctx.extra or {})
    empty_snapshot = {"group_id": str(ctx.group_id or "global"), "items": {}, "phrase_styles": [], "expiring": {"policies": [], "phrases": []}}
    ctx.extra["policy_request_snapshot"] = empty_snapshot
    ctx.extra["render_policy_snapshot"] = {"group_id": str(ctx.group_id), "rules": [], "body": {}}
    try:
        policy_snapshot = await load_request_policy_snapshot(ctx, request.policy_snapshot, request.policy_turn)
        render_snapshot = snapshot_text_preferences(ctx.group_id, policy_snapshot)
    except (store.sqlite3.Error, OSError, asyncio.TimeoutError, ValueError, TypeError, OverflowError, RecursionError) as error:
        ctx.extra["policy_store_status"] = "unavailable"
        logger.warning("Policy snapshot unavailable (%s); request stopped before execution", type(error).__name__)
        return "行为策略暂时不可用，请稍后重试。此次未执行工具或生成回复。"
    ctx.extra["policy_request_snapshot"] = policy_snapshot
    ctx.extra["render_policy_snapshot"] = render_snapshot

    def request_emoji_enabled(group_id):
        with policy_read_snapshot(policy_snapshot):
            return mood_emoji_enabled(group_id)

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
    prepared.policy_turn = request.policy_turn
    state = prepared.state
    trace = prepared.trace
    disabled_tools = prepared.disabled_tools

    confirmed_action_id = detect_pending_action_confirmation_id(state)
    if confirmed_action_id:
        if is_context_free_public_read(ctx):
            return "[PermissionDenied] Public-information callers cannot confirm scoped actions."
        result = await execute_explicit_pending_action_confirmation(confirmed_action_id, ctx, trace)
        return await complete_agent_run(result, ctx, prepared)

    schema_excluded_tools = set(disabled_tools) | detect_contextual_tool_exclusions(state, ctx)

    route_decision = route_message(state, ctx)
    def is_tool_available(name):
        spec = get_tool(name)
        return bool(spec is not None and spec.enabled and spec.permission in allowed)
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
    if initial_plan.constraints.get("current_information_required") and (
        initial_plan.constraints.get("required_current_information_unavailable")
        or not required_current_call_ids
    ):
        return await complete_agent_run(compose_current_information_unavailable_response(), ctx, prepared)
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
            emoji_enabled=request_emoji_enabled,
            progress_observer=request.progress_observer,
        )
        if initial_plan.constraints.get("direct_trace_response"):
            with policy_read_snapshot(policy_snapshot):
                trace_response = compose_trace_response(trace)
            return await complete_agent_run(trace_response, ctx, prepared)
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
        emoji_enabled=request_emoji_enabled,
        progress_observer=request.progress_observer,
    ), ctx, prepared)

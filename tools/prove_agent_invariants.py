import argparse
import json
from pathlib import Path

from z3 import And, Bool, If, Int, Not, Or, Solver, sat, unsat


def check(name, assumptions, claim, boundary):
    solver = Solver()
    solver.set(timeout=10000)
    solver.add(*assumptions, Not(claim))
    result = solver.check()
    return {
        "name": name,
        "status": "proved_model" if result == unsat else "counterexample" if result == sat else "unknown",
        "boundary": boundary,
        "obligation": solver.sexpr(),
        "counterexample": str(solver.model()) if result == sat else None,
        "reason_unknown": solver.reason_unknown() if result not in (sat, unsat) else None,
    }


def obligations():
    consumed = Int("consumed")
    authorized, fresh = Bool("authorized"), Bool("fresh")
    consume = And(authorized, fresh, consumed == 0)
    next_consumed = If(consume, consumed + 1, consumed)
    budget, executed, requested = Int("budget"), Int("executed"), Int("requested")
    reserved = If(requested <= budget - executed, requested, budget - executed)
    permanent, successful = Bool("permanent"), Bool("successful_turn")
    ttl = Int("ttl")
    next_ttl = If(And(Not(permanent), successful, ttl > 0), ttl - 1, ttl)
    owner, caller, scope, group = Int("owner"), Int("caller"), Int("scope"), Int("group")
    administrator = Bool("global_administrator")
    scope_allowed = Or(administrator, scope == group)
    accepted = And(owner == caller, scope == group, fresh, consumed == 0)
    waiting, requires_confirmation = Bool("waiting"), Bool("requires_confirmation")
    next_waiting = Or(waiting, requires_confirmation)
    run_next_model = Not(next_waiting)
    missing_dependencies = Bool("missing_dependencies")
    handler_runs = And(Not(missing_dependencies), Not(waiting), executed < budget)
    return [
        check("confirmation.initial", [], And(0 <= 0, 0 <= 1), "Initial model state: zero successful consumes."),
        check(
            "confirmation.inductive_at_most_once", [consumed >= 0, consumed <= 1],
            And(next_consumed >= 0, next_consumed <= 1),
            "One atomic SQLite consume transition; SQLite transaction serialization is assumed and tested separately.",
        ),
        check(
            "confirmation.identity_and_scope", [consumed >= 0],
            If(accepted, And(owner == caller, scope == group, fresh), True),
            "Model of the matching SQL predicate; implementation correspondence uses generated state-machine tests.",
        ),
        check(
            "group_read.noninterference", [scope != group, Not(administrator)], Not(scope_allowed),
            "Executor scope admission for ordinary users, including confirmed calls; global administrators are explicitly exempt.",
        ),
        check(
            "policy.ttl_nonnegative", [ttl >= 0], next_ttl >= 0,
            "One explicit successful-turn consumption; no claim of global request exactly-once finalization.",
        ),
        check(
            "policy.permanent_unchanged", [ttl >= 0, permanent], next_ttl == ttl,
            "Permanent-policy sentinel represented by a separate boolean.",
        ),
        check(
            "policy.rejected_activation_unchanged", [ttl >= 0, Not(successful)], next_ttl == ttl,
            "Activation rejection is modeled as no successful-turn event.",
        ),
        check(
            "runtime.parallel_budget_induction",
            [budget > 0, executed >= 0, executed <= budget, requested >= 0],
            And(executed + reserved <= budget, reserved >= 0),
            "Admission reservation model; generated tests run the real runtime with parallel batches.",
        ),
        check(
            "runtime.confirmation_stops_model", [next_waiting], Not(run_next_model),
            "Stop transition within one run; does not assert idempotence when callers reuse a finished AgentState.",
        ),
        check(
            "runtime.dependencies_before_handler", [missing_dependencies], Not(handler_runs),
            "Dependency admission model; missing, self and cyclic dependencies must be rejected by the implementation.",
        ),
        check(
            "historical.parallel_budget_counterexample",
            [budget == 1, executed == 0, requested == 2, executed < budget],
            executed + requested <= budget,
            "Old batch guard checked each call against the same executed count before launching all calls.",
        ),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("artifacts/refactor/proofs.json"))
    args = parser.parse_args()
    results = obligations()
    report = {
        "kind": "abstract_transition_models_not_whole_program_proof",
        "implementation_checks": "tests/test_refactor_properties.py",
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for result in results:
        print("{0}: {1}".format(result["name"], result["status"]))
    expected_counterexample = "historical.parallel_budget_counterexample"
    return int(any(
        result["status"] != ("counterexample" if result["name"] == expected_counterexample else "proved_model")
        for result in results
    ))


if __name__ == "__main__":
    raise SystemExit(main())

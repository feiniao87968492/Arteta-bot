# Task 02 — confirmed and audited management services

## Divergence check and scope

The review covered command aliases, fixed administrator identity, Agent
permissions, PendingAction creation/consumption, cross-group operations,
confirmation replay/expiry, audit availability, Chroma failures, favor levels,
profile target facts, and partial QQ/SQLite failure. Previously `/下放` directly
called QQ and executed its own SQL deduction, while `/clear` directly deleted
Chroma memories. Agent clear-memory was a generic confirm-write action available
to ordinary users. Direct management handlers could mutate without the executor.

These paths now converge on `arteta_agent.management` and the existing executor,
PendingAction store, and audit store. `management_commands` adapts command
contexts and requests to the same registered tools. No second confirmation
database, destructive command implementation, or management configuration was
introduced. Both modules import without matcher registration or NoneBot driver
initialization; live profile runtime is loaded only when that operation executes.

## Behavior

- `/下放`, `/禁言`, and `/红牌` preserve the existing administrator-only identity
  and denial/missing-target messages. A valid @ target creates a `mute_member`
  PendingAction containing duration 600 and `deduct_favor=true`. Nothing is muted
  or deducted yet. Agent `mute_member` uses the same service; its default does
  not deduct favor unless explicitly requested and confirmed.
- `/clear`, `/清除记忆`, and `/清空记忆` preserve group-only/admin denial messages
  and request `clear_group_memory`. This tool is now `admin_action`, matching
  the legacy command's authorization. Nonadmin requests produce no PendingAction.
- `/确认 <ID>`, `/确认执行 <ID>`, and `/confirm <ID>` execute the existing explicit
  confirmation path independently of the Agent feature switch or an LLM call.
  This path registers the confirmable QQ, management, and profile tools.
  Existing Agent confirmation phrasing remains available. A request is bound to
  the original actor, originating group, tool, and stored arguments, expires after
  the existing five-minute TTL, and can be consumed once. The originating group
  remains the confirmation scope even for an authorized cross-group target.
- `update_favor` and discipline deductions share the existing SQLite favor
  service, including transaction-scoped level recalculation. Group-qualified
  writes preserve other groups' values. Discipline preserves the player's last
  check-in time.
- Self-profile refresh still needs confirmation. Refreshing another user in
  the current group requires administrator identity. Profile refresh across
  groups is denied for all callers, including administrators, before creating a
  PendingAction or calling a provider. Preexisting cross-group pending requests
  are denied again at confirmation. Every refresh reads the target's current
  nickname, level, and favor at confirmation time.

Executor schema validation and disabled-tool/public-read restrictions remain in
force for command requests and confirmations. Administrator identity remains the
existing server-side `ctx.is_admin`/fixed command account; group roles and
user-provided tool arguments do not create that identity.

## Confirmation and audit boundary

After consuming a matching PendingAction and checking current authorization, the
executor issues a task-local execution receipt around the handler. Management
services require that receipt, context identity, tool, target group/user, and
current admin status. Supplying `confirmed_tool` or `confirmed_action_id` in a
direct handler call does not authorize a mutation. Legacy
`clear_group_memory_for_group` remains a guarded adapter; its old unconfirmed
call now raises `PermissionError`.

The receipt becomes inactive when the handler exits, including for child tasks
that inherited its context. Explicit confirmation temporarily sets the action ID
and restores the prior context afterward. Permission is checked again after
confirmation, so revocation cannot execute an earlier administrator request.

The existing executor audits request, denial, confirmation execution, and failure.
Each service also writes an authorization audit containing the consumed action
ID before side effects. Failure to write this audit prevents mutation. Successful
clear/favor/mute/profile operations write their specific outcome. After a clear,
favor change, or profile has committed, an audit failure adds a warning to the
success response and is logged. Legacy command denials are audited without
creating an action. If that audit write fails, the server logs the failure.

## Failure and preservation

QQ mute and SQLite favor updates cannot form a distributed transaction. The
canonical discipline path mutes first and deducts only after QQ succeeds. Failed
mute never deducts. If mute succeeds and favor fails, the result explicitly says
mute completed but deduction failed, returns error status, and retains the
single-use confirmation constraint. Post-mute outcome-audit failures likewise
report which effects completed. If QQ acknowledgment times out or the network
fails, the response asks the administrator to check QQ for the actual ban
status. The deduction requires positive acknowledgment, and the confirmation
can only be used once.

`MemoryStore.clear_group_memories(..., strict=True)` raises on an unavailable
store or Chroma error. Confirmed deletion uses strict mode so failed deletion
cannot be presented as an empty successful clear. The default compatibility API
keeps its prior zero-on-error behavior for existing non-management callers.
The confirmed tool uses a single group-metadata deletion on a worker thread.
Older Chroma versions do not return a deletion count. If the worker times out
after reaching Chroma, the response reports an unconfirmed outcome and asks for
verification before another request. A worker that has yet to reach Chroma
checks the execution receipt and deadline before issuing the deletion.

The profile updater writes history only when the active player profile and its
history revision still match the starting snapshot. It returns `False` if the
player row is missing or another write superseded the snapshot. The management
wrapper reports a successful refresh after the profile and history commit.

Pending actions are consumed before side effects, as in the existing executor.
An action failure requires a fresh request; a consumed action cannot be retried
silently. A process interruption between consumption and execution may therefore
require a new request. Pre-authorization audit preserves intent, but does not
make QQ/Chroma/SQLite mutations transactional with audit outcome writes.

## Verification and integration

Focused tests exercise the real command-to-executor-to-service path with isolated
SQLite and fake QQ/Chroma: no mutation before confirmation, actor/group/tool
binding, target argument preservation, five-minute expiry semantics, concurrent
confirmation, replay rejection, administrator denial/revocation, admin
cross-group profile denial before pending/provider, audit records,
audit failure, partial discipline failure, strict memory failure, group
preservation, guarded direct handlers, and receipt lifetime. Profile tests verify
target facts and actual updater commit results; UI/memory preference behavior is
otherwise unchanged by this task.

The final focused pytest selection passed **340 tests**. Four targeted strict
memory/clear tests passed separately. The two selected management verifier cases
passed in both registry and permissions suites (four executions). Python 3.8
AST/annotation checks passed for all **18 changed Python files**; CRLF-aware
diff whitespace validation passed. A profile test was strengthened to await and
verify the profile/history write and commit, rather than only capturing provider
parameters while the updater swallowed its stub's write failure.

Exact commands/results are recorded in the PR and primary coordinator
`result-02.json`. The registry verifier now expects admin permission for clear
memory and requests its PendingAction as an administrator. Python 3.8 syntax and
annotation checks cover every changed Python file. No live QQ action, NapCat
startup, ECS deployment, user runtime-data mutation, or unrelated baseline
render/historical-witness repair is performed.

Shared-file merge notes: task06 also changes `permissions.py`, memory tool
metadata, verifier expectations, and registry tests. Preserve its policy
administration checks alongside this task's management authorization. Task08
changes the profile updater: retain its scheduling behavior and the explicit
committed-success result handling required here. Its pure refresh service,
`explicit=True`, detailed result statuses/reasons, daily interval and cooldown
policy must be retained during integration alongside this task's consumed
confirmation receipt. The baseline boolean check here must not replace richer
task08 failure reasons or restore the old every-five-message trigger on rebase.
Task09/task11 change chat entry/render paths: this task modifies only the
clear-command block and profile result return
sites there. User/help docs change only the affected management commands.
# PR10 closeout boundaries

Confirmed mute cancellation now returns an explicit unknown-QQ-outcome result,
retains favor and consumed-confirmation semantics, and never automatically
replays. Discipline deductions require an existing player row rather than
creating an unobserved member with last_seen=0. Clear-memory responses name the
actual target group for zero, positive and unknown counts. Profile refresh
prefers the freshly read target nickname, and its commit compares nickname,
level and favorability as well as the profile/history snapshot. The prompt uses
that same database snapshot, not potentially stale caller-supplied player facts.

The authorized audit before a QQ call is durable evidence of an attempted
operation, not proof that QQ accepted it. A process crash between mute and favor
commit can leave mute-only or unknown external state; consumed requests must be
treated as terminal and manually checked in QQ/SQLite/audit, never replayed on
restart. There is no automatic recovery journal/reconciler in this PR.

Main `466240b` and the preserved original-worktree idempotency work are now
integrated. Mute requests with a OneBot message ID reuse one pending action per
actor/group/tool/message. SQLite serializes creation, and a separate receipt
survives consumption and process restart until the original five-minute expiry.
Redelivery does not change arguments or extend expiry. This is bounded dedup,
not permanent exactly-once execution: callers without a message ID or delivery
after expiry require operator care. No confirmation or effect is replayed
automatically after an uncertain QQ result.

## Live unresolved-thread audit (2026-12-15)

All eight unresolved threads, including outdated threads, are classified below.
This is author evidence, not independent approval or thread resolution.

| Thread | Classification | Final evidence |
| --- | --- | --- |
| PRRT_kwDOSXiLvM7DaxlI | Fixed | Confirmed clear uses strict `collection.delete(where=group)` in one call, not a get/ID snapshot; the strict legacy-Chroma test asserts this. New messages after deletion are outside the clear operation, not lost deletes. |
| PRRT_kwDOSXiLvM7Dy3k0 | Fixed within bounded receipt window | Duplicate-mute test confirms one QQ effect/one deduction before and after confirmation; concurrent-store and restarted-store receipt tests cover contention, original arguments and expiry. |
| PRRT_kwDOSXiLvM7Dy3k8 | Real residual / accepted terminal manual reconciliation | Durable pre-call audit is not a QQ acknowledgment. Process crash between QQ and SQLite may leave mute-only/unknown; no automatic recovery or replay is claimed. Operators must inspect QQ and audit before further action. |
| PRRT_kwDOSXiLvM7Dy3lA | Fixed | Outer deadline and QQ timeout/cancellation tests assert explicit unknown-outcome warning, preserved favor, consumed confirmation and no replay. |
| PRRT_kwDOSXiLvM7Dy3lF | Fixed | Profile refresh prefers the live database nickname over the pending request nickname. |
| PRRT_kwDOSXiLvM7Dy3lK | Fixed | Parametrized profile tests reject changed nickname/level/favorability; the same DB snapshot feeds the prompt and guarded commit. |
| PRRT_kwDOSXiLvM7Dy3lO | Fixed | Unknown-member discipline tests leave players unchanged and expose a mute-only partial outcome. |
| PRRT_kwDOSXiLvM7Dy3lT | Fixed | Clear response tests cover zero, positive and unknown counts with the actual target group. |

The SQLite policy/permission integration is retained. Cross-PR profile-service
changes must still preserve prompt/commit snapshot checks. Sourcery remains
quota-skipped; no exact-head substantive review is implied.

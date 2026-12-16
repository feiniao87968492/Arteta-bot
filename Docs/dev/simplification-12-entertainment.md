# Task 12 — optional entertainment and bounded usage

## Divergence and convergence

The audit covered oath create/read/clear, legacy personal JSON records, data
export, QQ likes from commands and Agent tools, old quota rows, partial and
uncertain QQ failures, poke notices/echo loops, runtime mute/power, policy write
permissions, group isolation, and bounded operational telemetry. Previously all
features were on, Agent likes bypassed command quotas, and the old failure path
could assume all remaining likes succeeded or replay an uncertain batch.

`plugins.arteta_entertainment` is now the pure shared policy/usage/like/poke
service. It registers no matcher and does not call `get_driver` during import.
`arteta_like` is a command/settings adapter, Agent `send_like` delegates to the
same service, and the chat notice handler delegates poke behavior with a
power-and-group-mute predicate. The old duplicate liking/fallback implementation
is removed. There is no independent entertainment configuration file or model.

## Policy and authorization

The canonical Behavior Policy API owns four strict boolean current-group keys:
`entertainment.enabled`, `entertainment.oaths.enabled`,
`entertainment.likes.enabled`, `entertainment.poke.enabled`. Defaults are off.
A present subfeature value overrides the pack value; only literal true enables.
Thus pack true enables unspecified subfeatures, an explicit subfeature false
disables that feature, and a subfeature true can enable independently of pack
false. Invalid persisted values fail closed; no global fallback applies.

`/娱乐设置` (alias `/娱乐用量`) shows effective switches and current-group bounded
success totals. `/娱乐设置 pack|oaths|likes|poke true|false` updates only the
current group. The shared `policy_admin_allowed` contract accepts trusted
server-side admin, NoneBot superuser, or matching group/sender identity with an
owner/admin role. Ordinary users can inspect but not opt in the group. Both
the generic policy tool's direct handler and executor enforce admin policy
writes; malformed keys, nonboolean values and missing/global group scopes are
rejected. The service additionally verifies context/event identity and group.

`send_like` keeps its confirm-write schema. The executor and shared service
both enforce the group setting and the `send_like` tool block. Confirmation
stays pending through the member lookup and quota check. The service claims
it atomically immediately before the first QQ like, after checking current
authorization and the reservation date. If revocation stops the request before
that point, the original confirmation remains available within its TTL.
Command likes are explicit self-actions and use the same quota service.

## Preservation and failure behavior

The original `daily_likes(user_id, like_date, count)` table and 10 normal / 50
VIP or group-admin daily caps remain. They are global per target person/day as
before, now shared by command, Agent and group entrypoints. Target QQ IDs use
canonical decimal form for both quota and delivery. A like for another person
requires a matching current-group member response. A matching own-event role
remains the self-like fallback if member lookup is unavailable.

SQLite `BEGIN IMMEDIATE` reserves available quota before QQ calls, including
concurrent workers. A new `entertainment_like_holds` table holds the reserved
amount; successes settle one unit into the original quota and usage in one
transaction. Each QQ call has a deadline. A batch stops at the first check
after local midnight. If a call finishes after midnight, its quota and usage
remain charged to the day on which it started. The async gate checks power,
mute, the current chat request's `ToolContext.tool_effects_allowed`, and any
compatible `effect_allowed` / `send_allowed` callbacks supplied by other callers.
The chat adapter supplies the request predicate. Policy reads run off the event
loop and callback or store errors fail closed.
Known rejection/zero likes do not count. A thrown API error or settlement error
does not imply success and is never automatically replayed: one uncertain unit
stays reserved until the next day, remaining unsent units are released. A process
crash conservatively retains outstanding reservations for that day. Old quota
rows are not deleted. Protocol success with no return payload follows normal
OneBot success semantics. QQ and SQLite cannot be transactional; unknown remote
outcomes remain explicit rather than claiming exact delivery.

Use a stop-before-start Bot cutover for deployment and rollback. Old workers
do not account for reservations, so quota enforcement requires all concurrent
Bot processes to use the new service.

QQ-acknowledged successes and committed counts are tracked separately: if a
settlement fails after acceptance, the result reports accepted versus recorded
counts and retains the unsettled reservation. Reservation release failure is
also reported and leaves the existing SQLite evidence intact; it cannot replace
a known accepted outcome with a claim that nothing happened. The service's
SQLite connections use a 0.2-second timeout, so contention fails closed instead
of blocking the event loop for 30 seconds. Shared policy-store implementation
remains owned by task06.

The original oath JSON format/user keys remain readable. Legacy entries without
`group_id` remain private-chat history visible to their owner. Group commands
only access that caller's records carrying the current group ID. Creation
requires enabled oaths/power and rejects new
entries once the current-group-visible count is 100; an already larger archive
is retained. `/我的誓言`, `/导出誓言` (`/誓言导出`) and `/发誓 /CLEAR` remain
available while disabled. In a group, clear affects only the caller's current
group entries. In private chat, read, export, and clear access the caller's
legacy entries. Private creation is disabled.

Archive operations use a process-local RLock and atomic adjacent temp-file
replacement with flush/fsync; malformed JSON is preserved and reported, never
treated as empty for a destructive overwrite. This remains a single Bot-writer
JSON archive, not a multiprocess transactional oath store. Full read/export
text is delivered as escaped segments of 200 characters, without CQ injection
or truncation. It does not create unbounded images. Oath creation increments
usage only after successful archive saving; a separate usage-counter failure
is logged and does not misreport a saved oath as absent.

Poke requires opt-in, valid group/recipient, power and the caller's mute predicate
before each message/poke API. Bot-originated echo notices are ignored. Poke
usage increments only after successful poke, not merely after the text message;
known rejected results do not count. No disabled poke reply is emitted because
that would itself create unsolicited traffic; explicit disabled commands/tools
return an enablement explanation. A partial text-then-failed-poke can occur and
is not replayed. Existing task09 broader guards must be retained on integration.
An explicit false/failed response from the preceding text message stops the
chain before calling `group_poke`. A bounded per-process cache claims a notice
before starting delivery, using the adapter's identifier or the OneBot event
timestamp and participants. Duplicate fallback identities in the same second
coalesce. The cache covers two minutes and is cleared on restart. An accepted
poke remains claimed even if recording its usage fails.

## Bounded usage

`entertainment_usage` contains only `(usage_date, group_id, capability,
success_count)`: no actor/target identities, message raw text, oath content or
provider payload. Capability is an allowlisted enum. On each increment it drops
aggregates older than 30 local calendar dates, caps each count at 1,000,000 and
keeps at most 4096 aggregate rows globally, pruning oldest dates/rows. Reads are
current-group scoped and filter the same 30-date window. This deliberately
bounded operational sample can omit older groups under extreme cardinality;
it is not an audit/billing ledger or the authoritative personal like quota.
Existing personal quota and oath archives retain their original identities/data
for their original purpose; they are not copied into usage telemetry.

## Verification and shared integration

Focused tests use isolated SQLite/policy/JSON files and fake QQ adapters. They
cover default-off no-API behavior, pack/subfeature/group precedence, permissions
including direct-policy/executor bypass, strict types, enabled command/Agent
quota sharing, preserved old rows, success-only counts, normal/VIP caps,
uncertain and rejected responses, concurrent quota reservations, expiry and
revocation, power/mute poke checks, echo suppression, legacy read/export while
disabled, new oath group isolation/limit, atomic file preservation, and bounded
telemetry. Real NoneBot registration is checked in a subprocess without starting
the bot or performing live QQ calls. Python 3.8 AST/annotation and focused pytest
results are recorded in the PR and primary `result-12.json`; no deployment or
user runtime-data changes are performed. Unrelated baseline failures are outside
scope.

Review follow-up validation: `python -m pytest tests/test_entertainment_pack.py
tests/test_arteta_agent_registry.py tests/test_arteta_help.py
tests/test_arteta_chat_commands.py tests/test_arteta_agent_behavior_policy_store.py -q`
passed **285 tests**.
`python tools/verify_features.py --suite agent_registry --case
phase4_confirm_write_tools` passed its selected case. Python 3.8 AST/annotation
checks passed all **13 changed Python files**, and CRLF-aware diff whitespace
checks passed. These are local syntax checks on the available interpreter,
not execution under a Python 3.8 binary. Lock-contention and settlement/release
failure tests verify short fail-closed waits and preservation of known remote
outcomes and database evidence.

Task06 owns final authoritative SQLite policy migration and already supports
these four operational keys and permission helpers: preserve its broader store
and validations when merging this branch's minimal baseline guards. Task10
uses the same policy permission helper for reports; keep both namespaces.
Task02 also edits executor authorization: retain consumed-confirmation receipt
semantics and this entertainment pre-gate. Task07 Dashboard capability denial
must continue to apply to executor/direct handlers, independent of opt-in.
Task09 owns chat power/mute predicates; preserve them around the poke adapter
and per-API checks. Task11 owns render/delivery helpers; the oath path uses safe
bounded text and does not modify rendering. Task14 owns integrated help/docs;
this task changes only entertainment behavior descriptions.

## PR12 closeout gates

Like delivery evaluates request-effect predicates after the awaited policy read,
so revocation during policy I/O cannot reuse a stale request authorization.
The shared production request predicate runs last, followed by synchronous
power/mute checks. Poke predicates support both synchronous and asynchronous
results; errors, false results and power-off during the await fail closed before
the next QQ effect. Tests assert zero API calls and zero counters on denial,
including revocation between the response text and the poke. These checks do
not change default-off policy, quota reservations, confirmation, or oath scope.

## Live unresolved-thread audit (2026-12-15)

`PRRT_kwDOSXiLvM7DbIj2` (mixed legacy/new workers exceed like quota) is a **real
operational rollout gate**, not a fixed algorithm or a harmless deferred issue.
`test_quota_reservation_is_atomic_across_workers` covers cooperating new-service
workers only. A legacy binary sends before accounting and ignores reservations;
neither new-worker reservations nor default-off settings can constrain that
already-running old process. Updating `daily_likes` after the remote effect
cannot undo excess likes.

Deployment and rollback therefore require stop-before-start for **every Bot
worker sharing the QQ identity/quota database**, including alternate launchers
and scheduled workers. Verify all old worker processes are stopped before any
replacement starts; never perform a mixed-version rolling cutover. Do not
discard reservations for unknown remote outcomes. If that topology/process
inventory cannot be verified, deployment remains blocked. This audit did not
deploy, stop processes, or claim that the production inventory was verified.

The earlier resolved duplicate thread's cutover documentation remains applicable;
the remaining thread is not silently resolved. Source integration may proceed
only after the independent review gate is met; it must not be mistaken for
rollout authorization. Current Sourcery quota-skipped status is not approval.

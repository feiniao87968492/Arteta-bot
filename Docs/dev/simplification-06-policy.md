# Task 06 — unified behavior policy

## Scope and convergence

The divergence check covered render targets, phrase/name styling, temporary tool
blocks, memory writes, runtime TTL consumption, source migration, operational
preferences, and executor permission checks. The resulting design has one SQLite
store behind `behavior_policy`; `ui_preferences` and `tool_policy` are adapters.
No adapter writes JSON or mirrors a write into a second policy system.

The advertised Agent tools are `show_behavior_policy` and
`update_behavior_policy`. Explicit UI and phrase-style requests route to the
latter with `render.*` keys. `update_ui_preference` remains an unregistered
compatibility function that calls the canonical tool once. Its old temporary
disable key also disables the canonical tool until expiry, preserving existing
operator restrictions. Retired science disable aliases keep their existing
behavior. Memory continues to store user facts; remembering a fact no longer
performs a hidden render-policy write.

## Storage and preservation

`policy/store.py` and `policy/styles.py` have no NoneBot initialization or matcher
registration. The database path is resolved in this order:

1. Existing `ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH`.
2. Existing `ARTETA_AGENT_BEHAVIOR_POLICY_PATH`, changing its suffix to `.db`.
3. `agent_behavior_policy.db` beside an explicitly configured legacy UI/tool file.
4. `config/agent_behavior_policy.db`.

These reuse existing environment variables; there is no new independent switch.
SQLite uses WAL, a 50 ms busy timeout, bounded first-WAL lock retries, and
`BEGIN IMMEDIATE` only for actual schema upgrades, migrations, merges and TTL
mutations. Initialized connections check schema and migration markers through
ordinary autocommit reads; a WAL writer does not block unrelated policy reads.
Schema and migration checks are repeated under the write lock before mutation.
Render/phrase patches read and merge within the same transaction. The schema
retains `behavior_policies` and `behavior_phrase_styles`, adds nullable phrase
`remaining_turns` and an independent phrase `mode` column, and records each
source kind plus resolved path in `behavior_policy_migrations`.

Behavior, UI, and tool JSON paths are independent read-only migration sources.
Supported records include generic `groups.*.policies`, direct or `targets` UI
maps, direct or `tools` temporary-block maps, and `phrase_styles`. Sources that
appear later are imported even when the database already has policies. Existing
SQLite records win conflicts. Each completed source is marked in the same
transaction as its import; later deletion/expiry cannot resurrect its records.
When several environment variables select the same file, behavior/UI/tool shapes
each import once under separate kind-qualified identities. Existing path-only
markers remain evidence of a previous import for every kind at that path, so an
upgrade cannot resurrect previously deleted or expired data.

For databases created by the previous opt-in SQLite implementation, the old
selected JSON source's `.bak` is not treated as proof of a completed import. A
source-kind-qualified migration marker is the evidence; a legacy path-only
marker is retained as evidence for the old source and prevents resurrection,
while independently discovered kind-qualified sources can still migrate.

Sources remain untouched. A backup is written to a same-directory temporary file,
flushed/fsynced and byte-verified, then published atomically through a
non-overwriting hard link before migration commits. A matching `.bak` is reused;
if `.bak` contains different or partial bytes, it remains untouched and the new
snapshot uses `.bak.<sha256>`. A mismatching content-addressed backup causes an
error and rollback. Filesystems must support same-directory hard-link creation;
publication failure rolls back the import and marker without publishing a
partially written backup. A durable pending-source row retains the verified
backup path and hash if the source disappears during the final check; a later
read recovers only from matching bytes and fails closed when the backup is
damaged. Temporary files are cleaned after ordinary failures.

Source bytes are read again immediately before committing the marker. Observed
changes roll back imported rows. A pending backup/hash is never replaced by a
changed or recreated source: conflicts stop migration for explicit reconciliation
and leave the source unmarked. Restore the verified original source (preserving
the conflicting file separately) or recover it from the pending backup before
retrying. This detects overlapping edits but
cannot make an unrelated legacy JSON writer participate in SQLite transactions.
The supported cutover requires stopping old JSON-writing processes/operator edits
before the new process migrates. A write after the final source check/commit is
outside that boundary and is not promised automatic reconciliation. Once marked,
JSON remains a preserved snapshot, never a live secondary authority.

Malformed/unreadable documents remain unmarked and retry later without acquiring
a writer lock merely to reject parsing. Invalid individual records remain in the
source/backup, are counted in the marker, and never become active policies.
Existing invalid SQLite rows stay on disk and are excluded from active reads.
Partial style updates discard invalid stored style fields, preserve valid fields,
merge the validated patch, and validate the saved result. Malformed JSON can be
repaired without losing independent hard-policy metadata.

Finite TTLs expire atomically; permanent policies use SQL NULL. Runtime snapshots
the active temporary policy identities and revisions at request preparation and
consumes only those same revisions at the completed-request boundary. Policies
added/replaced while a request runs retain their full next-turn budget. Repeating
the same active temporary value does not restart its countdown. Omitted TTL
preserves an existing remaining TTL; explicit zero requests a permanent policy.
Omitted mode preserves the existing mode; explicit soft/hard remains an authorized
mode change when appropriate. Canonical `update_behavior_policy` accepts
`renew=true` only with a positive explicit `ttl_turns`; it creates a new revision
and intentionally starts that finite policy's budget again. The default
`renew=false` preserves an active same-value temporary policy's remaining budget.
Renewal does not weaken hard policies, remove permanent tool blocks, bypass group
scope, or bypass administrator checks. Compatibility setters retain
omission-as-patch semantics and do not silently renew. Group IDs remain part of
every policy/phrase primary key and read/write query.

The response snapshots its body/phrase/name styles before TTL consumption and
passes that group-bound snapshot to the chat rendering call. Last-turn styles
therefore remain visible in the reply even after their stored TTL expires.
Generic `get_group_policy(group, "render.phrase_style")` returns the group's
phrase collection as its value; generic deletion of that key removes only the
same group's phrase collection. Phrase-specific APIs remain available for
individual style updates and reads.

## Validation and permissions

Shared style validation preserves the four render targets, named/hex colors,
boolean bold, normal/large font sizes, and finite scales in `(0, 10]`. Group
styles, phrase styles, and name highlighting share this validation. Public phrase
updates cannot inject policy metadata or arbitrary style fields. Digit-only
colors such as `006400` retain leading zeros and normalize to `#006400`.

The task08-compatible `parse_policy_value(value, value_json, key="")` parses plain
integer text only for the profile interval keys:

| Key | Accepted value |
| --- | --- |
| `reply.profile_refresh.interval_seconds` | Integer 3600–2592000 |
| `reply.profile_refresh.cooldown_seconds` | Integer 60–86400 |

Booleans, floats, strings in JSON, and out-of-range values are rejected.
`validate_policy_value` remains a public validation entry point for independent
capability branches.

The shared contract's autonomous activation, report subscription/draft, and
entertainment keys accept booleans only and are case-sensitive. Unknown keys in
those operational namespaces are rejected. Operational updates and hard mode
require a trusted global administrator, a NoneBot superuser, or a group
administrator/owner whose event user, sender user, and group match the tool
context. NoneBot configuration is consulted only during a permission check.
Both the executor and direct tool handler enforce this boundary.

Ordinary soft updates cannot overwrite an existing hard generic or phrase
policy, including through UI/behavior compatibility setters. Hard override defaults
to denied; canonical authorized calls explicitly pass trusted authorization.
Compatibility render patches with explicit authorization retain the stored mode;
an administrator can intentionally change mode through the canonical tool.
Phrase mode is retained independently of style JSON. Schema upgrades recover it
from old valid JSON; unreadable old phrase metadata is conservatively hard until
an authorized repair. This does not delete the original row.

Permanent group-wide tool disabling (missing/zero TTL) is admin-only at both the
executor permission check and direct policy-tool handler. Ordinary users retain
finite temporary disables (1–100 turns), and invalid boolean/negative/fractional
TTLs are rejected. Trusted direct storage/legacy APIs may intentionally set a
permanent block; those are internal APIs, not actor-authorizing Agent handlers.
Removing or shortening any active tool block requires administrator authorization
at executor/handler checks and again inside the storage transaction. An ordinary
member cannot replace an administrator's permanent block with a short TTL or
switch its disabled value to false.
The show/update policy tools remain available to authorized administrators through
service planning, model schemas and executor even if canonical or retired UI-tool
blocks hide them from members. The exemption is limited to those two tools; other
disabled tools, public-information-only restrictions, admin/confirmation checks
and hard server boundaries remain effective.

Tool policies can only disable preferences; setting a soft policy never grants
an `admin_action`, confirmation, cross-group, or developer permission.
Group-role and superuser recognition here applies only to policy administration;
general tool permissions retain their existing requirements. Unquoted explicit
style requests such as “把飞鸟这个名字改成深绿” also force the canonical policy
tool. Detection requires a phrase designator plus a style change and keeps
nickname changes and unrelated questions out of that route.

## Verification

Focused tests cover migration into populated/old SQLite stores, sources appearing
later, invalid records, exact backups, backup-failure rollback, no resurrection,
concurrent first reads and patch writes, group isolation, forced canonical UI and
phrase routing, memory fact preservation, TTL runtime consumption, retired-tool
blocks, hard-policy overwrite refusal, spoofed roles, superusers, protected
boolean values, interval bounds, and leading-zero colors.

The original focused pytest selection plus current-head regressions passed **548 tests** across consolidation, existing
policy-store, routing, registry, runtime, science, planning, long-form policy,
and runtime-progress tests. The first expanded run exposed a real first-WAL
initialization race; the final run includes its bounded-retry fix and failure
tests. The registry verifier and both stable UI routing verifier cases passed.
Python 3.8 AST and annotation checks passed for all **20 changed Python files**,
and `git -c core.whitespace=cr-at-eol diff --check` passed.

Exact commands and results are recorded in the PR and primary coordinator
`result-06.json`. `tools/verify_features.py` isolates both the database and all
legacy source paths; its stable UI case names now assert canonical policy
routing. Python 3.8 AST/annotation compatibility is checked over every changed
Python file.

## Follow-up review coverage

`tests/test_policy_current_review.py` adds explicit renewal, identity-bound
admin checks, pending-source recovery, consistent request snapshots, bounded
writer contention, and actual chat snapshot forwarding. `tests/test_policy_consolidation_review.py` adds hard-setter and corrupt-style
repair cases, independent mode migration, actual WAL reads while another
connection holds `BEGIN IMMEDIATE`, shared-file kind identities and old marker
preservation, stale/partial backups, backup publication rollback, edited-source
rollback/pending-evidence preservation, finite/permanent tool-disable actor checks, and narrowly
broadened phrase routing. Admin recovery is tested through the actual
AgentRequest/service/runtime and provider schema construction, followed by real
show/update handlers that restore canonical and retired blocks. The same model
requests from ordinary members remain excluded/disabled; another blocked tool
stays blocked for the administrator too. The memory regression records and checks
the exact group/user/fact/reply/nickname/aliases passed to `add_memory`.

All SQL values are bound parameters. Former SQL composition selected only fixed
INSERT variants and fixed table names; the follow-up uses complete static INSERT,
DELETE, UPDATE and SELECT statements for straightforward auditing. No SQLAlchemy
dependency or user-supplied SQL is introduced. Final commands and observed counts
are recorded in `result-06.json` after the final verification run.

Final follow-up verification on 2026-12-13:

```text
python -m pytest tests/test_policy_current_review.py tests/test_policy_ttl_review.py tests/test_policy_consolidation_review.py tests/test_policy_consolidation.py tests/test_arteta_agent_behavior_policy_store.py tests/test_arteta_agent_routing.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_runtime.py tests/test_arteta_agent_science.py tests/test_arteta_agent_planning.py tests/test_arteta_agent_long_form_policy.py tests/test_arteta_agent_runtime_progress.py tests/test_chat_historical_properties.py tests/test_arteta_chat_commands.py -q --tb=short
601 passed in 86.77s (previous 548-test selection plus new regressions and full chat-command suite)

python tools/verify_features.py --suite agent_registry --suite agent_permissions --suite agent_loop --case phase3_safe_write_tools --case forces_ui_preference_tool --case forces_reply_body_ui_preference_tool
3 selected cases passed; artifacts/verify/20261213-164351/report.json

python artifacts/task06_check_py38.py
Python 3.8 AST and annotation checks passed: 28 files
```

The compatibility check targets Python 3.8 syntax/annotations under the installed
Python 3.10 interpreter; it is not a Python 3.8 runtime execution. The first
focused follow-up run exposed the compatibility render setter dropping hard mode
during authorized repair; that was fixed before the final passing suite.
The next current-head review prompted the TTL revision/snapshot and omitted
mode/TTL fixes. Tests now cover both new and replaced policies during in-flight
requests, repeated writes after elapsed turns, final-turn render snapshots,
generic phrase read/delete scope and member attempts to weaken active blocks.

## Integration notes

### Ten-finding follow-up after be8b20d

Initial policy snapshot reads, executor disable checks and storage-dependent
authorization run in the dedicated policy worker pool. Each async storage
boundary has a total one-second deadline across at most three completed attempts,
with 20/40 ms async delays only for SQLite busy errors. Initial snapshot failure stops the request before model/tool execution;
executor lookup failure returns an unavailable result without executing a tool.
There is no empty-policy fallback that could implicitly enable effects. A slow
timed-out read may finish migration in its worker, but it cannot start the
requested tool. No provider await holds a SQLite transaction.

Completion failures, including disk I/O, read-only SQLite and migration I/O
failures, preserve the generated answer and the request-start render snapshot.
Metadata reports `not_consumed_busy` or `not_consumed_unavailable`; warnings
contain only the exception class, not database paths or raw error text. Failed
turn consumption does not claim success or schedule a delayed consumption.
Existing hard body and phrase policies deny ordinary-member updates before the
handler and remain protected by transaction-level checks if policy state changes
between authorization and mutation. Race denials return `permission_required`.

Registered policy writes carry a thread-safe cancellation flag checked before
the mutation transaction commits. Cancellation while a worker is queued or
blocked inside the write rolls the mutation back after it resumes. A cancellation
that races past the final check can still overlap SQLite COMMIT; timeout results
therefore explicitly report a potentially unknown outcome and forbid automatic
replay. Successful writes and in-flight/failed attempts are retained under a
server-owned request-local identity (request ID plus exact argument mapping).
Repeating the same logical update in that request reuses its result/task instead
of renewing twice. The AgentRequest boundary resets this cache; a new intentional
request/context can renew again. This is bounded by the existing request tool
budget, is not persistent idempotency across restarts, and does not promise
cancellation of arbitrary external effects. Direct synchronous compatibility
setters retain synchronous completion semantics.

Dictionary `name_highlight` patches merge in the same transaction as their read,
including `target_names`; color-only changes retain names and other valid fields.
Malformed JSON and individually invalid stored fields are repaired by the same
bounded field repair used for other styles, with separate target-name retention.
Independent SQL hard mode is checked before repair; only an authorized admin can
repair a hard row, and omitted mode/TTL preserve its authority and lifetime.
Phrase equality ignores `reason`/`source`, so metadata updates preserve the
revision and remaining finite budget (and a permanent revision). Visible style,
mode or lifetime changes and explicit authorized renewal retain their distinct
semantics. Descriptive `显示为…吗？` questions do not force a mutation, while
`把…改成…好吗？` and bare explicit requests remain supported. The advertised
canonical tool accurately describes ordinary soft and administrator operational/
hard updates.

`tests/test_policy_final_review.py` exercises recreated-source recovery and
no-resurrection, actual planner/service outage and completion behavior, atomic
name patches, metadata revision preservation, direct/executor authority and race
denials, corrupted combined-highlight repair/authority, first-migration/permission event-loop heartbeats, a blocked actual write
released after timeout, and same-request versus new-request explicit renewal.
The complete previous 601-case selection is rerun with these regressions; exact
final commands/counts are recorded in the PR and primary `result-06.json`.

Final observed verification for this follow-up: **635 passed in 86.91s** (the
previous full 601-case selection plus 34 cases in `test_policy_final_review.py`),
**3 selected isolated verifier cases passed** at
`artifacts/verify/20261213-172314/report.json`, and **31 complete-PR Python files**
passed the Python 3.8 AST/annotation checks. The earlier 625-pass run preceded the
ten corrupt-highlight repair cases and is superseded by this final run.

Task08 will integrate its third privileged profile group-cooldown key and profile
consumer after this canonical-store change merges. Preserve its bounds, daily/
meaningful-fact semantics, richer failure statuses and verified-auth contracts;
this task does not copy that unmerged branch. Tasks07/09 must preserve server-owned
simulation/effect predicates alongside these offloaded permission checks.

### Eight-finding follow-up after 7b74e32

Event-backed administrator authority now checks a supplied sender user ID before
honoring the constructed admin flag or superuser fallback. Event actor, sender
and group must agree with the context; mismatches cannot recover disabled policy
tools. Explicit server-created no-event contexts retain the documented contract.
Tool policy names must be lowercase identifiers. Case variants fail validation
before a write rather than claiming to disable a differently spelled tool.
Lowercase retired aliases still migrate and disable their canonical adapters;
pure migration does not import the registry or initialize providers/matchers.

An omitted TTL uses an active tool block's remaining TTL for authorization.
Members can repeat a finite block without resupplying or resetting its budget;
removal, shortening, conversion to permanent, permanent-block updates and hard
overrides retain their administrator checks. Explicit renewal is unchanged.

Actual async request completion and registered canonical policy writes perform
up to three completed SQLite attempts within one total async deadline, with
async delays of 20 and 40 ms and the existing per-attempt 50 ms SQLite lock budget.
Initialization and migration can involve several SQLite operations and filesystem
I/O; the 50 ms lock setting does not bound their combined duration. They do not sleep or wait for
writer locks on the event loop. Exhausted tool writes report a sanitized error
and do not claim persistence. Exhausted completion retries retain the generated
reply and request-start render snapshot, record `policy_turn_consumption` as
`not_consumed_busy` in context metadata, and log a concise warning. No delayed
write is queued: the rolled-back turn remains in SQLite and the next request
starts from that unchanged budget. This can extend a temporary policy under
contention; it does not promise an exactly consumed turn after a failed write.
The synchronous compatibility completion helper also retains its answer after
a busy error; synchronous storage APIs remain bounded and may report contention.

Backup publication and reuse fsync the parent directory on Unix before pending
source evidence or a migration marker can commit. Directory-flush failures abort
the migration and leave the source/verified backup available for retry. Windows
retains file fsync plus verified atomic hard-link publication because its Python
directory descriptors do not support the Unix flush operation. Windows recovery
covers process interruption; power-loss durability of the directory entry is
filesystem-dependent and is not guaranteed by this implementation.

Phrase-style routing accepts bare explicit requests and polite request suffixes,
while nickname changes and descriptive/why questions remain outside it. Styling
is parsed only after the target phrase; hexadecimal colors require an explicit
color/value introducer, and numeric percentage/scale tokens cannot become colors.
The complete chat-command suite uses a snapshot-aware render stub. Follow-up
verification runs the original focused selection plus all chat-command cases;
the ignored control handoff records the final observed counts and commands.

GitHub review integrity was checked using actual `userContentEdits`: all 82
history entries for the 41 bot comments with appended Addressed text were edited
by `sourcery-ai`, with no truncated history. No bot-owned comment was restored,
deleted or rewritten. Worker responses use independently authored thread replies;
thread resolution is separate and does not constitute current-head approval.

Tasks 08/09/10 share `behavior_policy.py` and the policy tool. Merge resolution
must retain their scheduling/activation/report consumers and this central
validation, key-aware parsing, migration markers, and identity-bound permission
checks. This change supplies preference storage and validation; it does not
implement those consumers or claim their future functionality is complete.

### Root-boundary follow-up after deb9c0e

All async policy I/O uses one dedicated four-worker pool with a nonblocking
capacity reservation before submission. A reservation remains held until the
underlying concurrent future completes, even after its async waiter times out
or is cancelled. Saturated capacity reports policy unavailability without queuing
more work or occupying the default executor. The one-second deadline bounds the
awaiter, not arbitrary disk operations or worker termination. Busy retries apply
only to completed failed attempts; timed-out in-flight writes are never replayed.

`process_chat` obtains the group snapshot off the event loop before composing
the policy prompt. Its internal `run_agent_loop` / `AgentRequest.policy_snapshot`
argument passes that same server-created snapshot into planning, preference
callbacks, TTL revision consumption and final rendering. This argument is not a
model tool parameter or Dashboard client field. Context `extra` is output and
diagnostic metadata, never the authority from which service entry loads a
snapshot. Other internal callers omit the argument and service entry obtains its
own bounded snapshot. A supplied invalid or differently scoped snapshot fails
closed. A concurrent renewal after chat preparation cannot be consumed under the
older snapshot revision. Actual effect/permission checks still read current
safety state at execution; a snapshot does not authorize revoked effects.
The explicit no-reply retry shares a trusted request-local completion state and
the original revision snapshot with its outer QQ turn. Inner invocations defer
TTL consumption until the outer turn obtains its final answer or accepted silence.
Their policy-write action cache is shared for that logical turn, so retrying the
same explicit renewal does not execute it twice. This is not persistent
idempotency across new user requests or process restarts.

Both initial chat preparation and service entry stop before model/tool execution
on policy outage. Service entry installs an empty group-bound render snapshot
first, so the actual availability-response rendering path cannot reread broken
storage. Mood finalization, trace formatting and registered trace fallback use
the request snapshot or the shared bounded I/O helper. Completion timeout retains
the generated answer and known render snapshot and records
`policy_turn_consumption=not_confirmed_timeout`. A cancellation flag requests
rollback before COMMIT; the final-check/COMMIT race remains an unknown outcome.
There is no automatic replay and no promise of exact turn consumption after
failed or timed-out storage.

Public phrase-style value dictionaries reject metadata and unknown fields.
Mode and source travel through explicit arguments; creating hard mode requires
explicit authority, and existing hard rows remain protected. A missing configured
legacy source with an orphan backup but no completed/pending evidence fails
closed with a reconciliation instruction. It neither silently skips the orphan
nor infers a successful import or resurrects an arbitrary older backup.

`render.reply_body.target_names` is the canonical highlight selection. Combined
`name_highlight.target_names` writes adapt to it transactionally; separate names
override historical embedded names, and color-only patches retain the selection.
Explicit empty names, deletion and expiry do not resurrect old embedded names.
Both affected rows retain their hard permission, lifetime and revision rules;
ordinary members cannot bypass either hard alias. Combined reads use one read
transaction for their two rows; ordinary single-key reads acquire no transaction
or writer lock after initialization.

Final root-boundary verification: **662 passed in 83.47s**, retaining the full
previous 635-case selection plus 27 boundary cases. The earlier 661-pass run
exposed a historical delayed-caller test harness missing the new explicit
snapshot variable; that harness was updated and the complete selection rerun.
The two earlier ordinary-read transaction regressions were fixed by restricting
the multi-read BEGIN to combined highlights. All three isolated verifier cases
passed (`artifacts/verify/20261213-181207/report.json`); **34 complete-PR Python
files** passed Python 3.8 AST and annotation checks on Python 3.10. The complete
chat command suite is included. No production bot/QQ startup was used.

No runtime data, production services, renderer, or web backend are changed or
used for verification. No real QQ sends or ECS deployment are performed. Bot
startup against NapCat is outside this isolated verification. JSON rollback
requires an explicit operator decision: preserved legacy snapshots do not
contain policy updates made after SQLite becomes authoritative.

## Review hardening (2026-12-13)

The automatic chat-context formatter omits free-form policy reason/source
metadata; `show_behavior_policy` remains the explicit audit view. Policy values
are JSON-size/depth checked and reason/source fields are bounded before a
write. The legacy `run_tool_loop` and dispatcher now receive the actual
server-created conversation/user context from QQ or Dashboard, check the
authoritative scope's disabled-tool set before dispatch, reject cross-group
member-data reads, and fail closed on policy-store outages. Genuine private QQ
chat keeps public safe-read tools and its `private` policy scope; group-member
and relation reads require a real group. Dashboard simulation remains
non-admin and outside live QQ mutation capabilities. Calls without a
server-bound scope cannot execute scoped tools. This retains the existing
environment-controlled legacy rollback while preventing it from bypassing tool
blocks.

An explicitly configured SQLite path is rejected before connecting if it
aliases any legacy JSON migration source; path comparison normalizes resolved
paths and case. JSON policy TTL `0` imports as permanent (SQLite `NULL`),
negative legacy expiries remain inactive, phrase-style records with explicit
zero remain inactive, and already-expired SQLite rows are not revived. Policy
JSON parsing converts excessive nesting to ordinary validation failure.
Internal request snapshots are validated all the way through item, phrase, and
revision shapes inside the guarded fail-closed boundary. SQLite exception
handling uses the driver selected by the policy store, including after the
application's SQLite compatibility patch.

Earlier review witnesses are in `tests/test_policy_review_six_findings.py`; they
cover audited versus injected metadata, path collisions, nested payload
rejection, malformed snapshots, legacy group/private dispatch scope/block/outage, TTL
migration distinctions, and the store driver's exception class. These remain
within task 06. The subsequent completion change also closes per-outer-QQ-turn
NO_REPLY accounting here, with actual legacy and registry QQ caller regressions.

Final review-repair verification: the complete focused Agent/policy/legacy
selection passed **702 tests** (`tests/test_policy_review_six_findings.py` plus
the prior policy/runtime/chat/dashboard selection). All **38** changed and
related Python files passed the Python 3.8 AST/annotation check. The isolated
registry, permission, and loop verifier suites passed all three selected
cases; generated artifacts are under the worktree's ignored
`artifacts/task06-isolated/` directory.

## Eight-finding review on 05f8089

The divergence check covered writable/model-visible data, new/existing hard
policies, legacy rollback and public API callers, pending confirmations, explicit
NO_REPLY retries, request temperature, completion outage/timeout and retained
invalid/expired SQLite evidence. The changes keep the existing store, bounded
I/O pool, transactional hard revalidation and revision-based lifetime contract.

Generic prefixes no longer permit fictional policy keys. The central consumer
contract in `behavior_policy` accepts the following non-render preferences:

| Keys | Value contract |
| --- | --- |
| `emoji.enabled`, `progress.enabled`, `progress.show_observations`, `trace.enabled` | Boolean |
| `reply.temperature` | Finite JSON number in 0..2; boolean/text rejected |
| `reply.default_detail_mode` | `compact`, `concise`, `expanded`, `deep` |
| `route.public_current_fact.preferred_tool` | `web_search`, `verify_recent_claim`, `grok_search` |
| `tool.<name>.disabled` | Boolean, existing permanent/weakening/admin rules |
| Operational keys listed above | Existing boolean or bounded interval contract |
| Existing `render.*` targets, phrases and highlight aliases | Existing validated styles/selection contract |

Progress compatibility keys do not revive removed QQ pre-reply broadcasts.
Extensions add their consumer and validation in this single contract, rather
than accepting arbitrary `reply.instruction` prose or registering policy through
user data. Unknown/invalid legacy entries remain in their exact JSON source and
backup and are excluded from active context. Unsupported/invalid SQLite rows
likewise remain on disk for operator repair. Automatic model policy context is
an explicitly delimited JSON data envelope, excludes free-form reason/source
metadata and states text fields are data rather than instructions. Explicit
`show_behavior_policy` retains its human audit display. JSON quoting does not
claim to prevent every semantic injection; executor permission checks remain
independent. New hard rows now require explicit trusted `allow_hard_override`,
including public storage setters; canonical admin handlers already pass it.

Request revision snapshots contain only validated active policies/phrase rules.
Invalid values, unknown keys/modes, bad phrase shapes and invalid TTLs are not
decremented or deleted by normal completion, including the compatibility consume
API. Raw-SQL before/after regressions verify evidence preservation. Deleting the
names alias does not rewrite a retained zero/negative-TTL combined highlight as
permanent; the inactive row and its revision remain unchanged. `:memory:` and
memory URI DB settings fail before any SQLite connection, since the canonical
store promises persistence. Ordinary file paths and legacy-source collision
checks remain supported; no singleton in-memory database subsystem is added.

The legacy rollback loop obtains its snapshot through the same bounded policy
I/O boundary (or explicit trusted server argument from QQ), and uses it for
temperature, preparation, delegation, final rendering and revision consumption.
Actual dispatch still rereads live group tool blocks before backend execution.
Current-info delegation passes the same snapshot and completion state to the
registry path; it cannot double-consume or adopt a different temperature/window.
Dashboard's real supplied non-admin/public-only context remains intact. Scope
or identity is never replaced merely because another context would allow a tool.

Genuinely context-free legacy API callers get a server-created
`PublicInformationContext` with **empty user/group identity**, no admin/group
authority and public-read-only capability. Current-info routing and verification
still use the registry. This constrained path loads no global/group policy and
cannot read group members/relations, write memory/policies, or confirm pending
actions; schemas and direct executor dispatch enforce its public category and
safe-read restriction. A real bound caller continues to use its own group
blocks, including storage-outage denial. This is a compatibility context, not
a general authorization system or substitute for task07's Dashboard boundary.

Completed legacy answers and pending-confirmation results now pass through the
same bounded async consumption boundary. Returned success, permission denial,
expired/missing confirmation and handler-error messages count as handled user
turns; uncaught/cancelled model/effect execution does not replay effects or
promise successful completion. Original request revisions are consumed once;
policies newly written or explicitly renewed during that turn survive. The
actual QQ delayed caller shares a small group/user-bound `PolicyTurnCompletion`
through registry or legacy invocations, including explicit NO_REPLY retry. Inner
runs defer completion; the outer caller consumes once after its final answer or
accepted silent outcome, before final transport. This tracks handled logical
turns, not transport acknowledgements. Policy state is not loaded from client
`extra`, and no persistent idempotency/job platform is introduced.

Generated replies and the request-start render snapshot remain available on
completion contention, I/O failure or timeout. Completion is marked attempted
before awaiting, so the same logical state never automatically replays an
unknown in-flight mutation. A cancelled/timed-out worker retains pool capacity
until it really finishes; the existing guard requests rollback before COMMIT.
The final guard/COMMIT race is still unknown, not a promise of thread termination
or rollback of effects. New intentional requests may consume/renew normally.

New witnesses are in `tests/test_policy_eight_findings.py`. They use actual
legacy/registry entry points, real temporary SQLite and pending actions, the
extracted production QQ delayed caller and real executor/model-schema filtering,
plus controlled fake model/backend responses. No network provider, live QQ,
runtime data or ECS operation is used. Full prior702 selection, command suite,
isolated verifier results, final Python3.8 check and review status are recorded
in PRIMARY result-06.json. The old permission-race test now explicitly authorizes
its simulated concurrent admin hard write; its ordinary-member rejection and
exact hard-row assertions are preserved. It first confirms the supported initial
policy is present, then compares the complete raw SQLite row (including revision
and lifetime) immediately before and after the denied member mutation.

Final expanded prior702 plus new regression selection: **774 passed in 104.89s**.
After strengthening the permission-race witness with raw before/after evidence,
that witness is rerun independently. Final commands, isolated verifier evidence,
AST results and exact-head review state are recorded in PRIMARY result-06.json.

The next review round closes the same boundaries at direct callers and SQLite
mutation points. Deletion now needs explicit trusted hard override for active
hard generic policies, the phrase collection, and linked highlight aliases;
the checks and deletion share one transaction. Soft scoped deletion remains
available. Every highlight patch, including color-only/scalar patches, checks
the canonical target-names hard mode both at permission preflight and in the
write transaction without rewriting that names row unnecessarily.

Public-information and Dashboard simulation contexts cannot directly call the
canonical policy show/update handlers or their UI compatibility adapter. Actual
Dashboard chat still reads its selected group's policies/tool blocks, but its
completion does not drain that live group's turn budgets. Both async logical
completion and synchronous compatibility completion report
`not_consumed_simulation`; regular QQ completion retains its existing rules.

Legacy source and backup reads have a 4 MiB byte limit, checked before reading
and after a bounded read to catch concurrent growth. Oversized initial sources
remain unmarked and untouched for operator remediation. Oversized pending
evidence or final source rechecks abort cutover; prior backup/pending evidence
remains available and the import transaction rolls back. Mixed nested/direct
UI or tool maps both migrate: canonical `policies` entries take precedence,
then nested `targets`/`tools`, then distinct direct entries. Existing canonical
SQLite rows retain precedence, migration remains once-only, and deleting an
imported item does not resurrect it from JSON.

An effective TTL shortening creates a new revision, including same-value
generic policies and phrase rules. An older in-flight turn cannot consume that
new budget. A same-value request that leaves effective TTL unchanged retains
the original revision and never implicitly extends it. Existing tool-block
weakening permission checks still apply.

`tests/test_policy_nine_findings.py` covers these boundaries, actual Dashboard
legacy tool dispatch, bounded migration failures and retained
evidence. The production QQ delayed-response witness now executes both loop
paths with one-turn and two-turn body styles plus a one-turn phrase style,
asserting the exact text received by transport after completion. It replaces
the earlier AST-only forwarding assertion and proves final-turn rendering
uses the original snapshot even after its rows expire. Deployment already
sets the identical explicit policy DB path for Bot and Dashboard Supervisor
processes; an isolated two-process/different-cwd regression verifies shared
on-disk visibility. This is source/configuration evidence, not a claim that
production has been deployed or inspected.

The four subsequent review items are checked against the actual callers.
Clearing canonical target names now leaves a highlight row untouched when it
has no embedded names. A retained legacy combined row has only its embedded
names cleared, preserving its existing revision, TTL and metadata. An in-flight
request can therefore still consume the original finite highlight budget; an
expired style cannot return merely because new names are added later.

The ordinary legacy model loop now passes the effective request-start policy
temperature into every model round, including empty-answer/style retries. The
existing current-information delegation uses the same value. The optional
`call_deepseek_tool(..., temperature=None)` parameter preserves configured
temperature for direct callers. No global configuration mutation or storage
reread is needed. The new HTTP-payload regression uses the real loop and model
adapter with a fake HTTP client, an older supplied snapshot and a later policy
renewal, checking both group-policy and configured-default cases.

Unsupported phrase-style fields were already rejected: `_normalize_value`
removes only `phrase`, then `normalize_style` rejects every key outside the
style-field allowlist. `mode`, `source`, `reason`, `ttl_turns` and unknown keys
inside the value now have explicit direct-handler, low-level and executor
regressions proving rejection and unchanged raw rows. Trusted admin metadata
continues through the separate authorized arguments. This finding needed
evidence and tests, not a second validator.

The actual Dashboard legacy witness now returns a known legacy tool call,
requests a group-disabled `get_arsenal_result`, and asserts the model receives
the denial while the backend remains untouched. The same Dashboard caller in
another group reaches a controlled fake backend once, with all live policy
rows/TTLs unchanged. This tests actual dispatch rather than merely returning
a final answer or toggling an environment variable unused by that caller.
Focused witnesses are in `tests/test_policy_four_findings.py` and the updated
Dashboard test; exact final validation and review state remain in PRIMARY
result-06.json. No deployment, live QQ, or real operational job is used.

Final four-item validation: expanded full regression selection **909 passed in
120.17s**; changed-path focused selection **233 passed in 17.52s**; isolated
verifier **3 passed**; Python3.8 AST/annotation checks **44 complete-PR Python
files passed**. Current-head bot review and coordinator approval remain separate
gates from these tests and from the security check.

The b911520 review follow-up keeps the rollback mode usable for explicit policy
requests. Forced canonical policy updates now delegate to the same registered
planner/executor as current-information requests, with the real request context,
snapshot and logical completion state. Member hard-policy denials, temporary
tool blocks, admin authorization and group isolation still apply; the legacy
model is not asked to simulate a successful policy write.

Dashboard legacy replies apply the render snapshot captured by that request to
the image input. The API reply and memory keep the original answer. A preference
renewal during generation cannot restyle the in-flight answer or drain the live
group's TTL. Task07 must preserve this snapshot-to-render boundary when replacing
the legacy Dashboard loop with the shared service.

Migration additionally discovers the old cwd/config/agent_behavior_policy.json
default when no legacy-source overrides are configured. The stable package-root
source retains precedence, followed by the former working-directory source;
each source uses its own existing migration marker and verified backup. Existing
SQLite rows retain precedence and deleted imported values do not resurrect.
Explicit source overrides do not trigger unrelated cwd discovery.

Legacy combined highlight dictionaries move their embedded target names into
the canonical names row at import, retaining their TTL/mode when no explicit
canonical selection exists. An explicit canonical selection, including an
inactive one, wins independently of JSON entry order. Read snapshots and direct
getters exclude stale embedded names in already-migrated SQLite rows; raw rows
remain intact. Expiry/deletion of canonical names therefore cannot reactivate
the old embedded selection, including after a color-only edit of a valid old
style. An explicit authorized repair of a malformed combined style can still
recover its valid names into the canonical row, preserving the existing repair
contract and hard-mode checks. Stacked polite request prefixes such as
“请帮我把” now target the exact requested phrase.

Two review claims required evidence rather than altered behavior: both retired
football direct/prefetch helpers already return an empty string without backend
work, and both Supervisor processes already configure the identical explicit
SQLite path. The former remains covered by direct helper tests; the latter by
the existing isolated two-process/different-cwd deployment regression. Task05
owns search alias expansion; no news shortcut or duplicate policy store is added.
Behavior-record JSON ttl_turns=0 remains permanent under the actual old
get_group_policy `value or 1` and setter contract, including render.phrase_style
stored as a behavior record. Explicit zero on legacy phrase_styles list rows
remains inactive, matching the earlier agreed import contract; negative expiries
and SQLite remaining_turns=0 remain inactive. Both representations now have
separate regressions with unchanged source/backup bytes. No stored zero row is
converted into an active permanent row by this follow-up.

Final b911520-follow-up validation: full previous909 plus27 new witnesses
**936 passed in129.02s**; focused latest/final review selection **61 passed
in18.43s**; isolated verifier **3 passed**; **45** complete-PR Python files
passed Python3.8 AST/annotation checks on the host Python3.10 parser. The first
full run exposed two existing corrupt-row repair expectations; the repair now
preserves those valid fields without reactivating names during ordinary reads
or valid color-only patches. The final full run includes both repaired cases.
No claim of actual Python3.8 runtime, live QQ, ECS deployment or bot approval is
made from these checks.

## Review repair on 38f239a

Schema initialization backfills empty revisions once and installs two narrow
SQLite insert triggers. A legacy `INSERT OR REPLACE` that omits `revision` now
receives a fresh random revision for either policy or phrase rows. Current
writers keep their explicit revisions, including deliberate no-op patches and
turn consumption. A current request therefore cannot consume a replacement
written by the old SQLite insert shape. Normal initialized reads still perform
only schema/read checks and do not acquire a writer transaction. This is insert
compatibility, not a promise that an old process's group-wide TTL decrement
obeys the new snapshot contract; operational cutover still requires upgrading
all policy consumers.

Legacy canonical name selection suppresses embedded highlight names only when
its record passes the same value, expiry-type, mode and metadata validation as
import. An invalid canonical record is retained in the source/verified backup
and rejection count, while valid embedded names retain their style and lifetime.
Valid inactive canonical selections still win, so this does not revive expired
names or rerun an already completed migration.

Phrase reads now select the stored phrase key alongside the serialized rule.
Direct getters, model/render snapshots and expiring-revision snapshots all
exclude a rule whose embedded phrase disagrees with that key. Corrupt rows stay
unchanged for operator repair; ordinary request completion does not consume
them. Valid neighboring rules and other groups continue to work. No new policy
store, permission boundary, configuration setting or public command is added.

The focused witnesses in `tests/test_policy_three_findings.py` execute the old
SQL insert shape followed by the real request-completion service, schema upgrade
and stable reopen, both migration entry orders with invalid records and exact
source/backup preservation, and key-mismatched phrase reads/rendering/expiry.

Final validation: complete previous936-case selection plus19 new cases,
**955 passed in131.06s**. The initial focused run passed98 and failed2 because
the new test supplied a policy-state snapshot directly to the text-render API;
the test now uses the actual `snapshot_text_preferences` adapter, and both cases
pass in the full run. Isolated verifier **3 passed** at
`artifacts/task06-three-isolated/20261213-220714/report.json`; Python3.8 AST and
annotation checks **46 complete-PR files passed** using the host Python3.10
parser. This is not actual Python3.8 execution or bot code approval. No real
provider/QQ calls, runtime-data edits, deployment or merge occurred.

## Review repair on b25ae94: former cwd UI/tool sources

When no legacy source-path override is configured, migration now discovers all
three former `config/` defaults under the current launch working directory:
behavior, UI preferences and temporary tool blocks. Package-root sources are
processed first and keep precedence on conflicting policy keys; missing keys
can still migrate from the launch directory. Identical package/launch paths
are not added twice. Existing explicit source overrides retain their isolated
source-discovery contract; this does not search arbitrary previous directories.

All additional paths use the existing source-kind/path migration markers,
verified byte-preserving backups and once-only migration. Deleted styles and
expired tool blocks do not return on later reads. The actual UI/tool adapter
tests cover both package-source presence cases, retired science-tool block
enforcement, group isolation, remaining lifetime, backup bytes and raw migration
markers, plus identical-root deduplication and explicit override behavior.

Final validation: full previous955 selection plus4 new cases **959 passed in
131.68s**; focused latest/three-findings **50 passed in14.98s**; isolated verifier
**3 passed**, report `artifacts/task06-cwd-isolated/20261213-222925/report.json`;
**46** full-PR Python files passed Python3.8 AST/annotation checks on the host
parser. Initial focused48/2 failure was an overly narrow expected disabled-tool
set: compatibility preserves the old science alias alongside its canonical
tool. The corrected assertions verify both aliases and the stored legacy TTL;
production alias behavior was unchanged. No live operations or deployment.

## Review repair on 13c816a: model observations and failed migration

The registered `show_behavior_policy` tool now uses the same typed, validated
policy-data formatter as automatic model context. Free-form audit `reason` and
`source` fields from either policy rows or phrase rules do not enter its sync or
async tool observation. They remain stored unchanged and available to explicit
human audit formatting (`include_metadata=True`). This does not claim that
quoting arbitrary prose removes prompt injection; tool permissions and confirmed
effects remain independently enforced. An actual runtime/executor/model witness
starts with member-written reasons and verifies the later admin model sees the
typed preferences, without those reasons or sources.
The adjacent phrase-update acknowledgement also omits stored reason/source from
its returned value, so an admin patch cannot reintroduce a member's old audit
reason through the update result. Stored metadata remains available to audit.

An existing, not-yet-migrated source that is malformed, unreadable or disappears
now fails the policy read closed. Before the first read, the existing pending-
source table records observation with empty backup/hash fields; those fields mean
that no backup has yet been authenticated, not that import succeeded. This narrow
stage prevents a later missing-file check from silently forgetting a source that
was observed but never imported. Repair the configured source to resume migration.
After a verified backup is published, the same pending row receives its actual
path/hash and follows the existing interrupted-import recovery protocol. Completed
migration markers, exact backups and once-only/no-resurrection semantics remain.
Never-observed optional legacy files may remain absent on a fresh installation;
absence is not used to dismiss an already observed pending source.

Strict source-read failure applies to policy snapshots and actual executor
disabled-tool checks. Tests inject malformed JSON, bad encoding/document shape,
read denial and a first-read disappearance. They assert no model/backend call,
no completed marker, preserved source bytes and existing SQLite facts, repeated
denial after disappearance, then exact backup and block enforcement after source
restoration. Another group can use the tool after reconciliation.

Nested legacy tool records gain precedence over direct-map records only after
their key, expiry type and metadata validate. Invalid nested entries still count
as rejected and remain in the source/backup; a valid direct entry can now migrate.
Valid inactive negative expiries still suppress direct records, while legacy
null/zero retain their permanent semantics. Tests verify fallback, canonical
science alias blocking, group isolation, exact evidence, expiry/no-resurrection
and valid nested precedence. No new store, configuration or permission authority
is introduced.

Validation: full previous959 plus15 new cases **974 passed in131.64s**. After
that run started, the adjacent phrase-update acknowledgement filter and its
assertion were added; final affected selection **478 passed in30.23s** includes
all15 new cases, policy migration/boundary tests, registry and consumer tests.
Isolated verifier **3 passed** at
`artifacts/task06-migration-failclosed-isolated/20261213-225647/report.json`;
**47** complete-PR Python files passed Python3.8 AST/annotation checks on the
host parser. This is not native Python3.8 runtime or bot approval evidence.
Initial focused200/2 failures exposed a test's incorrect treatment of legacy
null as invalid and an obsolete phrase display expectation; permanent null was
preserved and typed display assertions corrected. The first full selection
971/3 failures were remaining old audit-prose/display assertions, now replaced
with typed-value plus independently retained audit evidence checks. No failure
was excluded. No live provider/QQ/runtime-data/deployment or merge operations.
# Latest review follow-up: dispatch and legacy preservation

The executor re-reads the canonical disabled-tool set immediately before
invoking either a normal or confirmed handler. If the block becomes active
between planning and dispatch, the handler is not called; a policy-store failure
at that boundary also fails closed. This narrows the race at the actual effect
boundary without claiming that a policy update can cancel a handler already
invoked.

Migration records the source-content hash before publishing its backup. A retry
whose source changed after that observation is rejected for reconciliation;
it cannot replace the original pending evidence with newer bytes. Legacy UI
target fallbacks are validated independently, so invalid nested values do not
mask a valid direct-map value. Existing generic SQLite phrase-style rows are
moved to the canonical phrase table during schema opening, preserving mode,
audit metadata, TTL, and revision; malformed rows remain untouched for repair.

Temperature bounds are compared numerically without converting arbitrary-size
integers to float. Request TTL is based on its start snapshot: requests already
in flight with the final active revision may all finish using that snapshot;
later requests cannot read it after the first completed consumption expires it.
The regression test records this overlap contract rather than promising a
reservation system or cancellation of in-flight model requests.

Follow-up verification: all policy suites with the behavior-policy store and
runtime selection passed (**485 passed**); Agent registry and public-tool tests
passed (**204 passed**). Python 3.8 grammar parsing passed for all five changed
Python files; this uses the host parser's 3.8 grammar, not a Python 3.8 runtime.

## Review repair: legacy dispatch, names, and migration rows

The rollback legacy tool dispatcher re-reads the group's disabled-tool set
after argument and group-scope validation, immediately before any backend call.
If a concurrent policy update blocks the tool, or the policy read fails, no
backend runs. The earlier read remains the fast rejection; the second read is
the effect-boundary check, not a claim that an already-entered backend can be
cancelled.

`render.reply_body.target_names` accepts only text or a list of text entries,
with at most 20 names and 64 characters per name; control characters are
rejected. Automatic model policy context omits both the standalone target-name
key and embedded `name_highlight.target_names`. The full values remain in the
policy store and the explicit human audit formatter, while the rendering
adapter continues to use them as display-match phrases.

Legacy generic phrase-style rows containing non-finite JSON values are left
unchanged for repair instead of aborting every policy-store open. Serialization
is validated per row before insertion/deletion, so valid migrations and other
policy reads remain available. Legacy phrase-style records also retain their
bounded audit `reason` in the phrase row and human audit output; it remains
excluded from model-visible policy context.

The overlapping-TTL witness now runs two real `AgentRequest` service executions
with snapshots captured before a policy update. It verifies each request uses
its own captured emoji policy and temperature, while consumption of an older
revision does not decrement or replace the newer stored policy. Focused policy
review tests passed **70 cases** before final recheck. Final policy, store,
registry, and boundary selection passed **673 tests**; four changed Python files
passed the Python 3.8 grammar check using the host interpreter. This does not
claim execution under a native Python 3.8 runtime.

## Current review repair: shared paths and request lifetime

Explicit relative policy database and legacy-source paths now resolve against
the application root, so Bot and Dashboard launched from different directories
use the same store. Absolute paths retain their meaning. The compatibility
scan for former implicit CWD `config/*.json` sources remains; this change does
not relocate existing files or rewrite runtime data. Operators who previously
used an explicitly relative override as a CWD-specific location should configure
its existing absolute location when cutting over.

Automatic model policy context omits renderer-only phrase text as well as target
names. Phrase rules still reach rendering and the explicit human audit view;
the typed context retains an empty `phrase_style_data` field for compatibility.
Deeply nested audit metadata is rejected per record without discarding the
source or aborting valid sibling imports.

Generic SQLite phrase-row migration now copies and deletes within one writer
transaction, re-reading after lock acquisition. It normalizes the phrase in both
the key and serialized value. Invalid rows remain untouched, and ordinary opens
without valid rows to migrate remain read-only after schema initialization.
The pending-source column upgrade also rechecks columns under its writer lock,
so concurrent initializers cannot both add `observed_hash`.

Policy-write task reuse is bounded by an explicit logical request scope. The
Agent service and legacy loop supply their `PolicyTurnCompletion.write_actions`
when available; a retry inside that scope cannot replay a cancelled write or
renew a policy twice. Independent direct executor calls get fresh actions even
when they reuse a ToolContext. The existing trusted administrator recovery path
for a disabled policy tool is preserved. Tests separately verify a soft-policy
member denial caused by the tool block, an eligible actual request decrementing
TTL, and stale snapshots leaving replacement revisions unchanged.

Final verification for this repair: the complete policy selection plus the
original adjacent routing, runtime, science, planning, chat, historical witness,
Dashboard and public-tool tests passed **999 tests** (one existing Pydantic
deprecation warning). The isolated registry/permission/forced-style verifier
passed **3 cases**. All **49** complete-PR Python files passed Python 3.8 grammar
and annotation checks on the host interpreter; no native Python 3.8 runtime was
available. Earlier failed runs exposed obsolete phrase-visibility assertions and
an incorrect new administrator-recovery assertion; the final selection includes
their corrected expectations and all new witnesses.

## Compatibility boundary review

The unregistered `update_ui_preference` adapter now checks the same canonical
disabled-tool set as executor dispatch before calling the policy handler.
Either the retired UI-tool block or the canonical policy-tool block denies
ordinary callers. Trusted administrator recovery remains available under the
existing `policy_tool_recovery_allowed` contract. A failed policy read stops
the write; finite expiry and other groups retain their existing behavior.
Read-only public and Dashboard simulation contexts are rejected before any
policy-storage access, preserving the existing direct-handler boundary.

The old phrase-table mode upgrade rejects deeply recursive JSON per row,
preserving its original bytes and assigning conservative hard protection.
Other valid phrase rows and ordinary policy reads remain usable. The style
repair path also handles recursive JSON, keeping hard-row authorization intact
and permitting an explicitly authorized repair. Database/source
collision detection and former-default path comparison now use the platform's
`os.path.normcase` after resolving paths: Windows comparisons ignore case,
while POSIX comparisons preserve case. Existing exact-path collision rejection
and stable application-root resolution remain unchanged.

The finite-block report finding does not match the current call chain:
`get_group_tool_blocks` iterates `behavior_policy.get_disabled_tools`, which
returns stored rows only. Alias expansion happens separately in
`tool_policy.get_disabled_tools` for enforcement. The report therefore retains
the legacy row's actual reason and TTL and does not invent a canonical permanent
row. A regression checks this separation, group isolation, countdown and expiry.

Prior verification at the previous review head covered the original complete
policy/adjacent selection and 50 complete-PR Python files. This revision's
focused policy/chat/Dashboard selection passed **132 tests**; the expanded
policy/runtime/chat/Dashboard selection passed **719 tests**. All **50**
complete-PR Python files parse with Python 3.8 grammar using the host Python AST;
no native Python 3.8 runtime was available. `git diff --check` passed.

The compatibility adapter also rechecks retired and canonical policy-tool
blocks inside the canonical write transaction, closing the interval between
its initial read and commit. Migration verifies the published backup's content
hash again while holding the transaction that commits migration evidence; a
changed backup rolls back both the marker and imported values. Invalid legacy
UI targets are yielded to the shared importer so they are counted in
`rejected_count` while remaining inactive. Phrase-style repair retains only
supported style and metadata fields, without changing independent SQL hard-mode
metadata.

Policy-store `ValueError` failures, including embedded-NUL SQLite paths, are
contained at the chat snapshot and executor boundaries. Dashboard exposes the
bounded unavailable reply but skips favorability updates and memory persistence
when the policy snapshot cannot be read. Phrase-style intent detection strips
common polite leads such as “我想把” and “能不能把” before interpreting the
target, while preserving existing question and nickname exclusions.
## Current PR #8 review repair

The compatibility UI adapter now normalizes an empty group identifier to the
same `global` scope used by policy reads before its transaction-bound block
guard runs. Its acknowledgement is built from the canonical write result, so
a concurrent follow-up write cannot make the first caller report another
request's style. Legacy UI migration yields invalid nested values for shared
importer rejection accounting, but only a validated nested target suppresses
the direct-map fallback. The dedicated `phrase_styles` container is excluded
from the direct target map, so valid phrase records are not counted as
rejected UI targets.

User-derived UI request reasons are bounded to the policy metadata limit before
the canonical tool receives them. Policy `ValueError` failures are handled in
the legacy executor and completion paths alongside SQLite and filesystem
failures, preserving the bounded unavailable result and generated reply.
Focused review repair validation passed **106 tests**:
`python -m pytest tests/test_policy_sourcery_six.py
tests/test_policy_compatibility_review.py tests/test_policy_final_review.py
tests/test_arteta_agent_routing.py -q`.
The broader task06 selection passed **1022 tests** before the final dedicated
legacy-dispatch `ValueError` witness was added; that witness is included in the
106-test focused rerun above.

# Task 09 — Group-scoped autonomous activation opt-in

## Behavior

Autonomous participation defaults off. A group can enable it through the
persisted behavior policy `reply.autonomous_activation.enabled`; the policy is
strictly boolean and stored in the existing central behavior-policy store.
Only a configured bot superuser, the existing bot administrator, or that group's
administrator/owner can change this policy from a verified current-group event.
Policy read errors fail closed.
Reader exceptions emit only the exception class, without exception messages or
credentials. Ordinary noncandidate chatter never reads the policy store; the
activation gate runs necessary synchronous store reads in an executor and stops
waiting after one second. A timed-out synchronous read may finish afterward.

Commands, bot mentions/naming, pending-action confirmations, and explicit image
questions remain direct request paths and do not require autonomous opt-in.
Ordinary chatter reaches the activation judge only when that group's policy is
enabled and the bot runs with `ARTETA_USE_AGENT_REGISTRY=true`. The legacy
tool loop serves explicit chat and rechecks power and mute between model and
tool calls. The previous process-wide `ARTETA_AGENT_AUTONOMOUS_ACTIVATION`
setting is no longer used.

The bot power switch and group mute are checked before trigger detection and
again at chat processing and deferred response boundaries. This suppresses
activation calls, initial processing, explicit no-reply retries, error
fallbacks, and response side effects when the entry is no longer allowed.
Autonomous provenance follows the request through `allow_no_reply`, so opt-out
during the activation judge, model processing, or rendering suppresses the
pending autonomous reply. Explicit requests keep their no-reply retry behavior.

The answer helper accepts an async `send_allowed` predicate and evaluates it
after primary rendering or the Cream fallback, immediately before the QQ send.
The same predicate guards each artifact and queued emoji. Transport/policy
helpers stay independent of NoneBot authorization; the chat caller supplies the
current event gate. The tool executor checks it before running write tools and
before creating or consuming a pending action. Explicit confirmations still
work with autonomous participation off. A confirmed QQ like operation also
checks the gate before each additional call. Favorability and profile
transactions check the predicate before commit and roll back if blocked during
database awaits.
Memory writes and profile scheduling recheck after their preceding awaits.
Preparation rechecks the gate after incoming-message logging, quoted-message
retrieval, image analysis, player data reads, and external context lookups.
Relationship-count writes roll back when the gate closes before commit. A
blocked relationship or favorability transaction aborts the current turn even
if the gate reopens before its caller checks again. Favorability rollbacks
return no result, so the caller cannot format or persist a response from a
discarded transaction.

`塔闭嘴` and `塔说话` require the configured bot superuser, the existing bot
administrator, or an admin/owner from the current group. Event user identity
must match the sender before mutation. They retain their names and in-memory
state; authorized unmute remains available with global power off. `/算法` and
all its aliases check mute/power before vision, solving, and final sends. Group
poke and pat responses check power and mute before both the reply and the
return poke.

## Scope and risks

The opt-in is a persisted group preference, separate from global power and the
existing in-memory mute mechanism. Existing data are untouched. Muting remains
process-local as before. A mute/power change cannot cancel a model call or QQ
request already in flight. Each later side effect is checked afresh; state
already committed while allowed is not retroactively undone. Incoming-message
logging remains intact.

Task06's authoritative SQLite migration, bounded policy worker pool,
transactional write guard and request-scoped TTL completion are integrated from
`2053bd7` (including Task06 `1adc51a`). JSON files are migration sources, not a
concurrent fallback backend. No second policy store or executor is introduced.
Activation reads use the dedicated bounded pool; timed-out underlying reads
retain their capacity until actual completion. A request captures the live
SQLite activation revision, bypassing its request-start policy snapshot.
Off/on, delete/recreate or renewal changes invalidate the old autonomous turn;
an unchanged finite policy retains Task06's remaining-TTL/revision semantics.
The per-turn mood-emoji queue remains request-scoped. Items are discarded when
that turn closes before delivery.
The Agent runtime checks participation before/after model calls, before tool
batches and finalization. The executor checks all tool permissions, including
safe reads and delegated legacy current-information tools, immediately before
the handler. Image/Markdown/link/document tools recheck after awaited work and
before artifact persistence. A timed-out external request already in flight
cannot be withdrawn.

`participation.py` owns sticky request gates and guarded database commit.
`participation_lock.py` supplies a bounded cross-thread/process file lock shared
by power writes, mute mutations, policy transactions and guarded commits. On
the aiosqlite worker, live gate validation and SQLite commit occur inside that
lock without an intervening await; a queued commit rolls back if revocation
won the lock. Completed commits are ordered before a later revocation, not
retroactively undone. Unknown arbitrary async predicates are denied at commit
rather than pretending their check is atomic. Policy writes retain Task06's
cancel-before-commit guard and check request participation inside the same lock.
The lock defaults to `data/participation.lock`; optional
`ARTETA_PARTICIPATION_LOCK_PATH` must identify the same lock across cooperating
processes. Direct SQL/file edits bypassing project APIs are unsupported.

Main reply delivery returns no receipt when the send gate rejects it. Only a
successfully accepted primary send is followed by daily-history then vector
memory persistence, independently of later participation closure. Secondary
artifacts/emojis still require a fresh gate. A history-write error stops later
side effects and does not claim a successful history write; durable delivery
outbox/reconciliation remains outside this patch. Request-scoped unsent emojis
are intentionally discarded on revocation, not replayed after reopening.

Task08 still needs to preserve keyed strict boolean parsing, canonical admin
authorization and this gate interface. Task11's receipt/outbox improvements
must preserve accepted-main-only memory and history ordering. Power/mute
off/on entirely between checks is not represented by the activation revision;
observed closure is sticky, while autonomous policy off/on is durable.

## Verification

Focused tests cover default-off behavior, group isolation, invalid values,
admin/member authorization, and activation suppression when the entry gate is
closed. Executable deferred tests inject changes during the initial model,
explicit retry, primary/fallback render, aliases, favorability, profile work,
artifact delivery and emoji delivery. Temporary SQLite transaction tests verify
blocked favor/profile writes roll back. Tests also exercise the real Agent
executor with a stub model and QQ adapter, including blocked and retried
confirmations, a policy read deadline, and late mute/power changes during poke
responses.
Preparation tests revoke power, mute, or opt-in at each asynchronous stage and
assert that no later stage starts while incoming logging still completes.
SQLite tests cover reply and mention upserts, existing and new relationships,
and administrator/member favorability rollback followed by immediate unmute.
The solver passes its entry gate into quoted-message preparation, and the
confirmed profile tool passes its effect gate into the profile transaction.
Both callers are exercised through their real helpers with revocation during
the awaited work.
Python 3.8 syntax compatibility is checked with `ast.parse` using the 3.8 feature
version. The focused command is:

```text
python -m pytest tests/test_arteta_activation_boundaries.py tests/test_arteta_chat_vision.py tests/test_arteta_chat_commands.py tests/test_arteta_agent_behavior_policy_store.py tests/test_arteta_agent_registry.py -q
```

## 2026-12-15 PR7 closeout

The inherited merge had `HEAD=601e401`, `MERGE_HEAD=2053bd7`, nine unmerged
index paths and already edited marker-free working files. The staged merge
content was retained; no reset/abort, other-worktree edits or deployment was
performed. `origin/main=466240b` additionally contains Task04; this merge does
not silently substitute a different second parent. Coordinator must account
for that base difference before merging the PR.

Latest Sourcery findings on `5388385`/`601e401` were read directly from GitHub,
not inferred from check color. The current check on `601e401` is SKIPPED due to
quota; neither that nor earlier green SHAs is current-head approval.

Review coverage includes concurrent migration/update, bounded reads, strict
operational authorization, cross-group denial, request snapshots, write guard
cancellation, TTL preservation/renewal, off/on revision invalidation, queued
commit revocation, later model/safe-read suppression, artifact persistence,
quoted/profile callers, accepted history/memory and intentional emoji discard.
The new focused suite is `tests/test_activation_integration_review.py`.

Validation before merge completion:

- Combined activation/registry/runtime/routing/chat/help/docs/Dashboard-chat
  and all 17 `test_policy_*.py` files: **1019 passed**.
- After adding the real subprocess lock regression, focused integration,
  activation, chat commands and vision: **165 passed** (4.52 seconds).
- Historical/property regression `tests/test_chat_historical_properties.py`
  and `tests/test_historical_properties.py`: **39 passed, 1 skipped**.
- Python 3.8 AST: **67 changed Python files passed**; `git diff --check` passed;
  no conflict markers remained in working source, tests or command docs.
- Commands verifier: **2 passed**,
  `artifacts/verify/20261215-121210/report.json`.
- Activation candidate and judge fail-closed verifiers: **1 passed each**,
  `artifacts/verify/20261215-121217/report.json` and
  `artifacts/verify/20261215-121218/report.json`.
- Agent permissions verifier: **3 passed**,
  `artifacts/verify/20261215-121220/report.json`.

All seven verifier cases ran, with zero failed or skipped cases. The commands
verifier initializes NoneBot and imports 16 main plugins in an isolated local
environment. No production bot/NapCat session, model API or deployment was
started for this closeout.

## 2026-12-15 Task04 integration follow-up

After the PR7 closeout commit, the coordinator explicitly authorized integrating
`origin/main=466240bc29b535581aca5f288ca9281401c8ae9d` on this branch. Task04's
football-sync command migration is preserved: `刷新情报` is now an alias of the
admin-only global football sync, and `足球情报维护 status/retry/rebuild` is the
bounded maintenance interface. The old PR1 audit row was marked historical;
README, user docs, help and their contract tests now describe the current
semantics. Autonomous activation remains controlled only by the group policy;
the retired process-level setting is not documented as an active switch.

Task06 remains the only policy persistence implementation. Its transactional
SQLite store is authoritative; JSON documents are migration inputs, not a
concurrent fallback backend. Writes serialize through SQLite transactions,
`write_guard` cancellation and the shared participation lock. Activation reads
use the bounded policy worker pool; a timed-out read keeps its slot until the
underlying synchronous read completes. The autonomous request retains the live
policy revision, so off/on invalidates an older request even if the final value
is true. No duplicate policy database or executor was added.

The supplied live-comment snapshot contains 45 threads, including 27 unresolved
threads on the old `601e401` head. Their current-code disposition was checked
against the actual callers and tests, rather than applying comments blindly:
SQLite replaces the cited JSON write fallback; bounded reads, revision-based
off/on invalidation, model/safe-read/tool/artifact gates, profile/quote/relationship
guards, commit ordering, and accepted-send history/memory are implemented and
covered by the current suites. Participation state is encapsulated in the
dedicated `participation.py` gate; `arteta_chat.py` supplies its event-specific
power/mute adapter. Unsent mood emojis are intentionally discarded when the
request gate closes and are not replayed after reopening; this is the documented
request-scoped behavior, not an unnoticed queue-preservation failure. Already
in-flight external calls cannot be withdrawn, and writes made while authorized
are not retroactively undone.

After Task04 integration, validation passed:

- Activation/chat/runtime plus all `test_policy_*.py` suites: **1064 passed**.
- Task04 football-intelligence selection: **197 passed**, one Pydantic
  deprecation warning.
- Combined activation, docs/help and football-sync regression selection:
  **868 passed**.
- Live GitHub PR head before this follow-up was `852455a`; its merge state was
  `CONFLICTING`/`DIRTY`. Sourcery was `SKIPPED` due to exhausted quota; this is
  not approval, and no green state from an earlier SHA is treated as current.

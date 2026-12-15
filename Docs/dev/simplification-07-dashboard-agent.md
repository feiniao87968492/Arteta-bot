# Task 07 — Dashboard shared Agent service

## Scope and divergence check

The baseline Dashboard used `arteta_tools.run_tool_loop`, with a separate
`/算法` HTTP/render branch. QQ already used `planner.run_agent_loop` →
`AgentRequest` → `run_agent_request`. Several registry tools lazily imported
matcher-bearing chat/image/daily/weekly/news plugins, so merely switching the
loop would fail in the independent Dashboard process. Existing `require_auth`
also returned a fixed admin identity without validating its bearer token.

The audit covered direct handlers, schemas, executor calls, stored confirmations,
admin flags, group arguments, policy writes/TTL, user facts, image descriptions,
document URLs, generated artifacts, model-generated file markers, rendering and
memory failures, selected environment/Magpie configuration, and read-only mode.
This task does not implement new policy storage, document schemas, Cream
renderers, management services, developer mode, or live QQ transport.

## Convergence and behavior

- Dashboard now calls the same `AgentRequest` service and registry runtime as QQ.
  The QQ planner and Dashboard both use `request_preparation.build_agent_request`.
  It prepares identical untrusted identity/level/favor/image/quote context and
  derives vetted link/document context when the transport has not supplied it.
  Transport-specific conversation history remains in each transport. Shared
  persona constants, reply contract, planning, policy interpretation, budgets,
  deterministic favor evaluation, and sanitized trace remain authoritative.
- `/算法` and the other science intents go through `solve_science_question`.
  The previous Dashboard-only algorithm routing/render/memory branch is removed.
  The shared subject router retains the former Dashboard command aliases,
  including `amath` and `战术演练`, with explicit math/algorithm subjects.
  A request-local science completion callback supplies the pure Dashboard
  Magpie provider rather than importing the QQ chat matcher. Existing selected
  environment behavior and the exported completion helper remain compatible.
  Saved `algo.coach` instructions are retained as untrusted style data.
- A frozen, server-created `AgentCapabilities` value and per-request service
  bindings live on `ToolContext`, outside the client DTO. Simulation allows
  safe public information tools, document reading, image understanding and
  generation, local render artifacts, scoped memory and soft policy operations.
  Missing services return explicit errors; they do not fall back to QQ plugins.
  Public football knowledge reads use the pure SQLite store without initializing
  the live football plugin. Simulation observations do not write through to the
  global football knowledge queue.
- Live QQ sends, likes, emoji dispatch, bans, deletion, destructive/profile
  confirmations, live group/profile/report readers and developer tools are
  excluded. Executor checks precede validation/pending-action creation or
  consumption, including forged admin/confirmed contexts. Direct effectful
  handlers also reject simulation. Existing QQ contexts default to unrestricted
  transport capabilities and retain their existing permission/confirmation
  checks; the capability boundary is an additional restriction.
- Simulation group IDs are `dashboard:` plus SHA-256 of the requested group ID.
  The response retains the caller's display group ID. Favor, aliases, facts and
  policy use the internal scope, so entering a real numeric QQ group ID does
  not read or mutate that group's data. Cross-group executor arguments remain
  forbidden even with a forged `is_admin` flag. Historical unnamespaced data is
  preserved in place, without automatically exposing it to a new simulation.
- Soft policy and fact handlers independently reject read-only or non-simulation
  scopes. Simulation cannot change reports, entertainment, autonomous activation,
  profile refresh scheduling or developer/permission keys, even when an admin
  flag is injected. No policy store or configuration namespace is duplicated.
- The API uses `require_verified_auth`, accepts only bounded message/identity/
  image fields, and rejects client capability/admin/service fields. Dashboard
  read-only mode returns HTTP 403 before provider, Vision, memory or policy
  operations, avoiding lazy storage migrations as well as explicit writes.
- `reply` always contains the complete answer, independent of an image preview.
  If rendering entirely fails, the response uses `reply_format=text`. Failed
  memory persistence leaves `memory_saved=false` while returning the answer.
  A first negative favor change is now stored as negative, matching the shared
  evaluator instead of being clamped to zero on the initial insert.
- Response additions are `simulation`, `memory_saved`, `trace` and `artifacts`.
  Image artifact registration originates from a successful executor result and
  records group/user/request identity. Delivery checks those identities, the
  resolved artifact root, PNG signature, an 8 MiB per-file limit and four-image
  limit. Model markers alone never authorize file reads. The existing web page
  still renders its usual reply image/text; expanded trace/artifact presentation
  is available to API clients and is not advertised as a new web UI.

## Verification

Run from the task07 worktree, with test-owned SQLite/Chroma/policy paths and
injected provider/renderer/vision implementations; no production sends or model
requests were made:

```text
python -m pytest tests/dashboard tests/test_arteta_agent_runtime.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_science.py tests/test_arteta_agent_runtime_progress.py tests/test_arteta_favorability.py -q -rs
526 passed, 1 skipped

python -m pytest tests/test_arteta_agent_routing.py tests/test_arteta_agent_planning.py -q
40 passed

python -m pytest tests/dashboard/test_bot_chat.py tests/dashboard/test_shared_agent_chat.py -q
43 passed after preserving saved science prompt instructions

python -m pytest tests/dashboard/test_bot_chat.py tests/dashboard/test_shared_agent_chat.py tests/test_arteta_agent_routing.py tests/test_arteta_agent_planning.py -q
85 passed after command-boundary and football-score regression coverage
```

Coverage includes unauthenticated/invalid/valid bearer tokens, client DTO
escalation, multi-tool plus Vision execution, provider tool payloads, direct and
confirmed QQ denials without consumption, scoped facts/policy/favor, protected
policy writes, read-only no-mutation behavior, full-text preservation and render
failure, trusted artifact bounds, and a fresh subprocess with matcher imports
blocked while actual provider/executor paths run against fakes. The skip is the
existing frontend runtime check requiring unavailable `dashboard/web` frontend
dependencies (`esbuild`); no relevant failure is hidden by a full-suite result.
Python 3.8 AST and annotation compatibility are checked separately with
`python artifacts/simplification-20261213/check-py38-07.py`. The ignored script
checks changed Python sources against the task's recorded main baseline and
rejects modern builtin generic and union annotations. Whitespace validation uses
`git -c core.whitespace=cr-at-eol diff --check` for the repository's CRLF files.
The compatibility check passed for all 31 changed Python files.

## Integration contracts and limitations

At verification, remote main was still
`db89601404f40913ddea1d81ce61cf3f4e285752`. Related task branches were unmerged;
their implementations were not copied into this worktree. Rebase and rerun the
focused suites when the coordinator merges them:

- Task06: keep its canonical SQLite authority, validated policy parsing (including
  keyed values), migrations and admin checks. Retain this simulation/read-only
  guard on direct policy and legacy UI adapters. TTL is consumed by the shared
  Agent runtime only for normal requests; Dashboard read-only requests never run.
- Task05: preserve pure document/image providers and its structured artifacts.
  Extend delivery only through current-request registration, never by parsing
  model-generated text/file paths. This task only surfaces registered PNG
  images, not future document/text export formats.
- Task11: retain Cream primary/PIL fallback and its bounded continuation
  behavior. Dashboard keeps the complete answer in the API and memory even when
  the renderer produces a preview. No renderer implementation was duplicated.
- Task13: preserve the separate server developer-mode opt-in and live admin
  binding. It must not grant developer access to a simulation or turn into a
  writable policy key.
- Tasks02/08/09/10/12: management receipts, pure profile refresh, send-time
  power/mute checks, report drafts and entertainment policy remain owned by
  those tasks. Keep simulation early denials when resolving their small shared
  handler/executor conflicts. Dashboard supplies false `send_allowed` and
  `effect_allowed` callbacks for the upcoming transport contract; capability
  checks must compose with, not replace, live authorization.

User documentation receives only the new Dashboard behavior paragraph; task14
owns the full integrated documentation audit. No ECS deployment, live bot
startup, runtime-data migration, branch merge or production validation occurs
in this task. A fresh current-head Sourcery review is required before merging;
a green security check or older-head review does not satisfy that gate.

## PR14 review repairs (2026-12-13)

The independent review fixes retain the shared Agent/capability design:

- Documents and provider-returned image URLs use the same bounded download.
  Every hop resolves off the request loop and connects to a validated public
  IP while preserving the original HTTP Host and TLS certificate hostname.
  Task11's broader page fetching and rendering paths should share this
  transport behavior on integration.
- Every JWT signing/verification path requires an explicit persistent
  `DASHBOARD_SECRET_KEY`, regardless of bind address, public mode or worker-count
  discovery. Missing keys and the development default fail closed. The local
  launcher reuses an existing environment key or generates one for its session;
  provide a persistent key explicitly for restarts and independent workers.
- `POST /api/bot-chat/messages` accepts a stable `request_id` (8–128 ASCII
  letters/digits/underscore/hyphen). The client creates one per logical turn and
  reuses it for an explicit identical retry after response loss. It never retries
  automatically. A synchronous ref guard rejects same-render duplicate clicks.
- Image validation bounds encoded input before decoding. The route-specific
  ASGI middleware verifies authentication before buffering and bounds actual
  HTTP body bytes before JSON parsing even with
  absent, chunked or misleading Content-Length. Four images, each at most
  6 MiB decoded, remain supported; the body ceiling includes four encoded image
  allowances and worst-case escaped Unicode text (12 bytes per accepted Python
  character, including supplementary-plane characters), identifiers and framing.
  Authenticated bodies spool to temporary files and replay in 64 KiB chunks.
  At most two chat requests per worker retain admission through parsing, Agent
  execution and response completion; saturation returns 503 before body reads.
  Each worker therefore has a bounded aggregate of parsed chat bodies; deployment
  worker count and provider concurrency still need to fit available memory.
- Image, render, document and link-snapshot publication uses UUID filenames and
  exclusive creation. Production writers share an absolute repository artifact
  root, independent of working directory. Delivery still requires matching
  request/group/user registration and bounded PNG reads. Link snapshot
  registration uses the tool's generated artifact fields. The existing temporary
  document fallback remains available when the primary directory is unavailable.
- Alias reads precede model execution and favor mutation. Each favor transaction
  reads old level and applies/readbacks its delta atomically; simultaneous
  threshold-crossing turns report the transition only once. Optional rendering,
  memory and audit failures retain the successful answer. Audit failure is
  reported as `audit_status=failed` without retrying the Agent.
- `MemoryStore.add_memory` returns an explicit bool. Dashboard sets
  `memory_saved=true` only for literal True, including for injected adapters;
  a None result is not success. Initialization/query/write outages are
  best-effort, with sanitized operation/type warnings instead of exception
  payloads. Original conversation text remains available when rendering fails.
- Vision is isolated per image; accompanying text and other successful images
  survive an individual failure. Image-only total failure returns a specific
  503 before entering Agent or SQLite chat state. Optional bounded `quoted_text`
  travels through the same pure context preparation as QQ.
- Every source used by live group/member inventory excludes `dashboard:*`
  scopes, and group-management routes reject direct access to them. Existing
  simulation records remain stored and numeric QQ groups stay
  visible. Context parity tests compare every parsed shared field, including
  image/quote; multi-tool tests inspect the actual analyze_image observation.

The durable claim/replay protocol stores `dashboard_chat_turns` and
`dashboard_chat_active_scopes` in the configured chat SQLite database. The token
subject binds the claim identity; request payloads are fingerprinted, not stored
in the claim table. A payload mismatch returns 409. Completed responses replay
without model/tool execution, favor changes, memory writes or artifact creation.
Missing request IDs remain backward-compatible one-shot turns and cannot provide
retry deduplication; API clients must persist and reuse their logical request ID.
The browser retains an ambiguous request ID in memory for an identical explicit
retry, not across page reloads. The authenticated actor is not supplied by JSON.

An atomic scope claim rejects overlapping simulation turns before vision/Agent
execution, preventing older in-flight turns from committing policy after a newer
accepted turn. Rejected busy turns were not claimed and may be submitted later.
Claims are never automatically stolen or expired: cancellation, process death or
failure after side effects can leave an unknown outcome and a locked simulation
scope. The same request returns 409 rather than replaying effects. Operators must
inspect the recorded request, favor/memory/policy state and logs before manually
reconciling an abandoned claim. Completion failure returns a sanitized 503 and
keeps the claim; this is at-most-once admission with durable response replay, not
an atomic transaction spanning SQLite, ChromaDB and provider effects. Claims and
responses are retained; storage retention needs an operator-defined horizon that
does not silently permit old logical requests to execute again. Back up the two
tables with the chat database. Memory and audit persistence remain best-effort.

Task06 policy concurrency and request-start snapshot TTL are integrated from
main; lasting-preference-versus-fact routing remains an integration dependency
and is not claimed fixed. This branch does not add another policy authority. Preserve task05
search routing, task11 transport/render boundaries and task13 developer gates
on integration, then rerun these Dashboard paths against the merged helpers.

Current repair verification:

```text
python -m pytest tests/dashboard tests/test_arteta_agent_runtime.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_science.py tests/test_arteta_agent_runtime_progress.py tests/test_arteta_favorability.py -q -rs --tb=short
551 passed, 1 skipped (existing frontend dependency/esbuild check)

python -m pytest tests/test_arteta_agent_routing.py tests/test_arteta_agent_planning.py -q
40 passed

python -m pytest tests/test_arteta_memory.py -k test_memory_add_reports_actual_persistence_success -q
1 passed

python artifacts/simplification-20261213/check-py38-07.py
39 Python files passed grammar and annotation checks

git -c core.whitespace=cr-at-eol diff --check
passed
```

A separate memory/routing/planning run returned 45 passed and the two existing
memory render-stub import failures in `test_recent_messages_match_alias_query`
and `test_recent_messages_match_profile_alias_without_nickname_row`, both missing
`text_to_reply_bubble`. Task11 owns those stubs. They are not attributed to the
new memory persistence contract, whose unavailable/failure/success regression
passes. No runtime data, real provider or QQ send was used for verification.

## Main integration (2026-12-15)

- Integrated main `466240b`, retaining Task 06's unified SQLite policy authority,
  bounded policy IO, cancellation guards, request-start render snapshot and
  one-turn TTL completion. The shared request builder now forwards the policy
  snapshot and outer-turn completion object from QQ instead of dropping them.
- Capability checks remain enforced on direct/confirmed execution and handler
  paths. Public-information contexts coexist with simulation capabilities;
  read-only simulation does not consume TTL. Dashboard policies render only in
  the hashed simulation scope, while policy-store outages skip favor and memory
  mutations. Football reads preserve request-local storage and worker offloading.
- Removed the conflicting legacy memory-to-style side effect; explicit memory
  persistence succeeds only on literal `True`. Legacy UI compatibility delegates
  to the unified policy writer and retains simulation denials.
- Current complete Dashboard, registry/runtime/science/progress, routing/planning,
  favorability and `test_policy_*` selection: **1108 passed** in 103.77s. Two
  existing Pydantic class-config deprecation warnings remain. The cancellation
  regression isolates the shared solver from policy-IO admission latency while
  still verifying that the in-flight coroutine is cancelled.
- No deployment, production startup or live QQ/provider effects were attempted.
  Substantive bot review on the exact integrated head remains required; skipped,
  quota-exhausted or older-head results do not satisfy that merge gate.

## Live unresolved-thread audit (2026-12-15)

Audited all 18 unresolved threads from `14-threads.json` in the coordinator's
`arteta-live-audit-20261215-203803` snapshot against original branch head
`08ae16d4` plus this repair. Thread suffixes below identify the full GitHub
`PRRT_kwDOSXiLvM7...` IDs. No bot-authored text or thread state was rewritten.

| Thread suffix | Disposition and current evidence |
| --- | --- |
| `Dbie4`, `Dcj9k`, `DxbTl`, `DyxyR` | Already addressed by main Task06: every policy write uses SQLite authority, `BEGIN IMMEDIATE` and revisioned rows; JSON is migration input, not a writable fallback. Existing policy concurrency/migration regressions are retained. |
| `Dbie6`, `DyxyH` | Already addressed by main: consumption uses request-start `(key, revision)` witnesses, and simulations do not consume live policy TTL. New policies cannot be aged by an older snapshot. |
| `DyxyN` | Already addressed by main: `complete_policy_turn`/`finish_agent_run` catch storage finalization errors and retain the generated answer; `test_policy_final_review.py` covers this failure. |
| `DxbTb`, `Dyxxg` | Fixed: no process-local JWT fallback, even when CLI worker count is not reflected in `WEB_CONCURRENCY`; independent-process verification and missing/default-key regressions pass. |
| `DxbTh`, `Dyxxa` | Fixed: actor-bound stable request IDs, cross-process atomic claim, completed-response replay and unknown-outcome rejection. HTTP and service tests assert one model call and one memory/favor application after duplicate delivery. Cancellation during an in-flight SQLite claim waits for the worker and releases only a claim that has not started Agent work; image preflight validation/vision failure releases its unused claim so a retry is possible. |
| `Dyxxq` | Fixed: disk-spooled request body, bounded replay chunks and two active chat requests per worker, with cancellation releasing admission only after pending spool I/O finishes. |
| `Dyxxw` | Fixed: body budget covers four near-limit images plus maximum-length escaped non-ASCII message/quote/identifier fields; supplementary-plane Unicode witness included. |
| `Dyxx5` | Fixed: QQ extraction and Dashboard delivery share the repository artifact resolver with absolute/legacy root compatibility, extension/size bounds and resolved-root containment; traversal and symlink escapes are rejected. Dashboard delivery retains request/group/user registration and uses the same artifact root, independent of its process working directory. |
| `DyxyB` | Fixed for Dashboard turns: cross-process scope admission prevents overlapping accepted turns from running the Agent or writing policy out of order. Busy attempts return 409 without a claim; independent groups remain independent. |
| `Dyxyd` | Already addressed by integrated main: captured render snapshot is applied only at the image boundary. New regression changes the live policy during generation and proves the image retains the old red style while API reply and memory stay plain. |
| `Dbie7`, `DyxyV` | **Still unresolved / Task06 coordination dependency**: arbitrary ongoing behavior text can still reach `remember_user_preference` and ChromaDB. Removing the old memory-to-style side effect did not implement general preference-to-policy routing. Reported to the Task06 owner; no guessed Chinese classifier or parallel policy writer added here. |

Final verification after claim-cancellation refinement: complete Dashboard,
registry/runtime/science/progress, routing/planning, favorability, artifact
compatibility and all `test_policy_*` tests: **1135 passed** in 110.82s, with
two existing Pydantic deprecation warnings. The targeted claim-store and
shared-chat regressions: **75 passed**, including repeated cancellation, cleanup
failure, safe removal of an unstarted claim, and vision/invalid/empty preflight retry. Cross-process claim/replay/crash
tests and HTTP duplicate-delivery tests run against isolated databases without
provider or QQ effects. Node client idempotency regressions: **2 passed** (also exercising a client without
`crypto.randomUUID`, as on non-secure HTTP origins); Vite production build passed;
Python 3.8 AST grammar checks passed for all **13 changed Python files** and Git
whitespace checks passed. Exact commands and final SHA are reported to the
coordinator. Sourcery quota exhaustion/`SKIPPED` is not
approval. No production startup, deployment or GitHub PR/main merge is performed.

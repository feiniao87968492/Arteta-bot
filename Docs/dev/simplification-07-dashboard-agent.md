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

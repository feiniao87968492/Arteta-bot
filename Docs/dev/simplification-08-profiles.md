# Task 08: Profile Refresh

## Behavior

- Profiles remain in the existing `players.profile_json` column and successful
  changes continue to be recorded in `profile_updates`; no profile data is
  discarded or migrated away.
- Automatic refresh eligibility is centralized in
  `plugins/arteta_agent/profile_refresh.py`. It refreshes daily, when bounded
  recent-message rules detect a new explicit first-person personal fact, or on
  explicit user request. Message volume alone never triggers an update.
- Fact detection is deliberately narrow and bounded to explicit name, age,
  work/education/location, interest, and supported-team statements. Questions,
  hypotheticals, quotations, obvious third-party reports, and unrelated chatter
  are excluded.
- Existing fields are merged rather than erased. Context size, output fields,
  output length, attempt cooldown and SQLite lease are bounded. The service only
  records success after the profile and history update commit; provider,
  validation, stale-write, or database failures do not advance success time.
- `更新档案` and `刷新我的档案` are explicit self-service aliases. The Agent
  write tool remains confirmation-gated and ordinary users may only update
  their own profile in the current group.
- Only admins may change the group-wide refresh interval or attempt cooldown,
  since both affect provider costs for every group member.
- Admin-requested updates also remain inside the current group. Both chat
  context and profile display sanitize malformed legacy aliases before joining
  them; nickname lists are deduplicated and capped at 32 entries.
- A fingerprint is stored only if the provider affirms the fact and the final
  merged field contains it. Full fields and full alias lists cannot manufacture
  a successful refresh when nothing new is stored. Combined interests are
  detected item by item; specific team statements take precedence.
- Dashboard saves carry a baseline profile and merge only changed fields inside
  a write transaction. Conflicting edits return 409 and leave stored data and
  history untouched. Successful saves append coherent history; a refresh whose
  snapshot has become stale is discarded.
- Dashboard reads and edits use the same effective history-backed baseline for
  legacy empty profiles. Clearing writes an internal `_profile_cleared` marker,
  which is displayed as an empty profile and prevents history resurrection.
  Audit history is retained; a later explicit edit can replace the cleared state.
- Supported legacy list-valued fields retain every stored item when a generated
  string is merged. Interest confirmation accepts exact affirmative wrappers
  (`喜欢徒步`, `爱好是徒步`), while negated or historical statements are excluded.
  Both generated and finally stored values must confirm a fact before hashing it.
- Explicit provider, validation and database errors are reported as failures;
  cooldown, no input and no new content remain non-updates. Failed attempts do
  not record success and still consume the provider-call cooldown.

## Policy

Refresh interval and automatic attempt cooldown use the shared Behavior Policy
store: `reply.profile_refresh.interval_seconds` (default 86400, range 3600 to
2592000) and `reply.profile_refresh.cooldown_seconds` (default 600, range 60 to
86400). Automatic and explicit attempt timestamps are stored separately, so a
recent automatic attempt does not suppress a user-requested refresh. No
profile-specific configuration file or runtime switch is introduced.

`reply.profile_refresh.group_cooldown_seconds` defaults to 60 (range 60 to
86400) and is admin-only, like the two other profile policy keys. Every automatic
or explicit refresh must claim the same SQLite `profile_refresh_group_state`
row in a `BEGIN IMMEDIATE` transaction before calling the provider. The claim
retains the attempt timestamp after failure, and a token-owned 120-second lease
prevents simultaneous group calls while an attempt runs. Separate users, service
instances and processes share this bound; other groups remain independent.
Per-user daily/automatic/explicit rules still apply. A rejected command reports
that the member or group is refreshing/cooling down and can be retried later.
This is a small profile-specific claim, not an independent policy store.

Private chats retain the existing `group_id="private"` data scope, but their
shared-call claim key is `private:<user_id>` so unrelated direct-message users
do not block one another. Per-user leases and cooldowns still reject duplicate
requests by the same person.

## Review follow-up: lifecycle and authorization

- Automatic eligibility retains the clear marker as explicit state. Neither
  daily expiry nor a new personal fact recreates a cleared profile. An explicit
  refresh request or Dashboard edit can create a new profile; old audit rows
  remain available and never override an intentional clear.
- Refresh snapshots use the history-backed profile when the current stored
  JSON is empty. The conditional write still compares the original stored JSON,
  and history records that raw prior value, so a Dashboard change during model
  generation continues to invalidate the refresh.
- Committed manual edits record `_profile_manual_edit_at` and the current
  messages rowid boundary in the stored profile. These internal fields are
  server-owned: submitted values cannot change them. Automatic refreshes use
  only later messages and treat the edit as a scheduling baseline. Old messages
  cannot undo a manual correction, even after the daily interval. Explicit
  user-requested regeneration may intentionally reconsider earlier messages.
  A real edit resets previous fact fingerprints, so a later restatement can be
  assessed against the corrected profile rather than a stale pre-edit hash.
- Dashboard profile GET detail, POST and DELETE require `require_verified_auth` in
  addition to the existing readonly and group-password checks. Clients must
  log in and supply the returned bearer token. Unchanged saves, including an
  empty `{}` profile or clear marker, do not append SQLite audit rows or move
  the manual-edit baseline; genuine changes retain the existing audit history.
- Affirmative current-age replacements reconcile obsolete current-age text
  while retaining unrelated background and historical age-event details.
  Background detection excludes temporary states such as watching a match.
- Chat prompt, profile display and Agent profile reads share a supported-field
  projection with a 500-character string-field limit and a 4000-character JSON
  budget, including list values. Internal clear/edit markers are omitted.
  Stored profile data remains intact. Refresh-provider context retains its
  separately bounded message/profile budget.
- The explicit refresh matcher and handler live in `plugins/arteta_profile.py`;
  the shared refresh service remains independent of NoneBot. Concurrent legacy
  column migration rechecks the column after an SQLite operational error and
  only accepts a migration another worker actually completed.

## Rollout constraint

Before enabling this version, drain and stop every process running the old
unconditional profile writer, including outstanding background refresh jobs;
then start the new workers. Do not overlap old and new bot binaries during a
rolling deployment. The new token lease and conditional write coordinate new
workers and Dashboard edits, but cannot prevent an older binary from executing
an unconditional write after a new commit. This is a required operator rollout
constraint, not a claim of cross-version locking. No deployment is performed
by task 08.

Shared integration: task 06 must retain the three admin-only policy keys and
SQLite claim rows and the 50ms shared SQLite busy budget; task 08 has a merge
dependency on task 06's canonical store. The existing store's timeout is aligned
with that budget here without a second policy service or worker pool.
Task 07/auth integration must preserve verified-token profile
read/write/delete dependencies; task 02 should retain the thin profile command
adapter when consolidating management commands. Task 09 chat changes must
preserve detached eligibility and the bounded profile projection.

## Current review follow-up

- `effective_profile` defines one pure current/history read contract, shared by
  the async refresh/chat readers and Dashboard SQLite adapter. Clear markers
  win over history. Public Dashboard profile dictionaries omit all `_profile_`
  keys, and the raw `players.profile_json` is not duplicated in the public user
  object. Raw JSON and revision remain private for CAS, scheduling and audit.
- Every deliberate clear stores a fresh server-owned `_profile_revision`.
  Clearing an already-cleared profile invalidates an in-flight explicit refresh
  even in the same second. Manual edits also advance this revision; unchanged
  saves are true no-ops. Rejected claims roll back missing-player initialization.
- Interest detection rejects negated items before hashing. Current-age
  reconciliation changes only standalone current-age clauses; historical event
  ages followed by punctuation survive.
- Automatic refresh goes directly through the service's atomic eligibility and
  claim path. A lease collision with meaningful facts may retain one bounded
  recheck per database/user/group in this process. Further collisions coalesce
  at most 20 bounded fact rows into that task; at most 256 tasks may exist. The
  recheck waits at least the automatic cooldown and observed lease, reloads the
  database, enforces both claims/cooldowns again, and cannot enqueue a successor.
The active provider call renews both its per-user claim and the shared group
lease. Before committing a result, it verifies that both claim tokens remain
owned and the group lease is current. If renewal fails or the lease expires, the
result is discarded.
  Retained rows survive ordinary chatter pushing them beyond the latest-message
  window, but manual edits invalidate their revision/baseline and clears disable
  them. This is a bounded best-effort timer, not a durable retry queue; process
  restart or exceeding the cap leaves the normal daily/next-message path.
- Provider prompt/HTTP/JSON orchestration lives in the pure injected
  `profile_provider.py`; chat supplies configuration and identity through a
  thin adapter. No provider call is made during local verification.
- The existing frontend API parser surfaces FastAPI string `detail`, so a 409
  preserves the reload guidance already rendered by the profile editor.

### Legacy clear evidence and rollout files

Old `{}` plus nonempty history is inherently ambiguous: it may be an intentional
legacy clear or a history-only record. No automatic heuristic erases that history.
Before cutover, operators with retained successful Dashboard audit evidence can
run `python tools/migrate_profile_clears.py --db <database> --audit <audit-log>`
for a dry run, then add `--apply` after inspection. Run with the original runtime
timezone because old audit timestamps are local wall-clock values. The utility
accepts only each target's latest successful profile action being a delete,
rejects histories newer than or equal to the delete, adds a unique clear marker
only to still-empty current rows, and never removes history. Missing/ambiguous
evidence retains the supported history fallback; do not fabricate clear intent.
This task only tests temporary databases and does not migrate user runtime data.

`deploy/deploy_quick.py` is a historical three-file image hotfix script, not a
complete runtime deployment. It now fails closed before importing SSH libraries
or touching the network. Supported full rollout must include the changed chat,
`plugins/arteta_profile.py`, `plugins/arteta_agent/profile_refresh.py`,
`profile_provider.py`, `behavior_policy.py`, Agent profile/policy tools,
Dashboard config/security/groups/SQLite modules, and rebuilt frontend assets.
Use the normal complete source/release manifest; do not extend the old fixed
three-file list as an implicit dependency resolver. Drain old writers as stated
above. No deployment script is executed by this task.

### Authentication configuration

Default `DASHBOARD_HOST=127.0.0.1`, `DASHBOARD_PUBLIC=false` development keeps
verified login/token behavior using a process-local cryptographically random
signing key when no secret is configured. The known historical development key
is never a signing fallback. Tokens from a previous process or a different
worker are not valid with this local fallback; configure a shared secret before
using multiple workers or requiring tokens to survive a restart.
Configured nonloopback binding, or `DASHBOARD_PUBLIC=true`, reuses the existing
settings validation and requires a freshly generated shared signing secret.
Generate it locally with `python -c "import secrets; print(secrets.token_urlsafe(32))"`
and provision the result through `DASHBOARD_SECRET_KEY` without placing it in
source control, logs, or review comments. Do not choose a password or a patterned
string. The format and common-pattern checks are input validation only: they
cannot prove the entropy or provenance of an arbitrary configured value.
Starting uvicorn with a separate `--host` argument does
not rewrite Dashboard settings. A reverse proxy or externally bound server
must set `DASHBOARD_PUBLIC=true` (or the matching nonloopback DASHBOARD_HOST)
and a strong signing secret; leaving loopback settings while publishing through
a proxy violates this configuration contract. Client forwarding headers do not
grant trust or change this contract. Profile detail remains verified in readonly
mode; readonly denies edits/deletes and group passwords remain additional gates.

The historical external-bind finding relied on the former known development
signing fallback. A regression now verifies that even with loopback settings a
token signed using that historical key is rejected by the verified-auth gate.
The deployment exposure contract still requires explicit public settings and a
fresh shared random key; no command-line worker or bind discovery is implied.

## Verification

Run `python -m pytest tests/test_profile_refresh.py` for eligibility, policy,
preservation, permission, cooldown, failure-retry, and concurrency behavior.

Review-fix verification (2026-12-13):

- Focused profile, chat-command, registry, behavior-policy-store and complete
  Dashboard suites: 521 passed in 31.97s on the final review-fix implementation.
- Changed Python files parse with Python 3.8 AST grammar; annotations are also
  checked for unsupported builtin generic/union expressions (21 Python files
  across this PR, including the new provider and evidence migration utility).
- Dashboard `npm exec -- vite build`: passed after the shared error-parser change.
- Previous-head Dashboard `npx tsc --noEmit`: blocked by the unchanged
  `src/pages/DocsPage.tsx:56` (`string | Promise<string>` passed as `string`).
  No unrelated documentation-page change is included in this task.

Review-fix verification (2026-12-14):

- Shared group leases now renew for long-running provider requests; result
  commits require current ownership of both the user and group claims.
- Dashboard profile detail uses the same supported-field projection and 4 KiB
  bound as the chat and Agent readers.
- Readonly profile-delete verification supplies the group password so it
  reaches the readonly guard rather than relying on the separate password gate.

## Main integration (2026-12-15)

- Integrated main `466240b` without restoring the retired JSON policy writer.
  Profile interval, per-user cooldown and shared-group cooldown use the same
  validated SQLite policy store, administrator checks, TTL and write guards as
  the already-merged Task 06 implementation.
- Preserved main's command documentation and added only the explicit profile
  refresh command. Chat import fixtures and the extracted outer-turn TTL test
  now supply the shared-service interfaces and profile refresh callback.
- Current focused profile, chat-command, registry, policy-store, complete
  Dashboard and `test_policy_*` regression selection: **1046 passed** in 97.00s.
  One existing Pydantic class-config deprecation warning remains.
- No production startup, QQ side effects or deployment was performed. Exact-head
  substantive bot review remains a merge gate; skipped or old-head checks are
  not approval.

## Review-thread follow-up (2026-12-15)

- Rechecked the existing group-lease heartbeat and ownership rejection,
  supported-field Dashboard projection, and password-independent readonly
  deletion regressions against the integrated branch.
- Added a verified-auth regression rejecting a token signed with the historical
  development key, while still accepting a newly issued local token.
- Clarified random signing-key provisioning and the limits of source-side key
  heuristics. No runtime secrets were generated, printed, or changed.
- Current profile, Dashboard authentication, settings, and groups selection:
  **162 passed** in 19.59s. The follow-up changes only regression coverage and
  documentation; it does not change production authentication behavior.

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
- Dashboard profile POST and DELETE now require `require_verified_auth` in
  addition to the existing readonly and group-password checks. Clients must
  log in and supply the returned bearer token. Other Dashboard routes are not
  changed by this task. Unchanged saves do not append SQLite audit rows or move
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
SQLite claim rows; task 07/auth integration must preserve verified-token profile
write/delete dependencies; task 02 should retain the thin profile command
adapter when consolidating management commands. Task 09 chat changes must
preserve detached eligibility and the bounded profile projection.

## Verification

Run `python -m pytest tests/test_profile_refresh.py` for eligibility, policy,
preservation, permission, cooldown, failure-retry, and concurrency behavior.

Review-fix verification (2026-12-13):

- Focused profile, chat-command, registry, behavior-policy, Dashboard SQLite and
  group API suites: 361 passed in 18.56s in the latest follow-up.
- Changed Python files parse with Python 3.8 AST grammar; annotations are also
  checked for unsupported builtin generic/union expressions.
- Previous-head Dashboard `npm exec -- vite build`: passed; this follow-up
  changes no frontend files.
- Previous-head Dashboard `npx tsc --noEmit`: blocked by the unchanged
  `src/pages/DocsPage.tsx:56` (`string | Promise<string>` passed as `string`).
  No unrelated documentation-page change is included in this task.

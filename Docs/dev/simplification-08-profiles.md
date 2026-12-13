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

## Verification

Run `python -m pytest tests/test_profile_refresh.py` for eligibility, policy,
preservation, permission, cooldown, failure-retry, and concurrency behavior.

Review-fix verification (2026-12-13):

- Focused profile, chat-command, registry, behavior-policy, Dashboard SQLite and
  group API suites: 340 passed in this follow-up.
- Changed Python files parse with Python 3.8 AST grammar (13 files).
- Previous-head Dashboard `npm exec -- vite build`: passed; this follow-up
  changes no frontend files.
- Previous-head Dashboard `npx tsc --noEmit`: blocked by the unchanged
  `src/pages/DocsPage.tsx:56` (`string | Promise<string>` passed as `string`).
  No unrelated documentation-page change is included in this task.

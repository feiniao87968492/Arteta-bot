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

## Policy

Refresh interval and automatic attempt cooldown use the shared Behavior Policy
store: `reply.profile_refresh.interval_seconds` (default 86400, range 3600 to
2592000) and `reply.profile_refresh.cooldown_seconds` (default 600, range 60 to
86400). Explicit requests have a short local cooldown. No profile-specific
configuration file or runtime switch is introduced.

## Verification

Run `python -m pytest tests/test_profile_refresh.py` for eligibility, policy,
preservation, permission, cooldown, failure-retry, and concurrency behavior.

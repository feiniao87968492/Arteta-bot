# Task 08 Review Follow-up

This note tracks the initial 12 Sourcery findings and the follow-up review. The
follow-up repeated several concerns and added bounded legacy-profile prompt
context, profile-field preservation, per-user message-query indexing, and the
database table inventory.

| Finding | Resolution |
| --- | --- |
| Ordinary members could lower the group-wide refresh interval | Both refresh policy keys now require an admin in the Behavior Policy tool handler; added member/admin tests. |
| SQLite failures during refresh setup or cleanup could escape | Refresh setup and lease claiming now run inside the failure boundary; cleanup failures are logged and do not escape. |
| Saved profile aliases could be replaced by incomplete output | Nickname lists merge uniquely with existing aliases and remain bounded. |
| Detected facts could be marked handled when omitted or contradicted by the provider | A fact hash is persisted only when the same normalized fact value appears in the merged field; controllable-clock tests check deduplication and retry after cooldown. |
| Explicit refresh required an existing player row | Explicit refresh can create the legacy-compatible player row when message history exists. |
| Empty message history could spend a provider request and fail on `rows[0]` | Snapshot collection rejects empty histories before provider invocation. |
| Valid non-personality fields were hidden | Prompt and rendered profile visibility now accept any supported nonempty profile field. |
| Shared policy-store failures aborted refresh construction | Chat service construction logs the read failure and falls back to validated defaults. |
| Legacy chat test fake did not implement the new service contract | The test now mocks the refresh service boundary and verifies provider output limits; the chat test's policy stub includes the getter used by the new path. |
| Fact deduplication assertion was masked by cooldown | The test asserts the persisted fingerprint set and a separate test proves omitted facts remain eligible after cooldown. |
| Context bounds were not inspected by the test | An eligible refresh captures the provider snapshot and asserts count, per-message, and total-character bounds. |
| Chatter fixture had fewer than five rows | The fixture now uses five chatter-only message rows and verifies they remain ineligible. |
| Shorter model output discarded stored profile details | Existing nonempty string details are retained and new details are appended within a bounded merged field; existing aliases are kept before new unique aliases. |
| Large legacy profiles exceeded the prompt context budget | The service constructs a valid bounded JSON profile subset using the context remaining after message excerpts; raw stored JSON remains untouched for conditional writes. |
| Policy-store read errors prevented automatic eligibility | Each policy key read falls back to its validated default; service construction also logs and falls back if policy resolution fails. |
| Eligibility scans lacked a useful message index | Create `idx_messages_user_group_id` on `(user_id, group_id, id)` idempotently in database initialization and the service schema. |
| SQLite inventory omitted the new state table | Add `profile_refresh_state` purpose and columns to `Docs/dev/overview.md`. |
| Detached background task could still leak an unexpected exception | Schedule through `update_user_profile_safely()`, which logs and absorbs unexpected task failures. |

Verification for this follow-up: `tests/test_profile_refresh.py`, focused profile
tool/permission/policy tests, and `tests/test_arteta_chat_commands.py`.

## Current-head follow-up

- Admin refreshes load the target player's own nickname, level, and favorability;
  explicit nickname overrides remain available.
- A fact hash is accepted only when a generated scalar/list item exactly
  confirms the normalized fact. Replacing `real_name` or `favorite_team` updates
  the scalar rather than appending the old claim.
- Empty nickname output and preserved-only output do not count as a successful
  model update. Daily refresh still succeeds when it generates a genuinely new
  field.
- The refresh eligibility check and schema/index work run in a detached,
  exception-safe task, so database contention cannot delay the main answer.
  Explicit command lookup and service failures produce a concise failure reply.
- New player rows use the supplied display nickname. Failure logs include a
  bounded, sanitized category/detail without logging provider response bodies.
- The message-index regression now invokes the production eligibility path
  before checking the index, rather than creating it in the test.

Added focused regression coverage for target identity, contradictory fact
confirmation, no-op updates, scalar replacement, missing-player display names,
and production-created indexes.

## Follow-up on head 48d21cc

- Dashboard read/edit share the effective history-backed baseline. Intentional
  clearing uses an internal marker without deleting audit history; lifecycle
  tests cover read, edit, clear, read and a later explicit edit.
- Legacy list fields survive string output; bounded affirmative interest
  wrappers are recognized in generated and saved data. Negations and truncated
  final fields do not earn fingerprints.
- Explicit service errors are distinct from ineligibility in both command and
  Agent paths. Provider/validation/database regressions assert unchanged data
  and no successful history.
- A SQLite group claim adds a protected shared cooldown and running lease to
  the existing user claim. Independent worker/thread event loops demonstrate
  concurrent-user rejection, group isolation and successful post-cooldown calls.
- The older inventory finding quoted the main-branch AGENTS snapshot. This
  branch already listed `profile_refresh_state`; inventories now also include
  the new shared `profile_refresh_group_state` table.

## Follow-up on head 5520f7a

- Private shared claims include the user identity. A concurrent private-chat
  regression proves one user can refresh while another holds a lease, while a
  duplicate request by the first user is rejected.
- Clear intent survives parsing for eligibility and stays off for both daily
  and new-fact paths until an explicit request/edit. Agent reads expose an empty
  object, and the effective historical baseline is preserved in refresh merges.
- Dashboard manual corrections advance a server-owned edit timestamp and message
  rowid boundary. Automatic snapshots exclude prior statements; later facts can
  still refresh. Existing generation-versus-edit/clear CAS regressions remain.
- Profile writes and deletes use verified bearer authentication, retaining
  readonly/group-password checks. Missing, invalid and wrong-scheme tokens are
  rejected; an actual login token succeeds. Repeated no-op saves do not append
  SQLite history. No historical audit rows are removed.
- Duplicate-column migration races are accepted only after observing the
  completed column; unrelated SQLite operational failures remain failures.
- Current ages reconcile obsolete ages, temporary states are not meaningful
  background, and supported fields are bounded in prompt/display/Agent reads
  without truncating stored data. Prior affirmative-wrapper/negation tests stay.
- The refresh command moves to a dedicated thin profile plugin. Old binaries
  with unconditional writes must be drained before rollout; this requirement is
  documented explicitly instead of claiming new code can constrain old code.

## Follow-up on head bc7adc5

- Dashboard signs with a random process-local key when local development has no
  explicit key. Configured keys must meet the same strength rules regardless
  of the bind setting. The favor endpoint also requires a verified token
  because it returns profile details, and the group access password can only
  be changed after verified login.
- A pending profile response is applied only to the selection that made the
  request. Historical aliases use the latest profile update from the same
  group when the stored profile is empty. Explicit clears suppress that
  fallback.
- A refresh deferred by a group lease waits through the group cooldown before
  its single recheck, retaining the bounded fact sample.

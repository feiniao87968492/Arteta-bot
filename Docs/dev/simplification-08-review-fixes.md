# Task 08 Review Follow-up

This note tracks the 12 Sourcery findings reported against the initial PR head.

| Finding | Resolution |
| --- | --- |
| Ordinary members could lower the group-wide refresh interval | Both refresh policy keys now require an admin in the Behavior Policy tool handler; added member/admin tests. |
| SQLite failures during refresh setup or cleanup could escape | Refresh setup and lease claiming now run inside the failure boundary; cleanup failures are logged and do not escape. |
| Saved profile aliases could be replaced by incomplete output | Nickname lists merge uniquely with existing aliases and remain bounded. |
| Detected facts could be marked handled when omitted by the provider | Only detected facts for fields actually returned as usable are persisted; a controllable-clock test checks retry after cooldown. |
| Explicit refresh required an existing player row | Explicit refresh can create the legacy-compatible player row when message history exists. |
| Empty message history could spend a provider request and fail on `rows[0]` | Snapshot collection rejects empty histories before provider invocation. |
| Valid non-personality fields were hidden | Prompt and rendered profile visibility now accept any supported nonempty profile field. |
| Shared policy-store failures aborted refresh construction | Chat service construction logs the read failure and falls back to validated defaults. |
| Legacy chat test fake did not implement the new service contract | The test now mocks the refresh service boundary and verifies provider output limits; the chat test's policy stub includes the getter used by the new path. |
| Fact deduplication assertion was masked by cooldown | The test asserts the persisted fingerprint set and a separate test proves omitted facts remain eligible after cooldown. |
| Context bounds were not inspected by the test | An eligible refresh captures the provider snapshot and asserts count, per-message, and total-character bounds. |
| Chatter fixture had fewer than five rows | The fixture now uses five chatter-only message rows and verifies they remain ineligible. |

Verification for this follow-up: `tests/test_profile_refresh.py`, focused profile
tool/permission/policy tests, and `tests/test_arteta_chat_commands.py`.

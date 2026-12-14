# Task 06 — unified behavior policy

## Agent tools and compatibility

`behavior_policy` owns the SQLite store. The Agent advertises
`show_behavior_policy` and `update_behavior_policy`. Explicit render and phrase
style requests route to the canonical update tool. `ui_preferences` and
`tool_policy` adapt legacy calls to this store. The unregistered
`update_ui_preference` adapter calls the canonical handler once and formats its
acknowledgement from the committed result. A retired UI-tool block also blocks
the canonical update until expiry. Retired science-tool aliases retain their
existing enforcement. Memory continues to store user facts independently of
render policy.

The public style validator accepts the four existing render targets, named and
hex colors, boolean bold, normal/large font sizes, and finite scales greater
than zero and at most ten. A color such as `006400` becomes `#006400`. Phrase
patches accept supported style fields. Mode and audit metadata use separate
arguments. Unquoted deliberate requests such as `能不能把飞鸟这个名字改成深绿`
select the phrase `飞鸟`. Nickname requests and descriptive questions remain
outside this route. Request-derived audit reasons are bounded to the metadata
limit.

`parse_policy_value(value, value_json, key="")` accepts plain integer text for
the profile intervals below. JSON values for these keys must be integers.

| Key | Range |
| --- | --- |
| `reply.profile_refresh.interval_seconds` | 3,600–2,592,000 seconds |
| `reply.profile_refresh.cooldown_seconds` | 60–86,400 seconds |

Known activation, report subscription and draft, and entertainment keys accept
booleans. Operational keys are case-sensitive. Consumers can use
`validate_policy_value` to share the same rules.

## Permissions and request lifetime

Operational writes and hard-mode changes require a trusted global
administrator, a NoneBot superuser, or a group administrator/owner. For
event-backed authority, the event actor, any supplied sender identity, and
the event group must match the tool context. Public-information-only and
Dashboard simulation contexts deny policy writes before reaching storage.
Group-role authority here applies to policy administration. General tool
permissions and confirmation checks continue to apply independently.

The executor and direct handlers enforce permissions. Storage checks hard-row
protection inside the write transaction. Compatibility style patches preserve
the stored mode and recheck canonical and retired UI blocks in that transaction,
including the `global` scope for an empty group. Authorized administrators can
recover access to the two policy tools even when those tools are blocked for
members. An ordinary member may set a finite tool block of 1–100 turns.
Creating a permanent block or removing, shortening, or overriding a protected
block requires administrator authority. Repeating a finite block with omitted
TTL through the canonical tool preserves its remaining lifetime. The
compatibility setter requires a positive TTL unless a trusted caller explicitly
authorizes permanence. Tool policy names use lowercase
identifiers.

Request preparation snapshots active policy revisions, model preferences and
render styles. Completion consumes only those revisions. A replacement or
renewal made during the request keeps its turn budget. Requests already in
flight can still use a snapshot of a policy that has since expired. The
last-turn reply retains its captured render styles, and QQ no-reply retries
share the outer turn's completion state. Omitted mode and TTL preserve existing
values, explicit TTL zero is permanent, and `renew=true` requires a positive
explicit TTL. Repeating a value or changing phrase audit metadata alone
preserves the existing revision and countdown.

`render.reply_body.target_names` is the canonical name selection. Combined
`name_highlight` patches merge in one transaction, and color-only patches keep
the selected names. Explicit clear, deletion and expiry cannot revive old
embedded names. Target names accept text or a list of up to 20 text entries,
with at most 64 characters per name and no control characters. Phrase text
and target names are available to rendering and the human audit view. Model
policy context and policy tool observations expose typed preferences and omit
renderer-only text and free-form audit reasons and sources.

Both Agent and legacy dispatch read current tool blocks immediately before
invoking a backend. A failed policy snapshot stops the request before model or
tool execution. Dashboard skips favorability and memory writes when it reports
this outage. Completion failure preserves the generated answer and captured
styles, with `policy_turn_consumption` reporting `not_consumed_busy`,
`not_consumed_unavailable` or `not_confirmed_timeout` as applicable.

Async store operations use a dedicated four-worker pool and a one-second
await deadline. Busy errors can retry after 20 and 40 ms. A worker keeps its
slot until the underlying operation completes. A cancelled write checks for
cancellation before commit, with an unknown result possible if commit has
already started. Timed-out writes are never automatically replayed. Identical
canonical writes in the same logical request share a request-local result.
Direct executor calls using the same context and request ID also remember
timed-out or cancelled writes so an automatic retry cannot repeat them.

## Storage and cutover

The database path comes from `ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH`, then
`ARTETA_AGENT_BEHAVIOR_POLICY_PATH` with its suffix changed to `.db`, then
`agent_behavior_policy.db` beside an explicitly configured legacy UI/tool
file, then `config/agent_behavior_policy.db`. Explicit relative database and
source paths resolve against the application root. If an old deployment used
a different launch directory for a relative override, configure the absolute
path to the existing file at cutover.

SQLite uses WAL and a 50 ms busy timeout. Ordinary initialized reads use
autocommit. Operations that mutate storage use `BEGIN IMMEDIATE`, with
schema and migration state rechecked inside the transaction. Generic and
phrase rows are keyed by group and retain separate mode and revision
metadata. The legacy SQLite schema upgrade moves embedded highlight names to
the canonical row with their original mode, metadata and remaining turns.
Legacy SQLite inserts that omit a revision receive a fresh one,
and supported generic phrase rows are moved to the phrase table on upgrade.
Malformed rows stay available for operator repair and are excluded from
active reads. Style repair keeps supported valid fields and preserves hard
mode independently of the serialized style.

Legacy behavior, UI and tool JSON are read-only sources. Where no override is
configured, the application-root `config/` source takes precedence over the
former launch-directory default. Sources discovered later can still import.
Existing SQLite values win conflicts. Nested UI and tool records take
precedence only after validation. Invalid records stay in the source and
backup and count toward `rejected_count`. Phrase lists are imported through
their dedicated path.

A legacy SQLite phrase row that collides with a current row keeps both rows' compatible style fields. An active hard row supplies the conflicting fields and lifetime when the other row is soft. When both active rows have the same mode, the current phrase row supplies those fields and lifetime.

Migration commits imported rows and a marker together for each source kind
and resolved path. Older path-only markers still prevent resurrection from
previously imported sources. The importer records observed source state,
verifies its content hash, and publishes an exact backup through a
same-directory atomic hard link before committing. It reuses a matching
`.bak` and preserves a mismatched one while publishing `.bak.<sha256>`.
The filesystem needs to support hard links. Backups are flushed before
publication. Unix also flushes the directory, while Windows directory-entry
durability after power loss depends on the filesystem.

Stop old JSON writers and operator edits before cutover. A malformed,
unreadable or missing previously observed source stops policy reads until
reconciled. A read can recover a disappeared source from its verified pending
backup. Preserve a conflicting file separately and restore the original
source or matching backup before retrying. An orphan backup requires
reconciliation. Legacy snapshots omit writes made after the SQLite cutover,
so restoring them requires an operator decision.

## Verification

Run the policy suites and relevant store and routing tests from the project
root. The verifier isolates policy storage and the legacy source paths.

```text
python -m pytest tests/test_policy_sourcery_six.py tests/test_policy_compatibility_review.py tests/test_policy_final_review.py tests/test_arteta_agent_routing.py -q
python tools/verify_features.py --suite agent_registry --suite agent_permissions --suite agent_loop --case phase3_safe_write_tools --case forces_ui_preference_tool --case forces_reply_body_ui_preference_tool
```

The final implementation review recorded 1,022 passing policy and adjacent
tests before the last legacy-dispatch regression was added. The final focused
rerun, including that regression, passed 106 tests. Earlier PR #8 reviews
retain the command and result history. The host parser also checked Python
3.8 grammar for 50 PR Python files.

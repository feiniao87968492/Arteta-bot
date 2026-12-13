# Task 06 — unified behavior policy

## Scope and convergence

The divergence check covered render targets, phrase/name styling, temporary tool
blocks, memory writes, runtime TTL consumption, source migration, operational
preferences, and executor permission checks. The resulting design has one SQLite
store behind `behavior_policy`; `ui_preferences` and `tool_policy` are adapters.
No adapter writes JSON or mirrors a write into a second policy system.

The advertised Agent tools are `show_behavior_policy` and
`update_behavior_policy`. Explicit UI and phrase-style requests route to the
latter with `render.*` keys. `update_ui_preference` remains an unregistered
compatibility function that calls the canonical tool once. Its old temporary
disable key also disables the canonical tool until expiry, preserving existing
operator restrictions. Retired science disable aliases keep their existing
behavior. Memory continues to store user facts; remembering a fact no longer
performs a hidden render-policy write.

## Storage and preservation

`policy/store.py` and `policy/styles.py` have no NoneBot initialization or matcher
registration. The database path is resolved in this order:

1. Existing `ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH`.
2. Existing `ARTETA_AGENT_BEHAVIOR_POLICY_PATH`, changing its suffix to `.db`.
3. `agent_behavior_policy.db` beside an explicitly configured legacy UI/tool file.
4. `config/agent_behavior_policy.db`.

These reuse existing environment variables; there is no new independent switch.
SQLite uses WAL, a 30-second busy timeout, bounded first-WAL lock retries, and `BEGIN IMMEDIATE` for schema,
migration, merge, and TTL mutations. Render/phrase patches read and merge within
the same transaction. The schema retains `behavior_policies` and
`behavior_phrase_styles`, adds nullable phrase `remaining_turns`, and records
individual source paths in `behavior_policy_migrations`.

Behavior, UI, and tool JSON paths are independent read-only migration sources.
Supported records include generic `groups.*.policies`, direct or `targets` UI
maps, direct or `tools` temporary-block maps, and `phrase_styles`. Sources that
appear later are imported even when the database already has policies. Existing
SQLite records win conflicts. Each completed source is marked in the same
transaction as its import; later deletion/expiry cannot resurrect its records.

For databases created by the previous opt-in SQLite implementation, the old
selected JSON source's `.bak` is treated as evidence of an already completed
import when the new migration table is first created. Only that source is marked;
other newly discovered sources still migrate. This prevents previously expired
or deleted old SQLite policies from returning after upgrade.

Sources remain untouched, and a non-overwriting `.bak` copy is created before
committing migration. Malformed/unreadable documents remain unmarked and retry
later. Invalid individual records remain in the source/backup, are counted in the
source marker, and never become active policies. Backup failure rolls back both
imports and the marker. Existing invalid SQLite policy rows are preserved on disk
and excluded from active reads. An existing backup is never replaced.

Finite TTLs expire atomically; permanent policies use SQL NULL. Runtime consumes
temporary generic policies and phrase styles once at the existing completed
request boundary. Group IDs remain part of every policy/phrase primary key and
read/write query.

## Validation and permissions

Shared style validation preserves the four render targets, named/hex colors,
boolean bold, normal/large font sizes, and finite scales in `(0, 10]`. Group
styles, phrase styles, and name highlighting share this validation. Public phrase
updates cannot inject policy metadata or arbitrary style fields. Digit-only
colors such as `006400` retain leading zeros and normalize to `#006400`.

The task08-compatible `parse_policy_value(value, value_json, key="")` parses plain
integer text only for the profile interval keys:

| Key | Accepted value |
| --- | --- |
| `reply.profile_refresh.interval_seconds` | Integer 3600–2592000 |
| `reply.profile_refresh.cooldown_seconds` | Integer 60–86400 |

Booleans, floats, strings in JSON, and out-of-range values are rejected.
`validate_policy_value` remains a public validation entry point for independent
capability branches.

The shared contract's autonomous activation, report subscription/draft, and
entertainment keys accept booleans only and are case-sensitive. Unknown keys in
those operational namespaces are rejected. Operational updates and hard mode
require a trusted global administrator, a NoneBot superuser, or a group
administrator/owner whose event user, sender user, and group match the tool
context. NoneBot configuration is consulted only during a permission check.
Both the executor and direct tool handler enforce this boundary.

Ordinary soft updates cannot overwrite an existing hard generic or phrase
policy. Tool policies can only disable preferences; setting a soft policy never
grants an `admin_action`, confirmation, cross-group, or developer permission.
Group-role and superuser recognition here applies only to policy administration;
general tool permissions retain their existing requirements.

## Verification

Focused tests cover migration into populated/old SQLite stores, sources appearing
later, invalid records, exact backups, backup-failure rollback, no resurrection,
concurrent first reads and patch writes, group isolation, forced canonical UI and
phrase routing, memory fact preservation, TTL runtime consumption, retired-tool
blocks, hard-policy overwrite refusal, spoofed roles, superusers, protected
boolean values, interval bounds, and leading-zero colors.

The focused pytest selection passed **466 tests** across consolidation, existing
policy-store, routing, registry, runtime, science, planning, long-form policy,
and runtime-progress tests. The first expanded run exposed a real first-WAL
initialization race; the final run includes its bounded-retry fix and failure
tests. The registry verifier and both stable UI routing verifier cases passed.
Python 3.8 AST and annotation checks passed for all **20 changed Python files**,
and `git -c core.whitespace=cr-at-eol diff --check` passed.

Exact commands and results are recorded in the PR and primary coordinator
`result-06.json`. `tools/verify_features.py` isolates both the database and all
legacy source paths; its stable UI case names now assert canonical policy
routing. Python 3.8 AST/annotation compatibility is checked over every changed
Python file.

## Integration notes

Tasks 08/09/10 share `behavior_policy.py` and the policy tool. Merge resolution
must retain their scheduling/activation/report consumers and this central
validation, key-aware parsing, migration markers, and identity-bound permission
checks. This change supplies preference storage and validation; it does not
implement those consumers or claim their future functionality is complete.

No runtime data, production services, renderer, or web backend are changed or
used for verification. No real QQ sends or ECS deployment are performed. Bot
startup against NapCat is outside this isolated verification. JSON rollback
requires an explicit operator decision: preserved legacy snapshots do not
contain policy updates made after SQLite becomes authoritative.

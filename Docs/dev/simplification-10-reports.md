# Task 10 — per-group report subscriptions

## Divergence check and convergence

The audit covered daily message collection, scheduled daily/weekly jobs, manual
aliases, Agent draft tools, policy writes, multi-bot memberships, power changes
during generation/delivery, renderer fallbacks, daily calendar windows, shared
knowledge writes, and failure preservation. Previously enabled schedules sent to
all discovered groups; daily could generate/send once per bot, and weekly
overwrote each bot's membership list before a bot-by-group send loop. The weekly
knowledge save result was ignored, and its direct overwrite could damage the
previous knowledge file on failure.

`plugins.arteta_reports` now supplies pure shared settings, SQLite draft storage,
calendar windows, member routing, authorization and guarded delivery. Importing
it neither registers matchers nor calls `get_driver`. Existing daily collection
and generation, weekly sources and model routing remain in their owning modules.
The old weekly `publish_to_groups` function is a compatibility adapter to guarded
delivery; the unused `_generate_and_save` chain is removed. There is no second
configuration file or replacement policy database.

## Policy and permissions

The canonical behavior policy API owns exactly these boolean keys:

- `reports.daily.subscribed`, default false.
- `reports.weekly.subscribed`, default false.
- `reports.daily.draft_only` and `reports.weekly.draft_only` fail closed to true until an explicit false value is stored; this prevents an incomplete or malformed policy from publishing a subscribed report.

Only literal boolean true subscribes a group. Malformed stored draft-only values
fail closed for publication. Unknown report keys and nonboolean writes are
rejected. Settings are read for the exact current group without global fallback.
Both the generic policy tool's direct handler and executor permission layer
enforce administrator identity and normalize hard-mode checks consistently.
Report writes and manual publication bind the actor and sender to the current
group event before checking server-admin, configured superuser, or group role. Report
writes require an actual group scope; ordinary users can show settings and
generate Agent text drafts but cannot opt in a group or manually publish.

`/报告设置` (alias `/报表设置`) shows both report kinds. Updates accept, for
example, `/报告设置 日报 订阅 true` or `/报告设置 周报 仅草稿 true`.
These settings are independent of the global `daily_summary_enabled` and
`weekly_news_enabled` scheduler kill switches, which remain effective.

## Draft and publish behavior

`report_drafts` is an additive SQLite table in `ARTETA_DB_PATH` (existing default
`arsenal_data.db`), keyed by group and daily/weekly kind. It retains the latest
successful full text and its generation start time across restarts. Older
overlapping runs cannot replace newer drafts. Failed generation leaves the
previous draft intact. No old messages, profiles, policy values or knowledge
files are migrated or deleted by this change. Existing seven-day message
retention remains, with local calendar boundaries instead of fixed 86400-second
days. Collection is independent of report subscription and power.

Subscribed scheduled groups generate drafts. A draft-only group receives no
report delivery. Weekly sources/model run once for the eligible group set, and
all eligible draft updates commit together. Daily selection, message queries,
formatting, and retention use the captured local date even after midnight.
Manual publication uses the stored draft date. Failed membership lookups are
logged, and other bots' memberships remain eligible. No second bot retries a
partially delivered report.

Manual aliases stay `/今日总结`, `/日报`, `/daily` and `/周报`, `/weekly`,
`/weeklynews`. Without arguments they generate and publish only to the requesting
group. `草稿` generates/saves without publishing report content; the command
returns a short saved-status acknowledgement. `发布` sends the current group's
previous draft without regenerating it. Explicit manual publication is an
administrator action independent of subscription/draft-only schedule preferences;
it neither subscribes a group nor changes its setting. The compatibility publish
adapter requires an authorized context for this manual exception and rejects any
target list other than that single current group. Calls without a context always
use scheduled subscription gates, including calls with an explicit target list.

Agent summary tools save the current group's draft and return its text only;
they do not send or change the shared knowledge file. Weekly article requests
accept the configured BBC, Sky Sports, and Guardian HTTPS hosts, with the same
restriction on redirect destinations. Power is checked before provider work
and after generation, before storing or returning generated content.
Every image/continuation chunk rechecks power and scheduled subscription or
current manual authorization. Async publication moves policy reads off the
event loop. Once a QQ request starts, revocation stops subsequent chunks.

Delivery uses task11's continuation-aware `send_cream_reply` contract, with an
additional check in the sender itself. Until that shared module is present, the
baseline-safe adapter emits the full answer as escaped text segments of at most
200 Unicode characters (at most 1200 UTF-8 bytes after OneBot escaping). It does
not truncate the answer, create unbounded images, or retry a failed image/text
send as a second whole report. Once task11 is merged its Cream primary/PIL
fallback and full continuation are used automatically. This task does not edit
the renderer or copy its implementation.

Weekly publication checks authorization immediately before its first transport
request and saves shared knowledge at that boundary. A run older than the
current knowledge file is refused. The timestamp check and atomic replacement
run under the existing SQLite database's write lock. A failed knowledge save
preserves the prior file and group draft. A send failure can follow a successful
knowledge save and is reported without claiming successful delivery. An
interrupted multi-chunk send can leave a partial report; no automatic replay is
performed.

## Verification and integration

Focused executable tests cover default-off independent persistence, current-group
isolation, administrator/role/superuser permissions, direct-policy and executor
bypasses, scheduled/manual power guards, draft-only no-send, current-group manual
publication without subscription, membership union/deduplication, source/provider
failure, strict knowledge replacement failure, full escaped fallback recovery,
and revocation between image and continuation. Calendar tests include 23-hour
and 25-hour DST days through an injected local calendar. Relevant historical
weekly properties retain their witness names and now exercise the guarded
compatibility adapter and manual current-group behavior.

Exact final commands and results are recorded in the PR and primary coordinator
`result-10.json`. Validation is local with isolated SQLite/policy paths and fake
bots/providers; no live QQ send, NapCat startup, deployment or user runtime-data
mutation is performed. Python 3.8 AST/annotation checks apply to all changed
Python files; an actual Python 3.8 runtime is not assumed available.

Final focused pytest selection passed **242 tests** (report subscriptions,
Agent registry and help). The five selected historical weekly/recorder property
tests passed separately. The registry verifier's `phase3_safe_write_tools` and
`phase3_read_tools` cases both passed. All **10 changed Python files** passed
Python 3.8 AST/annotation checks; CRLF-aware diff whitespace checks passed. Report
tests also import the real plugins under initialized NoneBot in a subprocess and
verify command handlers and both scheduled jobs are registered, without starting
the bot or making any network call.

Merge coupling: task06 owns the authoritative SQLite policy-store migration,
the JSON backend's concurrent-update finding, and the bounded policy worker
pool. It already includes the four operational report keys and `policy_requires_admin` /
`policy_admin_allowed` contracts. Preserve its broader validations and store;
this task only adds the baseline's minimal report key/boolean guards and uses
the public API. Task09 owns broader power/mute enforcement; keep the per-send
power/subscription predicate and shared transport argument compatibility.
Task11 owns Cream rendering/continuation delivery; preserve its full-text recovery
and public helper interface. Task07 also refactors Agent summary runtime imports;
retain its pure runtime preparation alongside current-group draft persistence.
User/help edits affect only report behavior; task14
owns the integrated documentation audit. Baseline unrelated memory-render and
historical-witness failures are not changed.
# PR11 closeout review

Manual publication refreshes the actor's current group role before each chunk;
trusted server admins and configured superusers retain their explicit override.
Role lookup errors, mismatched identities and revoked roles fail closed. The
post-render/pre-publication callback runs off the event loop, followed by a new
power/subscription/authorization check before the QQ API call. A callback may
already have updated shared knowledge when permission is revoked; it does not
replay or send the report in that case.

News listing and article requests both use the bounded public-HTTPS fetcher and
the configured source allowlist at every redirect. Report timestamps are stored
as UTC instants, while calendar windows and display dates remain local. Legacy
naive timestamps are interpreted in the server's local timezone; their missing
historical DST offset cannot be reconstructed. String knowledge-helper callers
remain supported. The shared knowledge lock tolerates 0.2 seconds of contention
off the event loop, then fails without sending or replacing old knowledge.

Scheduled draft writes recheck power and subscription after acquiring the draft
transaction, immediately before each group write. Policy and draft stores are
separate: this is not an atomic unsubscribe-and-draft transaction. A concurrent
unsubscribe can still race the final write, but publication independently
rechecks policy and never treats a retained draft as subscription consent.
Main `466240b` is integrated, including PR8's authoritative SQLite policy store
and concurrency fix. This branch does not introduce another policy store.

## Live unresolved-thread audit (2026-12-15)

All thirteen unresolved threads, including outdated threads, are covered below.
These are author classifications, not bot approval or automatic resolution.

| Thread | Classification | Final evidence |
| --- | --- | --- |
| PRRT_kwDOSXiLvM7Da8xM | Fixed | `test_scheduled_delivery_reads_subscription_off_the_event_loop` observes all scheduled policy reads on worker threads. |
| PRRT_kwDOSXiLvM7Da8xR | Fixed | SQLite-only main integration; concurrent report-settings test writes eight independent keys with the explicit DB setting absent, retaining every update. |
| PRRT_kwDOSXiLvM7Da8zs | Fixed | `test_old_run_cannot_replace_a_newer_draft_or_shared_knowledge` preserves both newer stores when an older run finishes last. |
| PRRT_kwDOSXiLvM7Da80A | Fixed | Historical manual-report fixture supplies the real actor/group context and checks it in the publishing stub. |
| PRRT_kwDOSXiLvM7DyMbT | Fixed | Three listing redirect tests reject off-allowlist destinations before making the redirected request. |
| PRRT_kwDOSXiLvM7DyMbW | Fixed | Per-chunk live `no_cache` role/identity lookup fails closed on revocation, wrong group or lookup failure; explicit trusted server-admin/superuser overrides remain. |
| PRRT_kwDOSXiLvM7DyMbd | Fixed | Preparation runs offloop; power/subscription/draft-only changes during it prevent publication in all three tests. |
| PRRT_kwDOSXiLvM7DyMbl | Fixed narrowing; deferred low-risk draft-only race | Subscription is checked after draft-lock acquisition immediately before each write. Separate policy/draft DBs still permit a final-write race; a retained draft is never publication consent and send rechecks independently. |
| PRRT_kwDOSXiLvM7DyMbw | Fixed | Legacy-string/short-contention test exercises bounded knowledge-lock waiting; prolonged contention fails without overwrite/send. |
| PRRT_kwDOSXiLvM7DyMb3 | Fixed | UTC-instant draft and knowledge ordering is tested across clock rollback; display/calendar remain local. |
| PRRT_kwDOSXiLvM7DyMcD | Fixed | Knowledge helper still accepts a legacy string; covered with actual file persistence. |
| PRRT_kwDOSXiLvM7DyMcM | Fixed | Historical weekly assertions require exactly one nonfallback delivery per target. |
| PRRT_kwDOSXiLvM7DyMcR | Fixed | Manual publication test reconstructs the delivered body and excludes the other group's secret. |

No newly identified cross-group disclosure or authorization bypass remains in
these paths. This does not make QQ role lookup plus remote send transactional:
revocation after the final check cannot recall an already-started QQ operation.
Sourcery remains quota-skipped, not substantive exact-head approval.

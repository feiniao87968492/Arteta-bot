# Task 11: Cream rendering with one safe fallback

## Review repair on 08d29af

All UUID-based PNG writers now use exclusive creation, including Markdown/
tactical artifacts and successful/fallback link screenshots. A forced collision
fails without changing the first file, matching the generated-image contract.

Continuations retain the shared64-file/8MiB cap and additionally allow at most16
files/2MiB per user across groups and request contexts. New continuation names
carry a short SHA256-derived user key (not the raw QQ ID), so counting survives
new request contexts/process restarts and includes both normal and link folders.
Link fallback names use the same key, preserving the PNG-to-text association.
Legacy untagged continuations remain readable/consumable and count globally;
their owner cannot be reconstructed safely, so they are not retroactively
attributed or deleted except by the existing expiry/consumption path. No new
policy database or separate configuration surface is introduced. Tests exercise
both user count and byte caps, a different user's continued allocation, original
file preservation and reclaimed capacity after consumption.

If cancellation arrives while the sender has already completed successfully,
the bounded send helper returns that known result with the pending cancellation.
The actual image/text acceptance accounting and bounded callback run before
cancellation propagates; no following part is sent. Explicit false/protocol
rejection remains unaccepted, and an incomplete sender still has unknown outcome
and is cancelled without fabricated receipts. Actual chat orchestration tests
cancel the waiting parent from the sender immediately before successful return,
then assert exactly one history/memory flush; rejected controls write neither.
No transport replay or network-spanning database transaction is added.

The help and legacy refresh command adapters pass private:user_id to the existing
delivery lock, retaining group IDs and existing mute/power guards. Both actual
handlers are tested with blocked sends from two private users to show independent
progress. Task04 replaces the legacy refresh command on merge; its canonical
group/admin sync path must be retained rather than resurrecting the old command.
Scheduled daily/weekly revocation tests now record attempts before checking
permission and require exactly the accepted image attempt, exposing an unchecked
continuation even when the fake adapter would reject it.

Validation: full prior592 selection plus11 new cases **603 passed in131.91s**;
focused current/followup/delivery/help **112 passed in5.60s**; all37 complete-PR
Python files passed the Python3.8 grammar/annotation/API audit on host Python3.10
(not native3.8 execution). Offline verifier **2 passed**, report
`artifacts/verify/20261213-232819/report.json`. All test runs this round passed
first time; no source changes followed the full pass. No browser, live requests,
QQ operations, production data, deployment or merge was used.

## Review repair on ca0c48a

Generated images now use UUID names and exclusive creation. Two requests sharing
one clock tick retain distinct bytes and request registrations; an actual name
collision fails without replacing the first image. The screenshot producer on
the reviewed head already writes `.png`; an added actual producer/executor test
confirms the saved successful screenshot resolves for delivery with that suffix.
No duplicate suffix fix was needed.

The string-result compatibility path for analyze_links now receives ToolContext
at the successful executor result boundary. It exposes only producer-recorded
snapshot markers with matching group/user/request and a resolvable registered
image; a registered continuation is checked independently. The structured
ToolResult path remains unchanged. Arbitrary markers in page text still confer
no artifact authority, and the old protocol expectation accepting a context-free
fake marker is intentionally corrected. Both actual string and structured
executors are tested with a foreign PNG marker in page title/body; only the
newly captured current-request PNG is returned and resolvable. Task07 must retain
its simulation capabilities and this scoped compatibility argument on merge.

The async tactical compatibility adapter gives its offloop worker an isolated
registration context. Only successful await completion publishes those records
to the caller. Cancellation/timeout keeps the worker future shielded and retires
its owned image and managed continuation when the underlying thread finishes;
there is no thread termination or claim that cancellation stopped rendering.
Actual executor timeout and cancellation tests block the worker, return the
caller outcome, then release it and verify files and continuation quota are gone
without registering them in the abandoned request. Filesystem deletion failure
is logged by exception type; this is best-effort cleanup after completion, not a
durable garbage-collection service.

Definite image rejection and exhausted typed rate limiting remain in
ReplyDeliveryResult.error while permitted original-text recovery runs. Successful
recovery does not reclassify the rejected image as accepted; tests check error
identity, exact accepted text and bounded retry counts. The weekly fixture now
asserts the actual decorated title/date/report argument and returns that body;
the final text reconstruction must equal it. Remote-proxy validation fixture now
patches the actual async validation API, preserving the rejection/no-proxy call
assertion.

Validation for this round: complete prior548 selection plus current cases,
protocol and adjacent web suites **592 passed in126.96s**; focused current/
protocol/delivery **89 passed in3.36s**; Python3.8 grammar/annotation/API static
audit **37 complete-PR Python files passed** on host Python3.10, not native3.8
runtime evidence. Offline render verifier **2 passed**, report
`artifacts/verify/20261213-231101/report.json`. Initial collection failed because
the context argument was patched into the wrong function signature; corrected
before execution. Next focused run **87 passed/2 failed** exposed the two fixture
contract mismatches described above; both are fixed and included in592. No live
browser/network/QQ/deployment or production data operations were used.

## Design review and scope

- Neighboring features: normal chat, `/算法` replies, existing tactical-board compatibility callers, Agent render tool, help/daily/weekly images, and player ranking charts all reach the render module. Keep each public function callable while converging duplicate reply layouts.
- Failure boundary: HTML rendering remains primary for every standard chat response. On any primary rendering exception, render via Pillow on the existing executor; the fallback must not call Playwright or Matplotlib. Send the one bounded image independently; if it omits content, follow with the complete original text in bounded messages.
- Format behavior: retain reply bubble transparency, Cream colors/stickers, Markdown text, formula/code/table text in fallback, supported red/blue/custom colors, bold, large and scaled spans. Complex TeX highlighting/Markdown tables are best effort in PIL, not a duplicate Markdown/browser engine.
- Active neighboring capability: `favorability_bar_chart()` has live ranking call sites; preserve its appearance and lazy-load Matplotlib only on chart rendering.
- Retired chain: `arteta_cmath.generate_math_board()` has no active consumer; keep a pure, lazy compatibility adapter while removing its NoneBot/driver and native-LaTeX side effects. `text_to_tactical_board()` remains an API adapter to the canonical Cream PIL renderer.
- Scope exclusion: no new persisted preference/configuration or QQ permission model, Agent tool exposure, dashboard behavior, dependencies, ECS changes, or user-data migration. Existing power/mute boundaries are rechecked at sending; Agent safe-write policy and dashboard simulation capabilities remain unchanged.

## Implementation

`send_agent_answer_message()` and `/算法` now both use Cream HTML as the primary renderer, including short/plain replies, and delegate any primary-render failure to the continuation-aware `render_reply_bubble_fallback()` on the executor. The PIL function preserves nested style boundaries instead of discarding all markup; Markdown code fences delimit but do not remove code, formula syntax and table separators remain visible, unsupported raw HTML is escaped, named/hex colors remain validated, and scale is clamped to prevent accidental oversized allocations. The transparent rounded Cream card, optional sticker, sizing and PNG compression stay intact.

`text_to_tactical_board()` remains for old callers but delegates to the one Cream PIL implementation. `arteta_cmath` no longer imports NoneBot, reads driver config, loads matplotlib at import, enables global `usetex`, or shells out to TeX/CJK; its old `generate_math_board()` entry delegates to the same adapter.

Matplotlib imports are lazy inside the still-used ranking chart function, separating optional chart work from chat/render imports without removing leaderboard support. The HTML template/vendor assets remain the primary path for full KaTeX, Markdown tables and highlighted code. Styles are normalized with `HTMLParser` and rendered as escaped text plus validated style spans, protecting raw HTML/event attributes.

## Tests and risks

New/updated tests exercise forced primary failure through the chat helper, real Pillow fallback output without starting Playwright, transparent corners, valid PNG/size, supported inline/class/CSS styles, formula and code preservation, PNG tactical compatibility, pure legacy math delegation, ranking chart generation, and import-time absence of matplotlib. Existing rendered HTML tests continue checking local assets and KaTeX/marked/highlight.js setup. Memory-import fixture rendering stubs return realistic bytes and expose every imported render symbol, repairing the unrelated baseline `None` stub/import failures rather than weakening the cases.

The fallback remains a plain text renderer rather than TeX/Markdown engine: long expressions, table alignment and syntax highlighting are degraded but content remains readable. Colorless monochrome emoji rendering depends on Pillow's installed fonts; unlike the old tactical board, the safe fallback no longer has a Pilmoji network-backed emoji dependency. Existing unrelated historical witness regressions, if any, are not rewritten here. The byte-returning legacy render APIs retain their signatures and explicitly provide only a bounded preview/omission notice for external callers. Active QQ senders use the richer result and shared delivery adapter; render tools preserve the continuation as a UTF-8 text artifact. No live QQ send was performed.

## Current-head review fixes

- Browser requests are routed through one strict asset handler: exact packaged vendor URLs and inline `data:` content are allowed; all other HTTP(S), file and private/loopback requests are aborted. The HTML path therefore cannot fetch a Markdown image from a bot-host-local service.
- Browser startup and shutdown share one async lock. Startup checks the retained browser again after acquiring the lock. Shutdown retains both handles and the lock until shielded browser close and Playwright stop complete; cancellation is then propagated. New acquisition cannot reuse or replace a browser that is still closing.
- PIL fallback processes at most 12,000 input characters and caps the image at 4,096 pixels high. When either bound omits content, the image ends with an explicit continuation notice. The sender first sends the image, then losslessly splits the original text into messages of at most 1,600 UTF-8 bytes. Short answers remain exactly one image. Code spans remain literal through style parsing; single-star emphasis is handled outside code and math delimiters.
- Corrupt configured fonts fall back to Pillow's default font for both sizes. Font measurement uses `getlength` when present and `getbbox` for older Pillow APIs. Chart generation uses a local Matplotlib `rc_context` with `usetex` disabled, restoring the host setting afterward.
- The retained Agent compatibility tool name now describes its Cream image output in both tool metadata and progress text. Regressions inspect style chunks and colored pixels, decode chart PNGs, and exercise private URL denial, concurrent browser acquisition, bounded output, and corrupt font fallback.

## Verification

```text
python -m pytest tests/test_arteta_render.py tests/test_arteta_memory.py -q
python -m pytest tests/test_chat_historical_properties.py::test_algorithm_finished_exception_is_never_replied_to_again tests/test_chat_historical_properties.py::test_algorithm_reply_preserves_quoted_context_and_long_term_memory -q
python -m pytest tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image -q
```

The previous-head combined run of those focused checks had **60 passed**. Current regressions replace the oversized composite-message expectation with independent image delivery and bounded text chunks, reconstructing the exact original including `RECOVERABLE_END`. The `/算法` property test verifies full-text delivery on omission and that `FinishedException` never triggers a second reply. The task's independent `result-11.json` handoff records final commands and observed results.

## Follow-up review: continuation and lifecycle

`plugins/arteta_reply_delivery.py` is a pure importable support module: it does not register matchers, initialize NoneBot, render another layout, or write policy. `send_reply_parts` accepts image/text callbacks and an optional synchronous or asynchronous `can_send` predicate. It checks that predicate immediately before every image or text chunk; false stops remaining delivery. Public `send_agent_answer_message(..., send_allowed=None)` preserves task09's keyword and forwards it as `can_send=send_allowed`, including every continuation chunk. `send_cream_reply` and `finish_cream_reply` adapt OneBot senders without constructing a giant composite message. Task09 should pass its send-time power/mute gate through these predicates; task10 should retain this bounded adapter while changing subscription/delivery targeting. No target selection or report permission changes are included here. The 1,600-byte chunk budget includes CQ escaping expansion of ampersands and square brackets; text segments cannot turn literal CQ text into QQ actions.

Active-call inventory:

| Caller | Continuation handling |
| --- | --- |
| Normal chat and `/算法` | Shared image-first delivery; complete original split into bounded text messages |
| Chat refresh compatibility, box, favor, profile commands; help | Shared Cream render/send/finish adapter |
| Scheduled/manual daily and weekly reports | Shared renderer and bounded delivery; text-only failure path is also chunked |
| Agent Markdown and tactical-name render tools | PNG plus scoped UTF-8 sidecar; trusted tool-result marker survives composition, post-answer delivery resolves it and sends bounded text |
| Dashboard `_render_reply_image` | Existing bounded preview; complete answer already returned separately in the `reply` field for both chat and algorithm APIs |
| Link snapshot image | Deliberate excerpt preview; any additional renderer omission produces a scoped text artifact, consumed through the same bounded QQ delivery |
| `arteta_cmath.generate_math_board` | No active caller; external bytes compatibility preview, no NoneBot/Matplotlib/browser dependency at import |
| Offline feature verifier | Fixed short fixture, no omitted continuation |

The legacy byte APIs cannot carry a second text result without changing their signatures; internal unbounded message senders therefore no longer use them. No bytes subclass, new renderer or unbounded PNG is introduced. Browser regressions use explicit launch/close synchronization events to overlap acquisition with shutdown, cancel an in-flight close, verify cleanup completes under the lock, and verify the replacement is the sole retained browser. A fresh subprocess rejects imports of NoneBot, Playwright and Matplotlib while importing the cmath adapter.

Text-artifact paths alone never authorize reads. The render tool registers the resolved file in the current ToolContext with group/user/request scope. The post-answer consumer accepts only registered `.txt` files resolving inside `artifacts/agent_tools`, validates the same scope, and streams their UTF-8 content through the common bounded sender. Forged markers, outside paths, cross-group/user/request attempts and missing files are rejected. Artifact image sends and every text continuation recheck power/mute immediately before sending. Tests execute the real tool-result adapter and response composer before resolving/sending the full continuation, including CRLF and literal CQ text, and stop mid-continuation when `send_allowed` turns false.

Previous-head follow-up verification on 2026-12-13:

```text
python -m pytest tests/test_arteta_render.py tests/test_reply_delivery.py tests/test_arteta_memory.py tests/test_chat_historical_properties.py tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image tests/test_historical_properties.py::test_weekly_publish_targets_and_text_fallback tests/test_historical_properties.py::test_manual_daily_summary_sends_one_result_without_redundant_text tests/test_arteta_agent_registry.py tests/test_arteta_help.py tests/dashboard/test_bot_chat.py -q --tb=short
306 passed in 92.74s

python tools/verify_features.py --suite render --case template_exists --case text_to_tactical_board --json-only
2 passed, 0 failed
```

Python 3.8 grammar parsing and annotation checks passed for all 18 Python files changed by this PR, including untracked new modules before staging. This is a host-interpreter AST/annotation check, not a Python 3.8 runtime execution. Whitespace validation passed with the repository's CRLF convention. The focused tests include the two previously failing memory stubs, scoped render-tool and link-snapshot continuations, complete Dashboard reply fields, forced browser failure, short-reply one-image behavior, per-chunk gates, overlapping browser cleanup and fresh-process cmath import purity. No live bot startup, QQ sends or deployment was performed.

## Delivery correctness follow-up on dd13458

- `send_reply_parts` returns a boolean-compatible `ReplyDeliveryResult` with
  completion, accepted image count, accepted text character count, transport
  error and separate recording-failure count. `False`, `status=failed` and
  nonzero `retcode` are explicit non-acceptance; `None` remains compatible with
  conventional adapter/fake callbacks. Ambiguous network errors are not retried.
- `ReplyTransportDecision` retains `mode` and `reason` and adds `delivery`.
  Public chat keeps `send_allowed=None`, checks it for every part/retry, and
  invokes `on_text_sent` only after acceptance. Full HTML images record the raw
  source text rather than transformed HTML; bounded PIL previews record only
  accepted original continuation chunks, never the entire preview source early.
- The actual delayed chat path accumulates accepted main/artifact text for one
  final conversation-history write when delivery stops. Scoped files are read
  in 1,600-character blocks and sent through escaped-UTF8-bounded messages;
  the request-local history buffer retains only accepted content until flushing.
  Cancellation/rejection before any part creates no sent-history or vector
  reply. Partial main replies put only their accepted prefix in vector memory;
  accepted scoped artifact chunks enter the same final daily-history row. Audit
  or memory failures after acceptance are logged separately and never resend.
- Daily and weekly reports select image versus full-text fallback before
  transport starts. A partial/failed send returns a non-complete outcome and
  logs the limitation; it never restarts the report body. Task10 retains ownership
  of subscription, bot/group selection and publish policy; this only fixes the
  shared transport outcome.
- Bounded retries apply only to typed `ReplyRateLimited`, which means the adapter
  explicitly guarantees this attempt was rejected before acceptance. At most two
  retries wait 0.1 and 0.3 seconds; the gate is checked before every attempt.
  Sleeps are injectable in tests. Generic QQ retcodes/messages are not guessed
  to be safe rejection signals, so the current QQ adapter does not automatically
  retry unclassified rate-limit/network errors or promise exactly-once delivery.
- Unsupported-glyph substitution now marks the PIL image as incomplete and
  returns the original continuation even for short text. Regressions intercept
  actual Pillow draw calls for formulas/code and missing Chinese fonts, and
  count real HTML-primary attempts before forcing fallback.
- The complete command fixture now supplies all render entrypoints and its
  policy getter; the full affected command suite is part of final verification.
  New tests cover actual delayed chat denial/partial transport errors, exact raw
  continuation history, direct False/protocol rejection, post-acceptance audit
  failure, bounded retries/cancellation, and scheduled/manual report partial sends.

Final current follow-up verification: the previous combined command plus the
entire `tests/test_arteta_chat_commands.py` suite reports **368 passed in 93.61s**.
`python artifacts/verify/task11_py38.py` checks all **20 changed Python files**
with Python 3.8 grammar and rejects incompatible annotations. The two offline
render verifier cases pass. No actual Chromium, QQ sends, ECS deployment or
runtime-data changes are part of this verification.

## Follow-up review on 49bccec

- Link screenshot navigation and every subrequest now reuse the existing
  public-address/redirect-safe `_fetch_url` boundary. Playwright receives
  fulfilled text responses rather than opening an independent network path;
  private canonical targets and private redirect destinations are rejected.
  Scripts and service workers are disabled for external snapshots. Unsupported
  binary resources are blocked by the shared text-fetch policy, so snapshots
  may omit external images; extracted evidence/text snapshots remain available.
- Math placeholders are HTML-escaped before reinsertion into Markdown output.
  A regression executes the actual template JavaScript using Node, including
  a malicious formula inside a code span, without starting Chromium.
- HTML rendering is bounded to 12,000 input characters, 1280 pixels in width,
  4096 pixels in height and 512,000 image bytes. Exceeding a bound switches to
  the bounded PIL preview and full original continuation. Successful HTML for
  source longer than 2000 characters also retains the original continuation.
  A definite image rejection can recover the original text; ambiguous network
  failure never retries or switches to a body replay. Short accepted replies
  remain one image.
- If HTML and PIL both fail, normal chat and algorithm commands deliver the
  original as bounded text and expose `delivery.render_error`, with a logged
  render failure. A missing registered continuation makes delivery incomplete
  and attempts one bounded recovery notice under the current send predicate.
  `finish_cream_reply` checks the result, reports incomplete delivery before
  finishing, and returns the result when the matcher adapter returns normally.
- Algorithm memory is written after transport and contains only accepted
  original text. A denied or preview-only partial delivery records no full
  answer; successful original image delivery records the source text. Recording
  failures never cause a resend.
- Group delivery scopes serialize the main answer, scoped continuations and
  accepted-history callbacks within one process, without blocking other groups.
  Locks are reentrant for the owning task and weakly retained; no distributed
  framework or persistent lock store is introduced. Task09 must preserve these
  scopes and its existing per-send/per-effect gates on integration.
- Accepted chunks are reassembled into one `daily_messages` assistant row after
  transport stops, rather than exposing a row while it is still being appended.
  Style cleanup runs on the assembled accepted text, preserving split tags and
  exact prefix/whitespace semantics. The request-local accumulation scales with
  accepted text, is discarded after the flush, and has no global retained cache.
  Main vector memory receives accepted original main-answer content only after
  the daily-history write succeeds.
- Missing-glyph detection checks rendered masks as well as encoding errors,
  so a successful font bounding box no longer hides replacement/tofu glyphs.
  Glyph checks are bounded by the PIL input and do not retain font objects in
  a global per-character cache. Omission always preserves original continuation.
- Regressions assert report body content, exact nonempty partial-delivery
  prefixes, real logical history rows, safe screenshot routing, HTML bounds,
  double-render failure, command results and accepted-only algorithm memory.

Task10 must retain partial-delivery results rather than restart reports. The
snapshot URL boundary is a minimal shared touch with task05's web backend; no
search routing, source backend or fetch policy is reimplemented here. No live
browser, QQ operation or deployment is used for these regressions.

Latest follow-up verification (same full selection plus
`tests/test_render_review_fixes.py`): **392 passed in 104.06s**. All **21 changed
Python files** passed Python 3.8 AST/annotation checks, and the two offline render
verifier cases passed. Earlier intermediate fixture failures were corrected and
the complete selection rerun; no focused failure is hidden by these results.

## Eight-finding follow-up on ef7bb73

Image-artifact rejection or ambiguous transport failure stops image attempts but
still reaches registered, scope-checked text continuations. Each continuation
chunk and the bounded incomplete-status notice rechecks current power/mute
permission. No image or ambiguous transport attempt is replayed, and an image
failure remains an incomplete outcome even if its associated text is delivered.

The chat delivery result is available on
`tool_context.extra["reply_delivery_result"]`. It tracks transport completion,
accepted counts and recording failures separately. Accepted main/scoped text is
flushed once in `finally` when transport completes, fails, is revoked, or is
cancelled. A first task cancellation permits that awaited cleanup to run; forced
process termination or repeated cancellation during cleanup cannot promise a
successful database write. No database write transaction spans network sends,
and readers do not need delivery locks. Before that flush, concurrent context or
summary readers see no in-progress assistant row. All accepted chunks are joined
before style stripping, so supported style tags split across transport boundaries
cannot leak as separate fragments. The history buffer is request-local and grows
with accepted text; it does not retain rejected/unsent artifact content.

A failed history flush increments `recording_failures` and logs only error class
and group identity. It does not change accepted transport into a rejection or
retry it. This path now uses a coherent history-first policy: vector storage is
skipped when the daily-history write fails. Vector-store failure is also counted
and reported separately after a successful history write. Generic shared sender
recording callbacks likewise report failures without retrying accepted sends.

Both HTML and PIL check the final encoded/compressed PNG against the existing
512,000-byte bound. An over-budget PIL image raises an explicit rendering error;
normal chat/command senders then use the supported bounded original-text recovery
path and retain `render_error`. The byte-only compatibility API can report this
failure rather than return an unbounded image. No resizing retry loop is added.

Manual daily summaries report partial delivery through the bounded shared notice
helper under a fresh power/mute check. The shared command helper logs both the
incomplete transport and failed/revoked recovery notice using counts/error class,
without message bodies or raw exception strings. Reports never replay the body.

Lazy ranking charts now use `Figure` and `FigureCanvasAgg` directly. They do not
call `matplotlib.use`, import pyplot, change its active backend, or register a new
pyplot-managed figure. The local `text.usetex=False` rc context remains restored.
A fresh subprocess regression initializes an SVG pyplot backend/figure, generates
and decodes the ranking PNG, and verifies the host backend/figure registry survive.

Final follow-up verification uses the same full 392-test selection plus the new
regressions: **406 passed in 109.06s**. The two offline render verifier cases pass
(`artifacts/verify/20261213-171130/report.json`); Python 3.8 AST/annotation checks
pass for all **21 changed Python files**. `origin/main` was fetched and remains
`db89601404f40913ddea1d81ce61cf3f4e285752`, already contained by this branch.
No browser, QQ delivery, deployment or runtime-data mutation was performed.

## Ten-finding follow-up on a927995

Scheduled daily and weekly adapters now pass current power/mute predicates into
the common sender. Every part and explicit rejection retry checks that predicate;
revocation stops delivery without a QQ notice that could bypass it. Task10 owns
subscriptions and bot/group selection and must retain these predicates. Exhausted
typed `ReplyRateLimited` attempts are definite rejection and recover through the
available original text after the existing two bounded waits. Generic exceptions
and unknown acceptance still never trigger image or body replay.

`plugins/arteta_chat_delivery.py` isolates receipt aggregation, accepted-only
history/memory callbacks and normal/algorithm delivery orchestration. It is pure
at import and accepts transport/recording callbacks instead of importing matcher
modules. Normal chat delegates the main response, scoped artifacts and single
incomplete-status decision; the algorithm adapter delegates accepted-prefix
memory recording. Accepted parts flush once in `finally`, including supported
cancellation cleanup. No database transaction spans sending. History-first
recording, sanitized failures and task09's public `send_allowed`/effect boundaries
remain intact. Partial text-artifact delivery now reaches the bounded notice path
instead of returning early. Actual-chat tests retain exact accepted prefixes and
show the notice is never included in answer memory or used to replay the body.

The receipt captures the integer-second delivery-start timestamp inside the
conversation delivery lock, then retains it through the final accepted-history
flush. Recent context orders by the existing `(timestamp, id)` fields. The
reversed-generation regression checks accepted history follows physical
delivery, while each request's memory callback receives its own answer.
Same-second ties use existing row IDs; no arrival queue, sequencing table or
stronger total-order guarantee is added.

New producer-owned continuation writes are limited to **1 MiB UTF-8 per file**,
**8 MiB total** and **64 unexpired files**, with **24-hour retention**. Oversize
render inputs fail explicitly before rendering or artifact creation and are never
truncated while advertised as complete. Capacity failure returns an explicit
continuation-unavailable result instead of returning an unrecoverable preview.
The two known producer name patterns are the only cleanup candidates under the
intended artifact root and its link-snapshot subdirectory; arbitrary text files,
other runtime data and symlinks are not cleanup targets. The producer lock covers
only local quota/write work. Expired owned files are reclaimed on the next write;
current unexpired/in-flight/Dashboard collection files are retained, and capacity
is rejected rather than evicting them. An attempted QQ continuation releases
its scoped managed file even after denied/partial/ambiguous delivery. Its
authorization is request-local, so retaining a partial file would not provide
cross-request recovery and could replay accepted prefixes. A failed attempt
requires a new user request; there is no automatic replay or resume promise.
Cleanup failure revokes registration, counts as a recording failure and
never turns accepted text into retryable rejection. This is a bounded transient
text-artifact lifecycle, not general image/document storage cleanup or a job
service. The quota lock is process-local: independent processes can admit their
bounded files concurrently between scans, so the shared-directory byte/count
targets are not an interprocess atomic reservation guarantee. Task07 must
preserve current-scope Dashboard collection before release.

Link analysis passes the actual fetched public final-URL response to screenshot
capture. It no longer refetches the root or navigates a page-supplied canonical
URL. CSS is allowed by the existing safe text-fetch MIME check, with unchanged
public-address, port, redirect and size checks for every subrequest. Scripts and
service workers remain disabled; binary assets remain unsupported. The one-line
`tools/web/security.py` MIME extension is a minimal shared touch for task05 to
retain on integration. A fake-browser/real-safe-fetch regression verifies one
root request, fulfilled CSS, ignored private canonical and denied private redirect,
without network or browser startup. This avoids the redundant request rather
than promising arbitrary three-link workloads fit the existing tool timeout.

The memory-write failure regression now asserts the failing writer was called.
Optional-chart tests use `importorskip` if Matplotlib is absent; when installed,
real PNG/body/rc/backend checks still execute. No eager import or dependency is
reintroduced. New cases in `tests/test_render_delivery_followup.py` accompany the
entire prior 406-case selection and safe-fetch security regressions. Exact final
commands and observed counts are recorded in the primary `result-11.json` and PR.

Final expanded selection: **432 passed in 95.67s**, retaining all prior 406 cases,
adding 19 focused follow-up cases and 7 web-security cases. The first expanded
run exposed four stale test-adapter assumptions; the next run had one remaining
AST fixture dependency failure (431 passed, 1 failed). Supplying the actual
receipt/context and injected predicate/resolver/segment dependencies repaired the
fixtures; no production path was weakened. The final rerun passes in full.
Offline template/tactical-board verifier: **2 passed, 0 failed, 0 skipped**, report
`artifacts/verify/20261213-175202/report.json`. Python 3.8 AST/annotation validation
passes for **24 complete-PR Python files** on Python 3.10 (not a Python 3.8 runtime
test). Both whitespace checks pass. Fetched `origin/main` is still
`db89601404f40913ddea1d81ce61cf3f4e285752`, already included by this branch.

## Current-head transport and artifact trust repair

Public web/document reads resolve DNS asynchronously on a dedicated bounded
`ThreadPoolExecutor`, not the event loop or asyncio's shared default executor.
The slot remains reserved until the underlying resolver future completes, even
after caller timeout/cancellation; queued cancellation and submit failure release
only their own reservation. This uses `asyncio.wrap_future`, `wait_for` and
`concurrent.futures` APIs available in Python 3.8. The compatibility audit also
rejects post-3.8 asyncio APIs (`to_thread`, `TaskGroup`, `timeout`, `timeout_at`)
in changed production modules; AST grammar/annotation validation remains a
separate check.

The public fetch boundary creates an owned `httpx.AsyncClient(trust_env=False)`
per request and closes only that owned instance. It does not reuse or close the
shared LLM/provider client and does not honor environment proxy variables for
untrusted public URLs. Each hop connects to an IP returned by public-only DNS,
sets the original URL Host header and `sni_hostname`, disables automatic
redirects, and validates the next logical URL before following it. The final URL
remains the original logical hostname. `httpx>=0.27,<0.29` and
`httpcore>=1.0,<1.1` are constrained because this implementation relies on
httpcore's `sni_hostname` request extension for direct TLS connections; HTTPS
proxy tunneling is intentionally not used for this safety boundary. An offline
custom `AsyncNetworkBackend` regression verifies actual httpcore connect host,
TLS server name, and Host header without external requests. This host is Python
3.10/httpcore 1.0.9; Python 3.8 compatibility is established by syntax and API
audit rather than claiming a Python 3.8 runtime run.

`analyze_links` now returns explicit producer-registered artifact fields. External
page title/snippet markers are escaped as content and are never parsed from the
complete human-readable result as trusted artifacts. The regression creates a
real PNG belonging to a different request and verifies the attacker-controlled
marker cannot register it. Existing request/group/user registration remains the
authority for actual snapshots; task07 must preserve these structured fields and
scope checks when integrating its executor.

Complete-image history accounting now requires a PNG metadata digest matching
the exact source text; merely choosing the full HTML render path is insufficient.
PIL previews and compact/omitting renders do not receive this marker. Browser
cleanup is bounded and retains one pending cleanup task; timed-out cleanup makes
the renderer fail-fast rather than launching unbounded replacement browsers.

The final rerun of the selected render/chat/memory/Agent/Dashboard regression
set passes **444 tests**. The previously observed delayed-chat failure was a
stale test sender that unconditionally awaited the now-synchronous accepted-text
receipt; the test adapter now supports either synchronous or awaitable callbacks
and the actual history/delivery assertions remain unchanged. Targeted current
security/review regressions pass **58 tests**, including direct-client ownership,
offline httpcore TLS/IP pinning, hostile marker rejection and the single
delayed-chat witness. The offline render verifier passes **2/2**, and the
Python-3.8 AST/annotation plus asyncio-API audit passes for **28 changed Python
files** on the available Python 3.10 interpreter. No external network, Playwright
browser, QQ send or production data was used.

## Review repair on 818a6c8

Snapshot production and image delivery share the repository-root artifact path.
Text continuations retain their trusted producer root in request-local
registration along with group/user/request scope, so changing the process
working directory cannot reject a registered snapshot continuation. Existing
current-working-directory image paths remain accepted for legacy producers;
they do not grant text artifact registration or override request scoping.

A definitely rejected image makes delivery incomplete even when its bounded
original-text recovery succeeds. Accepted text counts and history still reflect
exactly what was accepted, and callers can issue their existing guarded notice.
Cancellation captured during an asynchronous accepted-recording callback now
propagates after bounded callback cleanup, including when the callback times out;
subsequent chunks are not sent. The production synchronous receipt callbacks
remain immediate and cancellation-safe.

The daily recorder and chat message log use the original OneBot event timestamp
for incoming user messages. Events without a usable timestamp keep the local
clock fallback. Reply receipts separately use delivery-start time, captured
before long continuations, rather than backdating an answer to request arrival.
The existing `(timestamp,id)` schema remains, with no database transaction across
delivery.

Link text-snapshot Pillow layout and PNG encoding run through the existing
asyncio executor boundary when browser capture fails. No new renderer or worker
framework is introduced. Accepted-only memory remains intentional: zero accepted
main content creates no vector reply, and a failed history flush does not claim
successful conversational persistence. The factual flow in AGENTS.md and
CLAUDE.md now reflects this delivery-before-memory ordering; workflow and safety
instructions are preserved. No external bot-owned knowledge entry is edited.

Final verification for this repair: the complete previous 444-case selection,
four added regressions and the daily recorder property passed **449 tests in
124.55s**. The direct delivery/follow-up subset passed **115 tests in 8.45s**;
its earlier run exposed two stale completion assertions and two isolated fixture
dependencies, all corrected before the full passing run. Both offline render
verifier cases passed; 28 complete-PR Python files passed the Python 3.8 grammar,
annotation and asyncio-API audit on Python 3.10. No live QQ, external requests,
Playwright browser or production operation was used.

## Review repair on 951d679

Public DNS retains the existing global 16-worker bound and adds a limit of two
outstanding resolutions per server-bound user. The actual Agent executor binds
that identity across awaited tools; unbound compatibility callers share a
separate two-slot allowance. Timeout and cancellation still reserve capacity
until the underlying resolver really finishes. This prevents one caller from
occupying the entire pool without pretending that cancelling an await can kill
`getaddrinfo`. The new executor dependency is a pure security module; task07
must retain this identity binding when integrating its executor changes.

A partial main reply no longer suppresses independently registered tool
artifacts. Each image/text send keeps its existing current-permission check,
and the combined outcome produces one bounded incomplete notice. Accepted
artifact text joins history while vector memory remains limited to the accepted
main answer. Link analysis aggregates explicit per-link success/error/timeout
statuses, including a failed link after a successful document referral; fetched
display content is never used to infer status or artifact authority.

QQ continuation authorization is single-attempt. Completion, failure, revocation
and cancellation all retire an attempted managed continuation; cleanup failure
revokes its registration before reporting a recording failure. This avoids
replaying an accepted prefix or advertising request-local files as recoverable
from a later request. The guarded notice asks for a new complete answer request.
Unattempted Dashboard collection and its existing request scope are unchanged.
The AGENTS.md/CLAUDE.md delivery-before-memory flow was already corrected on
951d679; the new review cites the obsolete base version, so no second flow
change or undelivered-memory write is appropriate.

Final affected regression selection: **459 passed in 118.84s**, including ten
new cases and the updated actual delayed-chat artifact witness. Offline render
verifier: **2 passed, 0 failed, 0 skipped**, report
`artifacts/verify/20261213-215516/report.json`. Python 3.8 grammar, annotation and
asyncio API audit: **30 complete-PR Python files passed** on Python 3.10; this
does not claim execution on a Python 3.8 interpreter. No real network requests,
browser, QQ sends, runtime data changes or deployment were used.

## Review repair on f46fc71

The remote, ECS shell and Docker installers' existing explicit package commands
now apply the same quoted HTTPX/httpcore constraints as pyproject.toml. This is a source-only
installer correction; no deployment runs. The synchronous public-URL validator
is again re-exported by the legacy web_access/handlers API; async fetching still
uses the offloop pinned boundary. The packaged-vendor test now asserts the exact
local script path exists and has content, instead of checking only a fulfill call.

Rendered refresh/box/favor/profile/help commands pass current power/mute
predicates into the shared finish helper. An integer group ID is normalized to
the mute store's string key. Each image, continuation chunk and incomplete notice
uses the predicate after rendering and immediately before sending; task09 can
replace the predicate with its shared effect guard without changing transport.
The actual five command handlers have enabled, initially denied, revoked during
render and revoked after the first accepted part regressions for both controls.

Each link analysis returns its own producer artifact list, so concurrent calls
on the same request cannot capture each other's markers. A per-link post-fetch
failure is sanitized and aggregated while later links continue and earlier
registered artifacts remain returned. Root screenshot fulfillment compares
normalized raw request paths without fragments, preserving encoded paths/query
while matching a browser-added trailing slash. It reuses the exact already
validated root response. Chat extraction accepts absolute artifact paths only
inside the same resolved allowed roots enforced by delivery; relative legacy
paths remain supported and outside-root paths are rejected.

Three findings do not change the established contracts. First, partial managed
continuations remain single-attempt: preserving request-local files would not
provide later-request recovery and could replay an accepted prefix or an
ambiguously accepted chunk. Existing cancellation/cleanup/no-replay regressions
remain required. Second, integer timestamps with row-ID ties are the documented
history schema; this task does not introduce a request sequencing database or
claim a stronger same-second total order. Third, distributed stalled DNS calls
can saturate the bounded pool. This is a documented availability limit, not a
reason to free a running worker's reservation or bypass public validation.
Saturation fails closed immediately without queued workers, the event loop and
default executor remain available, and capacity returns when resolvers finish.
The new saturation regression proves these properties. System resolver lifetime
is OS controlled; the caller deadline does not claim to interrupt getaddrinfo.
Replacing the required bounded resolver with a process/resolver subsystem or
adding distributed abuse controls is outside this renderer repair. The
coordinator must assess that explicit limitation; no bot approval is inferred.

Verification: prior459 plus50 new cases passed **509 tests in119.24s**. The
final installer audit also found the ECS shell/Docker explicit installers, so
the same two constraints were applied there and the final new regression file
passed **52 tests in2.51s**, including all three install entrypoints. No Python
runtime behavior changed after the full509 run. The initial focused run had
114 passed/2 failed and exposed HTTPX's unequal empty-path URL representations;
normalizing raw paths repaired the root-response reuse bug, and its two direct
regressions passed before the full run. Offline render verifier **2/2**, report
`artifacts/verify/20261213-221850/report.json`; Python3.8 grammar/annotation and
asyncio-API audit **33 complete-PR Python files passed** on Python3.10, not an
actual Python3.8 runtime run. No browser, real network/QQ calls, deployment,
production data changes or merge was used for verification.

## Review repair on 6dc0af1

Image delivery now requires producer registration in the existing request
context, matching group, user and request ID plus its producer root. Markdown,
tactical compatibility, image generation and link snapshots register the actual
path they created; no registration is derived from external page text or model
markers. Chat extraction filters unregistered images, then resolution checks
registration again before reading. A known PNG from another request cannot be
sent by emitting its marker. Task07 integration must preserve these registrations
alongside its existing simulation capabilities and Dashboard artifact scopes.

The Cream template configures the packaged marked renderer to escape raw HTML,
except the exact bounded span forms produced by the existing style converter.
Markdown links/images reject executable URL schemes. Formula placeholders remain
escaped, and normal tables, fenced code and approved color/scale styles remain.
The JavaScript regression executes the actual packaged marked implementation in
Node without launching a browser, including malicious HTML with and without
formula content. This is a source rendering boundary, not a general HTML editor.

Ranking charts retain lazy Figure/Agg imports and now explicitly declare the
Python3.8-compatible `matplotlib>=3.7,<3.8` range in pyproject and all three
explicit installers. Installer source was changed only; no deployment/package
installation was performed. The registered tactical compatibility handler runs
PIL rendering and local artifact writes off the event loop, retaining its direct
synchronous API for callers that explicitly use that API.

Accepted main history uses the complete user-visible answer, including any
actually delivered visual trace. Long-term memory still uses only the accepted
prefix of the pre-trace answer; trace and undelivered suffixes are excluded.
Manual daily delivery holds one existing group scope across summary and bounded
incomplete-delivery notice, so a concurrent same-group reply cannot interleave
between them. Actual denial/power/mute checks remain per part; failed report
chunks are never replayed as notices. Redirect fetch/document loops resolve and
validate each hop once immediately before the pinned connection; removing the
redundant pre-continue lookup does not permit connecting a private target.

Final validation: full prior selection plus current/recent-context regressions
**548 passed in127.94s**; actual current boundary and corrected existing render
fixture **23 passed in1.85s**; web modules/search/verification **25 passed**;
offline render verifier **2 passed**, report
`artifacts/verify/20261213-224618/report.json`; **36** complete-PR Python files
passed Python3.8 grammar/annotation/asyncio-API checks on host Python3.10.
This is not a Python3.8 runtime execution. Initial full545/1 failure was the
old render fixture writing outside its unchanged mocked artifact root; the
fixture now supplies its actual temporary root. Earlier focused failures used
a nonexistent validation DTO name or snapshot paths outside their producer
roots; corrected fixtures preserve the enforced boundary. No production guard
was weakened. The actual trace caller fixture also now supplies new_trace when
enabling that previously untested path. No live/browser/deployment operations.

## Follow-up to 4b166d6 review

Remote link snapshots reject routed `data:` requests and count every routed
resource against the existing twenty-request limit. Fulfilled responses also
carry a restrictive Content-Security-Policy: default deny, HTTP(S) images/fonts,
HTTP(S) and inline styles, and no base URL override. This matters because a
browser can decode inline data resources without issuing an interceptable
network request. Data assets are unnecessary for this external-page snapshot
adapter; ordinary Cream rendering retains its separate local-vendor/inline-asset
contract. No public fetch, Host/TLS pinning, or redirect boundary changes.
Offline route tests cover both small and large data resources, resource budget
exhaustion, no uncontrolled browser continuation/fetch, and the actual fulfilled
root response CSP. They do not claim a live Chromium memory stress test.

The actual chat history writer now returns explicit `False` when it skips a
private/missing group or style-only empty body, and still returns the committed
row ID on success. AcceptedReplyReceipt honors that refusal and skips vector
memory. Existing callbacks that return None retain their compatibility success
semantics; the production writer no longer uses that ambiguous return for a
skipped write. Temporary SQLite tests deliver an accepted image, then exercise
the real writer with empty red/scale markup or visible text: empty bodies leave
the prior user history intact and never call memory; visible bodies commit a
row and record the accepted original source. Transport acceptance is unchanged.

Executed JavaScript template tests discover optional Node with shutil.which and
skip explicitly when unavailable. Where Node exists they still execute the real
packaged marked/template code; a no-Node regression verifies both skip paths.
Node is an optional test interpreter, not a new bot runtime dependency.

The suggestion to store memory before rendering remains inapplicable. Current
AGENTS.md/CLAUDE.md already describe accepted-only history followed by memory;
the quoted base revision describes an obsolete flow. Moving the write earlier
would store rejected/undelivered content and violate the established delivery
contract. Existing zero-accepted and partial-prefix tests remain mandatory.

Validation for this follow-up: focused rendering/history/link/context selection
**181 passed in18.83s**; complete prior603 plus six new cases **609 passed
in129.07s**, with only existing Pydantic/Pillow warnings. The complete-PR
Python3.8 grammar/annotation/asyncio-API audit passes37 files on host Python3.10;
offline template/tactical-board verifier passes2 cases, report
`artifacts/verify/20261213-235121/report.json`. No native Python3.8, live browser,
network, provider, QQ, production-data or deployment execution is claimed.

## Follow-up to 56abbcd snapshot/formula review

Link-analysis JSON snapshots now use a UUID-bearing name and exclusive file
creation, so same-millisecond requests cannot overwrite each other's snapshots.
If image/continuation creation fails after the JSON snapshot was created, that
owned JSON file is removed before the request failure propagates. Continuation
quota accounting resolves each intended scan directory separately; an explicitly
mounted `link_snapshots` directory is scanned relative to its resolved mount,
without treating the mount point itself as an escaping candidate. Individual
symlink files and non-owned names remain excluded from cleanup/accounting.

The actual packaged-Markdown regression now asserts formula payload characters
survive when the math input is present, in addition to HTML/style/code/table
assertions. Focused tests force a same-clock collision window, an external mount,
and a failure after JSON snapshot creation. These checks use temporary paths and
do not make network or browser requests.

## Follow-up to 5f12e30 renderer/delivery review

Dashboard text replies remain authoritative even if the optional PIL preview
fails its encoded-byte bound: preview errors are logged by type and the service
returns the complete reply with no image preview. The local deployment command
now includes the same bounded Matplotlib version range declared by the project,
because ranking charts lazily import that optional renderer.

The shared continuation quota scan and release use the existing process-local
lock. Missing files during a concurrent scan are treated as already reclaimed.
An artifact is protected from expiry only while its delivery consumer is active;
idle abandoned continuations remain eligible for normal retention cleanup. The
consumer releases and deletes its owned artifact after its attempt. Regression
tests use temporary artifact roots and thread events to cover expiry and
scan/release contention. No database or background cleanup service was added.

Private `/fav` and `/profile` replies now use user-specific delivery lock keys;
group commands retain their group key. Current mute/power predicates remain
attached to the existing per-part sender. The render result carries the primary
HTML exception even when PIL fallback succeeds, and keeps that diagnostic
separate from actual transport success. If an image is explicitly rejected and
text recovery also fails, both the original rejection and recovery failure are
preserved separately.

Focused review regressions: **12 passed** for Dashboard preview recovery,
primary-render diagnostics, rejected-image/recovery failure, continuation
expiry/concurrent release and actual private command adapters. The complete
affected render/delivery/memory/chat/command/Dashboard selection passed **375
tests in103.22s**. Python3.8 grammar/annotation audit passed for all **39**
Python files in the complete PR on host Python3.10 (not native Python3.8
execution). Offline render verifier passed its template, PIL tactical adapter,
and quoted-image cases; HTML-to-image was explicitly skipped because Playwright
Chromium is not installed. Report: `artifacts/verify/20261214-010716/report.json`.
One initial full run exposed an outdated test stub patching the two-value
compatibility renderer instead of the new diagnostic API; the stub was updated,
and the rerun passed. No browser/network/QQ, production data, deployment or
merge was used.

## Follow-up to a5e7d48 review

Continuation admission now uses a small non-blocking interprocess lock beside
the managed artifact directory. The existing in-process lock remains the fast
path, while the sidecar lock serializes quota scan, expiry cleanup and
exclusive file creation across bot processes sharing the same root. A busy
writer fails closed with a bounded retryable capacity error; the lock file is
outside the producer-owned artifact scan and is never treated as a
continuation.

The link snapshot route logs only the exception type when a non-root resource
fetch is aborted. The screenshot may still complete with a partial resource
set, but operators receive a sanitized diagnostic and no URL, page text or
provider error body is logged.

History ordering keeps the existing contract: the receipt captures the
delivery-start timestamp immediately before transport, and recent context
orders by the existing `(timestamp, id)` fields. It does not add a FIFO queue
or arrival sequence table. A concurrent reversed-generation test demonstrates
that physical delivery order and accepted history order are the same, and each
request's own memory callback receives the corresponding accepted answer.

The template regression requires the complete distinctive formula payload in
the expected escaped form for raw/preprocessed input, so it cannot pass from
unrelated hostile HTML or JavaScript input. The scheduled-report regression uses the real `MessageSegment.image`
path and asserts the first accepted part is an image before revoking the
power/mute predicate for continuation chunks.

Validation: the previous broad render/history/registry/web selection plus the
current cases passed **623 tests in139.29s**. The recent complete affected
selection passed **378 tests in107.46s**, and the final focused DNS/continuation/
delivery selection passed **28 tests in3.27s**. Exact raw/preprocessed formula
and process-boundary checks passed **7 tests in1.93s**. The complete-PR Python
3.8 grammar/annotation and asyncio-API static audits cover **40 files** on host
Python3.10; no native Python3.8 or POSIX execution is claimed. Offline template
and tactical-adapter verification passed **2 cases**, report
`artifacts/verify/20261214-014110/report.json`.

The first focused run exposed a lock sidecar inside the artifact directory and
the difference between raw/preprocessed formula escaping; the sidecar was moved
beside the directory and both exact escaped forms were asserted. The first
broad run had622 passes and one DNS test recovery timeout: its deliberately
short10ms forced-stall budget also applied to the final successful recovery
lookup. That final assertion now restores the production timeout budget, while
the forced timeouts and capacity assertions remain unchanged. The final623 run
includes the correction; production DNS behavior was not changed. No live
browser/network/provider/QQ, runtime-data change, merge or deployment occurred.

## Current-head delivery review follow-up

Empty image/text delivery inputs now return an incomplete result instead of a
false success. Playwright startup and Chromium launch each have a bounded
deadline; late successful startup is cleaned up asynchronously and the shared
browser lock is released on timeout. Continuation consumers write a short
cross-process lease under the existing artifact-directory lock, refresh it per
bounded text block, and remove it during owned cleanup. Expiry scans honor a
live lease while stale leases remain eligible for normal retention cleanup.

The accepted-history timestamp is captured by the bounded sender after the
render step and immediately before its first transport attempt. Dashboard group
participant aggregation excludes the existing `Arteta` assistant rows from
`daily_messages` while retaining their message-history data. Preview-unavailable
Dashboard responses explicitly use the text format and their TypeScript DTO
allows a null optional preview. The documented public-fetch install command now
pins HTTPX/httpcore within the project-supported ranges.

Focused regression coverage includes empty delivery, both browser startup hang
stages, cross-process continuation lease protection, post-render timestamp
capture, bot participant exclusion, Dashboard text fallback, and install bounds.
The final affected selection passed **301 tests in95.90s**. The offline render
verifier passed template, PIL tactical-adapter and quoted-image cases; the
Playwright Chromium case was skipped because Chromium is unavailable. Python 3.8
grammar parsing passed for all **15 changed Python files** using host Python3.10;
native Python3.8 execution is not claimed.

## Artifact privacy and summary identity

Continuation, generated-image, and link-snapshot artifact directories are
owner-only (`0700`) on POSIX, and files use exclusive no-follow creation with
owner-only (`0600`) modes. On Windows, file modes are not an ACL boundary; the
artifact parent must inherit a private account ACL. Releasing a registered
continuation remains safe when it was not entered in the optional managed-file
map. Daily summaries exclude assistant history by sender ID, not display name,
so a human participant named `Arteta` remains eligible.

Agent render-tool images also retain their bounded original input in the same
request/group/user-scoped registration. If the image adapter definitely rejects
the image, the shared sender uses that text as the bounded recovery; an image's
linked continuation sidecar is then released rather than replayed. Accepted
images still use their continuation sidecars normally, and ambiguous image
outcomes are never replayed as text. Render PNGs use the same private directory
and exclusive private-file helpers as other artifacts. Manual daily summaries
exclude every currently connected bot ID, and date-sensitive report tests use
fixed local dates and matching in-day database timestamps.

Timed-out startup tasks are tracked until cancellation or their late-result
cleanup actually completes; another browser launch fails closed during that
interval rather than spawning a concurrent Chromium process. Tactical-worker
retirement attempts every image cleanup even if one continuation release fails.
Inline formula spans are preserved through the HTML style converter and escaped
once at the template's safe placeholder reinsertion boundary, so entities such
as `&`, `<`, and `>` remain valid TeX input without exposing markup.

## Review follow-up: bounded stop and offline bot identity

If Playwright stop exceeds its cleanup deadline, the shared browser-start latch
now remains set until that exact stop task ends. A cancellation-resistant stop
therefore cannot overlap a new Chromium launch; failed late cleanup keeps the
renderer unavailable rather than assuming cleanup succeeded.

Assistant sender IDs are persisted in `daily_assistant_ids` both when accepted
bot replies are written and when a live bot participates in a summary query.
Summary selection writes currently connected IDs and selects human rows with a
single `NOT EXISTS` query in that same SQLite transaction. A later offline run
therefore still excludes observed bot IDs, without excluding a human whose
display nickname is `Arteta`. The legacy `daily_messages` schema stores no role
or bot marker, so an old offline sender ID that was never observed by this
registry cannot be safely backfilled from nickname alone; those ambiguous legacy
rows remain unclassified instead of guessing.

Algorithm replies now use the same accepted-history receipt as chat replies:
memory is written only after the accepted answer has a non-empty history-write
receipt. A missing/false receipt does not authorize memory persistence.
Image-linked text sidecars are not replayed after any incomplete send outcome
unless the shared sender confirms definite image rejection and completes its
bounded text recovery. The original `recovery_error` is retained separately in
the public delivery receipt. Screenshot fallback logs only the exception type,
not the URL or provider error text.

The concurrency witness releases the waiting first request from the second
request's actual send while it owns the group delivery scope; it now verifies
physical send/history/memory ordering without requiring an impossible lock
acquisition. The sender-path AST regression checks each primary live delivery
entrypoint individually rather than allowing one helper call elsewhere in a
module to satisfy the assertion.

## Review follow-up: failed browser shutdown

Browser and Playwright shutdown errors are no longer swallowed. The renderer
retains the old handles and marks cleanup unconfirmed; later acquisitions retry
cleanup and cannot reuse a connected-but-unconfirmed browser or launch a second
instance until shutdown succeeds. A regression test covers both close/stop
failure, fail-closed acquisition, and recovery. The bounded public-DNS test also
waits for the worker future's capacity-release callback after observing worker
completion, avoiding a race between its event and semaphore callback.

## Review follow-up: trusted snapshots and complete-image recovery

The `analyze_links` legacy adapter no longer promotes `TextArtifact` markers
found by scanning the complete human-readable result. Link snapshot images stay
explicitly registered and scoped; text snapshot continuations are registered
by the producer and attached to their own image recovery record. Tests cover a
page-supplied marker that names an existing artifact, legitimate explicit
snapshot delivery, and the linked text sidecar. Untrusted page text cannot
register an artifact by mentioning its marker.

Complete full-mode HTML images carry a source digest. The continuation helper
uses that metadata to distinguish a complete image from a bounded preview: a
complete accepted image is sent once, while the original text remains available
only as definite-rejection recovery. PIL/Dashboard previews return omitted text
explicitly, and the Dashboard transcript displays both the preview and its
continuation. An unconfirmed browser shutdown after failed launch retains its
Playwright handle and blocks another start until cleanup is confirmed. Request-
local continuation registrations are revoked on incomplete/cancelled delivery;
cleanup failures are reported without turning accepted content into a transport
failure. Private conversations have no `daily_messages` group row; chat and
`/算法` therefore write accepted main-answer text to user-scoped long-term
memory without treating the expected group-history skip as a failed write.

Validation for this follow-up: focused renderer, artifact, delivery, web-security,
registry, chat-command, history and Dashboard backend selection passed **539
tests**, with **2 skipped**. The Python 3.8 grammar/annotation audit covered all
42 PR Python files. `py_compile` and `git diff --check` passed. The Dashboard
frontend build could not run in this checkout because `dashboard/web/node_modules`
does not provide the Vite executable; no dependency installation or lockfile
change was made.

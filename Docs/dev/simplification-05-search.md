# Task 05 — Unified Agent search

## Surface and internal routing

`web_search(query, source="auto", domain="", freshness="recent", max_results=5)`
is the only advertised search tool in both the Agent registry and legacy
Function Calling schema. Its shared schema bounds query length, result count,
freshness, source, domain length and additional arguments. `web_fetch`,
`fetch_x_post` and `verify_recent_claim` remain separate tools.

`source` selects existing backends, without adding credentials or another
configuration system:

- `auto` recognizes X references first, then uses existing football freshness
  classification; other queries use generic search.
- `football` tries existing entity-aware source leads before web search.
  `generic` goes directly to the shared GrokSearch and bounded Bing,
  DuckDuckGo, Jina and optional DDGS pipeline.
- `x` queries GrokSearch only and filters results to x.com/twitter.com.
- `grok` preserves the former strict GrokSearch behavior for callers requiring
  that provider; it never substitutes generic search.

Missing strict-provider configuration, timeout, exceptions and empty results
return structured unavailable/timeout/error results. An `ok` result is never
manufactured for a failed search. Exceptions expose their class rather than raw
backend messages. Generic fallback budgets and existing operator environment
settings remain effective.

The optional `domain` is a hostname, not an arbitrary URL, port or query
fragment. It is IDNA normalized, checked for public-host syntax, appended as a
site constraint and enforced against every returned result hostname, including
subdomains. Lookalike suffixes do not match. X source plus a non-X domain is
rejected. Search does not fetch result URLs or create screenshot artifacts.
Existing DNS/redirect/content-type/size checks in `web_fetch` and X fetch remain
unchanged.

## Compatibility, freshness and state

`grok_search` and `search_news` are unregistered adapters to `web_search`; their
duplicate search implementations and advertised schemas were removed.
`search_football_news` is no longer advertised; its internal adapter remains for
callers that depend on category/day filtering and the existing local storage.
The structured `query_current_football_knowledge` capability remains separate
from external search, preserving fresh/stale/miss/conflict/unavailable semantics.
No SQLite/Chroma records or runtime configuration are rewritten.

Freshness routes and required-tool plans name `web_search`, passing source
choices internally. Transfer/injury/breaking-news required routes retain strict
Grok semantics. Existing persisted
`route.public_current_fact.preferred_tool="grok_search"` values map to
`web_search(source="grok")`; stored data are preserved. Explicit X status links
still route to `fetch_x_post`. Claim-verification preferences, local knowledge
first, player-match dependencies and current-information failure guards remain.
Structured source URLs, backend names and timestamps are retained for football
write-through ingestion.

An active disable for any retired name (`grok_search`, `search_news`,
`search_football_news`) conservatively disables all `web_search` sources.
The last name also disables `query_current_football_knowledge`, preventing a
local-search block from being bypassed through its replacement. The mapping
does not create policy rows or reset TTLs; the original group policy expires
normally. Planning, initial required-tool filtering, schema exclusions and
executor checks share this expansion.

## Scope and integration

The divergence check covered legacy Function Calling, Agent registration,
source backends, freshness/required execution, source metadata/write-through,
SSRF, read-only permissions, persisted route preferences and old tool blocks.
The implementation changes only necessary search references. Historical trace
labels and old direct-call adapters remain compatible.

Task06 must preserve `tool_policy.expand_disabled_tools`, including both the
already-merged science aliases and these search aliases, when migrating UI/tool
policies to authoritative SQLite. It must keep expansion at policy reads and
initial-plan filtering without duplicating or renewing stored blocks.
Shared integration files are planning/execution, routing/freshness, prompts,
runtime current-information names, tool_policy, and verifier expectations.
The local football knowledge adapter may also overlap the football sync task;
retain its data/filter compatibility while keeping it unregistered.

## Verification

`tests/test_arteta_search_surface.py` exercises the advertised schemas, backend
selection, strict failures, domain/result safety, metadata/write-through,
adapter delegation, invalid arguments, old preference compatibility, group
isolation and all three retired disables across every explicit source until
their original TTLs expire.

Existing search/security/verification/registry/planning/freshness/write-through
and feature-verifier tests are also run. Search-related historical property
tests are updated to assert the canonical adapter and current tool names.
All tests use fakes or temporary databases; no production deployment or live
QQ action is involved. Python 3.8 compatibility is checked through `ast.parse`
with `feature_version=(3, 8)`.

## Review fixes (2026-12-13)

The review divergence check covered the legacy dispatcher, QQ rollback caller,
Dashboard caller, direct handlers, disabled/unavailable required plans, strict
provider preferences, IDN result matching and negative-test observability.

Legacy `execute_tool_call` now normalizes retired search names into canonical
calls and uses the shared executor, including shared schema validation and the
expanded group tool policy. `run_tool_loop(messages, ctx=None)` accepts the real
request context and propagates it to dispatch. QQ passes its existing context;
Dashboard passes its actual cleaned group/user scope with no Bot/event,
`is_admin=False`, and `public_information_only=True`. Contextless integrations
remain public-only. Required-current-fact delegation keeps that public-only
boundary while preserving actual scope and other capability flags. No new
privileged context, policy rows, credentials or backend is introduced.
The importable `_search_news` and football `search_news` adapters share that
guarded dispatch path and keep their optional/explicit context compatibility.

The direct `web_search` handler also validates the complete shared argument
schema before backend dispatch. This protects callers outside the registry from
oversized raw queries, invalid source/freshness, bad result limits and invalid
types. Nonempty domains that normalize to empty (dots or whitespace) are rejected.
Result hostnames use the same IDNA/public-host normalization as requested domains
before exact/subdomain comparison; valid Unicode and punycode results match while
lookalike suffixes and private hosts remain rejected. Result URLs and source
metadata retain the original evidence links.

The pure `routing/search_sources.py` helper is shared by handler auto selection
and required planning. It recognizes English requests such as “search X” or
“on X”, bare X/Twitter links, Chinese social-source requests and legitimate
subdomains without interpreting an arbitrary letter x as Twitter. Explicit X
constraints take precedence over transfer/injury/breaking-news defaults.
`source=x/grok` and domain-constrained plans cannot be rewritten into the generic
`verify_recent_claim` pipeline by a preferred-tool policy. Non-strict current
facts still honor the verifier preference. Explicit X plans do not let a generic
local knowledge hit satisfy the social-source request.

Unavailable planning no longer fabricates a disabled `web_search` call. When
required verification cannot be planned or no required verification call remains
available, the service returns the existing current-information-unavailable
response before a model/backend call. Registered-but-disabled tool specs also
count as unavailable during planning. Existing TTL consumption and the shared
runtime guard for failed verification remain intact.

Sourcery's request to restore DuckDuckGo specifically for `search_news(q)` does
not apply to the authorized adapter consolidation: that would recreate the
duplicate backend the task explicitly removes. AGENTS.md and CLAUDE.md factual
tool inventories now describe canonical search and unregistered adapters;
workflow, Python compatibility, permissions and deployment instructions are
preserved. The compatibility adapter delegates to source=football, while the
Grok adapter explicitly delegates to source=grok.

New `tests/test_arteta_search_review.py` verifies real group/user dispatch,
retired-name blocks across all legacy search names until original expiry,
argument rejection before backend access, scope-preserving public delegation,
effectful override denial even with an admin flag, IDN evidence links, strict
X/subdomain routing, arbitrary-x negatives, source constraints under verifier
preferences, and no-model/no-backend required-verification failures. Existing
negative tests now record and assert forbidden calls instead of raising an
AssertionError that the handler could swallow. Adapter and route-fallback tests
assert the exact source. Historical properties now permit an explicit fail-closed
plan when only a generic verifier exists for a strict route, and verify adapter
delegation with unchanged context and observation content.

Validation on final runtime/test source:

```text
Original 370-test selection plus search_review additions and strengthened cases:
430 passed in 12.17s

search_review + Dashboard bot chat + reply optimization + chat commands:
169 passed in 7.49s

Search-surface and focused historical-property selection:
53 passed in 8.39s

Offline agent_registry registry_has_tools / phase2_read_tools / web_access_offline:
3 passed, 0 failed/skipped/manual_required
artifacts/task05-review-verifier/20261213-145037/report.json
```

All tests use isolated data and fake backends. No production deployment, live
search/QQ actions or runtime-data migration is performed. The only Dashboard
change passes scope/public-only context; renderer behavior is untouched. Task07
must preserve this scope and its stricter capability flags when replacing the
Dashboard/chat path. Task09 must preserve the QQ rollback caller's context along
with its activation/send guards. Task06 must still preserve disabled-name
expansion and original policy TTLs. The small shared `service.py` change is the
required-plan fail-closed guard and enabled/permission availability check.
Final SHA, exact commands, AST validation and pending review state are recorded
in the ignored coordinator `result-05.json` artifact.
# PR9 closeout

Domain filtering preserves the selected football pipeline, including local
source leads; returned URLs still pass the same domain/public-host checks.
The non-current-information legacy loop now consumes an existing policy TTL
once in `finally`, including provider failures and early final answers, with
policy I/O off the event loop. Current-information delegation remains owned by
the shared Agent runtime and is not double-counted. Tests assert exact source
arguments and original two-turn expiry on both successful and failed requests.
Main `466240b` is integrated: transactional policy storage comes from its
authoritative SQLite store, retaining search/science alias expansion and PR3's
write-through evidence validation. No parallel policy backend is introduced.

## Live unresolved-thread audit (2026-12-15)

The snapshot contains six unresolved threads, including outdated threads. These
are author evidence classifications, not bot approval or thread resolution.

| Thread | Classification | Final evidence |
| --- | --- | --- |
| PRRT_kwDOSXiLvM7Da4cD / PRRT_kwDOSXiLvM7DyxJA | Fixed | SQLite `BEGIN IMMEDIATE` serializes TTL consumption; `test_retired_search_turns_are_atomic_without_explicit_sqlite_setting` consumes eight concurrent turns with the explicit DB setting absent. |
| PRRT_kwDOSXiLvM7DyxIr | Fixed | `test_domain_scoped_football_preserves_source_pipeline` checks selected football source survives a domain constraint. |
| PRRT_kwDOSXiLvM7DyxI5 | Fixed | `test_legacy_loop_consumes_original_policy_ttl_once_on_return_or_failure` covers success and provider failure; importing the real service before router monkeypatching prevents isolated-suite contamination. |
| PRRT_kwDOSXiLvM7DyxJK | Fixed | Search-surface assertions include the canonical source argument; required current-fact routing remains fail closed. |
| PRRT_kwDOSXiLvM7DyxJQ | Fixed | Active `chat-llm.md`, overview and science guides use `web_search`; old names are documented only as unregistered compatibility adapters. |

Sourcery quota is exhausted: a skipped exact-head check is not a substantive
review. No additional review request is made while that condition persists.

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
- `generic` and `football` use the existing source-lead/GrokSearch pipeline and
  bounded Bing, DuckDuckGo, Jina and optional DDGS fallback. Football source
  leads retain their existing entity-aware behavior.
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

# Task 11: Cream rendering with one safe fallback

## Design review and scope

- Neighboring features: normal chat, `/算法` replies, existing tactical-board compatibility callers, Agent render tool, help/daily/weekly images, and player ranking charts all reach the render module. Keep each public function callable while converging duplicate reply layouts.
- Failure boundary: HTML rendering remains primary for every standard chat response. On any primary rendering exception, synchronously render via Pillow on the existing executor; the fallback must not call Playwright or Matplotlib. Preserve the existing one-image send contract.
- Format behavior: retain reply bubble transparency, Cream colors/stickers, Markdown text, formula/code/table text in fallback, supported red/blue/custom colors, bold, large and scaled spans. Complex TeX highlighting/Markdown tables are best effort in PIL, not a duplicate Markdown/browser engine.
- Active neighboring capability: `favorability_bar_chart()` has live ranking call sites; preserve its appearance and lazy-load Matplotlib only on chart rendering.
- Retired chain: `arteta_cmath.generate_math_board()` has no active consumer; keep a pure, lazy compatibility adapter while removing its NoneBot/driver and native-LaTeX side effects. `text_to_tactical_board()` remains an API adapter to the canonical Cream PIL renderer.
- Scope exclusion: no new persisted preference/configuration, QQ permissions, Agent tool exposure, dashboard behavior, dependencies, ECS changes, or user-data migration. Agent safe-write policy and dashboard simulation capabilities remain unchanged.

## Implementation

`send_agent_answer_message()` and `/算法` now both use Cream HTML as the primary renderer, including short/plain replies, and delegate any primary-render failure to `text_to_reply_bubble()` on the executor. The PIL function preserves nested style boundaries instead of discarding all markup; Markdown code fences delimit but do not remove code, formula syntax and table separators remain visible, unsupported raw HTML is escaped, named/hex colors remain validated, and scale is clamped to prevent accidental oversized allocations. The transparent rounded Cream card, optional sticker, sizing and PNG compression stay intact.

`text_to_tactical_board()` remains for old callers but delegates to the one Cream PIL implementation. `arteta_cmath` no longer imports NoneBot, reads driver config, loads matplotlib at import, enables global `usetex`, or shells out to TeX/CJK; its old `generate_math_board()` entry delegates to the same adapter.

Matplotlib imports are lazy inside the still-used ranking chart function, separating optional chart work from chat/render imports without removing leaderboard support. The HTML template/vendor assets remain the primary path for full KaTeX, Markdown tables and highlighted code. Styles are normalized with `HTMLParser` and rendered as escaped text plus validated style spans, protecting raw HTML/event attributes.

## Tests and risks

New/updated tests exercise forced primary failure through the chat helper, real Pillow fallback output without starting Playwright, transparent corners, valid PNG/size, supported inline/class/CSS styles, formula and code preservation, PNG tactical compatibility, pure legacy math delegation, ranking chart generation, and import-time absence of matplotlib. Existing rendered HTML tests continue checking local assets and KaTeX/marked/highlight.js setup. Memory-import fixture rendering stubs return realistic bytes and expose every imported render symbol, repairing the unrelated baseline `None` stub/import failures rather than weakening the cases.

The fallback remains a plain text renderer rather than TeX/Markdown engine: long expressions, table alignment and syntax highlighting are degraded but content remains readable. Colorless monochrome emoji rendering depends on Pillow's installed fonts; unlike the old tactical board, the safe fallback no longer has a Pilmoji network-backed emoji dependency. Existing unrelated historical witness regressions, if any, are not rewritten here.

## Verification

```text
python -m pytest tests/test_arteta_render.py tests/test_arteta_memory.py -q
python -m pytest tests/test_arteta_render.py tests/test_arteta_memory.py -q
python -m pytest tests/test_chat_historical_properties.py::test_algorithm_finished_exception_is_never_replied_to_again tests/test_chat_historical_properties.py::test_algorithm_reply_preserves_quoted_context_and_long_term_memory -q
python -m pytest tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image -q
```

The task's independent `result-11.json` handoff records the exact final commands and observed results.

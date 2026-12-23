# Task 11: Cream rendering and safe delivery

This document describes the final renderer contract and its operational limits.
The chronological review ledger remains in the task coordination artifacts; this
guide is intentionally limited to implementation and verification.

## Rendering contract

`plugins/arteta_render.py` owns the canonical Cream renderer:

Dashboard reply previews call the same renderer. See the
[Playwright setup](../ops/server-setup.md#playwright-chromium-安装) to enable
the HTML path on a fresh installation.

Daily summaries and Dashboard member counts recognize recorded assistant
IDs and the historical `arteta_bot` sentinel. On connection, each bot records
its current ID before receiving messages; queries then exclude its historical
rows as well. If an earlier deployment used another account that will no longer
connect, recover its verified ID from deployment records and add it to
`daily_assistant_ids`.

1. Markdown and supported inline/block HTML are rendered through the Cream
   template and the shared Playwright browser.
2. If primary rendering is unavailable or fails, the Cream PIL renderer is used.
3. PIL and Dashboard previews are bounded and return omitted text explicitly;
   callers must deliver that continuation or report incomplete delivery.

The legacy `text_to_tactical_board()` and byte-returning bubble helpers remain
compatibility previews. New delivery paths use the result-bearing async renderer
and the shared delivery helpers so fallback content is not silently lost.
`plugins/arteta_cmath.py` remains a lightweight adapter and does not initialize
NoneBot, Matplotlib, or Playwright at import time.

### Content and style preservation

- The template escapes formula payloads before reinserting them at the safe
  placeholder boundary. Code literals, bracket style tags, tables, links,
  supported colors/emphasis, transparency, and inline math are covered by
  parser/rendering tests.
- Unsupported formatting is normalized conservatively for PIL; unsupported
  glyphs and clipped or oversized content are reported as omissions, not
  treated as a complete image.
- PIL fallback input is capped at 12,000 characters and image height at 4,096
  pixels. Reply images are capped at 512,000 bytes. Omitted original text is
  retained for bounded text delivery.
- Ranking charts use a local Matplotlib `rc_context` with `text.usetex=False`;
  host configuration is restored after rendering.

### Browser and network safety

- The renderer keeps one shared browser behind a lifecycle lock. Startup,
  browser close, and Playwright stop are bounded and serialized. If cleanup is
  unconfirmed, acquisition fails closed and does not launch a second instance.
- Page requests are restricted to the renderer's required local/vendor and
  inline data resources. Arbitrary Markdown images, including loopback/private
  network URLs, cannot cause browser-side requests. JavaScript and service
  workers are not enabled for reply rendering.
- HTML image dimensions and screenshot bytes are bounded before delivery.

## Delivery and persistence

`plugins/arteta_reply_delivery.py` is the shared bounded sender. It sends an
image separately from any text continuation, chunks text to at most 1,600 UTF-8
bytes per part, and rechecks the caller's send predicate before each side
effect. Definite platform rejection may use permitted text recovery; ambiguous
transport outcomes are never replayed as though definitely rejected. Exactly-
once delivery cannot be guaranteed when the platform's acceptance outcome is
ambiguous.

Continuation artifacts are UTF-8, request/group/user scoped, capacity bounded,
and stored with owner-only permissions where POSIX modes apply. Current limits
are 1 MiB per artifact, 8 MiB/64 files globally, and 2 MiB/16 files per user.
Cross-process admission and consumer leases use the existing artifact-root
locking; cleanup only removes trusted, producer-owned artifacts. On Windows,
private file modes are not an ACL boundary, so the artifact root must inherit a
private account ACL.

Chat history and memory persist only accepted content. Group memory follows a
successful group-history write; private conversations can persist an accepted
main reply in user scope despite the expected absence of a group-history row.
Continuation text is included only when it was actually delivered. Incomplete,
cancelled, or rejected sends retire their request-scoped registrations without
claiming undelivered text as history or memory.

Dashboard fallback responses expose the preview and its continuation separately
in the transcript. Legacy byte-only helpers intentionally remain bounded
previews; active command, report, and tool senders use the continuation-aware
path.

## Verification

The final focused suite for Task 11 and its adjacent delivery/history/security
callers:

```powershell
python -m pytest tests/test_arteta_render.py tests/test_render_link_review.py tests/test_render_delivery_followup.py tests/test_render_current_review.py tests/test_render_snapshot_followup.py tests/test_render_process_review.py tests/test_render_final_review.py tests/test_render_review_fixes.py tests/test_render_integration_review.py tests/test_reply_delivery.py tests/test_chat_historical_properties.py tests/test_arteta_chat_commands.py tests/test_arteta_memory.py tests/test_recent_group_context.py tests/test_arteta_agent_web_security.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_tool_result_protocol.py tests/test_arteta_agent_routing.py tests/test_arteta_help.py tests/dashboard/test_bot_chat.py tests/dashboard/test_sqlite_service.py -q -ra
```

Result after integrating origin/main at `466240b`: **682 passed, 2 skipped**.
The integration retains the shared Cream sender and accepted-content history
flow while leaving the retired per-chat `刷新情报` entry point removed. Added
regressions cover external snapshot mounts, assistant-ID backfill before
Dashboard membership reads, complete text recovery after explicit image
rejection, deterministic same-second summary ordering, and the unchanged PR5
rendering/delivery boundaries. The merged football-sync documentation test
checks the command details in the canonical user docs and checks that README
links those docs rather than duplicating their full command inventory. The
cross-midnight daily-report partial-send regression also passes independently:

```powershell
python -m pytest tests/test_reply_delivery.py::test_daily_report_partial_send_never_replays_body -q
```

Result: **6 passed**. The integration additionally runs all football-sync and
football-news tests: **375 passed**. The full-PR Python 3.8 grammar/annotation
audit covers 44 Python files using host Python 3.10; native Python 3.8
execution is not claimed.
`py_compile` and `git diff --check` pass. The Dashboard frontend build was not
available in this checkout because Vite dependencies are absent. Offline render
verification uses local stubs; Chromium-dependent browser execution is skipped
when Chromium is unavailable. No live QQ send, deployment, or runtime-data
mutation is part of verification.

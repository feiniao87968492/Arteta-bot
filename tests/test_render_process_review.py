import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from plugins import arteta_render
from plugins.arteta_agent.response import artifacts
from plugins.arteta_agent.tools import link_analysis


@pytest.mark.parametrize("limit", ["files", "bytes"])
def test_continuation_admission_is_locked_across_real_processes(tmp_path, monkeypatch, limit):
    root = tmp_path / "shared-artifacts"
    script = """
import json,sys
from types import SimpleNamespace
from plugins.arteta_agent.response import artifacts
root,limit=sys.argv[1:]
if limit == 'files':
    artifacts.MAX_RENDER_CONTINUATION_FILES=1
else:
    artifacts.MAX_RENDER_CONTINUATION_STORAGE_BYTES=4
ctx=SimpleNamespace(group_id='other',user_id='child',request_id='child',extra={})
try:
    path=artifacts.write_render_text_artifact(ctx,'four',root)
except OSError as error:
    print(json.dumps({'error':str(error)}))
else:
    print(json.dumps({'path':path}))
"""

    def child_write():
        completed = subprocess.run(
            [sys.executable, "-c", script, str(root), limit],
            text=True, capture_output=True, check=True, timeout=15,
        )
        return json.loads(completed.stdout)

    with artifacts._continuation_storage_lock(root):
        assert "storage busy" in child_write()["error"]
        assert list(root.glob("*.txt")) == []
    if limit == "files":
        monkeypatch.setattr(artifacts, "MAX_RENDER_CONTINUATION_FILES", 1)
    else:
        monkeypatch.setattr(artifacts, "MAX_RENDER_CONTINUATION_STORAGE_BYTES", 4)
    ctx = SimpleNamespace(group_id="group", user_id="parent", request_id="parent", extra={})
    path = Path(artifacts.write_render_text_artifact(ctx, "four", root))
    assert "capacity" in child_write()["error"]
    assert list(root.glob("*.txt")) == [path]
    assert path.read_text(encoding="utf-8") == "four"
    artifacts.release_render_text_artifact(ctx, path)
    assert "path" in child_write()
    assert sum(item.stat().st_size for item in root.glob("*.txt")) == 4


def test_active_continuation_lease_is_honored_across_processes(tmp_path, monkeypatch):
    root = tmp_path / "shared-artifacts"
    ctx = SimpleNamespace(group_id="group", user_id="parent", request_id="parent", extra={})
    path = Path(artifacts.write_render_text_artifact(ctx, "body", root))
    assert artifacts.activate_render_text_artifact(ctx, path) == path.resolve()

    old = time.time() - artifacts.RENDER_CONTINUATION_RETENTION_SECONDS - 1
    os.utime(path, (old, old))

    script = """
import sys
from types import SimpleNamespace
from plugins.arteta_agent.response import artifacts
root=sys.argv[1]
artifacts.MAX_RENDER_CONTINUATION_FILES=1
ctx=SimpleNamespace(group_id='child',user_id='child',request_id='child',extra={})
try:
    artifacts.write_render_text_artifact(ctx, 'new', root)
except OSError as error:
    print(str(error))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(root)],
        text=True, capture_output=True, check=True, timeout=15,
    )
    assert "capacity" in completed.stdout
    assert path.exists()

    artifacts.release_render_text_artifact(ctx, path)
    assert not path.exists()


def test_snapshot_subresource_timeout_is_observable_without_sensitive_message(monkeypatch, caplog):
    root = "https://public.example/article"
    resource = "https://public.example/style.css?secret=do-not-log"
    fetched = {"url": root, "text": "<html>snapshot</html>", "content_type": "text/html"}
    page, browser = AsyncMock(), AsyncMock()
    browser.new_page.return_value = page
    page.screenshot.return_value = b"snapshot png"
    routes = []

    async def navigate(url, **arguments):
        handler = page.route.call_args.args[1]
        for target in (root, resource):
            route = AsyncMock()
            route.request.url = target
            route.request.method = "GET"
            await handler(route)
            routes.append(route)

    page.goto.side_effect = navigate
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", AsyncMock(side_effect=httpx.ReadTimeout("sensitive provider token")))
    monkeypatch.setattr(link_analysis.asyncio, "sleep", AsyncMock())
    with caplog.at_level(logging.WARNING, logger=link_analysis.__name__):
        result = asyncio.run(link_analysis._capture_page_screenshot(root, fetched=fetched))
    assert result == b"snapshot png"
    routes[0].fulfill.assert_awaited_once()
    routes[1].abort.assert_awaited_once()
    assert "Link snapshot resource fetch failed: ReadTimeout" in caplog.text
    assert "do-not-log" not in caplog.text and "sensitive provider token" not in caplog.text
    page.close.assert_awaited_once()

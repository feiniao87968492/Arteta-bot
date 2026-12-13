import asyncio
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from plugins.arteta_agent.response import artifacts
from plugins.arteta_agent.tools import image, link_analysis


def test_same_millisecond_snapshots_use_unique_exclusive_files(tmp_path, monkeypatch):
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(link_analysis.time, "time", lambda: 1234.567)

    first = link_analysis._write_snapshot({"text": "first"}, "https://one.example")
    second = link_analysis._write_snapshot({"text": "second"}, "https://two.example")

    assert first != second
    assert json.loads(Path(first).read_text(encoding="utf-8"))["text"] == "first"
    assert json.loads(Path(second).read_text(encoding="utf-8"))["text"] == "second"


def test_external_link_snapshot_mount_does_not_abort_continuation_quota_scan(tmp_path):
    root = tmp_path / "agent_tools"
    root.mkdir()
    mount = tmp_path / "mounted-snapshots"
    mount.mkdir()
    try:
        (root / "link_snapshots").symlink_to(mount, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip("symlink creation is unavailable: {0}".format(exc))
    (mount / ("render_continuation_" + "a" * 32 + ".txt")).write_text("existing", encoding="utf-8")
    context = SimpleNamespace(group_id="group", user_id="new-user", request_id="request", extra={})

    created = artifacts.write_render_text_artifact(context, "new continuation", str(root))

    assert Path(created).read_text(encoding="utf-8") == "new continuation"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced on Windows")
def test_render_and_generated_image_artifacts_use_private_modes(tmp_path, monkeypatch):
    root = tmp_path / "agent_tools"
    context = SimpleNamespace(group_id="group", user_id="private-user", request_id="request", extra={})
    continuation = artifacts.write_render_text_artifact(context, "private continuation", str(root))
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(continuation).stat().st_mode) == 0o600

    monkeypatch.setattr(image, "ARTIFACT_DIR", str(root))
    generated = image._write_image(b"private image")
    assert stat.S_IMODE(Path(generated).stat().st_mode) == 0o600

    snapshot_root = tmp_path / "link_snapshots"
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(snapshot_root))
    snapshot = link_analysis._write_snapshot({"text": "private page"}, "https://public.example")
    assert stat.S_IMODE(snapshot_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(snapshot).stat().st_mode) == 0o600


def test_release_registered_unmanaged_continuation_is_safe(tmp_path):
    root = tmp_path / "agent_tools"
    context = SimpleNamespace(group_id="group", user_id="private-user", request_id="request", extra={})
    continuation = artifacts.write_render_text_artifact(context, "private continuation", str(root))
    context.extra.pop("managed_render_text_artifacts")

    artifacts.release_render_text_artifact(context, continuation)

    assert not Path(continuation).exists()


def test_failed_snapshot_image_removes_its_json_snapshot(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(link_analysis.web_access, "_fetch_url", lambda url: asyncio.sleep(0, result={"final_url": url, "text": "body"}))
    monkeypatch.setattr(link_analysis.web_access, "_parse_page", lambda url, text: {"url": url, "text": text})
    monkeypatch.setattr(link_analysis, "_write_snapshot", lambda page, url: str(snapshot))

    async def fail_image(*args, **kwargs):
        raise OSError("continuation capacity")

    monkeypatch.setattr(link_analysis, "_write_snapshot_image", fail_image)

    with pytest.raises(OSError, match="continuation capacity"):
        asyncio.run(link_analysis._analyze_one("https://public.example", 1, 1))

    assert not snapshot.exists()


def test_snapshot_screenshot_degradation_logs_exception_type_only(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(link_analysis, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))

    async def fail_screenshot(*args, **kwargs):
        raise RuntimeError("https://private.example/credential?token=secret")

    async def text_fallback(page, source_url, ctx=None):
        return "fallback.png"

    monkeypatch.setattr(link_analysis, "_capture_page_screenshot", fail_screenshot)
    monkeypatch.setattr(link_analysis, "_write_text_snapshot_image", text_fallback)

    with caplog.at_level("WARNING", logger=link_analysis.__name__):
        result = asyncio.run(link_analysis._write_snapshot_image(
            {"text": "page"}, "https://public.example/article",
        ))

    assert result == "fallback.png"
    assert "RuntimeError" in caplog.text
    assert "private.example" not in caplog.text
    assert "secret" not in caplog.text

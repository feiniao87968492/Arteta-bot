import ast
from pathlib import Path

from plugins.arteta_agent.response import artifacts


def qq_helpers():
    path = Path(__file__).resolve().parents[1] / "plugins" / "arteta_chat.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"extract_agent_image_artifacts", "_resolve_agent_image_artifact"}
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    import re
    from typing import Optional

    namespace = {"Path": Path, "Optional": Optional,
                 "_AGENT_IMAGE_ARTIFACT_RE": re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage):\s*([^\]]+)\]")}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def test_qq_consumes_absolute_and_legacy_markers_from_shared_root(tmp_path, monkeypatch):
    root = tmp_path / "configured" / "images"
    monkeypatch.setattr(artifacts, "AGENT_ARTIFACT_DIR", root)
    path = artifacts.publish_artifact(root, "render", b"\x89PNG\r\n\x1a\ncontent")
    helper = qq_helpers()
    monkeypatch.chdir(tmp_path)
    for marker_path in (path, "artifacts/agent_tools/" + Path(path).name):
        text = "[RenderedImage: {}]".format(marker_path)
        assert helper["extract_agent_image_artifacts"](text) == [marker_path]
        assert helper["_resolve_agent_image_artifact"](marker_path) == Path(path)
    for unsafe in (str(tmp_path / "private.png"), "artifacts/agent_tools/../private.png", str(root / "bad.txt")):
        assert helper["extract_agent_image_artifacts"]("[RenderedImage: {}]".format(unsafe)) == []
        assert helper["_resolve_agent_image_artifact"](unsafe) is None


def test_artifact_resolver_rejects_link_escape_and_oversize(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    external = tmp_path / "secret.png"
    external.write_bytes(b"secret")
    try:
        (root / "link.png").symlink_to(external)
    except OSError:
        pass
    else:
        assert artifacts.resolve_image_artifact(root / "link.png", root=root) is None
    monkeypatch.setattr(artifacts, "MAX_IMAGE_ARTIFACT_BYTES", 4)
    path = artifacts.publish_artifact(root, "large", b"12345")
    assert artifacts.resolve_image_artifact(path, root=root) is None

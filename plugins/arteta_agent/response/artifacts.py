import re
from pathlib import Path
from typing import List
from uuid import uuid4


AGENT_ARTIFACT_DIR = Path(__file__).resolve().parents[3] / "artifacts" / "agent_tools"
MAX_IMAGE_ARTIFACT_BYTES = 8 * 1024 * 1024


def publish_artifact(directory, prefix: str, content: bytes, suffix: str = ".png") -> str:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (prefix + "_" + uuid4().hex + suffix)
    with path.open("xb") as output:
        output.write(content)
    return str(path)


ARTIFACT_MARKER_RE = re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage):\s*[^\]]+\]")
LEGACY_ARTIFACT_TOOL_NAMES = {
    "render_markdown_to_image",
    "render_text_to_tactical_board",
    "generate_image",
}


def extract_artifact_markers(text: str) -> List[str]:
    markers = []
    seen = set()
    for match in ARTIFACT_MARKER_RE.finditer(str(text or "")):
        marker = match.group(0)
        if marker not in seen:
            markers.append(marker)
            seen.add(marker)
    return markers


def legacy_artifacts_for_tool(tool_name: str, content: str) -> List[str]:
    if tool_name not in LEGACY_ARTIFACT_TOOL_NAMES:
        return []
    return extract_artifact_markers(content)

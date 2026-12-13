import re
from pathlib import Path
from typing import List


ARTIFACT_MARKER_RE = re.compile(r"\[(?:RenderedImage|GeneratedImage|LinkSnapshotImage|TextArtifact):\s*[^\]]+\]")
TEXT_ARTIFACT_RE = re.compile(r"\[TextArtifact:\s*([^\]]+)\]")
LEGACY_ARTIFACT_TOOL_NAMES = {
    "render_markdown_to_image",
    "render_text_to_tactical_board",
    "generate_image",
    "analyze_links",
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


def register_render_text_artifact(ctx, path, root):
    if ctx is None:
        raise ValueError("render text artifacts require a request context")
    resolved = Path(path).resolve()
    resolved.relative_to(Path(root).resolve())
    ctx.extra.setdefault("render_text_artifacts", {})[str(resolved)] = (
        str(ctx.group_id), str(ctx.user_id), str(ctx.request_id),
    )


def resolve_render_text_artifact(ctx, path):
    if ctx is None:
        return None
    try:
        candidate = Path(path).resolve()
        candidate.relative_to((Path.cwd() / "artifacts" / "agent_tools").resolve())
        scope = (str(ctx.group_id), str(ctx.user_id), str(ctx.request_id))
        if ctx.extra.get("render_text_artifacts", {}).get(str(candidate)) != scope:
            return None
        if candidate.suffix != ".txt" or not candidate.is_file():
            return None
        return candidate
    except (OSError, ValueError, RuntimeError):
        return None


def extract_render_text_artifacts(text):
    return list(dict.fromkeys(match.group(1).strip() for match in TEXT_ARTIFACT_RE.finditer(str(text or ""))))


def strip_render_text_artifacts(text):
    return TEXT_ARTIFACT_RE.sub("", str(text or "")).strip()

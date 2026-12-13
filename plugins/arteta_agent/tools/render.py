import asyncio
import logging
import os
import uuid
from dataclasses import replace

from ..context import ToolContext
from ..registry import ToolSpec, ensure_tool
from ..response.artifacts import (
    create_private_artifact_file, ensure_private_artifact_directory,
    register_image_artifact, release_render_text_artifact, resolve_image_artifact,
    validate_render_continuation, write_render_text_artifact,
)


ARTIFACT_DIR = os.path.join("artifacts", "agent_tools")
logger = logging.getLogger(__name__)


def _get_arteta_render():
    from plugins import arteta_render

    return arteta_render


def _write_artifact(prefix: str, content: bytes, extension: str = "png") -> str:
    directory = ensure_private_artifact_directory(ARTIFACT_DIR)
    filename = "{0}_{1}.{2}".format(prefix, uuid.uuid4().hex, extension)
    path = directory / filename
    with create_private_artifact_file(path) as fh:
        fh.write(content)
    return str(path)


async def render_markdown_to_image(ctx: ToolContext, markdown: str) -> str:
    text = str(markdown or "").strip()
    if not text:
        return "请提供要渲染的 Markdown 文本。"
    try:
        validate_render_continuation(text)
    except ValueError:
        return "[RenderContinuationLimit] 文本超过 1 MiB，请拆分后重试；未创建图片或续篇。"
    renderer = _get_arteta_render()
    image_bytes, continuation = await renderer.render_cream_reply(text)
    path = _write_artifact("render_markdown", image_bytes)
    return _artifact_result(ctx, path, continuation, text)


def _artifact_result(ctx, image_path, continuation, recovery_text):
    result = "[RenderedImage: {0}]".format(image_path)
    text_path = None
    if continuation is not None:
        try:
            text_path = write_render_text_artifact(ctx, continuation, ARTIFACT_DIR)
        except (OSError, ValueError):
            os.remove(image_path)
            return "[RenderContinuationUnavailable] 完整续篇未保存，未返回预览；请拆分文本或稍后重试。"
        result += "\n完整文本续篇：[TextArtifact: {0}]".format(text_path)
    register_image_artifact(
        ctx, image_path, ARTIFACT_DIR, recovery_text=recovery_text,
        recovery_artifact=text_path,
    )
    return result


def render_text_to_tactical_board(ctx: ToolContext, text: str) -> str:
    body = str(text or "").strip()
    if not body:
        return "请提供要渲染的文本。"
    try:
        validate_render_continuation(body)
    except ValueError:
        return "[RenderContinuationLimit] 文本超过 1 MiB，请拆分后重试；未创建图片或续篇。"
    image_bytes, continuation = _get_arteta_render().render_reply_bubble_fallback(body)
    path = _write_artifact("tactical_board", image_bytes)
    return _artifact_result(ctx, path, continuation, body)


async def _render_text_to_tactical_board_async(ctx: ToolContext, text: str) -> str:
    worker_ctx = replace(ctx, extra={})
    worker = asyncio.get_running_loop().run_in_executor(None, render_text_to_tactical_board, worker_ctx, text)

    def retire(done):
        try:
            done.result()
        except Exception:
            pass
        for path in list(worker_ctx.extra.get("managed_render_text_artifacts", {})):
            try:
                release_render_text_artifact(worker_ctx, path)
            except OSError as error:
                logger.warning("Abandoned tactical continuation cleanup failed: %s", type(error).__name__)
        for path in list(worker_ctx.extra.get("image_artifacts", {})):
            try:
                resolved = resolve_image_artifact(worker_ctx, path)
                if resolved is not None:
                    resolved.unlink()
            except OSError as error:
                logger.warning("Abandoned tactical image cleanup failed: %s", type(error).__name__)

    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.add_done_callback(retire)
        raise
    for key in ("image_artifacts", "image_recovery_artifacts", "render_text_artifacts", "managed_render_text_artifacts"):
        ctx.extra.setdefault(key, {}).update(worker_ctx.extra.get(key, {}))
    return result


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="render_markdown_to_image",
        description="把 Markdown/公式/代码文本渲染为本地 PNG artifact，返回 [RenderedImage: path]，不直接发送 QQ 消息。",
        parameters={
            "type": "object",
            "properties": {"markdown": {"type": "string", "description": "要渲染的 Markdown 文本"}},
            "required": ["markdown"],
        },
        handler=render_markdown_to_image,
        permission="safe_write",
        category="render",
        timeout_seconds=40.0,
    ))
    ensure_tool(ToolSpec(
        name="render_text_to_tactical_board",
        description="将普通文本渲染为 Cream 风格本地 PNG 图片（保留旧战术板工具名），返回 [RenderedImage: path]。",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string", "description": "要渲染的文本"}},
            "required": ["text"],
        },
        handler=_render_text_to_tactical_board_async,
        permission="safe_write",
        category="render",
        timeout_seconds=20.0,
    ))

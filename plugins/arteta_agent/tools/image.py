import base64
import json

from ..context import ToolContext
from ..capabilities import simulation_write_allowed
from ..providers.http_client import get_shared_async_client
from ..registry import ToolSpec, ensure_tool
from ..response.artifacts import AGENT_ARTIFACT_DIR, MAX_IMAGE_ARTIFACT_BYTES, publish_artifact
from .web.fetch import _read_limited_response, fetch_public_download


ARTIFACT_DIR = str(AGENT_ARTIFACT_DIR)
MAX_GENERATED_IMAGE_BYTES = MAX_IMAGE_ARTIFACT_BYTES
MAX_ENCODED_IMAGE_BYTES = ((MAX_GENERATED_IMAGE_BYTES + 2) // 3) * 4
MAX_GENERATION_RESPONSE_BYTES = MAX_ENCODED_IMAGE_BYTES + 64 * 1024


def _http_client():
    return get_shared_async_client()


def _get_arteta_image():
    from plugins import arteta_image

    return arteta_image


def _get_arteta_chat():
    from plugins import arteta_chat

    return arteta_chat


async def _request_generated_image(prompt: str, size: str = "1024x1024", config=None) -> bytes:
    arteta_image = config or _get_arteta_image()
    client = _http_client()
    async with client.stream(
        "POST",
        "{0}/v1/images/generations".format(arteta_image.IMAGE_API_URL),
        headers={"Authorization": "Bearer {0}".format(arteta_image.IMAGE_API_KEY)},
        json={
            "model": arteta_image.IMAGE_MODEL,
            "prompt": prompt,
            "n": 1,
            "size": size,
        },
        timeout=180.0,
    ) as response:
        response.raise_for_status()
        payload = await _read_limited_response(response, MAX_GENERATION_RESPONSE_BYTES + 1)
    if len(payload) > MAX_GENERATION_RESPONSE_BYTES:
        raise ValueError("Image provider response exceeds the size limit.")
    item = json.loads(payload)["data"][0]
    if "b64_json" in item:
        encoded = item["b64_json"]
        if not isinstance(encoded, str) or len(encoded) > MAX_ENCODED_IMAGE_BYTES:
            raise ValueError("Encoded image exceeds the size limit or is invalid.")
        content = base64.b64decode(encoded, validate=True)
    elif "url" in item:
        download = await fetch_public_download(
            item["url"], {"Accept": "image/*"}, 180.0, MAX_GENERATED_IMAGE_BYTES + 1,
        )
        content = download["content"]
    else:
        raise ValueError("Image provider response did not include b64_json or url.")
    if not content or len(content) > MAX_GENERATED_IMAGE_BYTES:
        raise ValueError("Generated image exceeds the size limit or is empty.")
    return content


def _write_image(content: bytes) -> str:
    return publish_artifact(ARTIFACT_DIR, "generated_image", content)


async def generate_image(ctx: ToolContext, prompt: str, size: str = "1024x1024") -> str:
    if not simulation_write_allowed(ctx, "generate_image"):
        return "[PermissionDenied] Image generation is unavailable in this simulation."
    # Generation is safe_write because it creates a local artifact only; it
    # does not send the image to QQ directly.
    text = str(prompt or "").strip()
    if not text:
        return "请提供图片生成提示词。"
    config = ctx.services.get("image_config")
    if ctx.capabilities is not None and config is None:
        return "[ToolError] Image generation service is unavailable."
    if config is None:
        content = await _request_generated_image(text, size=size or "1024x1024")
    else:
        content = await _request_generated_image(text, size=size or "1024x1024", config=config)
    path = _write_image(content)
    return "[GeneratedImage: {0}]".format(path)


async def analyze_image(ctx: ToolContext, image_index: int = 0) -> str:
    # Image understanding is a registry tool so it appears in Agent Trace
    # instead of being hidden in chat pre-processing.
    descriptions = ctx.services.get("image_descriptions")
    if descriptions is not None:
        index = int(image_index or 0)
        if index < 0 or index >= len(descriptions):
            return "图片序号超出范围。"
        return str(descriptions[index])
    if ctx.capabilities is not None:
        return ctx.image_analysis or "当前消息没有可识别的图片。"
    urls = list((ctx.extra or {}).get("image_urls") or [])
    if not urls:
        if ctx.image_analysis:
            return ctx.image_analysis
        return "当前消息没有可识别的图片。"
    try:
        index = int(image_index or 0)
    except (TypeError, ValueError):
        index = 0
    if index < 0 or index >= len(urls):
        return "图片序号超出范围，当前共有 {0} 张图片。".format(len(urls))
    desc = await _get_arteta_chat().analyze_image(str(urls[index]))
    return "图片 {0}/{1}：{2}".format(index + 1, len(urls), desc)


def register_tools() -> None:
    # analyze_image is registered separately from generate_image so image
    # recognition remains safe_read and visible in Agent Trace.
    ensure_tool(ToolSpec(
        name="analyze_image",
        description="识别当前消息中的图片内容。默认分析第 1 张图片，返回文字描述，不直接发送 QQ 消息。",
        parameters={
            "type": "object",
            "properties": {
                "image_index": {"type": "integer", "description": "从 0 开始的图片序号", "default": 0},
            },
            "required": [],
        },
        handler=analyze_image,
        permission="safe_read",
        category="image",
        timeout_seconds=80.0,
    ))
    ensure_tool(ToolSpec(
        name="generate_image",
        description="根据提示词生成图片并保存为本地 PNG artifact，返回 [GeneratedImage: path]，不直接发送 QQ 消息。",
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "图片生成提示词"},
                "size": {"type": "string", "description": "图片尺寸", "default": "1024x1024"},
            },
            "required": ["prompt"],
        },
        handler=generate_image,
        permission="safe_write",
        category="image",
        timeout_seconds=190.0,
    ))

import asyncio
import json
import logging
import os
import re
import time
import uuid
import httpx
from pathlib import Path
from typing import List
from urllib.parse import urlparse

from ..context import ToolContext
from ..registry import ToolSpec, ensure_tool
from ..result import ToolResult, TOOL_STATUS_OK, TOOL_STATUS_ERROR, TOOL_STATUS_TIMEOUT
from ..response.artifacts import (
    agent_artifact_root,
    continuation_owner_key,
    create_private_artifact_file,
    ensure_private_artifact_directory,
    register_image_artifact,
    write_render_text_artifact,
)
from . import web_access


logger = logging.getLogger(__name__)
SNAPSHOT_DIR = str(agent_artifact_root() / "link_snapshots")
MAX_LINKS = 3
MAX_SNAPSHOT_TEXT_CHARS = 6000
DOCUMENT_EXTENSIONS = (".pdf", ".docx")
SNAPSHOT_VIEWPORT = {"width": 1365, "height": 900}
SNAPSHOT_CSP = "default-src 'none'; img-src http: https:; style-src http: https: 'unsafe-inline'; font-src http: https:; base-uri 'none'"


URL_RE = re.compile(r"https?://[^\s<>'\"\]\)）}]+", re.I)


def _clean_url(url: str) -> str:
    return str(url or "").strip().rstrip(".,;:!?，。！？、")


def extract_urls(text: str) -> List[str]:
    urls = []
    seen = set()
    for match in URL_RE.finditer(str(text or "")):
        url = _clean_url(match.group(0))
        if web_access._safe_url(url) and url not in seen:
            urls.append(url)
            seen.add(url)
    return urls


def _context_urls(ctx: ToolContext) -> List[str]:
    values = [
        getattr(ctx, "raw_message", ""),
        getattr(ctx, "reply_text", ""),
    ]
    extra = getattr(ctx, "extra", {}) or {}
    for key in ("detected_urls", "link_urls"):
        if isinstance(extra.get(key), list):
            values.extend(str(item) for item in extra.get(key))
    return extract_urls("\n".join(values))


def _write_snapshot(page: dict, source_url: str) -> str:
    folder = ensure_private_artifact_directory(SNAPSHOT_DIR)
    payload = {
        "url": page.get("url") or source_url,
        "source_url": source_url,
        "title": page.get("title") or "",
        "published_time": page.get("published_time") or "",
        "text": str(page.get("text") or "")[:MAX_SNAPSHOT_TEXT_CHARS],
        "created_at": int(time.time()),
    }
    path = folder / "link_snapshot_{0}_{1}.json".format(int(time.time() * 1000), uuid.uuid4().hex)
    with create_private_artifact_file(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return str(path)


def _document_type(url: str, content_type: str = "") -> str:
    path = urlparse(str(url or "")).path.lower()
    lower_type = str(content_type or "").lower()
    if path.endswith(".pdf") or "application/pdf" in lower_type:
        return "PDF"
    if path.endswith(".docx") or "wordprocessingml.document" in lower_type:
        return "DOCX"
    return ""


def _snapshot_url_key(url):
    parsed = httpx.URL(url)
    return parsed.copy_with(raw_path=parsed.raw_path, fragment=None)


async def _capture_page_screenshot(url: str, fetched=None) -> bytes:
    from plugins.arteta_render import _get_browser

    if fetched is None:
        fetched = await web_access._fetch_url(url)
    elif not any(_snapshot_url_key(url) == _snapshot_url_key(candidate)
                 for candidate in (fetched.get("url"), fetched.get("final_url")) if candidate):
        raise ValueError("snapshot root must match validated fetched URL")
    browser = await _get_browser()
    page = await browser.new_page(
        java_script_enabled=False,
        service_workers="block",
        viewport=SNAPSHOT_VIEWPORT,
        device_scale_factor=1,
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    requests = 0

    async def safe_request(route):
        nonlocal requests
        request_url = route.request.url
        requests += 1
        if requests > 20 or route.request.method != "GET" or request_url.lower().startswith("data:"):
            await route.abort()
            return
        try:
            is_root = _snapshot_url_key(request_url) == _snapshot_url_key(url)
            content = fetched if is_root else await web_access._fetch_url(request_url)
            await route.fulfill(
                body=content["text"], content_type=content.get("content_type") or "text/html",
                headers={"Content-Security-Policy": SNAPSHOT_CSP},
            )
        except Exception as error:
            logger.warning("Link snapshot resource fetch failed: %s", type(error).__name__)
            await route.abort()

    try:
        await page.route("**/*", safe_request)
        await page.goto(url, wait_until="domcontentloaded", timeout=15000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        await asyncio.sleep(0.8)
        return await page.screenshot(type="png", full_page=False)
    finally:
        await page.close()


async def _write_text_snapshot_image(page: dict, source_url: str, ctx=None) -> str:
    folder = ensure_private_artifact_directory(SNAPSHOT_DIR)
    title = page.get("title") or "(无标题)"
    url = page.get("url") or source_url
    text = web_access._clean_text(page.get("text") or "")[:2200]
    body = "\n".join([
        "链接快照",
        "标题：{0}".format(title),
        "链接：{0}".format(url),
        "摘录：{0}".format(text or "未提取到正文。"),
    ])
    from plugins.arteta_render import render_reply_bubble_fallback

    image_bytes, continuation = await asyncio.get_running_loop().run_in_executor(
        None, render_reply_bubble_fallback, body,
    )
    path = folder / "link_snapshot_{0}_{1}.png".format(continuation_owner_key(ctx), uuid.uuid4().hex)
    with create_private_artifact_file(path) as fh:
        fh.write(image_bytes)
    continuation_path = None
    if continuation is not None:
        try:
            continuation_path = write_render_text_artifact(ctx, continuation, str(folder), name=Path(path).name + ".txt")
        except (OSError, ValueError):
            os.remove(str(path))
            raise
    if ctx is not None:
        register_image_artifact(
            ctx, path, SNAPSHOT_DIR, recovery_text=body,
            recovery_artifact=continuation_path,
        )
    return str(path)


async def _write_snapshot_image(page: dict, source_url: str, ctx=None, fetched=None) -> str:
    folder = ensure_private_artifact_directory(SNAPSHOT_DIR)
    screenshot_url = (fetched.get("final_url") or fetched.get("url") or source_url) if fetched else (page.get("url") or source_url)
    try:
        image_bytes = await _capture_page_screenshot(screenshot_url, fetched=fetched)
    except Exception as exc:
        logger.warning("Link snapshot screenshot failed; using text snapshot fallback: %s", type(exc).__name__)
        return await _write_text_snapshot_image(page, source_url, ctx=ctx)
    path = folder / "link_snapshot_{0}.png".format(uuid.uuid4().hex)
    with create_private_artifact_file(path) as fh:
        fh.write(image_bytes)
    return str(path)


def _format_link_result(index: int, total: int, page: dict, source_url: str, snapshot_path: str, snapshot_image_path: str) -> str:
    def external(value):
        return str(value).replace("[", "［").replace("]", "］")

    text = external(web_access._clean_text(page.get("text") or "")[:1800])
    lines = [
        "链接 {0}/{1}".format(index, total),
        "标题：{0}".format(external(page.get("title") or "(无标题)")),
        "链接：{0}".format(external(page.get("url") or source_url)),
    ]
    if page.get("published_time"):
        lines.append("发布时间：{0}".format(external(page.get("published_time"))))
    lines.append("摘录：{0}".format(text or "未提取到正文。"))
    lines.append("快照：{0}".format(snapshot_path))
    lines.append("[LinkSnapshotImage: {0}]".format(snapshot_image_path))
    return "\n".join(lines)


async def _analyze_one(url: str, index: int, total: int, ctx=None):
    doc_type = _document_type(url)
    if doc_type:
        return TOOL_STATUS_OK, "链接 {0}/{1}\n链接：{2}\n这是 PDF/DOCX 文档链接（{3}），请调用 read_document 读取文档内容，不要按网页链接分析。".format(index, total, url, doc_type), []
    try:
        fetched = await asyncio.wait_for(web_access._fetch_url(url), timeout=12.0)
    except asyncio.TimeoutError:
        return TOOL_STATUS_TIMEOUT, "链接 {0}/{1}\n链接：{2}\n[LinkAnalyzeTimeout] 抓取超时。".format(index, total, url), []
    except Exception as exc:
        return TOOL_STATUS_ERROR, "链接 {0}/{1}\n链接：{2}\n[LinkAnalyzeError] 抓取失败：{3}".format(index, total, url, exc.__class__.__name__), []
    doc_type = _document_type(fetched.get("final_url") or url, fetched.get("content_type") or "")
    if doc_type:
        return TOOL_STATUS_OK, "链接 {0}/{1}\n链接：{2}\n这是 PDF/DOCX 文档链接（{3}），请调用 read_document 读取文档内容，不要按网页链接分析。".format(index, total, fetched.get("final_url") or url, doc_type), []
    page = web_access._parse_page(fetched.get("final_url") or url, fetched.get("text") or "")
    snapshot_path = _write_snapshot(page, url)
    try:
        snapshot_image_path = await _write_snapshot_image(page, url, ctx=ctx, fetched=fetched)
    except BaseException:
        try:
            os.remove(snapshot_path)
        except OSError:
            pass
        raise
    result = _format_link_result(index, total, page, url, snapshot_path, snapshot_image_path)
    artifacts = ["[LinkSnapshotImage: {0}]".format(snapshot_image_path)]
    text_path = str(Path(snapshot_image_path + ".txt").resolve())
    if ctx is not None and text_path in ctx.extra.get("render_text_artifacts", {}):
        marker = "[TextArtifact: {0}]".format(text_path)
        artifacts.append(marker)
        result += "\n" + marker
    if ctx is not None:
        image_key = str(Path(snapshot_image_path).resolve())
        if image_key not in ctx.extra.get("image_artifacts", {}):
            register_image_artifact(ctx, snapshot_image_path, SNAPSHOT_DIR)
        ctx.extra.setdefault("trusted_artifacts", []).append({
            "marker": artifacts[0],
            "group_id": str(ctx.group_id),
            "user_id": str(ctx.user_id),
            "request_id": str(ctx.request_id),
        })
    return TOOL_STATUS_OK, result, artifacts


async def analyze_links(ctx: ToolContext, url: str = "", max_links: int = MAX_LINKS) -> str:
    return (await _analyze_links_result(ctx, url=url, max_links=max_links)).content


async def _analyze_links_result(ctx: ToolContext, url: str = "", max_links: int = MAX_LINKS):
    explicit = _clean_url(url)
    if explicit:
        if not web_access._safe_url(explicit):
            return ToolResult("analyze_links", "safe_read", TOOL_STATUS_ERROR, "URL 不安全：只支持 http/https 链接。")
        urls = [explicit]
    else:
        urls = _context_urls(ctx)
    if not urls:
        return ToolResult("analyze_links", "safe_read", TOOL_STATUS_ERROR, "当前消息或引用里没有检测到 http/https 链接。")
    try:
        limit = max(1, min(int(max_links or MAX_LINKS), MAX_LINKS))
    except (TypeError, ValueError):
        limit = MAX_LINKS
    urls = urls[:limit]
    results = []
    statuses = []
    artifacts = []
    for index, item in enumerate(urls, start=1):
        try:
            status, content, produced = await _analyze_one(item, index, len(urls), ctx=ctx)
        except asyncio.TimeoutError:
            status, produced = TOOL_STATUS_TIMEOUT, []
            content = "链接 {0}/{1}\n链接：{2}\n[LinkAnalyzeTimeout] 处理超时。".format(index, len(urls), item)
        except Exception as error:
            status, produced = TOOL_STATUS_ERROR, []
            content = "链接 {0}/{1}\n链接：{2}\n[LinkAnalyzeError] 处理失败：{3}".format(index, len(urls), item, type(error).__name__)
        statuses.append(status)
        results.append(content)
        artifacts.extend(produced)
    status = TOOL_STATUS_ERROR if TOOL_STATUS_ERROR in statuses else (
        TOOL_STATUS_TIMEOUT if TOOL_STATUS_TIMEOUT in statuses else TOOL_STATUS_OK
    )
    return ToolResult("analyze_links", "safe_read", status, "\n\n".join(results),
                      artifacts=artifacts)


def register_tools() -> None:
    ensure_tool(ToolSpec(
        name="analyze_links",
        description="自动检测当前消息或引用里的 http/https 链接，抓取页面标题、正文摘录并保存内容快照 artifact；也可显式传入 url。",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "可选，指定要分析的 http/https 链接；不填则自动从当前消息和引用中检测"},
                "max_links": {"type": "integer", "description": "最多分析几个链接，1-3", "default": MAX_LINKS},
            },
            "required": [],
        },
        handler=_analyze_links_result,
        permission="safe_read",
        category="web",
        timeout_seconds=30.0,
    ))

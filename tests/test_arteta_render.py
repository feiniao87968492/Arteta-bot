import io
import asyncio
import ast
import base64
import importlib.util
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from hypothesis import given, settings, strategies as st
from PIL import Image, ImageDraw

from plugins import arteta_render
from plugins.arteta_agent.context import ToolContext
from plugins.arteta_agent.tools import render as agent_render
from plugins.arteta_render import (
    REPLY_STICKER_PATHS,
    _compress_reply_png,
    _get_template_env,
    _pil_style_chunks,
    _reply_sticker_data_uri,
    _sticker_data_uri,
    normalize_inline_style_markup,
    parse_inline_style_chunks,
    style_tags_to_html,
    text_to_tactical_board,
)
from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport
from plugins.arteta_reply_delivery import MAX_REPLY_TEXT_BYTES, ReplyRejected, send_reply_parts


def test_parse_inline_style_chunks_supports_rich_trace_style():
    chunks = parse_inline_style_chunks("[red][bold][large]【Agent 调度】[/large][/bold][/red]")

    assert chunks == [{
        "text": "【Agent 调度】",
        "color": (220, 38, 38),
        "bold": True,
        "large": True,
        "scale": 1.2,
    }]


@pytest.mark.parametrize("text", ["收到，想你了。", "**重点**\n" + "长回复内容。" * 600, "", "```python\nprint('hello')\n```"])
def test_pil_reply_fallback_is_compact_cream_with_transparent_corners(text):
    data = arteta_render.text_to_reply_bubble(text)
    with Image.open(io.BytesIO(data)) as image:
        rgba = image.convert("RGBA")
        width, height = rgba.size
        assert width == 640
        assert height >= 178
        for point in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
            assert rgba.getpixel(point)[3] == 0
        red, green, blue, alpha = rgba.getpixel((width // 2, 20))
        assert alpha >= 250 and red >= 250 and green >= 245 and blue >= 235
        assert len(data) < 500000


def test_pil_reply_fallback_works_without_stickers(monkeypatch):
    monkeypatch.setattr(arteta_render, "REPLY_STICKER_PATHS", ())
    data = arteta_render.text_to_reply_bubble("没有配图时也保留文字和奶油气泡。")
    with Image.open(io.BytesIO(data)) as image:
        assert image.width == 640


def test_parse_inline_style_chunks_supports_custom_scale_and_color():
    chunks = parse_inline_style_chunks("[color=#16a34a][scale=5]大字[/scale][/color]")

    assert chunks == [{
        "text": "大字",
        "color": (22, 163, 74),
        "bold": False,
        "large": False,
        "scale": 5.0,
    }]


def test_normalize_inline_style_markup_converts_html_span_to_style_tags():
    text = '外号 <span style="color:red;font-size:24px;font-weight:bold;">飞鸟</span>'

    normalized = normalize_inline_style_markup(text)

    assert normalized == "外号 [red][bold][large]飞鸟[/large][/bold][/red]"
    assert "<span" not in normalized


def test_style_tags_to_html_sanitizes_raw_style_span():
    text = '外号 <span style="color:red;font-size:24px;font-weight:bold;">飞鸟</span>'

    html = style_tags_to_html(text)

    assert 'style="' not in html
    assert '<span class="arsenal-red"><span class="arsenal-bold"><span class="arsenal-large">飞鸟</span></span></span>' in html


def test_style_tags_to_html_supports_custom_scale_and_color():
    html = style_tags_to_html("[color=#16a34a][scale=5]大字[/scale][/color]")

    assert 'style="color: #16a34a"' in html
    assert 'style="font-size: 5em"' in html


@pytest.mark.parametrize("text", [
    "[blue]重点[/blue] 普通回答",
    "[red][bold][large]红色粗体大字[/large][/bold][/red]",
    "[color=#16a34a][scale=1.8]绿色放大[/scale][/color]",
    '<span class="arsenal-red arsenal-bold">旧 HTML 样式</span>',
    '<span style="color: blue; font-size: 20px; font-weight: bold">CSS 样式</span>',
    "代码 `x * 2` 和公式 $x^2 + y^2 = z^2$",
])
def test_pil_fallback_normalizes_supported_styles_and_preserves_code_formulas(text, monkeypatch):
    from plugins.arteta_render import text_to_reply_bubble

    normalized = normalize_inline_style_markup(text)
    assert "<span" not in normalized
    rendered_html = style_tags_to_html(text)
    assert "<script" not in rendered_html
    assert "onerror=" not in rendered_html
    if "`x * 2`" in text:
        assert any("x * 2" in chunk["text"] for chunk in parse_inline_style_chunks(text))
    if "$x^2 + y^2 = z^2$" in text:
        assert any("$x^2 + y^2 = z^2$" in chunk["text"] for chunk in parse_inline_style_chunks(text))
    drawn = []
    original_draw_text = ImageDraw.ImageDraw.text

    def capture_draw(draw, position, value, *args, **kwargs):
        drawn.append(value)
        return original_draw_text(draw, position, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_draw)
    image = Image.open(io.BytesIO(text_to_reply_bubble(text))).convert("RGBA")
    assert image.width == 640
    assert image.getpixel((0, 0))[3] == 0
    if "`x * 2`" in text:
        assert "x * 2" in "".join(drawn)
        assert "$x^2 + y^2 = z^2$" in "".join(drawn)


def test_missing_chinese_font_returns_original_continuation(monkeypatch):
    from PIL import ImageFont

    class LatinOnlyFont:
        def __init__(self):
            self.font = ImageFont.load_default()

        def getbbox(self, text):
            text.encode("latin-1")
            return self.font.getbbox(text)

        def getlength(self, text):
            text.encode("latin-1")
            return arteta_render._font_text_width(self.font, text)

    monkeypatch.setattr(arteta_render, "_load_reply_font", lambda size: LatinOnlyFont())
    monkeypatch.setattr(arteta_render, "REPLY_STICKER_PATHS", [])
    drawn = []
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", lambda draw, position, text, **kwargs: drawn.append(text))
    original = "中文公式 $x^2$ and `print(1)`"
    image, continuation = arteta_render.render_reply_bubble_fallback(original)
    assert image.startswith(b"\x89PNG")
    assert continuation == original
    assert "??" in "".join(drawn)
    assert "$x^2$" in "".join(drawn)
    assert "print(1)" in "".join(drawn)
    assert arteta_render.FALLBACK_OMISSION_NOTICE in "".join(drawn)


def test_pil_fallback_retains_literal_code_and_actual_style_chunks():
    text = "*heading* [color=#16a34a][bold]green[/bold][/color] `'<span>[red]x[/red]</span>'` $a*b$"
    chunks = _pil_style_chunks(text)
    heading = next(chunk for chunk in chunks if "heading" in chunk["text"])
    green = next(chunk for chunk in chunks if "green" in chunk["text"])
    code = next(chunk for chunk in chunks if "<span>" in chunk["text"])
    formula = next(chunk for chunk in chunks if "$a*b$" in chunk["text"])

    assert heading["text"] == "heading" and heading["bold"]
    assert green["color"] == (22, 163, 74) and green["bold"]
    assert code["text"] == "'<span>[red]x[/red]</span>'"
    assert not code["bold"] and code["color"] == arteta_render.DEFAULT_TEXT_COLOR
    assert formula["text"].strip() == "$a*b$"

    image = Image.open(io.BytesIO(arteta_render.text_to_reply_bubble(text))).convert("RGB")
    green_pixels = sum(1 for red, green_value, blue in image.getdata() if green_value > 75 and red < 80 and blue < 100)
    assert green_pixels > 10


def test_pil_fallback_bounds_long_content_and_marks_omission():
    text = "内容" * (arteta_render.MAX_FALLBACK_INPUT_CHARS + 5000)
    data, continuation = arteta_render.render_reply_bubble_fallback(text)

    with Image.open(io.BytesIO(data)) as image:
        assert image.height <= arteta_render.MAX_FALLBACK_IMAGE_HEIGHT
        assert image.height > 178
    assert continuation == text
    assert arteta_render.FALLBACK_OMISSION_NOTICE in arteta_render._layout_pil_reply(
        text, arteta_render._load_reply_font(22), arteta_render._load_reply_font(27),
    )[-1][0][0][0]


def test_pil_fallback_has_no_continuation_when_all_text_is_rendered():
    _, continuation = arteta_render.render_reply_bubble_fallback("short complete reply")

    assert continuation is None


def test_corrupt_chinese_font_falls_back_to_pillow_default(monkeypatch, tmp_path):
    corrupt_font = tmp_path / "corrupt.ttf"
    corrupt_font.write_bytes(b"not a font")
    monkeypatch.setattr(arteta_render, "_get_chinese_font", lambda: str(corrupt_font))

    font = arteta_render._load_reply_font(22)
    image = arteta_render.text_to_reply_bubble("safe fallback")

    assert font is not None
    assert Image.open(io.BytesIO(image)).width == 640


def test_font_measurement_supports_pillow_without_getlength():
    class LegacyFont:
        def getbbox(self, text):
            return (0, 0, len(text) * 7, 12)

    assert arteta_render._font_text_width(LegacyFont(), "abc") == 21


def test_tactical_render_tool_metadata_describes_cream_output(monkeypatch):
    from plugins.arteta_agent import registry
    from plugins.arteta_agent.progress.formatter import TOOL_PROGRESS_CATALOG

    monkeypatch.setattr(registry, "_TOOL_REGISTRY", {})
    agent_render.register_tools()
    spec = registry.get_tool("render_text_to_tactical_board")

    assert "Cream" in spec.description
    assert "战术板风格图片" not in spec.description
    progress = TOOL_PROGRESS_CATALOG["render_text_to_tactical_board"]
    assert "Cream" in progress.service_type
    assert "Cream" in progress.action_purpose


def test_agent_render_markdown_converts_style_tags_before_html(monkeypatch, tmp_path):
    captured = {}

    async def fake_html_to_image(markdown, **kwargs):
        captured["markdown"] = markdown
        return b"\x89PNG\r\n\x1a\n"

    def fake_write_artifact(prefix, content):
        return str(tmp_path / (prefix + ".png"))

    monkeypatch.setattr(agent_render._get_arteta_render(), "html_to_image", fake_html_to_image)
    monkeypatch.setattr(agent_render, "ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(agent_render, "_write_artifact", fake_write_artifact)

    ctx = ToolContext(bot=None, event=None, user_id="u", group_id="g")
    result = asyncio.run(agent_render.render_markdown_to_image(
        ctx,
        "[red]red[/red]\n[color=green]green[/color]",
    ))

    assert result.startswith("[RenderedImage:")
    assert '<span class="arsenal-red">red</span>' in captured["markdown"]
    assert 'style="color: green"' in captured["markdown"]


@pytest.mark.parametrize("render_mode", ["full", "compact"])
def test_render_template_uses_cream_bubble_without_header_or_frames(render_mode):
    html = _get_template_env().get_template("arteta_render.html").render(
        text="hello",
        sticker_image_data_uri=_reply_sticker_data_uri(),
        render_mode=render_mode,
    )

    assert 'class="reply-bubble"' in html
    assert 'class="reply-sticker"' in html
    assert "background: #fffaf1" in html
    assert "border-radius: 32px 32px 12px 32px" in html
    assert "background: transparent" in html
    assert "data:image/webp;base64," in html
    assert "reply-header" not in html
    assert "notice-frame" not in html
    assert "notice-paper" not in html
    assert "marked.parse" in html
    assert "renderMathInElement" in html
    assert "hljs.highlightAll" in html


def test_render_template_supports_missing_sticker():
    html = _get_template_env().get_template("arteta_render.html").render(
        text="short",
        sticker_image_data_uri="",
        render_mode="compact",
    )

    assert '<img class="reply-sticker"' not in html
    assert 'class="reply-bubble"' in html


@pytest.mark.parametrize("selected", [0, 1, 2])
def test_reply_sticker_uses_each_small_static_asset(monkeypatch, selected):
    monkeypatch.setattr(arteta_render.random, "choice", lambda choices: choices[selected])
    data = _reply_sticker_data_uri()
    assert data == _sticker_data_uri(REPLY_STICKER_PATHS[selected])
    payload = base64.b64decode(data.split(",", 1)[1])
    with Image.open(io.BytesIO(payload)) as image:
        assert image.format == "WEBP"
        assert max(image.size) <= 144
        assert getattr(image, "n_frames", 1) == 1
    assert len(payload) < 4096


def test_reply_sticker_missing_assets_does_not_break_rendering(monkeypatch, tmp_path):
    monkeypatch.setattr(arteta_render, "REPLY_STICKER_PATHS", (str(tmp_path / "missing.webp"),))
    assert _reply_sticker_data_uri() == ""


def test_reply_render_assets_are_locally_available_and_versioned():
    assets = arteta_render._render_asset_paths()
    assert len(assets) >= 20
    assert all(url.startswith(arteta_render.RENDER_ASSET_URL) for url in assets)
    assert any(url.endswith("marked@15.0.12/lib/marked.umd.js") for url in assets)
    assert any(url.endswith("katex@0.16.10/LICENSE") for url in assets)
    assert any(url.endswith("@highlightjs/cdn-assets@11.9.0/LICENSE") for url in assets)


def test_render_asset_route_fulfills_local_vendor_file():
    class Request:
        url = arteta_render.RENDER_ASSET_URL + "marked@15.0.12/lib/marked.umd.js"

    class Route:
        request = Request()

        def __init__(self):
            self.fulfilled = None

        async def fulfill(self, **kwargs):
            self.fulfilled = kwargs

    route = Route()
    asyncio.run(arteta_render._serve_render_asset(route))
    assert route.fulfilled["path"].endswith("marked.umd.js")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765/config",
    "http://10.0.0.5/internal",
    "http://169.254.169.254/latest/meta-data",
    "https://example.com/image.png",
    "file:///etc/passwd",
])
def test_render_request_route_blocks_non_allowlisted_hosts(url):
    route = AsyncMock()
    route.request.url = url

    asyncio.run(arteta_render._serve_render_asset(route))

    route.abort.assert_awaited_once()
    route.fulfill.assert_not_awaited()


def test_render_request_route_allows_data_and_exact_vendor_assets():
    data_route = AsyncMock()
    data_route.request.url = "data:image/png;base64,AAAA"
    asyncio.run(arteta_render._serve_render_asset(data_route))
    data_route.continue_.assert_awaited_once()

    asset_route = AsyncMock()
    asset_route.request.url = arteta_render.RENDER_ASSET_URL + "marked@15.0.12/lib/marked.umd.js"
    asyncio.run(arteta_render._serve_render_asset(asset_route))
    asset_route.fulfill.assert_awaited_once()
    expected = (Path(arteta_render.RENDER_ASSET_DIR) / "marked@15.0.12/lib/marked.umd.js").resolve()
    assert Path(asset_route.fulfill.call_args.kwargs["path"]).resolve() == expected
    assert expected.is_file() and expected.stat().st_size > 0


@pytest.mark.parametrize("url", [
    arteta_render.RENDER_ASSET_URL + "../../.env.prod",
    arteta_render.RENDER_ASSET_URL + "missing.js",
])
def test_render_asset_route_rejects_unknown_paths(url):
    route = AsyncMock()
    route.request.url = url

    asyncio.run(arteta_render._serve_render_asset(route))

    route.abort.assert_awaited_once()
    route.fulfill.assert_not_awaited()


def test_browser_startup_and_close_are_serialized(monkeypatch):
    import sys
    import types

    class Browser:
        def __init__(self):
            self.close_count = 0

        def is_connected(self):
            return True

        async def close(self):
            self.close_count += 1

    class Chromium:
        def __init__(self):
            self.launch_count = 0
            self.browser = Browser()

        async def launch(self, **kwargs):
            self.launch_count += 1
            await asyncio.sleep(0.02)
            return self.browser

    class Playwright:
        def __init__(self):
            self.chromium = Chromium()
            self.stop_count = 0

        async def stop(self):
            self.stop_count += 1

    playwright = Playwright()
    starts = []

    async def start():
        starts.append(True)
        await asyncio.sleep(0)
        return playwright

    monkeypatch.setattr(arteta_render, "_playwright", None)
    monkeypatch.setattr(arteta_render, "_playwright_browser", None)
    monkeypatch.setattr(arteta_render, "_browser_lock", None)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: types.SimpleNamespace(start=start)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def exercise():
        browsers = await asyncio.gather(*[arteta_render._get_browser() for _ in range(8)])
        assert all(browser is browsers[0] for browser in browsers)
        await arteta_render.close_browser()

    asyncio.run(exercise())

    assert len(starts) == 1
    assert playwright.chromium.launch_count == 1
    assert playwright.chromium.browser.close_count == 1
    assert playwright.stop_count == 1
    assert arteta_render._playwright is None
    assert arteta_render._playwright_browser is None


@pytest.mark.parametrize("stage", ["startup", "launch"])
def test_hung_browser_startup_is_bounded_and_releases_lock(monkeypatch, stage):
    import sys
    import types

    started = asyncio.Event()
    release = asyncio.Event()

    playwright = types.SimpleNamespace(stop=AsyncMock())

    async def launch(**kwargs):
        started.set()
        await release.wait()
        return object()

    playwright.chromium = types.SimpleNamespace(launch=launch)

    async def start():
        if stage == "startup":
            started.set()
            await release.wait()
        return playwright

    monkeypatch.setattr(arteta_render, "_playwright", None)
    monkeypatch.setattr(arteta_render, "_playwright_browser", None)
    monkeypatch.setattr(arteta_render, "_browser_lock", None)
    monkeypatch.setattr(arteta_render, "_BROWSER_STARTUP_TIMEOUT_SECONDS", 0.01)
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: types.SimpleNamespace(start=start)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def exercise():
        with pytest.raises(TimeoutError, match="startup deadline"):
            await arteta_render._get_browser()
        assert started.is_set()
        assert not arteta_render._get_browser_lock().locked()
        if stage == "launch":
            playwright.stop.assert_awaited_once()
        release.set()
        await asyncio.sleep(0)

    asyncio.run(exercise())


def test_cancel_resistant_browser_start_blocks_retries_until_late_cleanup(monkeypatch):
    import sys
    import types

    started = asyncio.Event()
    cancel_received = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()
    starts = []
    launches = []

    class Browser:
        def is_connected(self):
            return True

        async def close(self):
            return None

    browser = Browser()

    class Playwright:
        chromium = None

        async def stop(self):
            stopped.set()

    playwright = Playwright()

    async def launch(**kwargs):
        launches.append(kwargs)
        return browser

    playwright.chromium = types.SimpleNamespace(launch=launch)

    async def start():
        starts.append(True)
        if len(starts) == 1:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancel_received.set()
                await release.wait()
        return playwright

    monkeypatch.setattr(arteta_render, "_playwright", None)
    monkeypatch.setattr(arteta_render, "_playwright_browser", None)
    monkeypatch.setattr(arteta_render, "_browser_lock", None)
    monkeypatch.setattr(arteta_render, "_browser_cleanup_task", None)
    monkeypatch.setattr(arteta_render, "_browser_start_pending", False)
    monkeypatch.setattr(arteta_render, "_BROWSER_STARTUP_TIMEOUT_SECONDS", 0.01)
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: types.SimpleNamespace(start=start)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def exercise():
        with pytest.raises(TimeoutError, match="startup deadline"):
            await arteta_render._get_browser()
        await cancel_received.wait()
        with pytest.raises(RuntimeError, match="pending cleanup"):
            await arteta_render._get_browser()
        assert starts == [True]
        release.set()
        await asyncio.wait_for(stopped.wait(), timeout=1)
        for unused in range(10):
            if not arteta_render._browser_start_pending:
                break
            await asyncio.sleep(0)
        assert not arteta_render._browser_start_pending
        assert await arteta_render._get_browser() is browser
        assert len(starts) == 2 and len(launches) == 1
        await arteta_render.close_browser()

    asyncio.run(exercise())


def test_cancel_resistant_browser_stop_blocks_new_launch_until_cleanup_finishes(monkeypatch):
    import sys
    import types

    stop_started = asyncio.Event()
    cancel_received = asyncio.Event()
    release_stop = asyncio.Event()
    stop_finished = asyncio.Event()
    start_calls = []
    launch_calls = []

    class Browser:
        def is_connected(self):
            return True

        async def close(self):
            return None

    browser = Browser()

    class Playwright:
        chromium = None

        def __init__(self):
            self.stop_calls = 0

        async def stop(self):
            self.stop_calls += 1
            if self.stop_calls == 1:
                stop_started.set()
                try:
                    await release_stop.wait()
                except asyncio.CancelledError:
                    cancel_received.set()
                    await release_stop.wait()
                stop_finished.set()

    playwright = Playwright()

    async def launch(**kwargs):
        launch_calls.append(kwargs)
        if len(launch_calls) == 1:
            raise RuntimeError("launch failed")
        return browser

    playwright.chromium = types.SimpleNamespace(launch=launch)

    async def start():
        start_calls.append(True)
        return playwright

    monkeypatch.setattr(arteta_render, "_playwright", None)
    monkeypatch.setattr(arteta_render, "_playwright_browser", None)
    monkeypatch.setattr(arteta_render, "_browser_lock", None)
    monkeypatch.setattr(arteta_render, "_browser_cleanup_task", None)
    monkeypatch.setattr(arteta_render, "_browser_start_pending", False)
    monkeypatch.setattr(arteta_render, "_BROWSER_CLEANUP_TIMEOUT_SECONDS", 0.01)
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: types.SimpleNamespace(start=start)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def exercise():
        with pytest.raises(RuntimeError, match="launch failed"):
            await arteta_render._get_browser()
        await stop_started.wait()
        await cancel_received.wait()
        with pytest.raises(RuntimeError, match="pending cleanup"):
            await arteta_render._get_browser()
        assert start_calls == [True]
        release_stop.set()
        await asyncio.wait_for(stop_finished.wait(), timeout=1)
        for unused in range(10):
            if not arteta_render._browser_start_pending:
                break
            await asyncio.sleep(0)
        assert not arteta_render._browser_start_pending
        assert await arteta_render._get_browser() is browser
        assert len(start_calls) == 2 and len(launch_calls) == 2
        await arteta_render.close_browser()

    asyncio.run(exercise())


@pytest.mark.parametrize("cancel_close", [False, True])
def test_browser_close_overlaps_acquire_and_preserves_cleanup_on_cancellation(monkeypatch, cancel_close):
    import sys
    import types

    async def exercise():
        launch_started = asyncio.Event()
        allow_launch = asyncio.Event()
        close_started = asyncio.Event()
        allow_close = asyncio.Event()
        instances = []

        class Browser:
            close_count = 0

            def is_connected(self):
                return self.close_count == 0

            async def close(self):
                close_started.set()
                await allow_close.wait()
                self.close_count += 1

        class Playwright:
            stop_count = 0

            def __init__(self):
                self.browser = Browser()
                self.chromium = types.SimpleNamespace(launch=self.launch)

            async def launch(self, **kwargs):
                launch_started.set()
                await allow_launch.wait()
                return self.browser

            async def stop(self):
                self.stop_count += 1

        async def start():
            instance = Playwright()
            instances.append(instance)
            return instance

        monkeypatch.setattr(arteta_render, "_playwright", None)
        monkeypatch.setattr(arteta_render, "_playwright_browser", None)
        monkeypatch.setattr(arteta_render, "_browser_lock", None)
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: types.SimpleNamespace(start=start)
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.async_api", api)
        initial = asyncio.create_task(arteta_render._get_browser())
        await launch_started.wait()
        closing = asyncio.create_task(arteta_render.close_browser())
        await asyncio.sleep(0)
        assert not closing.done()
        allow_launch.set()
        original = await initial
        await close_started.wait()
        if cancel_close:
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
        acquiring = asyncio.create_task(arteta_render._get_browser())
        await asyncio.sleep(0)
        assert not acquiring.done()
        assert arteta_render._playwright_browser is original
        assert instances[0].stop_count == 0
        allow_close.set()
        if cancel_close:
            with pytest.raises(asyncio.CancelledError):
                await closing
        else:
            await closing
        replacement = await acquiring
        assert len(instances) == 2
        assert original.close_count == instances[0].stop_count == 1
        assert replacement is instances[1].browser
        assert arteta_render._playwright_browser is replacement
        assert arteta_render._playwright is instances[1]
        await arteta_render.close_browser()
        assert replacement.close_count == instances[1].stop_count == 1
        assert arteta_render._playwright is arteta_render._playwright_browser is None

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


@pytest.mark.parametrize("answer", ["short reply", "内容" * 13000 + "RECOVERABLE_END"], ids=["short", "omitted-content"])
def test_chat_forced_html_failure_uses_cream_pil_without_playwright(monkeypatch, answer):
    source = Path("plugins/arteta_chat.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "send_agent_answer_message"
    )
    sent = []
    primary_calls = []

    async def failed_html(text, **kwargs):
        primary_calls.append(text)
        raise RuntimeError("forced browser failure")

    async def send(event, message):
        if message[0] == "text":
            assert len(message[1].encode("utf-8")) <= MAX_REPLY_TEXT_BYTES
        sent.append(message)

    class Message(list):
        def __iadd__(self, segment):
            self.append(segment)
            return self

    monkeypatch.setattr(arteta_render, "_get_browser", lambda: (_ for _ in ()).throw(AssertionError("PIL fallback must not start Playwright")))
    namespace = {
        "asyncio": asyncio,
        "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision,
        "html_to_image": failed_html,
        "style_tags_to_html": style_tags_to_html,
        "render_reply_bubble_fallback": arteta_render.render_reply_bubble_fallback,
        "send_reply_parts": send_reply_parts,
        "text_to_tactical_board": lambda text: (_ for _ in ()).throw(AssertionError("Legacy tactical board must not run")),
        "open": lambda *args, **kwargs: io.StringIO(),
        "MessageSegment": type("Segments", (), {
            "image": staticmethod(lambda payload: ("image", payload)),
            "text": staticmethod(lambda text: ("text", text)),
        }),
        "Message": Message,
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), "plugins/arteta_chat.py", "exec"), namespace)
    result = asyncio.run(namespace["send_agent_answer_message"](
        type("Bot", (), {"send": staticmethod(send)})(),
        object(),
        answer,
        [],
    ))
    assert result.mode == "image"
    assert primary_calls == [style_tags_to_html(answer)]
    image_segment = sent[0]
    if len(answer) > arteta_render.MAX_FALLBACK_INPUT_CHARS:
        assert len(sent) > 2
        assert "".join(message[1] for message in sent[1:]) == answer
        assert sent[-1][1].endswith("RECOVERABLE_END")
    else:
        assert len(sent) == 1
    assert image_segment[0] == "image"
    with Image.open(io.BytesIO(image_segment[1])) as image:
        assert image.width == 640
        assert image.height <= arteta_render.MAX_FALLBACK_IMAGE_HEIGHT
        assert image.convert("RGBA").getpixel((0, 0))[3] == 0


def test_render_module_import_is_lazy_for_matplotlib():
    import subprocess
    import sys

    output = subprocess.check_output([
        sys.executable, "-c",
        "import sys; import plugins.arteta_render; assert 'matplotlib' not in sys.modules",
    ], text=True)
    assert output == ""


def test_favorability_chart_is_valid_and_restores_latex_setting():
    matplotlib = pytest.importorskip("matplotlib")

    original = matplotlib.rcParams["text.usetex"]
    matplotlib.rcParams["text.usetex"] = True
    try:
        data = arteta_render.favorability_bar_chart([
            ("球员甲", 120, "一线队", "1"),
            ("球员乙", -25, "青训生", "2"),
        ])
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(data)) as chart:
            assert chart.format == "PNG"
            assert chart.width >= 500
            assert chart.height >= 200
            rgb = chart.convert("RGB")
            changed_pixels = sum(1 for red, green, blue in rgb.getdata() if red < 235 or green < 235 or blue < 235)
            assert changed_pixels > 1000
        assert matplotlib.rcParams["text.usetex"] is True
    finally:
        matplotlib.rcParams["text.usetex"] = original


@settings(max_examples=20, deadline=None)
@given(
    width=st.integers(min_value=64, max_value=200),
    height=st.integers(min_value=64, max_value=200),
    color=st.tuples(*(st.integers(min_value=0, max_value=255) for _ in range(3))),
)
def test_reply_compression_preserves_size_and_transparent_corners(width, height, color):
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(image).rounded_rectangle((8, 8, width - 9, height - 9), 16, fill=color + (255,))
    output = io.BytesIO()
    image.save(output, format="PNG")
    original = output.getvalue()
    compressed = _compress_reply_png(original)
    assert len(compressed) <= len(original)
    with Image.open(io.BytesIO(compressed)) as result:
        assert result.size == (width, height)
        rgba = result.convert("RGBA")
        for point in [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]:
            assert rgba.getpixel(point)[3] == 0
        assert rgba.getpixel((width // 2, height // 2))[3] == 255


def test_html_to_image_captures_transparent_body_and_closes_page(monkeypatch):
    output = io.BytesIO()
    Image.new("RGBA", (640, 200), (0, 0, 0, 0)).save(output, format="PNG")
    page = AsyncMock()
    body = AsyncMock()
    body.screenshot.return_value = output.getvalue()
    page.locator = lambda selector: body
    page.evaluate.side_effect = [640, 200]
    browser = AsyncMock()
    browser.new_page.return_value = page
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))

    result = asyncio.run(arteta_render.html_to_image("hello"))

    assert result.startswith(b"\x89PNG")
    browser.new_page.assert_awaited_once_with(
        viewport={"width": 640, "height": 800}, device_scale_factor=1,
    )
    body.screenshot.assert_awaited_once_with(type="png", omit_background=True, animations="disabled")
    page.close.assert_awaited_once()


def test_html_to_image_closes_page_when_rendering_fails(monkeypatch):
    page = AsyncMock()
    page.set_content.side_effect = RuntimeError("browser failed")
    browser = AsyncMock()
    browser.new_page.return_value = page
    monkeypatch.setattr(arteta_render, "_get_browser", AsyncMock(return_value=browser))

    with pytest.raises(RuntimeError, match="browser failed"):
        asyncio.run(arteta_render.html_to_image("hello"))

    page.close.assert_awaited_once()


def test_tactical_board_compatibility_adapter_returns_cream_image():
    image_bytes = text_to_tactical_board("hello")

    image = Image.open(io.BytesIO(image_bytes))

    assert image.size[0] == 640
    image = image.convert("RGBA")
    assert image.getpixel((0, 0))[3] == 0
    assert image.getpixel((320, 20))[3] == 255


def test_text_to_tactical_board_renders_scaled_custom_color_text():
    image_bytes = text_to_tactical_board("[color=#006400][bold][scale=3]飞鸟[/scale][/bold][/color]")

    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    greenish_pixels = 0
    for r, g, b in image.getdata():
        if g >= 70 and r <= 30 and b <= 30:
            greenish_pixels += 1

    assert greenish_pixels > 100


def test_legacy_cmath_adapter_is_pure_and_delegates_to_canonical_renderer(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path("plugins/arteta_cmath.py")
    spec = importlib.util.spec_from_file_location("legacy_arteta_cmath", path)
    arteta_cmath = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(arteta_cmath)

    calls = []

    def render(text):
        calls.append(text)
        return b"cream-png"

    monkeypatch.setattr(arteta_render, "text_to_tactical_board", render)
    assert arteta_cmath.generate_math_board("$x^2$") == b"cream-png"
    assert calls == ["$x^2$"]


def test_legacy_cmath_import_has_no_driver_browser_or_matplotlib_dependencies():
    import subprocess
    import sys

    program = """
import sys
forbidden = {'nonebot', 'matplotlib', 'playwright'}
class RejectImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in forbidden:
            raise AssertionError('unexpected import: ' + fullname)
sys.meta_path.insert(0, RejectImports())
import plugins.arteta_cmath
assert not any(name.split('.')[0] in forbidden for name in sys.modules)
"""
    subprocess.run([sys.executable, "-c", program], check=True, capture_output=True, text=True)


def test_failed_browser_shutdown_stays_unavailable_until_confirmed(monkeypatch):
    import sys
    import types

    async def exercise():
        shutdown_fails = True
        starts = []

        class Browser:
            close_calls = 0

            def is_connected(self):
                return True

            async def close(self):
                self.close_calls += 1
                if shutdown_fails:
                    raise RuntimeError("close failed")

        class Playwright:
            stop_calls = 0

            def __init__(self):
                self.browser = Browser()
                self.chromium = types.SimpleNamespace(launch=self.launch)

            async def launch(self, **kwargs):
                return self.browser

            async def stop(self):
                self.stop_calls += 1
                if shutdown_fails:
                    raise RuntimeError("stop failed")

        current = Playwright()

        async def start():
            starts.append(True)
            return Playwright()

        monkeypatch.setattr(arteta_render, "_playwright", current)
        monkeypatch.setattr(arteta_render, "_playwright_browser", current.browser)
        monkeypatch.setattr(arteta_render, "_browser_lock", None)
        monkeypatch.setattr(arteta_render, "_browser_cleanup_task", None)
        monkeypatch.setattr(arteta_render, "_browser_cleanup_failed", False)
        monkeypatch.setattr(arteta_render, "_browser_start_pending", False)
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: types.SimpleNamespace(start=start)
        monkeypatch.setitem(sys.modules, "playwright.async_api", api)

        with pytest.raises(RuntimeError, match="shutdown was not confirmed"):
            await arteta_render.close_browser()
        assert arteta_render._browser_cleanup_failed
        assert arteta_render._playwright is current
        assert arteta_render._playwright_browser is current.browser

        with pytest.raises(RuntimeError, match="shutdown was not confirmed"):
            await arteta_render._get_browser()
        assert starts == []
        assert arteta_render._playwright is current
        assert arteta_render._playwright_browser is current.browser

        shutdown_fails = False
        replacement = await arteta_render._get_browser()
        assert starts == [True]
        assert current.browser.close_calls == current.stop_calls == 3
        assert replacement is not current.browser
        assert arteta_render._playwright_browser is replacement
        assert arteta_render._playwright is not current
        assert not arteta_render._browser_cleanup_failed
        await arteta_render.close_browser()

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_failed_startup_shutdown_retains_playwright_until_retry_succeeds(monkeypatch):
    import sys
    import types

    async def exercise():
        fail_stop = True
        starts = []

        class Browser:
            def is_connected(self):
                return True

            async def close(self):
                pass

        class Playwright:
            def __init__(self, fail_launch=False):
                self.fail_launch = fail_launch
                self.browser = Browser()
                self.chromium = types.SimpleNamespace(launch=self.launch)
                self.stop_calls = 0

            async def launch(self, **kwargs):
                if self.fail_launch:
                    raise RuntimeError("launch failed")
                return self.browser

            async def stop(self):
                self.stop_calls += 1
                if fail_stop:
                    raise RuntimeError("stop failed")

        failed = Playwright(fail_launch=True)
        replacement = Playwright()

        async def start():
            starts.append(True)
            return failed if len(starts) == 1 else replacement

        monkeypatch.setattr(arteta_render, "_playwright", None)
        monkeypatch.setattr(arteta_render, "_playwright_browser", None)
        monkeypatch.setattr(arteta_render, "_browser_lock", None)
        monkeypatch.setattr(arteta_render, "_browser_cleanup_task", None)
        monkeypatch.setattr(arteta_render, "_browser_cleanup_failed", False)
        monkeypatch.setattr(arteta_render, "_browser_start_pending", False)
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: types.SimpleNamespace(start=start)
        monkeypatch.setitem(sys.modules, "playwright.async_api", api)

        with pytest.raises(RuntimeError, match="shutdown was not confirmed"):
            await arteta_render._get_browser()
        assert arteta_render._playwright is failed
        assert arteta_render._browser_cleanup_failed
        assert starts == [True]

        with pytest.raises(RuntimeError, match="shutdown was not confirmed"):
            await arteta_render._get_browser()
        assert starts == [True]
        assert arteta_render._playwright is failed

        fail_stop = False
        browser = await arteta_render._get_browser()
        assert browser is replacement.browser
        assert starts == [True, True]
        assert failed.stop_calls == 3
        assert arteta_render._playwright is replacement
        await arteta_render.close_browser()

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_complete_html_reply_does_not_add_redundant_long_text_continuation():
    text = "answer " * 400
    rendered_source = "<p>{0}</p>".format(text)
    output = io.BytesIO()
    Image.new("RGBA", (4, 4), (30, 41, 59, 255)).save(output, format="PNG")
    image = arteta_render._mark_complete_reply_png(output.getvalue(), rendered_source)

    assert arteta_render.html_reply_continuation(text, image, rendered_source) is None
    assert arteta_render.html_reply_continuation(text, image, "different source") == text


def test_complete_html_image_sends_once_and_retains_rejection_recovery():
    text = "answer " * 400
    rendered_source = "<p>{0}</p>".format(text)
    output = io.BytesIO()
    Image.new("RGBA", (4, 4), (30, 41, 59, 255)).save(output, format="PNG")
    image = arteta_render._mark_complete_reply_png(output.getvalue(), rendered_source)
    continuation = arteta_render.html_reply_continuation(text, image, rendered_source)

    async def run(reject=False):
        sent = []

        async def send_image(payload):
            sent.append(("image", payload))
            if reject:
                raise ReplyRejected("explicit rejection")

        async def send_text(payload):
            sent.append(("text", payload))

        result = await send_reply_parts(
            send_image, send_text, image, continuation,
            image_recovery_text=text,
        )
        return result, sent

    accepted, accepted_sends = asyncio.run(run())
    assert accepted.complete and accepted_sends == [("image", image)]

    rejected, rejected_sends = asyncio.run(run(reject=True))
    assert not rejected.complete and rejected.images_sent == 0
    assert isinstance(rejected.error, ReplyRejected)
    assert rejected_sends[0] == ("image", image)
    assert "".join(payload for kind, payload in rejected_sends[1:] if kind == "text") == text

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
    _reply_sticker_data_uri,
    _sticker_data_uri,
    normalize_inline_style_markup,
    parse_inline_style_chunks,
    style_tags_to_html,
    text_to_tactical_board,
)
from plugins.arteta_agent.response.transport import ReplyTransportDecision, choose_reply_transport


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
def test_pil_fallback_normalizes_supported_styles_and_preserves_code_formulas(text):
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
    image = Image.open(io.BytesIO(text_to_reply_bubble(text))).convert("RGBA")
    assert image.width == 640
    assert image.getpixel((0, 0))[3] == 0


def test_agent_render_markdown_converts_style_tags_before_html(monkeypatch, tmp_path):
    captured = {}

    async def fake_html_to_image(markdown):
        captured["markdown"] = markdown
        return b"\x89PNG\r\n\x1a\n"

    def fake_write_artifact(prefix, content):
        return str(tmp_path / (prefix + ".png"))

    monkeypatch.setattr(agent_render._get_arteta_render(), "html_to_image", fake_html_to_image)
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
    arteta_render.RENDER_ASSET_URL + "../../.env.prod",
    arteta_render.RENDER_ASSET_URL + "missing.js",
])
def test_render_asset_route_rejects_unknown_paths(url):
    route = AsyncMock()
    route.request.url = url

    asyncio.run(arteta_render._serve_render_asset(route))

    route.abort.assert_awaited_once()
    route.fulfill.assert_not_awaited()


def test_chat_forced_html_failure_uses_cream_pil_without_playwright(monkeypatch):
    source = Path("plugins/arteta_chat.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "send_agent_answer_message"
    )
    sent = []

    async def failed_html(text, **kwargs):
        raise RuntimeError("forced browser failure")

    async def send(event, message):
        sent.append(message)

    monkeypatch.setattr(arteta_render, "_get_browser", lambda: (_ for _ in ()).throw(AssertionError("PIL fallback must not start Playwright")))
    namespace = {
        "asyncio": asyncio,
        "choose_reply_transport": choose_reply_transport,
        "ReplyTransportDecision": ReplyTransportDecision,
        "html_to_image": failed_html,
        "style_tags_to_html": style_tags_to_html,
        "text_to_reply_bubble": arteta_render.text_to_reply_bubble,
        "text_to_tactical_board": lambda text: (_ for _ in ()).throw(AssertionError("Legacy tactical board must not run")),
        "open": lambda *args, **kwargs: io.StringIO(),
        "MessageSegment": type("Segments", (), {"image": staticmethod(lambda payload: ("image", payload))}),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), "plugins/arteta_chat.py", "exec"), namespace)
    result = asyncio.run(namespace["send_agent_answer_message"](
        type("Bot", (), {"send": staticmethod(send)})(),
        object(),
        "**重点**\n公式 $x^2$，代码 `print(1)` 和表格 | A | B |",
        [],
    ))
    assert result.mode == "image"
    assert len(sent) == 1
    assert sent[0][0] == "image"
    with Image.open(io.BytesIO(sent[0][1])) as image:
        rgba = image.convert("RGBA")
        assert rgba.width == 640
        assert rgba.getpixel((0, 0))[3] == 0


def test_render_module_import_is_lazy_for_matplotlib():
    import subprocess
    import sys

    output = subprocess.check_output([
        sys.executable, "-c",
        "import sys; import plugins.arteta_render; assert 'matplotlib' not in sys.modules",
    ], text=True)
    assert output == ""


def test_favorability_chart_remains_png_and_does_not_enable_latex():
    data = arteta_render.favorability_bar_chart([
        ("球员甲", 120, "一线队", "1"),
        ("球员乙", -25, "青训生", "2"),
    ])
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    import matplotlib.pyplot as plt

    assert plt.rcParams["text.usetex"] is False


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

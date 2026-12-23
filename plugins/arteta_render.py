# plugins/arteta_render.py
import re
import io
import os
import html
import base64
import hashlib
import random
import math
from functools import lru_cache
from html.parser import HTMLParser
import jinja2
import asyncio
import logging
from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

logger = logging.getLogger(__name__)

FONT_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "msyh.ttc")
TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
TEMPLATE_FILE = "arteta_render.html"
REPLY_STICKER_PATHS = tuple(
    os.path.join(TEMPLATE_DIR, os.pardir, "assets", "render", filename)
    for filename in ("arteta_calm.webp", "arteta_puff.webp", "arteta_shout.webp")
)
REPLY_WIDTH = 640
RENDER_ASSET_URL = "https://arteta-render.invalid/vendor/"
RENDER_ASSET_DIR = os.path.join(TEMPLATE_DIR, os.pardir, "assets", "render", "vendor")

# 全局 Playwright 实例和浏览器（复用，避免每次启动 Chromium）
_playwright = None
_playwright_browser = None
_browser_lock = None
_browser_cleanup_task = None
_browser_cleanup_failed = False
_browser_start_pending = False
_BROWSER_CLEANUP_TIMEOUT_SECONDS = 5.0
_BROWSER_STARTUP_TIMEOUT_SECONDS = 15.0

# 缓存的 Jinja2 环境
_TEMPLATE_ENV = None


def _get_template_env():
    global _TEMPLATE_ENV
    if _TEMPLATE_ENV is None:
        loader = jinja2.FileSystemLoader(TEMPLATE_DIR)
        _TEMPLATE_ENV = jinja2.Environment(loader=loader, autoescape=False)
    return _TEMPLATE_ENV


def _get_browser_lock():
    global _browser_lock
    if _browser_lock is None:
        _browser_lock = asyncio.Lock()
    return _browser_lock


def _consume_async_task(task):
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        return


async def _bounded_browser_start(awaitable, label, late_cleanup=None):
    global _browser_start_pending
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=_BROWSER_STARTUP_TIMEOUT_SECONDS)
        if not done:
            _browser_start_pending = True
            task.cancel()
            task.add_done_callback(lambda completed: _schedule_late_browser_cleanup(completed, late_cleanup))
            raise TimeoutError("{} exceeded startup deadline".format(label))
        return task.result()
    except asyncio.CancelledError:
        _browser_start_pending = True
        task.cancel()
        task.add_done_callback(lambda completed: _schedule_late_browser_cleanup(completed, late_cleanup))
        raise


def _schedule_late_browser_cleanup(task, cleanup):
    global _browser_start_pending
    if task.cancelled():
        _browser_start_pending = False
        return
    try:
        value = task.result()
    except Exception:
        _browser_start_pending = False
        return
    if cleanup is None:
        _browser_start_pending = False
        return
    try:
        cleanup_task = asyncio.ensure_future(cleanup(value))
    except Exception:
        logger.exception("Late browser startup cleanup could not be started")
        return

    def cleanup_finished(done):
        global _browser_start_pending
        if done.cancelled():
            return
        try:
            done.result()
        except Exception:
            logger.exception("Late browser startup cleanup failed")
            return
        _browser_start_pending = False

    cleanup_task.add_done_callback(cleanup_finished)

    async def cancel_slow_cleanup():
        done, _ = await asyncio.wait({cleanup_task}, timeout=_BROWSER_CLEANUP_TIMEOUT_SECONDS)
        if not done:
            cleanup_task.cancel()

    deadline_task = asyncio.create_task(cancel_slow_cleanup())
    deadline_task.add_done_callback(_consume_async_task)


async def _bounded_browser_cleanup(awaitable, playwright=None):
    global _browser_start_pending, _browser_cleanup_failed, _playwright
    task = asyncio.ensure_future(awaitable)

    def allow_restart_after_cleanup(done):
        global _browser_start_pending, _browser_cleanup_failed, _playwright
        if done.cancelled():
            _browser_cleanup_failed = True
            _browser_start_pending = False
            return
        try:
            done.result()
        except Exception:
            logger.exception("Timed-out browser cleanup did not finish successfully")
            _browser_cleanup_failed = True
            _browser_start_pending = False
            return
        if playwright is not None and _playwright is playwright and _playwright_browser is None:
            _playwright = None
        _browser_cleanup_failed = False
        _browser_start_pending = False

    try:
        done, _ = await asyncio.wait({task}, timeout=_BROWSER_CLEANUP_TIMEOUT_SECONDS)
        if not done:
            _browser_start_pending = True
            task.cancel()
            task.add_done_callback(allow_restart_after_cleanup)
            return
        else:
            task.result()
            if playwright is not None and _playwright is playwright and _playwright_browser is None:
                _playwright = None
            _browser_cleanup_failed = False
            _browser_start_pending = False
    except asyncio.CancelledError:
        _browser_start_pending = True
        task.cancel()
        task.add_done_callback(allow_restart_after_cleanup)
        raise
    except Exception as exc:
        _browser_cleanup_failed = True
        _browser_start_pending = False
        raise RuntimeError("browser shutdown was not confirmed; renderer unavailable") from exc


async def _get_browser():
    global _playwright, _playwright_browser
    async with _get_browser_lock():
        if _browser_start_pending:
            raise RuntimeError("previous browser startup is still pending cleanup")
        if _browser_cleanup_failed:
            await _close_browser_locked()
        if _playwright_browser is not None and _playwright_browser.is_connected():
            return _playwright_browser
        await _close_browser_locked()
        from playwright.async_api import async_playwright
        playwright = await _bounded_browser_start(
            async_playwright().start(),
            "Playwright startup",
            lambda value: value.stop(),
        )
        _playwright = playwright
        browser = None
        try:
            browser = await _bounded_browser_start(
                playwright.chromium.launch(headless=True),
                "Chromium launch",
                lambda value: value.close(),
            )
        except BaseException:
            await _bounded_browser_cleanup(playwright.stop(), playwright=playwright)
            raise
        _playwright = playwright
        _playwright_browser = browser
        return browser


async def _close_browser_locked():
    global _playwright, _playwright_browser, _browser_cleanup_task, _browser_cleanup_failed
    browser, playwright = _playwright_browser, _playwright
    if browser is None and playwright is None:
        _browser_cleanup_failed = False
        return
    if _browser_cleanup_task is not None and not _browser_cleanup_task.done():
        raise RuntimeError("previous browser cleanup is still pending")

    async def cleanup():
        cleanup_errors = []
        try:
            if browser is not None:
                try:
                    await browser.close()
                except Exception as exc:
                    logger.exception("关闭渲染浏览器失败")
                    cleanup_errors.append(exc)
        finally:
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception as exc:
                    logger.exception("停止 Playwright 失败")
                    cleanup_errors.append(exc)
        if cleanup_errors:
            raise RuntimeError("browser shutdown was not confirmed") from cleanup_errors[0]

    task = asyncio.create_task(cleanup())
    _browser_cleanup_task = task

    def clear_closed_instance(done):
        global _playwright, _playwright_browser, _browser_cleanup_task, _browser_cleanup_failed
        if done.cancelled():
            if _playwright_browser is browser and _playwright is playwright:
                _browser_cleanup_failed = True
            return
        failure = done.exception()
        if _browser_cleanup_task is done:
            _browser_cleanup_task = None
        if _playwright_browser is browser and _playwright is playwright:
            if failure is None:
                _playwright_browser = None
                _playwright = None
                _browser_cleanup_failed = False
            else:
                _browser_cleanup_failed = True

    task.add_done_callback(clear_closed_instance)
    deadline = asyncio.get_running_loop().time() + _BROWSER_CLEANUP_TIMEOUT_SECONDS
    cancellation = None
    while not task.done():
        try:
            done, _ = await asyncio.wait({task}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            if not done:
                if cancellation is not None:
                    raise cancellation
                raise RuntimeError("browser cleanup deadline exceeded; renderer unavailable")
        except asyncio.CancelledError as exc:
            cancellation = exc
            if asyncio.get_running_loop().time() >= deadline:
                raise
    try:
        task.result()
    except BaseException:
        if _playwright_browser is browser and _playwright is playwright:
            _browser_cleanup_failed = True
        raise
    if _playwright_browser is browser and _playwright is playwright:
        _playwright_browser = None
        _playwright = None
        _browser_cleanup_failed = False
    if _browser_cleanup_task is task:
        _browser_cleanup_task = None
    if cancellation is not None:
        raise cancellation


STYLE_TAG_RE = re.compile(r'\[(/?)(blue|red|bold|large|color|scale)(?:=([^\]]+))?\]')
CODE_RE = re.compile(r'(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`)')
MATH_BLOCK_RE = re.compile(r'\$\$[\s\S]+?\$\$|\$[\s\S]+?\$')
DEFAULT_TEXT_COLOR = (30, 41, 59)
MAX_FALLBACK_INPUT_CHARS = 12000
MAX_FALLBACK_IMAGE_HEIGHT = 4096
MAX_HTML_IMAGE_WIDTH = 1280
MAX_REPLY_IMAGE_BYTES = 512000
HTML_RECOVERY_INPUT_CHARS = 2000
FALLBACK_OMISSION_NOTICE = "... [content omitted; ask for continuation]"
STYLE_COLORS = {
    "blue": (2, 132, 199),
    "red": (220, 38, 38),
}
NAMED_STYLE_COLORS = {
    "black": (17, 24, 39),
    "white": (255, 255, 255),
    "red": (219, 0, 7),
    "blue": (2, 132, 199),
    "green": (22, 163, 74),
    "gold": (215, 191, 106),
    "yellow": (202, 138, 4),
    "orange": (234, 88, 12),
    "purple": (147, 51, 234),
    "pink": (219, 39, 119),
}


def _normalize_css_color(value: str) -> str:
    color = str(value or "").strip().lower()
    if color in NAMED_STYLE_COLORS:
        return color
    if color.startswith("#"):
        raw = color[1:]
        if len(raw) in (3, 6) and all(ch in "0123456789abcdef" for ch in raw):
            return color
    return ""


def _color_to_rgb(value: str):
    color = _normalize_css_color(value)
    if not color:
        return DEFAULT_TEXT_COLOR
    if color in NAMED_STYLE_COLORS:
        return NAMED_STYLE_COLORS[color]
    raw = color[1:]
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    return tuple(int(raw[index:index + 2], 16) for index in (0, 2, 4))


def _normalize_scale(value, default: float = 1.0) -> float:
    try:
        scale = float(str(value or "").strip().lower().rstrip("x"))
    except Exception:
        return default
    return max(0.5, min(5.0, scale)) if math.isfinite(scale) and scale > 0 else default


def _format_scale(value) -> str:
    return "{0:g}".format(_normalize_scale(value))


def _style_wrappers_from_css(style: str) -> list:
    compact = re.sub(r"\s+", "", str(style or "").lower())
    wrappers = []
    if "color:red" in compact or "color:#db0007" in compact or "color:#dc2626" in compact:
        wrappers.append(("[red]", "[/red]"))
    elif "color:blue" in compact or "color:#0284c7" in compact:
        wrappers.append(("[blue]", "[/blue]"))
    else:
        color_match = re.search(r"color:([^;]+)", compact)
        if color_match:
            color = _normalize_css_color(color_match.group(1))
            if color:
                wrappers.append(("[color={0}]".format(color), "[/color]"))
    if "font-weight:bold" in compact or "font-weight:700" in compact or "font-weight:800" in compact:
        wrappers.append(("[bold]", "[/bold]"))
    size_match = re.search(r"font-size:(\d+(?:\.\d+)?)(px|em)", compact)
    if size_match:
        size = float(size_match.group(1))
        if size_match.group(2) == "em":
            wrappers.append(("[scale={0}]".format(_format_scale(size)), "[/scale]"))
        elif size >= 56:
            wrappers.append(("[scale={0}]".format(_format_scale(size / 28.0)), "[/scale]"))
        elif size >= 18:
            wrappers.append(("[large]", "[/large]"))
    return wrappers


def _style_wrappers_from_class(class_name: str) -> list:
    classes = set(str(class_name or "").lower().split())
    wrappers = []
    if "arsenal-red" in classes:
        wrappers.append(("[red]", "[/red]"))
    if "arsenal-blue" in classes:
        wrappers.append(("[blue]", "[/blue]"))
    if "arsenal-bold" in classes:
        wrappers.append(("[bold]", "[/bold]"))
    if "arsenal-large" in classes:
        wrappers.append(("[large]", "[/large]"))
    return wrappers


def _wrap_style_text(text: str, wrappers: list) -> str:
    result = text
    for start, end in reversed(wrappers):
        result = "{0}{1}{2}".format(start, result, end)
    return result


class _InlineStyleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.spans = []

    def handle_starttag(self, tag, attrs):
        if tag != "span":
            self.parts.append(self.get_starttag_text())
            return
        attributes = dict(attrs)
        wrappers = _style_wrappers_from_class(attributes.get("class", ""))
        wrappers += _style_wrappers_from_css(attributes.get("style", ""))
        self.parts.extend(start for start, end in wrappers)
        self.spans.append(wrappers)

    def handle_endtag(self, tag):
        if tag == "span":
            if self.spans:
                self.parts.extend(end for start, end in reversed(self.spans.pop()))
        else:
            self.parts.append("</{0}>".format(tag))

    def handle_data(self, data):
        self.parts.append(data)

    def normalized(self):
        self.close()
        while self.spans:
            self.parts.extend(end for start, end in reversed(self.spans.pop()))
        return "".join(self.parts)


def _outside_code(text: str, transform) -> str:
    return "".join(
        part if index % 2 else transform(part)
        for index, part in enumerate(CODE_RE.split(str(text or "")))
    )


def normalize_inline_style_markup(text: str) -> str:
    def normalize(part):
        parser = _InlineStyleParser()
        parser.feed(part)
        return parser.normalized()

    return _outside_code(text, normalize)


def style_tags_to_html(text: str) -> str:
    normalized = normalize_inline_style_markup(text)
    return _outside_code(normalized, _style_tags_to_html)


def _style_tags_to_html(text: str) -> str:
    prefix = "ARTETA_MATH_BLOCK"
    while prefix in text:
        prefix = "_" + prefix
    math_blocks = []

    def preserve_math(match):
        math_blocks.append(match.group(0))
        return "{0}{1}END".format(prefix, len(math_blocks) - 1)

    normalized = html.escape(MATH_BLOCK_RE.sub(preserve_math, text), quote=False)
    normalized = normalized.replace("[red]", '<span class="arsenal-red">')
    normalized = normalized.replace("[/red]", '</span>')
    normalized = normalized.replace("[blue]", '<span class="arsenal-blue">')
    normalized = normalized.replace("[/blue]", '</span>')
    normalized = normalized.replace("[bold]", '<span class="arsenal-bold">')
    normalized = normalized.replace("[/bold]", '</span>')
    normalized = normalized.replace("[large]", '<span class="arsenal-large">')
    normalized = normalized.replace("[/large]", '</span>')
    normalized = re.sub(
        r'\[color=([^\]]+)\]',
        lambda match: '<span class="arsenal-custom-color" style="color: {0}">'.format(_normalize_css_color(match.group(1)) or "inherit"),
        normalized,
    )
    normalized = normalized.replace("[/color]", '</span>')
    normalized = re.sub(
        r'\[scale=([^\]]+)\]',
        lambda match: '<span class="arsenal-scale" style="font-size: {0}em">'.format(_format_scale(match.group(1))),
        normalized,
    )
    normalized = normalized.replace("[/scale]", '</span>')
    for index, formula in enumerate(math_blocks):
        normalized = normalized.replace("{0}{1}END".format(prefix, index), formula)
    return normalized


def parse_inline_style_chunks(text: str) -> list:
    text = normalize_inline_style_markup(text)
    chunks = []
    state = {"color": DEFAULT_TEXT_COLOR, "bold": False, "large": False, "scale": 1.0}
    stack = []
    pos = 0
    code_ranges = [(code.start(), code.end()) for code in CODE_RE.finditer(text)]
    for match in STYLE_TAG_RE.finditer(text):
        if match.start() > pos:
            chunks.append({
                "text": text[pos:match.start()],
                "color": state["color"],
                "bold": state["bold"],
                "large": state["large"],
                "scale": state["scale"],
            })
        closing, tag, value = match.groups()
        if any(start <= match.start() < end for start, end in code_ranges):
            chunks.append(dict(state, text=match.group(0)))
            pos = match.end()
            continue
        if closing:
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0] == tag:
                    state = stack[index][1]
                    del stack[index:]
                    break
            pos = match.end()
            continue
        stack.append((tag, dict(state)))
        if tag in STYLE_COLORS:
            state["color"] = DEFAULT_TEXT_COLOR if closing else STYLE_COLORS[tag]
        elif tag == "bold":
            state["bold"] = not closing
        elif tag == "large":
            state["large"] = not closing
            state["scale"] = 1.2 if not closing else 1.0
        elif tag == "color":
            state["color"] = DEFAULT_TEXT_COLOR if closing else _color_to_rgb(value)
        elif tag == "scale":
            state["scale"] = 1.0 if closing else _normalize_scale(value)
            state["large"] = False
        pos = match.end()
    if pos < len(text):
        chunks.append({
            "text": text[pos:],
            "color": state["color"],
            "bold": state["bold"],
            "large": state["large"],
            "scale": state["scale"],
        })
    return [chunk for chunk in chunks if chunk["text"]]


def _font_for_chunk(chunk: dict, normal_font, large_font):
    scale = _normalize_scale(chunk.get("scale"), 1.0)
    if scale != 1.0 and hasattr(normal_font, "font_variant"):
        try:
            return normal_font.font_variant(size=max(1, int(normal_font.size * scale)))
        except (OSError, ValueError, AttributeError):
            return normal_font
    return large_font if chunk.get("large") else normal_font


@lru_cache(maxsize=3)
def _sticker_data_uri(path: str) -> str:
    try:
        with open(path, "rb") as image_file:
            payload = base64.b64encode(image_file.read()).decode("ascii")
        return "data:image/webp;base64,{0}".format(payload)
    except OSError as exc:
        logger.warning("回复气泡配图读取失败: %s", exc)
        return ""


def _reply_sticker_data_uri() -> str:
    available = [path for path in REPLY_STICKER_PATHS if os.path.isfile(path)]
    return _sticker_data_uri(random.choice(available)) if available else ""


@lru_cache(maxsize=1)
def _render_asset_paths():
    assets = {}
    for directory, _, filenames in os.walk(RENDER_ASSET_DIR):
        for filename in filenames:
            path = os.path.join(directory, filename)
            relative_path = os.path.relpath(path, RENDER_ASSET_DIR).replace(os.sep, "/")
            assets[RENDER_ASSET_URL + relative_path] = path
    return assets


async def _serve_render_asset(route):
    url = route.request.url
    if url.startswith("data:"):
        await route.continue_()
        return
    path = _render_asset_paths().get(url)
    if path:
        await route.fulfill(path=path)
    else:
        await route.abort()


def _pil_style_chunks(text):
    chunks = []
    for index, part in enumerate(CODE_RE.split(text)):
        if index % 2:
            if part.startswith(("```", "~~~")):
                delimiter = part[:3]
                literal = re.sub(r"^[^\n]*\n", "", part[3:], count=1) if "\n" in part else part[3:]
                if literal.endswith(delimiter):
                    literal = literal[:-3]
            else:
                literal = part[1:-1]
            chunks.append({"text": literal, "color": DEFAULT_TEXT_COLOR, "bold": False, "large": False, "scale": 1.0})
        else:
            normalized = normalize_inline_style_markup(part)
            normalized = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", r"[bold]\1\2[/bold]", normalized)
            pieces = re.split(r"(\$\$[\s\S]*?\$\$|\$[^$\n]+\$|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\])", normalized)
            for piece_index in range(0, len(pieces), 2):
                pieces[piece_index] = re.sub(r"(?<![\w*\\])\*(?!\s)([^*\n]*?\S)\*(?![\w*])", r"[bold]\1[/bold]", pieces[piece_index])
            chunks.extend(parse_inline_style_chunks("".join(pieces)))
    return [chunk for chunk in chunks if chunk["text"]]


def _load_reply_font(size):
    path = _get_chinese_font()
    if path:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, ValueError):
            logger.warning("回复字体不可用，使用 Pillow 默认字体")
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _font_text_width(font, text):
    if hasattr(font, "getlength"):
        return font.getlength(text)
    bounds = font.getbbox(text)
    return bounds[2] - bounds[0]


def _font_text(font, text):
    try:
        font.getbbox(text)
        return text
    except UnicodeEncodeError:
        return text.encode("latin-1", errors="replace").decode("latin-1")


def _missing_glyph(font, character):
    if character.isspace() or ord(character) < 128:
        return False
    try:
        mask = font.getmask(character)
        signature = (mask.size, bytes(mask))
        return any(signature == (missing.size, bytes(missing)) for missing in (
            font.getmask("\uffff"), font.getmask("\ufffd"),
        ))
    except (AttributeError, UnicodeEncodeError):
        return True


def _layout_pil_reply(text, font, large_font, truncated=False):
    truncated = truncated or len(text) > MAX_FALLBACK_INPUT_CHARS
    chunks = _pil_style_chunks(text[:MAX_FALLBACK_INPUT_CHARS])
    lines = []
    line = []
    line_width = 0
    line_height = 0
    used_height = 0
    base_height = font.getbbox("Tg")[3] - font.getbbox("Tg")[1] + 12
    content_budget = MAX_FALLBACK_IMAGE_HEIGHT - 100 - base_height
    for chunk in chunks:
        chunk_font = _font_for_chunk(chunk, font, large_font)
        bounds = chunk_font.getbbox("Tg")
        chunk_height = bounds[3] - bounds[1] + 12
        style = {key: value for key, value in chunk.items() if key != "text"}
        segment = []
        drawable_text = _font_text(chunk_font, chunk["text"])
        truncated = truncated or drawable_text != chunk["text"]
        truncated = truncated or any(_missing_glyph(chunk_font, character) for character in set(drawable_text))
        for char in drawable_text:
            width = _font_text_width(chunk_font, char) if char != "\n" else 0
            if char == "\n" or (line_width and line_width + width > 455):
                if segment:
                    line.append(("".join(segment), style, chunk_font))
                    segment = []
                height = max(line_height, base_height)
                if used_height + height > content_budget:
                    truncated = True
                    break
                lines.append((line, height))
                used_height += height
                line, line_width, line_height = [], 0, 0
            if char != "\n":
                segment.append(char)
                line_width += width
                line_height = max(line_height, chunk_height)
        else:
            if segment:
                line.append(("".join(segment), style, chunk_font))
            continue
        break
    else:
        if line:
            height = max(line_height, base_height)
            if used_height + height <= content_budget:
                lines.append((line, height))
            else:
                truncated = True
    if truncated:
        style = {"color": DEFAULT_TEXT_COLOR, "bold": True}
        lines.append(([(FALLBACK_OMISSION_NOTICE, style, font)], base_height))
    return lines or [([], base_height)]


def _compress_reply_png(screenshot: bytes) -> bytes:
    with Image.open(io.BytesIO(screenshot)) as source:
        palette = source.convert("RGBA").quantize(colors=256, method=Image.Quantize.FASTOCTREE)
        output = io.BytesIO()
        palette.save(output, format="PNG", optimize=True)
        compressed = output.getvalue()
    return compressed if len(compressed) < len(screenshot) else screenshot


def _validate_reply_png(image):
    if len(image) > MAX_REPLY_IMAGE_BYTES:
        raise ValueError("rendered image exceeds delivery byte budget")
    return image


def text_to_reply_bubble(text: str) -> bytes:
    """Return a bounded preview; senders must use render_cream_reply for continuation."""
    return render_reply_bubble_fallback(text)[0]


def render_reply_bubble_fallback(text: str):
    """Return a bounded Cream image and its full text when the image omits content."""
    original = str(text or "")
    clean = normalize_inline_style_markup(original[:MAX_FALLBACK_INPUT_CHARS])
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip() or "…"
    font = _load_reply_font(22)
    large_font = _load_reply_font(27)
    lines = _layout_pil_reply(clean, font, large_font, len(original) > MAX_FALLBACK_INPUT_CHARS)
    omitted = any(
        text_part == FALLBACK_OMISSION_NOTICE
        for line, _ in lines
        for text_part, _, _ in line
    )
    heights = [line_height for line, line_height in lines]
    height = max(178, min(MAX_FALLBACK_IMAGE_HEIGHT, 100 + sum(heights)))
    image = Image.new("RGBA", (REPLY_WIDTH, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((12, 12, REPLY_WIDTH - 12, height - 12), radius=30, fill=(255, 250, 241, 255))
    draw.rounded_rectangle((28, 43, 31, height - 43), radius=2, fill=(219, 0, 7, 255))
    sticker_paths = [path for path in REPLY_STICKER_PATHS if os.path.isfile(path)]
    if sticker_paths:
        try:
            with Image.open(random.choice(sticker_paths)) as source:
                sticker = source.convert("RGBA").resize((88, 88), Image.Resampling.LANCZOS)
            mask = Image.new("L", (88, 88), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, 87, 87), radius=20, fill=255)
            image.paste(sticker, (48, 43), mask)
        except OSError as exc:
            logger.warning("回复气泡配图读取失败: %s", exc)
    y_position = 38
    for line, line_height in lines:
        x_position = 155
        for text_part, style, chunk_font in line:
            text_part = _font_text(chunk_font, text_part)
            fill = tuple(style.get("color", DEFAULT_TEXT_COLOR)) + (255,)
            draw.text((x_position, y_position), text_part, font=chunk_font, fill=fill)
            if style.get("bold"):
                draw.text((x_position + 1, y_position), text_part, font=chunk_font, fill=fill)
            x_position += _font_text_width(chunk_font, text_part)
        y_position += line_height
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return _validate_reply_png(_compress_reply_png(output.getvalue())), original if omitted else None


def text_to_tactical_board(text: str) -> bytes:
    """Compatibility preview; active senders use the continuation-aware Cream API."""
    return text_to_reply_bubble(text)


async def render_cream_reply_with_error(text: str, render_mode: str = "full"):
    try:
        if len(text) > MAX_FALLBACK_INPUT_CHARS:
            raise ValueError("HTML input exceeds bounded preview")
        rendered_source = style_tags_to_html(text)
        image = await html_to_image(rendered_source, render_mode=render_mode)
        return image, html_reply_continuation(text, image, rendered_source), None
    except Exception as primary_error:
        logger.warning("Cream HTML renderer failed; using bounded PIL fallback: %s", type(primary_error).__name__)
        image, continuation = await asyncio.get_running_loop().run_in_executor(
            None, render_reply_bubble_fallback, text,
        )
        return image, continuation, primary_error


async def render_cream_reply(text: str, render_mode: str = "full"):
    image, continuation, _render_error = await render_cream_reply_with_error(text, render_mode)
    return image, continuation


def html_reply_continuation(text, image, rendered_source=None):
    if len(image) > MAX_REPLY_IMAGE_BYTES:
        raise ValueError("HTML image exceeds delivery byte budget")
    if html_reply_image_is_complete(image, rendered_source if rendered_source is not None else text):
        return None
    return text if len(text) > HTML_RECOVERY_INPUT_CHARS else None


def _mark_complete_reply_png(image, source):
    digest = hashlib.sha256(str(source).encode("utf-8")).hexdigest()
    with Image.open(io.BytesIO(image)) as source_image:
        output = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("arteta_complete_reply_sha256", digest)
        source_image.save(output, format="PNG", pnginfo=metadata)
    return _validate_reply_png(output.getvalue())


def html_reply_image_is_complete(image, source):
    if not image:
        return False
    try:
        with Image.open(io.BytesIO(image)) as rendered:
            expected = hashlib.sha256(str(source).encode("utf-8")).hexdigest()
            return rendered.info.get("arteta_complete_reply_sha256") == expected
    except (OSError, ValueError):
        return False


async def html_to_image(markdown_text: str, render_mode: str = "full") -> bytes:
    """将 Markdown 文本渲染为图片（支持 KaTeX 公式 + 代码高亮）"""
    if len(markdown_text) > MAX_FALLBACK_INPUT_CHARS:
        raise ValueError("HTML input exceeds bounded preview")
    source_text = markdown_text
    markdown_text = normalize_math_delimiters(markdown_text)
    env = _get_template_env()
    template = env.get_template(TEMPLATE_FILE)
    html_content = template.render(
        text=markdown_text,
        sticker_image_data_uri=_reply_sticker_data_uri(),
        render_mode=render_mode,
    )

    browser = await _get_browser()
    page = await browser.new_page(
        viewport={"width": REPLY_WIDTH, "height": 800},
        device_scale_factor=1
    )
    try:
        await page.route("**/*", _serve_render_asset)
        await page.set_content(html_content, wait_until="networkidle", timeout=15000)
        await page.wait_for_function("window.__RENDERED__ === true", timeout=15000)
        content_width = await page.evaluate("Math.max(640, document.body.scrollWidth)")
        if content_width > MAX_HTML_IMAGE_WIDTH:
            raise ValueError("HTML dimensions exceed bounded preview")
        if content_width > REPLY_WIDTH:
            await page.evaluate("width => document.body.style.width = width + 'px'", content_width)
        content_height = await page.evaluate("Math.ceil(document.body.getBoundingClientRect().height)")
        if content_width > MAX_HTML_IMAGE_WIDTH or content_height > MAX_FALLBACK_IMAGE_HEIGHT:
            raise ValueError("HTML dimensions exceed bounded preview")
        await page.set_viewport_size({"width": content_width, "height": max(1, content_height)})

        screenshot = await page.locator("body").screenshot(
            type="png",
            omit_background=True,
            animations="disabled",
        )
        if len(screenshot) > MAX_REPLY_IMAGE_BYTES:
            raise ValueError("HTML image exceeds delivery byte budget")
        loop = asyncio.get_running_loop()
        image = _validate_reply_png(await loop.run_in_executor(None, _compress_reply_png, screenshot))
        if render_mode == "full":
            image = _mark_complete_reply_png(image, source_text)
        return image
    finally:
        await page.close()


def _get_chinese_font():
    """获取中文字体路径"""
    font_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "msyh.ttc")
    if os.path.exists(font_path):
        return font_path
    for p in ["C:/Windows/Fonts/msyh.ttc", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
              "/home/arteta/.fonts/msyh.ttc", "/opt/arteta_bot/msyh.ttc"]:
        if os.path.exists(p):
            return p
    return None


def favorability_bar_chart(data: list, title: str = "信任度排行", bar_color: tuple = (0.859, 0.0, 0.027)) -> bytes:
    """绘制横向柱状图。data 为 [(nickname, favorability, level, user_id), ...]"""
    return _do_bar_chart(data, title, bar_color)


def _do_bar_chart(data: list, title: str, bar_color: tuple) -> bytes:
    import matplotlib

    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.font_manager import FontProperties

    with matplotlib.rc_context({"text.usetex": False}):
        return _render_bar_chart(data, title, bar_color, Figure, FigureCanvasAgg, FontProperties)


def _render_bar_chart(data: list, title: str, bar_color: tuple, Figure, FigureCanvasAgg, FontProperties) -> bytes:

    font_path = _get_chinese_font()
    font_prop = FontProperties(fname=font_path) if font_path else None

    # 反转：数据从 DB 按降序查出，最高排第一。反转后最高在图表顶部显示
    data = list(reversed(data))

    n = len(data)
    fig_height = max(3, n * 0.55)
    fig = Figure(figsize=(14, fig_height))
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    fig.patch.set_facecolor('#F8FAFC')
    ax.set_facecolor('#F8FAFC')

    names, values, levels, colors = [], [], [], []
    for item in data:
        if len(item) == 4:
            nickname, fav, level, user_id = item
        else:
            nickname, fav, level = item
            user_id = ""
        # 不截断昵称，留给 tight_layout + left margin 处理显示空间
        display_name = nickname
        names.append(display_name)
        values.append(fav)
        levels.append(level)
        colors.append('#F59E0B' if user_id == '2648955710' else bar_color)

    y_pos = range(n)

    # 绘制横向柱状图
    ax.barh(y_pos, values, height=0.6, color=colors, edgecolor='white', linewidth=0.5)

    # 右侧标注数值和等级
    max_val = max(abs(v) for v in values)
    offset = max_val * 0.02 if max_val > 0 else 1
    for i, (v, lvl) in enumerate(zip(values, levels)):
        label = f"{v}  ({lvl})"
        ax.text(v + offset if v >= 0 else v - offset * 3,
                i, label, va='center', fontsize=11, color='#1E293B',
                fontproperties=font_prop)

    # Y 轴标签
    ax.set_yticks(y_pos)
    ax.set_yticklabels(names, fontsize=12, color='#1E293B')
    if font_prop:
        for label in ax.get_yticklabels():
            label.set_fontproperties(font_prop)

    # 给左侧昵称和右侧数值留空间，不用 tight_layout 以避免与 subplots_adjust 冲突
    max_name_len = max((len(n) for n in names), default=0)
    left_margin = max(0.12, 0.12 + (max_name_len - 10) * 0.015)
    fig.subplots_adjust(left=left_margin, right=0.92)

    # 隐藏上/右边框
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.spines['left'].set_color('#CBD5E1')
    ax.spines['bottom'].set_color('#CBD5E1')

    # X 轴网格线
    ax.xaxis.grid(True, alpha=0.3, color='#CBD5E1')
    ax.set_axisbelow(True)

    # 标题 + 装饰红线
    if font_prop:
        ax.text(0.5, 1.08, title, transform=ax.transAxes, ha='center', va='bottom',
                fontsize=20, fontweight='bold', color='#DB0007', fontproperties=font_prop)
    else:
        ax.text(0.5, 1.08, title, transform=ax.transAxes, ha='center', va='bottom',
                fontsize=20, fontweight='bold', color='#DB0007')
    ax.plot([0, 1], [1.04, 1.04], transform=ax.transAxes, color='#DB0007', linewidth=3, clip_on=False)

    buf = io.BytesIO()
    try:
        fig.savefig(buf, format='png', dpi=150, bbox_inches='tight', facecolor=fig.get_facecolor())
        return buf.getvalue()
    finally:
        fig.clear()


async def close_browser():
    async with _get_browser_lock():
        await _close_browser_locked()


def normalize_math_delimiters(text: str) -> str:
    """将 \\(...\\) 和 \\[...\\] 统一为 $...$ 和 $$...$$（KaTeX 只认 $ 定界符）"""
    # 用拼接方式避免 Python 3.13 Windows 上 r"\\\[" 吃掉反斜杠的 tokenizer bug
    _BS = chr(92)
    text = re.sub(_BS + _BS + _BS + "[" + r"([\s\S]*?)" + _BS + _BS + _BS + "]", r'$$\1$$', text)
    text = re.sub(_BS + _BS + _BS + "(" + r"([\s\S]*?)" + _BS + _BS + _BS + ")", r'$\1$', text)
    return text


def needs_html_render(text: str) -> bool:
    """检测文本是否包含需要 HTML 渲染的内容（公式或代码块）"""
    text = normalize_math_delimiters(text)
    if '```' in text:
        return True
    if re.search(r'\$[^$]+\$', text):
        return True
    if re.search(r'(?m)^    ', text):
        return True
    if re.search(r'(?m)^ {0,3}(?:#{1,6}\s|>\s|[-*+]\s|\d+[.)]\s)', text):
        return True
    if re.search(r'(?m)^\s*\|?.+\|.+\|?\s*$\n^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$', text):
        return True
    if re.search(r'(?<![\\*])\*\*?[^*\n]+\*\*?(?!\*)|(?<!_)_[^_\n]+_(?!_)|!?\[[^\]\n]+\]\([^)\n]+\)', text):
        return True
    return False

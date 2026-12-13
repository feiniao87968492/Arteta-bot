import math


ALLOWED_TARGETS = {"reply_body", "agent_trace_title", "agent_trace_tool_label", "agent_trace_detail"}
NAMED_COLORS = {
    "black": "#111827", "white": "#ffffff", "red": "#db0007", "blue": "#0284c7",
    "green": "#16a34a", "gold": "#d7bf6a", "yellow": "#ca8a04", "orange": "#ea580c",
    "purple": "#9333ea", "pink": "#db2777",
}


def normalize_color(color: str) -> str:
    value = str(color or "").strip().lower()
    if not value or value == "none" or value in NAMED_COLORS:
        return value
    raw = value[1:] if value.startswith("#") else value
    if len(raw) in (3, 6) and all(char in "0123456789abcdef" for char in raw):
        return "#" + raw
    raise ValueError("unsupported ui color")


def normalize_font_scale(font_scale) -> float:
    if font_scale is None or font_scale == "":
        return 0.0
    if isinstance(font_scale, bool):
        raise ValueError("unsupported ui font_scale")
    value = str(font_scale).strip().lower()
    if value.endswith("x"):
        value = value[:-1]
    elif value.endswith("%"):
        value = str(float(value[:-1]) / 100.0)
    scale = float(value)
    if not math.isfinite(scale) or not 0 < scale <= 10:
        raise ValueError("unsupported ui font_scale")
    return scale


def normalize_font_size(font_size: str):
    value = str(font_size or "").strip().lower()
    if not value or value in ("normal", "large"):
        return value, 0.0
    return "", normalize_font_scale(value)


def normalize_style(value, allow_metadata=False):
    if not isinstance(value, dict):
        raise ValueError("render style must be an object")
    allowed = {"color", "bold", "font_size", "font_scale"}
    if not allow_metadata and set(value) - allowed:
        raise ValueError("unsupported render style field")
    result = dict(value)
    if "color" in result:
        result["color"] = normalize_color(result["color"])
    if "bold" in result and not isinstance(result["bold"], bool):
        raise ValueError("render bold must be boolean")
    if "font_size" in result:
        size, scale = normalize_font_size(result["font_size"])
        if scale:
            result.pop("font_size")
            result["font_scale"] = scale
        else:
            result["font_size"] = size
    if "font_scale" in result:
        scale = normalize_font_scale(result["font_scale"])
        if not scale:
            raise ValueError("render font_scale is required")
        result["font_scale"] = scale
        result.pop("font_size", None)
    return result


def merge_style(current, patch):
    result = dict(current)
    if "font_size" in patch:
        result.pop("font_scale", None)
    if "font_scale" in patch:
        result.pop("font_size", None)
    result.update(patch)
    return result

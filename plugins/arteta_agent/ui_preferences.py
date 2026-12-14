import re

from . import behavior_policy
from .policy.styles import ALLOWED_TARGETS, NAMED_COLORS, normalize_color, normalize_font_scale, normalize_font_size

COLOR_MARKERS = {
    "blue": ("[blue]", "[/blue]"),
    "red": ("[red]", "[/red]"),
    "none": ("", ""),
}

FONT_SIZE_MARKERS = {
    "normal": ("", ""),
    "large": ("[large]", "[/large]"),
}

CHINESE_NUMBERS = {
    "一": 1,
    "两": 2,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def extract_font_scale_from_text(text: str) -> float:
    value = str(text or "")
    compact = value.replace(" ", "").lower()
    match = re.search(r"(\d+(?:\.\d+)?)(?:倍|x)", compact)
    if match:
        return float(match.group(1))
    match = re.search(r"(\d+(?:\.\d+)?)%", compact)
    if match:
        return float(match.group(1)) / 100.0
    for word, number in CHINESE_NUMBERS.items():
        if "{0}倍".format(word) in value:
            return float(number)
    return 0.0


def set_group_preference(group_id: str, target: str, color: str = "", bold=None, font_size: str = "", font_scale=None, allow_hard_override=False) -> dict:
    target = str(target or "").strip()
    color = normalize_color(color)
    font_size, parsed_scale = normalize_font_size(font_size)
    explicit_scale = normalize_font_scale(font_scale)
    scale = explicit_scale or parsed_scale
    if target not in ALLOWED_TARGETS:
        raise ValueError("unsupported ui target: {0}".format(target))
    current = {}
    if color:
        current["color"] = color
    if bold is not None:
        current["bold"] = bold
    if font_size:
        current["font_size"] = font_size
        current.pop("font_scale", None)
    if scale:
        current["font_scale"] = scale
        current.pop("font_size", None)
    return behavior_policy.set_render_preference(group_id, target, current, allow_hard_override=allow_hard_override)["value"]


def set_phrase_preference(group_id: str, phrase: str, color: str = "", bold=None, font_size: str = "", font_scale=None, allow_hard_override=False) -> dict:
    phrase = str(phrase or "").strip()
    if not phrase:
        raise ValueError("empty ui phrase")
    color = normalize_color(color)
    font_size, parsed_scale = normalize_font_size(font_size)
    explicit_scale = normalize_font_scale(font_scale)
    scale = explicit_scale or parsed_scale
    rule = {}
    if color:
        rule["color"] = color
    if bold is not None:
        rule["bold"] = bold
    if font_size:
        rule["font_size"] = font_size
        rule.pop("font_scale", None)
    if scale:
        rule["font_scale"] = scale
        rule.pop("font_size", None)
    return behavior_policy.set_phrase_style(group_id, phrase, rule, allow_hard_override=allow_hard_override)


def detect_phrase_style_preference(text: str) -> dict:
    value = str(text or "").strip()
    if not value or re.search(r"[\r\n。；;]", value):
        return {}
    if any(marker in value for marker in ("为什么", "为何", "是否")):
        return {}
    value = re.sub(r"^(?:以后)?(?:在)?回复(?:里|中|时)?[，,、]\s*", "", value)
    is_reply_style = value != str(text or "").strip()
    value = re.sub(
        r"^(?:(?:我想(?:要)?|能不能|可以(?:帮我)?|请|麻烦|帮我|劳驾)\s*)*(?:把|将|让)\s*",
        "",
        value,
    )
    if re.match(r"^(?:(?:请|麻烦|帮我)\s*)*(?:分析|解释|总结|看看|引用|复述)", value):
        return {}
    phrase_match = re.match(
        r"""(?:["“']([^"”']+)["”']\s*(?:这个名字|这个词|这个短语|这句话)?|([^，,。；;：:！？?\n]{1,40}?)\s*(?:这个名字|这个词|这个短语|这句话))""",
        value,
    )
    if not phrase_match:
        return {}
    phrase = (phrase_match.group(1) or phrase_match.group(2)).strip()
    if not phrase:
        return {}
    style_text = value[phrase_match.end():]
    style_text = re.sub(r"[，,]?\s*(?:好吗|好么|可以吗|可以么|行吗|行么)[?？]?$", "", style_text)
    if re.search(r"[吗么嘛]\s*$|[?？]", style_text):
        return {}
    if not is_reply_style and not re.match(r"\s*(?:改成|换成|设为|设置为|标成|显示为|加粗|放大|标红|标蓝)", style_text):
        return {}
    color = ""
    hex_match = re.search(r"(?:#\s*|(?:颜色|色值)(?:是|为|设为|改成|[:：])\s*#?|(?:改成|换成|设为|设置为|标成|显示为)\s*#?)([0-9a-fA-F]{6}|[0-9a-fA-F]{3})(?![0-9a-fA-F]|\s*(?:%|倍|[xX]))", style_text)
    if hex_match:
        color = "#{0}".format(hex_match.group(1).lower())
    if "标红" in style_text or "红色" in style_text or "紅色" in style_text:
        color = "red"
    elif "标蓝" in style_text or "蓝色" in style_text or "藍色" in style_text:
        color = "blue"
    elif "深绿" in style_text or "深綠" in style_text or "dark green" in style_text.lower():
        color = "#006400"
    elif "浅绿" in style_text or "淺綠" in style_text or "light green" in style_text.lower():
        color = "#86efac"
    elif "亮绿" in style_text or "亮綠" in style_text:
        color = "#22c55e"
    elif "绿色" in style_text or "綠色" in style_text:
        color = "green"
    elif "金色" in style_text:
        color = "gold"
    bold = True if ("加粗" in style_text or "粗体" in style_text or "粗體" in style_text) else None
    scale = extract_font_scale_from_text(style_text)
    if not color and bold is None and not scale:
        return {}
    out = {"phrase": phrase}
    if color:
        out["color"] = color
    if bold is not None:
        out["bold"] = bold
    if scale:
        out["font_scale"] = scale
    return out


def get_group_preference(group_id: str, target: str) -> dict:
    return behavior_policy.get_render_preference(group_id, target)


def get_phrase_preferences(group_id: str) -> list:
    return behavior_policy.get_phrase_styles(group_id)


def _policy_value(group_id: str, key: str):
    return behavior_policy.get_group_policy(group_id, key).get("value")


def _split_target_names(value) -> list:
    if isinstance(value, list):
        items = value
    else:
        items = re.split(r"[、,，;；\n]+", str(value or ""))
    names = []
    for item in items:
        name = str(item or "").strip().strip("`'\"“”")
        if name:
            names.append(name)
    return names


def _name_highlight_rules(group_id: str) -> list:
    raw_pref = _policy_value(group_id, "render.reply_body.name_highlight")
    if isinstance(raw_pref, dict):
        pref = dict(raw_pref)
        names_policy = behavior_policy.get_group_policy(group_id, "render.reply_body.target_names")
        names = _split_target_names(names_policy.get("value") if names_policy else pref.get("target_names"))
    else:
        pref = {"color": raw_pref}
        names = _split_target_names(_policy_value(group_id, "render.reply_body.target_names"))
    color = normalize_color(pref.get("color") or "")
    if not color or color == "none":
        return []
    base_rule = dict(pref)
    base_rule["color"] = color
    base_rule.pop("target_names", None)
    return [dict(base_rule, phrase=name) for name in names]


def _wrap_with_preference(text: str, pref: dict) -> str:
    color = str(pref.get("color") or "").lower()
    font_scale = pref.get("font_scale")
    font_size = str(pref.get("font_size") or "").lower()
    wrappers = []
    if color in COLOR_MARKERS:
        color_start, color_end = COLOR_MARKERS.get(color, ("", ""))
    elif color and color != "none":
        color_start, color_end = ("[color={0}]".format(color), "[/color]")
    else:
        color_start, color_end = ("", "")
    if color_start:
        wrappers.append((color_start, color_end))
    if pref.get("bold") is True:
        wrappers.append(("[bold]", "[/bold]"))
    if font_scale:
        wrappers.append(("[scale={0:g}]".format(float(font_scale)), "[/scale]"))
    else:
        size_start, size_end = FONT_SIZE_MARKERS.get(font_size, ("", ""))
        if size_start:
            wrappers.append((size_start, size_end))
    styled = text
    for start, end in reversed(wrappers):
        styled = "{0}{1}{2}".format(start, styled, end)
    return styled


def snapshot_text_preferences(group_id: str, policy_snapshot=None) -> dict:
    policy_snapshot = policy_snapshot or behavior_policy.snapshot_policy_state(group_id)
    with behavior_policy.policy_read_snapshot(policy_snapshot):
        return {
            "group_id": str(group_id),
            "rules": get_phrase_preferences(group_id) + _name_highlight_rules(group_id),
            "body": get_group_preference(group_id, "reply_body"),
        }


def apply_text_preferences(text: str, group_id: str, snapshot=None) -> str:
    result = str(text or "")
    if not isinstance(snapshot, dict) or snapshot.get("group_id") != str(group_id):
        snapshot = snapshot_text_preferences(group_id)
    rules = snapshot["rules"]
    rules = sorted(rules, key=lambda item: len(str(item.get("phrase") or "")), reverse=True)
    for rule in rules:
        phrase = str(rule.get("phrase") or "").strip()
        if not phrase or phrase not in result:
            continue
        styled = _wrap_with_preference(phrase, rule)
        result = result.replace(phrase, styled)
    # Apply group-level reply styling after phrase rules so explicit phrase
    # styles still stay inside the final whole-reply wrapper.
    result = _wrap_with_preference(result, snapshot["body"])
    return result


def apply_group_style(text: str, group_id: str, target: str) -> str:
    pref = get_group_preference(group_id, target)
    color = str(pref.get("color") or "").lower()
    font_size = str(pref.get("font_size") or "").lower()
    font_scale = pref.get("font_scale")
    return _wrap_with_preference(text, {
        "color": color,
        "bold": pref.get("bold"),
        "font_size": font_size,
        "font_scale": font_scale,
    })

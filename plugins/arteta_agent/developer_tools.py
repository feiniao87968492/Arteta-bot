import os
import re
from typing import Set


DEVELOPER_TOOLS = frozenset({"read_logs", "check_config", "run_verify_suite"})
DEVELOPER_MODE_ENV = "ARTETA_AGENT_DEVELOPER_MODE"


def developer_tools_allowed(ctx=None) -> bool:
    if os.environ.get(DEVELOPER_MODE_ENV, "").strip().lower() != "true":
        return False
    if ctx is None or not ctx.is_admin or ctx.bot is None or ctx.event is None:
        return False
    event_user = str(getattr(ctx.event, "user_id", "") or "")
    event_group = str(getattr(ctx.event, "group_id", "") or "")
    if not event_user or event_user != str(ctx.user_id):
        return False
    if ctx.is_group:
        if not event_group or event_group != str(ctx.group_id):
            return False
    elif event_group or str(ctx.group_id or "") not in {"", "private"}:
        return False
    extra = ctx.extra or {}
    return not (extra.get("public_information_only") or extra.get("dashboard_simulation"))


def denied_developer_tools(ctx=None) -> Set[str]:
    return set() if developer_tools_allowed(ctx) else set(DEVELOPER_TOOLS)


def require_developer_tools(ctx) -> None:
    if not developer_tools_allowed(ctx):
        raise PermissionError("Operational Agent tools require server developer mode and a live administrator context; use authenticated Dashboard operations.")


def redact_operational_text(text: str) -> str:
    value = str(text)
    for key, secret in os.environ.items():
        if secret and any(part in key.upper() for part in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            value = value.replace(secret, "<masked>")
    value = re.sub(
        r"(?i)(\b(?:authorization\s*[:=]\s*)?bearer\s+)[^\s,'\"}]+",
        r"\1<masked>",
        value,
    )
    return re.sub(
        r"(?i)([\"']?\b[\w.-]*(?:key|token|secret|password|cookie)[\w.-]*[\"']?\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}]+)",
        r"\1<masked>",
        value,
    )

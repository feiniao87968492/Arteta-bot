from dataclasses import dataclass, field
from typing import Any, Dict, Optional

try:
    from nonebot.adapters.onebot.v11 import Bot, MessageEvent
except Exception:  # pragma: no cover - keeps pure unit tests independent of NoneBot.
    Bot = Any
    MessageEvent = Any


@dataclass
class ToolContext:
    bot: Optional[Bot]
    event: Optional[MessageEvent]
    user_id: str
    group_id: str
    nickname: str = ""
    raw_message: str = ""
    reply_text: str = ""
    image_analysis: str = ""
    is_group: bool = True
    is_admin: bool = False
    request_id: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


class PublicInformationContext(ToolContext):
    def __init__(self, bot=None, event=None, user_id="", group_id="", nickname="", raw_message="",
                 reply_text="", image_analysis="", is_group=False, is_admin=False, request_id="", extra=None):
        super().__init__(bot=None, event=None, user_id="", group_id="", is_group=False,
                         is_admin=False, nickname=nickname, raw_message=raw_message,
                         reply_text=reply_text, image_analysis=image_analysis, request_id=request_id,
                         extra=extra if extra is not None else {"public_information_only": True})


def is_context_free_public_read(ctx):
    return (isinstance(ctx, PublicInformationContext) and ctx.bot is None and ctx.event is None
            and not ctx.user_id and not ctx.group_id and not ctx.is_group and not ctx.is_admin)

import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from dashboard.api.schemas import ok
from dashboard.api.security import require_verified_auth
from dashboard.api.services.audit_service import AuditService
from dashboard.api.config import get_settings
from dashboard.api.services.bot_chat_service import BotChatService

router = APIRouter(prefix="/api/bot-chat", tags=["bot-chat"], dependencies=[Depends(require_verified_auth)])


class BotChatRequest(BaseModel):
    message: str = Field("", max_length=32000)
    group_id: str = Field("dashboard", max_length=128)
    user_id: str = Field("dashboard-user", max_length=128)
    nickname: str = Field("Dashboard 球员", max_length=128)
    quoted_text: str = Field("", max_length=32000)
    images: List[str] = Field(default_factory=list, max_length=4)
    request_id: str = Field("", max_length=128, pattern=r"^(?:[A-Za-z0-9_-]{8,128})?$")

    class Config:
        extra = "forbid"


@router.post("/messages")
async def send_message(request: BotChatRequest, identity=Depends(require_verified_auth)):
    if not request.message.strip() and not request.images:
        raise HTTPException(status_code=400, detail="message or images required")
    result = await BotChatService().reply(
        request.message,
        request.group_id,
        request.user_id,
        request.nickname,
        images=request.images,
        **({"request_id": request.request_id, "actor_id": identity["sub"]} if request.request_id else {"actor_id": identity["sub"]}),
        **({"quoted_text": request.quoted_text} if request.quoted_text else {}),
    )
    try:
        AuditService(get_settings().audit_log_path).record("bot_chat.message", result["group_id"], "ok")
    except Exception as exc:
        logging.getLogger(__name__).warning("%s", type(exc).__name__)
        result["audit_status"] = "failed"
    return ok(result)

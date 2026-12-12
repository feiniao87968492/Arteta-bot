from typing import Dict

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from dashboard.api.config import get_settings
from dashboard.api.schemas import ok, fail
from dashboard.api.security import require_verified_auth
from dashboard.api.services.audit_service import AuditService
from dashboard.api.services.env_service import EnvService
from dashboard.api.services.connectivity_service import ConnectivityError, ConnectivityService


router = APIRouter(prefix="/api/config", tags=["config"])


class ConnectivityRequest(BaseModel):
    class Config:
        extra = "forbid"


def _connectivity_service() -> ConnectivityService:
    return ConnectivityService(EnvService(get_settings().env_file, []))


@router.get("/providers")
def providers(auth: Dict[str, str] = Depends(require_verified_auth)):
    return ok(_connectivity_service().list_providers())


@router.post("/providers/{provider_id}/test")
async def test_provider(
    provider_id: str,
    request: ConnectivityRequest,
    auth: Dict[str, str] = Depends(require_verified_auth),
):
    audit = AuditService(get_settings().audit_log_path)
    try:
        result = await _connectivity_service().test(provider_id)
    except ConnectivityError as exc:
        audit.record("provider.test", provider_id, "failed")
        return JSONResponse(status_code=400, content=fail("connectivity_failed", str(exc)))
    audit.record("provider.test", provider_id, "ok")
    return ok(result)

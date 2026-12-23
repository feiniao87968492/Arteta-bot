import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, constr

from dashboard.api.config import REPO_ROOT, get_settings
from dashboard.api.schemas import ok
from dashboard.api.security import require_verified_ops_auth
from dashboard.api.services.audit_service import AuditService
from dashboard.api.services.verify_service import (
    ALLOWED_SUITES,
    MAX_VERIFY_CASE_LENGTH,
    MAX_VERIFY_CASES,
    MAX_VERIFY_SUITES,
    ArtifactStorageUnavailable,
    VerificationAccessDenied,
    VerificationCancelled,
    VerifyService,
)

MAX_VERIFY_REQUEST_BYTES = 384 * 1024
SuiteName = constr(max_length=max(map(len, ALLOWED_SUITES)))
CaseName = constr(max_length=MAX_VERIFY_CASE_LENGTH)


class VerifyRequest(Request):
    async def stream(self):
        received = 0
        async for chunk in super().stream():
            received += len(chunk)
            if received > MAX_VERIFY_REQUEST_BYTES:
                raise HTTPException(status_code=413, detail="Verification request body exceeds size limit")
            yield chunk


class VerifyRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            return await handler(VerifyRequest(request.scope, request.receive))

        return handle


router = APIRouter(
    prefix="/api/verify",
    tags=["verify"],
    dependencies=[Depends(require_verified_ops_auth)],
    route_class=VerifyRoute,
)
service = VerifyService(REPO_ROOT)


class StartVerifyRequest(BaseModel):
    suites: List[SuiteName] = Field(default_factory=lambda: ["core"], max_items=MAX_VERIFY_SUITES)
    cases: List[CaseName] = Field(default_factory=list, max_items=MAX_VERIFY_CASES)
    online: bool = False
    allow_side_effects: bool = False


@router.post("/runs")
def start_run(request: StartVerifyRequest):
    if get_settings().readonly:
        raise HTTPException(status_code=403, detail="readonly mode")
    try:
        run_id = service.start_run(request.suites, request.cases, request.online, request.allow_side_effects)
    except VerificationAccessDenied:
        raise HTTPException(status_code=403, detail="Verification access was revoked before launch")
    except VerificationCancelled:
        raise HTTPException(status_code=409, detail="Verification was cancelled before launch")
    except OSError:
        raise HTTPException(status_code=503, detail="Verification artifact storage unavailable")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        status = service.get_run(run_id)["status"]
    except (AttributeError, KeyError, OSError, ValueError):
        status = "unknown"
    try:
        AuditService(get_settings().audit_log_path).record("verify.start", run_id, status)
    except Exception as exc:
        logging.getLogger(__name__).warning("%s", type(exc).__name__)
        return ok({"run_id": run_id, "status": status, "audit_status": "failed", "warning": "Verification run retained; audit persistence failed. Inspect this run; do not start again."})
    return ok({"run_id": run_id, "status": status, "audit_status": "recorded"})


@router.get("/runs")
def list_runs():
    try:
        return ok(service.list_runs(limit=50))
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail="Verification run discovery unavailable; inspect artifact capacity")


@router.get("/runs/{run_id}/events")
def events(run_id: str):
    def event_stream():
        try:
            for line in service.stream_lines(run_id):
                yield "data: " + line.replace("\n", " ") + "\n\n"
        except KeyError:
            yield "data: verification run unavailable\n\n"
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Verification event stream unavailable (%s)", type(exc).__name__)
            yield "data: verification artifacts unavailable; inspect this run before retry\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/latest-report")
def latest_report():
    try:
        return ok(service.latest_report())
    except ArtifactStorageUnavailable:
        raise HTTPException(status_code=503, detail="Verification artifact storage unavailable")

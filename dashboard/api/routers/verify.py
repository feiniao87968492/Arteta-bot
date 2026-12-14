import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from dashboard.api.config import REPO_ROOT, get_settings
from dashboard.api.schemas import ok
from dashboard.api.security import require_verified_ops_auth
from dashboard.api.services.audit_service import AuditService
from dashboard.api.services.verify_service import ArtifactStorageUnavailable, VerificationAccessDenied, VerificationCancelled, VerifyService

router = APIRouter(prefix="/api/verify", tags=["verify"], dependencies=[Depends(require_verified_ops_auth)])
service = VerifyService(REPO_ROOT)


class StartVerifyRequest(BaseModel):
    suites: List[str] = ["core"]
    cases: List[str] = []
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

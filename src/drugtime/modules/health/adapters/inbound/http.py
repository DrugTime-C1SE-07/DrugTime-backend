from datetime import timedelta
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from drugtime.modules.health.adapters.outbound.probes import LiveProbes
from drugtime.modules.health.application.check import is_ready, readiness
from drugtime.shared.clock import now
from drugtime.shared.config import get_settings

router = APIRouter(prefix="/health", tags=["health"])


class HealthLiveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]


class HealthReadyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    database: bool
    redis: bool
    worker_heartbeat: bool


@router.get("/live", response_model=HealthLiveResponse, operation_id="getHealthLive")
def live() -> HealthLiveResponse:
    """Liveness: tiến trình còn phục vụ được request."""
    return HealthLiveResponse(status="ok")


@router.get(
    "/ready",
    responses={
        200: {"model": HealthReadyResponse},
        503: {"model": HealthReadyResponse},
    },
    operation_id="getHealthReady",
)
def ready() -> JSONResponse:
    """Readiness (CD4): database, heartbeat Worker; Redis chỉ báo trạng thái (CD10 §5)."""
    result = readiness(
        LiveProbes(), now(), timedelta(seconds=get_settings().heartbeat_max_age_seconds)
    )
    return JSONResponse(result, status_code=200 if is_ready(result) else 503)

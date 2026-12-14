from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.deps import get_event_bus, require_owner
from app.core.event_bus import EventBus
from app.modules.server.application.runtime_drain import (
    DrainOutcome,
    DrainPreview,
    RuntimeDrainService,
)

router = APIRouter(prefix="/api/v1/runtime", tags=["runtime"])
_service = RuntimeDrainService()


class DrainRequest(BaseModel):
    confirmation: str = Field(min_length=43, max_length=43)


class DrainResponse(BaseModel):
    results: list[DrainOutcome]


@router.get("/drain")
async def preview_runtime_drain(
    actor: Annotated[dict, Depends(require_owner())],
) -> DrainPreview:
    return await _service.preview(actor["user_id"])


@router.post("/drain")
async def execute_runtime_drain(
    body: DrainRequest,
    actor: Annotated[dict, Depends(require_owner())],
    events: Annotated[EventBus, Depends(get_event_bus)],
) -> DrainResponse:
    return DrainResponse(
        results=await _service.execute(actor["user_id"], body.confirmation, events)
    )

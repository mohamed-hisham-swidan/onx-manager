import os
import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import require_admin_or_owner
from app.core.version import get_app_version
from app.services import native_update

router = APIRouter(prefix="/api/v1/update", tags=["update"])
require_update_admin = require_admin_or_owner("admin:full")


class ReleaseSelection(BaseModel):
    tag: str = Field(max_length=40)
    sha256: str = Field(min_length=64, max_length=64)


@router.get("")
def status(_: Annotated[dict, Depends(require_update_admin)]) -> dict:
    native = os.environ.get("ONX_NATIVE_ROOT")
    return {
        "current": f"v{get_app_version()}",
        "native": bool(native),
        "receipt": native_update.active(Path(native)) or None if native else None,
    }


@router.post("/preview")
def preview(selection: ReleaseSelection, _: Annotated[dict, Depends(require_update_admin)]) -> dict:
    native = os.environ.get("ONX_NATIVE_ROOT")
    if not native:
        raise HTTPException(409, "Use manual release instructions for this deployment")
    try:
        return native_update.authorize(Path(native), selection.tag, selection.sha256)
    except native_update.UpdateError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(
            409, "Could not inspect native release state; run preview on the host"
        ) from exc

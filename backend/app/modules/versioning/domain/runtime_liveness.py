from dataclasses import dataclass
from enum import StrEnum

from app.core.exceptions import ConflictError


class RuntimeState(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RuntimeLiveness:
    """Runtime evidence; an absent runtime has no identity."""

    state: RuntimeState
    cause: str | None = None
    identity: str | None = None
    override_allowed: bool = False


class RuntimeLivenessUnknownError(ConflictError):
    """Offline maintenance lacks trustworthy runtime evidence."""

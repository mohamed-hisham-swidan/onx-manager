from __future__ import annotations

from enum import StrEnum


class AgentProcessStatus(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class DesiredState(StrEnum):
    ENABLED = "ENABLED"
    DISABLED = "DISABLED"


class ExposureStatus(StrEnum):
    DISABLED = "DISABLED"
    CLAIM_REQUIRED = "CLAIM_REQUIRED"
    STARTING = "STARTING"
    PENDING_START = "PENDING_START"
    ACTIVE = "ACTIVE"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"
    RECLAIM_REQUIRED = "RECLAIM_REQUIRED"


class ExposureMethod(StrEnum):
    PLAYIT = "playit"
    PORT_FORWARD = "port_forward"
    CLOUDFLARE_TCP = "cloudflare_tcp"


class PanelExposureMethod(StrEnum):
    NONE = "none"
    CLOUDFLARE_TUNNEL = "cloudflare_tunnel"
    PLAYIT_HTTP = "playit_http"
    PORT_FORWARD = "port_forward"


class TargetProtocol(StrEnum):
    TCP = "tcp"
    UDP = "udp"


class ServiceType(StrEnum):
    JAVA = "java"
    BEDROCK = "bedrock"
    VOICE = "voice"
    BLUEMAP = "bluemap"


# Deterministic aggregate precedence (highest to lowest). The fold handles
# DISABLED separately as an override.
_PRECEDENCE: list[ExposureStatus] = [
    ExposureStatus.RECLAIM_REQUIRED,
    ExposureStatus.CLAIM_REQUIRED,
    ExposureStatus.ERROR,
    ExposureStatus.DEGRADED,
    ExposureStatus.STOPPING,
    ExposureStatus.STARTING,
    ExposureStatus.PENDING_START,
    ExposureStatus.ACTIVE,
    ExposureStatus.STOPPED,
    ExposureStatus.DISABLED,
]

_PRECEDENCE_RANK: dict[ExposureStatus, int] = {
    status: rank for rank, status in enumerate(_PRECEDENCE)
}


def aggregate_precedence(statuses: list[ExposureStatus]) -> ExposureStatus:
    """Fold a list of per-target statuses into the highest-precedence one.

    An empty list is only valid when the caller's exposure is DISABLED; the
    caller decides how to surface NO_TARGETS for enabled exposures.
    """
    if not statuses:
        return ExposureStatus.DISABLED
    return min(statuses, key=lambda s: _PRECEDENCE_RANK[s])


def exposure_status_to_process_status(status: ExposureStatus | str) -> AgentProcessStatus:
    """Map aggregate exposure status to host agent process lifecycle status."""
    if isinstance(status, str):
        try:
            status = ExposureStatus(status.upper())
        except ValueError:
            return AgentProcessStatus.STOPPED

    match status:
        case ExposureStatus.ACTIVE | ExposureStatus.DEGRADED:
            return AgentProcessStatus.RUNNING
        case ExposureStatus.STARTING | ExposureStatus.PENDING_START:
            return AgentProcessStatus.STARTING
        case ExposureStatus.STOPPING:
            return AgentProcessStatus.STOPPING
        case ExposureStatus.DISABLED | ExposureStatus.STOPPED | ExposureStatus.CLAIM_REQUIRED:
            return AgentProcessStatus.STOPPED
        case ExposureStatus.ERROR | ExposureStatus.RECLAIM_REQUIRED:
            return AgentProcessStatus.ERROR
        case _:
            return AgentProcessStatus.STOPPED

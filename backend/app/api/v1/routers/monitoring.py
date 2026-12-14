from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_command_bus,
    get_current_user,
    get_db,
    get_query_bus,
    require_alert_rule_permission,
    require_server_permission,
)
from app.api.errors import check_command_result
from app.core.authorization import authorize_server_action, is_admin_or_owner_context
from app.core.command_bus import CommandBus
from app.core.query_bus import QueryBus
from app.core.resource_budget import ResourceBudgetService
from app.core.timeutil import format_datetime_utc, normalize_iso_timestamp
from app.modules.monitoring.application import (
    CreateAlertRuleCommand,
    GetMetricsQuery,
)
from app.modules.monitoring.infrastructure.repository import SQLAlertRuleRepository
from app.modules.shared.value_objects import ServerId

router = APIRouter(prefix="/api/v1/monitoring", tags=["monitoring"])

__all__ = ["router"]


class CreateAlertRuleRequest(BaseModel):
    metric_name: str
    condition: str = "gt"
    threshold: float
    severity: str = "warning"
    cooldown_minutes: int = Field(default=15, ge=1)


@router.get("/metrics", response_model=list[dict])
async def get_metrics(
    server_id: str = Query(...),
    limit: int = Query(default=100, ge=1, le=10000),
    branch: str | None = Query(default=None),
    query_bus: QueryBus = Depends(get_query_bus),  # noqa: B008
    _current_user: dict = Depends(require_server_permission("server.{id}.view")),  # noqa: B008
) -> list[dict]:
    if branch and branch.strip() not in ("", "main"):
        from app.tasks.definitions.metrics_collector import get_branch_metrics

        points = get_branch_metrics(server_id, branch.strip(), limit)
    else:
        points = await query_bus.ask(GetMetricsQuery(server_id=server_id, limit=limit))
    return [
        {
            "tps": p.tps,
            "players": p.players,
            "ram_used_mb": p.ram_used_mb,
            "cpu_percent": p.cpu_percent,
            "timestamp": format_datetime_utc(p.timestamp)
            if isinstance(p.timestamp, datetime)
            else (
                normalize_iso_timestamp(p.timestamp.isoformat())
                if hasattr(p.timestamp, "isoformat")
                else normalize_iso_timestamp(str(p.timestamp))
            ),
        }
        for p in points
    ]


@router.post("/alerts/{server_id}", response_model=dict, status_code=201)
async def create_alert_rule(
    server_id: str,
    body: CreateAlertRuleRequest,
    command_bus: CommandBus = Depends(get_command_bus),  # noqa: B008
    _current_user: dict = Depends(require_server_permission("server.{id}.settings")),  # noqa: B008
) -> dict:
    cmd = CreateAlertRuleCommand(
        server_id=server_id,
        metric_name=body.metric_name,
        condition=body.condition,
        threshold=body.threshold,
        severity=body.severity,
        cooldown_minutes=body.cooldown_minutes,
    )
    result = await command_bus.send(cmd)
    return check_command_result(result)


@router.get("/alerts", response_model=list[dict])
async def list_alerts(
    server_id: str | None = None,
    session: AsyncSession = Depends(get_db),  # noqa: B008
    current_user: dict = Depends(get_current_user),  # noqa: B008
) -> list[dict]:
    repo = SQLAlertRuleRepository(session)
    if server_id:
        if not is_admin_or_owner_context(current_user) and not authorize_server_action(
            current_user, server_id, "view"
        ):
            raise HTTPException(status_code=403, detail="Permission denied")
        rules = await repo.list_by_server(ServerId(server_id))
    else:
        rules = await repo.list_all()
        if not is_admin_or_owner_context(current_user):
            rules = [
                r
                for r in rules
                if authorize_server_action(current_user, str(r.server_id), "view")
            ]
    return [
        {
            "id": r._alert_rule_id,
            "server_id": str(r.server_id),
            "metric_name": r.metric_name,
            "condition": r.condition.value,
            "threshold": r.threshold,
            "severity": r.severity.value,
            "enabled": r.enabled,
            "cooldown_minutes": r.cooldown_minutes,
            "last_triggered_at": format_datetime_utc(r.last_triggered_at)
            if r.last_triggered_at
            else None,
        }
        for r in rules
    ]


@router.get("/host-resources", response_model=dict)
async def get_host_resources(
    session: AsyncSession = Depends(get_db),  # noqa: B008
    current_user: dict = Depends(get_current_user),  # noqa: B008
) -> dict:
    global_role = str(current_user.get("global_role") or "").lower()
    raw_roles = {str(r).lower() for r in current_user.get("roles", [])}
    if (
        not is_admin_or_owner_context(current_user)
        and global_role != "server_admin"
        and "server_admin" not in raw_roles
        and "dev" not in raw_roles
    ):
        raise HTTPException(
            status_code=403,
            detail="Permission denied: host resources require admin, owner, or server_admin role",
        )
    budget = await ResourceBudgetService.get_budget(session, reconcile=False)
    return budget.to_dict()


@router.delete("/alerts/{alert_rule_id}", status_code=204)
async def delete_alert_rule(
    alert_rule_id: str,
    session: AsyncSession = Depends(get_db),  # noqa: B008
    _current_user: dict = Depends(  # noqa: B008
        require_alert_rule_permission("settings:write")  # noqa: B008
    ),
) -> None:
    repo = SQLAlertRuleRepository(session)
    await repo.delete(alert_rule_id)
    await session.commit()

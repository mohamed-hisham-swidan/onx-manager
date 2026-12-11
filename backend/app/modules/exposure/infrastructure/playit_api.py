"""Playit.gg REST API Client (pure infrastructure).

Communicates with https://api.playit.gg using the host agent secret
(Authorization: agent-key <secret>).
Strictly decoupled from exposure domain aggregates (PanelExposure, ServerExposure).
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from app.core.http_client import get_http_client
from app.core.identity import IDENTITY

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.exposure.playit.api")

_API_BASE = "https://api.playit.gg"


class PlayitApiError(Exception):
    """Base exception for playit.gg API errors."""


class PlayitAuthError(PlayitApiError):
    """Authentication failure (e.g. invalid/revoked agent secret)."""


class PlayitAllocationFullError(PlayitApiError):
    """Account has reached maximum tunnel/port allocation limits."""


class PlayitRateLimitError(PlayitApiError):
    """Rate limit exceeded (HTTP 429)."""


@dataclass(frozen=True)
class PlayitTunnelDto:
    """Strongly-typed DTO for a playit.gg tunnel."""

    id: str
    name: str
    display_address: str
    port_type: str  # "tcp", "udp", "both"
    local_ip: str
    local_port: int
    is_disabled: bool = False
    port_count: int = 1
    agent_id: str = ""
    alloc_status: str = ""
    disabled_reason: str | None = None
    is_pending: bool = False
    created_at: str = ""


@dataclass(frozen=True)
class PlayitRundataDto:
    """Strongly-typed DTO for playit.gg agent rundata."""

    agent_id: str
    agent_type: str
    account_status: str
    tunnels: list[PlayitTunnelDto]
    pending: list[PlayitTunnelDto] = field(default_factory=list)


@dataclass(frozen=True)
class PlayitAllocDto:
    """Allocation counters for one protocol family."""

    allowed: int = 0
    claimed: int = 0
    desired: int = 0


@dataclass(frozen=True)
class PlayitTunnelListDto:
    """Parsed result of the account tunnel list endpoint."""

    tunnels: list[PlayitTunnelDto]
    tcp_alloc: PlayitAllocDto = field(default_factory=PlayitAllocDto)
    udp_alloc: PlayitAllocDto = field(default_factory=PlayitAllocDto)


@dataclass(frozen=True)
class PlayitInventoryDto:
    """Deduplicated union of every tunnel visible to one agent."""

    agent_id: str
    tunnels: list[PlayitTunnelDto]
    tcp_alloc: PlayitAllocDto | None = None
    udp_alloc: PlayitAllocDto | None = None


class PlayitApiClient:
    """Asynchronous client for interacting with playit.gg control plane API."""

    def __init__(self, base_url: str = _API_BASE) -> None:
        self._base_url = base_url.rstrip("/")

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Authorization": f"agent-key {secret.strip()}",
            "User-Agent": "playitd/1.0.10",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        secret: str,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = get_http_client()
        url = f"{self._base_url}{path}"
        headers = self._headers(secret)

        try:
            async with client.request(
                method=method,
                url=url,
                headers=headers,
                json=json_body if json_body is not None else {},
            ) as resp:
                if resp.status == 401:
                    err_json = {}
                    with contextlib.suppress(Exception):
                        err_json = await resp.json()
                    raise PlayitAuthError(f"playit.gg auth failed (HTTP 401): {err_json}")

                if resp.status == 429:
                    raise PlayitRateLimitError("playit.gg API rate limit exceeded (HTTP 429)")

                try:
                    payload = await resp.json()
                except Exception as exc:
                    text = await resp.text()
                    raise PlayitApiError(
                        f"Invalid JSON response from playit.gg (HTTP {resp.status}): {text[:200]}"
                    ) from exc

                if resp.status >= 400:
                    err_data = payload.get("data")
                    err_msg = (
                        err_data.get("message") if isinstance(err_data, dict) else str(err_data)
                    )
                    err_type = err_data.get("type") if isinstance(err_data, dict) else ""

                    if resp.status == 400 and (
                        "allocation" in str(err_msg).lower()
                        or "limit" in str(err_msg).lower()
                        or "over_limit" in str(err_type).lower()
                    ):
                        raise PlayitAllocationFullError(
                            f"playit.gg allocation limit reached: {err_msg}"
                        )

                    raise PlayitApiError(
                        f"playit.gg API error (HTTP {resp.status}, type={err_type}): {err_msg}"
                    )

                if payload.get("status") == "error":
                    err_data = payload.get("data", {})
                    raise PlayitApiError(f"playit.gg API returned error: {err_data}")

                return payload
        except (PlayitApiError, PlayitAuthError, PlayitAllocationFullError, PlayitRateLimitError):
            raise
        except Exception as exc:
            raise PlayitApiError(f"Network error communicating with playit.gg: {exc}") from exc

    @staticmethod
    def _coerce_port(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return 0

    @staticmethod
    def _parse_alloc(data: dict[str, Any] | None) -> PlayitAllocDto:
        if not isinstance(data, dict):
            return PlayitAllocDto()
        return PlayitAllocDto(
            allowed=PlayitApiClient._coerce_port(data.get("allowed")),
            claimed=PlayitApiClient._coerce_port(data.get("claimed")),
            desired=PlayitApiClient._coerce_port(data.get("desired")),
        )

    def _parse_tunnel(
        self,
        t: dict[str, Any],
        *,
        agent_id_hint: str = "",
        is_pending: bool = False,
    ) -> PlayitTunnelDto:
        """Parse raw playit tunnel dict (rundata or list shape) into a DTO."""
        tunnel_id = str(t.get("id") or "")
        name = str(t.get("name") or "")

        alloc = t.get("alloc") if isinstance(t.get("alloc"), dict) else {}
        alloc_data = alloc.get("data") if isinstance(alloc.get("data"), dict) else {}
        origin = t.get("origin") if isinstance(t.get("origin"), dict) else {}
        origin_data = origin.get("data") if isinstance(origin.get("data"), dict) else {}

        agent_config_fields: dict[str, str] = {}
        agent_config = t.get("agent_config") if isinstance(t.get("agent_config"), dict) else {}
        for entry in agent_config.get("fields") or []:
            if isinstance(entry, dict) and entry.get("name"):
                agent_config_fields[str(entry["name"])] = str(entry.get("value") or "")

        display_address = str(
            t.get("display_address")
            or t.get("assigned_domain")
            or alloc_data.get("assigned_domain")
            or ""
        )
        port_type = str(t.get("port_type") or t.get("proto") or "tcp").lower()
        local_ip = str(
            t.get("local_ip")
            or t.get("local_addr")
            or origin_data.get("local_ip")
            or agent_config_fields.get("local_ip")
            or "127.0.0.1"
        )
        local_port = (
            self._coerce_port(t.get("local_port"))
            or self._coerce_port(origin_data.get("local_port"))
            or self._coerce_port(agent_config_fields.get("local_port"))
            or self._coerce_port(t.get("port"))
            or self._coerce_port(alloc_data.get("port_start"))
        )
        disabled_reason = t.get("disabled_reason") or alloc_data.get("reason") or None
        alloc_status = str(alloc.get("status") or "")
        if not alloc_status:
            if is_pending:
                alloc_status = "pending"
            elif disabled_reason or t.get("is_disabled"):
                alloc_status = "disabled"
            else:
                alloc_status = "allocated"
        is_disabled = bool(
            t.get("is_disabled", False) or disabled_reason or alloc_status == "disabled"
        )
        agent_id = str(origin_data.get("agent_id") or t.get("agent_id") or agent_id_hint or "")
        port_count = self._coerce_port(t.get("port_count")) or 1

        return PlayitTunnelDto(
            id=tunnel_id,
            name=name,
            display_address=display_address,
            port_type=port_type,
            local_ip=local_ip,
            local_port=local_port,
            is_disabled=is_disabled,
            port_count=port_count,
            agent_id=agent_id,
            alloc_status=alloc_status,
            disabled_reason=str(disabled_reason) if disabled_reason else None,
            is_pending=is_pending,
            created_at=str(t.get("created_at") or ""),
        )

    async def get_rundata(self, secret: str) -> PlayitRundataDto:
        """Fetch runtime metadata, allocated tunnels, and pending tunnels."""
        res = await self._request("POST", "/agents/rundata", secret)
        data = res.get("data", {}) if isinstance(res.get("data"), dict) else {}

        agent_id = str(data.get("agent_id") or "")
        agent_type = str(data.get("agent_type") or "self-managed")
        account_status = str(data.get("account_status") or "ready")

        raw_tunnels = data.get("tunnels") or []
        tunnels = [
            self._parse_tunnel(t, agent_id_hint=agent_id)
            for t in raw_tunnels
            if isinstance(t, dict)
        ]
        raw_pending = data.get("pending") or []
        pending = [
            self._parse_tunnel(t, agent_id_hint=agent_id, is_pending=True)
            for t in raw_pending
            if isinstance(t, dict)
        ]

        return PlayitRundataDto(
            agent_id=agent_id,
            agent_type=agent_type,
            account_status=account_status,
            tunnels=tunnels,
            pending=pending,
        )

    async def get_tunnel_list(self, secret: str) -> PlayitTunnelListDto:
        """Fetch the account tunnel list with allocation counters."""
        res = await self._request("POST", "/tunnels/list", secret)
        data = res.get("data", {}) if isinstance(res.get("data"), dict) else {}
        raw_tunnels = data.get("tunnels") or []
        return PlayitTunnelListDto(
            tunnels=[self._parse_tunnel(t) for t in raw_tunnels if isinstance(t, dict)],
            tcp_alloc=self._parse_alloc(
                data.get("tcp_alloc") if isinstance(data.get("tcp_alloc"), dict) else None
            ),
            udp_alloc=self._parse_alloc(
                data.get("udp_alloc") if isinstance(data.get("udp_alloc"), dict) else None
            ),
        )

    async def list_tunnels(self, secret: str) -> list[PlayitTunnelDto]:
        """Fetch all tunnels registered on playit.gg."""
        return (await self.get_tunnel_list(secret)).tunnels

    async def list_agent_inventory(self, secret: str) -> PlayitInventoryDto:
        """Return the deduplicated union of every tunnel visible to this agent.

        Combines the rundata allocated and pending tunnels with the account
        list, filtered to tunnels whose origin agent is this agent (tunnels
        with an unknown origin are kept, since rundata proves ownership).
        A failure of the list call degrades to the rundata inventory, which
        already covers this agent; a rundata failure always propagates.
        """
        rundata = await self.get_rundata(secret)
        by_id: dict[str, PlayitTunnelDto] = {}
        order: list[str] = []

        def _merge(tunnel: PlayitTunnelDto) -> None:
            if not tunnel.id:
                return
            existing = by_id.get(tunnel.id)
            if existing is None:
                by_id[tunnel.id] = tunnel
                order.append(tunnel.id)
                return
            # Prefer the richer entry: pending flag wins, allocated address wins.
            by_id[tunnel.id] = PlayitTunnelDto(
                id=tunnel.id,
                name=tunnel.name or existing.name,
                display_address=tunnel.display_address or existing.display_address,
                port_type=tunnel.port_type or existing.port_type,
                local_ip=tunnel.local_ip or existing.local_ip,
                local_port=tunnel.local_port or existing.local_port,
                is_disabled=tunnel.is_disabled or existing.is_disabled,
                port_count=tunnel.port_count or existing.port_count,
                agent_id=tunnel.agent_id or existing.agent_id,
                alloc_status=tunnel.alloc_status or existing.alloc_status,
                disabled_reason=tunnel.disabled_reason or existing.disabled_reason,
                is_pending=tunnel.is_pending or existing.is_pending,
                created_at=tunnel.created_at or existing.created_at,
            )

        for tunnel in [*rundata.tunnels, *rundata.pending]:
            _merge(tunnel)

        tcp_alloc: PlayitAllocDto | None = None
        udp_alloc: PlayitAllocDto | None = None
        try:
            listed = await self.get_tunnel_list(secret)
            tcp_alloc = listed.tcp_alloc
            udp_alloc = listed.udp_alloc
            for tunnel in listed.tunnels:
                _merge(tunnel)
        except Exception as exc:  # rundata already authorizes this agent
            logger.debug("Playit tunnel list unavailable, using rundata inventory: %s", exc)

        agent_id = rundata.agent_id
        tunnels = [
            by_id[tunnel_id]
            for tunnel_id in order
            if not by_id[tunnel_id].agent_id
            or not agent_id
            or by_id[tunnel_id].agent_id == agent_id
        ]
        return PlayitInventoryDto(
            agent_id=agent_id,
            tunnels=tunnels,
            tcp_alloc=tcp_alloc,
            udp_alloc=udp_alloc,
        )

    async def create_tunnel(
        self,
        secret: str,
        name: str,
        local_ip: str,
        local_port: int,
        port_type: str = "tcp",
        tunnel_type: str | None = None,
        port_count: int = 1,
    ) -> PlayitTunnelDto:
        """Request creation of a new tunnel on playit.gg."""
        rundata = await self.get_rundata(secret)
        agent_id = rundata.agent_id

        resolved_tt = tunnel_type
        if not resolved_tt:
            if port_type == "udp" or local_port == 19132:
                resolved_tt = "minecraft-bedrock"
            else:
                resolved_tt = "minecraft-java"

        body: dict[str, Any] = {
            "name": name,
            "tunnel_type": resolved_tt,
            "port_type": port_type,
            "port_count": port_count,
            "origin": {
                "type": "agent",
                "data": {
                    "agent_id": agent_id,
                    "local_ip": local_ip,
                    "local_port": local_port,
                },
            },
            "enabled": True,
            "alloc": None,
        }
        res = await self._request("POST", "/tunnels/create", secret, json_body=body)
        tunnel_data = res.get("data", {})
        if not isinstance(tunnel_data, dict):
            tunnel_data = {"id": str(tunnel_data)}

        # Fetch updated rundata to get full assigned domain and port details.
        # A freshly created tunnel may still be pending allocation, so both
        # the allocated and pending collections are searched.
        updated_rundata = await self.get_rundata(secret)
        for t in [*updated_rundata.tunnels, *updated_rundata.pending]:
            if t.name == name and t.id and (
                not tunnel_data.get("id") or t.id == tunnel_data["id"]
            ):
                return t

        return self._parse_tunnel(tunnel_data, agent_id_hint=agent_id)

    async def delete_tunnel(self, secret: str, tunnel_id: str) -> bool:
        """Delete a tunnel on playit.gg; an already-gone tunnel counts as deleted."""
        try:
            await self._request("POST", "/tunnels/delete", secret, json_body={"id": tunnel_id})
            return True
        except PlayitApiError as exc:
            message = str(exc).lower()
            if "404" in message or "not found" in message:
                return True
            logger.warning("Failed to delete remote playit tunnel %s: %s", tunnel_id, exc)
            return False
        except Exception as exc:
            logger.warning("Failed to delete remote playit tunnel %s: %s", tunnel_id, exc)
            return False

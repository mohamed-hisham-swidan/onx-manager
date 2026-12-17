"""Playit.gg REST API Client (pure infrastructure).

Communicates with https://api.playit.gg using the host agent secret
(Authorization: agent-key <secret>).
Strictly decoupled from exposure domain aggregates (PanelExposure, ServerExposure).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from app.core.http_client import get_http_client
from app.core.identity import IDENTITY

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.exposure.playit.api")

_API_BASE = "https://api.playit.gg"
_CREATE_ALLOC_POLL_DELAYS: tuple[float, ...] = (0.6, 1.2, 1.8)


class PlayitApiError(Exception):
    """Base exception for playit.gg API errors.

    Carries the sanitized provider failure details (HTTP status plus the
    provider error/fail code or type) so callers can inspect why a call
    failed without parsing free-text messages. Messages must never contain
    the agent secret or any bearer credential.
    """

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        provider_code: str = "",
        provider_type: str = "",
        provider_status: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code: int | None = status_code
        self.provider_code: str = provider_code or ""
        self.provider_type: str = provider_type or ""
        self.provider_status: str = provider_status or ""

    @property
    def transient_read_failure(self) -> bool:
        """Only transport and server failures warrant immediate inventory retries."""
        return not isinstance(self, (PlayitAuthError, PlayitRateLimitError)) and (
            self.status_code is None or self.status_code >= 500
        )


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
        # Sanitized reason of the most recent failed delete on this client
        # instance (empty after a success). Lets sweeps surface the real
        # provider rejection instead of swallowing the failure.
        self.last_delete_error: str = ""
        self.last_delete_auth_failure = False

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Authorization": f"agent-key {secret.strip()}",
            "User-Agent": "playitd/1.0.10",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    @staticmethod
    def _redact_secret(text: str, secret: str) -> str:
        """Strip the agent secret from provider-derived text before surfacing it."""
        redacted = text or ""
        for candidate in {secret or "", (secret or "").strip()}:
            if candidate:
                redacted = redacted.replace(candidate, "***")
        return redacted

    @classmethod
    def _provider_failure_details(
        cls, payload: Any, secret: str
    ) -> tuple[str, str, str, str]:
        """Extract (code, type, message, status) from a failure envelope, sanitized."""
        status_value = payload.get("status") if isinstance(payload, dict) else None
        status_text = cls._redact_secret(str(status_value or "")[:80], secret)
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict):
            err_type = cls._redact_secret(str(data.get("type") or "")[:120], secret)
            code = ""
            for key in ("code", "name", "error", "type"):
                value = data.get(key)
                if value is not None and str(value).strip():
                    code = cls._redact_secret(str(value)[:120], secret)
                    break
            message = ""
            for key in ("message", "msg"):
                value = data.get(key)
                if value is not None and str(value).strip():
                    message = cls._redact_secret(str(value)[:200], secret)
                    break
            if not message:
                message = code or err_type
            return code, err_type, message, status_text
        if isinstance(data, str):
            code = cls._redact_secret(data.strip()[:160], secret)
            return code, "", code, status_text
        if data is None:
            return "", "", "", status_text
        text = cls._redact_secret(str(data)[:200], secret)
        return text, "", text, status_text

    @staticmethod
    def _normalized_code(value: str) -> str:
        return "".join(ch for ch in (value or "").lower() if ch.isalnum())

    @classmethod
    def _provider_error_class(cls, *fields: str) -> type[PlayitApiError]:
        rejected = {
            "unauthorized", "invalidcredentials", "invalidsecret", "invalidsecretkey",
            "invalidagentkey", "reclaimrequired", "revokedsecret", "invalidagentsecret",
        }
        if any(cls._normalized_code(value) in rejected for value in fields):
            return PlayitAuthError
        return PlayitApiError

    @classmethod
    def _is_tunnel_not_found(cls, exc: PlayitApiError) -> bool:
        """True only for the provider's typed tunnel-missing code.

        Exact-code matching only: a bare HTTP status, free-text substrings,
        and authentication failures never count as an idempotent success.
        """
        if isinstance(exc, PlayitAuthError):
            return False
        status_code = exc.status_code
        if status_code is not None and not (
            status_code < 400 or status_code in (400, 404, 410)
        ):
            return False
        for candidate in (exc.provider_code, exc.provider_type):
            if cls._normalized_code(candidate) == "tunnelnotfound":
                return True
        return False

    @classmethod
    def _sanitized_delete_reason(cls, exc: PlayitApiError) -> str:
        status_label = f"HTTP {exc.status_code}" if exc.status_code is not None else "HTTP ?"
        code_label = (exc.provider_code or exc.provider_type or "").strip()
        text = str(exc).strip()
        if code_label and code_label.lower() not in text.lower():
            return f"{status_label} {code_label}".strip()
        if exc.status_code is not None and f"HTTP {exc.status_code}" not in text:
            return f"{status_label} {text}".strip()[:220]
        return text[:220] or status_label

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
                if resp.status in (401, 403):
                    err_json: Any = {}
                    with contextlib.suppress(Exception):
                        err_json = await resp.json()
                    code, err_type, err_msg, err_status = self._provider_failure_details(
                        err_json, secret
                    )
                    if not err_msg:
                        raw = self._redact_secret(str(err_json)[:200], secret)
                        err_msg = raw or "Unauthorized"
                    raise PlayitAuthError(
                        "playit.gg auth failed "
                        f"(HTTP {resp.status}, type={err_type}, code={code}): {err_msg}",
                        status_code=resp.status,
                        provider_code=code,
                        provider_type=err_type,
                        provider_status=err_status,
                    )

                if resp.status == 429:
                    raise PlayitRateLimitError(
                        "playit.gg API rate limit exceeded (HTTP 429)", status_code=429
                    )

                try:
                    payload = await resp.json()
                except Exception as exc:
                    text = await resp.text()
                    safe_text = self._redact_secret(text[:200], secret)
                    raise PlayitApiError(
                        f"Invalid JSON response from playit.gg (HTTP {resp.status}): {safe_text}",
                        status_code=resp.status,
                    ) from exc

                if resp.status >= 400:
                    code, err_type, err_msg, err_status = self._provider_failure_details(
                        payload, secret
                    )
                    err_data = payload.get("data") if isinstance(payload, dict) else None
                    raw_msg = (
                        err_data.get("message") if isinstance(err_data, dict) else err_data
                    )

                    if resp.status == 400 and (
                        "allocation" in str(raw_msg).lower()
                        or "limit" in str(raw_msg).lower()
                        or "over_limit" in err_type.lower()
                        or "allocation" in err_msg.lower()
                        or "limit" in err_msg.lower()
                        or "over_limit" in code.lower()
                    ):
                        raise PlayitAllocationFullError(
                            f"playit.gg allocation limit reached: {err_msg}",
                            status_code=resp.status,
                            provider_code=code,
                            provider_type=err_type,
                            provider_status=err_status,
                        )

                    error = self._provider_error_class(code, err_type, err_msg, err_status)
                    raise error(
                        "playit.gg API error "
                        f"(HTTP {resp.status}, type={err_type}, code={code}): {err_msg}",
                        status_code=resp.status,
                        provider_code=code,
                        provider_type=err_type,
                        provider_status=err_status,
                    )

                # A 2xx response is only a success with an explicit success
                # status. The provider also reports failures with HTTP 200
                # and a non-success status such as "fail"; rejecting every
                # non-success status here keeps those failures from looking
                # like successes while preserving the HTTP status and the
                # sanitized provider code on the raised error.
                status_value = payload.get("status") if isinstance(payload, dict) else None
                status_text = str(status_value).strip() if status_value is not None else ""
                if status_text and status_text.lower() not in {"ok", "success", "succeeded"}:
                    code, err_type, err_msg, err_status = self._provider_failure_details(
                        payload, secret
                    )
                    error = self._provider_error_class(code, err_type, err_msg, err_status)
                    raise error(
                        "playit.gg API error "
                        f"(HTTP {resp.status}, status={err_status}, "
                        f"type={err_type}, code={code}): {err_msg}",
                        status_code=resp.status,
                        provider_code=code,
                        provider_type=err_type,
                        provider_status=err_status,
                    )

                return payload
        except (PlayitApiError, PlayitAuthError, PlayitAllocationFullError, PlayitRateLimitError):
            raise
        except Exception as exc:
            safe_exc = self._redact_secret(str(exc)[:200], secret)
            raise PlayitApiError(
                f"Network error communicating with playit.gg: {safe_exc}"
            ) from exc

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
        port_obj = t.get("port") if isinstance(t.get("port"), dict) else {}
        public_port = (
            self._coerce_port(alloc_data.get("port_start"))
            or self._coerce_port(t.get("port_start"))
            or self._coerce_port(port_obj.get("from"))
        )
        if (
            display_address
            and ":" not in display_address
            and 0 < public_port <= 65535
            and t.get("tunnel_type") not in ("http", "https")
        ):
            display_address = f"{display_address}:{public_port}"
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
            or (0 if isinstance(t.get("port"), dict) else self._coerce_port(t.get("port")))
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
                display_address=(
                    existing.display_address
                    if ":" in existing.display_address and ":" not in tunnel.display_address
                    else tunnel.display_address or existing.display_address
                ),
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
        # the allocated and pending collections are searched across a short
        # bounded poll sequence before returning a pending/fallback DTO.
        created_id = str(tunnel_data.get("id") or "")
        direct_dto = self._parse_tunnel(tunnel_data, agent_id_hint=agent_id)
        latest_match: PlayitTunnelDto | None = None

        for attempt, delay in enumerate((0.0, *_CREATE_ALLOC_POLL_DELAYS)):
            if delay > 0:
                await asyncio.sleep(delay)
            updated_rundata = await self.get_rundata(secret)
            matched: PlayitTunnelDto | None = None
            for t in [*updated_rundata.tunnels, *updated_rundata.pending]:
                if t.name == name and t.id and (not created_id or t.id == created_id):
                    matched = t
                    break
            if matched is not None:
                latest_match = matched
                if (not matched.is_pending and not matched.is_disabled and matched.display_address):
                    return matched
                if matched.disabled_reason:
                    return matched
            elif (
                attempt == 0
                and direct_dto.display_address
                and not direct_dto.is_pending
                and not direct_dto.is_disabled
            ):
                return direct_dto

        return latest_match or direct_dto

    async def delete_tunnel(
        self, secret: str, tunnel_id: str, *, error_collector: list[str] | None = None
    ) -> bool:
        """Delete a tunnel on playit.gg.

        Only an explicit API success or the provider's typed missing-tunnel
        code counts as an idempotent success. Every other failure returns
        False, keeps its sanitized reason on ``last_delete_error`` (and in
        ``error_collector`` when given), and is logged at WARNING.
        """
        self.last_delete_auth_failure = False
        try:
            await self._request(
                "POST", "/tunnels/delete", secret, json_body={"tunnel_id": tunnel_id}
            )
            self.last_delete_error = ""
            return True
        except PlayitApiError as exc:
            if self._is_tunnel_not_found(exc):
                self.last_delete_error = ""
                return True
            self.last_delete_auth_failure = isinstance(exc, PlayitAuthError)
            reason = self._redact_secret(self._sanitized_delete_reason(exc), secret)
            self.last_delete_error = reason
            if error_collector is not None:
                error_collector.append(reason)
            logger.warning("Failed to delete remote playit tunnel %s: %s", tunnel_id, reason)
            return False
        except Exception as exc:
            reason = self._redact_secret(str(exc)[:220], secret) or type(exc).__name__
            self.last_delete_error = reason
            if error_collector is not None:
                error_collector.append(reason)
            logger.warning("Failed to delete remote playit tunnel %s: %s", tunnel_id, reason)
            return False

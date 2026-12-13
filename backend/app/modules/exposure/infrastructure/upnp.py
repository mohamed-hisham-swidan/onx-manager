"""UPnP Port Forwarding service using miniupnpc.

Implements the single-action 'scan and attempt' wizard requirement (Decision 2 & 3)
with bounded SSDP discovery, external IP retrieval, CGNAT/Double-NAT detection,
and auto-fix alternate-port retries on conflict.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from dataclasses import dataclass

import aiohttp
import miniupnpc

from app.core.identity import IDENTITY
from app.modules.exposure.domain.aggregate import DENY_LIST_PORTS

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.exposure.upnp")

DEFAULT_SSDP_TIMEOUT_SECONDS = 3
MAX_ALTERNATE_PORT_ATTEMPTS = 3


@dataclass(frozen=True)
class UPnPResult:
    success: bool
    external_ip: str | None = None
    external_port: int | None = None
    internal_port: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    fix_hint: str | None = None
    auto_fixed: bool = False


@dataclass(frozen=True)
class _Mapping:
    lan_address: str
    internal_port: int
    description: str


class _Gateway:
    """Keep blocking SSDP and SOAP calls off the application event loop."""

    def __init__(self, client: miniupnpc.UPnP) -> None:
        self._client = client
        self.lan_address = client.lanaddr

    @classmethod
    def discover(cls, timeout: int) -> _Gateway | None:
        client = miniupnpc.UPnP()
        client.discoverdelay = timeout * 1000
        if not client.discover():
            return None
        client.selectigd()
        return cls(client)

    async def get_external_ip(self) -> str:
        return await asyncio.to_thread(self._client.externalipaddress)

    async def add_port_mapping(
        self, external_port: int, protocol: str, internal_port: int,
        lan_address: str, description: str,
    ) -> None:
        await asyncio.to_thread(
            self._client.addportmapping, external_port, protocol, lan_address,
            internal_port, description, "",
        )

    async def get_specific_port_mapping(self, port: int, protocol: str) -> _Mapping | None:
        entry = await asyncio.to_thread(self._client.getspecificportmapping, port, protocol)
        if entry is not None:
            return _Mapping(entry[0], entry[1], entry[2])
        # Both a missing entry and a failed SOAP request can produce None.
        index = 0
        while True:
            row = await asyncio.to_thread(self._client.getgenericportmapping, index)
            if row is None:
                status = await asyncio.to_thread(self._client.statusinfo)
                if not status or not status[0]:
                    raise RuntimeError("Gateway liveness unconfirmed")
                return None
            if int(row[0]) == port and row[1].upper() == protocol.upper():
                raise RuntimeError("Gateway returned conflicting mapping information")
            index += 1

    async def delete_port_mapping(self, external_port: int, protocol: str) -> None:
        deleted = await asyncio.to_thread(self._client.deleteportmapping, external_port, protocol)
        if not deleted:
            raise RuntimeError("Router did not confirm mapping removal")


class AsyncUPnPService:
    """Async UPnP service for IGD port discovery and mapping."""

    def __init__(
        self,
        timeout: int = DEFAULT_SSDP_TIMEOUT_SECONDS,
        rpc_timeout: float | None = None,
    ) -> None:
        self._timeout = timeout
        self._rpc_timeout = rpc_timeout if rpc_timeout is not None else max(5.0, float(timeout * 2))

    @staticmethod
    def _detect_lan_ip() -> str:
        """Resolve the host's primary outbound LAN IP via a non-routed UDP socket probe."""
        import socket

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("1.1.1.1", 80))
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127."):
                    return ip
        except OSError:
            pass
        return "127.0.0.1"

    @staticmethod
    def is_private_or_cgnat(ip_str: str) -> bool:
        """Check if an IP is RFC 1918 private, RFC 6598 CGNAT, loopback, link-local, or unspecified.

        Home routers behind ISP Carrier-Grade NAT (100.64.0.0/10) or upstream
        double-NAT (RFC 1918 ranges) report a non-public WAN IP from IGD
        ``GetExternalIPAddress`` even when ``AddPortMapping`` returns HTTP 200.
        """
        try:
            addr = ipaddress.IPv4Address(ip_str.strip())
        except ValueError:
            return True
        return not addr.is_global or addr.is_multicast

    @staticmethod
    def validate_external_port(port: int) -> tuple[bool, str | None, str | None]:
        """Validate that external_port is 1..65535 and not in internal DENY_LIST_PORTS."""
        if port < 1 or port > 65535:
            return False, "INVALID_PORT", "External port must be between 1 and 65535."
        if port in DENY_LIST_PORTS:
            return (
                False,
                "DENY_LIST_VIOLATION",
                f"Port {port} is reserved for internal services and cannot be exposed.",
            )
        return True, None, None

    async def _discover_igd(self) -> _Gateway | None:
        """Discover an IGD and allow time to fetch its service description."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_Gateway.discover, self._timeout),
                timeout=self._timeout + self._rpc_timeout,
            )
        except TimeoutError:
            logger.warning("UPnP SSDP discovery timed out after %ds", self._timeout)
            return None
        except Exception as exc:
            logger.warning("UPnP discovery failed: %s", exc)
            return None

    @staticmethod
    async def _public_ipv4() -> str | None:
        """Best-effort independent IPv4 observation; never send router metadata."""
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=3), trust_env=True
            ) as client, client.get("https://api.ipify.org", allow_redirects=False) as response:
                if response.status != 200:
                    return None
                address = ipaddress.IPv4Address((await response.text()).strip())
                return str(address) if address.is_global and not address.is_multicast else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None

    async def attempt_mapping(
        self,
        internal_port: int,
        requested_external_port: int,
        description: str = "ONX-Manager-Panel",
        protocol: str = "TCP",
    ) -> UPnPResult:
        """Execute single-action discover, validate, and port mapping with auto-fix retry."""
        # 1. Port validation
        valid, err_code, err_msg = self.validate_external_port(requested_external_port)
        if not valid:
            return UPnPResult(
                success=False,
                error_code=err_code,
                error_message=err_msg,
                fix_hint="Choose an unreserved port between 1024 and 65535.",
            )

        # 2. Discover IGD Router
        upnp = await self._discover_igd()
        if upnp is None:
            return UPnPResult(
                success=False,
                error_code="UPNP_UNSUPPORTED",
                error_message=(
                    "UPnP is unavailable or disabled on your router. Enter your public IP "
                    f"and forward {protocol} {requested_external_port} manually on your router, "
                    "or switch to playit.gg."
                ),
                fix_hint="Enable UPnP in your router settings or use Cloudflare Tunnel/playit.gg.",
            )

        rpc_timeout = self._rpc_timeout

        # 3. Read External IP
        try:
            external_ip = await asyncio.wait_for(
                upnp.get_external_ip(), timeout=rpc_timeout
            )
            if not isinstance(external_ip, str) or not external_ip.strip():
                raise ValueError("Empty external IP returned by router")
            external_ip = external_ip.strip()
            wan = ipaddress.IPv4Address(external_ip)
        except TimeoutError:
            logger.warning("UPnP get_external_ip timed out after %.1fs", rpc_timeout)
            return UPnPResult(
                success=False,
                error_code="UPNP_TIMEOUT",
                error_message="Timed out waiting for router external WAN IP response.",
                fix_hint="Check router UPnP responsiveness or use Cloudflare Tunnel/playit.gg.",
            )
        except Exception:
            return UPnPResult(
                success=False,
                error_code="UPNP_UNSUPPORTED",
                error_message="Unable to read a valid WAN IPv4 address from your router.",
            )

        if self.is_private_or_cgnat(external_ip) or (
            (observed := await self._public_ipv4()) is not None and observed != str(wan)
        ):
            return UPnPResult(
                success=False,
                external_ip=external_ip,
                error_code="CGNAT_DETECTED",
                error_message=(
                    "CGNAT detected — your ISP blocks direct port forwarding. "
                    f"Use playit.gg instead. Router WAN IP: {external_ip}."
                ),
                fix_hint="Check for upstream NAT or a VPN, or switch to playit.gg.",
            )

        # 5. Attempt Mapping with Bounded Alternate Port Retry (Auto-Fix)
        lan_address = getattr(upnp, "lan_address", "") or self._detect_lan_ip()
        try:
            lan = ipaddress.IPv4Address(lan_address)
            if lan.is_loopback or lan.is_multicast or lan.is_unspecified:
                raise ValueError("Unusable LAN address")
        except ipaddress.AddressValueError:
            return UPnPResult(
                success=False, error_code="UPNP_UNSUPPORTED",
                error_message="Invalid router LAN address."
            )
        except ValueError:
            return UPnPResult(
                success=False, error_code="UPNP_UNSUPPORTED", error_message="No usable LAN address."
            )
        target_port = requested_external_port
        auto_fixed = False
        fix_hint = None

        for attempt in range(MAX_ALTERNATE_PORT_ATTEMPTS + 1):
            valid, _, _ = self.validate_external_port(target_port)
            if not valid:
                target_port += 1
                continue

            try:
                await asyncio.wait_for(
                    upnp.add_port_mapping(
                        external_port=target_port,
                        protocol=protocol,
                        internal_port=internal_port,
                        lan_address=lan_address,
                        description=description,
                    ),
                    timeout=rpc_timeout,
                )
                if attempt > 0:
                    auto_fixed = True
                    fix_hint = (
                        f"Port {requested_external_port} was unavailable; automatically mapped "
                        f"to alternate port {target_port}."
                    )
                logger.info(
                    "UPnP mapped %s:%d -> %s:%d (%s)",
                    external_ip,
                    target_port,
                    lan_address,
                    internal_port,
                    protocol,
                )
                return UPnPResult(
                    success=True,
                    external_ip=external_ip,
                    external_port=target_port,
                    internal_port=internal_port,
                    auto_fixed=auto_fixed,
                    fix_hint=fix_hint,
                )
            except TimeoutError:
                # The router may have accepted the request before the reply
                # timed out. Opening an adjacent port could leak a mapping.
                return UPnPResult(
                    success=False,
                    error_code="UPNP_TIMEOUT",
                    error_message="Mapping not confirmed. Check your router before retrying.",
                )
            except Exception as exc:
                if "ConflictInMappingEntry" not in str(exc) and "718" not in str(exc):
                    return UPnPResult(
                        success=False,
                        error_code="PORT_MAPPING_REFUSED",
                        error_message=f"Your router refused the {protocol} {target_port} mapping.",
                    )
                target_port += 1

        return UPnPResult(
            success=False,
            external_ip=external_ip,
            error_code="PORT_CONFLICT",
            error_message=(
                f"Requested port {requested_external_port} and adjacent alternate ports "
                "are already mapped or rejected by router."
            ),
            fix_hint="Specify an alternate external port manually.",
        )

    async def delete_mapping(
        self,
        external_port: int,
        protocol: str = "TCP",
        *,
        owner: str,
        internal_port: int | None = None,
    ) -> bool:
        """Delete only an exact ONX mapping; a different owner is already detached."""
        if not external_port:
            return True
        upnp = await self._discover_igd()
        if upnp is None:
            return False
        try:
            rpc_timeout = self._rpc_timeout
            try:
                mapping = await asyncio.wait_for(
                    upnp.get_specific_port_mapping(external_port, protocol),
                    timeout=rpc_timeout,
                )
            except Exception as exc:
                # IGD error 714 is the only positive absent-entry response.
                if "NoSuchEntryInArray" in str(exc) or str(exc).strip() == "714":
                    return True
                raise
            if mapping is None:
                return True
            if mapping.description != owner or (
                internal_port is not None and mapping.internal_port != internal_port
            ):
                return False
            lan_address = getattr(upnp, "lan_address", "") or self._detect_lan_ip()
            if mapping.lan_address != lan_address:
                return False
            await asyncio.wait_for(
                upnp.delete_port_mapping(external_port=external_port, protocol=protocol),
                timeout=rpc_timeout,
            )
            logger.info("UPnP deleted mapping for port %d (%s)", external_port, protocol)
            return True
        except Exception as exc:
            logger.warning("Failed to delete UPnP port mapping %d: %s", external_port, exc)
            return False

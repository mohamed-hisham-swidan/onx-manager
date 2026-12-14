from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import psutil

from app.core.exceptions import InsufficientResourcesError
from app.core.settings_store import get_live_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResourceCheckResult:
    passed: bool
    required_ram_mb: int
    available_ram_mb: int
    required_cores: int
    available_cores: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "required_ram_mb": self.required_ram_mb,
            "available_ram_mb": self.available_ram_mb,
            "required_cores": self.required_cores,
            "available_cores": self.available_cores,
            "message": self.message,
        }


class ResourcePreflightProbe:
    """Preflight check for system headroom before starting a server or branch runtime."""

    MODDED_SERVER_TYPES: frozenset[str] = frozenset(
        {"forge", "neoforge", "fabric", "quilt", "mohist", "arclight", "catserver"}
    )

    @classmethod
    def calculate_required_resources(
        cls,
        server_type: str = "vanilla",
        custom_floor_mb: int | None = None,
        custom_floor_cores: int | None = None,
    ) -> tuple[int, int]:
        """Calculate the minimum RAM/cores a server of this type needs."""
        try:
            live = get_live_settings()
            base_floor_mb = custom_floor_mb or getattr(live, "resource_floor_mb", 4096)
            base_floor_cores = custom_floor_cores or getattr(live, "resource_floor_cores", 2)
        except Exception:
            base_floor_mb = custom_floor_mb or 4096
            base_floor_cores = custom_floor_cores or 2

        modded_overhead_mb = 2048 if server_type.lower() in cls.MODDED_SERVER_TYPES else 0

        return base_floor_mb + modded_overhead_mb, base_floor_cores

    @classmethod
    def check_headroom(
        cls,
        server_type: str = "vanilla",
        custom_floor_mb: int | None = None,
        custom_floor_cores: int | None = None,
    ) -> ResourceCheckResult:
        """Inspect physical system headroom for a server of this type."""
        req_ram_mb, req_cores = cls.calculate_required_resources(
            server_type,
            custom_floor_mb=custom_floor_mb,
            custom_floor_cores=custom_floor_cores,
        )

        vm = psutil.virtual_memory()
        avail_ram_mb = int(vm.available / (1024 * 1024))
        avail_cores = os.cpu_count() or psutil.cpu_count(logical=True) or 1

        passed = (avail_ram_mb >= req_ram_mb) and (avail_cores >= req_cores)

        if passed:
            msg = (
                f"Sufficient headroom: {avail_ram_mb}MB RAM available (required: {req_ram_mb}MB), "
                f"{avail_cores} CPU cores (required: {req_cores})."
            )
        else:
            reasons = []
            if avail_ram_mb < req_ram_mb:
                reasons.append(f"RAM {avail_ram_mb}MB < required {req_ram_mb}MB")
            if avail_cores < req_cores:
                reasons.append(f"Cores {avail_cores} < required {req_cores}")
            msg = (
                f"Insufficient headroom for {server_type} server: " + ", ".join(reasons)
            )

        return ResourceCheckResult(
            passed=passed,
            required_ram_mb=req_ram_mb,
            available_ram_mb=avail_ram_mb,
            required_cores=req_cores,
            available_cores=avail_cores,
            message=msg,
        )

    @classmethod
    def assert_sufficient_resources(
        cls,
        server_type: str = "vanilla",
        custom_floor_mb: int | None = None,
        custom_floor_cores: int | None = None,
    ) -> ResourceCheckResult:
        """Validate headroom and raise InsufficientResourcesError if lacking."""
        res = cls.check_headroom(
            server_type,
            custom_floor_mb=custom_floor_mb,
            custom_floor_cores=custom_floor_cores,
        )
        if not res.passed:
            raise InsufficientResourcesError(
                message=res.message,
                details=res.to_dict(),
            )
        return res

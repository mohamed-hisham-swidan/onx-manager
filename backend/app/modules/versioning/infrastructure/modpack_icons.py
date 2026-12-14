"""Decode optional modpack artwork into Minecraft's server icon format."""

from __future__ import annotations

import asyncio
import io

from PIL import Image, ImageOps

from app.core.exceptions import (
    CorruptedDownloadError,
    DownloadError,
    UntrustedDownloadHostError,
)
from app.modules.versioning.infrastructure.download_allowlist import download_verified_bytes

SERVER_ICON_PATH = "server-icon.png"
MAX_PACK_ICON_BYTES = 2 * 1024 * 1024
_MAX_ICON_DIMENSION = 2048
_SERVER_ICON_SIZE = (64, 64)


def normalize_server_icon(payload: bytes) -> bytes | None:
    """Bound decoding and fit the artwork without stretching or carrying over metadata."""
    if not payload or len(payload) > MAX_PACK_ICON_BYTES:
        return None
    try:
        with Image.open(io.BytesIO(payload), formats=("PNG", "JPEG", "WEBP", "GIF")) as source:
            if max(source.size) > _MAX_ICON_DIMENSION:
                return None
            image = ImageOps.pad(
                source.convert("RGBA"), _SERVER_ICON_SIZE, Image.Resampling.LANCZOS
            )
            image.info.clear()
            with io.BytesIO() as output:
                image.save(output, format="PNG")
                return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


async def download_modpack_icon(url: str) -> bytes | None:
    try:
        payload, _ = await download_verified_bytes(
            url, max_bytes=MAX_PACK_ICON_BYTES, total_timeout=10
        )
    except (DownloadError, CorruptedDownloadError, UntrustedDownloadHostError):
        return None
    return await asyncio.to_thread(normalize_server_icon, payload)

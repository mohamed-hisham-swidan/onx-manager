from __future__ import annotations

import asyncio
import re
import struct

PACKET_LOGIN = 3
PACKET_COMMAND = 2
PACKET_AUTH_RESPONSE = 2
PACKET_RESPONSE = 0


class RCONError(Exception):
    pass


class RCONCommandNotSentError(RCONError):
    """No command bytes were submitted to the transport."""


class AuthenticationError(RCONCommandNotSentError):
    pass


class RCONDeliveryUnknownError(RCONError):
    """The command may have executed; do not replay it automatically."""

    operator_message = "RCON command may have executed. Verify the result before trying again."

    def __init__(self, detail: str) -> None:
        super().__init__(f"RCON command may have executed; delivery is unknown: {detail}")


def _command_deadline(timeout: float) -> float:
    return asyncio.get_running_loop().time() + timeout


def _check_deadline(deadline: float) -> None:
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError("RCON deadline expired")


class AsyncRCONClient:
    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._request_id = 1

    async def connect(self, *, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = _command_deadline(self._timeout)
        try:
            async with asyncio.timeout_at(deadline):
                _check_deadline(deadline)
                reader, writer = await asyncio.open_connection(self._host, self._port)
                self._reader, self._writer = reader, writer
                _check_deadline(deadline)
                await self._authenticate(reader, writer)
                _check_deadline(deadline)
        except (asyncio.CancelledError, AuthenticationError):
            self._abort()
            raise
        except (OSError, EOFError, RCONError) as exc:
            self._abort()
            raise RCONCommandNotSentError(
                f"Failed to connect to {self._host}:{self._port}: {str(exc) or type(exc).__name__}"
            ) from exc

    async def _authenticate(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._request_id += 1
        req_id = self._request_id
        writer.write(self._encode_packet(req_id, PACKET_LOGIN, self._password))
        await writer.drain()
        resp_id, ptype, _, _ = await self._read_packet(reader)
        if ptype == PACKET_AUTH_RESPONSE and resp_id == req_id and resp_id != -1:
            return
        raise AuthenticationError("RCON authentication failed")

    async def send_command(self, command: str, *, deadline: float | None = None) -> str:
        if deadline is None:
            deadline = _command_deadline(self._timeout)
        reader, writer = self._reader, self._writer
        if reader is None or writer is None or writer.is_closing() or reader.at_eof():
            self._abort()
            raise RCONCommandNotSentError("RCON connection is not open; command was not sent")

        self._request_id += 1
        req_id = self._request_id
        data = self._encode_packet(req_id, PACKET_COMMAND, command)
        try:
            _check_deadline(deadline)
        except TimeoutError as exc:
            self._abort()
            raise RCONCommandNotSentError("RCON deadline expired before command was sent") from exc

        try:
            async with asyncio.timeout_at(deadline):
                # Once write is attempted, even a failed drain cannot prove the server
                # didn't receive the packet. Never retry this command on a new socket.
                writer.write(data)
                await writer.drain()
                _check_deadline(deadline)
                response = await self._read_response(reader, req_id)
                _check_deadline(deadline)
                return response
        except asyncio.CancelledError:
            self._abort()
            raise
        except (OSError, EOFError, RCONError) as exc:
            self._abort()
            raise RCONDeliveryUnknownError(str(exc) or type(exc).__name__) from exc

    async def _read_response(self, reader: asyncio.StreamReader, req_id: int) -> str:
        resp_id, ptype, body, size = await self._read_packet(reader)
        if resp_id != req_id or ptype != PACKET_RESPONSE:
            raise RCONError(
                f"RCON response mismatch (expected request-id {req_id}, got {resp_id} type {ptype})"
            )
        if size < 4000:
            return body

        # Minecraft can fragment long responses without a terminal packet. Wait
        # briefly for the first byte only; a started packet must finish within the
        # command deadline, not be silently mistaken for the end of the response.
        chunks = [body]
        while True:
            try:
                async with asyncio.timeout(0.05):
                    first_byte = await reader.read(1)
            except TimeoutError:
                # A late continuation cannot be allowed into the next response.
                self._abort()
                break
            if not first_byte:
                raise RCONError("RCON connection closed before the response was complete")
            cont_id, cont_type, cont_body, size = await self._read_packet(reader, first_byte)
            if cont_id != req_id or cont_type != PACKET_RESPONSE:
                raise RCONError("RCON continuation response mismatch")
            chunks.append(cont_body)
            if size < 4000:
                break
        return "".join(chunks)

    @staticmethod
    def _encode_packet(req_id: int, ptype: int, body: str) -> bytes:
        body_bytes = body.encode("utf-8")
        length = 10 + len(body_bytes)
        return struct.pack("<iii", length, req_id, ptype) + body_bytes + b"\x00\x00"

    @staticmethod
    async def _read_packet(
        reader: asyncio.StreamReader, prefix: bytes = b""
    ) -> tuple[int, int, str, int]:
        raw = await reader.readexactly(12 - len(prefix))
        length, req_id, ptype = struct.unpack("<iii", prefix + raw)
        if length < 10 or length > 1024 * 1024:
            raise RCONError(f"Invalid RCON packet length: {length}")
        body_bytes = await reader.readexactly(length - 8)
        if body_bytes[-1] or body_bytes[-2]:
            raise RCONError("Invalid RCON packet terminator")
        body = body_bytes[:-2].decode("utf-8", errors="replace").rstrip("\x00")
        return req_id, ptype, body, length - 10

    def _detach(self) -> asyncio.StreamWriter | None:
        writer, self._writer = self._writer, None
        self._reader = None
        return writer

    def _abort(self) -> None:
        writer = self._detach()
        if writer is not None:
            writer.transport.abort()

    async def close(self) -> None:
        writer = self._detach()
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(self._timeout):
                    await writer.wait_closed()
            except asyncio.CancelledError:
                writer.transport.abort()
                raise
            except OSError:
                writer.transport.abort()


class PersistentRCONClient:
    """Long-lived RCON connection reused across collection ticks.

    The Minecraft server opens a fresh RCON session for every TCP connection
    (logging "Thread RCON Client started / shutting down" each time). Keeping
    one connection open avoids that reconnect churn and the small cost of
    authenticating every poll. Failed connections are replaced, but only commands
    known not to have been sent are retried. The timeout covers lock acquisition,
    connection/authentication, all attempts and backoff, and the complete reply.
    """

    def __init__(
        self,
        host: str,
        port: int,
        password: str,
        timeout: float = 5.0,
        max_retries: int = 3,
        retry_delay: float = 1.0,
    ) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._timeout = timeout
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._lock = asyncio.Lock()
        self._client: AsyncRCONClient | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def password(self) -> str:
        return self._password

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client._writer is not None

    async def _ensure_connected(self, deadline: float) -> AsyncRCONClient:
        if self._client is not None and self._client._writer is not None:
            return self._client
        client = AsyncRCONClient(self._host, self._port, self._password, self._timeout)
        await client.connect(deadline=deadline)
        self._client = client
        return client

    async def send_command(self, command: str) -> str:
        deadline = _command_deadline(self._timeout)
        try:
            async with asyncio.timeout_at(deadline):
                _check_deadline(deadline)
                await self._lock.acquire()
        except TimeoutError as exc:
            raise RCONCommandNotSentError("RCON deadline expired waiting to send") from exc

        try:
            for attempt in range(self._max_retries):
                try:
                    client = await self._ensure_connected(deadline)
                    return await client.send_command(command, deadline=deadline)
                except (asyncio.CancelledError, AuthenticationError, RCONDeliveryUnknownError):
                    self._client = None
                    raise
                except RCONCommandNotSentError:
                    self._client = None
                    if attempt == self._max_retries - 1:
                        raise
                    try:
                        async with asyncio.timeout_at(deadline):
                            _check_deadline(deadline)
                            await asyncio.sleep(self._retry_delay)
                    except TimeoutError as exc:
                        raise RCONCommandNotSentError(
                            "RCON deadline expired before command was sent"
                        ) from exc
            raise RCONCommandNotSentError("RCON command was not sent: no attempts configured")
        finally:
            self._lock.release()

    async def close(self) -> None:
        async with self._lock:
            client, self._client = self._client, None
            if client is not None:
                await client.close()


def _strip_mc_color_codes(text: str) -> str:
    """Remove Minecraft color/format codes (``§`` + one hex/letter char)."""
    return re.sub(r"\u00a7[0-9a-fk-or]", "", text)


def _first_number(text: str) -> float | None:
    match = re.search(r"-?\d+\.?\d*", text)
    if match:
        try:
            return float(match.group(0))
        except ValueError:
            return None
    return None


def _clamp_tps(value: float) -> float:
    # Deliberate asymmetry: clamp legitimate overshoot > 20.0 to 20.0,
    # but do NOT clamp negative values so domain validator can reject garbage loudly.
    return min(value, 20.0) if value >= 0.0 else value


def parse_tps(response: str) -> float | None:
    text = _strip_mc_color_codes(response)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("TPS from last"):
            # e.g. "TPS from last 5s, 1m, 5m, 15m: 20.0, 20.0, 20.0, 20.0"
            # first value after the colon is the "last 5s" TPS.
            after = line.split(":", 1)[1] if ":" in line else line
            value = _first_number(after)
            if value is not None:
                return _clamp_tps(value)
            continue
        if "Overall TPS" in line:
            for sep in ("=", ":"):
                if sep in line:
                    value = _first_number(line.split(sep, 1)[1])
                    if value is not None:
                        return _clamp_tps(value)
            value = _first_number(line)
            if value is not None:
                return _clamp_tps(value)

    # Forge/Spark common patterns
    # Spark: "Server TPS: 19.8" or "TPS: 19.8"
    match = re.search(r"(?:Server\s+)?TPS\s*[=:]\s*(-?[\d.]+)", text, re.IGNORECASE)
    if match:
        try:
            return _clamp_tps(float(match.group(1)))
        except ValueError:
            pass

    # Generic "avg/average" pattern
    match = re.search(r"(?:avg|average)\s*[=:]\s*(-?[\d.]+)", text, re.IGNORECASE)
    if match:
        try:
            return _clamp_tps(float(match.group(1)))
        except ValueError:
            pass

    return None


def parse_player_count(response: str) -> int:
    match = re.search(r"There are (\d+) of a max of", response)
    if match:
        return int(match.group(1))
    match = re.search(r"(\d+)\s+online", response)
    if match:
        return int(match.group(1))
    parts = response.split("/")
    if len(parts) >= 2:
        try:
            return int(parts[0].strip().split()[-1])
        except (ValueError, IndexError):
            pass
    return 0

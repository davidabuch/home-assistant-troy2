"""Local HTTP client for Screen Innovations TRO.Y 2."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any, TypeVar

from aiohttp import ClientError, ClientResponseError, ClientSession

_T = TypeVar("_T")


class Troy2Error(Exception):
    """Base TRO.Y 2 communication error."""

    category = "protocol"
    controller_relevant = False
    shutdown = False


class Troy2ConnectionError(Troy2Error):
    """The TRO.Y controller could not be reached."""

    category = "connection"
    controller_relevant = True


class Troy2TimeoutError(Troy2ConnectionError):
    """A TRO.Y request exceeded the proven HTTP timeout."""

    category = "timeout"


class Troy2HttpError(Troy2ConnectionError):
    """TRO.Y returned an unsuccessful HTTP response."""

    category = "http"


class Troy2ShutdownError(Troy2ConnectionError):
    """Home Assistant closed the shared session during shutdown."""

    category = "shutdown"
    controller_relevant = False
    shutdown = True


class Troy2DiscoveryError(Troy2Error):
    """The controller answered, but its discovery data was unusable."""


class Troy2TransientPositionError(Troy2Error):
    """A temporary empty or incomplete position response."""

    category = "transient_position"


class Troy2IncompleteResponseError(Troy2Error):
    """The response did not establish whether a command was delivered."""

    category = "incomplete_response"


class Troy2TransientCommandError(Troy2IncompleteResponseError):
    """An incomplete wireless command acknowledgement."""

    category = "transient_command"


class Troy2EmptyCommandError(Troy2TransientCommandError):
    """TRO.Y returned file empty, not proof of command delivery."""

    category = "file_empty_command"


class Troy2NodeDiscoveryError(Troy2Error):
    """A wireless address lookup returned no usable network address."""

    category = "node_discovery"


class Troy2NodeAddressError(Troy2Error):
    """A wireless operation failed in a way consistent with a stale NWK ID."""

    category = "node_address"


class Troy2CommandSupersededError(Troy2Error):
    """A newer command invalidated an older command or recovery."""

    category = "superseded"


class Troy2CommandRecoveryError(Troy2Error):
    """Bounded command recovery ended without sufficient evidence."""

    category = "command_recovery"


class Troy2ControllerContext:
    """Coordinate all traffic sent to one TRO.Y controller."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.poll_not_before = 0.0
        self.request_in_progress = False
        self.total_successful_requests = 0
        self.total_failed_requests = 0
        self._recent_latencies: deque[float] = deque(maxlen=50)

    def request_started(self) -> float:
        """Record the start of one physical HTTP request."""
        self.request_in_progress = True
        return monotonic()

    def request_finished(self, started: float, *, successful: bool) -> None:
        """Record completion of one physical HTTP request."""
        self.request_in_progress = False
        self._recent_latencies.append(max(0.0, monotonic() - started))
        if successful:
            self.total_successful_requests += 1
        else:
            self.total_failed_requests += 1

    @property
    def recent_latencies(self) -> tuple[float, ...]:
        """Return an immutable latency sample for diagnostics."""
        return tuple(self._recent_latencies)

    def defer_position_polls(self, seconds: float = 2.0) -> None:
        """Keep background polling away from a just-issued command."""
        self.poll_not_before = max(self.poll_not_before, monotonic() + seconds)

    async def wait_until_poll_allowed(self) -> None:
        """Wait until the controller has had time to process commands."""
        delay = self.poll_not_before - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)


@dataclass(frozen=True, slots=True)
class Troy2ShadeDescription:
    """A motor discovered in the TRO.Y Device Integration Table."""

    vadr_entry: int
    label: str
    native_id: str
    assigned_id: str
    wired: bool
    node_id: str | None


class Troy2HubApi:
    """Controller-level client used for discovery."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        context: Troy2ControllerContext | None = None,
    ) -> None:
        self._session = session
        self._host = normalize_host(host)
        self._url = f"http://{self._host}/troy.cgi"
        self._context = context

    @property
    def host(self) -> str:
        return self._host

    async def async_discover_shades(self) -> list[Troy2ShadeDescription]:
        """Discover all user-created motor records."""
        index_data = await self._async_request({"cmd": "32"})
        indexes = index_data.get("indexes")
        if not isinstance(indexes, list):
            raise Troy2DiscoveryError(
                f"Unexpected device index response: {index_data}"
            )
        try:
            max_user = int(index_data.get("maxUser", 480))
        except (TypeError, ValueError) as err:
            raise Troy2DiscoveryError(
                f"Invalid maximum user index: {index_data}"
            ) from err

        shades: dict[str, Troy2ShadeDescription] = {}
        record_errors: list[Troy2Error] = []
        for raw_index in indexes:
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if index > max_user:
                continue

            try:
                record = await self._async_request(
                    {"cmd": "2", "int1": str(index)}
                )
            except Troy2Error as err:
                # One malformed/offline device must not prevent other shades
                # on the same controller from being set up.
                record_errors.append(err)
                continue
            if record.get("type") != 1 or record.get("deviceFunction") != "motor":
                continue

            native_id = str(record.get("nativeID", "")).strip().upper()
            if not native_id or native_id in shades:
                continue
            wired = len(native_id) == 6
            node_id = None
            if not wired:
                try:
                    node_id = await self.async_lookup_node(native_id)
                except Troy2Error:
                    # The permanent native ID is enough to preserve entity
                    # identity. Runtime polling can resolve a sleeping or
                    # rejoined Zigbee shade later.
                    node_id = None

            shades[native_id] = Troy2ShadeDescription(
                vadr_entry=index,
                label=str(record.get("label") or f"TRO.Y Shade {index}"),
                native_id=native_id,
                assigned_id=str(record.get("assignedID", "")),
                wired=wired,
                node_id=node_id,
            )

        if shades:
            return list(shades.values())
        if record_errors:
            raise record_errors[-1]
        return []

    async def async_lookup_node(self, native_id: str) -> str:
        """Translate a permanent wireless IEEE ID into its current NWK ID."""
        data = await self._async_request(
            {"cmd": "71", "int1": "31", "str1": native_id}
        )
        node = data.get("node")
        if not isinstance(node, str) or not node:
            raise Troy2Error(f"Unable to resolve wireless node for {native_id}: {data}")
        return node.upper().removeprefix("0X")

    async def _async_request(self, params: dict[str, str]) -> dict[str, Any]:
        if self._context is None:
            return await _async_request(self._session, self._url, self._host, params)
        async with self._context.lock:
            return await _async_request(
                self._session,
                self._url,
                self._host,
                params,
                self._context,
            )


class Troy2Api:
    """Client for one discovered TRO.Y shade."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        shade: Troy2ShadeDescription,
        context: Troy2ControllerContext,
    ) -> None:
        self._session = session
        self._host = normalize_host(host)
        self._shade = shade
        self._context = context
        self._node_id = shade.node_id
        self._url = f"http://{self._host}/troy.cgi"

    @property
    def host(self) -> str:
        return self._host

    @property
    def node_id(self) -> str:
        return self._node_id or self._shade.native_id

    @property
    def shade(self) -> Troy2ShadeDescription:
        return self._shade

    async def async_get_position(self) -> int:
        """Return position using Home Assistant's 0-closed/100-open scale."""
        async with self._context.lock:
            if self._shade.wired:
                troy_position = await self._async_get_wired_position()
            else:
                troy_position = await self._async_retry_wireless(
                    self._async_get_wireless_position
                )
        return 100 - troy_position

    async def async_open(self, *, recover_node: bool = True) -> None:
        async with self._context.lock:
            if self._shade.wired:
                await self._async_wired_command("UP")
            elif recover_node:
                await self._async_retry_wireless(
                    lambda: self._async_wireless_command("UP")
                )
            else:
                await self._async_wireless_command("UP")
            self._context.defer_position_polls()

    async def async_close(self, *, recover_node: bool = True) -> None:
        async with self._context.lock:
            if self._shade.wired:
                await self._async_wired_command("DOWN")
            elif recover_node:
                await self._async_retry_wireless(
                    lambda: self._async_wireless_command("DOWN")
                )
            else:
                await self._async_wireless_command("DOWN")
            self._context.defer_position_polls()

    async def async_stop(self, *, recover_node: bool = True) -> None:
        async with self._context.lock:
            if self._shade.wired:
                await self._async_wired_command("STOP")
            elif recover_node:
                await self._async_retry_wireless(
                    lambda: self._async_wireless_command("STOP")
                )
            else:
                await self._async_wireless_command("STOP")
            self._context.defer_position_polls()

    async def async_set_position(
        self, position: int, *, recover_node: bool = True
    ) -> None:
        """Set a Home Assistant position after converting to TRO.Y's scale."""
        position = max(0, min(100, int(position)))
        troy_position = 100 - position
        async with self._context.lock:
            if self._shade.wired:
                # Somfy SDN exact-position commands support intermediate values.
                # The two travel limits use the dedicated UP/DOWN commands.
                if position == 100:
                    await self._async_wired_command("UP")
                elif position == 0:
                    await self._async_wired_command("DOWN")
                else:
                    await self._async_set_wired_position(troy_position)
            elif recover_node:
                await self._async_retry_wireless(
                    lambda: self._async_set_wireless_position(troy_position)
                )
            else:
                await self._async_set_wireless_position(troy_position)
            self._context.defer_position_polls()

    async def async_set_wired_speeds(
        self,
        up_speed: int,
        down_speed: int,
        slow_speed: int,
    ) -> None:
        """Set the three persistent rolling speeds of an RS485 motor."""
        if not self._shade.wired:
            raise Troy2Error(
                f"Speed settings are only supported for wired shades; "
                f"{self._shade.label} is wireless"
            )

        speeds = (up_speed, down_speed, slow_speed)
        if any(not 0 <= speed <= 0xFF for speed in speeds):
            raise Troy2Error("Wired motor speeds must fit in one byte")

        async with self._context.lock:
            address = self._wired_address()

            # Change rolling speeds only. Motor direction is an independent
            # persistent setting and must remain untouched.
            await self._async_wired_request(
                f"130E00010000{address}"
                f"{up_speed:02X}{down_speed:02X}{slow_speed:02X}0000"
            )
            self._context.defer_position_polls()

    async def _async_get_wireless_position(self) -> int:
        params = {
            "cmd": "71",
            "int1": "18",
            "int2": "1000",
            "str1": f"0x{self._wireless_node()}",
            "str2": "LEVEL_RD",
        }
        data = await self._async_request(params)

        if data.get("msg") == "file empty":
            raise Troy2TransientPositionError(
                f"TRO.Y position temporarily unavailable for {self._shade.label}"
            )
        if data.get("result") is False:
            raise Troy2NodeAddressError(
                f"TRO.Y rejected position request for {self._shade.label}"
            )

        try:
            value = int(data["ATTR"]["attrValue"])
        except (KeyError, TypeError, ValueError) as err:
            raise Troy2Error(f"Unexpected position response: {data}") from err
        if not 0 <= value <= 100:
            raise Troy2TransientPositionError(
                f"TRO.Y wireless position outside 0–100: {value}"
            )
        return value

    async def _async_set_wireless_position(self, troy_position: int) -> None:
        """Set a wireless position using its current NWK address."""
        params = {
            "cmd": "71",
            "int1": "18",
            "str1": self._wireless_node(),
            "str2": "GOTO",
            "str3": str(troy_position),
        }
        data = await self._async_request(params)
        self._check_wireless_command_response("GOTO", data)

    async def _async_retry_wireless(
        self,
        operation: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Retry once after resolving a wireless shade's current NWK ID."""
        try:
            return await operation()
        except Troy2NodeAddressError as original_error:
            try:
                await self._async_resolve_wireless_node()
            except Troy2Error as resolution_error:
                raise original_error from resolution_error
            return await operation()

    async def _async_get_wired_position(self) -> int:
        """Read the motor's live physical position."""
        address = self._wired_address()
        packet = f"0C0B00010000{address}0000"
        data = await self._async_request(
            {"cmd": "49", "str1": packet, "str2": "0D"}
        )
        if data.get("msg") == "file empty":
            raise Troy2TransientPositionError("TRO.Y position response not ready")
        raw_sdn = data.get("rawSDN")
        if not isinstance(raw_sdn, str):
            raise Troy2TransientPositionError(
                f"Incomplete wired position response: {data}"
            )
        try:
            raw = bytes.fromhex(raw_sdn)
            if raw[0] != 0x0D:
                raise ValueError(f"Expected POST_MOTOR_POSITION, got {raw[0]:02X}")
            value = raw[11]
        except (ValueError, IndexError) as err:
            raise Troy2TransientPositionError(
                f"Incomplete wired position packet: {raw_sdn}"
            ) from err
        return max(0, min(100, value))

    async def _async_get_wired_intermediate_position(self) -> None:
        """Run TRO.Y's IP-slot query used by its wired GO sequence."""
        address = self._wired_address()
        packet = f"250C00010000{address}090000"
        await self._async_request(
            {"cmd": "49", "str1": packet, "str2": "35"}
        )

    async def _async_set_wired_position(self, troy_position: int) -> None:
        """Reproduce TRO.Y's complete SDN go-to-position sequence."""
        address = self._wired_address()

        # TRO.Y prepares its wired/SDN routing context before each of the first
        # three transactions. The captured selector is the constant int1=5;
        # it is not the motor's Device Integration Table index.
        await self._async_select_wired_device()
        await self._async_get_wired_intermediate_position()

        await self._async_select_wired_device()
        await self._async_wired_request(
            f"150F00010000{address}0309{troy_position:02X}000000"
        )

        await self._async_select_wired_device()
        await self._async_get_wired_intermediate_position()

        # Execute the move-to-programmed-position command, then complete the
        # same register sequence used by the TRO.Y Device Integration Table.
        await self._async_wired_request(
            f"030F00010000{address}020900000000"
        )
        await self._async_wired_request(
            f"150F00010000{address}000900000000"
        )

    async def _async_select_wired_device(self) -> None:
        """Prepare the wired interface exactly as the TRO.Y UI does."""
        await self._async_request({"cmd": "37", "int1": "5"})

    async def _async_wireless_command(self, command: str) -> None:
        params = {
            "cmd": "71",
            "int1": "18",
            "str1": f"0x{self._wireless_node()}",
            "str2": command,
        }
        data = await self._async_request(params)
        self._check_wireless_command_response(command, data)

    @staticmethod
    def _check_wireless_command_response(
        command: str, data: dict[str, Any]
    ) -> None:
        """Only a boolean true without the known incomplete marker is an ACK."""
        if data.get("msg") == "file empty":
            raise Troy2EmptyCommandError(
                f"TRO.Y incomplete {command} acknowledgement: file empty"
            )
        if data.get("result") is True:
            return
        if data.get("result") is False:
            # Rejection is consistent with a stale address, not proof of one.
            raise Troy2NodeAddressError(f"TRO.Y rejected {command} command: {data}")
        raise Troy2TransientCommandError(
            f"TRO.Y incomplete {command} acknowledgement: {data}"
        )

    async def async_resolve_wireless_node(self) -> bool:
        """Resolve one address in one locked transaction; report whether it changed."""
        async with self._context.lock:
            return await self._async_resolve_wireless_node()

    async def _async_resolve_wireless_node(self) -> bool:
        data = await self._async_request(
            {"cmd": "71", "int1": "31", "str1": self._shade.native_id}
        )
        node = data.get("node")
        normalized = node.upper().removeprefix("0X") if isinstance(node, str) else ""
        if (
            data.get("msg") == "file empty"
            or data.get("result") is False
            or len(normalized) != 4
            or any(char not in "0123456789ABCDEF" for char in normalized)
        ):
            raise Troy2NodeDiscoveryError(
                f"Unable to re-resolve wireless node for {self._shade.native_id}: {data}"
            )
        changed = normalized != self._node_id
        self._node_id = normalized
        return changed

    async def _async_wired_command(self, command: str) -> None:
        address = self._wired_address()
        if command == "UP":
            packet = f"030F00010000{address}010000000000"
        elif command == "DOWN":
            packet = f"030F00010000{address}000000000000"
        else:
            packet = f"020C00010000{address}000000"
        await self._async_wired_request(packet)

    async def _async_wired_request(self, packet: str) -> None:
        data = await self._async_request({"cmd": "49", "str1": packet})
        # SDN command responses are not uniform. Some return {"result": true},
        # while others return a different successful JSON payload. An HTTP 200
        # response is accepted unless TRO.Y explicitly reports result=false.
        if data.get("result") is False:
            raise Troy2Error(f"TRO.Y rejected wired command: {data}")

    def _wireless_node(self) -> str:
        if not self._node_id:
            raise Troy2NodeAddressError(
                f"No wireless node address for {self._shade.label}"
            )
        return self._node_id

    def _wired_address(self) -> str:
        try:
            raw = bytes.fromhex(self._shade.native_id)
        except ValueError as err:
            raise Troy2Error(f"Invalid wired native ID: {self._shade.native_id}") from err
        if len(raw) != 3:
            raise Troy2Error(f"Invalid wired native ID: {self._shade.native_id}")
        return raw[::-1].hex().upper()

    async def _async_request(self, params: dict[str, str]) -> dict[str, Any]:
        return await _async_request(
            self._session,
            self._url,
            self._host,
            params,
            self._context,
        )


def normalize_host(host: str) -> str:
    """Normalize a user-supplied controller host for identity and URLs."""
    normalized = host.strip().rstrip("/")
    lowered = normalized.lower()
    for prefix in ("http://", "https://"):
        if lowered.startswith(prefix):
            normalized = normalized[len(prefix) :]
            break
    return normalized.rstrip("/").lower()


async def _async_request(
    session: ClientSession,
    url: str,
    host: str,
    params: dict[str, str],
    context: Troy2ControllerContext | None = None,
) -> dict[str, Any]:
    started = context.request_started() if context is not None else monotonic()
    successful = False
    try:
        async with session.get(url, params=params, timeout=10) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        if not isinstance(data, dict):
            raise Troy2IncompleteResponseError(f"Unexpected response type: {type(data).__name__}")
        successful = True
    except TimeoutError as err:
        raise Troy2TimeoutError("TRO.Y request timed out after 10 seconds") from err
    except ClientResponseError as err:
        raise Troy2HttpError(f"TRO.Y HTTP request failed with status {err.status}") from err
    except ClientError as err:
        raise Troy2ConnectionError(
            f"Unable to communicate with TRO.Y 2 at {host}: "
            f"{str(err) or type(err).__name__}"
        ) from err
    except ValueError as err:
        raise Troy2IncompleteResponseError(f"Invalid JSON response from TRO.Y 2 at {host}: {err}") from err
    except RuntimeError as err:
        # aiohttp raises RuntimeError("Session is closed") during an orderly
        # Home Assistant shutdown. Normalize only that known session state;
        # unrelated RuntimeError programming faults must remain visible.
        if getattr(session, "closed", False) or str(err) == "Session is closed":
            raise Troy2ShutdownError(
                "Home Assistant HTTP session closed during TRO.Y shutdown"
            ) from err
        raise
    finally:
        if context is not None:
            context.request_finished(started, successful=successful)
    return data

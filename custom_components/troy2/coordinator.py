"""Controller-level runtime for Screen Innovations TRO.Y 2."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    Troy2Api,
    Troy2CommandRecoveryError,
    Troy2CommandSupersededError,
    Troy2ConnectionError,
    Troy2ControllerContext,
    Troy2Error,
    Troy2IncompleteResponseError,
    Troy2NodeAddressError,
    Troy2ShutdownError,
)
from .const import (
    COMMUNICATION_FAILURE_GRACE_SECONDS,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    MAX_FAILURE_POLL_BACKOFF_SECONDS,
    MOVEMENT_MINIMUM_POLL_SECONDS,
    MOVEMENT_POLL_INTERVAL_SECONDS,
    MOVEMENT_POLL_TIMEOUT_SECONDS,
    MOVEMENT_STABLE_POLLS,
)

_LOGGER = logging.getLogger(__name__)

_MAX_CONSECUTIVE_COMMANDS = 4
# A December field observation included a 53-second gap in position reports.
# Do not treat a few unchanged readings as proof an ambiguous command failed.
_RECOVERY_OBSERVATION_SECONDS = 60
_RECOVERY_ADDRESS_OBSERVATION_SECONDS = 4
_RECOVERY_DEADLINE_SECONDS = 110
_RECOVERY_POLL_SECONDS = 2
_MAX_COMMAND_ATTEMPTS = 2
_MAX_LOOKUP_ATTEMPTS = 2

# Explicit automation-only target sessions have one shared retry budget.
# A stopped shade after observed progress may be a native STOP or obstruction.
# Do not replay that motion without a new explicit request.
_VERIFIED_OBSERVATION_SECONDS = 90
_VERIFIED_DEADLINE_SECONDS = 300
_VERIFIED_MAX_ATTEMPTS = 3
_VERIFIED_MAX_POLL_GAP_SECONDS = 25
_VERIFIED_MIN_OBSERVATIONS = 4
_VERIFIED_REVERSAL_CONFIRM_SECONDS = 6
_VERIFIED_REVERSAL_MIN_OBSERVATIONS = 3


@dataclass(slots=True)
class _ShadeRuntimeState:
    """Mutable state owned only by the controller runtime."""

    api: Troy2Api
    order: int
    position: int | None = None
    unexpected_closed_since: float | None = None
    last_success: float | None = None
    last_attempt: float | None = None
    failure_started: float | None = None
    failure_category: str | None = None
    failure_reason: str | None = None
    consecutive_failures: int = 0
    confirmed_unavailable: bool = False
    verification_required: bool = False
    target_position: int | None = None
    movement_direction: str | None = None
    rapid_polling: bool = False
    movement_started: float | None = None
    movement_last_position: int | None = None
    movement_stable_polls: int = 0
    next_poll_due: float = 0.0
    poll_lateness: float = 0.0
    max_poll_lateness: float = 0.0
    position_observed_at: float | None = None
    command_generation: int = 0
    recovery: _CommandRequest | None = None
    command_status: str | None = None
    command_failure_category: str | None = None
    command_failures: int = 0
    command_attempts: int = 0
    command_acknowledged: bool = False
    command_recovered: bool = False
    command_verified_target: int | None = None
    command_baseline: int | None = None
    command_target: int | None = None


@dataclass(frozen=True, slots=True)
class Troy2ShadeSnapshot:
    """Immutable privacy-safe view of one shade's runtime state."""

    position: int | None
    position_known: bool
    available: bool
    last_success_age: float | None
    last_attempt_age: float | None
    failure_episode_age: float | None
    failure_category: str | None
    consecutive_failures: int
    target_position: int | None
    movement_direction: str | None
    rapid_polling: bool
    poll_lateness: float
    failure_poll_backoff: float
    verification_required: bool
    command_status: str | None
    command_failure_category: str | None
    command_failures: int
    command_attempts: int
    command_acknowledged: bool
    command_recovered: bool
    command_verified_target: int | None


@dataclass(slots=True)
class _CommandRequest:
    """One real command waiting for the single controller worker."""

    shade_id: str
    operation: Callable[[Troy2Api], Awaitable[None]]
    future: asyncio.Future[None]
    target_position: int | None = None
    direction: str | None = None
    track_movement: bool = False
    generation: int = 0
    attempts: int = 0
    baseline: int | None = None
    deadline: float | None = None
    needs_lookup: bool = False
    lookup_attempts: int = 0
    retry_delay: float = _RECOVERY_OBSERVATION_SECONDS
    observe_since: float | None = None
    observations: int = 0
    retry_queued: bool = False
    verify_target: bool = False
    preflight_done: bool = False
    preflight_sample_attempted: bool = False
    last_observed_position: int | None = None
    last_observation_at: float | None = None
    motion_seen: bool = False
    contrary_since: float | None = None
    contrary_observations: int = 0
    failure_recorded: bool = False


class Troy2ControllerRuntime(DataUpdateCoordinator[dict[str, int]]):
    """Own scheduling, health, and state for every shade on one controller."""

    def __init__(
        self,
        hass: HomeAssistant,
        apis: list[Troy2Api],
        context: Troy2ControllerContext,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN)
        self.context = context
        self._clock = clock
        self._states = {
            api.shade.native_id: _ShadeRuntimeState(api=api, order=index)
            for index, api in enumerate(apis)
        }
        self._commands: deque[_CommandRequest] = deque()
        self._active_command: _CommandRequest | None = None
        self._wake = asyncio.Event()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._consecutive_commands = 0
        self._consecutive_movement_polls = 0
        self._controller_failure_started: float | None = None
        self._controller_failure_shades: set[str] = set()
        self._controller_failure_count = 0
        self._controller_failure_category: str | None = None
        self._controller_confirmed_unavailable = False
        self._last_controller_success: float | None = None
        self._max_poll_lateness = 0.0

    @property
    def apis(self) -> tuple[Troy2Api, ...]:
        """Return the fixed collection of shade clients."""
        return tuple(state.api for state in self._states.values())

    @property
    def shade_count(self) -> int:
        return len(self._states)

    @property
    def scheduler_running(self) -> bool:
        return self._scheduler_task is not None and not self._scheduler_task.done()

    @property
    def pending_work_count(self) -> int:
        now = self._clock()
        due = sum(state.next_poll_due <= now for state in self._states.values())
        return len(self._commands) + due

    @property
    def maximum_poll_lateness(self) -> float:
        return self._max_poll_lateness

    @property
    def last_controller_success_age(self) -> float | None:
        return self._age(self._last_controller_success)

    @property
    def controller_failure_episode_age(self) -> float | None:
        return self._age(self._controller_failure_started)

    @property
    def controller_failure_category(self) -> str | None:
        return self._controller_failure_category

    @property
    def controller_confirmed_unavailable(self) -> bool:
        return self._controller_confirmed_unavailable

    def api_for(self, shade_id: str) -> Troy2Api:
        return self._states[shade_id].api

    def shade_snapshot(self, shade_id: str) -> Troy2ShadeSnapshot:
        """Return an immutable view for entities and diagnostics."""
        state = self._states[shade_id]
        established = state.position is not None or state.last_success is not None
        available = (
            established
            and not state.confirmed_unavailable
            and not self._controller_confirmed_unavailable
            and not state.verification_required
        )
        return Troy2ShadeSnapshot(
            position=state.position,
            position_known=state.position is not None,
            available=available,
            last_success_age=self._age(state.last_success),
            last_attempt_age=self._age(state.last_attempt),
            failure_episode_age=self._age(state.failure_started),
            failure_category=state.failure_category,
            consecutive_failures=state.consecutive_failures,
            target_position=state.target_position,
            movement_direction=state.movement_direction,
            rapid_polling=state.rapid_polling,
            poll_lateness=state.poll_lateness,
            failure_poll_backoff=self._failure_poll_backoff(state),
            verification_required=state.verification_required,
            command_status=state.command_status,
            command_failure_category=state.command_failure_category,
            command_failures=state.command_failures,
            command_attempts=state.command_attempts,
            command_acknowledged=state.command_acknowledged,
            command_recovered=state.command_recovered,
            command_verified_target=state.command_verified_target,
        )

    async def async_start(self) -> None:
        """Start background initial acquisition and ongoing scheduling."""
        if self.scheduler_running:
            return
        self._stopping = False
        # A zero due-time means "poll immediately" before the runtime starts,
        # but it is not a timestamp in the monotonic clock's current epoch.
        # Anchor initial work to now so startup uptime is never reported as
        # scheduler poll lateness.
        now = self._clock()
        for state in self._states.values():
            state.next_poll_due = now
        self._scheduler_task = self.hass.async_create_background_task(
            self._async_scheduler_loop(),
            f"{DOMAIN}_controller_scheduler",
        )

    async def async_shutdown(self) -> None:
        """Stop all controller work and settle every waiter."""
        self._stopping = True
        self._wake.set()
        while self._commands:
            command = self._commands.popleft()
            if not command.future.done():
                command.future.set_exception(
                    Troy2ShutdownError("TRO.Y controller runtime is stopping")
                )
        task = self._scheduler_task
        self._scheduler_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._active_command is not None:
            future = self._active_command.future
            if not future.done():
                future.set_exception(
                    Troy2ShutdownError("TRO.Y controller runtime stopped")
                )
            self._active_command = None
        for state in self._states.values():
            if state.recovery is not None:
                self._finish_recovery(
                    state,
                    state.recovery,
                    "shutdown",
                    Troy2ShutdownError("TRO.Y controller runtime is stopping"),
                )
            self._stop_movement(state)

    async def async_open(self, shade_id: str) -> None:
        await self._async_submit_command(
            shade_id,
            lambda api: (
                api.async_open() if api.shade.wired else api.async_open(recover_node=False)
            ),
            target_position=100,
            direction="opening",
            track_movement=True,
        )

    async def async_close(self, shade_id: str) -> None:
        await self._async_submit_command(
            shade_id,
            lambda api: (
                api.async_close() if api.shade.wired else api.async_close(recover_node=False)
            ),
            target_position=0,
            direction="closing",
            track_movement=True,
        )

    async def async_stop(self, shade_id: str) -> None:
        await self._async_submit_command(
            shade_id,
            lambda api: (
                api.async_stop() if api.shade.wired else api.async_stop(recover_node=False)
            ),
            track_movement=True,
        )

    async def async_set_position(self, shade_id: str, position: int) -> None:
        position = max(0, min(100, int(position)))
        current = self._states[shade_id].position
        direction = None
        if current is not None:
            if position > current:
                direction = "opening"
            elif position < current:
                direction = "closing"
        await self._async_submit_command(
            shade_id,
            lambda api: (
                api.async_set_position(position)
                if api.shade.wired
                else api.async_set_position(position, recover_node=False)
            ),
            target_position=position,
            direction=direction,
            track_movement=True,
        )

    async def async_ensure_position(self, shade_id: str, position: int) -> None:
        """Complete only on a fresh observed wireless target or explicit failure."""
        if self._states[shade_id].api.shade.wired:
            raise Troy2Error("Verified target recovery is supported on wireless shades only")
        if not 0 <= position <= 100:
            raise Troy2Error("Verified target position must be between 0 and 100")

        async def operation(api: Troy2Api) -> None:
            if position == 100:
                await api.async_open(recover_node=False)
            elif position == 0:
                await api.async_close(recover_node=False)
            else:
                await api.async_set_position(position, recover_node=False)

        await self._async_submit_command(
            shade_id,
            operation,
            target_position=position,
            track_movement=True,
            verify_target=True,
        )

    async def async_set_wired_speeds(
        self,
        shade_id: str,
        up_speed: int,
        down_speed: int,
        slow_speed: int,
    ) -> None:
        await self._async_submit_command(
            shade_id,
            lambda api: api.async_set_wired_speeds(
                up_speed,
                down_speed,
                slow_speed,
            ),
        )

    async def _async_submit_command(
        self,
        shade_id: str,
        operation: Callable[[Troy2Api], Awaitable[None]],
        *,
        target_position: int | None = None,
        direction: str | None = None,
        track_movement: bool = False,
        verify_target: bool = False,
    ) -> None:
        if self._stopping or not self.scheduler_running:
            raise Troy2ShutdownError("TRO.Y controller runtime is not running")
        state = self._states[shade_id]
        if track_movement and not state.api.shade.wired:
            state.command_generation += 1
            # Clear the receipt at submission, even before the worker can
            # dispatch a newer manual command. Automation ownership must not
            # use a superseded session's successful receipt.
            had_verified_target = state.command_verified_target is not None
            state.command_verified_target = None
            if state.recovery is not None:
                self._finish_recovery(
                    state,
                    state.recovery,
                    "superseded",
                    Troy2CommandSupersededError("Newer shade command superseded recovery"),
                )
            self._stop_movement(state)
            if had_verified_target:
                self._publish_command_state()
        future = asyncio.get_running_loop().create_future()
        self._commands.append(
            _CommandRequest(
                shade_id=shade_id,
                operation=operation,
                future=future,
                target_position=target_position,
                direction=direction,
                track_movement=track_movement,
                generation=state.command_generation,
                verify_target=verify_target,
                deadline=self._clock() + _VERIFIED_DEADLINE_SECONDS if verify_target else None,
            )
        )
        self._wake.set()
        try:
            await future
        finally:
            if future.cancelled() and state.recovery is not None:
                if state.recovery.future is future:
                    self._finish_recovery(state, state.recovery, "cancelled")

    async def _async_scheduler_loop(self) -> None:
        """Run commands and coalesced polls through one fair worker."""
        try:
            while not self._stopping:
                now = self._clock()
                for state in self._states.values():
                    command = state.recovery
                    if (
                        command is not None
                        and command.verify_target
                        and command.deadline is not None
                        and now >= command.deadline
                    ):
                        self._exhaust_recovery(state, command)
                due_state = self._select_due_state(now)
                command = self._select_queued_command()
                command_allowed = command is not None and (
                    due_state is None
                    or self._consecutive_commands < _MAX_CONSECUTIVE_COMMANDS
                )
                if command_allowed:
                    assert command is not None
                    self._commands.remove(command)
                    self._active_command = command
                    try:
                        await self._async_execute_command(self._active_command)
                    except asyncio.CancelledError:
                        if not self._active_command.future.done():
                            self._active_command.future.set_exception(
                                Troy2ShutdownError(
                                    "TRO.Y controller runtime stopped during command"
                                )
                            )
                        raise
                    finally:
                        self._active_command = None
                    self._consecutive_commands += 1
                    continue
                if due_state is not None:
                    was_movement_poll = due_state.rapid_polling
                    await self._async_poll_state(due_state)
                    self._consecutive_commands = 0
                    self._consecutive_movement_polls = (
                        self._consecutive_movement_polls + 1
                        if was_movement_poll
                        else 0
                    )
                    continue
                await self._async_wait_for_work(now)
        except asyncio.CancelledError:
            return

    def _unsampled_preflight(self, state: _ShadeRuntimeState) -> bool:
        command = state.recovery
        return (
            command is not None
            and command.verify_target
            and not command.preflight_sample_attempted
            and self._command_is_current(state, command)
        )

    def _select_queued_command(self) -> _CommandRequest | None:
        """Prepare concurrent targets before transmitting sibling commands."""
        if not self._commands:
            return None
        first = self._commands[0]
        if not first.verify_target or not first.preflight_done:
            return first

        # Complete queued initial registrations and let ordinary commands
        # (including STOP) through the barrier. A sibling whose first poll
        # failed must not prevent other targets from proceeding indefinitely.
        for candidate in self._commands:
            if not candidate.verify_target or not candidate.preflight_done:
                return candidate
        if any(self._unsampled_preflight(state) for state in self._states.values()):
            return None
        return first

    def _select_due_state(self, now: float) -> _ShadeRuntimeState | None:
        if self.context.poll_not_before > monotonic():
            return None
        due = [state for state in self._states.values() if state.next_poll_due <= now]
        if not due:
            return None
        preflights = [state for state in due if self._unsampled_preflight(state)]
        if preflights:
            return min(preflights, key=lambda state: (state.next_poll_due, state.order))
        moving = [state for state in due if state.rapid_polling]
        idle = [state for state in due if not state.rapid_polling]
        # Give rapid observation priority, but alternate with due idle work so
        # one or many moving shades cannot starve the rest of the controller.
        candidates = (
            moving
            if moving and (not idle or self._consecutive_movement_polls == 0)
            else idle
        )
        return min(candidates, key=lambda state: (state.next_poll_due, state.order))

    async def _async_wait_for_work(self, now: float) -> None:
        next_due = min(
            (state.next_poll_due for state in self._states.values()),
            default=now + DEFAULT_SCAN_INTERVAL_SECONDS,
        )
        delay = max(0.0, next_due - now)
        poll_delay = self.context.poll_not_before - monotonic()
        if poll_delay > 0:
            delay = max(delay, poll_delay)
        # A target deadline is independent of poll backoff and controller deferral.
        deadlines = [
            command.deadline
            for state in self._states.values()
            if (command := state.recovery) is not None
            and command.verify_target
            and command.deadline is not None
        ]
        if deadlines:
            delay = min(delay, max(0.0, min(deadlines) - now))
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=delay)
        except TimeoutError:
            pass

    def _command_is_current(
        self, state: _ShadeRuntimeState, command: _CommandRequest
    ) -> bool:
        return (
            not self._stopping
            and not command.future.done()
            and (state.api.shade.wired or command.generation == state.command_generation)
        )

    def _publish_command_state(self) -> None:
        # The existing coordinator listener also updates cover diagnostic attributes.
        self.async_set_updated_data(self._positions())

    def _finish_recovery(
        self,
        state: _ShadeRuntimeState,
        command: _CommandRequest,
        status: str,
        error: Troy2Error | None = None,
    ) -> None:
        if state.recovery is command:
            state.recovery = None
        state.command_status = status
        if command.verify_target:
            self._stop_movement(state)
            if status == "target_observed":
                state.command_verified_target = command.target_position
                state.command_recovered = command.attempts > 1 or (
                    command.attempts > 0 and not state.command_acknowledged
                )
        elif status in ("target_observed", "movement_observed", "acknowledged"):
            state.command_recovered = True
        if status == "recovery_exhausted":
            _LOGGER.warning(
                "TRO.Y wireless shade command recovery exhausted (%s)",
                state.command_failure_category,
            )
        if not command.future.done():
            if error is None:
                command.future.set_result(None)
            else:
                command.future.set_exception(error)
        self._publish_command_state()

    def _exhaust_recovery(
        self, state: _ShadeRuntimeState, command: _CommandRequest
    ) -> None:
        if command.verify_target:
            self._record_verified_failure(state, command)
        self._finish_recovery(
            state,
            command,
            "recovery_exhausted",
            Troy2CommandRecoveryError(
                f"TRO.Y command not verified after bounded recovery "
                f"({state.command_failure_category})"
            ),
        )

    async def _async_execute_command(self, command: _CommandRequest) -> None:
        state = self._states[command.shade_id]
        wireless = not state.api.shade.wired and command.track_movement
        if not self._command_is_current(state, command):
            if not command.future.done():
                command.future.set_exception(
                    Troy2CommandSupersededError("Newer shade command superseded dispatch")
                )
            return
        if command.verify_target:
            if not self._prepare_verified_dispatch(state, command):
                return
        elif command.attempts:
            # A newer command, a fresh poll, or a cancellation can invalidate
            # a queued retry between its eligibility decision and dispatch.
            if state.recovery is not command or not command.retry_queued:
                return
            if command.deadline is not None and self._clock() >= command.deadline:
                self._exhaust_recovery(state, command)
                return
            if command.target_position is not None and (
                state.position != command.baseline
                or state.position_observed_at is None
                or self._clock() - state.position_observed_at > 10
            ):
                command.retry_queued = False
                command.observe_since = None
                command.observations = 0
                state.next_poll_due = self._clock()
                return
            state.recovery = None
        else:
            command.baseline = state.position
            state.command_baseline = state.position
            state.command_target = command.target_position
            state.command_acknowledged = False
            state.command_recovered = False
        command.attempts += 1
        command.failure_recorded = False
        if command.verify_target:
            state.command_acknowledged = False
        state.command_attempts = command.attempts
        state.command_status = "dispatching"
        state.last_attempt = self._clock()
        try:
            await command.operation(state.api)
        except Troy2Error as err:
            if not err.shutdown:
                self._record_failure(state, err)
            if not self._command_is_current(state, command):
                if not command.future.done():
                    command.future.set_exception(
                        Troy2CommandSupersededError("Newer shade command superseded recovery")
                    )
                return
            if err.shutdown:
                state.command_status = "shutdown"
                if not command.future.done():
                    command.future.set_exception(err)
                return
            state.command_failure_category = err.category
            state.command_failures += 1
            command.failure_recorded = True
            if wireless and isinstance(
                err,
                (Troy2IncompleteResponseError, Troy2NodeAddressError, Troy2ConnectionError),
            ):
                if command.deadline is None:
                    command.deadline = self._clock() + _RECOVERY_DEADLINE_SECONDS
                command.needs_lookup = isinstance(err, Troy2NodeAddressError)
                command.retry_delay = (
                    _VERIFIED_OBSERVATION_SECONDS if command.verify_target
                    else _RECOVERY_OBSERVATION_SECONDS
                )
                command.observe_since = None
                command.observations = 0
                command.retry_queued = False
                state.recovery = command
                state.command_status = "recovering"
                if command.verify_target:
                    self._start_movement(
                        state, target_position=command.target_position, direction=None
                    )
                state.next_poll_due = self._clock() + _RECOVERY_POLL_SECONDS
                self._publish_command_state()
                self._wake.set()
                return
            if command.verify_target:
                self._finish_recovery(state, command, "failed", err)
            else:
                state.command_status = "failed"
                self._publish_command_state()
                if not command.future.done():
                    command.future.set_exception(err)
        except Exception as err:
            if not command.future.done():
                command.future.set_exception(err)
            raise
        else:
            self._record_success(state, verifies_state=False)
            if not self._command_is_current(state, command):
                if not command.future.done():
                    command.future.set_exception(
                        Troy2CommandSupersededError("Newer shade command superseded verification")
                    )
                return
            state.command_acknowledged = True
            state.command_status = "acknowledged"
            state.command_recovered = command.attempts > 1 and not command.verify_target
            if command.track_movement:
                self._start_movement(
                    state,
                    target_position=command.target_position,
                    direction=command.direction,
                )
            if command.verify_target:
                # Unlike a normal HA cover action, keep the caller pending until
                # a fresh observed target or a bounded, explicit failure.
                state.recovery = command
                command.retry_delay = _VERIFIED_OBSERVATION_SECONDS
                command.observe_since = None
                command.observations = 0
                self._publish_command_state()
                return
            self._publish_command_state()
            if not command.future.done():
                command.future.set_result(None)

    def _prepare_verified_dispatch(
        self, state: _ShadeRuntimeState, command: _CommandRequest
    ) -> bool:
        """Preflight and revalidate queued attempts on the single worker."""
        now = self._clock()
        if command.deadline is not None and now >= command.deadline:
            self._exhaust_recovery(state, command)
            return False
        if not command.preflight_done:
            command.baseline = state.position
            state.command_baseline = state.position
            state.command_target = command.target_position
            state.command_attempts = 0
            state.command_acknowledged = False
            state.command_recovered = False
            state.command_failure_category = None
            state.command_status = "verifying"
            state.recovery = command
            state.next_poll_due = now
            self._publish_command_state()
            return False
        if state.recovery is not command or not command.retry_queued:
            return False
        if (
            state.position != command.baseline
            or state.position_observed_at is None
            or now - state.position_observed_at > 10
            or state.verification_required
        ):
            command.retry_queued = False
            command.observe_since = None
            command.observations = 0
            state.next_poll_due = now
            return False
        if command.attempts >= _VERIFIED_MAX_ATTEMPTS:
            self._exhaust_recovery(state, command)
            return False
        assert command.target_position is not None
        assert state.position is not None
        if state.position == command.target_position:
            self._finish_recovery(state, command, "target_observed")
            return False
        command.direction = (
            "opening" if command.target_position > state.position else "closing"
        )
        command.last_observed_position = state.position
        command.last_observation_at = None
        command.contrary_since = None
        command.contrary_observations = 0
        command.observe_since = None
        command.observations = 0
        command.retry_queued = False
        state.recovery = None
        return True

    def _record_verified_failure(
        self, state: _ShadeRuntimeState, command: _CommandRequest
    ) -> None:
        if not command.failure_recorded:
            state.command_failures += 1
            state.command_failure_category = (
                "target_unverified" if command.attempts else "position_unverified"
            )
            command.failure_recorded = True

    def _observe_verified_target(
        self, state: _ShadeRuntimeState, command: _CommandRequest, position: int | None
    ) -> None:
        """Close the loop using accepted, fresh observations, not ACKs."""
        now = self._clock()
        target = command.target_position
        assert target is not None
        if position is None:
            command.observe_since = None
            command.observations = 0
            command.retry_queued = False
            command.last_observation_at = None
            command.contrary_since = None
            command.contrary_observations = 0
            if command.deadline is not None and now >= command.deadline:
                self._exhaust_recovery(state, command)
            return
        if command.deadline is not None and now >= command.deadline:
            if position == target and command.attempts:
                self._finish_recovery(state, command, "target_observed")
            else:
                self._exhaust_recovery(state, command)
            return
        if not command.attempts:
            if command.baseline is not None and position != command.baseline:
                self._finish_recovery(
                    state, command, "interrupted",
                    Troy2CommandSupersededError("Position changed during target preflight"),
                )
                return
            if position == target:
                self._finish_recovery(state, command, "target_observed")
                return
            command.baseline = position
            state.command_baseline = position
            command.preflight_done = True
            if not command.retry_queued:
                command.retry_queued = True
                self._commands.append(command)
                self._wake.set()
            return

        previous = command.last_observed_position
        if position == target:
            self._finish_recovery(state, command, "target_observed")
            return
        if previous is not None and position != previous:
            # A reversal relative to the *last* report (not the initial baseline)
            # or overshooting the target is incompatible with this session.
            toward = (
                previous < position < target or target < position < previous
            )
            if not toward:
                # Field telemetry: 85 -> 81 -> 100 during one opening.
                # A contrary sample immediately disqualifies retransmission,
                # but is not by itself proof of homeowner intervention.
                command.motion_seen = True
                command.retry_queued = False
                command.observe_since = None
                command.observations = 0
                if (
                    command.contrary_since is None
                    or command.last_observation_at is None
                    or now - command.last_observation_at > _VERIFIED_MAX_POLL_GAP_SECONDS
                ):
                    command.contrary_since = now
                    command.contrary_observations = 0
                command.contrary_observations += 1
                command.last_observation_at = now
                if (
                    command.contrary_observations >= _VERIFIED_REVERSAL_MIN_OBSERVATIONS
                    and now - command.contrary_since >= _VERIFIED_REVERSAL_CONFIRM_SECONDS
                ):
                    self._finish_recovery(
                        state, command, "interrupted",
                        Troy2CommandSupersededError("Confirmed incompatible shade position reports"),
                    )
                return
            command.contrary_since = None
            command.contrary_observations = 0
            command.motion_seen = True
            command.retry_queued = False
            command.observe_since = now
            command.observations = 1
            command.last_observed_position = position
            command.last_observation_at = now
            state.movement_direction = command.direction
            state.command_status = "movement_observed"
            self._publish_command_state()
            return

        # A return to the last compatible position clears a transient
        # contradictory report, but never restores replay eligibility.
        if command.contrary_since is not None:
            command.contrary_since = None
            command.contrary_observations = 0
            command.observe_since = None
            command.observations = 0

        # No motion is not proof of failure. Require continuous recent samples
        # for the full quiet period. A missed/invalid sample restarts the window.
        if (
            command.last_observation_at is None
            or now - command.last_observation_at > _VERIFIED_MAX_POLL_GAP_SECONDS
        ):
            command.observe_since = None
            command.observations = 0
            command.retry_queued = False
        command.last_observation_at = now
        command.last_observed_position = position
        if command.observe_since is None:
            command.observe_since = now
            command.observations = 1
            return
        command.observations += 1
        if command.needs_lookup or command.retry_queued:
            return
        delay = command.retry_delay
        needed = (
            2 if delay == _RECOVERY_ADDRESS_OBSERVATION_SECONDS
            else _VERIFIED_MIN_OBSERVATIONS
        )
        if now - command.observe_since < delay or command.observations < needed:
            return
        if command.motion_seen or command.attempts >= _VERIFIED_MAX_ATTEMPTS:
            # After progress, a stable short-of-target position may be a native
            # manual STOP or physical obstruction. Do not silently restart it.
            self._exhaust_recovery(state, command)
            return
        self._record_verified_failure(state, command)
        state.command_status = "recovering"
        state.movement_direction = None
        command.retry_queued = True
        self._commands.append(command)
        self._publish_command_state()
        self._wake.set()

    async def _async_recovery_lookup(
        self, state: _ShadeRuntimeState, command: _CommandRequest
    ) -> None:
        """Use a scheduler slot for one lookup, never sleep inside the controller lock."""
        if not self._command_is_current(state, command):
            return
        if (
            command.lookup_attempts >= _MAX_LOOKUP_ATTEMPTS
            or (command.deadline is not None and self._clock() >= command.deadline)
        ):
            self._exhaust_recovery(state, command)
            return
        command.lookup_attempts += 1
        try:
            changed = await state.api.async_resolve_wireless_node()
        except Troy2Error as err:
            if not self._command_is_current(state, command):
                return
            if err.shutdown:
                self._finish_recovery(state, command, "shutdown", err)
                return
            self._record_failure(state, err)
            state.command_failure_category = err.category
            if command.lookup_attempts >= _MAX_LOOKUP_ATTEMPTS:
                self._exhaust_recovery(state, command)
        else:
            if not self._command_is_current(state, command):
                return
            command.needs_lookup = False
            # Only a changed NWK address is positive stale-address evidence.
            if changed:
                command.retry_delay = _RECOVERY_ADDRESS_OBSERVATION_SECONDS
        finally:
            state.next_poll_due = self._clock() + _RECOVERY_POLL_SECONDS

    def _observe_recovery(
        self, state: _ShadeRuntimeState, position: int | None
    ) -> None:
        """Only fresh accepted position observations may qualify a replay."""
        command = state.recovery
        if command is None or not self._command_is_current(state, command):
            return
        if command.verify_target:
            self._observe_verified_target(state, command, position)
            return
        now = self._clock()
        target = command.target_position
        if position is not None and target is not None:
            if position == target:
                self._finish_recovery(state, command, "target_observed")
                return
            if command.baseline is not None and position != command.baseline:
                if abs(position - target) < abs(command.baseline - target):
                    # This is observed motion toward the target, not proof
                    # that the ambiguous HTTP response delivered the command.
                    self._start_movement(
                        state, target_position=target, direction=command.direction
                    )
                    self._finish_recovery(state, command, "movement_observed")
                else:
                    self._finish_recovery(
                        state,
                        command,
                        "interrupted",
                        Troy2CommandSupersededError(
                            "Incompatible observed shade movement cancelled recovery"
                        ),
                    )
                return
        if command.deadline is not None and now >= command.deadline:
            self._exhaust_recovery(state, command)
            return
        if position is None:
            command.observe_since = None
            command.observations = 0
            command.retry_queued = False
            return
        if command.needs_lookup or command.retry_queued:
            return
        if command.attempts >= _MAX_COMMAND_ATTEMPTS:
            return
        # A directional retry without a known pre-dispatch position is unsafe.
        # A positively changed address permits establishing a fresh baseline.
        if target is not None and command.baseline is None:
            if command.retry_delay != _RECOVERY_ADDRESS_OBSERVATION_SECONDS:
                return
            command.baseline = position
        if command.observe_since is None:
            command.observe_since = now
            command.observations = 1
            return
        command.observations += 1
        if target is None and command.retry_delay != _RECOVERY_ADDRESS_OBSERVATION_SECONDS:
            return
        delay = command.retry_delay
        needed = 3 if delay == _RECOVERY_OBSERVATION_SECONDS else 2
        if now - command.observe_since >= delay and command.observations >= needed:
            command.retry_queued = True
            self._commands.append(command)
            self._wake.set()

    async def _async_poll_state(self, state: _ShadeRuntimeState) -> None:
        now = self._clock()
        state.poll_lateness = max(0.0, now - state.next_poll_due)
        state.max_poll_lateness = max(state.max_poll_lateness, state.poll_lateness)
        self._max_poll_lateness = max(self._max_poll_lateness, state.poll_lateness)
        state.last_attempt = now
        if state.recovery is not None and state.recovery.needs_lookup:
            await self._async_recovery_lookup(state, state.recovery)
            return
        if self._unsampled_preflight(state):
            assert state.recovery is not None
            state.recovery.preflight_sample_attempted = True
        try:
            position = await state.api.async_get_position()
        except Troy2Error as err:
            state.unexpected_closed_since = None
            if err.shutdown:
                return
            self._record_failure(state, err)
            verified = state.recovery is not None and state.recovery.verify_target
            self._observe_recovery(state, None)
            if not verified:
                self._update_movement_after_failure(state)
        else:
            now = self._clock()
            if (
                not state.api.shade.wired
                and position == 0
                and state.position not in (None, 0)
                and state.target_position != 0
            ):
                if state.unexpected_closed_since is None:
                    state.unexpected_closed_since = now
                    _LOGGER.debug(
                        "TRO.Y unexpected wireless closed position awaiting confirmation"
                    )
                elapsed = now - state.unexpected_closed_since
                if elapsed < 45:
                    # Communication succeeded, but this position has not been
                    # verified. Keep the last published position and any
                    # per-shade recovery/availability requirement intact.
                    self._record_success(state, verifies_state=False)
                    verified = state.recovery is not None and state.recovery.verify_target
                    self._observe_recovery(state, None)
                    if not verified:
                        self._update_movement_after_failure(state)
                    return
                _LOGGER.debug(
                    "TRO.Y unexpected wireless closed position confirmed after %.1fs",
                    elapsed,
                )
            elif state.unexpected_closed_since is not None:
                _LOGGER.debug(
                    "TRO.Y unexpected wireless closed position discarded after %.1fs",
                    now - state.unexpected_closed_since,
                )
            state.unexpected_closed_since = None
            state.position = position
            state.position_observed_at = now
            self._record_success(state)
            verified = state.recovery is not None and state.recovery.verify_target
            self._observe_recovery(state, position)
            if not verified:
                self._update_movement_after_position(state, position)
        finally:
            interval = (
                _RECOVERY_POLL_SECONDS
                if state.recovery is not None
                else MOVEMENT_POLL_INTERVAL_SECONDS
                if state.rapid_polling
                else DEFAULT_SCAN_INTERVAL_SECONDS
            )
            interval = max(interval, self._failure_poll_backoff(state))
            state.next_poll_due = self._clock() + interval
            if (
                (command := state.recovery) is not None
                and command.verify_target
                and command.deadline is not None
            ):
                state.next_poll_due = min(state.next_poll_due, command.deadline)

    def _record_success(
        self,
        state: _ShadeRuntimeState,
        *,
        verifies_state: bool = True,
    ) -> None:
        now = self._clock()
        recovered = state.failure_started is not None
        state.last_success = now
        state.failure_started = None
        state.failure_category = None
        state.failure_reason = None
        state.consecutive_failures = 0
        if verifies_state:
            # A successful command or unconfirmed endpoint observation does
            # not prove this shade's position has recovered after an outage.
            state.confirmed_unavailable = False
            state.verification_required = False
        self._last_controller_success = now
        controller_recovered = self._controller_confirmed_unavailable
        self._controller_failure_started = None
        self._controller_failure_shades.clear()
        self._controller_failure_count = 0
        self._controller_failure_category = None
        self._controller_confirmed_unavailable = False
        if recovered:
            _LOGGER.debug("TRO.Y shade communication recovered")
        if controller_recovered:
            _LOGGER.info("TRO.Y controller communication recovered")
            for other_state in self._states.values():
                if other_state.verification_required:
                    other_state.next_poll_due = min(other_state.next_poll_due, now)
            self._wake.set()
        self.async_set_updated_data(self._positions())

    def _record_failure(self, state: _ShadeRuntimeState, err: Troy2Error) -> None:
        now = self._clock()
        if state.failure_started is None:
            state.failure_started = now
            state.consecutive_failures = 0
        state.failure_category = err.category
        state.failure_reason = str(err)
        state.consecutive_failures += 1
        failure_age = max(0.0, now - state.failure_started)
        newly_unavailable = (
            not state.confirmed_unavailable
            and state.consecutive_failures >= 2
            and failure_age >= COMMUNICATION_FAILURE_GRACE_SECONDS
        )
        if newly_unavailable:
            state.confirmed_unavailable = True
        else:
            _LOGGER.debug(
                "Preserving TRO.Y shade state after %s failure; failure episode age %.1fs: %s",
                err.category,
                failure_age,
                err,
            )

        if err.controller_relevant:
            if self._controller_failure_started is None:
                self._controller_failure_started = now
            self._controller_failure_shades.add(state.api.shade.native_id)
            self._controller_failure_count += 1
            self._controller_failure_category = err.category
            required_shades = 1 if self.shade_count == 1 else 2
            controller_age = max(0.0, now - self._controller_failure_started)
            if (
                not self._controller_confirmed_unavailable
                and len(self._controller_failure_shades) >= required_shades
                and self._controller_failure_count >= 2
                and controller_age >= COMMUNICATION_FAILURE_GRACE_SECONDS
            ):
                self._controller_confirmed_unavailable = True
                for other_state in self._states.values():
                    other_state.verification_required = True
                self.async_set_update_error(
                    UpdateFailed(
                        "TRO.Y controller unavailable after sustained "
                        f"{err.category} failures"
                    )
                )
                return
        if newly_unavailable:
            _LOGGER.error(
                "TRO.Y shade unavailable after %.1fs of continuous %s failures: %s",
                failure_age,
                err.category,
                err,
            )
        self.async_set_updated_data(self._positions())

    def _start_movement(
        self,
        state: _ShadeRuntimeState,
        *,
        target_position: int | None,
        direction: str | None,
    ) -> None:
        now = self._clock()
        state.unexpected_closed_since = None
        state.target_position = target_position
        state.movement_direction = direction
        state.rapid_polling = True
        state.movement_started = now
        state.movement_last_position = state.position
        state.movement_stable_polls = 0
        state.next_poll_due = now + MOVEMENT_POLL_INTERVAL_SECONDS
        self.async_set_updated_data(self._positions())
        self._wake.set()

    def _update_movement_after_position(
        self,
        state: _ShadeRuntimeState,
        position: int,
    ) -> None:
        if not state.rapid_polling:
            return
        if position == state.movement_last_position:
            state.movement_stable_polls += 1
        else:
            state.movement_stable_polls = 0
            state.movement_last_position = position
        elapsed = self._movement_age(state)
        reached_target = state.target_position is not None and position == state.target_position
        stable = (
            elapsed >= MOVEMENT_MINIMUM_POLL_SECONDS
            and state.movement_stable_polls >= MOVEMENT_STABLE_POLLS
        )
        if not state.api.shade.wired and state.command_status in (
            "acknowledged", "movement_observed"
        ):
            target = state.target_position
            if target is not None:
                if reached_target:
                    state.command_status = "target_observed"
                elif elapsed >= MOVEMENT_POLL_TIMEOUT_SECONDS:
                    self._record_unverified_target(state)
                else:
                    baseline = state.command_baseline
                    if baseline is not None and position != baseline:
                        if abs(position - target) < abs(baseline - target):
                            if state.command_status != "movement_observed":
                                state.command_status = "movement_observed"
                                self._publish_command_state()
                        else:
                            state.command_status = "interrupted"
                            self._stop_movement(state)
                            self._publish_command_state()
                    # Sparse position reporting is not proof of a stopped motor.
                    return
            elif stable:
                state.command_status = "stop_position_stable"
            elif elapsed >= MOVEMENT_POLL_TIMEOUT_SECONDS:
                self._record_unverified_target(state)
        if reached_target or stable or elapsed >= MOVEMENT_POLL_TIMEOUT_SECONDS:
            self._stop_movement(state)
            self._publish_command_state()

    def _record_unverified_target(self, state: _ShadeRuntimeState) -> None:
        state.command_status = (
            "stop_unverified" if state.target_position is None else "target_unverified"
        )
        state.command_failure_category = state.command_status
        state.command_failures += 1
        _LOGGER.warning("TRO.Y wireless command outcome %s", state.command_status)

    def _update_movement_after_failure(self, state: _ShadeRuntimeState) -> None:
        if state.rapid_polling and self._movement_age(state) >= MOVEMENT_POLL_TIMEOUT_SECONDS:
            if not state.api.shade.wired and state.command_status in (
                "acknowledged", "movement_observed"
            ):
                self._record_unverified_target(state)
            self._stop_movement(state)
            self._publish_command_state()

    def _stop_movement(self, state: _ShadeRuntimeState) -> None:
        state.target_position = None
        state.movement_direction = None
        state.rapid_polling = False
        state.movement_started = None
        state.movement_last_position = None
        state.movement_stable_polls = 0

    def _movement_age(self, state: _ShadeRuntimeState) -> float:
        if state.movement_started is None:
            return 0.0
        return max(0.0, self._clock() - state.movement_started)

    @staticmethod
    def _failure_poll_backoff(state: _ShadeRuntimeState) -> float:
        """Back off a repeatedly failing shade without changing HTTP timeout."""
        if state.consecutive_failures < 3:
            return 0.0
        exponent = state.consecutive_failures - 2
        return min(
            DEFAULT_SCAN_INTERVAL_SECONDS * (2**exponent),
            MAX_FAILURE_POLL_BACKOFF_SECONDS,
        )

    def _positions(self) -> dict[str, int]:
        return {
            shade_id: state.position
            for shade_id, state in self._states.items()
            if state.position is not None
        }

    def _age(self, timestamp: float | None) -> float | None:
        if timestamp is None:
            return None
        return max(0.0, self._clock() - timestamp)

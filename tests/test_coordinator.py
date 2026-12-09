"""Tests for the controller-level TRO.Y runtime."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.troy2.api import (
    Troy2CommandRecoveryError,
    Troy2CommandSupersededError,
    Troy2ControllerContext,
    Troy2EmptyCommandError,
    Troy2Error,
    Troy2NodeAddressError,
    Troy2NodeDiscoveryError,
    Troy2ShutdownError,
    Troy2TimeoutError,
    Troy2TransientPositionError,
)
from custom_components.troy2.coordinator import Troy2ControllerRuntime


@dataclass
class _Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


def _api(index: int) -> SimpleNamespace:
    native_id = f"{index:06X}"
    return SimpleNamespace(
        host="troy.local",
        node_id=native_id,
        shade=SimpleNamespace(
            native_id=native_id,
            node_id=native_id,
            label=f"Shade {index}",
            wired=True,
        ),
        async_get_position=AsyncMock(return_value=50),
        async_open=AsyncMock(),
        async_close=AsyncMock(),
        async_stop=AsyncMock(),
        async_set_position=AsyncMock(),
        async_set_wired_speeds=AsyncMock(),
    )


def _runtime(hass, count: int, clock: _Clock | None = None):
    clock = clock or _Clock()
    apis = [_api(index) for index in range(count)]
    runtime = Troy2ControllerRuntime(
        hass,
        apis,
        Troy2ControllerContext(),
        clock=clock,
    )
    return runtime, apis, clock


def _state(runtime: Troy2ControllerRuntime, index: int):
    return runtime._states[f"{index:06X}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("false_duration", [20, 21, 41])
async def test_wireless_false_closure_does_not_publish(
    hass, false_duration: int,
) -> None:
    """Observed false endpoints must not change the public position."""
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 25

    clock.now = 100
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    assert state.unexpected_closed_since == 100
    assert runtime.shade_snapshot("000000").position == 25
    assert runtime.shade_snapshot("000000").available

    clock.now += false_duration
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    assert state.unexpected_closed_since is None
    assert runtime.shade_snapshot("000000").position == 25


@pytest.mark.asyncio
async def test_wireless_repeated_false_closed_values_require_full_confirmation(
    hass,
) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    apis[0].async_get_position.return_value = 0

    for now in (100, 120, 141, 144):
        clock.now = now
        await runtime._async_poll_state(state)
        assert runtime.shade_snapshot("000000").position == 25

    clock.now = 145
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0
    assert state.unexpected_closed_since is None
    assert runtime.shade_snapshot("000000").available


@pytest.mark.asyncio
async def test_wireless_isolated_false_closed_observation_restarts_confirmation(
    hass,
) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)

    for now, value in [(10, 0), (30, 25), (40, 0), (65, 0)]:
        clock.now = now
        apis[0].async_get_position.return_value = value
        await runtime._async_poll_state(state)
        assert runtime.shade_snapshot("000000").position == 25

    clock.now = 86
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0


@pytest.mark.asyncio
async def test_wireless_external_manual_closure_is_eventually_published(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    apis[0].async_get_position.return_value = 75
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 75

    clock.now = 10
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    clock.now = 56
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0


@pytest.mark.asyncio
async def test_wireless_initial_closed_position_does_not_wait(hass) -> None:
    runtime, apis, _ = _runtime(hass, 1)
    apis[0].shade.wired = False
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(_state(runtime, 0))
    assert runtime.shade_snapshot("000000").position == 0
    assert runtime.shade_snapshot("000000").available


@pytest.mark.asyncio
async def test_explicit_close_bypasses_wireless_endpoint_confirmation(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    state.position = 25
    await runtime.async_start()
    await runtime.async_close("000000")
    assert runtime.shade_snapshot("000000").target_position == 0
    clock.now += 2
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0
    assert not runtime.shade_snapshot("000000").rapid_polling
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_intermediate_wireless_command_keeps_endpoint_filter(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    state.position = 100
    await runtime.async_start()
    await runtime.async_set_position("000000", 25)
    assert runtime.shade_snapshot("000000").target_position == 25
    # The background initial acquisition can have updated the initial
    # fixture position; preserve whatever was last actually verified.
    verified_before_glitch = runtime.shade_snapshot("000000").position
    clock.now += 2
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == verified_before_glitch
    assert state.unexpected_closed_since is not None
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 25
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_wireless_failed_poll_restarts_endpoint_confirmation(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    state.position = 25
    apis[0].async_get_position.return_value = 0
    clock.now = 10
    await runtime._async_poll_state(state)
    clock.now = 40
    apis[0].async_get_position.side_effect = Troy2TimeoutError("timeout")
    await runtime._async_poll_state(state)
    assert state.unexpected_closed_since is None
    assert runtime.shade_snapshot("000000").position == 25

    apis[0].async_get_position.side_effect = None
    clock.now = 41
    await runtime._async_poll_state(state)
    assert state.unexpected_closed_since == 41
    clock.now = 70
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 25


@pytest.mark.asyncio
async def test_wireless_recovery_requires_verified_position(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    state.position = 25
    state.last_success = 0
    state.confirmed_unavailable = True
    state.verification_required = True
    apis[0].async_get_position.return_value = 0

    clock.now = 100
    await runtime._async_poll_state(state)
    assert not runtime.shade_snapshot("000000").available
    assert runtime.shade_snapshot("000000").position == 25
    assert state.verification_required
    assert state.confirmed_unavailable

    clock.now = 110
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").available
    assert not state.verification_required
    assert not state.confirmed_unavailable


@pytest.mark.asyncio
async def test_wireless_movement_clears_pending_endpoint_confirmation(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    apis[0].shade.wired = False
    state = _state(runtime, 0)
    state.position = 25
    clock.now = 10
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    assert state.unexpected_closed_since == 10

    clock.now = 11
    runtime._start_movement(state, target_position=0, direction="closing")
    assert state.unexpected_closed_since is None
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0


@pytest.mark.asyncio
async def test_wired_endpoint_remains_immediate(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    state = _state(runtime, 0)
    state.position = 25
    clock.now = 10
    apis[0].async_get_position.return_value = 0
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").position == 0
    assert state.unexpected_closed_since is None


@pytest.mark.asyncio
async def test_alexis_old_success_first_new_failure_never_unavailable(
    hass,
    caplog,
) -> None:
    """An old successful poll must not pre-age a new failure episode."""
    runtime, apis, clock = _runtime(hass, 1)
    state = _state(runtime, 0)
    await runtime._async_poll_state(state)

    clock.now = 300
    apis[0].async_get_position.side_effect = Troy2TimeoutError(
        "TRO.Y request timed out after 10 seconds"
    )
    with caplog.at_level(logging.DEBUG):
        await runtime._async_poll_state(state)

    failed = runtime.shade_snapshot("000000")
    assert failed.last_success_age == 300
    assert failed.failure_episode_age == 0
    assert failed.consecutive_failures == 1
    assert failed.position == 50
    assert failed.available
    assert runtime.last_update_success
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    clock.now = 301
    apis[0].async_get_position.side_effect = None
    apis[0].async_get_position.return_value = 75
    await runtime._async_poll_state(state)

    recovered = runtime.shade_snapshot("000000")
    assert recovered.position == 75
    assert recovered.failure_episode_age is None
    assert recovered.consecutive_failures == 0
    assert recovered.available


@pytest.mark.asyncio
async def test_sustained_failure_becomes_unavailable_then_recovers(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    state = _state(runtime, 0)
    await runtime._async_poll_state(state)
    apis[0].async_get_position.side_effect = Troy2TimeoutError("timeout")

    clock.now = 100
    await runtime._async_poll_state(state)
    assert runtime.shade_snapshot("000000").available

    clock.now = 160
    await runtime._async_poll_state(state)
    assert not runtime.shade_snapshot("000000").available
    assert runtime.controller_confirmed_unavailable
    assert not runtime.last_update_success

    clock.now = 161
    apis[0].async_get_position.side_effect = None
    apis[0].async_get_position.return_value = 25
    await runtime._async_poll_state(state)
    snapshot = runtime.shade_snapshot("000000")
    assert snapshot.available
    assert snapshot.position == 25
    assert snapshot.failure_category is None
    assert runtime.last_update_success


@pytest.mark.asyncio
async def test_one_dead_shade_does_not_poison_healthy_twelve(hass) -> None:
    runtime, apis, clock = _runtime(hass, 13)
    for state in runtime._states.values():
        await runtime._async_poll_state(state)

    dead = _state(runtime, 0)
    apis[0].async_get_position.side_effect = Troy2TimeoutError("timeout")
    clock.now = 100
    await runtime._async_poll_state(dead)

    clock.now = 101
    await runtime._async_poll_state(_state(runtime, 1))

    clock.now = 161
    await runtime._async_poll_state(dead)

    assert not runtime.shade_snapshot("000000").available
    assert all(
        runtime.shade_snapshot(f"{index:06X}").available
        for index in range(1, 13)
    )
    assert not runtime.controller_confirmed_unavailable
    assert runtime.last_update_success


@pytest.mark.asyncio
async def test_multi_shade_controller_outage_and_clean_recovery(hass) -> None:
    runtime, apis, clock = _runtime(hass, 13)
    for state in runtime._states.values():
        await runtime._async_poll_state(state)
    for api in apis:
        api.async_get_position.side_effect = Troy2TimeoutError("timeout")

    clock.now = 100
    await runtime._async_poll_state(_state(runtime, 0))
    clock.now = 160
    await runtime._async_poll_state(_state(runtime, 1))

    assert runtime.controller_confirmed_unavailable
    assert all(
        not runtime.shade_snapshot(f"{index:06X}").available
        for index in range(13)
    )

    clock.now = 160.5
    runtime._record_success(_state(runtime, 2), verifies_state=False)
    assert not runtime.controller_confirmed_unavailable
    assert all(
        not runtime.shade_snapshot(f"{index:06X}").available
        for index in range(13)
    )

    clock.now = 161
    apis[2].async_get_position.side_effect = None
    await runtime._async_poll_state(_state(runtime, 2))
    assert not runtime.controller_confirmed_unavailable
    assert runtime.shade_snapshot("000002").available
    assert all(
        not runtime.shade_snapshot(f"{index:06X}").available
        for index in range(13)
        if index != 2
    )
    assert all(
        runtime.shade_snapshot(f"{index:06X}").verification_required
        for index in range(13)
        if index != 2
    )

    for index in (3, 4, 5):
        clock.now += 1
        apis[index].async_get_position.side_effect = None
        await runtime._async_poll_state(_state(runtime, index))
        assert runtime.shade_snapshot(f"{index:06X}").available
        assert not runtime.shade_snapshot(f"{index:06X}").verification_required

    assert not runtime.shade_snapshot("000000").available
    assert not runtime.shade_snapshot("000001").available


@pytest.mark.asyncio
@pytest.mark.parametrize("shade_count", [1, 2, 5, 10, 13])
async def test_all_idle_shades_receive_one_fair_round(hass, shade_count: int) -> None:
    runtime, apis, clock = _runtime(hass, shade_count)

    order = []
    for _ in range(shade_count):
        selected = runtime._select_due_state(clock.now)
        assert selected is not None
        order.append(selected.api.shade.native_id)
        await runtime._async_poll_state(selected)

    assert order == [f"{index:06X}" for index in range(shade_count)]
    assert all(api.async_get_position.await_count == 1 for api in apis)
    assert runtime._select_due_state(clock.now) is None


@pytest.mark.asyncio
async def test_movement_priority_alternates_with_overdue_idle_poll(hass) -> None:
    runtime, _, clock = _runtime(hass, 2)
    clock.now = 100
    moving = _state(runtime, 0)
    idle = _state(runtime, 1)
    moving.rapid_polling = True
    moving.next_poll_due = 99
    idle.next_poll_due = 80

    assert runtime._select_due_state(clock.now) is moving
    runtime._consecutive_movement_polls = 1
    assert runtime._select_due_state(clock.now) is idle


@pytest.mark.asyncio
async def test_several_moving_shades_all_receive_service(hass) -> None:
    runtime, apis, clock = _runtime(hass, 5)
    clock.now = 10
    for state in runtime._states.values():
        runtime._start_movement(state, target_position=100, direction="opening")
    clock.now = 11

    served = []
    for _ in range(5):
        state = runtime._select_due_state(clock.now)
        assert state is not None
        served.append(state.api.shade.native_id)
        await runtime._async_poll_state(state)

    assert served == [f"{index:06X}" for index in range(5)]
    assert all(api.async_get_position.await_count == 1 for api in apis)


@pytest.mark.asyncio
async def test_permanently_dead_shade_does_not_starve_poll_round(hass) -> None:
    runtime, apis, clock = _runtime(hass, 5)
    apis[0].async_get_position.side_effect = Troy2TimeoutError("timeout")

    served = []
    for _ in range(5):
        state = runtime._select_due_state(clock.now)
        assert state is not None
        served.append(state.api.shade.native_id)
        await runtime._async_poll_state(state)

    assert served == [f"{index:06X}" for index in range(5)]
    assert all(api.async_get_position.await_count == 1 for api in apis)


def test_poll_work_is_coalesced_and_bounded(hass) -> None:
    runtime, _, clock = _runtime(hass, 13)
    clock.now = 10_000

    assert runtime.pending_work_count == 13
    assert len(runtime._commands) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("dead_count", [1, 2, 5])
async def test_real_timeout_capacity_backoff_and_healthy_lateness(
    hass,
    dead_count: int,
) -> None:
    """Each failed request consumes 10 seconds without monopolizing service."""
    runtime, apis, clock = _runtime(hass, 13)
    healthy_lateness: list[float] = []

    for index, state in enumerate(runtime._states.values()):
        state.position = 50
        state.last_success = 0
        state.next_poll_due = 20

        if index < dead_count:
            async def timeout() -> int:
                await asyncio.sleep(0)
                clock.now += 10
                raise Troy2TimeoutError("TRO.Y request timed out after 10 seconds")

            apis[index].async_get_position.side_effect = timeout
        else:
            async def success() -> int:
                await asyncio.sleep(0)
                return 50

            apis[index].async_get_position.side_effect = success

    clock.now = 20
    while clock.now < 900:
        selected = runtime._select_due_state(clock.now)
        if selected is None:
            clock.now = min(state.next_poll_due for state in runtime._states.values())
            continue
        await runtime._async_poll_state(selected)
        if selected.order >= dead_count:
            healthy_lateness.append(selected.poll_lateness)

    dead_attempts = [apis[index].async_get_position.await_count for index in range(dead_count)]
    healthy_attempts = [
        apis[index].async_get_position.await_count for index in range(dead_count, 13)
    ]
    assert max(healthy_lateness) == {1: 10, 2: 20, 5: 50}[dead_count]
    assert min(healthy_attempts) == {1: 41, 2: 40, 5: 35}[dead_count]
    assert dead_attempts == [7] * dead_count
    assert all(
        runtime.shade_snapshot(f"{index:06X}").failure_poll_backoff == 300
        for index in range(dead_count)
    )


@pytest.mark.asyncio
async def test_command_wait_is_limited_to_current_ten_second_request(hass) -> None:
    runtime, apis, clock = _runtime(hass, 13)
    entered = asyncio.Event()
    release = asyncio.Event()
    command_times: list[float] = []
    events: list[str] = []

    for state in runtime._states.values():
        state.position = 50
        state.last_success = 0
        state.next_poll_due = 100
    for index in range(5):
        _state(runtime, index).next_poll_due = 0

    async def timeout() -> int:
        entered.set()
        await release.wait()
        clock.now += 10
        events.append("active-timeout")
        raise Troy2TimeoutError("TRO.Y request timed out after 10 seconds")

    async def command() -> None:
        command_times.append(clock.now)
        events.append("command")

    def later_timeout(index: int):
        async def run() -> int:
            events.append(f"later-timeout-{index}")
            raise Troy2TimeoutError("timeout")

        return run

    apis[0].async_get_position.side_effect = timeout
    for index in range(1, 5):
        apis[index].async_get_position.side_effect = later_timeout(index)
    apis[12].async_open.side_effect = command
    await runtime.async_start()
    await entered.wait()
    submitted_at = clock.now
    command_task = asyncio.create_task(runtime.async_open("00000C"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(command_task, timeout=2)
    await runtime.async_shutdown()

    assert command_times == [submitted_at + 10]
    assert events[:2] == ["active-timeout", "command"]
    assert apis[0].async_get_position.await_count == 1


@pytest.mark.asyncio
async def test_async_start_does_not_wait_for_initial_position_timeout(hass) -> None:
    runtime, apis, _ = _runtime(hass, 13)
    entered = asyncio.Event()

    async def blocked_poll() -> int:
        entered.set()
        await asyncio.Event().wait()
        return 50

    for api in apis:
        api.async_get_position.side_effect = blocked_poll

    await asyncio.wait_for(runtime.async_start(), timeout=0.1)
    await entered.wait()

    assert runtime.scheduler_running
    assert sum(api.async_get_position.await_count for api in apis) == 1
    assert all(
        not runtime.shade_snapshot(f"{index:06X}").available
        for index in range(13)
    )
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_startup_uptime_is_not_reported_as_poll_lateness(hass) -> None:
    """Initial due work starts now, not at monotonic time zero."""
    clock = _Clock(now=521_191.0)
    runtime, apis, _ = _runtime(hass, 1, clock)

    await runtime.async_start()
    while apis[0].async_get_position.await_count == 0:
        await asyncio.sleep(0)
    await runtime.async_shutdown()

    assert runtime.maximum_poll_lateness == 0
    assert runtime.shade_snapshot("000000").poll_lateness == 0


@pytest.mark.asyncio
async def test_scheduler_is_a_background_task_not_startup_tracked() -> None:
    """The permanent scheduler must not delay Home Assistant bootstrap."""
    tasks: list[asyncio.Task[None]] = []

    class _Hass:
        def async_create_background_task(
            self,
            coro,
            name: str,
        ) -> asyncio.Task[None]:
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        def async_create_task(self, coro, name: str):
            coro.close()
            raise AssertionError(f"startup-tracked task created: {name}")

    runtime, _, _ = _runtime(_Hass(), 1)
    await runtime.async_start()

    assert len(tasks) == 1
    assert tasks[0].get_name() == "troy2_controller_scheduler"
    assert runtime.scheduler_running
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_simultaneous_commands_are_serialized(hass) -> None:
    runtime, apis, _ = _runtime(hass, 13)
    active = 0
    maximum_active = 0
    order: list[str] = []

    async def command(label: str) -> None:
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        order.append(label)
        await asyncio.sleep(0)
        active -= 1

    def command_for(index: int):
        async def run() -> None:
            await command(f"open-{index}")

        return run

    for index, api in enumerate(apis):
        api.async_open.side_effect = command_for(index)

    await runtime.async_start()
    await asyncio.wait_for(
        asyncio.gather(
            *(runtime.async_open(api.shade.native_id) for api in apis)
        ),
        timeout=2,
    )

    await runtime.async_shutdown()
    assert maximum_active == 1
    assert order == [f"open-{index}" for index in range(13)]


@pytest.mark.asyncio
async def test_command_runs_immediately_after_active_poll(hass) -> None:
    runtime, apis, clock = _runtime(hass, 2)
    await runtime.async_start()
    events: list[str] = []
    poll_entered = asyncio.Event()
    release_poll = asyncio.Event()

    async def slow_poll() -> int:
        events.append("poll-start")
        poll_entered.set()
        await release_poll.wait()
        events.append("poll-end")
        return 50

    async def close() -> None:
        events.append("command")

    apis[0].async_get_position.side_effect = slow_poll
    apis[1].async_close.side_effect = close
    clock.now = 20
    _state(runtime, 0).next_poll_due = 20
    _state(runtime, 1).next_poll_due = 40
    runtime._wake.set()
    await poll_entered.wait()
    command_task = asyncio.create_task(runtime.async_close("000001"))
    await asyncio.sleep(0)
    release_poll.set()
    await asyncio.wait_for(command_task, timeout=2)

    assert events == ["poll-start", "poll-end", "command"]
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_command_burst_cannot_starve_due_poll(hass) -> None:
    runtime, apis, clock = _runtime(hass, 2)
    events: list[str] = []
    await runtime.async_start()
    for api in apis:
        api.async_open.side_effect = lambda: events.append("command")
    apis[0].async_get_position.side_effect = lambda: events.append("poll") or 50
    clock.now = 20
    _state(runtime, 0).next_poll_due = 20
    _state(runtime, 1).next_poll_due = 40

    commands = [asyncio.create_task(runtime.async_open("000001")) for _ in range(6)]
    await asyncio.wait_for(asyncio.gather(*commands), timeout=2)

    assert events.index("poll") == 4
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_rapid_reversal_replaces_only_commanded_shade(hass) -> None:
    runtime, _, _ = _runtime(hass, 2)
    await runtime.async_start()
    await runtime.async_open("000000")
    await runtime.async_open("000001")
    await runtime.async_close("000000")

    first = runtime.shade_snapshot("000000")
    second = runtime.shade_snapshot("000001")
    assert first.target_position == 0
    assert first.movement_direction == "closing"
    assert second.target_position == 100
    assert second.movement_direction == "opening"
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_failed_command_does_not_create_movement_state(hass) -> None:
    runtime, apis, _ = _runtime(hass, 1)
    await runtime.async_start()
    apis[0].async_open.side_effect = Troy2Error("rejected")

    with pytest.raises(Troy2Error, match="rejected"):
        await runtime.async_open("000000")

    snapshot = runtime.shade_snapshot("000000")
    assert not snapshot.rapid_polling
    assert snapshot.movement_direction is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_stop_and_target_completion_end_movement_correctly(hass) -> None:
    runtime, apis, clock = _runtime(hass, 1)
    await runtime.async_start()
    await runtime.async_stop("000000")
    stopped = runtime.shade_snapshot("000000")
    assert stopped.rapid_polling
    assert stopped.movement_direction is None

    await runtime.async_set_position("000000", 75)
    apis[0].async_get_position.return_value = 75
    clock.now = 1
    await runtime._async_poll_state(_state(runtime, 0))
    completed = runtime.shade_snapshot("000000")
    assert not completed.rapid_polling
    assert completed.target_position is None
    await runtime.async_shutdown()


@pytest.mark.asyncio
async def test_stable_position_and_timeout_end_rapid_tracking(hass) -> None:
    runtime, apis, clock = _runtime(hass, 2)
    for state in runtime._states.values():
        await runtime._async_poll_state(state)
    first = _state(runtime, 0)
    second = _state(runtime, 1)
    runtime._start_movement(first, target_position=None, direction=None)
    runtime._start_movement(second, target_position=100, direction="opening")

    for now in (4, 5, 6):
        clock.now = now
        await runtime._async_poll_state(first)
    assert not runtime.shade_snapshot("000000").rapid_polling

    clock.now = 91
    apis[1].async_get_position.side_effect = Troy2TransientPositionError("file empty")
    await runtime._async_poll_state(second)
    assert not runtime.shade_snapshot("000001").rapid_polling


@pytest.mark.asyncio
async def test_transient_and_malformed_responses_have_distinct_categories(hass) -> None:
    runtime, apis, clock = _runtime(hass, 2)
    for state in runtime._states.values():
        await runtime._async_poll_state(state)

    clock.now = 20
    apis[0].async_get_position.side_effect = Troy2TransientPositionError("file empty")
    apis[1].async_get_position.side_effect = Troy2Error("malformed response")
    await runtime._async_poll_state(_state(runtime, 0))
    await runtime._async_poll_state(_state(runtime, 1))

    assert runtime.shade_snapshot("000000").failure_category == "transient_position"
    assert runtime.shade_snapshot("000001").failure_category == "protocol"
    assert runtime.shade_snapshot("000000").available
    assert runtime.shade_snapshot("000001").available


@pytest.mark.asyncio
async def test_shutdown_clears_movement_and_waiting_scheduler(hass) -> None:
    runtime, _, _ = _runtime(hass, 2)
    await runtime.async_start()
    await runtime.async_open("000000")
    await runtime.async_shutdown()

    assert not runtime.scheduler_running
    assert not runtime.shade_snapshot("000000").rapid_polling


@pytest.mark.asyncio
async def test_shutdown_during_command_settles_waiter_without_traceback(hass) -> None:
    runtime, apis, _ = _runtime(hass, 1)
    await runtime.async_start()
    entered = asyncio.Event()

    async def blocked_command() -> None:
        entered.set()
        await asyncio.Event().wait()

    apis[0].async_open.side_effect = blocked_command
    command = asyncio.create_task(runtime.async_open("000000"))
    await entered.wait()
    await runtime.async_shutdown()

    with pytest.raises(Troy2ShutdownError, match="stopped during command"):
        await command
    assert not runtime.scheduler_running


@pytest.mark.asyncio
async def test_shutdown_session_closure_is_silent(hass, caplog) -> None:
    runtime, apis, _ = _runtime(hass, 1)
    apis[0].async_get_position.side_effect = Troy2ShutdownError("session closed")

    with caplog.at_level(logging.DEBUG):
        await runtime._async_poll_state(_state(runtime, 0))

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_runtime_can_reload_after_shutdown(hass) -> None:
    first, _, _ = _runtime(hass, 1)
    await first.async_start()
    await first.async_shutdown()
    second, _, _ = _runtime(hass, 1)
    await second.async_start()

    assert second.scheduler_running
    assert second.shade_snapshot("000000").available
    await second.async_shutdown()


async def _wireless_recovery_fixture(hass, count=1):
    runtime, apis, clock = _runtime(hass, count)
    for api in apis:
        api.shade.wired = False
        api.async_resolve_wireless_node = AsyncMock(return_value=True)
        api.async_get_position.return_value = 25
    # Drive the production scheduler one step at a time with a fake clock.
    # Only the background loop is replaced; dispatch and poll logic are real.
    runtime._scheduler_task = asyncio.create_task(asyncio.Event().wait())
    for state in runtime._states.values():
        await runtime._async_poll_state(state)
    return runtime, apis, clock


async def _submit_and_dispatch(runtime, coro):
    task = asyncio.create_task(coro)
    await asyncio.sleep(0)
    await runtime._async_execute_command(runtime._commands.popleft())
    return task


async def _poll_at(runtime, clock, times, index=0):
    for now in times:
        clock.now = now
        await runtime._async_poll_state(_state(runtime, index))


async def test_empty_command_recovery_only_retries_failed_shade(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass, 3)
    try:
        apis[1].async_open.side_effect = [Troy2EmptyCommandError("file empty"), None]
        tasks = [
            await _submit_and_dispatch(runtime, runtime.async_open(api.shade.native_id))
            for api in apis
        ]
        await tasks[0]
        await tasks[2]
        await _poll_at(runtime, clock, [2, 32, 62], index=1)
        await runtime._async_execute_command(runtime._commands.popleft())
        await tasks[1]
        assert [api.async_open.await_count for api in apis] == [1, 2, 1]
        assert apis[1].async_resolve_wireless_node.await_count == 0
        assert runtime.shade_snapshot("000001").command_recovered
        assert runtime.shade_snapshot("000001").command_status == "acknowledged"
        apis[1].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [63], index=1)
        assert runtime.shade_snapshot("000001").command_status == "target_observed"
    finally:
        await runtime.async_shutdown()


async def test_ambiguous_command_observed_motion_never_replays(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = Troy2EmptyCommandError("file empty")
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        apis[0].async_get_position.return_value = 45
        await _poll_at(runtime, clock, [2])
        await task
        assert runtime.shade_snapshot("000000").command_status == "movement_observed"
        assert not runtime.shade_snapshot("000000").command_acknowledged
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_incomplete_rediscovery_recovers_changed_address(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = [Troy2NodeAddressError("rejected"), None]
        apis[0].async_resolve_wireless_node.side_effect = [
            Troy2NodeDiscoveryError("file empty"), True,
        ]
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        await _poll_at(runtime, clock, [2, 4, 6, 10])
        await runtime._async_execute_command(runtime._commands.popleft())
        await task
        assert apis[0].async_resolve_wireless_node.await_count == 2
        assert apis[0].async_open.await_count == 2
    finally:
        await runtime.async_shutdown()


async def test_recovery_exhaustion_stays_visible_after_successful_poll(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = Troy2EmptyCommandError("file empty")
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        await _poll_at(runtime, clock, [2, 32, 62])
        await runtime._async_execute_command(runtime._commands.popleft())
        await _poll_at(runtime, clock, [110, 111])
        with pytest.raises(Troy2CommandRecoveryError):
            await task
        snapshot = runtime.shade_snapshot("000000")
        assert snapshot.available
        assert snapshot.command_status == "recovery_exhausted"
        assert snapshot.command_failure_category == "file_empty_command"
        assert snapshot.command_failures == 2
        assert apis[0].async_open.await_count == 2
    finally:
        await runtime.async_shutdown()


@pytest.mark.parametrize("new_command", ["stop", "close", "position"])
async def test_newer_wireless_command_supersedes_queued_retry(hass, new_command):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = Troy2EmptyCommandError("file empty")
        old = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        await _poll_at(runtime, clock, [2, 32, 62])
        new = asyncio.create_task(
            runtime.async_set_position("000000", 40)
            if new_command == "position"
            else getattr(runtime, f"async_{new_command}")("000000")
        )
        await asyncio.sleep(0)
        while runtime._commands:
            await runtime._async_execute_command(runtime._commands.popleft())
        with pytest.raises(Troy2CommandSupersededError):
            await old
        await new
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_ack_without_motion_is_not_verified_target(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        await task
        await _poll_at(runtime, clock, [4, 5, 6, 53, 91])
        snapshot = runtime.shade_snapshot("000000")
        assert snapshot.command_acknowledged
        assert snapshot.command_status == "target_unverified"
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_shutdown_settles_pending_wireless_recovery(hass):
    runtime, apis, _ = await _wireless_recovery_fixture(hass)
    apis[0].async_open.side_effect = Troy2EmptyCommandError("file empty")
    task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
    await runtime.async_shutdown()
    with pytest.raises(Troy2ShutdownError):
        await task
    assert apis[0].async_open.await_count == 1
    assert _state(runtime, 0).recovery is None


async def test_cancelled_caller_cannot_replay_pending_command(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = Troy2EmptyCommandError("file empty")
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _poll_at(runtime, clock, [2, 32, 62, 111])
        assert not runtime._commands
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def _submit_verified(runtime, coro, index=0):
    task = await _submit_and_dispatch(runtime, coro)
    assert _state(runtime, index).command_status == "verifying"
    await runtime._async_poll_state(_state(runtime, index))
    if runtime._commands:
        await runtime._async_execute_command(runtime._commands.popleft())
    return task


async def test_ensure_target_waits_for_position_not_ack(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        assert not task.done()
        assert runtime.shade_snapshot("000000").command_status == "acknowledged"
        apis[0].async_get_position.return_value = 40
        await _poll_at(runtime, clock, [2])
        assert not task.done()
        assert runtime.shade_snapshot("000000").command_status == "movement_observed"
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [24])
        await task
        snapshot = runtime.shade_snapshot("000000")
        assert snapshot.command_status == "target_observed"
        assert snapshot.command_attempts == 1
        assert not snapshot.command_recovered
        assert not snapshot.rapid_polling
        apis[0].async_open.assert_awaited_once_with(recover_node=False)
    finally:
        await runtime.async_shutdown()


async def test_ensure_already_at_target_fresh_poll_without_command(hass):
    runtime, apis, _ = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 25))
        await task
        assert apis[0].async_get_position.await_count == 2
        assert not apis[0].async_set_position.called
        assert runtime.shade_snapshot("000000").command_status == "target_observed"
        assert runtime.shade_snapshot("000000").command_attempts == 0
    finally:
        await runtime.async_shutdown()


async def test_ensure_ack_without_motion_retries_only_unsuccessful_shade(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass, 3)
    try:
        tasks = [
            await _submit_verified(
                runtime, runtime.async_ensure_position(api.shade.native_id, 100), index
            )
            for index, api in enumerate(apis)
        ]
        for index in (0, 2):
            apis[index].async_get_position.return_value = 100
            await _poll_at(runtime, clock, [1], index=index)
            await tasks[index]
        await _poll_at(runtime, clock, [2, 22, 42, 62, 82, 92], index=1)
        assert len(runtime._commands) == 1
        await runtime._async_execute_command(runtime._commands.popleft())
        assert not tasks[1].done()
        assert [api.async_open.await_count for api in apis] == [1, 2, 1]
        apis[1].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [94], index=1)
        await tasks[1]
        snapshot = runtime.shade_snapshot("000001")
        assert snapshot.command_status == "target_observed"
        assert snapshot.command_recovered
        assert snapshot.command_failures == 1
    finally:
        await runtime.async_shutdown()


async def test_ensure_shared_three_attempt_limit_including_file_empty(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = [Troy2EmptyCommandError("file empty"), None, None]
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [2, 22, 42, 62, 82, 92])
        await runtime._async_execute_command(runtime._commands.popleft())
        await _poll_at(runtime, clock, [94, 114, 134, 154, 174, 184])
        await runtime._async_execute_command(runtime._commands.popleft())
        await _poll_at(runtime, clock, [186, 206, 226, 246, 266, 276])
        with pytest.raises(Troy2CommandRecoveryError):
            await task
        snapshot = runtime.shade_snapshot("000000")
        assert snapshot.command_status == "recovery_exhausted"
        assert snapshot.command_attempts == 3
        assert snapshot.command_failures == 3
        assert apis[0].async_open.await_count == 3
        assert not runtime._commands
    finally:
        await runtime.async_shutdown()


async def test_ensure_changed_address_recovers_under_same_budget(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_open.side_effect = [Troy2NodeAddressError("rejected"), None]
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [2, 4, 8])
        await runtime._async_execute_command(runtime._commands.popleft())
        assert apis[0].async_open.await_count == 2
        assert apis[0].async_resolve_wireless_node.await_count == 1
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [10])
        await task
        assert runtime.shade_snapshot("000000").command_recovered
    finally:
        await runtime.async_shutdown()


async def test_ensure_missing_samples_restart_observation_window(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [2, 22, 42])
        apis[0].async_get_position.side_effect = Troy2TransientPositionError("file empty")
        await _poll_at(runtime, clock, [62])
        apis[0].async_get_position.side_effect = None
        await _poll_at(runtime, clock, [82, 92, 112, 132, 152])
        assert not runtime._commands
        await _poll_at(runtime, clock, [172])
        assert len(runtime._commands) == 1
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [174])
        await runtime._async_execute_command(runtime._commands.popleft())
        await task
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_ensure_progress_gap_is_not_no_motion_retry(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        apis[0].async_get_position.return_value = 40
        await _poll_at(runtime, clock, [2, 22, 42, 62])
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [72])
        await task
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_ensure_stopped_short_does_not_override_possible_native_stop(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        apis[0].async_get_position.return_value = 40
        await _poll_at(runtime, clock, [2, 22, 42, 62, 82, 92])
        with pytest.raises(Troy2CommandRecoveryError):
            await task
        assert runtime.shade_snapshot("000000").position == 40
        assert runtime.shade_snapshot("000000").command_status == "recovery_exhausted"
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_ensure_reversal_after_progress_is_interrupted(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        apis[0].async_get_position.return_value = 60
        await _poll_at(runtime, clock, [2])
        apis[0].async_get_position.return_value = 50
        await _poll_at(runtime, clock, [4])
        assert not task.done()
        assert not runtime._commands
        await _poll_at(runtime, clock, [7, 10])
        with pytest.raises(Troy2CommandSupersededError):
            await task
        assert runtime.shade_snapshot("000000").command_status == "interrupted"
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


@pytest.mark.parametrize("new_command", ["stop", "open", "close", "position"])
async def test_ensure_new_command_supersedes_pending_retry(hass, new_command):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        old = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [2, 22, 42, 62, 82, 92])
        new = asyncio.create_task(
            runtime.async_set_position("000000", 40)
            if new_command == "position"
            else getattr(runtime, f"async_{new_command}")("000000")
        )
        await asyncio.sleep(0)
        while runtime._commands:
            await runtime._async_execute_command(runtime._commands.popleft())
        with pytest.raises(Troy2CommandSupersededError):
            await old
        await new
        assert apis[0].async_open.await_count == (2 if new_command == "open" else 1)
    finally:
        await runtime.async_shutdown()


async def test_ensure_cancellation_removes_pending_retry(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [2, 22, 42, 62, 82, 92])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await runtime._async_execute_command(runtime._commands.popleft())
        assert _state(runtime, 0).recovery is None
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_ensure_shutdown_settles_pending_target(hass):
    runtime, apis, _ = await _wireless_recovery_fixture(hass)
    task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
    await runtime.async_shutdown()
    with pytest.raises(Troy2ShutdownError):
        await task
    assert _state(runtime, 0).recovery is None
    assert apis[0].async_open.await_count == 1


async def test_ensure_deadline_expires_with_missing_position(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_get_position.side_effect = Troy2TimeoutError("timeout")
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        await _poll_at(runtime, clock, [300])
        with pytest.raises(Troy2CommandRecoveryError):
            await task
        assert not apis[0].async_open.called
        assert runtime.shade_snapshot("000000").command_failure_category == "position_unverified"
    finally:
        await runtime.async_shutdown()


async def test_ensure_wired_service_fails_without_changing_legacy_behavior(hass):
    runtime, apis, _ = _runtime(hass, 1)
    try:
        with pytest.raises(Troy2Error, match="wireless shades only"):
            await runtime.async_ensure_position("000000", 25)
        assert not apis[0].async_set_position.called
    finally:
        await runtime.async_shutdown()


async def test_ensure_position_uses_goto_and_verifies_target(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 75))
        apis[0].async_get_position.return_value = 75
        await _poll_at(runtime, clock, [25])
        await task
        apis[0].async_set_position.assert_awaited_once_with(75, recover_node=False)
        assert runtime.shade_snapshot("000000").position == 75
    finally:
        await runtime.async_shutdown()


async def test_ensure_fresh_preflight_change_cancels_instead_of_overriding(hass):
    runtime, apis, _ = await _wireless_recovery_fixture(hass)
    try:
        apis[0].async_get_position.return_value = 40
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        with pytest.raises(Troy2CommandSupersededError):
            await task
        assert not apis[0].async_open.called
    finally:
        await runtime.async_shutdown()


async def test_verified_target_receipt_invalidated_before_new_command_dispatch(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [24])
        await task
        assert runtime.shade_snapshot("000000").command_verified_target == 100
        newer = asyncio.create_task(runtime.async_stop("000000"))
        await asyncio.sleep(0)
        assert runtime.shade_snapshot("000000").command_verified_target is None
        assert not apis[0].async_stop.called
        await runtime._async_execute_command(runtime._commands.popleft())
        await newer
    finally:
        await runtime.async_shutdown()


async def test_ordinary_target_observation_cannot_issue_verified_receipt(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_and_dispatch(runtime, runtime.async_open("000000"))
        await task
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [24])
        assert runtime.shade_snapshot("000000").command_status == "target_observed"
        assert runtime.shade_snapshot("000000").command_verified_target is None
    finally:
        await runtime.async_shutdown()


async def test_field_single_backward_sample_then_target_does_not_fail_or_replay(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        for now, position in [(2, 31), (7, 46), (9, 54), (11, 62),
                              (13, 70), (15, 78), (17, 85), (19, 81)]:
            apis[0].async_get_position.return_value = position
            await _poll_at(runtime, clock, [now])
            assert not task.done()
            assert not runtime._commands
        apis[0].async_get_position.return_value = 100
        await _poll_at(runtime, clock, [21])
        await task
        assert runtime.shade_snapshot("000000").command_verified_target == 100
        assert apis[0].async_open.await_count == 1
    finally:
        await runtime.async_shutdown()


async def test_contrary_sample_never_reenables_retry_even_if_position_recovers(hass):
    runtime, apis, clock = await _wireless_recovery_fixture(hass)
    try:
        task = await _submit_verified(runtime, runtime.async_ensure_position("000000", 100))
        apis[0].async_get_position.return_value = 20
        await _poll_at(runtime, clock, [2])
        apis[0].async_get_position.return_value = 25
        await _poll_at(runtime, clock, [4, 24, 44, 64, 84, 94])
        with pytest.raises(Troy2CommandRecoveryError):
            await task
        assert apis[0].async_open.await_count == 1
        assert not runtime._commands
    finally:
        await runtime.async_shutdown()


async def test_concurrent_targets_preflight_before_sibling_transmission(hass):
    """A sibling's movement reports must not contaminate initial preflight."""
    runtime, apis, _ = _runtime(hass, 3)
    entered = asyncio.Event()
    release = asyncio.Event()
    all_sent = asyncio.Event()
    events = []
    sent = set()

    def poll_for(index):
        async def poll():
            state = _state(runtime, index)
            if index == 0 and not entered.is_set():
                entered.set()
                await release.wait()
            if state.recovery is not None and not state.recovery.attempts:
                events.append(("preflight", index))
                if sent:
                    # Reproduce a stray sibling reading during motor activity.
                    return 83
            return 100

        return poll

    def send_for(index):
        async def send(position, **kwargs):
            assert position == 25
            events.append(("send", index))
            sent.add(index)
            if len(sent) == 3:
                all_sent.set()

        return send

    for index, api in enumerate(apis):
        api.shade.wired = False
        _state(runtime, index).position = 100
        api.async_get_position.side_effect = poll_for(index)
        api.async_set_position.side_effect = send_for(index)

    await runtime.async_start()
    tasks = []
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        tasks = [
            asyncio.create_task(runtime.async_ensure_position(api.shade.native_id, 25))
            for api in apis
        ]
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(all_sent.wait(), timeout=2)
        assert {index for kind, index in events[:3] if kind == "preflight"} == {0, 1, 2}
        assert all(kind == "send" for kind, _ in events[3:])
    finally:
        release.set()
        await runtime.async_shutdown()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_preflight_barrier_allows_stop_and_failed_first_read(hass):
    runtime, apis, _ = await _wireless_recovery_fixture(hass, 3)
    tasks = []
    try:
        for index in (0, 1):
            task = await _submit_and_dispatch(
                runtime, runtime.async_ensure_position(f"{index:06X}", 100)
            )
            tasks.append(task)
        await runtime._async_poll_state(_state(runtime, 0))
        ready = runtime._commands[0]
        assert ready.shade_id == "000000"
        assert runtime._select_queued_command() is None
        stop = asyncio.create_task(runtime.async_stop("000002"))
        tasks.append(stop)
        await asyncio.sleep(0)
        selected = runtime._select_queued_command()
        assert selected is not None and selected.shade_id == "000002"
        runtime._commands.remove(selected)
        await runtime._async_execute_command(selected)
        await stop
        assert runtime._select_queued_command() is None

        apis[1].async_get_position.side_effect = Troy2TimeoutError("timeout")
        await runtime._async_poll_state(_state(runtime, 1))
        assert runtime._select_queued_command() is ready
    finally:
        await runtime.async_shutdown()
        await asyncio.gather(*tasks, return_exceptions=True)

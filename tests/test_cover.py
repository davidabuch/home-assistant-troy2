"""Tests for TRO.Y cover identity and command behavior."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.troy2.api import Troy2Error
from custom_components.troy2.cover import Troy2Shade


def _entity(*, node_id: str | None = "1234", legacy_node: str = "1234"):
    api = SimpleNamespace(
        host="troy.local",
        node_id=node_id or "00124B0000000001",
        shade=SimpleNamespace(
            node_id=node_id,
            native_id="00124B0000000001",
            label="Living room",
            wired=False,
        ),
        async_open=AsyncMock(),
        async_close=AsyncMock(),
        async_stop=AsyncMock(),
        async_set_position=AsyncMock(),
        async_set_wired_speeds=AsyncMock(),
    )
    coordinator = MagicMock()
    coordinator.api_for.return_value = api
    coordinator.shade_snapshot.return_value = SimpleNamespace(
        position=50,
        available=True,
        movement_direction=None,
        command_status="target_unverified",
        command_failure_category="target_unverified",
        command_failures=1,
        command_attempts=1,
        command_acknowledged=True,
        command_recovered=False,
        command_verified_target=None,
    )
    coordinator.async_open = AsyncMock()
    coordinator.async_close = AsyncMock()
    coordinator.async_stop = AsyncMock()
    coordinator.async_set_position = AsyncMock()
    coordinator.async_ensure_position = AsyncMock()
    coordinator.async_set_wired_speeds = AsyncMock()
    entry = SimpleNamespace(data={"node_id": legacy_node})
    return Troy2Shade(coordinator, entry, api.shade.native_id), coordinator


def test_legacy_seed_entity_unique_id_is_stable() -> None:
    entity, _ = _entity()

    assert entity.unique_id == "troy.local_1234"


def test_non_seed_entity_uses_permanent_native_id() -> None:
    entity, _ = _entity(node_id="5678")

    assert entity.unique_id == "troy.local_00124b0000000001"


def test_new_entities_default_enabled() -> None:
    entity, _ = _entity()

    assert entity.entity_registry_enabled_default is True


@pytest.mark.asyncio
async def test_failed_command_does_not_start_movement_polling() -> None:
    entity, coordinator = _entity()
    coordinator.async_open.side_effect = Troy2Error("rejected")

    with pytest.raises(Troy2Error, match="rejected"):
        await entity.async_open_cover()

    coordinator.async_open.assert_awaited_once_with("00124B0000000001")


@pytest.mark.asyncio
async def test_stop_replaces_only_this_shades_tracker() -> None:
    entity, coordinator = _entity()

    await entity.async_stop_cover()

    coordinator.async_stop.assert_awaited_once_with("00124B0000000001")


def test_acknowledged_cover_does_not_claim_physical_success():
    entity, _ = _entity()
    assert entity.current_cover_position == 50
    assert entity.extra_state_attributes["command_status"] == "target_unverified"
    assert entity.extra_state_attributes["command_acknowledged"]


@pytest.mark.asyncio
async def test_verified_position_service_delegates_to_runtime() -> None:
    entity, coordinator = _entity()
    await entity.async_ensure_position(25)
    coordinator.async_ensure_position.assert_awaited_once_with("00124B0000000001", 25)


def test_verified_target_receipt_exposed_to_automation():
    entity, coordinator = _entity()
    coordinator.shade_snapshot.return_value.command_verified_target = 25
    assert entity.extra_state_attributes["command_verified_target"] == 25


@pytest.mark.asyncio
async def test_verified_service_reports_expected_failure_to_home_assistant() -> None:
    entity, coordinator = _entity()
    coordinator.async_ensure_position.side_effect = Troy2Error("target interrupted")
    with pytest.raises(HomeAssistantError, match="target interrupted"):
        await entity.async_ensure_position(25)

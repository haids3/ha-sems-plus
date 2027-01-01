"""Snapshot tests for the GoodWe SEMS+ read-only entities."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    snapshot_platform,
)
from sems_plus_client import (
    Device,
    DeviceType,
    ForceUpgradeStatus,
    SemsPlusApiError,
    StationStatistics,
    parse_factors,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.const import STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import setup_integration
from .conftest import INVERTER_SN, load_fixture


@pytest.mark.usefixtures("mock_client", "entity_registry_enabled_by_default")
@pytest.mark.parametrize("platform", [Platform.SENSOR, Platform.BINARY_SENSOR])
async def test_entities(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    platform: Platform,
) -> None:
    """Every entity of the synthetic station, with its state."""
    with patch("custom_components.sems_plus.PLATFORMS", [platform]):
        await setup_integration(hass, mock_config_entry)

    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


async def test_offline_device_entities_are_unavailable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """A device that goes offline keeps its entities, marked unavailable."""
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get("sensor.sems_plus_test_battery_rack_1_soc").state == "55.0"

    devices = mock_client.async_get_devices.return_value
    rack = next(d for d in devices if d.name == "Battery Rack 1")
    devices[devices.index(rack)] = type(rack)(
        sn=rack.sn, name=rack.name, device_type=rack.device_type, status=0
    )
    coordinator = next(iter(mock_config_entry.runtime_data.coordinators.values()))
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        hass.states.get("sensor.sems_plus_test_battery_rack_1_soc").state
        == "unavailable"
    )


async def test_offline_devices_are_not_polled(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Offline devices and dongles cost no telemetry requests."""
    await setup_integration(hass, mock_config_entry)

    polled = {
        call.args[1].name for call in mock_client.async_get_telemetry.call_args_list
    }
    assert polled == {"All-in-One 1", "Battery Rack 1", "Meter 1"}


async def test_station_import_export_without_a_meter(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Without a meter, only the station reports import and export."""
    mock_client.async_get_devices.return_value = [
        device
        for device in mock_client.async_get_devices.return_value
        if device.name != "Meter 1"
    ]

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get("sensor.sems_plus_test_import_today").state == "3.3"
    assert hass.states.get("sensor.sems_plus_test_export_total").state == "2500.0"
    # The All-in-One still reports production, so the station does not.
    assert hass.states.get("sensor.sems_plus_test_production_today") is None


async def test_generation_meter_reports_power_and_generation(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """A meter on a third-party inverter's output reports what it delivers."""
    generation_meter = Device(
        sn="VD3001GW0000SN000TEST1",
        name="Meter 2",
        device_type=DeviceType.SMART_METER,
        status=1,
        parent_sn=INVERTER_SN,
        subtype="7",
    )
    mock_client.async_get_devices.return_value.append(generation_meter)
    for method, fixture in (
        (mock_client.async_get_telemetry, [_PAC_GROUP]),
        (mock_client.async_get_counters, load_fixture("counters_pv_meter")),
    ):
        method.side_effect = _with_device(
            method.side_effect, generation_meter.sn, parse_factors(fixture)
        )

    await setup_integration(hass, mock_config_entry)

    power = hass.states.get("sensor.sems_plus_test_meter_2_power")
    assert power.state == "2.518"
    assert power.attributes["friendly_name"] == "Meter 2"
    for key, name, value in (
        ("today", "Generation today", "14.68"),
        ("week", "Generation this week", "122.63"),
        ("month", "Generation this month", "15.59"),
        ("year", "Generation this year", "15.59"),
        ("total", "Generation total", "1234.5"),
    ):
        state = hass.states.get(f"sensor.sems_plus_test_meter_2_pv_energy_{key}")
        assert state.state == value
        assert state.attributes["friendly_name"] == f"Meter 2 {name}"
    assert hass.states.get("sensor.sems_plus_test_meter_1_pv_energy_today") is None
    assert hass.states.get("sensor.sems_plus_test_meter_2_import_today") is None
    # Still one grid meter, so the station does not repeat its import and export.
    assert hass.states.get("sensor.sems_plus_test_import_total") is None
    assert hass.states.get("sensor.sems_plus_test_export_total") is None
    # The grid meter keeps its export-positive power shown import-positive.
    assert hass.states.get("sensor.sems_plus_test_meter_1_power") is not None


_PAC_GROUP = {
    "code": "runtime",
    "factors": [{"code": "pAc", "data": "2.518", "dataType": "NUMERIC"}],
}


def _with_device(
    get: Callable[..., Awaitable[dict[str, object]]],
    sn: str,
    values: dict[str, object],
) -> Callable[..., Awaitable[dict[str, object]]]:
    async def wrapped(station_id: str, device: Device) -> dict[str, object]:
        if device.sn == sn:
            return values
        return await get(station_id, device)

    return wrapped


async def test_lifetime_totals_are_summed_per_year(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """Each year since the station was created is its own request."""
    await setup_integration(hass, mock_config_entry)

    years = sorted(
        call.args[2].year
        for call in mock_client.async_get_statistics.call_args_list
        if call.args[1] == "year"
    )
    assert years == list(range(2025, dt_util.now().year + 1))
    assert all(
        call.args[2].year == call.args[3].year
        for call in mock_client.async_get_statistics.call_args_list
    )
    assert hass.states.get("sensor.sems_plus_test_consumption_total").state == "6000.0"


async def test_lifetime_totals_hold_when_a_year_fails(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """A partial sum would make the total drop, so the last full one is kept."""
    await setup_integration(hass, mock_config_entry)
    coordinator = next(iter(mock_config_entry.runtime_data.coordinators.values()))
    coordinator._years.clear()
    mock_client.async_get_statistics.side_effect = SemsPlusApiError("X", "no")

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.sems_plus_test_consumption_total").state == "6000.0"


def _lower_statistics(mock_client: MagicMock, item: str, by: float) -> None:
    """Make SEMS+ report `item` lower than before, as its recalculations do."""
    original = mock_client.async_get_statistics.side_effect

    async def statistics(*args: object) -> StationStatistics:
        stats = await original(*args)
        lowered = [(day, value - by) for day, value in stats.series.get(item, [])]
        return replace(stats, series={**stats.series, item: lowered})

    mock_client.async_get_statistics.side_effect = statistics


@pytest.mark.parametrize(
    ("entity_id", "state"),
    [
        pytest.param("sensor.sems_plus_test_consumption_today", "9.1", id="today"),
        pytest.param("sensor.sems_plus_test_consumption_total", "6000.0", id="total"),
    ],
)
async def test_energy_dips_are_held(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    entity_id: str,
    state: str,
) -> None:
    """A total SEMS+ recalculates lower keeps its highest value."""
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(entity_id).state == state
    coordinator = next(iter(mock_config_entry.runtime_data.coordinators.values()))
    coordinator._today = coordinator._lifetime = None
    coordinator._years.clear()
    _lower_statistics(mock_client, "proConsumStats", 0.2)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == state


async def test_today_energy_hold_ends_with_the_day(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A new day's lower value is a reset, not a dip."""
    await setup_integration(hass, mock_config_entry)
    entity_id = "sensor.sems_plus_test_consumption_today"
    assert hass.states.get(entity_id).state == "9.1"
    _lower_statistics(mock_client, "proConsumStats", 8.0)

    freezer.move_to(dt_util.start_of_local_day() + timedelta(days=1, minutes=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert float(hass.states.get(entity_id).state) == pytest.approx(1.1)


@pytest.mark.parametrize(
    ("flow_items", "present", "absent"),
    [
        pytest.param(
            "pSystem,pConsum,pGrid",
            ["sensor.sems_plus_test_grid_power"],
            [
                "sensor.sems_plus_test_battery_power",
                "sensor.sems_plus_test_third_party_pv_power",
            ],
            id="pv-only",
        ),
        pytest.param(
            "pSystem,soc,pBat,pConsum,pThird,pGrid",
            [
                "sensor.sems_plus_test_battery_power",
                "sensor.sems_plus_test_third_party_pv_power",
            ],
            ["sensor.sems_plus_test_ev_charger_power"],
            id="third-party-pv",
        ),
    ],
)
async def test_flow_sensors_follow_the_station_flow_items(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    flow_items: str,
    present: list[str],
    absent: list[str],
) -> None:
    """Live flow sensors exist only for the flows SEMS+ lists for the station."""
    mock_client.async_get_station_info.return_value = replace(
        mock_client.async_get_station_info.return_value,
        flow_items=frozenset(flow_items.split(",")),
    )
    await setup_integration(hass, mock_config_entry)

    for entity_id in present:
        assert hass.states.get(entity_id) is not None, entity_id
    for entity_id in absent:
        assert hass.states.get(entity_id) is None, entity_id


async def test_firmware_update_details_and_polling(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Pending firmware is listed, and checked hourly rather than every poll."""
    await setup_integration(hass, mock_config_entry)

    state = hass.states.get("binary_sensor.sems_plus_test_all_in_one_1_firmware_update")
    assert state.state == STATE_ON
    assert state.attributes["updates"] == [
        {
            "component": "DCDC",
            "version": "08",
            "name": "DCDC 08 test release",
            "released": "2026-08-20T01:49:13.837000+00:00",
        }
    ]
    calls = mock_client.async_get_firmware_updates.await_count
    assert calls == 2  # the All-in-One and the dongle

    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mock_client.async_get_firmware_updates.await_count == calls

    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mock_client.async_get_firmware_updates.await_count == calls * 2


@pytest.mark.parametrize(
    ("permissions", "owner_can_apply", "can_apply"),
    [
        pytest.param({"FIRMWARE_UPGRADE"}, False, True, id="installer"),
        pytest.param(set(), True, True, id="owner-forced"),
        pytest.param(set(), False, False, id="neither"),
    ],
)
async def test_firmware_update_says_who_can_apply(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    permissions: set[str],
    owner_can_apply: bool,
    can_apply: bool,
) -> None:
    mock_client.async_get_station_info.return_value = replace(
        mock_client.async_get_station_info.return_value,
        permissions=frozenset(permissions),
    )
    mock_client.async_get_force_upgrade.return_value = ForceUpgradeStatus(
        forced=owner_can_apply, upgrading=False, owner_can_apply=owner_can_apply
    )
    await setup_integration(hass, mock_config_entry)

    state = hass.states.get("binary_sensor.sems_plus_test_all_in_one_1_firmware_update")
    assert state.attributes["can_apply"] is can_apply
    assert state.attributes["forced"] is owner_can_apply


async def test_sensor_kept_while_its_factor_is_missing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    """A sensor created once survives a reload that finds its factor missing."""
    await setup_integration(hass, mock_config_entry)
    entity_id = "sensor.sems_plus_test_battery_rack_1_current"
    assert hass.states.get(entity_id).state != "unknown"

    telemetry = mock_client.async_get_telemetry.side_effect

    async def without_current(station_id: str, device: Device) -> dict:
        values = await telemetry(station_id, device)
        return {k: v for k, v in values.items() if k != "a"}

    mock_client.async_get_telemetry.side_effect = without_current
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == "unknown"
    assert "restored" not in state.attributes

"""Tests for the gaps SEMS+ leaves: midnight, missing values, failed requests."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_restore_state_shutdown_restart,
    mock_restore_cache_with_extra_data,
)
from sems_plus_client import Device, SemsPlusApiError, StationStatistics

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.restore_state import STORAGE_KEY
from homeassistant.util import dt as dt_util

from custom_components.sems_plus.const import MAX_FALSE_ZERO, MAX_HELD_POLLS
from custom_components.sems_plus.coordinator import SemsPlusStationCoordinator

from . import setup_integration
from .conftest import INVERTER_SN, METER_SN, RACK_SN

CONSUMPTION_TODAY = "sensor.sems_plus_test_consumption_today"
CONSUMPTION_TOTAL = "sensor.sems_plus_test_consumption_total"
IMPORT_TODAY = "sensor.sems_plus_test_meter_1_import_today"
IMPORT_TOTAL = "sensor.sems_plus_test_meter_1_import_total"

ERROR = SemsPlusApiError("B0001", "busy")

type Poll = Callable[[], Awaitable[None]]


def _coordinator(entry: MockConfigEntry) -> SemsPlusStationCoordinator:
    return next(iter(entry.runtime_data.coordinators.values()))


@pytest.fixture
async def poll(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> Poll:
    """Set the integration up and return a function that polls it once."""

    async def _poll() -> None:
        await _coordinator(mock_config_entry).async_refresh()
        await hass.async_block_till_done()

    return _poll


def _answer(request: AsyncMock, sn: str, changes: dict[str, float | None]) -> None:
    """Change what SEMS+ answers for one device from now on."""
    original = request.side_effect

    async def answer(station_id: str, device: Device) -> dict[str, Any]:
        values = await original(station_id, device)
        return {**values, **changes} if device.sn == sn else values

    request.side_effect = answer


def _meter_counters(mock_client: MagicMock, changes: dict[str, float | None]) -> None:
    """Change what SEMS+ answers for the meter's counters from now on."""
    _answer(mock_client.async_get_counters, METER_SN, changes)


async def test_poll_across_midnight_does_not_hold_yesterdays_total(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    poll: Poll,
) -> None:
    """Statistics read just before midnight must not become the new day's highest."""
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(minutes=10))
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(CONSUMPTION_TODAY).state == "9.1"

    statistics = mock_client.async_get_statistics.side_effect

    async def slow_statistics(*args: Any) -> StationStatistics:
        """The last poll of the day, which ends after midnight."""
        result = await statistics(*args)
        freezer.move_to(midnight + timedelta(seconds=5))
        return result

    mock_client.async_get_statistics.side_effect = slow_statistics
    freezer.move_to(midnight - timedelta(seconds=10))
    await poll()

    async def new_day(*args: Any) -> StationStatistics:
        result = await statistics(*args)
        return replace(result, series={k: [("", 0.2)] for k in result.series})

    mock_client.async_get_statistics.side_effect = new_day
    freezer.move_to(midnight + timedelta(minutes=1))
    await poll()

    assert hass.states.get(CONSUMPTION_TODAY).state == "0.2"


async def test_failed_statistics_after_midnight_do_not_hold_yesterdays_total(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    poll: Poll,
) -> None:
    """Yesterday's total shown because a request failed is still yesterday's."""
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(minutes=10))
    await setup_integration(hass, mock_config_entry)
    statistics = mock_client.async_get_statistics.side_effect

    mock_client.async_get_statistics.side_effect = ERROR
    freezer.move_to(midnight + timedelta(seconds=30))
    await poll()

    async def new_day(*args: Any) -> StationStatistics:
        result = await statistics(*args)
        return replace(result, series={k: [("", 0.2)] for k in result.series})

    mock_client.async_get_statistics.side_effect = new_day
    freezer.move_to(midnight + timedelta(minutes=2))
    await poll()

    assert hass.states.get(CONSUMPTION_TODAY).state == "0.2"


async def test_period_counters_are_held_around_midnight(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    poll: Poll,
) -> None:
    """SEMS+ flips between the old and new day for a while after midnight."""
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(minutes=10))
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(IMPORT_TODAY).state == "3.3"
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 1500.4}
    )

    states = []
    for minutes in (-1, 1, 19, 21):
        freezer.move_to(midnight + timedelta(minutes=minutes))
        await poll()
        states.append(hass.states.get(IMPORT_TODAY).state)

    assert states == ["3.3", "3.3", "3.3", "0.0"]
    # Lifetime counters do not reset, so they are not held.
    assert hass.states.get(IMPORT_TOTAL).state == "1500.4"


async def test_left_out_values_are_held_for_a_few_polls(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """A value SEMS+ briefly leaves out stays; one that is gone goes unknown."""
    await setup_integration(hass, mock_config_entry)
    _meter_counters(mock_client, {"proPurchaseStatsTotal": None})

    states = []
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
        states.append(hass.states.get(IMPORT_TOTAL).state)

    assert states == ["1500.0"] * MAX_HELD_POLLS + [STATE_UNKNOWN]


async def test_failed_device_request_holds_its_values(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """One device's failed request is ridden out like a failed poll."""
    await setup_integration(hass, mock_config_entry)
    counters = mock_client.async_get_counters.side_effect
    mock_client.async_get_counters.side_effect = ERROR

    states = []
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
        states.append(hass.states.get(IMPORT_TOTAL).state)
    assert states == ["1500.0"] * MAX_HELD_POLLS + [STATE_UNAVAILABLE]

    mock_client.async_get_counters.side_effect = counters
    await poll()
    assert hass.states.get(IMPORT_TOTAL).state == "1500.0"


async def test_values_from_before_a_device_went_offline_do_not_return(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    await setup_integration(hass, mock_config_entry)
    devices = mock_client.async_get_devices.return_value
    mock_client.async_get_devices.return_value = [
        replace(d, status=0) if d.sn == METER_SN else d for d in devices
    ]
    await poll()
    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNAVAILABLE

    mock_client.async_get_devices.return_value = devices
    _meter_counters(mock_client, {"proPurchaseStatsTotal": None})
    await poll()

    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN


async def test_values_from_before_an_outage_do_not_return(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """After hours without SEMS+, an incomplete answer must not show old values."""
    await setup_integration(hass, mock_config_entry)
    mock_client.async_get_devices.side_effect = ERROR
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNAVAILABLE

    mock_client.async_get_devices.side_effect = None
    _meter_counters(mock_client, {"proPurchaseStatsTotal": None})
    await poll()

    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN


async def test_values_from_before_a_device_was_removed_do_not_return(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    await setup_integration(hass, mock_config_entry)
    devices = mock_client.async_get_devices.return_value
    mock_client.async_get_devices.return_value = [
        d for d in devices if d.sn != METER_SN
    ]
    await poll()

    mock_client.async_get_devices.return_value = devices
    _meter_counters(mock_client, {"proPurchaseStatsTotal": None})
    await poll()

    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN


@pytest.mark.parametrize(
    ("request_name", "entity_id"),
    [
        pytest.param(
            "async_get_station_info", "binary_sensor.sems_plus_test_on_grid", id="info"
        ),
        pytest.param(
            "async_get_alarm_counts", "sensor.sems_plus_test_active_alarms", id="alarms"
        ),
        pytest.param(
            "async_remote_get",
            "sensor.sems_plus_test_all_in_one_1_work_mode",
            id="work-mode",
        ),
    ],
)
async def test_failed_optional_request_is_held(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
    request_name: str,
    entity_id: str,
) -> None:
    await setup_integration(hass, mock_config_entry)
    before = hass.states.get(entity_id).state
    assert before not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    getattr(mock_client, request_name).side_effect = ERROR

    for _ in range(MAX_HELD_POLLS):
        await poll()
        assert hass.states.get(entity_id).state == before
    await poll()
    assert hass.states.get(entity_id).state in (STATE_UNKNOWN, STATE_UNAVAILABLE)


async def test_lifetime_total_waits_for_the_first_year(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """Without station info the first year is unknown.

    A sum of this year alone would be recorded, and the jump to the full total
    a poll later would count as energy used in that minute.
    """
    mock_client.async_get_station_info.side_effect = ERROR
    await setup_integration(hass, mock_config_entry)
    state = hass.states.get(CONSUMPTION_TOTAL)
    assert state is None or state.state == STATE_UNKNOWN

    mock_client.async_get_station_info.side_effect = None
    await poll()

    assert hass.states.get(CONSUMPTION_TOTAL).state == "6000.0"


async def test_first_year_survives_an_answer_without_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """Station info that leaves out the creation date does not shorten the sum."""
    await setup_integration(hass, mock_config_entry)
    before = _coordinator(mock_config_entry).data.lifetime
    mock_client.async_get_station_info.return_value = replace(
        mock_client.async_get_station_info.return_value, created=None
    )

    await poll()

    assert _coordinator(mock_config_entry).data.lifetime == before


async def test_failed_alarm_list_is_retried(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """New counts with a failed list ask for the list again on the next poll."""
    await setup_integration(hass, mock_config_entry)
    alarms = mock_client.async_get_alarms.return_value
    counts = mock_client.async_get_alarm_counts.return_value
    mock_client.async_get_alarm_counts.return_value = replace(
        counts, active=counts.active + 1
    )
    mock_client.async_get_alarms = AsyncMock(side_effect=ERROR)
    await poll()

    mock_client.async_get_alarms = AsyncMock(return_value=[*alarms, alarms[0]])
    await poll()

    assert len(_coordinator(mock_config_entry).data.alarms) == len(alarms) + 1


async def test_push_during_a_poll_is_kept(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    """A push that arrives after the poll read the flow is the newer one."""
    await setup_integration(hass, mock_config_entry)
    counts = mock_client.async_get_alarm_counts.return_value

    async def push_meanwhile(station_id: str) -> Any:
        _coordinator(mock_config_entry).async_handle_live_flow(
            {"time": "2026-01-01 12:00:30", "pGrid": "-2.5"}
        )
        return counts

    mock_client.async_get_alarm_counts.side_effect = push_meanwhile
    await poll()

    assert hass.states.get("sensor.sems_plus_test_grid_power").state == "2.5"


@pytest.fixture
def noon(freezer: FrozenDateTimeFactory) -> datetime:
    """Midday, well away from any counter's reset."""
    noon = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(noon)
    return noon


@pytest.mark.parametrize(
    ("request_name", "sn", "factor", "entity"),
    [
        (
            "async_get_counters",
            METER_SN,
            "proPurchaseStatsTotal",
            "meter_1_import_total",
        ),
        ("async_get_counters", METER_SN, "proGridStatsTotal", "meter_1_export_total"),
        (
            "async_get_counters",
            METER_SN,
            "proPurchaseStatsToday",
            "meter_1_import_today",
        ),
        ("async_get_counters", METER_SN, "proGridStatsToday", "meter_1_export_today"),
        (
            "async_get_counters",
            INVERTER_SN,
            "proPvStatsTotal",
            "all_in_one_1_pv_energy_total",
        ),
        (
            "async_get_counters",
            INVERTER_SN,
            "proPvStatsWeek",
            "all_in_one_1_pv_energy_week",
        ),
        (
            "async_get_counters",
            INVERTER_SN,
            "proPvStatsMonth",
            "all_in_one_1_pv_energy_month",
        ),
        (
            "async_get_counters",
            INVERTER_SN,
            "proPvStatsYear",
            "all_in_one_1_pv_energy_year",
        ),
        (
            "async_get_counters",
            RACK_SN,
            "proCharStatsTotal",
            "battery_rack_1_battery_charge_total",
        ),
        (
            "async_get_counters",
            RACK_SN,
            "proDischarStatsTotal",
            "battery_rack_1_battery_discharge_total",
        ),
        ("async_get_telemetry", INVERTER_SN, "hTotal", "all_in_one_1_total_hours"),
    ],
)
@pytest.mark.usefixtures("noon")
async def test_false_zero_is_held_like_a_missing_value(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
    request_name: str,
    sn: str,
    factor: str,
    entity: str,
) -> None:
    """A counter that falls to 0 within its period never reads 0."""
    await setup_integration(hass, mock_config_entry)
    entity_id = f"sensor.sems_plus_test_{entity}"
    before = hass.states.get(entity_id).state
    assert float(before) > 0
    request = getattr(mock_client, request_name)
    answers = request.side_effect

    _answer(request, sn, {factor: 0.0})
    states = []
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
        states.append(hass.states.get(entity_id).state)
    assert states == [before] * MAX_HELD_POLLS + [STATE_UNKNOWN]

    request.side_effect = answers
    await poll()
    assert hass.states.get(entity_id).state == before


async def test_evening_of_mixed_zeros_and_gaps(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    noon: datetime,
    poll: Poll,
) -> None:
    """Zeros, gaps and good answers in turn, the counters not always together."""
    await setup_integration(hass, mock_config_entry)
    answers = mock_client.async_get_counters.side_effect
    today: list[str] = []
    total: list[str] = []
    for minute, (day, lifetime) in enumerate(
        [
            (0.0, 0.0),
            (3.3, 1500.0),
            (0.0, 1500.0),
            (0.0, 0.0),
            (None, 0.0),
            (3.4, 1500.1),
            *[(0.0, 0.0)] * 7,
            (0.0, 1500.2),
            (3.5, 1500.2),
        ],
        start=1,
    ):
        mock_client.async_get_counters.side_effect = answers
        _meter_counters(
            mock_client,
            {"proPurchaseStatsToday": day, "proPurchaseStatsTotal": lifetime},
        )
        freezer.move_to(noon + timedelta(minutes=minute))
        await poll()
        today.append(hass.states.get(IMPORT_TODAY).state)
        total.append(hass.states.get(IMPORT_TOTAL).state)

    assert today == [
        *["3.3"] * 5,
        *["3.4"] * (1 + MAX_HELD_POLLS),
        *[STATE_UNKNOWN] * 4,
        "3.5",
    ]
    assert total == [
        *["1500.0"] * 5,
        *["1500.1"] * (1 + MAX_HELD_POLLS),
        *[STATE_UNKNOWN] * 3,
        *["1500.2"] * 2,
    ]


async def test_new_meter_starts_at_zero(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    answers = mock_client.async_get_counters.side_effect
    _meter_counters(mock_client, {"proPurchaseStatsTotal": 0.0})
    await setup_integration(hass, mock_config_entry)
    await poll()
    assert hass.states.get(IMPORT_TOTAL).state == "0.0"

    mock_client.async_get_counters.side_effect = answers
    _meter_counters(mock_client, {"proPurchaseStatsTotal": 0.1})
    await poll()
    assert hass.states.get(IMPORT_TOTAL).state == "0.1"


async def test_reset_meter_counts_from_its_first_value(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    await setup_integration(hass, mock_config_entry)
    _meter_counters(mock_client, {"proPurchaseStatsTotal": 0.0})
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
    _meter_counters(mock_client, {"proPurchaseStatsTotal": 0.2})
    await poll()

    assert hass.states.get(IMPORT_TOTAL).state == "0.2"


async def test_counter_still_zero_the_next_day_after_a_late_rollover(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    poll: Poll,
) -> None:
    """Yesterday's total served past the hold does not block today's 0."""
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(minutes=10))
    await setup_integration(hass, mock_config_entry)
    freezer.move_to(midnight + timedelta(minutes=25))
    await poll()
    assert hass.states.get(IMPORT_TODAY).state == "3.3"

    _meter_counters(mock_client, {"proPurchaseStatsToday": 0.0})
    freezer.move_to(midnight + timedelta(minutes=26))
    await poll()

    assert hass.states.get(IMPORT_TODAY).state == "0.0"


async def test_period_counter_that_stays_zero_is_believed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    noon: datetime,
    poll: Poll,
) -> None:
    """A station in another time zone starts its day at our noon."""
    await setup_integration(hass, mock_config_entry)
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 0.0}
    )
    await poll()
    assert hass.states.get(IMPORT_TODAY).state == "3.3"

    freezer.move_to(noon + MAX_FALSE_ZERO)
    await poll()
    await poll()

    assert hass.states.get(IMPORT_TODAY).state == "0.0"
    # A lifetime total has no period to end.
    assert hass.states.get(IMPORT_TOTAL).state == "1500.0"


@pytest.mark.parametrize("gap", ["left-out", "failed", "offline", "outage"])
async def test_zeros_with_a_gap_between_them_do_not_add_up(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    noon: datetime,
    poll: Poll,
    gap: str,
) -> None:
    """Only zeros in consecutive answers count towards believing one."""
    await setup_integration(hass, mock_config_entry)
    zero = {"proPurchaseStatsToday": 0.0}
    _meter_counters(mock_client, zero)
    await poll()
    assert hass.states.get(IMPORT_TODAY).state == "3.3"

    counters = mock_client.async_get_counters.side_effect
    devices = mock_client.async_get_devices.return_value
    if gap == "left-out":
        _meter_counters(mock_client, {"proPurchaseStatsToday": None})
    elif gap == "failed":
        mock_client.async_get_counters.side_effect = ERROR
    elif gap == "offline":
        mock_client.async_get_devices.return_value = [
            replace(d, status=0) if d.sn == METER_SN else d for d in devices
        ]
    else:
        mock_client.async_get_devices.side_effect = ERROR
    for minute in range(1, 36):
        freezer.move_to(noon + timedelta(minutes=minute))
        await poll()

    mock_client.async_get_counters.side_effect = counters
    mock_client.async_get_devices.side_effect = None
    mock_client.async_get_devices.return_value = devices
    freezer.move_to(noon + timedelta(minutes=36))
    await poll()

    assert hass.states.get(IMPORT_TODAY).state == STATE_UNKNOWN


@pytest.mark.usefixtures("noon")
async def test_false_zero_after_an_outage(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    poll: Poll,
) -> None:
    await setup_integration(hass, mock_config_entry)
    mock_client.async_get_devices.side_effect = ERROR
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()

    mock_client.async_get_devices.side_effect = None
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 0.0}
    )
    await poll()

    assert hass.states.get(IMPORT_TODAY).state == STATE_UNKNOWN
    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN


@pytest.mark.parametrize(
    ("days", "today"),
    [pytest.param(0, STATE_UNKNOWN, id="same-day"), pytest.param(1, "0.0", id="next")],
)
async def test_false_zero_right_after_a_restart(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    freezer: FrozenDateTimeFactory,
    noon: datetime,
    poll: Poll,
    days: int,
    today: str,
) -> None:
    """The first answer is checked against what was counted before."""
    await setup_integration(hass, mock_config_entry)
    answers = mock_client.async_get_counters.side_effect
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 0.0}
    )
    states: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: (
            states.append(event.data["new_state"].state)
            if event.data["entity_id"] == IMPORT_TOTAL and event.data["new_state"]
            else None
        ),
    )
    freezer.move_to(noon + timedelta(days=days))
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(IMPORT_TODAY).state == today
    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN
    assert "0.0" not in states

    mock_client.async_get_counters.side_effect = answers
    await poll()
    assert hass.states.get(IMPORT_TOTAL).state == "1500.0"


async def test_what_was_counted_is_saved(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    noon: datetime,
    poll: Poll,
) -> None:
    """Also when Home Assistant stops during a spell of zeros."""
    await setup_integration(hass, mock_config_entry)
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 0.0}
    )
    for _ in range(MAX_HELD_POLLS + 1):
        await poll()
    assert hass.states.get(IMPORT_TOTAL).state == STATE_UNKNOWN

    await async_mock_restore_state_shutdown_restart(hass)

    saved = {
        stored["state"]["entity_id"]: stored["extra_data"]
        for stored in hass_storage[STORAGE_KEY]["data"]
    }
    day = noon.date().isoformat()
    assert saved[IMPORT_TODAY] == {"value": 3.3, "day": day}
    assert saved[IMPORT_TOTAL] == {"value": 1500.0, "day": day}


@pytest.mark.parametrize(
    ("days_ago", "value", "today", "total"),
    [
        pytest.param(0, 3.3, STATE_UNKNOWN, STATE_UNKNOWN, id="same-day"),
        pytest.param(1, 3.3, "0.0", STATE_UNKNOWN, id="next-day"),
        pytest.param(0, None, "0.0", "0.0", id="unreadable"),
    ],
)
async def test_first_zero_is_checked_against_saved_data(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
    noon: datetime,
    days_ago: int,
    value: float | None,
    today: str,
    total: str,
) -> None:
    """After a restart only what was saved tells a false zero from a real one."""
    saved = {
        "value": value,
        "day": (noon - timedelta(days=days_ago)).date().isoformat(),
    }
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State(entity_id, "3.3"), saved)
            for entity_id in (IMPORT_TODAY, IMPORT_TOTAL)
        ],
    )
    _meter_counters(
        mock_client, {"proPurchaseStatsToday": 0.0, "proPurchaseStatsTotal": 0.0}
    )
    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(IMPORT_TODAY).state == today
    assert hass.states.get(IMPORT_TOTAL).state == total

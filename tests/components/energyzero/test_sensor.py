"""Tests for the sensors provided by the EnergyZero integration."""

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from energyzero import EnergyZeroConnectionError, EnergyZeroNoDataError
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_load_json_object_fixture,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.energyzero.const import (
    CONF_ELECTRICITY_PRICE_INTERVAL,
    DOMAIN,
    SCAN_INTERVAL,
)
from homeassistant.components.energyzero.coordinator import (
    REFRESH_INTERVAL,
    RETRY_INTERVAL,
)
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import setup_integration

pytestmark = [pytest.mark.freeze_time("2026-04-10 20:32:59")]


async def test_sensor(
    hass: HomeAssistant,
    mock_energyzero: AsyncMock,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the EnergyZero - Energy sensors."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    with patch("homeassistant.components.energyzero.PLATFORMS", ["sensor"]):
        await setup_integration(hass, mock_config_entry)

    gas_state = hass.states.get("sensor.gas_price_current_hour_market_price")
    assert gas_state
    assert gas_state.state == "0.5468407201224"

    gas_all_in_state = hass.states.get("sensor.gas_price_current_hour_all_in_price")
    assert gas_all_in_state
    assert gas_all_in_state.state == "1.2736393201224"

    energy_state = hass.states.get("sensor.electricity_price_current_market_price")
    assert energy_state
    assert energy_state.state == "0.17191075"

    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


async def test_sensor_ignores_missing_tomorrow_prices(
    hass: HomeAssistant,
    mock_energyzero: MagicMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test missing tomorrow prices do not prevent sensor setup."""
    original_side_effect = mock_energyzero.get_electricity_prices.side_effect
    tomorrow = dt_util.now().date() + timedelta(days=1)

    def _get_electricity_prices(*args, **kwargs):
        if kwargs["start_date"] == tomorrow:
            raise EnergyZeroNoDataError
        return original_side_effect(*args, **kwargs)

    mock_energyzero.get_electricity_prices.side_effect = _get_electricity_prices

    with patch("homeassistant.components.energyzero.PLATFORMS", ["sensor"]):
        await setup_integration(hass, mock_config_entry)

    assert hass.states.get("sensor.electricity_price_current_market_price")


@pytest.mark.parametrize(
    "entity_id",
    [
        "sensor.gas_price_current_hour_market_price",
        "sensor.gas_price_next_hour_market_price",
        "sensor.gas_price_current_hour_all_in_price",
        "sensor.gas_price_next_hour_all_in_price",
    ],
)
@pytest.mark.parametrize("error", [EnergyZeroNoDataError, EnergyZeroConnectionError])
async def test_no_gas_data(
    hass: HomeAssistant,
    mock_energyzero: MagicMock,
    mock_config_entry: MockConfigEntry,
    entity_id: str,
    error: type[Exception],
) -> None:
    """Test the gas sensors are unknown when there are no gas prices."""
    mock_energyzero.get_gas_prices.side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert (state := hass.states.get(entity_id))
    assert state.state == STATE_UNKNOWN
    assert mock_energyzero.get_gas_prices.await_count == 1


@pytest.mark.freeze_time("2026-04-10 08:00:00")
@pytest.mark.parametrize("error", [EnergyZeroNoDataError, EnergyZeroConnectionError])
async def test_known_prices_survive_failed_refresh(
    hass: HomeAssistant,
    mock_energyzero: MagicMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    error: type[Exception],
) -> None:
    """Prices that are known keep being used when requesting them again fails."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    await setup_integration(hass, mock_config_entry)
    assert mock_energyzero.get_electricity_prices.await_count == 1
    mock_energyzero.get_electricity_prices.side_effect = error

    # Today is due again, and tomorrow is requested for the first time.
    freezer.tick(REFRESH_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_energyzero.get_electricity_prices.await_count == 3
    assert mock_config_entry.runtime_data.last_update_success
    assert (state := hass.states.get("sensor.electricity_price_current_market_price"))
    assert state.state == "0.1105819"

    # Failed requests are not repeated before the retry interval.
    freezer.tick(SCAN_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_energyzero.get_electricity_prices.await_count == 3

    freezer.tick(RETRY_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_energyzero.get_electricity_prices.await_count == 5
    assert mock_config_entry.runtime_data.last_update_success


@pytest.mark.freeze_time("2026-04-10 08:00:00")
async def test_prices_are_not_requested_again_on_every_update(
    hass: HomeAssistant,
    mock_energyzero: MagicMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Known prices are requested again only after the refresh interval."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    await setup_integration(hass, mock_config_entry)
    assert mock_energyzero.get_electricity_prices.await_count == 1
    assert mock_energyzero.get_gas_prices.await_count == 1

    for _ in range(5):
        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_energyzero.get_electricity_prices.await_count == 1
    assert mock_energyzero.get_gas_prices.await_count == 1

    # Today and gas are due again, and tomorrow is requested for the first time.
    freezer.tick(REFRESH_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_energyzero.get_electricity_prices.await_count == 3
    assert mock_energyzero.get_gas_prices.await_count == 2


@pytest.mark.usefixtures("mock_energyzero")
@pytest.mark.parametrize("disabled_by", [None, er.RegistryEntryDisabler.USER])
async def test_existing_market_registry_entries(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    disabled_by: er.RegistryEntryDisabler | None,
) -> None:
    """Keep existing identities and user customizations through setup and reload."""
    mock_config_entry.add_to_hass(hass)
    entries = [
        entity_registry.async_get_or_create(
            "sensor",
            "energyzero",
            f"12345_today_energy_{key}",
            suggested_object_id=f"custom_{key}",
            config_entry=mock_config_entry,
            disabled_by=disabled_by,
        )
        for key in (
            "current_hour_price",
            "next_hour_price",
            "average_price",
            "min_price",
            "max_price",
            "highest_price_time",
            "lowest_price_time",
            "percentage_of_max",
            "hours_priced_equal_or_lower",
        )
    ]
    entries = [
        entity_registry.async_update_entity(
            entry.entity_id, name=f"Custom {entry.entity_id}"
        )
        for entry in entries
    ]
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_ELECTRICITY_PRICE_INTERVAL: "quarter_hourly"}
    )
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    for original in entries:
        assert (entry := entity_registry.async_get(original.entity_id))
        assert entry.id == original.id
        assert entry.entity_id == original.entity_id
        assert entry.unique_id == original.unique_id
        assert entry.name == original.name
        assert entry.disabled_by == original.disabled_by
    assert len(er.async_entries_for_config_entry(entity_registry, "12345")) == 18


@pytest.mark.usefixtures("mock_energyzero")
@pytest.mark.parametrize("disabled_by", [None, er.RegistryEntryDisabler.USER])
async def test_existing_gas_registry_entries(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    disabled_by: er.RegistryEntryDisabler | None,
) -> None:
    """Keep existing gas identities and customizations when all-in is added."""
    mock_config_entry.add_to_hass(hass)
    entries = [
        entity_registry.async_get_or_create(
            "sensor",
            "energyzero",
            f"12345_today_gas_{key}",
            suggested_object_id=f"gas_market_price_{object_id}",
            config_entry=mock_config_entry,
            disabled_by=disabled_by,
        )
        for key, object_id in (
            ("current_hour_price", "current_hour"),
            ("next_hour_price", "next_hour"),
        )
    ]
    entries = [
        entity_registry.async_update_entity(
            entry.entity_id, name=f"Custom {entry.entity_id}"
        )
        for entry in entries
    ]
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    for original in entries:
        assert (entry := entity_registry.async_get(original.entity_id))
        assert entry.id == original.id
        assert entry.entity_id == original.entity_id
        assert entry.unique_id == original.unique_id
        assert entry.name == original.name
        assert entry.disabled_by == original.disabled_by
    assert entity_registry.async_get("sensor.gas_price_current_hour_all_in_price")
    assert entity_registry.async_get("sensor.gas_price_next_hour_all_in_price")
    assert len(er.async_entries_for_config_entry(entity_registry, "12345")) == 18


@pytest.mark.parametrize(
    ("moment", "current", "next_hour", "all_in", "all_in_next_hour"),
    [
        pytest.param(
            "2026-04-10T00:00:00+02:00",
            "0.54345990633176",
            "0.54345990633176",
            "1.27025850633176",
            "1.27025850633176",
            id="midnight",
        ),
        pytest.param(
            "2026-04-10T05:00:00+02:00",
            "0.54345990633176",
            "0.5468407201224",
            "1.27025850633176",
            "1.2736393201224",
            id="next-hour-boundary",
        ),
        pytest.param(
            "2026-04-10T05:59:59+02:00",
            "0.54345990633176",
            "0.5468407201224",
            "1.27025850633176",
            "1.2736393201224",
            id="before-boundary",
        ),
        pytest.param(
            "2026-04-10T06:00:00+02:00",
            "0.5468407201224",
            "0.5468407201224",
            "1.2736393201224",
            "1.2736393201224",
            id="boundary",
        ),
    ],
)
async def test_gas_prices_after_fresh_start(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    moment: str,
    current: str,
    next_hour: str,
    all_in: str,
    all_in_next_hour: str,
) -> None:
    """Exercise actual REST parsing without a remembered sensor value."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to(moment)
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)
    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request",
        side_effect=[electricity, gas, electricity],
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == current
    assert (state := hass.states.get("sensor.gas_price_next_hour_market_price"))
    assert state.state == next_hour
    assert (state := hass.states.get("sensor.gas_price_current_hour_all_in_price"))
    assert state.state == all_in
    assert (state := hass.states.get("sensor.gas_price_next_hour_all_in_price"))
    assert state.state == all_in_next_hour


@pytest.mark.parametrize(
    ("block_count", "expected", "expected_all_in"),
    [
        pytest.param(2, "0.5468407201224", "1.2736393201224", id="new-price"),
        pytest.param(1, STATE_UNKNOWN, STATE_UNKNOWN, id="missing-price"),
    ],
)
async def test_gas_price_expires_at_boundary(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    block_count: int,
    expected: str,
    expected_all_in: str,
) -> None:
    """A refresh must select the new interval or report an unknown price."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to(datetime(2026, 4, 10, 5, 55, tzinfo=ZoneInfo("Europe/Amsterdam")))
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)
    gas = {
        **gas,
        **{
            stream: gas[stream][:block_count]
            for stream in ("base", "base_with_vat", "all_in", "all_in_with_vat")
        },
    }
    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request", side_effect=[electricity, gas] * 2
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
        assert state.state == "0.54345990633176"
        assert (state := hass.states.get("sensor.gas_price_current_hour_all_in_price"))
        assert state.state == "1.27025850633176"
        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
        await hass.async_block_till_done(wait_background_tasks=True)

    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == expected
    assert (state := hass.states.get("sensor.gas_price_current_hour_all_in_price"))
    assert state.state == expected_all_in


async def test_gas_price_survives_calendar_rollover(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Refreshing for a new calendar date keeps the still-valid gas interval."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to("2026-04-09T23:55:00+02:00")
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)
    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request",
        side_effect=[electricity, gas, electricity, gas],
    ) as request:
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
        assert state.state == "0.54345990633176"
        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert request.await_args_list[1].kwargs["params"]["date"] == "09-04-2026"
    assert request.await_count == 4
    assert request.await_args_list[3].kwargs["params"]["date"] == "10-04-2026"
    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == "0.54345990633176"
    assert (state := hass.states.get("sensor.gas_price_current_hour_all_in_price"))
    assert state.state == "1.27025850633176"


def _gas_of_requested_day_only(gas: dict[str, Any], requested: str) -> dict[str, Any]:
    """Return a gas response with only the price valid at noon of the date."""
    day = datetime.strptime(requested, "%d-%m-%Y")
    noon = datetime(
        day.year, day.month, day.day, 12, tzinfo=ZoneInfo("Europe/Amsterdam")
    )
    return {
        key: [
            block
            for block in value
            if datetime.fromisoformat(block["start"])
            <= noon
            < datetime.fromisoformat(block["end"])
        ]
        if isinstance(value, list)
        else value
        for key, value in gas.items()
    }


@pytest.mark.parametrize(
    ("moment", "gas_dates", "expected"),
    [
        pytest.param(
            "2026-04-10T01:30:00+02:00",
            ["10-04-2026", "09-04-2026"],
            "0.54345990633176",
            id="before-06",
        ),
        pytest.param(
            "2026-04-10T07:00:00+02:00",
            ["10-04-2026"],
            "0.5468407201224",
            id="after-06",
        ),
    ],
)
async def test_gas_price_when_only_the_requested_day_is_returned(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    moment: str,
    gas_dates: list[str],
    expected: str,
) -> None:
    """The gas day that started yesterday is used until 06:00."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to(moment)
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)

    def _request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        params = kwargs["params"]
        if params["energyType"] == "ENERGY_TYPE_GAS":
            return _gas_of_requested_day_only(gas, params["date"])
        return electricity

    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request", side_effect=_request
    ) as request:
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    requested_gas_dates = [
        call.kwargs["params"]["date"]
        for call in request.await_args_list
        if call.kwargs["params"]["energyType"] == "ENERGY_TYPE_GAS"
    ]
    assert requested_gas_dates == gas_dates
    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == expected


async def test_gas_day_of_yesterday_is_kept_across_midnight(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """At midnight only today is requested, and yesterday's price keeps applying."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to("2026-04-10T23:55:00+02:00")
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)

    def _request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        params = kwargs["params"]
        if params["energyType"] == "ENERGY_TYPE_GAS":
            return _gas_of_requested_day_only(gas, params["date"])
        return electricity

    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request", side_effect=_request
    ) as request:
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
        assert state.state == "0.5468407201224"

        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    requested_gas_dates = [
        call.kwargs["params"]["date"]
        for call in request.await_args_list
        if call.kwargs["params"]["energyType"] == "ENERGY_TYPE_GAS"
    ]
    assert requested_gas_dates == ["10-04-2026", "11-04-2026"]
    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == "0.5468407201224"


@pytest.mark.parametrize("error", [EnergyZeroNoDataError, EnergyZeroConnectionError])
async def test_gas_day_of_yesterday_survives_failed_requests(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    error: type[Exception],
) -> None:
    """Yesterday's gas price still applies when today's request fails."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to("2026-04-10T23:55:00+02:00")
    electricity = await async_load_json_object_fixture(
        hass, "today_energy.json", DOMAIN
    )
    gas = await async_load_json_object_fixture(hass, "today_gas.json", DOMAIN)
    mock_config_entry.add_to_hass(hass)
    with patch(
        "energyzero.api.rest.RESTClient._request",
        side_effect=[
            electricity,
            _gas_of_requested_day_only(gas, "10-04-2026"),
            electricity,
            error,
        ],
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        freezer.tick(SCAN_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert (state := hass.states.get("sensor.gas_price_current_hour_market_price"))
    assert state.state == "0.5468407201224"

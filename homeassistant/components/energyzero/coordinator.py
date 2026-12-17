"""The Coordinator for EnergyZero."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Final, NamedTuple, override
from zoneinfo import ZoneInfo

from energyzero import (
    EnergyPrices,
    EnergyZero,
    EnergyZeroConnectionError,
    EnergyZeroNoDataError,
    PriceType,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ELECTRICITY_PRICE_INTERVAL,
    DEFAULT_ELECTRICITY_PRICE_INTERVAL,
    DOMAIN,
    ELECTRICITY_INTERVALS,
    LOGGER,
    SCAN_INTERVAL,
)

# Safety net: ask again for known prices after this interval.
REFRESH_INTERVAL: Final = timedelta(hours=3)
# Wait this long before asking again after a request without result.
RETRY_INTERVAL: Final = timedelta(minutes=30)
# Local hour from which the prices of tomorrow are requested.
TOMORROW_PRICES_HOUR: Final = 13

type EnergyZeroConfigEntry = ConfigEntry[EnergyZeroDataUpdateCoordinator]


class EnergyZeroData(NamedTuple):
    """Class for defining data in dict."""

    electricity_market_today: EnergyPrices
    electricity_market_tomorrow: EnergyPrices | None
    electricity_all_in_today: EnergyPrices
    electricity_all_in_tomorrow: EnergyPrices | None
    gas_today: EnergyPrices | None
    gas_all_in_today: EnergyPrices | None
    electricity_price_step: timedelta

    def next_price(
        self, prices: EnergyPrices, tomorrow: EnergyPrices | None
    ) -> float | None:
        """Return the next period's price, including across midnight."""
        moment = prices.utcnow() + self.electricity_price_step
        price = prices.price_at_time(moment)
        if price is not None:
            return price
        return tomorrow.price_at_time(moment) if tomorrow is not None else None


@dataclass
class _PriceCache:
    """The prices of the days we know, and when a day may be requested again."""

    name: str
    fetch: Callable[[date], Awaitable[dict[PriceType, EnergyPrices]]]
    prices: dict[date, dict[PriceType, EnergyPrices]] = field(default_factory=dict)
    next_fetch: dict[date, datetime] = field(default_factory=dict)

    def is_due(self, day: date, now: datetime) -> bool:
        """Return if the prices of a day should be requested."""
        return day not in self.next_fetch or now >= self.next_fetch[day]

    def forget_before(self, today: date) -> None:
        """Forget the days that are over."""
        self.prices = {day: p for day, p in self.prices.items() if day >= today}
        self.next_fetch = {day: t for day, t in self.next_fetch.items() if day >= today}


class EnergyZeroDataUpdateCoordinator(DataUpdateCoordinator[EnergyZeroData]):
    """Class to manage fetching EnergyZero data from single endpoint."""

    config_entry: EnergyZeroConfigEntry

    def __init__(self, hass: HomeAssistant, entry: EnergyZeroConfigEntry) -> None:
        """Initialize global EnergyZero data updater."""
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
            config_entry=entry,
        )

        interval = entry.options.get(
            CONF_ELECTRICITY_PRICE_INTERVAL, DEFAULT_ELECTRICITY_PRICE_INTERVAL
        )
        self.electricity_interval = ELECTRICITY_INTERVALS[interval]
        self.electricity_price_step = timedelta(
            minutes=15 if interval == "quarter_hourly" else 60
        )
        self.energyzero = EnergyZero(session=async_get_clientsession(hass))
        self._electricity = _PriceCache(
            "electricity", self._async_get_electricity_prices
        )
        self._gas = _PriceCache("gas", self._async_get_gas_prices)

    async def _async_get_electricity_prices(
        self, day: date
    ) -> dict[PriceType, EnergyPrices]:
        """Fetch both electricity price streams in a single request."""
        return await self.energyzero.get_electricity_prices(
            start_date=day,
            end_date=day,
            interval=self.electricity_interval,
            price_type=(PriceType.MARKET_WITH_VAT, PriceType.ALL_IN),
            local_tz=ZoneInfo(self.hass.config.time_zone),
        )

    async def _async_get_gas_prices(self, day: date) -> dict[PriceType, EnergyPrices]:
        """Fetch both gas price streams in a single request."""
        return await self.energyzero.get_gas_prices(
            start_date=day,
            end_date=day,
            price_type=(PriceType.MARKET_WITH_VAT, PriceType.ALL_IN),
            local_tz=ZoneInfo(self.hass.config.time_zone),
        )

    async def _async_refresh_prices(
        self,
        cache: _PriceCache,
        day: date,
        now: datetime,
        *,
        required: bool = False,
    ) -> None:
        """Request the prices of a day if missing or due; keep known prices on failure."""
        missing = day not in cache.prices
        if not (required and missing) and not cache.is_due(day, now):
            return

        try:
            cache.prices[day] = await cache.fetch(day)
        except EnergyZeroNoDataError as err:
            cache.next_fetch[day] = now + RETRY_INTERVAL
            if required and missing:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="no_data",
                    translation_placeholders={"date": str(day)},
                ) from err
            LOGGER.debug("No %s prices for %s", cache.name, day)
        except EnergyZeroConnectionError as err:
            cache.next_fetch[day] = now + RETRY_INTERVAL
            if required and missing:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="connection_error"
                ) from err
            LOGGER.debug("Error fetching %s prices for %s: %s", cache.name, day, err)
        else:
            cache.next_fetch[day] = now + REFRESH_INTERVAL

    def _gas_prices(
        self, price_type: PriceType, today: date, yesterday: date
    ) -> EnergyPrices | None:
        """Return the gas prices of today, with the gas day that started yesterday."""
        if (prices := self._gas.prices.get(today, {}).get(price_type)) is None:
            return None
        if (previous := self._gas.prices.get(yesterday, {}).get(price_type)) is None:
            return prices
        return EnergyPrices(
            prices={**previous.prices, **prices.prices},
            average_price=prices.average_price,
            raw_blocks=[*previous.raw_blocks, *prices.raw_blocks],
        )

    @override
    async def _async_update_data(self) -> EnergyZeroData:
        """Fetch data from EnergyZero when needed, otherwise reuse what we have."""
        now = dt_util.now()
        today = now.date()
        tomorrow = today + timedelta(days=1)
        yesterday = today - timedelta(days=1)
        self._electricity.forget_before(yesterday)
        self._gas.forget_before(yesterday)

        await self._async_refresh_prices(self._electricity, today, now, required=True)
        await self._async_refresh_prices(self._gas, today, now)
        if now.hour >= TOMORROW_PRICES_HOUR:
            await self._async_refresh_prices(self._electricity, tomorrow, now)

        # A gas price applies from 06:00 until 06:00 the next day: until then the
        # price of today's response may not cover the current time yet.
        if (
            yesterday not in self._gas.prices
            and (gas_today := self._gas.prices.get(today))
            and gas_today[PriceType.MARKET_WITH_VAT].price_at_time(dt_util.utcnow())
            is None
        ):
            await self._async_refresh_prices(self._gas, yesterday, now)

        electricity_today = self._electricity.prices[today]
        electricity_tomorrow = self._electricity.prices.get(tomorrow, {})
        return EnergyZeroData(
            electricity_market_today=electricity_today[PriceType.MARKET_WITH_VAT],
            electricity_market_tomorrow=electricity_tomorrow.get(
                PriceType.MARKET_WITH_VAT
            ),
            electricity_all_in_today=electricity_today[PriceType.ALL_IN],
            electricity_all_in_tomorrow=electricity_tomorrow.get(PriceType.ALL_IN),
            gas_today=self._gas_prices(PriceType.MARKET_WITH_VAT, today, yesterday),
            gas_all_in_today=self._gas_prices(PriceType.ALL_IN, today, yesterday),
            electricity_price_step=self.electricity_price_step,
        )

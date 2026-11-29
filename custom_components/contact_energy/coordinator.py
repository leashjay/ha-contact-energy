"""Fetches Contact Energy usage and writes it to long-term statistics."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CannotConnect, ContactEnergyClient, InvalidAuth, NoAccount
from .const import (
    CONF_ENABLE_GAS,
    CONF_GAS_PRICE_PER_KWH,
    CONF_USAGE_DAYS,
    DEFAULT_USAGE_DAYS,
    DOLLAR_STATISTIC_ID,
    DOMAIN,
    GAS_DOLLAR_STATISTIC_ID,
    GAS_KWH_STATISTIC_ID,
    GAS_LOOKBACK_MONTHS,
    KWH_STATISTIC_ID,
    MAX_USAGE_DAYS,
    OFFPEAK_KWH_STATISTIC_ID,
    RECENT_DAYS,
    UPDATE_INTERVAL,
)
from .statistics import (
    async_baseline_sums,
    async_publish,
    async_recorded_between,
    cumulative,
    currency_of,
    electricity_statistics,
    parse_gas_points,
    parse_hourly_points,
)

_LOGGER = logging.getLogger(__name__)

type ContactEnergyConfigEntry = ConfigEntry[ContactEnergyCoordinator]

# Spacing between per-day usage requests, so a long backfill (up to 365
# requests) doesn't burst the API.
REQUEST_SPACING_SECONDS = 0.2

PROGRESS_NOTIFY_EVERY_DAYS = 20
PROGRESS_NOTIFICATION_ID = f"{DOMAIN}_usage_backfill"

_ELECTRICITY_IDS = {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID, OFFPEAK_KWH_STATISTIC_ID}
_GAS_IDS = {GAS_KWH_STATISTIC_ID, GAS_DOLLAR_STATISTIC_ID}


def _option(entry: ConfigEntry, key: str, default: Any) -> Any:
    """Return an option, falling back to what was entered at setup, then default."""
    return entry.options.get(key, entry.data.get(key, default))


def usage_days_of(entry: ConfigEntry) -> int:
    """Return the configured days of history, clamped to 1..MAX_USAGE_DAYS."""
    try:
        days = int(_option(entry, CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS))
    except TypeError, ValueError:
        days = DEFAULT_USAGE_DAYS
    return max(1, min(MAX_USAGE_DAYS, days))


def gas_price_of(entry: ConfigEntry) -> float:
    """Return the configured gas price per kWh; 0 means don't track gas cost."""
    try:
        price = float(_option(entry, CONF_GAS_PRICE_PER_KWH, 0.0))
    except TypeError, ValueError:
        return 0.0
    return max(0.0, price)


class ContactEnergyCoordinator(DataUpdateCoordinator[None]):
    """Refreshes recent usage every few hours and loads older history once.

    It holds no data: everything goes to long-term statistics. The refresh
    and the backfill both rewrite the same statistics from a baseline they
    read first, so a lock makes sure only one runs at a time.
    """

    config_entry: ContactEnergyConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ContactEnergyConfigEntry,
        client: ContactEnergyClient,
    ) -> None:
        """Initialise the coordinator from the entry's options."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.client = client
        self.usage_days = usage_days_of(entry)
        self.enable_gas = bool(_option(entry, CONF_ENABLE_GAS, False))
        self.gas_price_per_kwh = gas_price_of(entry)
        self._write_lock = asyncio.Lock()

    async def _async_update_data(self) -> None:
        """Refresh the last few days of electricity, then gas."""
        async with self._write_lock:
            try:
                await self.hass.async_add_executor_job(self.client.ensure_signed_in)
                await self._async_refresh_electricity(min(self.usage_days, RECENT_DAYS))
                if self.enable_gas:
                    await self._async_refresh_gas_or_warn()
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(
                    "Contact Energy refused the email address or password"
                ) from err
            except CannotConnect as err:
                raise UpdateFailed(
                    "Contact Energy couldn't be reached or gave an unusable answer"
                ) from err
            except NoAccount as err:
                raise UpdateFailed(
                    "No Contact Energy account with a contract was found"
                ) from err

    async def async_backfill(self) -> None:
        """Load the configured days of history, unless they are already recorded.

        Every day is refetched when anything is missing: the running totals of
        later days depend on the earlier ones, so filling only the gap would
        leave them inconsistent. Failures are logged; the next start of the
        integration tries again.
        """
        if self.usage_days <= RECENT_DAYS:
            return
        async with self._write_lock:
            if await self._async_history_recorded():
                _LOGGER.debug("Usage history already recorded; nothing to load")
                return
            _LOGGER.debug("Loading %d days of usage history", self.usage_days)
            try:
                await self._async_refresh_electricity(
                    self.usage_days, show_progress=True
                )
            except InvalidAuth:
                _LOGGER.warning(
                    "Loading usage history stopped: Contact Energy refused the password"
                )
                self.config_entry.async_start_reauth(self.hass)
            except CannotConnect, NoAccount:
                _LOGGER.warning(
                    "Loading usage history failed; it will be tried again the next "
                    "time the integration starts"
                )
            finally:
                persistent_notification.async_dismiss(
                    self.hass, PROGRESS_NOTIFICATION_ID
                )

    async def _async_history_recorded(self) -> bool:
        """Return whether the days the backfill would load are already recorded.

        Checks the first day of the configured window and the day just before
        the window every refresh rewrites: if both have statistics, the days
        between were written by an earlier backfill or refresh.
        """
        today = dt_util.start_of_local_day()
        window_start = today - timedelta(days=self.usage_days)
        refresh_start = today - timedelta(days=RECENT_DAYS)
        for start in (window_start, refresh_start - timedelta(days=1)):
            if not await async_recorded_between(
                self.hass, KWH_STATISTIC_ID, start, start + timedelta(days=1)
            ):
                return False
        return True

    async def _async_refresh_electricity(
        self, days: int, *, show_progress: bool = False
    ) -> None:
        """Fetch `days` of hourly usage ending yesterday and rewrite those hours.

        Nothing is written unless every day was fetched, so a failure never
        leaves a gap in the running totals.
        """
        today = dt_util.start_of_local_day()
        window_start = today - timedelta(days=days)
        raw = []
        for i in range(days):
            if i > 0:
                await asyncio.sleep(REQUEST_SPACING_SECONDS)
            if show_progress and (i % PROGRESS_NOTIFY_EVERY_DAYS == 0 or i == days - 1):
                percent = round((i + 1) / days * 100)
                persistent_notification.async_create(
                    self.hass,
                    f"Fetched {i + 1} of {days} days ({percent}%).",
                    title="Contact Energy — loading usage history",
                    notification_id=PROGRESS_NOTIFICATION_ID,
                )
            day = (window_start + timedelta(days=i)).date()
            raw.extend(
                await self.hass.async_add_executor_job(
                    self.client.fetch_hourly_usage, day
                )
            )

        points = parse_hourly_points(raw)
        baselines = await async_baseline_sums(self.hass, _ELECTRICITY_IDS, window_start)
        kwh, dollars, offpeak = electricity_statistics(points, baselines)
        kwh_unit = UnitOfEnergy.KILO_WATT_HOUR
        async_publish(
            self.hass, KWH_STATISTIC_ID, "Electricity Usage", kwh_unit, "energy", kwh
        )
        async_publish(
            self.hass,
            DOLLAR_STATISTIC_ID,
            "Electricity Cost",
            currency_of(points),
            None,
            dollars,
        )
        async_publish(
            self.hass,
            OFFPEAK_KWH_STATISTIC_ID,
            "Special Rates",
            kwh_unit,
            "energy",
            offpeak,
        )

    async def _async_refresh_gas_or_warn(self) -> None:
        """Refresh gas, logging a failure instead of failing the whole update.

        Electricity has already been written by then, and a gas problem must
        not stop the integration loading at startup. A refused password still
        propagates, so Home Assistant asks the user to sign in again.
        """
        try:
            await self._async_refresh_gas()
        except CannotConnect, NoAccount:
            _LOGGER.warning(
                "Couldn't fetch gas usage; it will be tried again at the next update"
            )

    async def _async_refresh_gas(self) -> None:
        """Rewrite the last 24 months of gas usage, and its cost if a price is set."""
        session = self.client.session
        if session is None or session.gas_contract is None:
            _LOGGER.debug("No gas contract found on this account; skipping gas")
            return
        today = dt_util.start_of_local_day()
        window_start = today - timedelta(days=30 * GAS_LOOKBACK_MONTHS)
        raw = await self.hass.async_add_executor_job(
            self.client.fetch_gas_usage, window_start.date(), today.date()
        )
        if not raw:
            return
        points = parse_gas_points(raw)
        baselines = await async_baseline_sums(self.hass, _GAS_IDS, window_start)
        async_publish(
            self.hass,
            GAS_KWH_STATISTIC_ID,
            "Gas Usage",
            UnitOfEnergy.KILO_WATT_HOUR,
            "energy",
            cumulative(
                ((p.start, p.kwh) for p in points), baselines[GAS_KWH_STATISTIC_ID]
            ),
        )
        if self.gas_price_per_kwh > 0:
            price = self.gas_price_per_kwh
            async_publish(
                self.hass,
                GAS_DOLLAR_STATISTIC_ID,
                "Gas Cost",
                currency_of(points),
                None,
                cumulative(
                    ((p.start, p.kwh * price) for p in points),
                    baselines[GAS_DOLLAR_STATISTIC_ID],
                ),
            )

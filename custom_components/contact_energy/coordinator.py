"""Fetches Contact Energy usage and writes it to long-term statistics."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CannotConnect,
    ContactEnergyClient,
    ContactEnergyError,
    InvalidAuth,
    NoAccount,
)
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
    HourlyPoint,
    async_baseline_sums,
    async_last_recorded_before,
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

# Contact Energy only supplies New Zealand. Its days, and the times on its
# usage points, are New Zealand time whatever Home Assistant's time zone is.
CONTACT_TIME_ZONE = ZoneInfo("Pacific/Auckland")

# A refresh normally continues from the hour just before its window. If the
# newest recorded hour is older than this (e.g. Contact was unreachable for
# days while Home Assistant ran), the refresh reaches back to fill the gap.
GAP_TOLERANCE = timedelta(days=1)

# The backfill counts the history as recorded if any hour in this many days
# at the start of the window is: a single day can have no usage at all.
BACKFILL_CHECK_DAYS = 7

_ELECTRICITY_IDS = {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID, OFFPEAK_KWH_STATISTIC_ID}
_GAS_IDS = {GAS_KWH_STATISTIC_ID, GAS_DOLLAR_STATISTIC_ID}


def contact_today() -> date:
    """Return today's date in New Zealand."""
    return dt_util.now(CONTACT_TIME_ZONE).date()


def contact_midnight(day: date) -> datetime:
    """Return the start of a New Zealand day."""
    return datetime.combine(day, time(), CONTACT_TIME_ZONE)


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
                await self._async_refresh_electricity(
                    await self._async_days_to_refresh()
                )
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

        If the start of the window isn't recorded, every day is refetched: the
        running totals of later days depend on the earlier ones. If a day
        fails, the days before it are kept and the failure is logged; the
        next scheduled refresh fetches the days after them (see
        _async_days_to_refresh).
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
                    "Loading usage history stopped at a failed request; the missing "
                    "days will be fetched again later"
                )
            finally:
                persistent_notification.async_dismiss(
                    self.hass, PROGRESS_NOTIFICATION_ID
                )

    async def _async_history_recorded(self) -> bool:
        """Return whether the start of the configured window is already recorded.

        Recent gaps are filled by the scheduled refresh (see
        _async_days_to_refresh), so only the oldest days need checking. Any
        hour in the first few days counts, as a day can have no usage.
        """
        window_start = contact_midnight(
            contact_today() - timedelta(days=self.usage_days)
        )
        return await async_recorded_between(
            self.hass,
            KWH_STATISTIC_ID,
            window_start,
            window_start + timedelta(days=BACKFILL_CHECK_DAYS),
        )

    async def _async_days_to_refresh(self) -> int:
        """Return how many days the scheduled refresh fetches.

        Normally the last 7 (or fewer if fewer are configured). If the newest
        hour recorded before them is more than a day older, the refresh also
        fetches the days since then, up to the configured days of history, so
        an outage doesn't leave a gap. With nothing recorded at all, the
        backfill loads the history instead.
        """
        days = min(self.usage_days, RECENT_DAYS)
        if self.usage_days <= days:
            return days
        today = contact_today()
        window_start = contact_midnight(today - timedelta(days=days))
        last = await async_last_recorded_before(
            self.hass, KWH_STATISTIC_ID, window_start
        )
        if last is None or window_start - last <= GAP_TOLERANCE:
            return days
        last_day = last.astimezone(CONTACT_TIME_ZONE).date()
        _LOGGER.info("Usage since %s is missing; fetching it again", last_day)
        return min(self.usage_days, (today - last_day).days)

    async def _async_refresh_electricity(
        self, days: int, *, show_progress: bool = False
    ) -> None:
        """Fetch `days` of hourly usage ending yesterday and rewrite those hours.

        If a day fails, the days before it are still written and the error is
        raised; nothing after a failed day is written, so the running totals
        never skip a day.
        """
        first_day = contact_today() - timedelta(days=days)
        raw: list[dict[str, Any]] = []
        failure: ContactEnergyError | None = None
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
            try:
                raw.extend(
                    await self.hass.async_add_executor_job(
                        self.client.fetch_hourly_usage, first_day + timedelta(days=i)
                    )
                )
            except ContactEnergyError as err:
                failure = err
                break

        if points := parse_hourly_points(raw):
            await self._async_write_electricity(points)
        if failure is not None:
            raise failure

    async def _async_write_electricity(self, points: list[HourlyPoint]) -> None:
        """Rewrite the hours from the earliest point on, continuing the totals.

        The totals continue from what was recorded before the earliest point
        actually written, not from a computed window start: points carry their
        own times, and a window start that falls after the first point would
        count those hours twice.
        """
        points = sorted(points, key=lambda p: p.start)
        baselines = await async_baseline_sums(
            self.hass, _ELECTRICITY_IDS, points[0].start
        )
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
        today = contact_today()
        raw = await self.hass.async_add_executor_job(
            self.client.fetch_gas_usage,
            today - timedelta(days=30 * GAS_LOOKBACK_MONTHS),
            today,
        )
        points = parse_gas_points(raw)
        if not points:
            return
        # Contact can return the whole month containing the first day asked
        # for, dated before it: continue from the total before that point.
        baselines = await async_baseline_sums(self.hass, _GAS_IDS, points[0].start)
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

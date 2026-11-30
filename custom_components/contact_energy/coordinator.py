"""Fetches Contact Energy usage and writes it to long-term statistics."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import logging
import math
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
    BillDetails,
    CannotConnect,
    ContactEnergyClient,
    ContactEnergyError,
    InvalidAuth,
    NoAccount,
)
from .const import (
    CONF_ENABLE_GAS,
    CONF_GAS_PRICES,
    CONF_OFFPEAK_RATE,
    CONF_PEAK_RATE,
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
    async_recorded_days,
    cumulative,
    currency_of,
    electricity_statistics,
    offpeak_hours_of,
    parse_gas_points,
    parse_hourly_points,
)

_LOGGER = logging.getLogger(__name__)

type ContactEnergyConfigEntry = ConfigEntry[ContactEnergyCoordinator]


@dataclass(frozen=True, slots=True)
class ContactEnergyData:
    """What the sensors show; the usage itself goes to long-term statistics."""

    # The last bill details read, kept when a later fetch fails.
    bill: BillDetails | None = None
    # Hours of the day (New Zealand time, 0-23) that recent usage shows as
    # wholly off-peak.
    offpeak_hours: frozenset[int] = field(default_factory=frozenset)
    # Days with hourly electricity recorded in the last HISTORY_WINDOW_DAYS.
    history_days: int = 0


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

# Most days a refresh fetches to fill a gap; following refreshes fetch the
# rest. Keeps one update from making hundreds of requests.
MAX_GAP_DAYS_PER_REFRESH = 31

# A run stops once this many of its first requests have all failed: Contact
# is probably down, so there's no point walking up to a year of days.
MAX_FAILURES_BEFORE_STOPPING = 3

# Recent usage, in days, that the off-peak hours of the day are read from.
OFFPEAK_LOOKBACK_DAYS = 14

# The window "History stored" counts recorded days in.
HISTORY_WINDOW_DAYS = MAX_USAGE_DAYS + 30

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


type GasPrices = list[tuple[date, float]]


def gas_prices_of(entry: ConfigEntry) -> GasPrices:
    """Return the gas price schedule as (from, price per kWh), oldest first.

    Unreadable or negative entries are left out. An empty schedule means
    gas cost isn't tracked.
    """
    raw = entry.options.get(CONF_GAS_PRICES)
    schedule: GasPrices = []
    for item in raw if isinstance(raw, list) else []:
        try:
            start = date.fromisoformat(item["from"])
            price = float(item["price"])
        except KeyError, TypeError, ValueError:
            continue
        if math.isfinite(price) and price >= 0:
            schedule.append((start, price))
    schedule.sort()
    return schedule


def gas_price_on(schedule: GasPrices, day: date) -> float | None:
    """Return the price in effect on a day: the latest entry from that day or before."""
    price = None
    for start, entry_price in schedule:
        if start > day:
            break
        price = entry_price
    return price


def rate_override_of(entry: ConfigEntry, key: str) -> float | None:
    """Return a rate override (NZD per kWh), or None to use the bill's rate."""
    try:
        rate = float(entry.options[key])
    except KeyError, TypeError, ValueError:
        return None
    return rate if math.isfinite(rate) and rate >= 0 else None


class ContactEnergyCoordinator(DataUpdateCoordinator[ContactEnergyData]):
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
        self.gas_prices = gas_prices_of(entry)
        self.peak_rate_override = rate_override_of(entry, CONF_PEAK_RATE)
        self.offpeak_rate_override = rate_override_of(entry, CONF_OFFPEAK_RATE)
        self.data = ContactEnergyData()
        self._write_lock = asyncio.Lock()
        # Gap filling stays off for the refresh made during setup, so setup
        # never waits on a long fetch; async_load_history turns it on.
        self._fill_gaps = False
        # Whether the last refresh stopped short of yesterday to cap its size.
        self._gap_remaining = False
        self._offpeak_hours: frozenset[int] = frozenset()
        # Days written since the last update started, which the recorder may
        # not have committed yet when "History stored" is counted.
        self._written_days: set[date] = set()

    async def _async_update_data(self) -> ContactEnergyData:
        """Refresh the last few days of electricity, then gas, then the bill."""
        async with self._write_lock:
            self._written_days = set()
            try:
                await self.hass.async_add_executor_job(self.client.ensure_signed_in)
                await self._async_refresh_electricity(
                    *await self._async_days_to_refresh()
                )
                if self.enable_gas:
                    await self._async_refresh_gas_or_warn()
                return ContactEnergyData(
                    bill=await self._async_fetch_bill_or_keep(),
                    offpeak_hours=self._offpeak_hours,
                    history_days=await self._async_history_days(),
                )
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

    async def async_load_history(self) -> None:
        """Run after setup, in the background: load or catch up on history.

        Loads the configured history if it isn't recorded. Otherwise, or if
        that stopped part way, refreshes with gap filling on, repeating while
        each refresh catches up on a gap, so missing days are fetched now
        rather than over the next few scheduled updates.
        """
        self._fill_gaps = True
        if await self.async_backfill() or await self._async_gap_start() is None:
            return
        for _ in range(MAX_USAGE_DAYS // MAX_GAP_DAYS_PER_REFRESH + 1):
            await self.async_refresh()
            if not (self.last_update_success and self._gap_remaining):
                return

    async def async_backfill(self) -> bool:
        """Load the configured days of history, unless they are already recorded.

        If the start of the window isn't recorded, every day is refetched: the
        running totals of later days depend on the earlier ones. If a day
        fails, the days before it are kept and the failure is logged.

        Returns True when nothing more is needed: the history was loaded in
        full, there is none to load, or Contact refused the password (Home
        Assistant then asks the user to sign in again). False when it is
        already recorded or loading stopped part way, so a refresh should
        catch up on any gap.
        """
        if self.usage_days <= RECENT_DAYS:
            return True
        async with self._write_lock:
            if await self._async_history_recorded():
                _LOGGER.debug("Usage history already recorded; nothing to load")
                return False
            _LOGGER.debug("Loading %d days of usage history", self.usage_days)
            today = contact_today()
            try:
                await self._async_refresh_electricity(
                    today - timedelta(days=self.usage_days),
                    self.usage_days,
                    show_progress=True,
                )
            except InvalidAuth:
                _LOGGER.warning(
                    "Loading usage history stopped: Contact Energy refused the password"
                )
                self.config_entry.async_start_reauth(self.hass)
                return True
            except CannotConnect, NoAccount:
                _LOGGER.warning(
                    "Loading usage history stopped at a failed request; the missing "
                    "days will be fetched again later"
                )
                return False
            finally:
                persistent_notification.async_dismiss(
                    self.hass, PROGRESS_NOTIFICATION_ID
                )
            return True

    async def _async_history_recorded(self) -> bool:
        """Return whether the start of the configured window is already recorded.

        Recent gaps are filled by the scheduled refresh (see
        _async_days_to_refresh), so only the oldest days need checking. Any
        hour in the first few days counts, as a day can have no usage.
        """
        today = contact_today()
        window_start = contact_midnight(today - timedelta(days=self.usage_days))
        # Stop before the days every refresh writes, or a short window would
        # count the refresh's own days as the history being recorded.
        check_end = min(
            window_start + timedelta(days=BACKFILL_CHECK_DAYS),
            contact_midnight(today - timedelta(days=RECENT_DAYS)),
        )
        return await async_recorded_between(
            self.hass, KWH_STATISTIC_ID, window_start, check_end
        )

    async def _async_days_to_refresh(self) -> tuple[date, int]:
        """Return the first day and number of days the scheduled refresh fetches.

        Normally the last 7 days (or fewer if fewer are configured). With gap
        filling on, if the newest hour recorded before them is more than a
        day older, the refresh starts from that hour's day instead, up to the
        configured days of history, so an outage doesn't leave a gap. It
        fetches at most MAX_GAP_DAYS_PER_REFRESH days then; the next refresh
        carries on. With nothing recorded at all, the backfill loads the
        history instead.
        """
        today = contact_today()
        days = min(self.usage_days, RECENT_DAYS)
        self._gap_remaining = False
        if not self._fill_gaps or (first_day := await self._async_gap_start()) is None:
            return today - timedelta(days=days), days
        days = (today - first_day).days
        if days > MAX_GAP_DAYS_PER_REFRESH:
            days = MAX_GAP_DAYS_PER_REFRESH
            self._gap_remaining = True
        _LOGGER.info(
            "Usage since %s is missing; fetching %d days of it", first_day, days
        )
        return first_day, days

    async def _async_gap_start(self) -> date | None:
        """Return the day to refetch from if days before the usual refresh are missing.

        That is the day of the newest recorded hour, when it is more than a
        day older than the usual refresh window, but no earlier than the
        configured days of history. None when nothing is missing, or nothing
        is recorded at all (the backfill loads the history then).
        """
        today = contact_today()
        if self.usage_days <= RECENT_DAYS:
            return None
        window_start = contact_midnight(today - timedelta(days=RECENT_DAYS))
        last = await async_last_recorded_before(
            self.hass, KWH_STATISTIC_ID, window_start
        )
        if last is None or window_start - last <= GAP_TOLERANCE:
            return None
        return max(
            last.astimezone(CONTACT_TIME_ZONE).date(),
            today - timedelta(days=self.usage_days),
        )

    async def _async_refresh_electricity(
        self, first_day: date, days: int, *, show_progress: bool = False
    ) -> None:
        """Fetch `days` days of hourly usage from first_day and rewrite those hours.

        A day that fails stops the run, and the error is raised; nothing is
        skipped, so a day that keeps failing holds up the days after it
        rather than leaving a hole. The days before it are written only if
        nothing is recorded from the failed day on: otherwise the later,
        already recorded totals would no longer follow on from them. The one
        exception is days at the very start of a new account's history
        (nothing recorded before this run): those that fail before any day
        succeeds are skipped. If the first few requests all fail, Contact is
        probably down and the run stops there.
        """
        raw: list[dict[str, Any]] = []
        fetched_a_day = False
        skipped: list[date] = []
        failure: ContactEnergyError | None = None
        failed_day: date | None = None
        history_starts_here: bool | None = None
        last_day = first_day + timedelta(days=days - 1)
        for i in range(days):
            day = first_day + timedelta(days=i)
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
                day_raw = await self.hass.async_add_executor_job(
                    self.client.fetch_hourly_usage, day, last_day
                )
            except InvalidAuth as err:
                failure, failed_day = err, day
                break
            except ContactEnergyError as err:
                if not fetched_a_day and i + 1 < MAX_FAILURES_BEFORE_STOPPING:
                    if history_starts_here is None:
                        history_starts_here = (
                            await async_last_recorded_before(
                                self.hass, KWH_STATISTIC_ID, contact_midnight(first_day)
                            )
                            is None
                        )
                    if history_starts_here:
                        skipped.append(day)
                        failure = err
                        continue
                _LOGGER.warning(
                    "Couldn't fetch usage for %s; it and the days after it will be "
                    "tried again at the next update",
                    day,
                )
                failure, failed_day = err, day
                break
            fetched_a_day = True
            failure = None
            raw.extend(day_raw)

        if skipped and fetched_a_day:
            _LOGGER.warning(
                "Contact Energy didn't return usage for %d day(s) from %s, before "
                "the first day it did; skipped them",
                len(skipped),
                skipped[0],
            )
        points = parse_hourly_points(raw)
        if points and (
            failed_day is None or not await self._async_recorded_from(failed_day)
        ):
            await self._async_write_electricity(points)
        if failure is not None:
            raise failure

    async def _async_recorded_from(self, day: date) -> bool:
        """Return whether any electricity hour from the start of `day` on is recorded."""
        return await async_recorded_between(
            self.hass,
            KWH_STATISTIC_ID,
            contact_midnight(day),
            contact_midnight(contact_today() + timedelta(days=2)),
        )

    async def _async_write_electricity(self, points: list[HourlyPoint]) -> None:
        """Rewrite the hours from the earliest point on, continuing the totals.

        The totals continue from what was recorded before the earliest point
        actually written, not from a computed window start: points carry their
        own times, and a window start that falls after the first point would
        count those hours twice.
        """
        points = sorted(points, key=lambda p: p.start)
        self._note_written(points)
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
        """Rewrite the last 24 months of gas usage, and its cost if prices are set.

        Each month is costed at the price in effect on its first day, so
        rewriting older months keeps the price that applied then. A month
        before the first price costs nothing: it is still written, so a
        removed price doesn't leave its old running totals behind. With no
        prices at all, the cost is written as 0 only if some was recorded
        (the last price was removed); otherwise it isn't written.
        """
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
        if self.gas_prices or await async_recorded_between(
            self.hass,
            GAS_DOLLAR_STATISTIC_ID,
            points[0].start,
            contact_midnight(today + timedelta(days=1)),
        ):
            async_publish(
                self.hass,
                GAS_DOLLAR_STATISTIC_ID,
                "Gas Cost",
                currency_of(points),
                None,
                cumulative(
                    ((p.start, p.kwh * self._gas_price_at(p.start)) for p in points),
                    baselines[GAS_DOLLAR_STATISTIC_ID],
                ),
            )

    def _gas_price_at(self, start: datetime) -> float:
        """Return the gas price for a point starting at `start`; 0 before any price.

        The day is the one Contact dated the point with, in the offset it
        gave: a month dated 1 July is July's, even if the offset doesn't match
        New Zealand's time of year.
        """
        return gas_price_on(self.gas_prices, start.date()) or 0.0

    def _note_written(self, points: list[HourlyPoint]) -> None:
        """Note the days written, and the off-peak hours in the recent ones."""
        self._written_days.update(
            p.start.astimezone(CONTACT_TIME_ZONE).date() for p in points
        )
        recent_start = contact_midnight(
            contact_today() - timedelta(days=OFFPEAK_LOOKBACK_DAYS)
        )
        if recent := [p for p in points if p.start >= recent_start]:
            self._offpeak_hours = offpeak_hours_of(recent, CONTACT_TIME_ZONE)

    async def _async_fetch_bill_or_keep(self) -> BillDetails | None:
        """Return the current bill details, or the last ones if they can't be fetched.

        The bill only feeds the rate and bill sensors: no failure here,
        including a refused password, may fail the usage update.
        """
        try:
            return await self.hass.async_add_executor_job(
                self.client.fetch_bill_details
            )
        except NoAccount:
            _LOGGER.debug("No business partner id for this login; skipping the bill")
        except Exception as err:  # noqa: BLE001
            # Only the type: the bill's contents never reach the log.
            _LOGGER.warning(
                "Couldn't fetch the bill details (%s); keeping the last ones",
                type(err).__name__,
            )
        return self.data.bill

    async def _async_history_days(self) -> int:
        """Return how many days have hourly electricity recorded in the window."""
        today = contact_today()
        start = contact_midnight(today - timedelta(days=HISTORY_WINDOW_DAYS))
        recorded = await async_recorded_days(
            self.hass,
            KWH_STATISTIC_ID,
            start,
            contact_midnight(today + timedelta(days=1)),
            CONTACT_TIME_ZONE,
        )
        window_start = start.date()
        return len(recorded | {d for d in self._written_days if d >= window_start})

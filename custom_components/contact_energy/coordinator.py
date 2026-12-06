"""Fetches Contact Energy usage and writes it to long-term statistics."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import hashlib
from datetime import date, datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.components.recorder.models import StatisticData
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    has_usage_data,
    BillDetails,
    CannotConnect,
    ContactEnergyClient,
    ContactEnergyError,
    InvalidAuth,
    NoAccount,
)
from .const import (
    CONF_ACCOUNT_HASH,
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
    UPDATE_INTERVAL,
)
from .history import HistoryMixin
from .nz_time import CONTACT_TIME_ZONE, contact_midnight, contact_today
from .statistics import (
    HourlyPoint,
    async_baseline_sums,
    async_last_recorded_before,
    async_publish,
    async_recorded_between,
    async_days_with_usage,
    async_recorded_rows,
    cumulative,
    currency_of,
    electricity_statistics,
    kept_change_caps,
    kept_changes,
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

# A run stops once this many of its first requests have all failed: Contact
# is probably down, so there's no point walking up to a year of days.
MAX_FAILURES_BEFORE_STOPPING = 3

# Recent usage, in days, that the off-peak hours of the day are read from.
OFFPEAK_LOOKBACK_DAYS = 14

# How often the bill is read: it changes once a billing period.
BILL_INTERVAL = timedelta(hours=23)
# How soon a bill that couldn't be read is tried again.
BILL_RETRY_INTERVAL = timedelta(hours=1)

# The window "History stored" counts recorded days in.
HISTORY_WINDOW_DAYS = MAX_USAGE_DAYS + 30

_ELECTRICITY_IDS = {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID, OFFPEAK_KWH_STATISTIC_ID}
_GAS_IDS = {GAS_KWH_STATISTIC_ID, GAS_DOLLAR_STATISTIC_ID}


def account_hash(entry_id: str, account_id: str) -> str:
    """Return the hash of the Contact account ID stored in the entry's data."""
    return hashlib.sha256(f"{entry_id}:{account_id}".encode()).hexdigest()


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


class ContactEnergyCoordinator(HistoryMixin, DataUpdateCoordinator[ContactEnergyData]):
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
        self._init_history()
        # Whether the last gas refresh failed.
        self.gas_unavailable = False
        self._offpeak_hours: frozenset[int] = frozenset()
        self._next_bill_fetch: datetime | None = None
        # Whether the last bill fetch failed.
        self._bill_unavailable = False
        # Days written since the last update started, which the recorder may
        # not have committed yet when "History stored" is counted.
        self._written_days: set[date] = set()

    async def _async_update_data(self) -> ContactEnergyData:
        """Refresh the last few days of electricity, then gas, then the bill."""
        async with self._write_lock:
            self._written_days = set()
            signed_in = False
            try:
                session = await self.hass.async_add_executor_job(
                    self.client.ensure_signed_in
                )
                self._store_account_hash(session.account_id)
                signed_in = True
                await self._async_refresh_electricity(
                    *await self._async_days_to_refresh()
                )
                if self.enable_gas:
                    await self._async_refresh_gas_or_warn()
                self._retry_backfill_if_pending()
                return ContactEnergyData(
                    bill=await self._async_fetch_bill_or_keep(),
                    offpeak_hours=self._offpeak_hours,
                    history_days=await self._async_history_days(),
                )
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from err
            except CannotConnect as err:
                await self._async_keep_bill_current(signed_in)
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="cannot_connect"
                ) from err
            except NoAccount as err:
                await self._async_keep_bill_current(signed_in)
                raise ConfigEntryError(
                    translation_domain=DOMAIN, translation_key="no_account"
                ) from err

    def _store_account_hash(self, account_id: str) -> None:
        """Save which Contact account the entry signs in to, if not saved yet."""
        entry = self.config_entry
        if CONF_ACCOUNT_HASH not in entry.data:
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_ACCOUNT_HASH: account_hash(entry.entry_id, account_id),
                },
            )

    async def _async_refresh_electricity(
        self,
        first_day: date,
        days: int,
        *,
        progress: tuple[str, str] | None = None,
        rebuild: bool = False,
    ) -> bool:
        """Fetch `days` days of hourly usage from first_day and rewrite those hours.

        A day that fails stops the run, and the error is raised; nothing is
        skipped, so a day that keeps failing holds up the days after it
        rather than leaving a hole. The days before it are written only if
        nothing is recorded from the failed day on: otherwise they would
        leave a hole before the recorded days that no later run looks for.
        The one exception is days at the very start of a new account's
        history (nothing recorded before this run): those that fail before
        any day succeeds are skipped. After a few such failures a binary
        search finds the first day Contact answers for, and the run carries
        on from there; if none answers, Contact is probably down and the
        run stops.

        Every hour from the first fetched day's midnight is rewritten; a day
        Contact returns nothing for keeps its recorded usage (see
        _async_write_electricity). A rebuild writes nothing unless every day
        after any skipped leading days is fetched. progress is the
        notification ID and title to show progress under, if any. Returns
        whether anything was written.
        """
        self._failed_day = None
        self._failed_before_any_day = False
        self._kept_days = []
        self._implausible_hours = 0
        self._last_data_day = None
        raw: list[dict[str, Any]] = []
        fetched: list[date] = []
        empty_days: set[date] = set()
        fetched_a_day = False
        skipped: list[date] = []
        failure: ContactEnergyError | None = None
        failed_day: date | None = None
        history_starts_here: bool | None = None
        last_day = first_day + timedelta(days=days - 1)
        # Days kept from an earlier run's range request may be out of date.
        await self.hass.async_add_executor_job(self.client.forget_range)
        i = 0
        while i < days:
            day = first_day + timedelta(days=i)
            if i > 0:
                await asyncio.sleep(REQUEST_SPACING_SECONDS)
            if progress:
                self._show_progress(progress, i, days)
            try:
                day_raw = await self.hass.async_add_executor_job(
                    self.client.fetch_hourly_usage, day, last_day
                )
            except InvalidAuth as err:
                failure, failed_day = err, day
                break
            except ContactEnergyError as err:
                if not fetched_a_day:
                    if history_starts_here is None:
                        history_starts_here = (
                            await async_last_recorded_before(
                                self.hass, KWH_STATISTIC_ID, contact_midnight(first_day)
                            )
                            is None
                        )
                    if history_starts_here and i + 1 < MAX_FAILURES_BEFORE_STOPPING:
                        skipped.append(day)
                        failure = err
                        i += 1
                        continue
                    try:
                        found = (
                            await self._async_first_answered_day(
                                day + timedelta(days=1),
                                first_day + timedelta(days=days - 1),
                            )
                            if history_starts_here
                            else None
                        )
                    except InvalidAuth as auth_err:
                        failure, failed_day = auth_err, day
                        break
                    if found:
                        skipped.extend(
                            day + timedelta(days=n) for n in range((found - day).days)
                        )
                        failure = err
                        i = (found - first_day).days
                        continue
                _LOGGER.debug(
                    "Couldn't fetch usage for %s; it and the days after it will be "
                    "tried again at the next update",
                    day,
                )
                failure, failed_day = err, day
                break
            fetched_a_day = True
            failure = None
            raw.extend(day_raw)
            fetched.append(day)
            if not has_usage_data(day_raw):
                empty_days.add(day)
            self._fetched_stuck_day(day)
            i += 1

        if skipped and fetched_a_day:
            _LOGGER.warning(
                "Contact Energy didn't return usage for %d day(s) from %s, before "
                "the first day it did; skipped them",
                len(skipped),
                skipped[0],
            )
        self._failed_day = failed_day
        self._failed_before_any_day = failed_day is not None and not fetched_a_day
        self._track_stuck_day(
            first_day, failed_day, failure, fetched_a_day=fetched_a_day, rebuild=rebuild
        )
        points = parse_hourly_points(raw)
        written = False
        if points and (
            failure is None
            if rebuild
            else failed_day is None or not await self._async_recorded_from(failed_day)
        ):
            await self._async_write_electricity(points, fetched, empty_days)
            written = True
        if failure is not None:
            raise failure
        return written

    async def _async_recorded_from(self, day: date) -> bool:
        """Return whether any electricity hour from the start of `day` on is recorded."""
        return await async_recorded_between(
            self.hass,
            KWH_STATISTIC_ID,
            contact_midnight(day),
            contact_midnight(contact_today() + timedelta(days=2)),
        )

    async def _async_first_answered_day(self, low: date, high: date) -> date | None:
        """Return the first day from low to high that Contact answers for, if any.

        For a new account whose first days keep failing: days before the
        account started fail and later ones don't, so a binary search finds
        where its history starts in a few requests instead of one per day.
        None if even the last day fails (Contact is probably down then).
        """
        found = None
        while low <= high:
            middle = low + timedelta(days=(high - low).days // 2)
            await asyncio.sleep(REQUEST_SPACING_SECONDS)
            try:
                await self.hass.async_add_executor_job(
                    self.client.fetch_hourly_usage, middle
                )
            except InvalidAuth:
                raise
            except ContactEnergyError:
                low = middle + timedelta(days=1)
            else:
                found, high = middle, middle - timedelta(days=1)
        return found

    async def _async_write_electricity(
        self, points: list[HourlyPoint], days: list[date], empty_days: set[date]
    ) -> None:
        """Rewrite every hour of the fetched days, continuing the totals.

        Every hour from the first day's midnight is written, for all three
        statistics, carrying the totals forward through hours without usage,
        so no row recorded earlier (by an older version, or before Contact
        revised a day) is left out of step with the rows around it.

        Hours Contact gave nothing for keep their recorded usage, moved onto
        the new totals: the days in empty_days (an empty answer may be a
        fault at Contact's end, or a month it no longer serves), and the
        hours after the last point (not published yet). Drops, changes
        measured from a row being rewritten, and implausible jumps count
        as no usage (see kept_changes). Hours with nothing recorded either
        stay flat.

        The totals continue from what was recorded before the earliest hour
        actually written, not from a computed window start: points carry their
        own times, and a window start that falls after the first point would
        count those hours twice.

        Hours recorded after the fetched days keep their usage, moved onto
        the new totals, so filling in part of a gap leaves no step where it
        meets the recent days already recorded.
        """
        self._note_written(points)
        earliest = min(p.start for p in points)
        last_point = max(p.start for p in points)
        first_hour = min(contact_midnight(days[0]), earliest)
        end = contact_midnight(days[-1] + timedelta(days=1))
        baselines = await async_baseline_sums(self.hass, _ELECTRICITY_IDS, first_hour)
        recorded = await async_recorded_rows(
            self.hass, _ELECTRICITY_IDS, first_hour, end
        )

        def keep(start: datetime) -> bool:
            return (
                start > last_point
                or start.astimezone(CONTACT_TIME_ZONE).date() in empty_days
            )

        kept, implausible = kept_changes(
            recorded, baselines, keep, kept_change_caps(points)
        )
        self._implausible_hours = len(implausible)
        self._kept_days = sorted(
            {
                start.astimezone(CONTACT_TIME_ZONE).date()
                for changes in kept.values()
                for start in changes
            }
            & empty_days
        )
        self._last_data_day = last_point.astimezone(CONTACT_TIME_ZONE).date()
        kwh, dollars, offpeak = electricity_statistics(
            points, baselines, first_hour, kept
        )
        # Hours recorded after the fetched days (the recent days, when an
        # older stretch is filled in) continue from the totals recorded
        # before them: move them onto the new totals, so the running totals
        # carry on without a step.
        later = await async_recorded_rows(
            self.hass,
            _ELECTRICITY_IDS,
            end,
            contact_midnight(contact_today() + timedelta(days=2)),
        )
        for statistic_id, stats in (
            (KWH_STATISTIC_ID, kwh),
            (DOLLAR_STATISTIC_ID, dollars),
            (OFFPEAK_KWH_STATISTIC_ID, offpeak),
        ):
            rows = recorded[statistic_id]
            old_total = rows[-1][1] if rows else baselines[statistic_id]
            shift = stats[-1]["sum"] - old_total
            stats.extend(
                StatisticData(start=start, sum=total + shift)
                for start, total in later[statistic_id]
            )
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
            if self.gas_unavailable:
                _LOGGER.debug("Gas usage is still unavailable")
            else:
                _LOGGER.warning(
                    "Gas usage is unavailable; it will be tried again at each update"
                )
                self.gas_unavailable = True
                # Unchanged data doesn't notify the entities.
                self.async_update_listeners()
        else:
            if self.gas_unavailable:
                _LOGGER.info("Gas usage is available again")
                self.gas_unavailable = False
                self.async_update_listeners()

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

    async def _async_keep_bill_current(self, signed_in: bool) -> None:
        """Read the bill after a failed usage update, unless signing in failed."""
        if signed_in:
            self.data = replace(self.data, bill=await self._async_fetch_bill_or_keep())

    async def _async_fetch_bill_or_keep(self) -> BillDetails | None:
        """Return the current bill details, or the last ones if they can't be fetched.

        The bill only feeds the rate and bill sensors: no failure here,
        including a refused password, may fail the usage update (a refused
        password still asks the user to sign in again). It is read at most
        once a day, and an hour after a failure.
        """
        now = dt_util.utcnow()
        if self._next_bill_fetch is not None and now < self._next_bill_fetch:
            return self.data.bill
        self._next_bill_fetch = now + BILL_RETRY_INTERVAL
        try:
            bill = await self.hass.async_add_executor_job(
                self.client.fetch_bill_details
            )
        except NoAccount:
            _LOGGER.debug("No business partner id for this login; skipping the bill")
        except InvalidAuth:
            self._bill_failed("Contact Energy refused the password")
            self.config_entry.async_start_reauth(self.hass)
        except Exception as err:  # noqa: BLE001
            # Only the type: the bill's contents never reach the log.
            self._bill_failed(type(err).__name__)
        else:
            self._next_bill_fetch = now + BILL_INTERVAL
            if self._bill_unavailable:
                _LOGGER.info("Bill details are available again")
                self._bill_unavailable = False
            return bill
        return self.data.bill

    def _bill_failed(self, reason: str) -> None:
        """Log a failed bill fetch: a warning the first time, then debug."""
        log = _LOGGER.debug if self._bill_unavailable else _LOGGER.warning
        log("Couldn't fetch the bill details (%s); keeping the last ones", reason)
        self._bill_unavailable = True

    async def _async_update_history_stored(self) -> None:
        """Update "History stored" after the backfill, without a refresh."""
        self.data = replace(self.data, history_days=await self._async_history_days())
        self.async_update_listeners()

    async def _async_history_days(self) -> int:
        """Return how many days have hourly electricity recorded in the window."""
        today = contact_today()
        start = contact_midnight(today - timedelta(days=HISTORY_WINDOW_DAYS))
        recorded = await async_days_with_usage(
            self.hass,
            KWH_STATISTIC_ID,
            start,
            contact_midnight(today + timedelta(days=1)),
            CONTACT_TIME_ZONE,
        )
        window_start = start.date()
        return len(recorded | {d for d in self._written_days if d >= window_start})

    def _gas_price_at(self, start: datetime) -> float:
        """Return the gas price for a point starting at `start`; 0 before any price.

        The day is the one Contact dated the point with, in the offset it
        gave: a month dated 1 July is July's, even if the offset doesn't match
        New Zealand's time of year.
        """
        return gas_price_on(self.gas_prices, start.date()) or 0.0

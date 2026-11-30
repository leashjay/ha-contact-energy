"""Fetches Contact Energy usage and writes it to long-term statistics."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance as get_recorder_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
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
    async_recorded_rows,
    cumulative,
    currency_of,
    electricity_statistics,
    has_usage_data,
    kept_changes,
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
PROGRESS_TITLE = "Contact Energy — loading usage history"
REBUILD_NOTIFICATION_ID = f"{DOMAIN}_rebuild_history"
REBUILD_TITLE = "Contact Energy — rebuilding usage history"

# Repair issue shown while an older day keeps failing and holds up the days
# after it. It names only the date.
STUCK_DAY_ISSUE_ID = "stuck_day"
TROUBLESHOOTING_URL = "https://github.com/leashjay/ha-contact-energy#troubleshooting"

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

_ELECTRICITY_IDS = {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID, OFFPEAK_KWH_STATISTIC_ID}
_GAS_IDS = {GAS_KWH_STATISTIC_ID, GAS_DOLLAR_STATISTIC_ID}


def contact_today() -> date:
    """Return today's date in New Zealand."""
    return dt_util.now(CONTACT_TIME_ZONE).date()


def contact_midnight(day: date) -> datetime:
    """Return the start of a New Zealand day."""
    return datetime.combine(day, time(), CONTACT_TIME_ZONE)


@callback
def async_delete_stuck_day_issue(hass: HomeAssistant) -> None:
    """Remove the repair issue about a day that can't be fetched, if shown."""
    ir.async_delete_issue(hass, DOMAIN, STUCK_DAY_ISSUE_ID)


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
        # Gap filling stays off for the refresh made during setup, so setup
        # never waits on a long fetch; async_load_history turns it on.
        self._fill_gaps = False
        # Whether the last refresh stopped short of yesterday to cap its size.
        self._gap_remaining = False
        # Whether the history is being loaded or rebuilt in the background.
        self.history_busy = False
        # The day that stopped the last run of _async_refresh_electricity.
        self._failed_day: date | None = None
        # The day the stuck-day repair issue is shown for, if any.
        self._stuck_day: date | None = None
        # From the last run of _async_refresh_electricity: whether it failed
        # before fetching any day, the empty days that kept recorded usage,
        # and the last day Contact had usage for.
        self._failed_before_any_day = False
        self._kept_days: list[date] = []
        self._last_data_day: date | None = None

    async def _async_update_data(self) -> None:
        """Refresh the last few days of electricity, then gas."""
        async with self._write_lock:
            try:
                await self.hass.async_add_executor_job(self.client.ensure_signed_in)
                await self._async_refresh_electricity(
                    *await self._async_days_to_refresh()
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

    async def async_load_history(self) -> None:
        """Run after setup, in the background: load or catch up on history.

        Loads the configured history if it isn't recorded. Otherwise, or if
        that stopped part way, refreshes with gap filling on, repeating while
        each refresh catches up on a gap, so missing days are fetched now
        rather than over the next few scheduled updates.
        """
        self._fill_gaps = True
        self.history_busy = True
        try:
            if await self.async_backfill() or await self._async_gap_start() is None:
                return
            for _ in range(MAX_USAGE_DAYS // MAX_GAP_DAYS_PER_REFRESH + 1):
                await self.async_refresh()
                if not (self.last_update_success and self._gap_remaining):
                    return
        finally:
            self.history_busy = False

    @callback
    def async_start_rebuild(self, days: int | None = None) -> None:
        """Start rebuilding electricity history in the background.

        days defaults to the configured days of history. The caller checks
        history_busy first; it is set here, before the task starts, so a
        second call straight after is refused too.
        """
        self.history_busy = True
        self.config_entry.async_create_background_task(
            self.hass, self.async_rebuild(days), name=f"{DOMAIN}_rebuild_history"
        )

    async def async_rebuild(self, days: int | None = None) -> None:
        """Refetch the last `days` days of electricity and rewrite every hour of them.

        For repairing history written by older versions (negative steps,
        gaps), which the backfill skips because it is recorded. Every hour
        from the first day's midnight to the last hour Contact has is
        rewritten from the total recorded before that midnight, so no
        earlier row in the range survives; days Contact returns nothing for
        keep their recorded usage, without drops. If any day fails, nothing
        is written. A notification says how it went. Gas isn't rebuilt: each
        refresh already rewrites its whole 24-month window.
        """
        self.history_busy = True
        try:
            async with self._write_lock:
                await self._async_rebuild(days)
        except asyncio.CancelledError:
            persistent_notification.async_dismiss(self.hass, REBUILD_NOTIFICATION_ID)
            raise
        finally:
            self.history_busy = False

    async def _async_rebuild(self, days: int | None) -> None:
        """Rebuild under the write lock, then replace the progress notification."""
        chosen = days is not None
        days = max(1, min(MAX_USAGE_DAYS, self.usage_days if days is None else days))
        first_day = contact_today() - timedelta(days=days)
        last_day = first_day + timedelta(days=days - 1)
        _LOGGER.info("Rebuilding %d days of usage history from %s", days, first_day)
        try:
            written = await self._async_refresh_electricity(
                first_day,
                days,
                progress=(REBUILD_NOTIFICATION_ID, REBUILD_TITLE),
                rebuild=True,
            )
            if written:
                # Say it's finished only once the rows are in the database.
                await get_recorder_instance(self.hass).async_block_till_done()
        except InvalidAuth:
            _LOGGER.warning(
                "Rebuilding usage history stopped: Contact Energy refused the password"
            )
            self.config_entry.async_start_reauth(self.hass)
            self._notify_rebuild(
                "Rebuilding stopped: Contact Energy refused the password. Nothing "
                "was changed. Sign in again when asked, then run the action again.",
                failed=True,
            )
            return
        except CannotConnect, NoAccount:
            day = self._failed_day
            _LOGGER.warning(
                "Rebuilding usage history stopped: couldn't fetch usage for %s", day
            )
            message = (
                f"Rebuilding stopped: Contact Energy couldn't supply usage for {day}. "
                "Nothing was changed."
            )
            if self._failed_before_any_day:
                message += (
                    f" If {day} is before your Contact Energy account started, run "
                    "the action again with fewer days; otherwise try again later."
                )
            else:
                message += " Try again later."
            self._notify_rebuild(message, failed=True)
            return
        except Exception:
            _LOGGER.exception("Rebuilding usage history failed")
            self._notify_rebuild(
                "Rebuilding failed with an unexpected error. Check the Home "
                "Assistant log for details.",
                failed=True,
            )
            return
        if not written:
            self._notify_rebuild(
                f"Contact Energy returned no usage from {first_day} to {last_day}, "
                "so nothing was changed."
            )
            return
        message = (
            f"Rebuilt electricity usage and cost from {first_day} to "
            f"{self._last_data_day}, the last day Contact Energy has usage for."
        )
        if kept := self._kept_days:
            if len(kept) <= 5:
                listed = ", ".join(str(d) for d in kept)
            else:
                listed = f"{len(kept)} days from {kept[0]} to {kept[-1]}"
            message += (
                f" Contact Energy returned nothing for {listed}, so the usage "
                "already recorded for them was kept (without any drops)."
            )
        if not chosen and await async_last_recorded_before(
            self.hass, KWH_STATISTIC_ID, contact_midnight(first_day)
        ):
            message += (
                f" History before {first_day} wasn't rebuilt. To reach older "
                "problems, run the action again with more days (up to "
                f"{MAX_USAGE_DAYS})."
            )
        self._notify_rebuild(message)

    @callback
    def _notify_rebuild(self, message: str, *, failed: bool = False) -> None:
        persistent_notification.async_create(
            self.hass,
            message,
            title=(
                "Contact Energy — rebuilding usage history failed"
                if failed
                else "Contact Energy — usage history rebuilt"
            ),
            notification_id=REBUILD_NOTIFICATION_ID,
        )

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
                    progress=(PROGRESS_NOTIFICATION_ID, PROGRESS_TITLE),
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
        nothing is recorded from the failed day on: otherwise the later,
        already recorded totals would no longer follow on from them. The one
        exception is days at the very start of a new account's history
        (nothing recorded before this run): those that fail before any day
        succeeds are skipped. If the first few requests all fail, Contact is
        probably down and the run stops there.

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
        self._last_data_day = None
        raw: list[dict[str, Any]] = []
        fetched: list[date] = []
        empty_days: set[date] = set()
        fetched_a_day = False
        skipped: list[date] = []
        failure: ContactEnergyError | None = None
        failed_day: date | None = None
        history_starts_here: bool | None = None
        for i in range(days):
            day = first_day + timedelta(days=i)
            if i > 0:
                await asyncio.sleep(REQUEST_SPACING_SECONDS)
            if progress and (i % PROGRESS_NOTIFY_EVERY_DAYS == 0 or i == days - 1):
                percent = round((i + 1) / days * 100)
                notification_id, title = progress
                persistent_notification.async_create(
                    self.hass,
                    f"Fetched {i + 1} of {days} days ({percent}%).",
                    title=title,
                    notification_id=notification_id,
                )
            try:
                day_raw = await self.hass.async_add_executor_job(
                    self.client.fetch_hourly_usage, day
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
            fetched.append(day)
            if not has_usage_data(day_raw):
                empty_days.add(day)
            if day == self._stuck_day:
                self._stuck_day = None
                async_delete_stuck_day_issue(self.hass)

        if skipped and fetched_a_day:
            _LOGGER.warning(
                "Contact Energy didn't return usage for %d day(s) from %s, before "
                "the first day it did; skipped them",
                len(skipped),
                skipped[0],
            )
        self._failed_day = failed_day
        self._failed_before_any_day = failed_day is not None and not fetched_a_day
        self._clear_stuck_day_if_resolved(first_day, failure)
        if (
            failed_day is not None
            and not rebuild
            and fetched_a_day
            and not isinstance(failure, InvalidAuth)
            and failed_day < contact_today() - timedelta(days=RECENT_DAYS)
        ):
            self._report_stuck_day(failed_day)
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

    @callback
    def _report_stuck_day(self, day: date) -> None:
        """Show a repair issue: an older day keeps failing and holds up the rest.

        Only when Contact answered for an earlier day in the same run, so an
        outage (where the first requests fail) doesn't raise it. Recent days
        aren't reported: Contact is often still finalising them. A rebuild
        doesn't report it either; its notification says which day failed.
        """
        self._stuck_day = day
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            STUCK_DAY_ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            learn_more_url=TROUBLESHOOTING_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key=STUCK_DAY_ISSUE_ID,
            translation_placeholders={"date": day.isoformat()},
        )

    @callback
    def _clear_stuck_day_if_resolved(
        self, first_day: date, failure: ContactEnergyError | None
    ) -> None:
        """Remove the stuck-day repair issue once it no longer applies.

        That is when the day has left the configured history, or a run
        loading older history (not the usual recent refresh, which always
        starts after it) finished without failing and started after it:
        nothing before that run is waiting any more.
        """
        stuck = self._stuck_day
        if stuck is None:
            return
        today = contact_today()
        if stuck < today - timedelta(days=self.usage_days) or (
            failure is None and stuck < first_day < today - timedelta(days=RECENT_DAYS)
        ):
            self._stuck_day = None
            async_delete_stuck_day_issue(self.hass)

    async def _async_recorded_from(self, day: date) -> bool:
        """Return whether any electricity hour from the start of `day` on is recorded."""
        return await async_recorded_between(
            self.hass,
            KWH_STATISTIC_ID,
            contact_midnight(day),
            contact_midnight(contact_today() + timedelta(days=2)),
        )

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
        hours after the last point (not published yet). A recorded drop
        counts as no usage. Hours with nothing recorded either stay flat.

        The totals continue from what was recorded before the earliest hour
        actually written, not from a computed window start: points carry their
        own times, and a window start that falls after the first point would
        count those hours twice.
        """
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

        kept = kept_changes(recorded, baselines, keep)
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

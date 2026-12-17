"""Loading, catching up on and rebuilding older usage history.

The coordinator's scheduled refresh fetches the last few days. Everything
that reaches further back lives here: the backfill after setup, filling
gaps after an outage, the Rebuild history action, and the repair issue
shown while an older day can't be fetched. ContactEnergyCoordinator mixes
HistoryMixin in, so these share its client, write lock and fetch loop.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import logging
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance as get_recorder_instance
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .api import CannotConnect, ContactEnergyError, InvalidAuth, NoAccount
from .const import DOMAIN, KWH_STATISTIC_ID, MAX_USAGE_DAYS, RECENT_DAYS
from .nz_time import CONTACT_TIME_ZONE, contact_midnight, contact_today
from .statistics import async_last_recorded_before, async_recorded_between

if TYPE_CHECKING:
    from .api import ContactEnergyClient
    from .coordinator import ContactEnergyConfigEntry

_LOGGER = logging.getLogger(__name__)

PROGRESS_NOTIFY_EVERY_DAYS = 20
PROGRESS_NOTIFICATION_ID = f"{DOMAIN}_usage_backfill"
PROGRESS_TITLE = "Contact Energy — loading usage history"
REBUILD_NOTIFICATION_ID = f"{DOMAIN}_rebuild_history"
REBUILD_TITLE = "Contact Energy — rebuilding usage history"

# Repair issue shown while an older day keeps failing and holds up the days
# after it. It names only the date.
STUCK_DAY_ISSUE_ID = "stuck_day"
TROUBLESHOOTING_URL = "https://github.com/leashjay/ha-contact-energy#troubleshooting"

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


@callback
def async_delete_stuck_day_issue(hass: HomeAssistant) -> None:
    """Remove the repair issue about a day that can't be fetched, if shown."""
    ir.async_delete_issue(hass, DOMAIN, STUCK_DAY_ISSUE_ID)


class HistoryMixin:
    """History loading and rebuilding for ContactEnergyCoordinator."""

    if TYPE_CHECKING:
        hass: HomeAssistant
        config_entry: ContactEnergyConfigEntry
        client: ContactEnergyClient
        usage_days: int
        last_update_success: bool
        _write_lock: asyncio.Lock

        async def async_refresh(self) -> None:
            """Refresh now, as DataUpdateCoordinator does."""

        async def _async_refresh_electricity(
            self,
            first_day: date,
            days: int,
            *,
            progress: tuple[str, str] | None = None,
            rebuild: bool = False,
        ) -> bool: ...

        async def _async_update_history_stored(self) -> None:
            """Update the "History stored" sensor, as the coordinator does."""

    def _init_history(self) -> None:
        """Set up the history state; called from the coordinator's __init__."""
        # Gap filling stays off for the refresh made during setup, so setup
        # never waits on a long fetch; async_load_history turns it on.
        self._fill_gaps = False
        # Whether the last refresh stopped short of yesterday to cap its size.
        self._gap_remaining = False
        # Whether the history is being loaded or rebuilt in the background.
        self.history_busy = False
        # Whether loading the history stopped at a failed request, so the
        # next successful update starts it again.
        self._backfill_pending = False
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
        # Kept hours left out of the last write as implausible jumps.
        self._implausible_hours = 0

    @property
    def stuck_day(self) -> date | None:
        """The day the stuck-day repair issue is shown for, if any."""
        return self._stuck_day

    @property
    def last_data_day(self) -> date | None:
        """The last day Contact had usage for in the last fetch run, if known."""
        return self._last_data_day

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
    def _retry_backfill_if_pending(self) -> None:
        """After a successful update, load the history again if it stopped part way.

        A failed first load can leave nothing recorded before the recent
        days, and then there is no gap for the refresh to fill.
        """
        if self._backfill_pending and not self.history_busy:
            self._backfill_pending = False
            self.history_busy = True
            self.config_entry.async_create_background_task(
                self.hass, self.async_load_history(), name=f"{DOMAIN}_usage_backfill"
            )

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
                await self._async_update_history_stored()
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
                "already recorded for them was kept, without any drops."
            )
        if hours := self._implausible_hours:
            message += (
                f" {hours} recorded hour(s) kept from before jumped by more than "
                "any real hour and were left out; check those days in the "
                "Energy Dashboard."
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
        fails, the days before it are kept, the failure is logged, and the
        next successful update loads the history again.

        Returns True when nothing more is needed: the history was loaded in
        full, there is none to load, or Contact refused the password (Home
        Assistant then asks the user to sign in again). False when it is
        already recorded or loading stopped part way, so a refresh should
        catch up on any gap.
        """
        self._backfill_pending = False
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
                done = True
            except CannotConnect, NoAccount:
                _LOGGER.warning(
                    "Loading usage history stopped at a failed request; the missing "
                    "days will be fetched again at the next update"
                )
                self._backfill_pending = True
                done = False
            else:
                done = True
            finally:
                persistent_notification.async_dismiss(
                    self.hass, PROGRESS_NOTIFICATION_ID
                )
            await self._async_update_history_stored()
            return done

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
        _LOGGER.debug(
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

    @callback
    def _show_progress(self, progress: tuple[str, str], i: int, days: int) -> None:
        """Show how far a long fetch has got, every few days and at the end."""
        if i % PROGRESS_NOTIFY_EVERY_DAYS == 0 or i == days - 1:
            percent = round((i + 1) / days * 100)
            notification_id, title = progress
            persistent_notification.async_create(
                self.hass,
                f"Fetched {i + 1} of {days} days ({percent}%).",
                title=title,
                notification_id=notification_id,
            )

    @callback
    def _fetched_stuck_day(self, day: date) -> None:
        """Remove the stuck-day repair issue if `day` is the day it's about."""
        if day == self._stuck_day:
            self._stuck_day = None
            async_delete_stuck_day_issue(self.hass)

    @callback
    def _track_stuck_day(
        self,
        first_day: date,
        failed_day: date | None,
        failure: ContactEnergyError | None,
        *,
        fetched_a_day: bool,
        rebuild: bool,
    ) -> None:
        """After a fetch run, remove the stuck-day issue if resolved, or raise it."""
        self._clear_stuck_day_if_resolved(first_day, failure)
        if (
            failed_day is not None
            and not rebuild
            and fetched_a_day
            and not isinstance(failure, InvalidAuth)
            and failed_day < contact_today() - timedelta(days=RECENT_DAYS)
        ):
            self._report_stuck_day(failed_day)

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

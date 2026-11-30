"""Turn Contact Energy usage points into Home Assistant long-term statistics."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
import logging
from typing import Any

from homeassistant.components.recorder import get_instance as get_recorder_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    DOLLAR_STATISTIC_ID,
    DOMAIN,
    KWH_STATISTIC_ID,
    MAX_USAGE_DAYS,
    OFFPEAK_KWH_STATISTIC_ID,
)

_LOGGER = logging.getLogger(__name__)

_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"
DEFAULT_CURRENCY = "NZD"

# How far back to look for the running total that a refresh continues from.
# (Reading the whole history on every poll would get slower every year.)
BASELINE_LOOKBACK = timedelta(days=60)
# Used only when nothing is found in BASELINE_LOOKBACK: covers the longest
# history the integration loads, with a margin.
LONG_LOOKBACK = timedelta(days=MAX_USAGE_DAYS + 30)


@dataclass(frozen=True, slots=True)
class HourlyPoint:
    """One hour of electricity usage."""

    start: datetime
    # Total kWh for the hour, whatever the rate.
    kwh: float
    # Total cost for the hour (peak and off-peak together); None only when
    # the whole hour was free.
    dollars: float | None
    # The part of kwh billed at the off-peak rate; a subset, not extra usage.
    offpeak_kwh: float
    currency: str | None


@dataclass(frozen=True, slots=True)
class GasPoint:
    """One month of gas usage."""

    start: datetime
    kwh: float
    currency: str | None


def parse_hourly_points(raw: Iterable[Any]) -> list[HourlyPoint]:
    """Read hourly electricity points, skipping hours with no usage or unreadable data."""
    points = []
    for point in raw:
        try:
            value = point.get("value")
            if not value:
                continue
            start = datetime.strptime(point["date"], _DATE_FORMAT)
            kwh = float(value)
            dollar_value = point.get("dollarValue")
            dollars = None if dollar_value is None else float(dollar_value)
            offpeak_raw = point.get("offpeakValue")
            offpeak_kwh = float(offpeak_raw) if offpeak_raw else 0.0
        except AttributeError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Skipping a usage point that could not be read")
            continue
        points.append(
            HourlyPoint(
                start=start,
                kwh=kwh,
                dollars=dollars,
                offpeak_kwh=offpeak_kwh,
                currency=point.get("currency"),
            )
        )
    return points


def parse_gas_points(raw: Iterable[Any]) -> list[GasPoint]:
    """Read monthly gas points in date order, skipping empty or unreadable ones."""
    points = []
    for point in raw:
        try:
            kwh = float(point.get("value") or 0)
            start = datetime.strptime(point["date"], _DATE_FORMAT)
        except AttributeError, KeyError, TypeError, ValueError:
            _LOGGER.warning("Skipping a gas usage point that could not be read")
            continue
        if not kwh:
            continue
        points.append(GasPoint(start=start, kwh=kwh, currency=point.get("currency")))
    points.sort(key=lambda p: p.start)
    return points


def currency_of(points: Iterable[HourlyPoint | GasPoint]) -> str:
    """Return the currency of the last point that names one, else NZD."""
    currency = DEFAULT_CURRENCY
    for point in points:
        if point.currency:
            currency = point.currency
    return currency


def cumulative(
    values: Iterable[tuple[datetime, float]], baseline: float
) -> list[StatisticData]:
    """Return a running total per hour, continuing from baseline."""
    total = baseline
    stats = []
    for start, value in values:
        total += value
        stats.append(StatisticData(start=start, sum=total))
    return stats


def has_usage_data(raw: Iterable[Any]) -> bool:
    """Return whether a day's answer has any hour with a value, even zero.

    An empty answer, or one whose hours have no value at all, says nothing
    about the day; hours with a value of 0 say it had no usage.
    """
    return any(
        isinstance(point, dict) and point.get("value") not in (None, "")
        for point in raw
    )


def electricity_statistics(
    points: list[HourlyPoint],
    baselines: dict[str, float],
    first_hour: datetime | None = None,
    kept: dict[str, dict[datetime, float]] | None = None,
) -> tuple[list[StatisticData], list[StatisticData], list[StatisticData]]:
    """Return the running totals for kWh, cost and off-peak kWh, for every hour.

    There is a row for each statistic for every hour from first_hour (or
    the earliest point, if that is earlier) to the last point or kept hour,
    so rewriting a range replaces every row recorded in it: an hour without
    usage, cost or off-peak kWh carries the total forward. Every hour's
    usage counts towards kWh; its cost counts unless missing (a free hour),
    and only the part billed off-peak counts towards off-peak kWh. kept adds
    each statistic's recorded change for hours Contact gave nothing for.
    """
    if not points:
        return [], [], []
    kept = kept or {}
    kwh_by_hour: dict[datetime, float] = {}
    dollars_by_hour: dict[datetime, float] = {}
    offpeak_by_hour: dict[datetime, float] = {}
    for p in points:
        kwh_by_hour[p.start] = kwh_by_hour.get(p.start, 0.0) + p.kwh
        if p.dollars is not None:
            dollars_by_hour[p.start] = dollars_by_hour.get(p.start, 0.0) + p.dollars
        if p.offpeak_kwh > 0:
            offpeak_by_hour[p.start] = offpeak_by_hour.get(p.start, 0.0) + p.offpeak_kwh
    for statistic_id, by_hour in (
        (KWH_STATISTIC_ID, kwh_by_hour),
        (DOLLAR_STATISTIC_ID, dollars_by_hour),
        (OFFPEAK_KWH_STATISTIC_ID, offpeak_by_hour),
    ):
        for hour, change in kept.get(statistic_id, {}).items():
            by_hour[hour] = by_hour.get(hour, 0.0) + change
    first = min(kwh_by_hour) if first_hour is None else min(first_hour, *kwh_by_hour)
    last = max([*kwh_by_hour, *(h for changes in kept.values() for h in changes)])
    hours = (
        set(kwh_by_hour)
        | set(dollars_by_hour)
        | set(offpeak_by_hour)
        | set(_hours_between(first, last))
    )
    timeline = sorted(hours)
    return (
        cumulative(
            ((h, kwh_by_hour.get(h, 0.0)) for h in timeline),
            baselines[KWH_STATISTIC_ID],
        ),
        cumulative(
            ((h, dollars_by_hour.get(h, 0.0)) for h in timeline),
            baselines[DOLLAR_STATISTIC_ID],
        ),
        cumulative(
            ((h, offpeak_by_hour.get(h, 0.0)) for h in timeline),
            baselines[OFFPEAK_KWH_STATISTIC_ID],
        ),
    )


# Smallest cap on one kept hour's change, per statistic, for when Contact's
# hours in the same run were all small: about the most a home can use in an
# hour (kWh), and what that might cost.
KEPT_CHANGE_FLOORS = {
    KWH_STATISTIC_ID: 10.0,
    DOLLAR_STATISTIC_ID: 5.0,
    OFFPEAK_KWH_STATISTIC_ID: 10.0,
}


def kept_change_caps(points: Iterable[HourlyPoint]) -> dict[str, float]:
    """Return the largest believable change for one kept hour, per statistic.

    Older versions could write a drop followed by a jump back up; a jump
    left after the drop is gone would count usage twice. A real hour (an
    electric car charging, say) is rarely more than three times the
    largest hour Contact returned in the same run, so anything above that,
    or above the floor if that's higher, is taken to be such a jump.
    """
    largest = dict.fromkeys(KEPT_CHANGE_FLOORS, 0.0)
    for p in points:
        largest[KWH_STATISTIC_ID] = max(largest[KWH_STATISTIC_ID], p.kwh)
        if p.dollars is not None:
            largest[DOLLAR_STATISTIC_ID] = max(largest[DOLLAR_STATISTIC_ID], p.dollars)
        largest[OFFPEAK_KWH_STATISTIC_ID] = max(
            largest[OFFPEAK_KWH_STATISTIC_ID], p.offpeak_kwh
        )
    return {
        statistic_id: max(3 * largest[statistic_id], floor)
        for statistic_id, floor in KEPT_CHANGE_FLOORS.items()
    }


def kept_changes(
    rows: dict[str, list[tuple[datetime, float]]],
    baselines: dict[str, float],
    keep: Callable[[datetime], bool],
    caps: dict[str, float],
) -> tuple[dict[str, dict[datetime, float]], set[datetime]]:
    """Return each statistic's recorded change for the hours `keep` selects.

    rows are each statistic's recorded (start, sum) rows in time order, and
    baselines the sums recorded before the first of them. A change is a
    row's sum less the row before it, counted as 0 when:

    - it is negative: usage can't go down, so a drop is a fault left by an
      older version;
    - the row before it is one being rewritten from Contact's data: the two
      totals don't belong to the same series, so their difference means
      nothing (at most one hour's usage is lost at each such boundary);
    - it is above the statistic's cap (see kept_change_caps).

    Also returns the hours left out for being above a cap.
    """
    changes: dict[str, dict[datetime, float]] = {}
    implausible: set[datetime] = set()
    for statistic_id, statistic_rows in rows.items():
        previous = baselines[statistic_id]
        previous_kept = True
        kept: dict[datetime, float] = {}
        for start, total in statistic_rows:
            kept_hour = keep(start)
            if kept_hour:
                change = max(0.0, total - previous) if previous_kept else 0.0
                if change > caps[statistic_id]:
                    implausible.add(start)
                    change = 0.0
                kept[start] = change
            previous, previous_kept = total, kept_hour
        changes[statistic_id] = kept
    return changes, implausible


def _hours_between(first: datetime, last: datetime) -> list[datetime]:
    """Return every whole hour from first to last, inclusive, in UTC.

    Stepping in UTC: adding an hour to a time in a zone with daylight
    saving steps the wall clock, which skips or repeats an hour.
    """
    hour = first.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if hour < first:
        hour += timedelta(hours=1)
    end = last.astimezone(UTC)
    hours = []
    while hour <= end:
        hours.append(hour)
        hour += timedelta(hours=1)
    return hours


def offpeak_hours_of(
    points: Iterable[HourlyPoint], time_zone: tzinfo
) -> frozenset[int]:
    """Return the hours of the day whose every point was wholly off-peak.

    An hour counts only if each point at that hour of the day with any usage
    had all of its kWh billed off-peak, so a plan whose off-peak hours differ by day (e.g.
    weekends) shows those hours as peak rather than guessing.
    """
    wholly: dict[int, bool] = {}
    for point in points:
        if point.kwh <= 0:
            # Nothing used says nothing about the rate.
            continue
        hour = point.start.astimezone(time_zone).hour
        offpeak = point.offpeak_kwh >= point.kwh
        wholly[hour] = wholly.get(hour, True) and offpeak
    return frozenset(hour for hour, offpeak in wholly.items() if offpeak)


@callback
def async_publish(
    hass: HomeAssistant,
    statistic_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
    stats: list[StatisticData],
) -> None:
    """Write a cumulative (sum-only) external statistic."""
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_of_measurement=unit,
            unit_class=unit_class,
        ),
        stats,
    )


async def _async_sums_before(
    hass: HomeAssistant, statistic_ids: set[str], before: datetime, lookback: timedelta
) -> dict[str, list[tuple[float, float]]]:
    """Return (start timestamp, sum) rows recorded in the lookback before `before`."""
    rows = await get_recorder_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        before - lookback,
        before,
        statistic_ids,
        "hour",
        None,
        {"sum"},
    )
    return {
        statistic_id: [
            (r["start"], r["sum"])
            for r in rows.get(statistic_id, [])
            if r.get("sum") is not None
        ]
        for statistic_id in statistic_ids
    }


async def async_baseline_sums(
    hass: HomeAssistant, statistic_ids: set[str], before: datetime
) -> dict[str, float]:
    """Return each statistic's running total recorded just before `before`.

    A refresh rewrites only the hours from `before` on, so it continues from
    this total instead of restarting at zero, which would corrupt
    everything recorded earlier. The usual lookback is short (reading the
    whole history every refresh would get slower every year); after a long
    outage it looks further back, so the totals don't drop to zero. 0 when
    nothing was recorded.
    """
    baselines: dict[str, float] = {}
    missing = set(statistic_ids)
    for lookback in (BASELINE_LOOKBACK, LONG_LOOKBACK):
        if not missing:
            break
        found = await _async_sums_before(hass, set(missing), before, lookback)
        for statistic_id, rows in found.items():
            if rows:
                baselines[statistic_id] = float(rows[-1][1])
                missing.discard(statistic_id)
    for statistic_id in missing:
        baselines[statistic_id] = 0.0
    return baselines


async def async_last_recorded_before(
    hass: HomeAssistant, statistic_id: str, before: datetime
) -> datetime | None:
    """Return the start of the newest recorded hour before `before`, if any."""
    for lookback in (timedelta(days=2), BASELINE_LOOKBACK, LONG_LOOKBACK):
        rows = (await _async_sums_before(hass, {statistic_id}, before, lookback))[
            statistic_id
        ]
        if rows:
            return dt_util.utc_from_timestamp(rows[-1][0])
    return None


async def async_recorded_rows(
    hass: HomeAssistant, statistic_ids: set[str], start: datetime, end: datetime
) -> dict[str, list[tuple[datetime, float]]]:
    """Return each statistic's (UTC start, sum) rows from start to end (exclusive)."""
    rows = await get_recorder_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        statistic_ids,
        "hour",
        None,
        {"sum"},
    )
    return {
        statistic_id: [
            (dt_util.utc_from_timestamp(r["start"]), float(r["sum"]))
            for r in rows.get(statistic_id, [])
            if r.get("sum") is not None
        ]
        for statistic_id in statistic_ids
    }


async def async_recorded_between(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> bool:
    """Return whether any hour from start (inclusive) to end (exclusive) is recorded."""
    rows = await get_recorder_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return any(r.get("sum") is not None for r in rows.get(statistic_id, []))


async def async_recorded_days(
    hass: HomeAssistant,
    statistic_id: str,
    start: datetime,
    end: datetime,
    time_zone: tzinfo,
) -> set[date]:
    """Return the days (in time_zone) with any hour recorded from start to end."""
    rows = await get_recorder_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return {
        dt_util.utc_from_timestamp(r["start"]).astimezone(time_zone).date()
        for r in rows.get(statistic_id, [])
        if r.get("sum") is not None
    }

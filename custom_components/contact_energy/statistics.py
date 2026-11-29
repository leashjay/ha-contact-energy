"""Turn Contact Energy usage points into Home Assistant long-term statistics."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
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

from .const import (
    DOLLAR_STATISTIC_ID,
    DOMAIN,
    KWH_STATISTIC_ID,
    OFFPEAK_KWH_STATISTIC_ID,
)

_LOGGER = logging.getLogger(__name__)

_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"
DEFAULT_CURRENCY = "NZD"

# How far back to look for the running total that a refresh continues from.
# (Reading the whole history on every poll would get slower every year.)
BASELINE_LOOKBACK = timedelta(days=60)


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


def electricity_statistics(
    points: list[HourlyPoint], baselines: dict[str, float]
) -> tuple[list[StatisticData], list[StatisticData], list[StatisticData]]:
    """Return the running totals for kWh, cost and off-peak kWh.

    Every hour counts towards kWh. An hour counts towards cost unless its
    cost is missing (a free hour), and towards off-peak kWh only if part of
    it was billed off-peak.
    """
    kwh = cumulative(((p.start, p.kwh) for p in points), baselines[KWH_STATISTIC_ID])
    dollars = cumulative(
        ((p.start, p.dollars) for p in points if p.dollars is not None),
        baselines[DOLLAR_STATISTIC_ID],
    )
    offpeak = cumulative(
        ((p.start, p.offpeak_kwh) for p in points if p.offpeak_kwh > 0),
        baselines[OFFPEAK_KWH_STATISTIC_ID],
    )
    return kwh, dollars, offpeak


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


async def async_baseline_sums(
    hass: HomeAssistant, statistic_ids: set[str], window_start: datetime
) -> dict[str, float]:
    """Return each statistic's running total recorded just before window_start.

    A refresh rewrites only the hours in its window, so it continues from
    this total instead of restarting at zero, which would corrupt
    everything recorded before the window. 0 when nothing was recorded.
    """
    rows = await get_recorder_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        window_start - BASELINE_LOOKBACK,
        window_start,
        statistic_ids,
        "hour",
        None,
        {"sum"},
    )
    baselines = {}
    for statistic_id in statistic_ids:
        stored = [r for r in rows.get(statistic_id, []) if r.get("sum") is not None]
        baselines[statistic_id] = float(stored[-1]["sum"]) if stored else 0.0
    return baselines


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

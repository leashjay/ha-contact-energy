"""Tests for parsing usage points and reading/writing statistics."""

from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.contact_energy.const import (
    DOLLAR_STATISTIC_ID,
    KWH_STATISTIC_ID,
    MAX_USAGE_DAYS,
    OFFPEAK_KWH_STATISTIC_ID,
)
from custom_components.contact_energy.api import has_usage_data
from custom_components.contact_energy.statistics import (
    BASELINE_LOOKBACK,
    LONG_LOOKBACK,
    GasPoint,
    HourlyPoint,
    offpeak_hours_of,
    async_baseline_sums,
    async_last_recorded_before,
    async_publish,
    async_recorded_between,
    cumulative,
    currency_of,
    electricity_statistics,
    kept_change_caps,
    kept_changes,
    parse_gas_points,
    parse_hourly_points,
)

from .common import NZ
from .conftest import HA_FIXTURES

ZERO = {KWH_STATISTIC_ID: 0.0, DOLLAR_STATISTIC_ID: 0.0, OFFPEAK_KWH_STATISTIC_ID: 0.0}
CAPS = {
    KWH_STATISTIC_ID: 10.0,
    DOLLAR_STATISTIC_ID: 5.0,
    OFFPEAK_KWH_STATISTIC_ID: 10.0,
}


def point(value, offpeak="0.12", dollars="0.10", date="2026-05-01T00:00:00.000+1200"):
    return {
        "date": date,
        "value": value,
        "offpeakValue": offpeak,
        "dollarValue": dollars,
        "currency": "NZD",
    }


def gas_point(value, date="2025-07-01T00:00:00.000+1200"):
    return {
        "date": date,
        "value": value,
        "dollarValue": None,
        "offpeakValue": "0.00",
        "currency": "NZD",
    }


def sums(stats):
    return [s["sum"] for s in stats]


def totals(raw, baselines=ZERO):
    """Running totals (kWh, cost, off-peak kWh) for raw points, one hour apart."""
    raw = [
        dict(p, date=f"2026-05-01T{i:02d}:00:00.000+1200") for i, p in enumerate(raw)
    ]
    kwh, dollars, offpeak = electricity_statistics(parse_hourly_points(raw), baselines)
    return sums(kwh), sums(dollars), sums(offpeak)


# ---------------------------------------------------------------------------
# Hourly electricity points
# ---------------------------------------------------------------------------


class TestParseHourlyPoints:
    def test_reads_a_point(self):
        (p,) = parse_hourly_points([point("1.5", offpeak="0.5", dollars="0.30")])
        assert p == HourlyPoint(
            start=datetime(2026, 5, 1, tzinfo=p.start.tzinfo),
            kwh=1.5,
            dollars=0.30,
            offpeak_kwh=0.5,
            currency="NZD",
        )
        assert p.start.utcoffset() == timedelta(hours=12)

    @pytest.mark.parametrize("value", [None, "", 0])
    def test_hours_without_usage_are_skipped(self, value):
        assert parse_hourly_points([point(value)]) == []

    def test_unreadable_points_are_skipped_not_fatal(self, caplog):
        points = parse_hourly_points(
            [
                {"date": "not a date", "value": "1.0", "offpeakValue": "0.00"},
                {"date": "2026-05-01T00:00:00.000+1200", "value": "abc"},
                {
                    "date": "2026-05-01T00:00:00.000+1200",
                    "value": "1",
                    "dollarValue": "x",
                },
                {"value": "1"},
                "not a dict",
                None,
                point("2.0", offpeak="0.00"),
            ]
        )
        assert [p.kwh for p in points] == [2.0]
        assert "could not be read" in caplog.text

    def test_null_dollar_value_means_a_free_hour(self):
        (p,) = parse_hourly_points([point("1.0", dollars=None)])
        assert p.dollars is None

    @pytest.mark.parametrize("offpeak", [None, "", "0.00"])
    def test_missing_offpeak_value_is_zero(self, offpeak):
        (p,) = parse_hourly_points([point("1.0", offpeak=offpeak)])
        assert p.offpeak_kwh == 0.0


class TestElectricityTotals:
    def test_paid_energy_goes_to_kwh(self):
        kwh, _, _ = totals([point("2.0", offpeak="0.00"), point("3.0", offpeak="0.00")])
        assert kwh == pytest.approx([2.0, 5.0])

    def test_offpeak_kwh_goes_to_offpeak_as_well_as_kwh(self):
        """offpeakValue is the off-peak-priced part of each hour: tracked as a
        subset, in addition to (not instead of) the main totals."""
        kwh, _, offpeak = totals(
            [point("1.5", offpeak="1.5"), point("2.5", offpeak="2.5")]
        )
        assert kwh == pytest.approx([1.5, 4.0])
        assert offpeak == pytest.approx([1.5, 4.0])

    def test_dollars_accumulate_for_paid_hours(self):
        _, dollars, _ = totals(
            [point("1.0", dollars="0.50"), point("2.0", dollars="1.00")]
        )
        assert dollars == pytest.approx([0.50, 1.50])

    def test_free_hour_adds_no_cost(self):
        """dollarValue: null means genuinely free: no cost to add, but the
        kWh still count."""
        kwh, dollars, offpeak = totals([point("3.0", offpeak="3.0", dollars=None)])
        assert kwh == pytest.approx([3.0])
        assert dollars == pytest.approx([0.0])
        assert offpeak == pytest.approx([3.0])

    def test_offpeak_hour_with_a_price_still_counts_towards_cost(self):
        kwh, dollars, offpeak = totals([point("3.0", offpeak="3.0")])
        assert (kwh, dollars, offpeak) == (
            pytest.approx([3.0]),
            pytest.approx([0.10]),
            pytest.approx([3.0]),
        )

    def test_hours_without_offpeak_add_no_offpeak(self):
        _, _, offpeak = totals(
            [point("1.0", offpeak=None), point("1.0", offpeak="0.00")]
        )
        assert offpeak == pytest.approx([0.0, 0.0])

    def test_running_sums_are_cumulative(self):
        kwh, _, _ = totals([point(v, offpeak="0.00") for v in ("1.0", "2.0", "3.0")])
        assert kwh == pytest.approx([1.0, 3.0, 6.0])

    def test_skipped_hours_add_nothing(self):
        kwh, _, _ = totals([point(None), point("2.0", offpeak="0.00")])
        assert kwh == pytest.approx([2.0])

    def test_totals_continue_from_the_baselines(self):
        baselines = {
            KWH_STATISTIC_ID: 500.0,
            DOLLAR_STATISTIC_ID: 90.0,
            OFFPEAK_KWH_STATISTIC_ID: 7.0,
        }
        kwh, dollars, offpeak = totals([point("2.0", offpeak="1.0")], baselines)
        assert (kwh, dollars, offpeak) == (
            pytest.approx([502.0]),
            pytest.approx([90.10]),
            pytest.approx([8.0]),
        )

    def test_each_entry_starts_at_its_hour(self):
        raw = [
            point("1", date="2026-05-01T00:00:00.000+1200"),
            point("1", date="2026-05-01T01:00:00.000+1200"),
        ]
        kwh, _, _ = electricity_statistics(parse_hourly_points(raw), ZERO)
        assert [s["start"] for s in kwh] == [
            datetime(2026, 5, 1, h, tzinfo=NZ) for h in (0, 1)
        ]


def nz_point(day_hour, value, **kwargs):
    """A point at a New Zealand time, given as (year, month, day, hour)."""
    start = datetime(*day_hour, tzinfo=NZ)
    return point(value, date=start.strftime("%Y-%m-%dT%H:%M:%S.000%z"), **kwargs)


def starts(stats):
    return [s["start"] for s in stats]


class TestEveryHour:
    """Every hour in the range gets a row for all three statistics, so
    rewriting a range replaces every row recorded in it."""

    def test_hours_between_points_carry_the_totals(self):
        raw = [
            nz_point((2026, 5, 1, 0), "1.0", offpeak="1.0", dollars="0.20"),
            nz_point((2026, 5, 1, 3), "2.0", offpeak="0.00", dollars=None),
        ]
        kwh, dollars, offpeak = electricity_statistics(parse_hourly_points(raw), ZERO)
        hours = [datetime(2026, 5, 1, h, tzinfo=NZ) for h in range(4)]
        assert starts(kwh) == starts(dollars) == starts(offpeak) == hours
        assert sums(kwh) == pytest.approx([1.0, 1.0, 1.0, 3.0])
        assert sums(dollars) == pytest.approx([0.2, 0.2, 0.2, 0.2])
        assert sums(offpeak) == pytest.approx([1.0, 1.0, 1.0, 1.0])

    def test_starts_at_first_hour_and_ends_at_the_last_point(self):
        raw = [nz_point((2026, 5, 1, 2), "1.0")]
        baselines = {
            KWH_STATISTIC_ID: 10.0,
            DOLLAR_STATISTIC_ID: 5.0,
            OFFPEAK_KWH_STATISTIC_ID: 2.0,
        }
        kwh, dollars, offpeak = electricity_statistics(
            parse_hourly_points(raw), baselines, datetime(2026, 5, 1, tzinfo=NZ)
        )
        assert starts(kwh) == [datetime(2026, 5, 1, h, tzinfo=NZ) for h in range(3)]
        assert sums(kwh) == pytest.approx([10.0, 10.0, 11.0])
        assert sums(dollars) == pytest.approx([5.0, 5.0, 5.1])
        assert sums(offpeak) == pytest.approx([2.0, 2.0, 2.12])

    def test_a_point_before_first_hour_is_still_written(self):
        raw = [nz_point((2026, 5, 1, 0), "1.0"), nz_point((2026, 5, 1, 2), "1.0")]
        kwh, _, _ = electricity_statistics(
            parse_hourly_points(raw), ZERO, datetime(2026, 5, 1, 1, tzinfo=NZ)
        )
        assert starts(kwh) == [datetime(2026, 5, 1, h, tzinfo=NZ) for h in range(3)]
        assert sums(kwh) == pytest.approx([1.0, 1.0, 2.0])

    def test_points_in_the_same_hour_add_up(self):
        raw = [nz_point((2026, 5, 1, 0), "1.0"), nz_point((2026, 5, 1, 0), "2.0")]
        kwh, _, _ = electricity_statistics(parse_hourly_points(raw), ZERO)
        assert sums(kwh) == pytest.approx([3.0])

    def test_no_points_no_rows(self):
        assert electricity_statistics([], ZERO) == ([], [], [])

    @pytest.mark.parametrize(
        ("day", "hours"),
        [((2026, 9, 27), 23), ((2026, 4, 5), 25)],
        ids=["daylight saving starts", "daylight saving ends"],
    )
    def test_each_hour_once_across_daylight_saving(self, day, hours):
        """Stepping the wall clock would skip or repeat an hour on these days."""
        first = datetime(*day, tzinfo=NZ)
        last = datetime(*day, 23, tzinfo=NZ)
        raw = [nz_point((*day, 23), "1.0")]
        kwh, _, _ = electricity_statistics(parse_hourly_points(raw), ZERO, first)
        utc = [s["start"].astimezone(UTC) for s in kwh]
        assert len(utc) == len(set(utc)) == hours
        assert all(b - a == timedelta(hours=1) for a, b in zip(utc, utc[1:]))
        assert (utc[0], utc[-1]) == (first.astimezone(UTC), last.astimezone(UTC))


class TestKeptUsage:
    def test_changes_from_the_row_before_with_drops_as_zero(self):
        t = [datetime(2026, 5, 1, h, tzinfo=UTC) for h in range(4)]
        rows = {
            KWH_STATISTIC_ID: [(t[0], 11.0), (t[1], 9.0), (t[2], 12.0), (t[3], 13.0)]
        }
        changes, implausible = kept_changes(
            rows, {KWH_STATISTIC_ID: 10.0}, lambda start: start != t[3], CAPS
        )
        assert changes == {KWH_STATISTIC_ID: {t[0]: 1.0, t[1]: 0.0, t[2]: 3.0}}
        assert implausible == set()

    def test_no_change_measured_from_a_row_being_rewritten(self):
        """A drop on a rewritten day then the jump back on a kept day: the
        jump isn't usage."""
        t = [datetime(2026, 5, 1, h, tzinfo=UTC) for h in range(4)]
        rows = {KWH_STATISTIC_ID: [(t[0], 5.0), (t[1], 6.0), (t[2], 8.0), (t[3], 9.0)]}
        changes, _ = kept_changes(
            rows, {KWH_STATISTIC_ID: 0.0}, lambda start: start >= t[2], CAPS
        )
        assert changes == {KWH_STATISTIC_ID: {t[2]: 0.0, t[3]: 1.0}}

    @pytest.mark.parametrize(
        ("statistic_id", "cap"),
        [
            (KWH_STATISTIC_ID, 12.0),
            (DOLLAR_STATISTIC_ID, 5.0),
            (OFFPEAK_KWH_STATISTIC_ID, 10.0),
        ],
    )
    def test_jumps_above_the_cap_count_as_none(self, statistic_id, cap):
        t = [datetime(2026, 5, 1, h, tzinfo=UTC) for h in range(3)]
        rows = {
            statistic_id: [(t[0], cap), (t[1], 2 * cap + 0.01), (t[2], 2 * cap + 1)]
        }
        caps = kept_change_caps(
            parse_hourly_points([point("4.0", offpeak="0.5", dollars="0.80")])
        )
        assert caps[statistic_id] == cap
        changes, implausible = kept_changes(
            rows, {statistic_id: 0.0}, lambda start: True, caps
        )
        assert changes[statistic_id][t[0]] == cap
        assert changes[statistic_id][t[1]] == 0.0
        assert changes[statistic_id][t[2]] == pytest.approx(0.99)
        assert implausible == {t[1]}

    def test_caps_are_three_times_the_largest_hour_or_the_floor(self):
        points = parse_hourly_points(
            [point("7.0", offpeak="4.0", dollars="2.50"), point("1.0")]
        )
        assert kept_change_caps(points) == {
            KWH_STATISTIC_ID: 21.0,
            DOLLAR_STATISTIC_ID: 7.5,
            OFFPEAK_KWH_STATISTIC_ID: 12.0,
        }
        assert kept_change_caps([]) == {
            KWH_STATISTIC_ID: 10.0,
            DOLLAR_STATISTIC_ID: 5.0,
            OFFPEAK_KWH_STATISTIC_ID: 10.0,
        }

    def test_kept_hours_extend_every_statistic(self):
        raw = [nz_point((2026, 5, 1, 0), "1.0", offpeak="0.00")]
        later = datetime(2026, 5, 1, 2, tzinfo=NZ).astimezone(UTC)
        kwh, dollars, offpeak = electricity_statistics(
            parse_hourly_points(raw), ZERO, kept={KWH_STATISTIC_ID: {later: 2.0}}
        )
        assert sums(kwh) == pytest.approx([1.0, 1.0, 3.0])
        assert sums(dollars) == pytest.approx([0.1, 0.1, 0.1])
        assert sums(offpeak) == pytest.approx([0.0, 0.0, 0.0])

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ([], False),
            ([point(None), point("")], False),
            (["junk", None], False),
            ([point("0.00")], True),
            ([point(0)], True),
            ([point("1.5")], True),
        ],
    )
    def test_has_usage_data(self, raw, expected):
        assert has_usage_data(raw) is expected


class TestCurrency:
    def test_read_from_the_points(self):
        raw = [dict(point("1.0"), currency="AUD")]
        assert currency_of(parse_hourly_points(raw)) == "AUD"

    def test_last_named_currency_wins(self):
        raw = [dict(point("1"), currency="AUD"), dict(point("1"), currency=None)]
        assert currency_of(parse_hourly_points(raw)) == "AUD"

    def test_defaults_to_nzd(self):
        assert currency_of([]) == "NZD"


# ---------------------------------------------------------------------------
# Monthly gas points
# ---------------------------------------------------------------------------


class TestGasPoints:
    def test_null_dollar_value_does_not_matter(self):
        """Regression: gas points always have dollarValue: null."""
        (p,) = parse_gas_points([gas_point("733.543")])
        assert p.kwh == pytest.approx(733.543)

    def test_sorted_by_date(self):
        points = parse_gas_points(
            [
                gas_point("150.0", date="2025-08-01T00:00:00.000+1200"),
                gas_point("100.0", date="2025-07-01T00:00:00.000+1200"),
            ]
        )
        assert [p.kwh for p in points] == [100.0, 150.0]

    @pytest.mark.parametrize("value", [None, "", "0", 0])
    def test_months_without_usage_are_skipped(self, value):
        assert parse_gas_points([gas_point(value)]) == []

    def test_unreadable_points_are_skipped(self):
        points = parse_gas_points(
            [
                {"value": "5"},
                {"date": "nope", "value": "5"},
                {"date": "2025-07-01T00:00:00.000+1200", "value": "abc"},
                "not a dict",
                gas_point("40"),
            ]
        )
        assert [p.kwh for p in points] == [40.0]

    def test_currency(self):
        points = [GasPoint(start=datetime.now(UTC), kwh=1.0, currency="NZD")]
        assert currency_of(points) == "NZD"


class TestCumulative:
    def test_running_total_from_baseline(self):
        start = datetime(2025, 7, 1, tzinfo=UTC)
        stats = cumulative([(start, 100.0), (start + timedelta(days=31), 150.0)], 500.0)
        assert sums(stats) == pytest.approx([600.0, 750.0])
        assert stats[0]["start"] == start

    def test_nothing_in_nothing_out(self):
        assert cumulative([], 5.0) == []


# ---------------------------------------------------------------------------
# Reading and writing the recorder
# ---------------------------------------------------------------------------

HOUR0 = datetime(2026, 5, 1, 0, tzinfo=UTC)


async def write(hass, statistic_id, rows):
    """Record (start, sum) rows for an electricity statistic."""
    async_publish(
        hass,
        statistic_id,
        "Test",
        "kWh",
        "energy",
        [{"start": start, "sum": total} for start, total in rows],
    )
    await async_wait_recording_done(hass)


@HA_FIXTURES
class TestRecorder:
    async def test_publish_writes_sum_only_metadata(self, hass: HomeAssistant):
        async_publish(hass, DOLLAR_STATISTIC_ID, "Electricity Cost", "NZD", None, [])
        async_publish(
            hass,
            KWH_STATISTIC_ID,
            "Electricity Usage",
            "kWh",
            "energy",
            [{"start": HOUR0, "sum": 1.0}],
        )
        await async_wait_recording_done(hass)

        meta = await hass.async_add_executor_job(
            partial(
                get_metadata,
                hass,
                statistic_ids={KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID},
            )
        )
        kwh = meta[KWH_STATISTIC_ID][1]
        assert kwh["source"] == "contact_energy"
        assert kwh["name"] == "Electricity Usage"
        assert kwh["has_sum"] is True
        assert kwh["mean_type"] is StatisticMeanType.NONE
        assert (kwh["unit_of_measurement"], kwh["unit_class"]) == ("kWh", "energy")
        cost = meta[DOLLAR_STATISTIC_ID][1]
        assert (cost["unit_of_measurement"], cost["unit_class"]) == ("NZD", None)

    async def test_baseline_is_the_last_sum_before_the_window(self, hass):
        await write(
            hass,
            KWH_STATISTIC_ID,
            [
                (HOUR0, 5.0),
                (HOUR0 + timedelta(hours=1), 7.0),
                (HOUR0 + timedelta(hours=2), 9.0),
            ],
        )
        window_start = HOUR0 + timedelta(hours=2)

        baselines = await async_baseline_sums(
            hass, {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID}, window_start
        )

        assert baselines == {KWH_STATISTIC_ID: 7.0, DOLLAR_STATISTIC_ID: 0.0}

    async def test_nothing_recorded_means_zero(self, hass):
        assert await async_baseline_sums(hass, {KWH_STATISTIC_ID}, HOUR0) == {
            KWH_STATISTIC_ID: 0.0
        }

    async def test_baseline_lookback_is_bounded(self, hass):
        """Reading the whole history on every refresh would get slower every
        year: one 60-day query when it finds the total."""
        rows = {KWH_STATISTIC_ID: [{"start": 0.0, "sum": 3.0}]}
        with patch(
            "custom_components.contact_energy.statistics.statistics_during_period",
            return_value=rows,
        ) as during:
            await async_baseline_sums(hass, {KWH_STATISTIC_ID}, HOUR0)

        during.assert_called_once()
        _, start, end, ids, period, units, types = during.call_args.args
        assert (start, end) == (HOUR0 - BASELINE_LOOKBACK, HOUR0)
        assert timedelta(days=60) == BASELINE_LOOKBACK
        assert (ids, period, units, types) == (
            {KWH_STATISTIC_ID},
            "hour",
            None,
            {"sum"},
        )

    async def test_looks_further_back_only_for_what_is_missing(self, hass):
        def during(hass, start, end, ids, *args):
            if end - start == BASELINE_LOOKBACK:
                return {KWH_STATISTIC_ID: [{"start": 0.0, "sum": 3.0}]}
            return {}

        with patch(
            "custom_components.contact_energy.statistics.statistics_during_period",
            side_effect=during,
        ) as mock:
            baselines = await async_baseline_sums(
                hass, {KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID}, HOUR0
            )

        assert baselines == {KWH_STATISTIC_ID: 3.0, DOLLAR_STATISTIC_ID: 0.0}
        second = mock.call_args_list[1].args
        assert (second[1], second[3]) == (HOUR0 - LONG_LOOKBACK, {DOLLAR_STATISTIC_ID})
        assert timedelta(days=MAX_USAGE_DAYS) < LONG_LOOKBACK

    async def test_baseline_after_a_long_outage(self, hass):
        await write(hass, KWH_STATISTIC_ID, [(HOUR0 - timedelta(days=200), 42.0)])
        assert await async_baseline_sums(hass, {KWH_STATISTIC_ID}, HOUR0) == {
            KWH_STATISTIC_ID: 42.0
        }

    async def test_last_recorded_before(self, hass):
        assert await async_last_recorded_before(hass, KWH_STATISTIC_ID, HOUR0) is None
        for age in (timedelta(days=300), timedelta(days=30), timedelta(hours=1)):
            await write(hass, KWH_STATISTIC_ID, [(HOUR0 - age, 1.0)])
            assert (
                await async_last_recorded_before(hass, KWH_STATISTIC_ID, HOUR0)
                == HOUR0 - age
            )
        await write(hass, KWH_STATISTIC_ID, [(HOUR0, 2.0)])
        assert await async_last_recorded_before(
            hass, KWH_STATISTIC_ID, HOUR0
        ) == HOUR0 - timedelta(hours=1)

    async def test_baseline_ignores_rows_without_a_sum(self, hass):
        rows = {
            KWH_STATISTIC_ID: [{"start": 0.0, "sum": 7.0}, {"start": 1.0, "sum": None}]
        }
        with patch(
            "custom_components.contact_energy.statistics.statistics_during_period",
            return_value=rows,
        ):
            assert await async_baseline_sums(hass, {KWH_STATISTIC_ID}, HOUR0) == {
                KWH_STATISTIC_ID: 7.0
            }

    async def test_recorded_between(self, hass):
        await write(hass, KWH_STATISTIC_ID, [(HOUR0 + timedelta(hours=5), 1.0)])
        day = timedelta(days=1)

        assert await async_recorded_between(hass, KWH_STATISTIC_ID, HOUR0, HOUR0 + day)
        assert not await async_recorded_between(
            hass, KWH_STATISTIC_ID, HOUR0 + day, HOUR0 + 2 * day
        )
        assert not await async_recorded_between(
            hass, KWH_STATISTIC_ID, HOUR0 - day, HOUR0
        )
        assert not await async_recorded_between(
            hass, DOLLAR_STATISTIC_ID, HOUR0, HOUR0 + day
        )

    async def test_publishing_again_overwrites_the_same_hours(self, hass):
        await write(hass, KWH_STATISTIC_ID, [(HOUR0, 1.0)])
        await write(hass, KWH_STATISTIC_ID, [(HOUR0, 4.0)])

        rows = await hass.async_add_executor_job(
            statistics_during_period,
            hass,
            HOUR0,
            None,
            {KWH_STATISTIC_ID},
            "hour",
            None,
            {"sum"},
        )
        assert [r["sum"] for r in rows[KWH_STATISTIC_ID]] == [4.0]


class TestOffpeakHours:
    NZ_ZONE = ZoneInfo("Pacific/Auckland")

    def point(self, hour_utc, kwh, offpeak):
        return HourlyPoint(
            start=datetime(2026, 11, 29, hour_utc, tzinfo=UTC),
            kwh=kwh,
            dollars=None,
            offpeak_kwh=offpeak,
            currency=None,
        )

    def test_hours_are_in_the_given_zone_and_must_be_wholly_offpeak(self):
        points = [
            self.point(10, 1.0, 1.0),  # 23:00 NZDT, wholly off-peak
            self.point(11, 1.0, 0.4),  # 00:00, partly
            self.point(12, 0.0, 0.0),  # 01:00, nothing used
            self.point(13, 2.0, 2.5),  # 02:00, more than wholly
        ]
        assert offpeak_hours_of(points, self.NZ_ZONE) == frozenset({23, 2})

    def test_hours_without_usage_are_ignored(self):
        """A night with nothing used ("0.000") says nothing about the rate."""
        points = [self.point(10, 1.0, 1.0), self.point(10, 0.0, 0.0)]
        assert offpeak_hours_of(points, self.NZ_ZONE) == frozenset({23})

    def test_one_peak_point_makes_the_hour_peak(self):
        points = [self.point(10, 1.0, 1.0), self.point(10, 1.0, 0.0)]
        assert offpeak_hours_of(points, self.NZ_ZONE) == frozenset()

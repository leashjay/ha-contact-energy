"""Tests for the coordinator: refresh, gas, backfill and error mapping."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.contact_energy import (
    config_flow,  # noqa: F401  (registers the flow handler, as setup does)
    coordinator as coordinator_module,
    history as history_module,
)
from custom_components.contact_energy.api import (
    BillDetails,
    CannotConnect,
    ContactEnergyClient,
    InvalidAuth,
    NoAccount,
)
from custom_components.contact_energy.const import (
    DOLLAR_STATISTIC_ID,
    DOMAIN,
    GAS_DOLLAR_STATISTIC_ID,
    GAS_KWH_STATISTIC_ID,
    KWH_STATISTIC_ID,
    OFFPEAK_KWH_STATISTIC_ID,
    RECENT_DAYS,
    UPDATE_INTERVAL,
)
from custom_components.contact_energy.coordinator import (
    ContactEnergyCoordinator,
    gas_price_on,
    gas_prices_of,
    usage_days_of,
)
from custom_components.contact_energy.history import (
    contact_today,
    PROGRESS_NOTIFICATION_ID,
    contact_midnight,
)
from custom_components.contact_energy.statistics import async_publish

from .common import FakeClient, hour_point
from .conftest import HA_FIXTURES

pytestmark = HA_FIXTURES

TODAY = date(2026, 11, 30)
NOW = "2026-11-30 12:00:00+13:00"


def gas_point(value, month):
    return {
        "date": f"{month}-01T00:00:00.000+1300",
        "value": value,
        "dollarValue": None,
        "currency": "NZD",
    }


@pytest.fixture
async def nz(recorder_mock, hass: HomeAssistant, freezer):
    """New Zealand time, at noon on TODAY."""
    await hass.config.async_set_time_zone("Pacific/Auckland")
    freezer.move_to(NOW)


def make_entry(hass, data=None, options=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id="user@example.com",
        version=1,
        minor_version=2,
        data={"email": "user@example.com", "password": "pw", **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def make_coordinator(
    hass, client, *, gas_prices=None, **data
) -> ContactEnergyCoordinator:
    options = {} if gas_prices is None else {"gas_prices": gas_prices}
    return ContactEnergyCoordinator(hass, make_entry(hass, data, options), client)


def flat(price):
    """A gas price schedule with one price for all gas usage."""
    return [{"from": "2000-01-01", "price": price}]


def filling(hass, client, **data) -> ContactEnergyCoordinator:
    """A coordinator past setup: its refreshes fill gaps."""
    coordinator = make_coordinator(hass, client, **data)
    coordinator._fill_gaps = True
    return coordinator


async def recorded(hass, statistic_id):
    """All recorded (local start, sum) rows for a statistic."""
    await async_wait_recording_done(hass)
    rows = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2000, 1, 1, tzinfo=dt_util.UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return [
        (dt_util.as_local(dt_util.utc_from_timestamp(r["start"])), r["sum"])
        for r in rows.get(statistic_id, [])
    ]


async def record(hass, statistic_id, rows):
    async_publish(
        hass,
        statistic_id,
        "x",
        "kWh",
        "energy",
        [{"start": s, "sum": v} for s, v in rows],
    )
    await async_wait_recording_done(hass)


def local_midnight(day: date) -> datetime:
    """Start of a New Zealand day, where Contact's days start."""
    return contact_midnight(day)


def every_hour(first, usage, base=0.0):
    """Expected (start, sum) rows when every hour from `first` to the last
    hour in `usage` is written: usage maps an hour's start to what it adds,
    and every other hour carries the total forward."""
    usage = {t.astimezone(UTC): v for t, v in usage.items()}
    rows, total, hour = [], base, first.astimezone(UTC)
    while hour <= max(usage):
        total += usage.get(hour, 0.0)
        rows.append((hour, total))
        hour += timedelta(hours=1)
    return rows


def assert_rows(rows, expected):
    # Compared in UTC: Python never counts times in a repeated (daylight
    # saving) hour equal across time zones.
    assert [t.astimezone(UTC) for t, _ in rows] == [
        t.astimezone(UTC) for t, _ in expected
    ]
    assert [v for _, v in rows] == pytest.approx([v for _, v in expected])


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettings:
    async def test_polls_every_six_hours_without_redundant_updates(self, hass):
        coordinator = make_coordinator(hass, FakeClient())
        assert coordinator.update_interval == UPDATE_INTERVAL == timedelta(hours=6)
        assert coordinator.always_update is False
        assert coordinator.config_entry.domain == DOMAIN

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [(0, 1), (-5, 1), (100000, 365), ("junk", 90), (None, 90), ("30", 30)],
    )
    async def test_usage_days_is_clamped(self, hass, configured, expected):
        assert usage_days_of(make_entry(hass, options={"usage_days": configured})) == (
            expected
        )

    async def test_usage_days_falls_back_to_setup_data_then_default(self, hass):
        assert usage_days_of(make_entry(hass, data={"usage_days": 5})) == 5
        assert usage_days_of(make_entry(hass)) == 90

    async def test_options_win_over_setup_data(self, hass):
        coordinator = ContactEnergyCoordinator(
            hass,
            make_entry(
                hass,
                data={"usage_days": 10, "enable_gas": False},
                options={
                    "usage_days": 365,
                    "enable_gas": True,
                    "gas_prices": flat(0.15),
                },
            ),
            FakeClient(),
        )
        assert (
            coordinator.usage_days,
            coordinator.enable_gas,
            coordinator.gas_prices,
        ) == (365, True, [(date(2000, 1, 1), 0.15)])

    async def test_gas_prices_are_read_sorted_and_bad_entries_dropped(self, hass):
        entry = make_entry(
            hass,
            options={
                "gas_prices": [
                    {"from": "2026-07-01", "price": "0.2"},
                    {"from": "2025-01-01", "price": 0.1},
                    {"from": "not a date", "price": 0.3},
                    {"from": "2026-01-01", "price": "x"},
                    {"from": "2026-02-01", "price": -1},
                    {"from": "2026-03-01", "price": float("nan")},
                    {"price": 0.4},
                    "junk",
                ]
            },
        )
        assert gas_prices_of(entry) == [
            (date(2025, 1, 1), 0.1),
            (date(2026, 7, 1), pytest.approx(0.2)),
        ]

    @pytest.mark.parametrize("options", [{}, {"gas_prices": None}, {"gas_prices": {}}])
    async def test_no_gas_prices(self, hass, options):
        assert gas_prices_of(make_entry(hass, options=options)) == []

    async def test_price_on_a_day_is_the_latest_change_on_or_before_it(self):
        schedule = [(date(2026, 1, 1), 0.1), (date(2026, 7, 1), 0.2)]
        assert gas_price_on(schedule, date(2025, 12, 31)) is None
        assert gas_price_on(schedule, date(2026, 1, 1)) == 0.1
        assert gas_price_on(schedule, date(2026, 6, 30)) == 0.1
        assert gas_price_on(schedule, date(2026, 7, 1)) == 0.2
        assert gas_price_on(schedule, date(2030, 1, 1)) == 0.2
        assert gas_price_on([], date(2026, 1, 1)) is None


# ---------------------------------------------------------------------------
# Scheduled refresh: electricity
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("nz")
class TestRefreshElectricity:
    async def test_each_day_is_asked_for_with_the_last_day(self, hass):
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=365)._async_update_data()
        assert client.throughs == [TODAY - timedelta(days=1)] * RECENT_DAYS

    async def test_each_run_forgets_the_last_runs_range(self, hass):
        client = FakeClient()
        coordinator = make_coordinator(hass, client, usage_days=1)
        await coordinator._async_update_data()
        await coordinator._async_update_data()
        assert client.forgets == 2

    async def test_fetches_the_last_seven_days_ending_yesterday(self, hass):
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=365)._async_update_data()
        assert client.days == [TODAY - timedelta(days=d) for d in range(7, 0, -1)]
        assert client.sign_in_calls == 1

    async def test_fewer_days_when_fewer_are_configured(self, hass):
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=3)._async_update_data()
        assert client.days == [TODAY - timedelta(days=d) for d in (3, 2, 1)]

    async def test_writes_running_totals_across_days(self, hass):
        client = FakeClient()
        d1, d2 = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
        client.hourly = {
            d1: [hour_point(d1, 0, "1.0", dollars="0.50", offpeak="0.4")],
            d2: [
                hour_point(d2, 0, "2.0", dollars=None, offpeak="2.0"),
                hour_point(d2, 1, "3.0", dollars="1.00"),
            ],
        }

        await make_coordinator(hass, client, usage_days=2)._async_update_data()

        m1, m2 = local_midnight(d1), local_midnight(d2)
        h1 = m2 + timedelta(hours=1)
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            every_hour(m1, {m1: 1.0, m2: 2.0, h1: 3.0}),
        )
        assert_rows(
            await recorded(hass, DOLLAR_STATISTIC_ID),
            every_hour(m1, {m1: 0.50, m2: 0.0, h1: 1.00}),
        )
        assert_rows(
            await recorded(hass, OFFPEAK_KWH_STATISTIC_ID),
            every_hour(m1, {m1: 0.4, m2: 2.0, h1: 0.0}),
        )

    async def test_continues_from_the_total_recorded_before_the_window(self, hass):
        """A refresh rewrites only its window; restarting at zero would
        corrupt everything recorded before it."""
        window_start = local_midnight(TODAY - timedelta(days=1))
        await record(
            hass, KWH_STATISTIC_ID, [(window_start - timedelta(hours=1), 500.0)]
        )
        client = FakeClient()
        day = TODAY - timedelta(days=1)
        client.hourly = {day: [hour_point(day, 0, "2.0")]}

        await make_coordinator(hass, client, usage_days=1)._async_update_data()

        assert [v for _, v in await recorded(hass, KWH_STATISTIC_ID)] == [500.0, 502.0]

    async def test_every_hour_is_rewritten_up_to_the_last_point(self, hass):
        """A row recorded earlier in an hour that now has no usage (an older
        version's, or from before Contact revised the day) would be out of
        step with the rows around it: a negative bar in the Energy Dashboard."""
        day = TODAY - timedelta(days=1)
        midnight = local_midnight(day)
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (midnight - timedelta(hours=1), 10.0),
                (midnight + timedelta(hours=1), 99.0),
                (midnight + timedelta(hours=2), 3.0),
                (midnight + timedelta(hours=9), 4.5),
                (midnight + timedelta(hours=10), 6.0),
            ],
        )
        client = FakeClient()
        client.hourly = {day: [hour_point(day, 0, "1.0"), hour_point(day, 5, "2.0")]}

        await make_coordinator(hass, client, usage_days=1)._async_update_data()

        # Hours after the last point (not published by Contact yet) keep
        # their recorded usage on the new total: none for the first, whose
        # row before is being rewritten, then 1.5.
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            [(midnight - timedelta(hours=1), 10.0)]
            + every_hour(
                midnight,
                {
                    midnight: 1.0,
                    midnight + timedelta(hours=5): 2.0,
                    midnight + timedelta(hours=9): 0.0,
                    midnight + timedelta(hours=10): 1.5,
                },
                base=10.0,
            ),
        )

    @pytest.mark.parametrize(
        ("middle", "total"),
        [
            ([], 21.0),
            ([dict(hour_point(TODAY - timedelta(days=4), 0, "1"), value=None)], 21.0),
            ([hour_point(TODAY - timedelta(days=4), 0, "0.00")], 18.0),
            ([dict(hour_point(TODAY - timedelta(days=4), 0, "1"), value=0)], 18.0),
        ],
        ids=["empty answer", "no values", "zero text", "zero number"],
    )
    async def test_a_middle_day_contact_returns_nothing_for(self, hass, middle, total):
        """An empty answer says nothing about the day, so its recorded usage
        is kept; hours with a value of 0 say it had none. (Usage at noon: a
        kept day's first hour is measured from a rewritten row, so counts 0.)"""
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = {d: [hour_point(d, 12, "3.0")] for d in days}
        coordinator = make_coordinator(hass, client, usage_days=RECENT_DAYS)
        await coordinator._async_update_data()

        client.hourly[days[3]] = middle
        await coordinator._async_update_data()

        rows = await recorded(hass, KWH_STATISTIC_ID)
        assert rows[-1][1] == total
        assert [t.astimezone(UTC) for t, _ in rows] == [
            t for t, _ in every_hour(contact_midnight(days[0]), {rows[-1][0]: 0})
        ]
        await totals_never_drop(hass)

    async def test_an_empty_day_with_nothing_recorded_stays_flat(self, hass):
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days, value="3.0")
        client.hourly[days[3]] = []

        await make_coordinator(
            hass, client, usage_days=RECENT_DAYS
        )._async_update_data()

        assert (await recorded(hass, KWH_STATISTIC_ID))[-1][1] == 18.0

    async def test_kept_usage_loses_its_drops(self, hass):
        day = TODAY - timedelta(days=2)
        midnight = local_midnight(day)
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (midnight - timedelta(hours=1), 10.0),
                (midnight + timedelta(hours=1), 12.0),
                (midnight + timedelta(hours=2), 8.0),
                (midnight + timedelta(hours=3), 9.0),
            ],
        )
        client = FakeClient()
        yesterday = TODAY - timedelta(days=1)
        client.hourly = {day: [], yesterday: [hour_point(yesterday, 0, "1.0")]}

        await make_coordinator(hass, client, usage_days=2)._async_update_data()

        hour = timedelta(hours=1)
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            [(midnight - hour, 10.0)]
            + every_hour(
                midnight,
                {
                    midnight + hour: 2.0,
                    midnight + 2 * hour: 0.0,
                    midnight + 3 * hour: 1.0,
                    local_midnight(yesterday): 1.0,
                },
                base=10.0,
            ),
        )

    async def test_publishes_all_three_statistics(self, hass):
        client = FakeClient()
        day = TODAY - timedelta(days=1)
        client.hourly = {day: [hour_point(day, 0, "1.0", dollars=None)]}
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(hass, client, usage_days=1)._async_update_data()

        assert [c.args[1:5] for c in publish.call_args_list] == [
            (KWH_STATISTIC_ID, "Electricity Usage", "kWh", "energy"),
            (DOLLAR_STATISTIC_ID, "Electricity Cost", "NZD", None),
            (OFFPEAK_KWH_STATISTIC_ID, "Special Rates", "kWh", "energy"),
        ]
        assert [len(c.args[5]) for c in publish.call_args_list] == [1, 1, 1]

    async def test_nothing_fetched_writes_nothing(self, hass):
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(
                hass, FakeClient(), usage_days=3
            )._async_update_data()
        publish.assert_not_called()

    async def test_cost_unit_is_the_currency_in_the_data(self, hass):
        client = FakeClient()
        day = TODAY - timedelta(days=1)
        client.hourly = {day: [dict(hour_point(day, 0, "1.0"), currency="AUD")]}
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(hass, client, usage_days=1)._async_update_data()
        assert publish.call_args_list[1].args[3] == "AUD"

    async def test_requests_are_spaced(self, hass):
        sleep = AsyncMock()
        with (
            patch.object(coordinator_module, "REQUEST_SPACING_SECONDS", 0.2),
            patch.object(coordinator_module.asyncio, "sleep", sleep),
        ):
            await make_coordinator(
                hass, FakeClient(), usage_days=7
            )._async_update_data()
        assert [c.args for c in sleep.call_args_list] == [(0.2,)] * 6

    async def test_a_failed_day_keeps_the_days_before_it(self, hass):
        """A day that keeps failing mustn't block the days before it, and
        nothing after it is written, so the totals never skip a day."""
        client = FakeClient()
        days = [TODAY - timedelta(days=d) for d in (3, 2, 1)]
        client.hourly = {d: [hour_point(d, 0, "1.0")] for d in days}
        client.errors[days[1]] = CannotConnect()

        with pytest.raises(UpdateFailed):
            await make_coordinator(hass, client, usage_days=3)._async_update_data()

        assert client.days == days[:2]
        assert await recorded(hass, KWH_STATISTIC_ID) == [
            (local_midnight(days[0]), 1.0)
        ]

    async def test_regular_refresh_never_shows_progress(self, hass):
        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(
                hass, FakeClient(), usage_days=40
            )._async_update_data()
        notify.async_create.assert_not_called()
        notify.async_dismiss.assert_not_called()


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("nz")
class TestErrors:
    @pytest.mark.parametrize("where", ["sign_in", TODAY - timedelta(days=1), "gas"])
    async def test_refused_password_asks_to_sign_in_again(self, hass, where):
        client = FakeClient(gas=True)
        client.errors[where] = InvalidAuth()
        with pytest.raises(ConfigEntryAuthFailed):
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True
            )._async_update_data()

    @pytest.mark.parametrize("where", ["sign_in", TODAY - timedelta(days=1)])
    async def test_connection_failures_are_update_failed(self, hass, where):
        client = FakeClient(gas=True)
        client.errors[where] = CannotConnect()
        with pytest.raises(UpdateFailed):
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True
            )._async_update_data()

    @pytest.mark.parametrize("where", ["sign_in", TODAY - timedelta(days=1)])
    async def test_no_account_is_a_config_entry_error(self, hass, where):
        client = FakeClient(gas=True)
        client.errors[where] = NoAccount()
        with pytest.raises(ConfigEntryError):
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True
            )._async_update_data()

    @pytest.mark.usefixtures("nz")
    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    async def test_gas_failure_is_logged_and_electricity_still_written(
        self, hass, error, caplog
    ):
        client = FakeClient(gas=True)
        yesterday = TODAY - timedelta(days=1)
        client.hourly = {yesterday: [hour_point(yesterday, 0, "1.5", dollars="0.40")]}
        client.errors["gas"] = error
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True
        )._async_update_data()
        assert [v for _, v in await recorded(hass, KWH_STATISTIC_ID)] == (
            pytest.approx([1.5])
        )
        assert "Gas usage is unavailable" in caplog.text

    async def test_gas_failure_is_logged_once_and_recovery_once(self, hass, caplog):
        client = FakeClient(gas=True)
        client.errors["gas"] = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=1, enable_gas=True)

        def logged(level):
            return [
                r.getMessage()
                for r in caplog.records
                if r.levelno == level and "Gas usage" in r.getMessage()
            ]

        for _ in range(3):
            await coordinator._async_update_data()
        del client.errors["gas"]
        for _ in range(2):
            await coordinator._async_update_data()

        assert logged(logging.WARNING) == [
            "Gas usage is unavailable; it will be tried again at each update"
        ]
        assert logged(logging.INFO) == ["Gas usage is available again"]

    async def test_auth_failure_starts_reauth_from_a_scheduled_refresh(self, hass):
        client = FakeClient()
        coordinator = make_coordinator(hass, client, usage_days=1)
        client.errors["sign_in"] = InvalidAuth()

        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert coordinator.last_update_success is False
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]

    async def test_messages_do_not_contain_the_login(self, hass):
        client = FakeClient()
        client.errors["sign_in"] = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=1)
        with pytest.raises(UpdateFailed) as err:
            await coordinator._async_update_data()
        assert "user@example.com" not in str(err.value)


# ---------------------------------------------------------------------------
# Scheduled refresh: gas
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("nz")
class TestRefreshGas:
    async def test_not_fetched_when_gas_is_off(self, hass):
        client = FakeClient(gas=True)
        await make_coordinator(hass, client, usage_days=1)._async_update_data()
        assert client.gas_requests == []

    async def test_skipped_without_a_gas_contract(self, hass):
        client = FakeClient(gas=False)
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True
        )._async_update_data()
        assert client.gas_requests == []

    async def test_fetches_24_months_in_one_request(self, hass):
        client = FakeClient(gas=True)
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True
        )._async_update_data()
        assert client.gas_requests == [(TODAY - timedelta(days=720), TODAY)]

    async def test_writes_usage_only_without_a_price(self, hass):
        client = FakeClient(gas=True)
        client.gas = [gas_point("150.0", "2026-08"), gas_point("100.0", "2026-07")]
        with patch.object(
            coordinator_module, "async_publish", wraps=async_publish
        ) as publish:
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True
            )._async_update_data()

        gas_calls = [c for c in publish.call_args_list if "gas" in c.args[1]]
        assert [c.args[1:5] for c in gas_calls] == [
            (GAS_KWH_STATISTIC_ID, "Gas Usage", "kWh", "energy")
        ]
        assert [v for _, v in await recorded(hass, GAS_KWH_STATISTIC_ID)] == [
            100.0,
            250.0,
        ]
        assert await recorded(hass, GAS_DOLLAR_STATISTIC_ID) == []

    async def test_writes_cost_from_the_configured_price(self, hass):
        client = FakeClient(gas=True)
        client.gas = [gas_point("100.0", "2026-07"), gas_point("150.0", "2026-08")]
        with patch.object(
            coordinator_module, "async_publish", wraps=async_publish
        ) as publish:
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.10)
            )._async_update_data()

        cost = [
            c for c in publish.call_args_list if c.args[1] == GAS_DOLLAR_STATISTIC_ID
        ]
        assert cost[0].args[2:5] == ("Gas Cost", "NZD", None)
        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([10.0, 25.0])
        )

    async def test_continues_from_the_recorded_totals(self, hass):
        """Regression: rewriting the whole window from zero stored the oldest
        month as negative usage once the window moved past the first month."""
        before = local_midnight(date(2026, 6, 1))
        await record(hass, GAS_KWH_STATISTIC_ID, [(before, 500.0)])
        async_publish(
            hass,
            GAS_DOLLAR_STATISTIC_ID,
            "Gas Cost",
            "NZD",
            None,
            [{"start": before, "sum": 90.0}],
        )
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-07")]

        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.1)
        )._async_update_data()

        assert (await recorded(hass, GAS_KWH_STATISTIC_ID))[-1][1] == pytest.approx(600)
        assert (await recorded(hass, GAS_DOLLAR_STATISTIC_ID))[-1][1] == (
            pytest.approx(100)
        )

    async def test_month_before_the_window_is_not_counted_twice(self, hass):
        """Contact can return the month containing the first day asked for,
        dated the 1st, before the window. Repeated refreshes must not grow."""
        client = FakeClient(gas=True)
        first = TODAY - timedelta(days=720)
        assert first.day != 1
        client.gas = [
            gas_point("100.0", first.strftime("%Y-%m")),
            gas_point("50.0", "2026-07"),
        ]
        coordinator = make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.1)
        )

        for _ in range(3):
            await coordinator._async_update_data()
            assert [v for _, v in await recorded(hass, GAS_KWH_STATISTIC_ID)] == [
                100.0,
                150.0,
            ]
            assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
                pytest.approx([10.0, 15.0])
            )

    async def test_each_month_is_costed_at_the_price_in_effect_then(self, hass):
        client = FakeClient(gas=True)
        client.gas = [
            gas_point("100", "2026-06"),
            gas_point("100", "2026-07"),
            gas_point("100", "2026-08"),
        ]
        schedule = [
            {"from": "2026-07-01", "price": 0.2},
            {"from": "2026-01-01", "price": 0.1},
        ]
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=schedule
        )._async_update_data()

        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([10.0, 30.0, 50.0])
        )

    async def test_a_change_mid_month_applies_from_the_next_month(self, hass):
        """Gas arrives as whole months dated the 1st: a month is costed at
        the price on its first day."""
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-07"), gas_point("100", "2026-08")]
        schedule = [
            {"from": "2026-01-01", "price": 0.1},
            {"from": "2026-07-15", "price": 0.2},
        ]
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=schedule
        )._async_update_data()

        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([10.0, 30.0])
        )

    @pytest.mark.parametrize("time_zone", ["UTC", "America/New_York"])
    async def test_months_are_the_dates_contact_gives(self, hass, time_zone):
        """1 July NZ time is still 30 June in UTC and New York; and gas_point
        dates July with +13:00, which is 30 June 23:00 in NZ winter time."""
        await hass.config.async_set_time_zone(time_zone)
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-07")]
        await make_coordinator(
            hass,
            client,
            usage_days=1,
            enable_gas=True,
            gas_prices=[{"from": "2026-07-01", "price": 0.2}],
        )._async_update_data()

        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([20.0])
        )

    async def test_months_before_the_first_price_cost_nothing(self, hass):
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-06"), gas_point("100", "2026-07")]
        await make_coordinator(
            hass,
            client,
            usage_days=1,
            enable_gas=True,
            gas_prices=[{"from": "2026-07-01", "price": 0.2}],
        )._async_update_data()

        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([0.0, 20.0])
        )
        assert [v for _, v in await recorded(hass, GAS_KWH_STATISTIC_ID)] == [
            100.0,
            200.0,
        ]

    async def test_totals_stay_continuous_across_refreshes_and_changes(self, hass):
        """Refreshing again gives the same totals, and changing the schedule
        rewrites past months at their own prices without a jump."""
        before = local_midnight(date(2026, 5, 1))
        await record(hass, GAS_KWH_STATISTIC_ID, [(before, 1000.0)])
        async_publish(
            hass,
            GAS_DOLLAR_STATISTIC_ID,
            "Gas Cost",
            "NZD",
            None,
            [{"start": before, "sum": 50.0}],
        )
        client = FakeClient(gas=True)
        client.gas = [
            gas_point("100", "2026-06"),
            gas_point("100", "2026-07"),
            gas_point("100", "2026-08"),
        ]
        old = make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.1)
        )
        for _ in range(3):
            await old._async_update_data()
            assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
                pytest.approx([50.0, 60.0, 70.0, 80.0])
            )

        changed = make_coordinator(
            hass,
            client,
            usage_days=1,
            enable_gas=True,
            gas_prices=[*flat(0.1), {"from": "2026-07-01", "price": 0.3}],
        )
        for _ in range(3):
            await changed._async_update_data()
            assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
                pytest.approx([50.0, 60.0, 90.0, 120.0])
            )

        # Removing the change puts the months back at the earlier price.
        await old._async_update_data()
        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([50.0, 60.0, 70.0, 80.0])
        )

    async def test_removing_the_last_price_writes_no_cost(self, hass):
        """Without this the old totals would stay, still charging the old
        price, while the options say those months now cost nothing."""
        before = local_midnight(date(2026, 5, 1))
        async_publish(
            hass,
            GAS_DOLLAR_STATISTIC_ID,
            "Gas Cost",
            "NZD",
            None,
            [{"start": before, "sum": 50.0}],
        )
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-06"), gas_point("100", "2026-07")]
        await make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.1)
        )._async_update_data()
        assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
            pytest.approx([50.0, 60.0, 70.0])
        )

        removed = make_coordinator(
            hass, client, usage_days=1, enable_gas=True, gas_prices=[]
        )
        for _ in range(2):
            await removed._async_update_data()
            assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
                pytest.approx([50.0, 50.0, 50.0])
            )

    async def test_no_cost_written_if_none_was_ever_recorded(self, hass):
        before = local_midnight(date(2026, 5, 1))
        await record(hass, GAS_DOLLAR_STATISTIC_ID, [(before, 5.0)])
        client = FakeClient(gas=True)
        client.gas = [gas_point("100", "2026-06")]
        with patch.object(
            coordinator_module, "async_publish", wraps=async_publish
        ) as publish:
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True
            )._async_update_data()
        assert GAS_DOLLAR_STATISTIC_ID not in [c.args[1] for c in publish.mock_calls]

    async def test_empty_answer_writes_nothing(self, hass):
        client = FakeClient(gas=True)
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True, gas_prices=flat(0.1)
            )._async_update_data()
        assert not [c for c in publish.call_args_list if "gas" in c.args[1]]


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


async def record_days(hass, *days):
    """Record one hour of electricity on each of these days."""
    await record(
        hass,
        KWH_STATISTIC_ID,
        [
            (local_midnight(d) + timedelta(hours=5), float(i))
            for i, d in enumerate(days)
        ],
    )


@pytest.mark.usefixtures("nz")
class TestBackfill:
    async def test_nothing_to_do_within_the_refresh_window(self, hass):
        client = FakeClient()
        with patch.object(history_module, "async_recorded_between") as check:
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            ).async_backfill()
        check.assert_not_called()
        assert client.days == []

    async def test_loads_the_whole_window_when_nothing_is_recorded(self, hass):
        client = FakeClient()
        first = TODAY - timedelta(days=365)
        client.hourly = {first: [hour_point(first, 0, "2.0")]}

        await make_coordinator(hass, client, usage_days=365).async_backfill()

        assert len(client.days) == 365
        assert (client.days[0], client.days[-1]) == (first, TODAY - timedelta(days=1))
        assert await recorded(hass, KWH_STATISTIC_ID) == [(local_midnight(first), 2.0)]

    async def test_skipped_when_the_window_is_already_recorded(self, hass):
        await record_days(
            hass, TODAY - timedelta(days=90), TODAY - timedelta(days=RECENT_DAYS + 1)
        )
        client = FakeClient()

        await make_coordinator(hass, client, usage_days=90).async_backfill()

        assert client.days == []

    async def test_skipped_when_older_history_is_recorded_too(self, hass):
        await record_days(
            hass,
            TODAY - timedelta(days=400),
            TODAY - timedelta(days=90),
            TODAY - timedelta(days=RECENT_DAYS + 1),
        )
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=90).async_backfill()
        assert client.days == []

    async def test_runs_when_the_window_was_made_longer(self, hass):
        await record_days(
            hass, TODAY - timedelta(days=90), TODAY - timedelta(days=RECENT_DAYS + 1)
        )
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=120).async_backfill()
        assert len(client.days) == 120

    async def test_a_first_day_without_usage_does_not_force_a_refetch(self, hass):
        """A day with no usage has no rows; any hour in the first few days of
        the window counts."""
        await record_days(hass, TODAY - timedelta(days=88))
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=90).async_backfill()
        assert client.days == []

    async def test_runs_when_only_later_days_are_recorded(self, hass):
        await record_days(hass, TODAY - timedelta(days=80))
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=90).async_backfill()
        assert len(client.days) == 90

    async def test_rewrites_seeded_from_the_baseline(self, hass):
        start = local_midnight(TODAY - timedelta(days=10))
        await record(hass, KWH_STATISTIC_ID, [(start - timedelta(hours=1), 100.0)])
        client = FakeClient()
        days = [TODAY - timedelta(days=d) for d in (10, 1)]
        client.hourly = {d: [hour_point(d, 3, "1.5")] for d in days}

        await make_coordinator(hass, client, usage_days=10).async_backfill()

        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            [(start - timedelta(hours=1), 100.0)]
            + every_hour(
                start,
                {local_midnight(d) + timedelta(hours=3): 1.5 for d in days},
                base=100.0,
            ),
        )

    async def test_shows_and_dismisses_progress(self, hass):
        with patch.object(history_module, "persistent_notification") as notify:
            coordinator = make_coordinator(hass, FakeClient(), usage_days=40)
            await coordinator.async_backfill()

        messages = [c.args[1] for c in notify.async_create.call_args_list]
        assert messages == [
            "Fetched 1 of 40 days (2%).",
            "Fetched 21 of 40 days (52%).",
            "Fetched 40 of 40 days (100%).",
        ]
        kwargs = notify.async_create.call_args_list[0].kwargs
        assert kwargs == {
            "title": "Contact Energy — loading usage history",
            "notification_id": PROGRESS_NOTIFICATION_ID,
        }
        assert PROGRESS_NOTIFICATION_ID == "contact_energy_usage_backfill"
        notify.async_dismiss.assert_called_once_with(hass, PROGRESS_NOTIFICATION_ID)

    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    async def test_failure_keeps_the_days_before_it(self, hass, error, caplog):
        client = FakeClient()
        first, after = TODAY - timedelta(days=30), TODAY - timedelta(days=2)
        client.hourly = {d: [hour_point(d, 0, "2.0")] for d in (first, after)}
        client.errors[TODAY - timedelta(days=3)] = error

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client, usage_days=30).async_backfill()

        assert await recorded(hass, KWH_STATISTIC_ID) == [(local_midnight(first), 2.0)]
        assert "Loading usage history stopped" in caplog.text
        notify.async_dismiss.assert_called_once()

    async def test_next_refresh_fills_what_a_failed_backfill_missed(self, hass):
        client = FakeClient()
        days = [TODAY - timedelta(days=d) for d in range(30, 0, -1)]
        client.hourly = {d: [hour_point(d, 0, "1.0")] for d in days}
        client.errors[days[10]] = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()

        del client.errors[days[10]]
        client.days.clear()
        coordinator._fill_gaps = True
        await coordinator._async_update_data()

        assert client.days == days[9:]
        await assert_continuous(hass, days)

    async def test_refused_password_starts_reauth(self, hass):
        client = FakeClient()
        client.errors[TODAY - timedelta(days=3)] = InvalidAuth()

        await make_coordinator(hass, client, usage_days=30).async_backfill()
        await hass.async_block_till_done()

        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        assert await recorded(hass, KWH_STATISTIC_ID) == []

    async def test_refresh_waits_for_the_backfill(self, hass):
        """Both rewrite the same statistics from a baseline read first, so
        they must not run at the same time."""
        events: list[str] = []
        client = FakeClient()
        client.hourly = {
            TODAY - timedelta(days=d): [hour_point(TODAY - timedelta(days=d), 0, "1")]
            for d in range(1, 11)
        }
        client.events = events
        coordinator = make_coordinator(hass, client, usage_days=10)
        real_publish = async_publish

        def publish(*args):
            events.append("publish")
            real_publish(*args)

        with patch.object(coordinator_module, "async_publish", publish):
            await asyncio.gather(
                coordinator.async_backfill(), coordinator._async_update_data()
            )

        assert events == (
            ["fetch"] * 10
            + ["publish"] * 3
            + ["fetch"] * RECENT_DAYS
            + ["publish"] * 3
            + ["bill"]
        )


def test_fake_client_matches_the_real_one():
    """Keep FakeClient honest: the coordinator only uses these."""
    for name in (
        "ensure_signed_in",
        "fetch_hourly_usage",
        "fetch_gas_usage",
        "fetch_bill_details",
        "forget_range",
        "session",
    ):
        assert hasattr(ContactEnergyClient, name)


# ---------------------------------------------------------------------------
# Contact's days are New Zealand days, whatever Home Assistant's time zone
# ---------------------------------------------------------------------------


def full_days(*days):
    """Hourly points of 1 kWh for every hour of these NZ days."""
    return {d: [hour_point(d, h, "1.0") for h in range(24)] for d in days}


@pytest.mark.parametrize(
    "time_zone", ["Pacific/Auckland", "UTC", "America/New_York", "Asia/Tokyo"]
)
async def test_repeated_refreshes_give_the_same_totals_in_any_time_zone(
    recorder_mock, hass, freezer, time_zone
):
    """Regression: with Home Assistant in UTC the window started after the
    first NZ hours fetched, so each refresh counted them again (14, 15, 16…)."""
    await hass.config.async_set_time_zone(time_zone)
    freezer.move_to(NOW)
    days = [TODAY - timedelta(days=d) for d in range(RECENT_DAYS, 0, -1)]
    before = contact_midnight(days[0]) - timedelta(hours=1)
    await record(hass, KWH_STATISTIC_ID, [(before, 100.0)])
    client = FakeClient()
    client.hourly = full_days(*days)
    coordinator = make_coordinator(hass, client, usage_days=RECENT_DAYS)

    for _ in range(3):
        client.days.clear()
        await coordinator._async_update_data()
        assert client.days == days
        rows = await recorded(hass, KWH_STATISTIC_ID)
        assert rows[1][0] == contact_midnight(days[0])
        assert rows[-1][1] == 100.0 + 24 * RECENT_DAYS
        assert len(rows) == 1 + 24 * RECENT_DAYS


@pytest.mark.parametrize("time_zone", ["UTC", "America/New_York"])
async def test_backfill_check_uses_new_zealand_days(
    recorder_mock, hass, freezer, time_zone
):
    await hass.config.async_set_time_zone(time_zone)
    freezer.move_to(NOW)
    await record(
        hass, KWH_STATISTIC_ID, [(contact_midnight(TODAY - timedelta(days=30)), 1.0)]
    )
    client = FakeClient()
    await make_coordinator(hass, client, usage_days=30).async_backfill()
    assert client.days == []


# ---------------------------------------------------------------------------
# Outages: gaps and baselines
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("nz")
class TestOutages:
    async def test_no_gap_fetches_the_usual_days(self, hass):
        start = contact_midnight(TODAY - timedelta(days=RECENT_DAYS))
        await record(hass, KWH_STATISTIC_ID, [(start - timedelta(hours=1), 5.0)])
        client = FakeClient()
        await filling(hass, client, usage_days=90)._async_update_data()
        assert len(client.days) == RECENT_DAYS

    async def test_nothing_recorded_leaves_history_to_the_backfill(self, hass):
        client = FakeClient()
        await filling(hass, client, usage_days=90)._async_update_data()
        assert len(client.days) == RECENT_DAYS

    async def test_gap_after_an_outage_is_filled(self, hass):
        """Contact was unreachable for 20 days while Home Assistant ran."""
        last_day = TODAY - timedelta(days=21)
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(contact_midnight(last_day) + timedelta(hours=23), 50.0)],
        )
        client = FakeClient()
        days = [TODAY - timedelta(days=d) for d in range(21, 0, -1)]
        client.hourly = {d: [hour_point(d, 0, "1.0")] for d in days[1:]}

        await filling(hass, client, usage_days=90)._async_update_data()

        assert client.days == days
        # The day of the newest recorded hour returned nothing, so keeps its
        # recorded usage: but 50 kWh in one hour (with nothing before it) is
        # more than any real hour, so it counts as none.
        late = contact_midnight(last_day) + timedelta(hours=23)
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            every_hour(
                contact_midnight(last_day),
                {late: 0.0} | {contact_midnight(d): 1.0 for d in days[1:]},
            ),
        )

    async def test_gap_filling_is_bounded_by_the_configured_days(self, hass):
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(contact_midnight(TODAY - timedelta(days=40)), 1.0)],
        )
        client = FakeClient()
        await filling(hass, client, usage_days=20)._async_update_data()
        assert len(client.days) == 20

    async def test_totals_survive_an_outage_longer_than_the_lookback(self, hass):
        """Nothing in the usual 60-day lookback: look further back rather than
        restart at 0 (a large negative step)."""
        day = TODAY - timedelta(days=1)
        old = contact_midnight(day) - timedelta(days=100)
        await record(hass, KWH_STATISTIC_ID, [(old, 500.0)])
        client = FakeClient()
        client.hourly = {day: [hour_point(day, 0, "2.0")]}

        await make_coordinator(hass, client, usage_days=1)._async_update_data()

        assert [v for _, v in await recorded(hass, KWH_STATISTIC_ID)] == [500.0, 502.0]


# ---------------------------------------------------------------------------
# End to end with the real client against a mocked Contact API
# ---------------------------------------------------------------------------


async def test_real_client_end_to_end(recorder_mock, hass, freezer, requests_mock):
    """Sign-in, contract probe, a refresh and gas, through ContactEnergyClient."""
    from custom_components.contact_energy.api import URL_BASE

    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(NOW)
    login = requests_mock.post(f"{URL_BASE}/login/v2", json={"token": "tok"})
    requests_mock.post(f"{URL_BASE}/login/v2/refresh", json={"session": "sess"})
    # Gas listed first: the probe has to find the electricity contract.
    requests_mock.get(
        f"{URL_BASE}/customer/v2",
        json={
            "accounts": [
                {"id": 7, "contracts": [{"contractId": 20}, {"contractId": 10}]}
            ]
        },
    )

    def electricity(request, context):
        first = date.fromisoformat(request.qs["from"][0])
        last = date.fromisoformat(request.qs["to"][0])
        return [
            hour_point(first + timedelta(days=d), h, "0.5", dollars="0.20")
            for d in range((last - first).days + 1)
            for h in range(24)
        ]

    def gas(request, context):
        if request.qs["interval"] == ["hourly"]:
            context.status_code = 502
            return None
        return [gas_point("100.0", "2026-09"), gas_point("120.0", "2026-10")]

    usage = requests_mock.post(f"{URL_BASE}/usage/v2/10", json=electricity)
    requests_mock.post(f"{URL_BASE}/usage/v2/20", json=gas)

    client = ContactEnergyClient("user@example.com", "pw")
    coordinator = make_coordinator(
        hass, client, usage_days=3, enable_gas=True, gas_prices=flat(0.1)
    )
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert login.call_count == 1
    assert client.session.electricity_contract == "10"
    # The contract probe, then each refresh asks for its 3 days at once.
    assert [(r.qs["from"], r.qs["to"]) for r in usage.request_history[1:]] == [
        (["2026-11-27"], ["2026-11-29"])
    ] * 2
    kwh = await recorded(hass, KWH_STATISTIC_ID)
    assert len(kwh) == 72
    assert kwh[0][0] == contact_midnight(TODAY - timedelta(days=3))
    assert kwh[-1][1] == pytest.approx(36.0)
    assert (await recorded(hass, DOLLAR_STATISTIC_ID))[-1][1] == pytest.approx(14.4)
    assert [v for _, v in await recorded(hass, GAS_KWH_STATISTIC_ID)] == [100.0, 220.0]
    assert [v for _, v in await recorded(hass, GAS_DOLLAR_STATISTIC_ID)] == (
        pytest.approx([10.0, 22.0])
    )


# ---------------------------------------------------------------------------
# Setup, then history in the background (as async_setup_entry runs them)
# ---------------------------------------------------------------------------


def daily(*days, value="1.0"):
    """One point of `value` kWh at midnight on each NZ day."""
    return {d: [hour_point(d, 0, value)] for d in days}


def days_back(start, end=0):
    """NZ days from `start` days ago up to `end` days ago, oldest first."""
    return [TODAY - timedelta(days=d) for d in range(start, end, -1)]


async def setup_then_history(coordinator):
    await coordinator._async_update_data()
    await coordinator.async_load_history()


async def assert_continuous(hass, days):
    """Every hour from the first day to the last day's midnight is recorded,
    adding 1 kWh at each midnight, and nothing else."""
    assert_rows(
        await recorded(hass, KWH_STATISTIC_ID),
        every_hour(contact_midnight(days[0]), {contact_midnight(d): 1.0 for d in days}),
    )


@pytest.mark.usefixtures("nz")
class TestHistoryAfterSetup:
    @pytest.mark.parametrize("usage_days", [8, 10, 13, 14, 365])
    async def test_loads_every_configured_day(self, hass, usage_days):
        """Regression: with 8 to 13 days, the backfill check saw the days the
        setup refresh had just written and loaded nothing older."""
        client = FakeClient()
        client.hourly = daily(*days_back(usage_days))

        await setup_then_history(make_coordinator(hass, client, usage_days=usage_days))

        await assert_continuous(hass, days_back(usage_days))

    async def test_raising_the_days_loads_the_extra_days(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(10))
        await setup_then_history(make_coordinator(hass, client, usage_days=7))
        await assert_continuous(hass, days_back(7))

        await setup_then_history(make_coordinator(hass, client, usage_days=10))

        await assert_continuous(hass, days_back(10))

    async def test_setup_refresh_never_fills_gaps(self, hass):
        """Setup mustn't wait on fetching weeks of missed days."""
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(contact_midnight(TODAY - timedelta(days=60)), 1.0)],
        )
        client = FakeClient()
        await make_coordinator(hass, client, usage_days=365)._async_update_data()
        assert client.days == days_back(RECENT_DAYS)

    async def test_days_missed_while_off_load_in_the_background(self, hass):
        """Home Assistant was off for 60 days: setup fetches 7 days, then the
        background task catches up in capped refreshes."""
        last = TODAY - timedelta(days=61)
        await record(hass, KWH_STATISTIC_ID, [(contact_midnight(last), 1.0)])
        await record_days(hass, TODAY - timedelta(days=365))
        client = FakeClient()
        client.hourly = daily(*days_back(60))
        coordinator = make_coordinator(hass, client, usage_days=365)

        await coordinator._async_update_data()
        assert client.days == days_back(RECENT_DAYS)
        client.days.clear()
        await coordinator.async_load_history()

        # Two refreshes of at most 31 days, each starting from the newest
        # recorded day.
        first, second = days_back(61)[:31], days_back(31)
        assert client.days == first + second
        rows = await recorded(hass, KWH_STATISTIC_ID)
        # The newest recorded day returns nothing, so keeps its 1 kWh.
        expected = every_hour(
            contact_midnight(last),
            {contact_midnight(d): 1.0 for d in [last, *days_back(60)]},
        )
        assert_rows(rows[-len(expected) :], expected)

    async def test_a_failed_backfill_writes_nothing_and_reruns_next_start(self, hass):
        """Its totals would end above those the setup refresh wrote, which
        started at 0: a negative step that nothing would fix."""
        client = FakeClient()
        client.hourly = daily(*days_back(90))
        client.fail_once = {TODAY - timedelta(days=40)}

        await setup_then_history(make_coordinator(hass, client, usage_days=90))
        await assert_continuous(hass, days_back(RECENT_DAYS))

        await setup_then_history(make_coordinator(hass, client, usage_days=90))
        await assert_continuous(hass, days_back(90))

    async def test_a_failed_backfill_reruns_at_the_next_update(self, hass):
        """Not only at the next start: nothing older is recorded, so there's
        no gap for the refresh to find."""
        client = FakeClient()
        client.hourly = daily(*days_back(90))
        client.fail_once = {TODAY - timedelta(days=40)}
        coordinator = make_coordinator(hass, client, usage_days=90)

        await setup_then_history(coordinator)
        await assert_continuous(hass, days_back(RECENT_DAYS))

        await coordinator._async_update_data()
        await hass.async_block_till_done(wait_background_tasks=True)
        await assert_continuous(hass, days_back(90))

    async def test_a_backfill_that_loaded_is_not_rerun(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(30))
        coordinator = make_coordinator(hass, client, usage_days=30)
        await setup_then_history(coordinator)
        client.days.clear()

        await coordinator._async_update_data()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert len(client.days) == RECENT_DAYS

    async def test_no_catch_up_after_a_complete_backfill(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(30))
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator._async_update_data()
        client.days.clear()

        with patch.object(coordinator, "async_refresh") as refresh:
            await coordinator.async_load_history()

        refresh.assert_not_called()
        assert len(client.days) == 30


# ---------------------------------------------------------------------------
# Days that fail
# ---------------------------------------------------------------------------


async def totals_never_drop(hass):
    sums = [v for _, v in await recorded(hass, KWH_STATISTIC_ID)]
    assert sums == sorted(sums)


@pytest.mark.usefixtures("nz")
class TestFailingDays:
    async def test_raising_the_days_with_a_failing_day_leaves_history_alone(self, hass):
        """Review scenario A: 20 days recorded, raised to 50, and the day 40
        days back fails. Writing the 10 days before it would end above the
        recorded totals (a negative step) and the backfill would never rerun."""
        client = FakeClient()
        client.hourly = daily(*days_back(50))
        await setup_then_history(make_coordinator(hass, client, usage_days=20))
        before = await recorded(hass, KWH_STATISTIC_ID)

        client.errors[TODAY - timedelta(days=40)] = CannotConnect()
        for _ in range(2):
            await setup_then_history(make_coordinator(hass, client, usage_days=50))
            assert await recorded(hass, KWH_STATISTIC_ID) == before

        del client.errors[TODAY - timedelta(days=40)]
        await setup_then_history(make_coordinator(hass, client, usage_days=50))
        await assert_continuous(hass, days_back(50))

    async def test_a_day_failing_on_many_runs_is_written_once_it_recovers(
        self, hass, caplog
    ):
        """Review scenario B: nothing is skipped for good after an outage."""
        client = FakeClient()
        days = days_back(40)
        client.hourly = daily(*days)
        coordinator = make_coordinator(hass, client, usage_days=40)
        await setup_then_history(coordinator)
        bad = TODAY - timedelta(days=3)
        client.errors[bad] = CannotConnect()
        caplog.clear()

        for _ in range(4):
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
        assert caplog.text.count(f"Couldn't fetch usage for {bad}") == 4
        await assert_continuous(hass, days)

        client.hourly[bad] = [hour_point(bad, 0, "5.0")]
        del client.errors[bad]
        await coordinator._async_update_data()
        sums = dict(await recorded(hass, KWH_STATISTIC_ID))
        # 37 before it, then 5 on the recovered day, then 1 a day.
        assert [sums[contact_midnight(bad + timedelta(days=n))] for n in range(3)] == [
            42.0,
            43.0,
            44.0,
        ]
        await totals_never_drop(hass)

    async def test_a_failing_day_blocks_the_days_after_it(self, hass):
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days)
        await make_coordinator(
            hass, client, usage_days=RECENT_DAYS
        )._async_update_data()
        client.hourly = daily(*days, value="9.0")
        client.errors[days[3]] = CannotConnect()

        with pytest.raises(UpdateFailed):
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            )._async_update_data()

        # Recorded days after it exist, so nothing is rewritten.
        await assert_continuous(hass, days)

    async def test_days_before_a_failure_are_written_when_nothing_follows(self, hass):
        """Fresh install: nothing later would be left inconsistent."""
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days)
        client.errors[days[3]] = CannotConnect()

        with pytest.raises(UpdateFailed):
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            )._async_update_data()

        await assert_continuous(hass, days[:3])

    async def test_leading_failures_are_skipped_for_a_new_account(self, hass, caplog):
        """E.g. days before the contract started, if Contact errors for them."""
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days[2:])
        client.errors.update({d: CannotConnect() for d in days[:2]})

        await make_coordinator(
            hass, client, usage_days=RECENT_DAYS
        )._async_update_data()

        await assert_continuous(hass, days[2:])
        assert caplog.text.count("didn't return usage for 2 day(s)") == 1

    async def test_leading_failures_block_when_history_exists_before(self, hass):
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (
                    contact_midnight(TODAY - timedelta(days=RECENT_DAYS))
                    - timedelta(hours=1),
                    5.0,
                )
            ],
        )
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days)
        client.errors[days[0]] = CannotConnect()

        with pytest.raises(UpdateFailed):
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            )._async_update_data()

        assert client.days == days[:1]
        assert [v for _, v in await recorded(hass, KWH_STATISTIC_ID)] == [5.0]

    async def test_stops_after_a_few_failed_requests(self, hass):
        """Contact is down: don't walk a whole year of days. After three
        failures, a binary search looks for where a new account's history
        starts, which takes a handful of requests, not one per day."""
        client = FakeClient()
        client.errors.update({d: CannotConnect() for d in days_back(365)})

        coordinator = make_coordinator(hass, client, usage_days=365)
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert len(client.days) <= 3 + 3  # 7 days: 3, then 4 searched
        refresh = len(client.days)
        await coordinator.async_load_history()
        assert len(client.days) - refresh <= 3 + 9  # 365 days: 3, then 362

    async def test_a_new_account_with_less_history_than_asked_loads_it_all(self, hass):
        """Days before the account started fail: the history still loads
        from the first day Contact has, not just the recent days."""
        client = FakeClient()
        have = days_back(30)
        client.hourly = daily(*have)
        client.errors.update({d: CannotConnect() for d in days_back(90, 30)})

        await setup_then_history(make_coordinator(hass, client, usage_days=90))

        await assert_continuous(hass, have)
        assert len(client.days) < 7 + 30 + 3 + 9 + 1

    async def test_a_refused_password_while_searching_asks_to_sign_in(self, hass):
        """The search for a new account's first day stops at a refused
        password, like any other request."""
        client = FakeClient()
        days = days_back(RECENT_DAYS)
        client.hourly = daily(*days)
        client.errors.update({d: CannotConnect() for d in days[:3]})
        client.errors.update({d: InvalidAuth() for d in days[3:]})

        with pytest.raises(ConfigEntryAuthFailed):
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            )._async_update_data()
        assert await recorded(hass, KWH_STATISTIC_ID) == []

    async def test_every_day_failing_fails_the_refresh(self, hass):
        client = FakeClient()
        client.errors.update({d: CannotConnect() for d in days_back(2)})
        with pytest.raises(UpdateFailed):
            await make_coordinator(hass, client, usage_days=2)._async_update_data()

    async def test_a_refused_password_is_never_skipped(self, hass):
        client = FakeClient()
        client.errors[TODAY - timedelta(days=RECENT_DAYS)] = InvalidAuth()
        with pytest.raises(ConfigEntryAuthFailed):
            await make_coordinator(
                hass, client, usage_days=RECENT_DAYS
            )._async_update_data()
        assert len(client.days) == 1

    async def test_filling_part_of_a_gap_leaves_no_step(self, hass):
        """A 31-day chunk ends above the recent days, which continue from the
        total before the outage: they're moved onto the chunk's totals. With
        a day in the next chunk failing, that state lasts."""
        last = TODAY - timedelta(days=100)
        await record(hass, KWH_STATISTIC_ID, [(contact_midnight(last), 1.0)])
        client = FakeClient()
        client.hourly = daily(*days_back(100))
        client.errors[last + timedelta(days=40)] = CannotConnect()

        await setup_then_history(make_coordinator(hass, client, usage_days=120))

        await totals_never_drop(hass)

    async def test_gap_filling_is_capped_per_refresh(self, hass):
        last = TODAY - timedelta(days=100)
        await record(hass, KWH_STATISTIC_ID, [(contact_midnight(last), 1.0)])
        client = FakeClient()
        client.hourly = daily(*days_back(99))
        coordinator = filling(hass, client, usage_days=365)

        await coordinator._async_update_data()
        assert client.days == [last + timedelta(days=i) for i in range(31)]
        assert coordinator._gap_remaining

        client.days.clear()
        await coordinator._async_update_data()
        assert client.days[0] == last + timedelta(days=30)
        assert len(client.days) == 31


@pytest.mark.usefixtures("nz")
async def test_no_extra_refresh_when_history_is_complete(hass):
    client = FakeClient()
    client.hourly = daily(*days_back(30))
    await setup_then_history(make_coordinator(hass, client, usage_days=30))

    coordinator = make_coordinator(hass, client, usage_days=30)
    await coordinator._async_update_data()
    client.days.clear()
    with patch.object(coordinator, "async_refresh") as refresh:
        await coordinator.async_load_history()
    refresh.assert_not_called()
    assert client.days == []


# ---------------------------------------------------------------------------
# End to end: the real client, the coordinator and a mocked Contact API
# ---------------------------------------------------------------------------


class MockContact:
    """Contact's API in requests-mock: one electricity contract (10) serving
    1 kWh an hour for every NZ day, and a gas contract (20) listed first."""

    def __init__(self, requests_mock):
        from custom_components.contact_energy.api import URL_BASE

        self.mock = requests_mock
        self.base = URL_BASE
        self.tokens = iter(f"tok{n}" for n in range(1, 100))
        self.refused = False
        self.stale_tokens: set[str] = set()
        # Whether a range is answered with all its days, or only the first.
        self.ranges = False
        self.login = requests_mock.post(f"{URL_BASE}/login/v2", json=self._login)
        requests_mock.post(f"{URL_BASE}/login/v2/refresh", json={"session": "sess"})
        requests_mock.get(
            f"{URL_BASE}/customer/v2",
            json={
                "accounts": [
                    {"id": 7, "contracts": [{"contractId": 20}, {"contractId": 10}]}
                ]
            },
        )
        self.electricity = requests_mock.post(
            f"{URL_BASE}/usage/v2/10", json=self._electricity
        )
        requests_mock.post(f"{URL_BASE}/usage/v2/20", status_code=502)

    def _login(self, request, context):
        if self.refused:
            context.status_code = 401
            return {"statusCode": 1501}
        return {"token": next(self.tokens)}

    def _electricity(self, request, context):
        if request.headers["authorization"] in self.stale_tokens:
            context.status_code = 502
            return None
        first = date.fromisoformat(request.qs["from"][0])
        last = date.fromisoformat(request.qs["to"][0]) if self.ranges else first
        return [
            hour_point(first + timedelta(days=d), h, "1.0")
            for d in range((last - first).days + 1)
            for h in range(24)
        ]

    def usage_requests(self):
        """(from, to) of each request to the electricity contract, in order."""
        return [
            (date.fromisoformat(r.qs["from"][0]), date.fromisoformat(r.qs["to"][0]))
            for r in self.electricity.request_history
        ]

    def usage_days(self):
        """Days requested from the electricity contract, in order."""
        return [
            date.fromisoformat(r.qs["from"][0])
            for r in self.electricity.request_history
        ]


@pytest.fixture
async def contact(recorder_mock, hass, freezer, requests_mock):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(NOW)
    return MockContact(requests_mock)


def real(hass, **data):
    return make_coordinator(hass, ContactEnergyClient("user@example.com", "pw"), **data)


async def hourly_totals(hass):
    return [v for _, v in await recorded(hass, KWH_STATISTIC_ID)]


class TestEndToEnd:
    async def test_setup_then_backfill_then_skip_on_the_next_start(self, hass, contact):
        await setup_then_history(real(hass, usage_days=10))

        assert await hourly_totals(hass) == [float(n) for n in range(1, 241)]
        first_start = len(contact.usage_days())

        await setup_then_history(real(hass, usage_days=10))

        # Next start: the probe, then the usual 7 days; no backfill.
        assert len(contact.usage_days()) - first_start == 1 + RECENT_DAYS
        assert await hourly_totals(hass) == [float(n) for n in range(1, 241)]

    @pytest.mark.parametrize("ranges", [False, True])
    async def test_gap_after_an_outage_is_filled(self, hass, contact, freezer, ranges):
        contact.ranges = ranges
        await setup_then_history(real(hass, usage_days=30))
        freezer.tick(timedelta(days=20))

        await setup_then_history(real(hass, usage_days=30))

        rows = await recorded(hass, KWH_STATISTIC_ID)
        assert rows[0][0] == contact_midnight(TODAY - timedelta(days=30))
        assert rows[-1][0] == contact_midnight(TODAY + timedelta(days=19)) + timedelta(
            hours=23
        )
        assert [v for _, v in rows] == [float(n) for n in range(1, 50 * 24 + 1)]

    async def test_ranges_cut_the_requests(self, hass, contact):
        contact.ranges = True
        coordinator = real(hass, usage_days=10)

        await setup_then_history(coordinator)

        assert await hourly_totals(hass) == [float(n) for n in range(1, 241)]
        yesterday = TODAY - timedelta(days=1)
        assert contact.usage_requests()[1:] == [
            (TODAY - timedelta(days=7), yesterday),
            (TODAY - timedelta(days=10), yesterday),
        ]
        assert coordinator.client._use_ranges

    async def test_ranges_not_honoured_fall_back_to_days(self, hass, contact):
        coordinator = real(hass, usage_days=10)

        await setup_then_history(coordinator)

        assert await hourly_totals(hass) == [float(n) for n in range(1, 241)]
        yesterday = TODAY - timedelta(days=1)
        week = [TODAY - timedelta(days=d) for d in range(7, 0, -1)]
        history = [TODAY - timedelta(days=d) for d in range(10, 0, -1)]
        # The refresh's range came back with its first day only; the rest of
        # it, and then the whole backfill, went one day per request.
        assert contact.usage_requests()[1:] == [
            (week[0], yesterday),
            *[(d, d) for d in week[1:]],
            *[(d, d) for d in history],
        ]
        assert not coordinator.client._use_ranges

    async def test_usage_retry_after_502_with_an_old_token(self, hass, contact):
        coordinator = real(hass, usage_days=RECENT_DAYS)
        await coordinator._async_update_data()
        session = coordinator.client.session
        contact.stale_tokens.add(session.token)
        coordinator.client._session = replace(session, issued_at=time.monotonic() - 120)

        await coordinator._async_update_data()

        assert contact.login.call_count == 2
        assert coordinator.client.session.token == "tok2"
        assert await hourly_totals(hass) == [float(n) for n in range(1, 7 * 24 + 1)]

    async def test_refused_password_stops_signing_in(self, hass, contact):
        coordinator = real(hass, usage_days=RECENT_DAYS)
        contact.refused = True

        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
        assert contact.login.call_count == 1
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()

        assert contact.login.call_count == 1
        assert contact.usage_days() == []


@pytest.mark.usefixtures("nz")
async def test_no_gap_filling_within_the_refresh_window(hass):
    await record(
        hass, KWH_STATISTIC_ID, [(contact_midnight(TODAY - timedelta(days=60)), 1.0)]
    )
    client = FakeClient()
    await filling(hass, client, usage_days=5)._async_update_data()
    assert client.days == days_back(5)


@pytest.mark.usefixtures("nz")
async def test_refused_password_after_skipped_days_still_asks_to_sign_in(hass):
    client = FakeClient()
    days = days_back(RECENT_DAYS)
    client.errors[days[0]] = CannotConnect()
    client.errors[days[1]] = InvalidAuth()
    with pytest.raises(ConfigEntryAuthFailed):
        await make_coordinator(
            hass, client, usage_days=RECENT_DAYS
        )._async_update_data()
    assert client.days == days[:2]


# ---------------------------------------------------------------------------
# What the sensors show: the bill, off-peak hours and history stored
# ---------------------------------------------------------------------------

BILL = BillDetails(
    peak_rate=0.3,
    offpeak_rate=0.15,
    daily_charge=2.5,
    next_bill_date=date(2026, 12, 15),
    next_bill_amount=180.0,
)


@pytest.mark.usefixtures("nz")
class TestSensorData:
    async def test_the_bill_is_fetched_after_usage(self, hass):
        client = FakeClient(gas=True)
        client.events = []
        client.bill = BILL
        coordinator = make_coordinator(hass, client, usage_days=1, enable_gas=True)

        data = await coordinator._async_update_data()

        assert data.bill == BILL
        assert client.bill_requests == 1
        assert client.events == ["fetch", "bill"]

    @pytest.mark.parametrize(
        "error", [CannotConnect(), NoAccount(), InvalidAuth(), RuntimeError("boom")]
    )
    async def test_a_bill_failure_never_fails_the_update(
        self, hass, caplog, freezer, error
    ):
        client = FakeClient()
        client.hourly = daily(TODAY - timedelta(days=1))
        client.bill = BILL
        coordinator = make_coordinator(hass, client, usage_days=1)
        coordinator.data = await coordinator._async_update_data()

        client.bill = error
        freezer.tick(timedelta(days=1))
        data = await coordinator._async_update_data()

        assert client.bill_requests == 2
        assert data.bill == BILL
        assert (await recorded(hass, KWH_STATISTIC_ID))[-1][1] == 1.0
        if not isinstance(error, NoAccount):
            assert "keeping the last ones" in caplog.text
        assert "boom" not in caplog.text

    async def test_a_refused_password_for_the_bill_asks_to_sign_in(self, hass):
        client = FakeClient()
        client.bill = InvalidAuth()
        coordinator = make_coordinator(hass, client, usage_days=1)
        with patch.object(coordinator.config_entry, "async_start_reauth") as reauth:
            data = await coordinator._async_update_data()
        reauth.assert_called_once_with(hass)
        assert data.bill is None

    async def test_the_bill_is_read_at_most_daily(self, hass, freezer):
        client = FakeClient()
        client.bill = BILL
        coordinator = make_coordinator(hass, client, usage_days=1)
        for _ in range(3):
            coordinator.data = await coordinator._async_update_data()
            freezer.tick(timedelta(hours=6))
        assert client.bill_requests == 1
        assert coordinator.data.bill == BILL
        freezer.tick(timedelta(hours=6))
        await coordinator._async_update_data()
        assert client.bill_requests == 2

    async def test_a_failing_bill_is_logged_once(self, hass, freezer, caplog):
        client = FakeClient()
        client.bill = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=1)
        for _ in range(3):
            coordinator.data = await coordinator._async_update_data()
            freezer.tick(timedelta(hours=1))
        client.bill = BILL
        coordinator.data = await coordinator._async_update_data()

        logged = [
            (r.levelno, r.getMessage())
            for r in caplog.records
            if r.levelno > logging.DEBUG and "ill details" in r.getMessage()
        ]
        assert client.bill_requests == 4
        assert logged == [
            (
                logging.WARNING,
                "Couldn't fetch the bill details (CannotConnect); keeping the last ones",
            ),
            (logging.INFO, "Bill details are available again"),
        ]

    async def test_a_failed_bill_is_tried_again_an_hour_later(self, hass, freezer):
        client = FakeClient()
        client.bill = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=1)
        await coordinator._async_update_data()
        await coordinator._async_update_data()
        assert client.bill_requests == 1
        client.bill = BILL
        freezer.tick(timedelta(hours=1))
        data = await coordinator._async_update_data()
        assert (client.bill_requests, data.bill) == (2, BILL)

    async def test_history_stored_is_updated_after_the_backfill(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(30))
        coordinator = make_coordinator(hass, client, usage_days=30)
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.data.history_days == 7
        updates = []
        coordinator.async_add_listener(lambda: updates.append(1))

        await coordinator.async_backfill()

        assert coordinator.data.history_days == 30
        assert updates

    async def test_history_stored_is_updated_after_a_rebuild(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(30))
        coordinator = make_coordinator(hass, client, usage_days=7)
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.data.history_days == 7
        updates = []
        coordinator.async_add_listener(lambda: updates.append(1))

        await coordinator.async_rebuild(30)

        assert coordinator.data.history_days == 30
        assert updates

    async def test_the_bill_is_read_while_usage_fails(self, hass):
        client = FakeClient()
        client.errors[contact_today() - timedelta(days=1)] = CannotConnect()
        client.bill = BILL
        coordinator = make_coordinator(hass, client, usage_days=1)

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert (client.bill_requests, coordinator.data.bill) == (1, BILL)

    async def test_no_bill_request_when_signing_in_fails(self, hass):
        client = FakeClient()
        client.errors["sign_in"] = CannotConnect()
        coordinator = make_coordinator(hass, client, usage_days=1)

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert client.bill_requests == 0

    async def test_no_bill_until_one_is_read(self, hass):
        client = FakeClient()
        client.bill = CannotConnect()
        data = await make_coordinator(hass, client, usage_days=1)._async_update_data()
        assert data.bill is None

    async def test_offpeak_hours_come_from_recent_wholly_offpeak_hours(self, hass):
        client = FakeClient()
        days = days_back(3)
        client.hourly = {
            d: [
                hour_point(d, 1, "1.0", offpeak="1.0"),
                hour_point(d, 2, "1.0", offpeak="0.5"),
                hour_point(d, 3, "1.0", offpeak="1.0" if d != days[0] else "0"),
                hour_point(d, 9, "1.0"),
            ]
            for d in days
        }
        data = await make_coordinator(hass, client, usage_days=3)._async_update_data()
        assert data.offpeak_hours == frozenset({1})

    async def test_old_points_dont_set_offpeak_hours(self, hass):
        client = FakeClient()
        old = TODAY - timedelta(days=30)
        client.hourly = {old: [hour_point(old, 1, "1.0", offpeak="1.0")]}
        coordinator = make_coordinator(hass, client, usage_days=60)
        await coordinator._async_refresh_electricity(old, 1)
        assert coordinator._offpeak_hours == frozenset()

    async def test_hours_without_usage_dont_make_an_hour_peak(self, hass):
        client = FakeClient()
        days = days_back(3)
        client.hourly = {
            d: [
                hour_point(
                    d,
                    1,
                    "1.0" if d != days[1] else "0.000",
                    offpeak="1.0" if d != days[1] else "0.000",
                ),
            ]
            for d in days
        }
        data = await make_coordinator(hass, client, usage_days=3)._async_update_data()
        assert data.offpeak_hours == frozenset({1})

    async def test_offpeak_hours_are_kept_when_nothing_recent_is_written(self, hass):
        client = FakeClient()
        day = TODAY - timedelta(days=1)
        client.hourly = {day: [hour_point(day, 1, "1.0", offpeak="1.0")]}
        coordinator = make_coordinator(hass, client, usage_days=1)
        await coordinator._async_update_data()
        client.hourly = {}
        data = await coordinator._async_update_data()
        assert data.offpeak_hours == frozenset({1})

    async def test_history_stored_counts_recorded_and_just_written_days(self, hass):
        await record_days(
            hass,
            TODAY - timedelta(days=500),  # outside the window
            TODAY - timedelta(days=300),
            TODAY - timedelta(days=200),
        )
        client = FakeClient()
        client.hourly = daily(*days_back(3))
        coordinator = make_coordinator(hass, client, usage_days=3)

        data = await coordinator._async_update_data()
        assert data.history_days == 2 + 3
        data = await coordinator._async_update_data()
        assert data.history_days == 2 + 3

    async def test_history_stored_window_edge(self, hass):
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (
                    contact_midnight(TODAY - timedelta(days=396)) + timedelta(hours=23),
                    1.0,
                ),
                (contact_midnight(TODAY - timedelta(days=395)), 2.0),
            ],
        )
        data = await make_coordinator(
            hass, FakeClient(), usage_days=1
        )._async_update_data()
        assert data.history_days == 1

    async def test_history_stored_counts_only_days_with_usage(self, hass):
        client = FakeClient()
        client.hourly = daily(*days_back(2))
        coordinator = make_coordinator(hass, client, usage_days=7)
        coordinator.data = await coordinator._async_update_data()
        await async_wait_recording_done(hass)

        assert coordinator.data.history_days == 2
        coordinator._written_days.clear()
        assert await coordinator._async_history_days() == 2

    async def test_rate_overrides(self, hass):
        entry = make_entry(hass, options={"peak_rate": "0.31", "offpeak_rate": 0})
        coordinator = ContactEnergyCoordinator(hass, entry, FakeClient())
        assert coordinator.peak_rate_override == pytest.approx(0.31)
        assert coordinator.offpeak_rate_override == 0.0

    @pytest.mark.parametrize("value", [None, "x", -1, float("inf")])
    async def test_unusable_rate_overrides_are_ignored(self, hass, value):
        entry = make_entry(hass, options={"peak_rate": value})
        coordinator = ContactEnergyCoordinator(hass, entry, FakeClient())
        assert coordinator.peak_rate_override is None
        assert coordinator.offpeak_rate_override is None

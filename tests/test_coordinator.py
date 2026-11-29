"""Tests for the coordinator: refresh, gas, backfill and error mapping."""

import asyncio
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.contact_energy import (
    config_flow,  # noqa: F401  (registers the flow handler, as setup does)
    coordinator as coordinator_module,
)
from custom_components.contact_energy.api import (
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
    PROGRESS_NOTIFICATION_ID,
    ContactEnergyCoordinator,
    gas_price_of,
    usage_days_of,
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


def make_coordinator(hass, client, **data) -> ContactEnergyCoordinator:
    return ContactEnergyCoordinator(hass, make_entry(hass, data), client)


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
    return dt_util.start_of_local_day(day)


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
                data={"usage_days": 10, "enable_gas": False, "gas_price_per_kwh": 0.0},
                options={
                    "usage_days": 365,
                    "enable_gas": True,
                    "gas_price_per_kwh": 0.15,
                },
            ),
            FakeClient(),
        )
        assert (
            coordinator.usage_days,
            coordinator.enable_gas,
            coordinator.gas_price_per_kwh,
        ) == (365, True, 0.15)

    @pytest.mark.parametrize(
        ("configured", "expected"), [(0.2, 0.2), ("0.3", 0.3), ("x", 0.0), (-1, 0.0)]
    )
    async def test_gas_price(self, hass, configured, expected):
        assert gas_price_of(
            make_entry(hass, options={"gas_price_per_kwh": configured})
        ) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Scheduled refresh: electricity
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("nz")
class TestRefreshElectricity:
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

        kwh = await recorded(hass, KWH_STATISTIC_ID)
        assert [v for _, v in kwh] == pytest.approx([1.0, 3.0, 6.0])
        assert kwh[0][0] == local_midnight(d1)
        assert [v for _, v in await recorded(hass, DOLLAR_STATISTIC_ID)] == (
            pytest.approx([0.50, 1.50])
        )
        assert [v for _, v in await recorded(hass, OFFPEAK_KWH_STATISTIC_ID)] == (
            pytest.approx([0.4, 2.4])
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

    async def test_publishes_all_three_statistics_even_without_data(self, hass):
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(
                hass, FakeClient(), usage_days=1
            )._async_update_data()

        assert [c.args[1:5] for c in publish.call_args_list] == [
            (KWH_STATISTIC_ID, "Electricity Usage", "kWh", "energy"),
            (DOLLAR_STATISTIC_ID, "Electricity Cost", "NZD", None),
            (OFFPEAK_KWH_STATISTIC_ID, "Special Rates", "kWh", "energy"),
        ]
        assert all(c.args[5] == [] for c in publish.call_args_list)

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

    async def test_a_failed_day_writes_nothing(self, hass):
        """Partial data would leave a gap in the running totals."""
        client = FakeClient()
        day = TODAY - timedelta(days=2)
        client.hourly = {day: [hour_point(day, 0, "1.0")]}
        client.errors[TODAY - timedelta(days=1)] = CannotConnect()

        with pytest.raises(UpdateFailed):
            await make_coordinator(hass, client, usage_days=2)._async_update_data()

        assert await recorded(hass, KWH_STATISTIC_ID) == []

    async def test_regular_refresh_never_shows_progress(self, hass):
        with patch.object(coordinator_module, "persistent_notification") as notify:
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

    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    @pytest.mark.parametrize("where", ["sign_in", TODAY - timedelta(days=1)])
    async def test_other_failures_are_update_failed(self, hass, error, where):
        client = FakeClient(gas=True)
        client.errors[where] = error
        with pytest.raises(UpdateFailed):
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
        assert "Couldn't fetch gas usage" in caplog.text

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
                hass, client, usage_days=1, enable_gas=True, gas_price_per_kwh=0.10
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
        before = local_midnight(TODAY - timedelta(days=720)) - timedelta(days=1)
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
            hass, client, usage_days=1, enable_gas=True, gas_price_per_kwh=0.1
        )._async_update_data()

        assert (await recorded(hass, GAS_KWH_STATISTIC_ID))[-1][1] == pytest.approx(600)
        assert (await recorded(hass, GAS_DOLLAR_STATISTIC_ID))[-1][1] == (
            pytest.approx(100)
        )

    async def test_empty_answer_writes_nothing(self, hass):
        client = FakeClient(gas=True)
        with patch.object(coordinator_module, "async_publish") as publish:
            await make_coordinator(
                hass, client, usage_days=1, enable_gas=True, gas_price_per_kwh=0.1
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
        with patch.object(coordinator_module, "async_recorded_between") as check:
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

    async def test_runs_when_recent_history_is_missing(self, hass):
        """E.g. the integration was removed for a while and added again."""
        await record_days(hass, TODAY - timedelta(days=90))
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

        assert [v for _, v in await recorded(hass, KWH_STATISTIC_ID)] == [
            100.0,
            101.5,
            103.0,
        ]

    async def test_shows_and_dismisses_progress(self, hass):
        with patch.object(coordinator_module, "persistent_notification") as notify:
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
    async def test_failure_writes_nothing_and_is_logged(self, hass, error, caplog):
        client = FakeClient()
        first = TODAY - timedelta(days=30)
        client.hourly = {first: [hour_point(first, 0, "2.0")]}
        client.errors[TODAY - timedelta(days=3)] = error

        with patch.object(coordinator_module, "persistent_notification") as notify:
            await make_coordinator(hass, client, usage_days=30).async_backfill()

        assert await recorded(hass, KWH_STATISTIC_ID) == []
        assert "Loading usage history failed" in caplog.text
        notify.async_dismiss.assert_called_once()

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
            ["fetch"] * 10 + ["publish"] * 3 + ["fetch"] * RECENT_DAYS + ["publish"] * 3
        )


def test_fake_client_matches_the_real_one():
    """Keep FakeClient honest: the coordinator only uses these."""
    for name in (
        "ensure_signed_in",
        "fetch_hourly_usage",
        "fetch_gas_usage",
        "session",
    ):
        assert hasattr(ContactEnergyClient, name)

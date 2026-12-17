"""Tests for rebuilding electricity history (the rebuild_history action's work)."""

import asyncio
from datetime import UTC, timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH

from custom_components.contact_energy import (
    coordinator as coordinator_module,
    history as history_module,
)
from custom_components.contact_energy.api import CannotConnect, InvalidAuth, NoAccount
from custom_components.contact_energy.const import (
    DOLLAR_STATISTIC_ID,
    DOMAIN,
    GAS_KWH_STATISTIC_ID,
    KWH_STATISTIC_ID,
    OFFPEAK_KWH_STATISTIC_ID,
    RECENT_DAYS,
)
from custom_components.contact_energy.history import (
    REBUILD_NOTIFICATION_ID,
    contact_midnight,
)
from custom_components.contact_energy.statistics import async_publish

from .common import FakeClient, hour_point
from .conftest import HA_FIXTURES
from .test_coordinator import (
    NOW,
    TODAY,
    assert_rows,
    days_back,
    every_hour,
    make_coordinator,
    real,
    record,
    recorded,
)

pytestmark = HA_FIXTURES

ELECTRICITY = (KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID, OFFPEAK_KWH_STATISTIC_ID)
DAYS = days_back(10)
WINDOW_START = contact_midnight(DAYS[0])
BEFORE = WINDOW_START - timedelta(hours=1)
BASELINES = {KWH_STATISTIC_ID: 100.0, DOLLAR_STATISTIC_ID: 40.0}
BASELINES[OFFPEAK_KWH_STATISTIC_ID] = 7.0
# A row after the last hour Contact has (yesterday 12:00). Its row before is
# being rewritten, so the change between them means nothing: it adds 0.
TAIL = (contact_midnight(DAYS[-1]) + timedelta(hours=20), 71.5)


@pytest.fixture
async def nz(recorder_mock, hass, freezer):
    """New Zealand time, at noon on TODAY."""
    await hass.config.async_set_time_zone("Pacific/Auckland")
    freezer.move_to(NOW)


def at(day_index, hour):
    return contact_midnight(DAYS[day_index]) + timedelta(hours=hour)


def two_points(day, *, morning="1.0"):
    """Midnight: paid, part off-peak. Noon: free and all off-peak."""
    return [
        hour_point(day, 0, morning, dollars="0.50", offpeak="0.40"),
        hour_point(day, 12, "2.0", dollars=None, offpeak="2.0"),
    ]


def contact_with_usage():
    client = FakeClient()
    client.hourly = {d: two_points(d) for d in DAYS}
    return client


def expected_usage(days=DAYS):
    """What each hour adds to each statistic, for two_points on these days."""
    usage = {s: {} for s in ELECTRICITY}
    for d in days:
        midnight, noon = contact_midnight(d), contact_midnight(d) + timedelta(hours=12)
        usage[KWH_STATISTIC_ID] |= {midnight: 1.0, noon: 2.0}
        usage[DOLLAR_STATISTIC_ID] |= {midnight: 0.50, noon: 0.0}
        usage[OFFPEAK_KWH_STATISTIC_ID] |= {midnight: 0.40, noon: 2.0}
    return usage


async def seed_corrupted_history(hass):
    """History as older versions left it: negative steps, stale rows in
    hours without usage, three days missing, and a row past the data."""
    await record(
        hass,
        KWH_STATISTIC_ID,
        [
            (BEFORE, 100.0),
            (at(0, 0), 101.0),
            (at(0, 5), 500.0),  # stale, in an hour without usage
            (at(1, 0), 50.0),  # negative step
            (at(1, 12), 60.0),
            (at(2, 0), 61.0),
            # DAYS[3:6] missing
            (at(7, 3), 0.0),  # stale zero
            (at(8, 0), 70.0),
            TAIL,
        ],
    )
    await record(
        hass,
        DOLLAR_STATISTIC_ID,
        [(BEFORE, 40.0), (at(0, 5), 999.0), (at(2, 0), 1.0)],
    )
    await record(
        hass,
        OFFPEAK_KWH_STATISTIC_ID,
        [(BEFORE, 7.0), (at(3, 7), -5.0), (at(9, 0), 3.0)],
    )


async def all_rows(hass):
    return {s: await recorded(hass, s) for s in ELECTRICITY}


async def assert_never_drops(hass):
    for statistic_id in ELECTRICITY:
        sums = [v for _, v in await recorded(hass, statistic_id)]
        assert all(b >= a - 1e-9 for a, b in zip(sums, sums[1:])), statistic_id


async def assert_every_hour_recorded(hass, first, last):
    for statistic_id in ELECTRICITY:
        starts = [
            t.astimezone(UTC)
            for t, _ in await recorded(hass, statistic_id)
            if first <= t <= last
        ]
        hours = int((last - first).total_seconds() // 3600) + 1
        assert starts == [
            first.astimezone(UTC) + timedelta(hours=h) for h in range(hours)
        ], statistic_id


@pytest.mark.usefixtures("nz")
class TestRebuild:
    async def test_rewrites_every_hour_of_corrupted_history(self, hass):
        await seed_corrupted_history(hass)
        client = contact_with_usage()

        await make_coordinator(hass, client, usage_days=90).async_rebuild(10)

        assert client.days == DAYS
        usage = expected_usage()
        for statistic_id in ELECTRICITY:
            # All three statistics run to the kept hour.
            usage[statistic_id][TAIL[0]] = 0.0
            expected = [(BEFORE, BASELINES[statistic_id])] + every_hour(
                WINDOW_START, usage[statistic_id], BASELINES[statistic_id]
            )
            assert_rows(await recorded(hass, statistic_id), expected)
        # Nine whole days, then yesterday to noon.
        assert len(every_hour(WINDOW_START, expected_usage()[DOLLAR_STATISTIC_ID])) == (
            9 * 24 + 13
        )
        await assert_never_drops(hass)

    async def test_an_empty_day_keeps_its_recorded_usage_without_drops(self, hass):
        """Contact returning nothing (a fault, or a month it no longer
        serves) mustn't wipe recorded usage; a drop in it is a fault."""
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(BEFORE, 100.0), (at(1, 0), 101.0), (at(1, 5), 99.0), (at(1, 8), 104.0)],
        )
        await record(hass, DOLLAR_STATISTIC_ID, [(BEFORE, 40.0), (at(1, 8), 41.0)])
        client = contact_with_usage()
        client.hourly[DAYS[1]] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        usage = expected_usage([d for d in DAYS if d != DAYS[1]])
        # 1 kWh, a drop (none), then 5 kWh.
        usage[KWH_STATISTIC_ID] |= {at(1, 0): 1.0, at(1, 5): 0.0, at(1, 8): 5.0}
        usage[DOLLAR_STATISTIC_ID][at(1, 8)] = 1.0
        for statistic_id in (KWH_STATISTIC_ID, DOLLAR_STATISTIC_ID):
            assert_rows(
                await recorded(hass, statistic_id),
                [(BEFORE, BASELINES[statistic_id])]
                + every_hour(
                    WINDOW_START, usage[statistic_id], BASELINES[statistic_id]
                ),
            )
        await assert_never_drops(hass)
        assert (
            f"Contact Energy returned nothing for {DAYS[1]}, so the usage already "
            "recorded for them was kept, without any drops."
        ) in notify.async_create.call_args.args[1]

    @pytest.mark.parametrize(("drop", "jump"), [(100.0, 103.0), (4.0, 6.0)])
    async def test_a_drop_then_a_jump_onto_an_empty_day_adds_nothing(
        self, hass, drop, jump
    ):
        """An older version wrote a day from a low baseline (a drop) and the
        next day carried on from the right total (a jump). With that next
        day empty at Contact, the jump mustn't count as usage."""
        right = 100.0 + 3.0  # BEFORE, then DAYS[0]'s usage
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (BEFORE, 100.0),
                (at(0, 0), 101.0),
                (at(0, 12), right),
                (at(1, 0), right - drop),
                (at(1, 12), right - drop + 2.0),
                (at(2, 0), right - drop + 2.0 + jump),
                (at(2, 12), right - drop + 2.0 + jump + 2.0),
            ],
        )
        client = contact_with_usage()
        client.hourly[DAYS[2]] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        # True usage is 3 kWh a day; only the kept day's first hour (1 kWh at
        # most) may be lost.
        total = (await recorded(hass, KWH_STATISTIC_ID))[-1][1]
        assert 130.0 - 1.0 <= total <= 130.0
        assert total == 129.0
        await assert_never_drops(hass)
        assert "left out" not in notify.async_create.call_args.args[1]

    async def test_a_big_real_hour_on_an_empty_day_is_kept(self, hass):
        """An electric car charging: under the cap (10 kWh here, as
        Contact's largest hour is 2 kWh), so it counts."""
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(BEFORE, 100.0), (at(4, 0), 109.0), (at(4, 1), 109.0), (at(4, 2), 118.5)],
        )
        client = contact_with_usage()
        client.hourly[DAYS[4]] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        rows = dict(await recorded(hass, KWH_STATISTIC_ID))
        assert rows[at(4, 2)] - rows[at(4, 1)] == pytest.approx(9.5)
        assert "left out" not in notify.async_create.call_args.args[1]

    @pytest.mark.parametrize(
        ("statistic_id", "jump", "real"),
        [
            (KWH_STATISTIC_ID, 40.0, 1.5),
            (DOLLAR_STATISTIC_ID, 6.0, 0.4),
            (OFFPEAK_KWH_STATISTIC_ID, 11.0, 1.0),
        ],
    )
    async def test_a_jump_above_the_cap_is_left_out_and_reported(
        self, hass, statistic_id, jump, real
    ):
        base = BASELINES[statistic_id]
        await record(
            hass,
            statistic_id,
            [
                (BEFORE, base),
                (at(4, 1), base + 3.0),
                (at(4, 2), base + 3.0 + real),
                (at(4, 3), base + 3.0 + real + jump),
            ],
        )
        client = contact_with_usage()
        client.hourly[DAYS[4]] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        rows = dict(await recorded(hass, statistic_id))
        assert rows[at(4, 2)] - rows[at(4, 1)] == pytest.approx(real)
        assert rows[at(4, 3)] == pytest.approx(rows[at(4, 2)])
        assert (
            " 1 recorded hour(s) kept from before jumped by more than any real hour "
            "and were left out; check those days in the Energy Dashboard."
        ) in notify.async_create.call_args.args[1]
        await assert_never_drops(hass)

    async def test_hours_after_the_last_point_follow_the_same_rules(self, hass):
        """Contact has yesterday only to noon; rows recorded after it keep
        their usage, but not the jump from the rewritten noon row, nor one
        above the cap."""
        await record(
            hass,
            KWH_STATISTIC_ID,
            [
                (BEFORE, 100.0),
                (at(9, 12), 50.0),
                (at(9, 13), 60.0),
                (at(9, 14), 61.0),
                (at(9, 15), 91.0),
                (at(9, 16), 92.5),
            ],
        )
        client = contact_with_usage()

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        rows = dict(await recorded(hass, KWH_STATISTIC_ID))
        at_noon = rows[at(9, 12)]
        assert at_noon == 130.0
        assert [rows[at(9, h)] - at_noon for h in (13, 14, 15, 16)] == pytest.approx(
            [0.0, 1.0, 1.0, 2.5]
        )
        assert (
            " 1 recorded hour(s) kept from before"
            in (notify.async_create.call_args.args[1])
        )

    async def test_an_empty_day_with_nothing_recorded_stays_flat(self, hass):
        await record(hass, KWH_STATISTIC_ID, [(BEFORE, 100.0)])
        client = contact_with_usage()
        client.hourly[DAYS[4]] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        usage = expected_usage([d for d in DAYS if d != DAYS[4]])
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            [(BEFORE, 100.0)]
            + every_hour(WINDOW_START, usage[KWH_STATISTIC_ID], 100.0),
        )
        assert "returned nothing" not in notify.async_create.call_args.args[1]

    async def test_a_day_of_zeros_is_written_as_no_usage(self, hass):
        """Hours with a value of 0 say the day had no usage: stale rows go."""
        await record(hass, KWH_STATISTIC_ID, [(BEFORE, 100.0), (at(4, 3), 150.0)])
        client = contact_with_usage()
        client.hourly[DAYS[4]] = [hour_point(DAYS[4], h, "0.00") for h in range(24)]

        await make_coordinator(hass, client).async_rebuild(10)

        usage = expected_usage([d for d in DAYS if d != DAYS[4]])
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            [(BEFORE, 100.0)]
            + every_hour(WINDOW_START, usage[KWH_STATISTIC_ID], 100.0),
        )

    async def test_many_kept_days_are_counted(self, hass):
        await record(
            hass,
            KWH_STATISTIC_ID,
            [(BEFORE, 100.0)] + [(at(i, 3), 100.0 + i) for i in range(1, 8)],
        )
        client = contact_with_usage()
        for day in DAYS[1:8]:
            client.hourly[day] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        assert (
            f"Contact Energy returned nothing for 7 days from {DAYS[1]} to "
            f"{DAYS[7]}, so"
        ) in notify.async_create.call_args.args[1]
        await assert_never_drops(hass)

    async def test_baseline_found_beyond_the_usual_lookback(self, hass):
        old = WINDOW_START - timedelta(days=100)
        await record(hass, KWH_STATISTIC_ID, [(old, 100.0)])
        client = contact_with_usage()

        await make_coordinator(hass, client).async_rebuild(10)

        rows = await recorded(hass, KWH_STATISTIC_ID)
        assert rows[0] == (old, 100.0)
        assert rows[1] == (WINDOW_START, 101.0)

    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    @pytest.mark.parametrize("seeded", [True, False], ids=["history", "no history"])
    async def test_a_failing_day_changes_nothing(self, hass, error, seeded):
        """All or nothing, even with nothing recorded after the failed day
        (where a refresh would write the days before it)."""
        if seeded:
            await seed_corrupted_history(hass)
        before = await all_rows(hass)
        client = contact_with_usage()
        client.errors[DAYS[6]] = error

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        assert client.days == DAYS[:7]
        assert await all_rows(hass) == before
        call = notify.async_create.call_args
        assert call.args[1] == (
            f"Rebuilding stopped: Contact Energy couldn't supply usage for "
            f"{DAYS[6]}. Nothing was changed. Try again later."
        )
        assert call.kwargs == {
            "title": "Contact Energy — rebuilding usage history failed",
            "notification_id": REBUILD_NOTIFICATION_ID,
        }

    async def test_leading_failures_skipped_when_nothing_is_recorded_before(self, hass):
        """Days before the account started, as a refresh treats them."""
        client = contact_with_usage()
        client.errors.update({d: CannotConnect() for d in DAYS[:2]})

        await make_coordinator(hass, client).async_rebuild(10)

        assert client.days == DAYS
        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            every_hour(
                contact_midnight(DAYS[2]),
                expected_usage(DAYS[2:])[KWH_STATISTIC_ID],
            ),
        )

    async def test_many_leading_failures_find_where_the_account_starts(self, hass):
        """Asking for more days than the account has does no harm."""
        client = contact_with_usage()
        client.errors.update({d: CannotConnect() for d in DAYS[:6]})

        await make_coordinator(hass, client).async_rebuild(10)

        assert_rows(
            await recorded(hass, KWH_STATISTIC_ID),
            every_hour(
                contact_midnight(DAYS[6]),
                expected_usage(DAYS[6:])[KWH_STATISTIC_ID],
            ),
        )
        await assert_never_drops(hass)

    async def test_every_day_failing_stops_with_a_hint(self, hass):
        client = contact_with_usage()
        client.errors.update({d: CannotConnect() for d in DAYS})

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        # Three days in a row, then a binary search over the other seven.
        assert client.days[:3] == DAYS[:3]
        assert len(client.days) <= 3 + 3
        assert await all_rows(hass) == {s: [] for s in ELECTRICITY}
        assert notify.async_create.call_args.args[1] == (
            f"Rebuilding stopped: Contact Energy couldn't supply usage for "
            f"{DAYS[2]}. Nothing was changed. If {DAYS[2]} is before your Contact "
            "Energy account started, run the action again with fewer days; "
            "otherwise try again later."
        )

    async def test_a_failing_first_day_blocks_with_history_before(self, hass):
        """Skipping it would leave rows recorded on it out of step."""
        await seed_corrupted_history(hass)
        before = await all_rows(hass)
        client = contact_with_usage()
        client.errors[DAYS[0]] = CannotConnect()

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        assert client.days == DAYS[:1]
        assert await all_rows(hass) == before
        assert (
            "run the action again with fewer days"
            in (notify.async_create.call_args.args[1])
        )

    async def test_refused_password_asks_to_sign_in_and_changes_nothing(self, hass):
        await seed_corrupted_history(hass)
        before = await all_rows(hass)
        client = contact_with_usage()
        client.errors[DAYS[3]] = InvalidAuth()

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)
        await hass.async_block_till_done()

        assert await all_rows(hass) == before
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        assert (
            "refused the password. Nothing was changed"
            in (notify.async_create.call_args.args[1])
        )

    async def test_unexpected_error_is_reported(self, hass, caplog):
        await seed_corrupted_history(hass)
        before = await all_rows(hass)
        client = contact_with_usage()
        coordinator = make_coordinator(hass, client)

        with (
            patch.object(history_module, "persistent_notification") as notify,
            patch.object(
                coordinator, "_async_write_electricity", side_effect=RuntimeError
            ),
        ):
            await coordinator.async_rebuild(10)

        assert await all_rows(hass) == before
        assert "Rebuilding usage history failed" in caplog.text
        assert notify.async_create.call_args.kwargs["title"] == (
            "Contact Energy — rebuilding usage history failed"
        )
        assert coordinator.history_busy is False

    async def test_progress_then_a_finished_notification(self, hass):
        client = FakeClient()
        days = days_back(40)
        client.hourly = {d: two_points(d) for d in days}

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(40)

        calls = notify.async_create.call_args_list
        assert [c.args[1] for c in calls] == [
            "Fetched 1 of 40 days (2%).",
            "Fetched 21 of 40 days (52%).",
            "Fetched 40 of 40 days (100%).",
            f"Rebuilt electricity usage and cost from {days[0]} to {days[-1]}, the "
            "last day Contact Energy has usage for.",
        ]
        assert [c.kwargs["title"] for c in calls] == [
            "Contact Energy — rebuilding usage history"
        ] * 3 + ["Contact Energy — usage history rebuilt"]
        assert {c.kwargs["notification_id"] for c in calls} == {REBUILD_NOTIFICATION_ID}
        notify.async_dismiss.assert_not_called()

    async def test_names_the_last_day_with_usage(self, hass):
        client = contact_with_usage()
        for day in DAYS[-2:]:
            client.hourly[day] = []

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client).async_rebuild(10)

        assert notify.async_create.call_args.args[1] == (
            f"Rebuilt electricity usage and cost from {DAYS[0]} to {DAYS[-3]}, the "
            "last day Contact Energy has usage for."
        )

    @pytest.mark.parametrize(
        ("history_before", "days", "said"),
        [(True, None, True), (True, 10, False), (False, None, False)],
        ids=["default days", "days given", "nothing older"],
    )
    async def test_says_when_older_history_was_not_rebuilt(
        self, hass, history_before, days, said
    ):
        if history_before:
            await record(hass, KWH_STATISTIC_ID, [(BEFORE, 100.0)])
        client = contact_with_usage()

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, client, usage_days=10).async_rebuild(days)

        assert client.days == DAYS
        message = notify.async_create.call_args.args[1]
        assert (
            f"History before {DAYS[0]} wasn't rebuilt. To reach older problems, run "
            "the action again with more days (up to 365)."
        ) in message or not said
        assert ("wasn't rebuilt" in message) is said

    async def test_finished_only_once_the_recorder_has_committed(self, hass):
        events: list[str] = []
        recorder = history_module.get_recorder_instance(hass)
        real_wait = recorder.async_block_till_done

        async def wait():
            events.append("committed")
            await real_wait()

        with (
            patch.object(recorder, "async_block_till_done", wait),
            patch.object(history_module, "persistent_notification") as notify,
        ):
            notify.async_create.side_effect = lambda *a, **k: events.append(k["title"])
            await make_coordinator(hass, contact_with_usage()).async_rebuild(10)

        assert events[-2:] == ["committed", "Contact Energy — usage history rebuilt"]

    async def test_no_usage_at_all_changes_nothing(self, hass):
        await seed_corrupted_history(hass)
        before = await all_rows(hass)

        with patch.object(history_module, "persistent_notification") as notify:
            await make_coordinator(hass, FakeClient()).async_rebuild(10)

        assert await all_rows(hass) == before
        assert notify.async_create.call_args.args[1] == (
            f"Contact Energy returned no usage from {DAYS[0]} to {DAYS[-1]}, so "
            "nothing was changed."
        )

    @pytest.mark.parametrize(("days", "fetched"), [(0, 1), (-3, 1), (1000, 365)])
    async def test_days_are_clamped(self, hass, days, fetched):
        client = FakeClient()
        await make_coordinator(hass, client).async_rebuild(days)
        assert len(client.days) == fetched
        assert client.days[-1] == TODAY - timedelta(days=1)

    async def test_gas_is_not_touched(self, hass):
        gas_rows = [(contact_midnight(DAYS[0]), 5.0)]
        await record(hass, GAS_KWH_STATISTIC_ID, gas_rows)
        client = FakeClient(gas=True)
        client.hourly = {d: two_points(d) for d in DAYS}

        await make_coordinator(
            hass, client, enable_gas=True, gas_price_per_kwh=0.2
        ).async_rebuild(10)

        assert client.gas_requests == []
        assert await recorded(hass, GAS_KWH_STATISTIC_ID) == gas_rows

    async def test_busy_while_running_and_cleared_after(self, hass):
        coordinator = make_coordinator(hass, contact_with_usage())
        seen = []

        async def refresh(*args, **kwargs):
            seen.append(coordinator.history_busy)
            return False

        with patch.object(coordinator, "_async_refresh_electricity", refresh):
            await coordinator.async_rebuild(10)
        assert seen == [True]
        assert coordinator.history_busy is False

    async def test_cancelling_dismisses_progress_and_clears_busy(self, hass):
        coordinator = make_coordinator(hass, contact_with_usage())
        started = asyncio.Event()

        async def never_finishes(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with (
            patch.object(coordinator, "_async_refresh_electricity", never_finishes),
            patch.object(history_module, "persistent_notification") as notify,
        ):
            task = hass.async_create_task(coordinator.async_rebuild(10))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        notify.async_dismiss.assert_called_once_with(hass, REBUILD_NOTIFICATION_ID)
        assert coordinator.history_busy is False

    async def test_a_refresh_waits_for_the_rebuild(self, hass):
        """Both rewrite the same statistics from a baseline read first."""
        events: list[str] = []
        client = contact_with_usage()
        client.events = events
        coordinator = make_coordinator(hass, client, usage_days=10)

        def publish(*args):
            events.append("publish")
            async_publish(*args)

        with patch.object(coordinator_module, "async_publish", publish):
            await asyncio.gather(
                coordinator.async_rebuild(10), coordinator._async_update_data()
            )

        assert events == (
            ["fetch"] * 10
            + ["publish"] * 3
            + ["fetch"] * RECENT_DAYS
            + ["publish"] * 3
            + ["bill"]
        )


@pytest.mark.usefixtures("nz")
class TestAfterARebuild:
    async def test_refreshes_stay_continuous(self, hass, freezer):
        """Refreshes after a rebuild, including Contact revising a day (an
        hour going to zero, a new hour) and new days arriving, never leave a
        negative change or a missing hour."""
        await seed_corrupted_history(hass)
        client = contact_with_usage()
        coordinator = make_coordinator(hass, client, usage_days=90)
        await coordinator.async_rebuild(10)
        rebuilt = await all_rows(hass)

        await coordinator._async_update_data()
        assert await all_rows(hass) == rebuilt

        revised = DAYS[-2]
        client.hourly[revised] = [
            hour_point(revised, 0, "3.0", dollars="1.00", offpeak="0.00"),
            hour_point(revised, 20, "0.5", dollars="0.10", offpeak="0.5"),
        ]
        await coordinator._async_update_data()
        await assert_never_drops(hass)
        await assert_every_hour_recorded(hass, WINDOW_START, at(9, 12))
        rows = dict(await recorded(hass, KWH_STATISTIC_ID))
        assert rows[at(8, 12)] == rows[at(8, 0)]
        assert rows[at(8, 20)] == rows[at(8, 0)] + 0.5

        for _ in range(3):
            freezer.tick(timedelta(days=1))
            yesterday = coordinator_module.contact_today() - timedelta(days=1)
            client.hourly[yesterday] = two_points(yesterday)
            await coordinator._async_update_data()
            await assert_never_drops(hass)
            await assert_every_hour_recorded(
                hass, WINDOW_START, contact_midnight(yesterday) + timedelta(hours=12)
            )

        total = 100.0 + 3.0 * 12 + (3.0 + 0.5)
        assert (await recorded(hass, KWH_STATISTIC_ID))[-1][1] == pytest.approx(total)

    async def test_next_start_does_not_reload_or_refill(self, hass):
        client = contact_with_usage()
        coordinator = make_coordinator(hass, client, usage_days=10)
        await coordinator.async_rebuild(10)
        rebuilt = await all_rows(hass)
        client.days.clear()

        await coordinator.async_load_history()

        assert client.days == []
        assert await all_rows(hass) == rebuilt


# ---------------------------------------------------------------------------
# End to end: the real client against a mocked Contact API
# ---------------------------------------------------------------------------


async def test_rebuild_with_the_real_client(
    recorder_mock, hass, freezer, requests_mock
):
    from .test_coordinator import MockContact

    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(NOW)
    contact = MockContact(requests_mock)
    await seed_corrupted_history(hass)
    coordinator = real(hass, usage_days=90)

    await coordinator.async_rebuild(10)

    # Signing in first probes one day to find the electricity contract.
    assert contact.usage_days()[1:] == DAYS
    assert contact.login.call_count == 1
    rows = await recorded(hass, KWH_STATISTIC_ID)
    # Contact has 1 kWh every hour of the ten days; the tail row is after
    # the last of them.
    assert_rows(
        rows,
        [(BEFORE, 100.0)]
        + every_hour(
            WINDOW_START,
            {WINDOW_START + timedelta(hours=h): 1.0 for h in range(240)},
            base=100.0,
        ),
    )
    await assert_never_drops(hass)

"""Tests for the repair issue shown while an older day can't be fetched."""

from datetime import timedelta

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.contact_energy.api import CannotConnect, InvalidAuth, NoAccount
from custom_components.contact_energy.const import DOMAIN, RECENT_DAYS
from custom_components.contact_energy.history import (
    STUCK_DAY_ISSUE_ID,
    contact_midnight,
)

from .common import FakeClient
from .conftest import HA_FIXTURES
from .test_coordinator import (
    NOW,
    TODAY,
    daily,
    days_back,
    filling,
    make_coordinator,
    record,
)

pytestmark = HA_FIXTURES

OLD = TODAY - timedelta(days=20)


@pytest.fixture
async def nz(recorder_mock, hass, freezer):
    """New Zealand time, at noon on TODAY."""
    await hass.config.async_set_time_zone("Pacific/Auckland")
    freezer.move_to(NOW)


def issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, STUCK_DAY_ISSUE_ID)


def contact_with(*failing, error=None):
    client = FakeClient()
    client.hourly = daily(*days_back(30))
    for day in failing:
        client.errors[day] = error or CannotConnect()
    return client


@pytest.mark.usefixtures("nz")
class TestStuckDay:
    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    async def test_shown_when_an_old_day_holds_up_the_backfill(self, hass, error):
        client = contact_with(OLD, error=error)

        await make_coordinator(hass, client, usage_days=30).async_backfill()

        shown = issue(hass)
        assert shown is not None
        assert shown.active
        assert shown.is_fixable is False
        assert shown.is_persistent is False
        assert shown.severity is ir.IssueSeverity.WARNING
        assert shown.translation_key == "stuck_day"
        # Only the date: never the login or account.
        assert shown.translation_placeholders == {"date": OLD.isoformat()}
        assert shown.learn_more_url == (
            "https://github.com/leashjay/ha-contact-energy#troubleshooting"
        )
        assert shown.data is None

    @pytest.mark.parametrize("age", [20, RECENT_DAYS + 1])
    async def test_shown_when_an_old_day_holds_up_gap_filling(self, hass, age):
        old = TODAY - timedelta(days=age)
        await record(
            hass,
            "contact_energy:energy_consumption",
            [(contact_midnight(old - timedelta(days=1)), 1.0)],
        )
        client = contact_with(old)
        coordinator = filling(hass, client, usage_days=30)

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert client.days == [old - timedelta(days=1), old]
        assert issue(hass).translation_placeholders == {"date": old.isoformat()}

    async def test_removed_once_the_day_loads(self, hass):
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_load_history()
        assert issue(hass) is not None

        del client.errors[OLD]
        client.days.clear()
        await coordinator.async_load_history()

        assert client.days[1] == OLD
        assert issue(hass) is None

    async def test_still_shown_while_the_day_keeps_failing(self, hass):
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        for _ in range(2):
            await coordinator.async_backfill()
            assert issue(hass).translation_placeholders == {"date": OLD.isoformat()}

    async def test_moves_to_the_next_day_that_holds_things_up(self, hass):
        client = contact_with(OLD, OLD + timedelta(days=2))
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_load_history()

        del client.errors[OLD]
        await coordinator.async_load_history()

        later = (OLD + timedelta(days=2)).isoformat()
        assert issue(hass).translation_placeholders == {"date": later}

    async def test_not_shown_for_a_recent_day(self, hass):
        """Contact is often still finalising recent days."""
        recent = TODAY - timedelta(days=RECENT_DAYS - 1)
        client = contact_with(recent)

        with pytest.raises(UpdateFailed):
            await make_coordinator(hass, client, usage_days=30)._async_update_data()

        assert client.days[-1] == recent
        assert issue(hass) is None

    async def test_not_shown_when_contact_is_down(self, hass):
        """The first requests fail: an outage, not a day Contact can't supply."""
        client = contact_with(*days_back(30))
        await make_coordinator(hass, client, usage_days=30).async_backfill()
        assert issue(hass) is None

    async def test_not_shown_for_a_refused_password(self, hass):
        """Home Assistant asks the user to sign in again instead."""
        client = contact_with(OLD, error=InvalidAuth())
        await make_coordinator(hass, client, usage_days=30).async_backfill()
        assert issue(hass) is None

    async def test_not_shown_by_a_rebuild(self, hass):
        """The rebuild's own notification names the day."""
        client = contact_with(OLD)
        await make_coordinator(hass, client, usage_days=30).async_rebuild(30)
        assert issue(hass) is None

    async def test_removed_when_a_rebuild_loads_the_day(self, hass):
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()
        del client.errors[OLD]

        await coordinator.async_rebuild(30)

        assert issue(hass) is None

    async def test_removed_when_a_later_run_finishes(self, hass):
        """Nothing before that run is waiting any more."""
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()
        assert issue(hass) is not None

        await coordinator._async_refresh_electricity(OLD + timedelta(days=1), 5)

        assert OLD not in client.days[-5:]
        assert issue(hass) is None

    async def test_kept_by_the_usual_refresh(self, hass):
        """It always starts after the stuck day, which is still waiting."""
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()

        await coordinator._async_update_data()
        # The refresh retries the backfill in the background; let it finish
        # before the recorder is shut down.
        await hass.async_block_till_done(wait_background_tasks=True)

        assert issue(hass) is not None

    async def test_kept_after_a_later_run_fails(self, hass):
        """Here Contact is down: the later run's first request fails."""
        client = contact_with(OLD, OLD + timedelta(days=1))
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()

        with pytest.raises(CannotConnect):
            await coordinator._async_refresh_electricity(OLD + timedelta(days=1), 5)

        assert issue(hass).translation_placeholders == {"date": OLD.isoformat()}

    async def test_removed_when_the_day_leaves_the_history(self, hass, freezer):
        client = contact_with(OLD)
        coordinator = make_coordinator(hass, client, usage_days=30)
        await coordinator.async_backfill()

        freezer.tick(timedelta(days=11))
        await coordinator._async_update_data()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert issue(hass) is None

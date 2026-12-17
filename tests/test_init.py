"""Tests for setting up, unloading and migrating the integration."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from dataclasses import replace
from datetime import date, timedelta
import json
import logging
from pathlib import Path
import re
from unittest.mock import patch

import pytest
import voluptuous as vol
import yaml
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_REAUTH,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.service import async_get_all_descriptions
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.contact_energy import async_migrate_entry
from custom_components.contact_energy.api import CannotConnect, InvalidAuth, NoAccount
from custom_components.contact_energy.const import (
    DOMAIN,
    MAX_USAGE_DAYS,
    RECENT_DAYS,
    UPDATE_INTERVAL,
)
from custom_components.contact_energy.coordinator import (
    ContactEnergyCoordinator,
    account_hash,
)

from .common import FakeClient
from .conftest import HA_FIXTURES

pytestmark = HA_FIXTURES

EMAIL = "User@Example.com"


@pytest.fixture
def client() -> FakeClient:
    return FakeClient(gas=True)


@pytest.fixture(autouse=True)
def use_fake_client(client: FakeClient) -> Generator[list[tuple[str, str]]]:
    """Make setup build the fake client; yields the credentials it was given."""
    made: list[tuple[str, str]] = []

    def build(email: str, password: str) -> FakeClient:
        made.append((email, password))
        return client

    with patch("custom_components.contact_energy.ContactEnergyClient", build):
        yield made


@pytest.fixture(autouse=True)
async def stop_background_work(
    recorder_mock, hass: HomeAssistant
) -> AsyncGenerator[None]:
    """Unload what a test left loaded, so the history backfill is cancelled
    before the recorder's executor is shut down."""
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def make_entry(
    hass: HomeAssistant,
    *,
    minor_version: int = 3,
    title: str = "Contact Energy",
    options: dict | None = None,
    **kwargs,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=EMAIL.lower(),
        version=1,
        minor_version=minor_version,
        data={"email": EMAIL, "password": "pw", "usage_days": 5},
        options=options or {},
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


def enabled_sensors(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Register both sensors enabled, as an install from before 2.3 has them."""
    registry = er.async_get(hass)
    for fuel, object_id in (
        ("electricity", "contact_energy_usage"),
        ("gas", "contact_energy_gas_usage"),
    ):
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{fuel}",
            config_entry=entry,
            suggested_object_id=object_id,
        )


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


# ---------------------------------------------------------------------------
# Setup and unload
# ---------------------------------------------------------------------------


class TestSetup:
    async def test_loads_with_a_coordinator_and_the_stored_login(
        self, hass, client, use_fake_client
    ):
        entry = make_entry(hass)

        assert await setup(hass, entry)

        assert entry.state is ConfigEntryState.LOADED
        assert isinstance(entry.runtime_data, ContactEnergyCoordinator)
        assert entry.runtime_data.client is client
        assert use_fake_client == [(EMAIL, "pw")]
        assert client.days  # the first refresh ran during setup
        # The options flow reloads the entry itself. An update listener as
        # well would trip Home Assistant's check in
        # async_update_reload_and_abort (an error from 2026.12).
        assert entry.update_listeners == []

    async def test_saves_a_hash_of_the_account_after_signing_in(
        self, hass, client, use_fake_client, freezer
    ):
        client.session = replace(client.session, account_id="ACCOUNT-778899")
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

        saved = entry.data["account_hash"]
        assert saved == account_hash(entry.entry_id, "ACCOUNT-778899")
        assert "778899" not in saved
        # Saving it didn't reload the entry.
        assert entry.state is ConfigEntryState.LOADED
        assert len(use_fake_client) == 1

        client.session = replace(client.session, account_id="ACCOUNT-2")
        freezer.tick(UPDATE_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.data["account_hash"] == saved

    async def test_no_hash_is_saved_when_signing_in_fails(self, hass, client):
        client.errors["sign_in"] = CannotConnect()
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert "account_hash" not in entry.data

    async def test_keeps_updating_with_every_entity_disabled(
        self, hass, client, freezer
    ):
        """With no entity listening (as when all are disabled), updates go on."""
        entry = make_entry(hass, options={"enable_gas": True})
        with patch("custom_components.contact_energy.PLATFORMS", []):
            await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.async_entity_ids("sensor") == []
        client.days.clear()

        freezer.tick(UPDATE_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert client.days

    async def test_disabling_the_integration_stops_all_updates(
        self, hass, client, freezer
    ):
        """Disabling the integration, not its sensors, is how a user stops it:
        the entry unloads, the listener goes with it, and Contact isn't
        contacted again."""
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        sign_ins = client.sign_in_calls

        assert await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        client.days.clear()
        freezer.tick(UPDATE_INTERVAL * 4)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.state is ConfigEntryState.NOT_LOADED
        assert not coordinator._listeners
        assert client.days == []
        assert client.sign_in_calls == sign_ins

    async def test_a_new_install_registers_the_sensors_hidden_and_disabled(self, hass):
        entry = make_entry(hass, options={"enable_gas": True})
        await setup(hass, entry)

        registry = er.async_get(hass)
        for fuel, entity_id, key in (
            ("electricity", "sensor.contact_energy_usage", "usage"),
            ("gas", "sensor.contact_energy_gas_usage", "gas_usage"),
        ):
            assert (
                registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_{fuel}"
                )
                == entity_id
            )
            reg_entry = registry.async_get(entity_id)
            assert reg_entry.config_entry_id == entry.entry_id
            assert reg_entry.hidden_by is er.RegistryEntryHider.INTEGRATION
            assert reg_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert reg_entry.translation_key == key
            assert reg_entry.entity_category is EntityCategory.DIAGNOSTIC
            assert hass.states.get(entity_id) is None

    async def test_electricity_sensor(self, hass):
        entry = make_entry(hass)
        enabled_sensors(hass, entry)
        await setup(hass, entry)

        entity_id = "sensor.contact_energy_usage"
        assert er.async_get(hass).async_get(entity_id).disabled_by is None
        state = hass.states.get(entity_id)
        assert state.state == "0"
        assert state.attributes["friendly_name"] == "Contact Energy Usage"
        assert state.attributes["unit_of_measurement"] == "kWh"
        assert state.attributes["device_class"] == "energy"
        # Its state is always 0, so it must not be offered as an Energy
        # dashboard source.
        assert "state_class" not in state.attributes

    async def test_one_service_device_per_entry(self, hass):
        entry = make_entry(hass, options={"enable_gas": True})
        await setup(hass, entry)

        (device,) = dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        assert device.identifiers == {(DOMAIN, entry.entry_id)}
        assert device.name == "Contact Energy"
        assert device.manufacturer == "Contact Energy"
        assert device.entry_type is dr.DeviceEntryType.SERVICE
        entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        assert {f"{entry.entry_id}_electricity", f"{entry.entry_id}_gas"} <= {
            e.unique_id for e in entities
        }
        assert {e.device_id for e in entities} == {device.id}

    async def test_gas_sensor_only_when_gas_is_enabled(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)
        registry = er.async_get(hass)
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_gas")
            is None
        )

    async def test_gas_sensor(self, hass):
        entry = make_entry(hass, options={"enable_gas": True})
        enabled_sensors(hass, entry)
        await setup(hass, entry)

        state = hass.states.get("sensor.contact_energy_gas_usage")
        assert state.state == "0"
        assert state.attributes["friendly_name"] == "Contact Energy Gas usage"
        assert state.attributes["device_class"] == "energy"
        assert "state_class" not in state.attributes

    async def test_turning_gas_off_removes_the_gas_sensor(self, hass):
        entry = make_entry(hass, options={"enable_gas": True})
        await setup(hass, entry)
        registry = er.async_get(hass)
        assert registry.async_get("sensor.contact_energy_gas_usage")

        hass.config_entries.async_update_entry(entry, options={"enable_gas": False})
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.state is ConfigEntryState.LOADED
        assert registry.async_get("sensor.contact_energy_gas_usage") is None
        assert hass.states.get("sensor.contact_energy_gas_usage") is None
        assert registry.async_get("sensor.contact_energy_usage")

    async def test_outage_at_setup_retries_later(self, hass, client):
        client.errors["sign_in"] = CannotConnect()
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert not hass.states.async_entity_ids("sensor")
        assert entry.reason == (
            "Contact Energy couldn't be reached or gave an unusable answer"
        )
        assert entry.error_reason_translation_key == "cannot_connect"

    async def test_no_account_at_setup_is_an_error_not_retried(self, hass, client):
        client.errors["sign_in"] = NoAccount()
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert not hass.states.async_entity_ids("sensor")
        assert entry.reason == (
            "No Contact Energy account with a contract was found on this login"
        )
        assert entry.error_reason_translation_key == "no_account"

    async def test_no_account_later_keeps_the_regular_updates(
        self, hass, client, freezer
    ):
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        client.errors["sign_in"] = NoAccount()

        freezer.tick(UPDATE_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not entry.runtime_data.last_update_success

        del client.errors["sign_in"]
        freezer.tick(UPDATE_INTERVAL)
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.last_update_success
        assert entry.state is ConfigEntryState.LOADED

    async def test_refused_password_at_setup_asks_to_sign_in_again(self, hass, client):
        client.errors["sign_in"] = InvalidAuth()
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert entry.reason == "Contact Energy refused the email address or password"
        assert entry.error_reason_translation_key == "invalid_auth"
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        assert flows[0]["context"]["entry_id"] == entry.entry_id

    async def test_sensors_become_unavailable_when_a_refresh_fails(self, hass, client):
        entry = make_entry(hass)
        enabled_sensors(hass, entry)
        await setup(hass, entry)

        client.errors["sign_in"] = CannotConnect()
        await entry.runtime_data.async_refresh()

        assert hass.states.get("sensor.contact_energy_usage").state == STATE_UNAVAILABLE
        assert str(entry.runtime_data.last_exception) == (
            "Contact Energy couldn't be reached or gave an unusable answer"
        )

    async def test_gas_sensor_is_unavailable_while_gas_fails(self, hass, client):
        entry = make_entry(hass, options={"enable_gas": True})
        enabled_sensors(hass, entry)
        await setup(hass, entry)
        gas, electricity = (
            "sensor.contact_energy_gas_usage",
            "sensor.contact_energy_usage",
        )
        assert hass.states.get(gas).state == "0"

        client.errors["gas"] = CannotConnect()
        await entry.runtime_data.async_refresh()
        assert hass.states.get(gas).state == STATE_UNAVAILABLE
        assert hass.states.get(electricity).state == "0"

        del client.errors["gas"]
        await entry.runtime_data.async_refresh()
        assert hass.states.get(gas).state == "0"

    async def test_unload(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED


class TestStuckDayIssue:
    async def test_unloading_removes_it(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)
        entry.runtime_data._report_stuck_day(date(2026, 5, 1))
        issues = ir.async_get(hass)
        assert issues.async_get_issue(DOMAIN, "stuck_day") is not None

        assert await hass.config_entries.async_unload(entry.entry_id)

        assert issues.async_get_issue(DOMAIN, "stuck_day") is None


class TestBackfillAtSetup:
    async def test_history_loads_in_the_background_after_setup(self, hass, client):
        entry = make_entry(hass, options={"usage_days": 30})

        assert await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

        # The first refresh (7 days), then the whole 30-day window.
        assert len(client.days) == RECENT_DAYS + 30
        assert client.days[RECENT_DAYS] == client.days[-1] - timedelta(days=29)

    async def test_unloading_cancels_the_backfill(self, hass, client):
        entry = make_entry(hass, options={"usage_days": 30})
        started = []

        async def never_finishes(self):
            started.append(True)
            await hass.loop.create_future()

        with patch.object(ContactEnergyCoordinator, "async_backfill", never_finishes):
            await setup(hass, entry)
            # Setup finished without waiting for the backfill.
            assert entry.state is ConfigEntryState.LOADED
            assert started == [True]
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED


# ---------------------------------------------------------------------------
# Several entries
# ---------------------------------------------------------------------------


class TestSeveralEntries:
    async def test_warns_when_several_entries_are_set_up(self, hass, caplog):
        make_entry(hass)
        second = MockConfigEntry(
            domain=DOMAIN,
            title="Contact Energy",
            unique_id="other@example.com",
            version=1,
            minor_version=2,
            data={"email": "other@example.com", "password": "pw", "usage_days": 5},
        )
        second.add_to_hass(hass)

        with caplog.at_level(logging.WARNING):
            await setup(hass, second)

        assert "2 Contact Energy entries are set up" in caplog.text
        assert "other@example.com" not in caplog.text

    async def test_no_warning_for_one_entry(self, hass, caplog):
        await setup(hass, make_entry(hass))
        assert "entries are set up" not in caplog.text

    @pytest.mark.parametrize(
        "kwargs",
        [{"source": SOURCE_IGNORE}, {"disabled_by": ConfigEntryDisabler.USER}],
    )
    async def test_ignored_or_disabled_entries_do_not_count(self, hass, caplog, kwargs):
        MockConfigEntry(
            domain=DOMAIN,
            unique_id="other@example.com",
            version=1,
            minor_version=2,
            data={"email": "other@example.com", "password": "pw"},
            **kwargs,
        ).add_to_hass(hass)

        await setup(hass, make_entry(hass))

        assert "entries are set up" not in caplog.text


# ---------------------------------------------------------------------------
# Migration from 1.1: unique IDs and title without the email address
# ---------------------------------------------------------------------------


def old_entities(hass, entry, email=EMAIL):
    registry = er.async_get(hass)
    electricity = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"contact_energy_{email.lower()}",
        config_entry=entry,
        suggested_object_id="contact_energy_usage",
    )
    gas = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"contact_energy_{email.lower()}_gas",
        config_entry=entry,
        suggested_object_id="contact_energy_gas_usage",
    )
    return electricity.entity_id, gas.entity_id


class TestMigration:
    async def test_unique_ids_move_to_the_entry_id(self, hass):
        entry = make_entry(
            hass, minor_version=1, title=EMAIL, options={"enable_gas": True}
        )
        electricity_id, gas_id = old_entities(hass, entry)

        assert await setup(hass, entry)

        registry = er.async_get(hass)
        assert (
            registry.async_get(electricity_id).unique_id
            == f"{entry.entry_id}_electricity"
        )
        assert registry.async_get(gas_id).unique_id == f"{entry.entry_id}_gas"
        # The same entities are used afterwards: no duplicates.
        usage = [
            e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if e.unique_id.endswith(("_electricity", "_gas"))
        ]
        assert sorted(usage) == sorted([electricity_id, gas_id])
        assert hass.states.get(electricity_id).state == "0"

    async def test_entity_ids_and_user_settings_are_kept(self, hass):
        entry = make_entry(hass, minor_version=1, title=EMAIL)
        registry = er.async_get(hass)
        electricity_id, _ = old_entities(hass, entry)
        registry.async_update_entity(
            electricity_id, new_entity_id="sensor.my_power", name="Mine"
        )

        await setup(hass, entry)

        migrated = registry.async_get("sensor.my_power")
        assert migrated.unique_id == f"{entry.entry_id}_electricity"
        assert migrated.name == "Mine"

    async def test_title_that_is_the_email_becomes_contact_energy(self, hass):
        entry = make_entry(hass, minor_version=1, title=EMAIL)
        await setup(hass, entry)
        assert entry.title == "Contact Energy"
        assert (entry.version, entry.minor_version) == (1, 3)

    async def test_title_the_user_chose_is_kept(self, hass):
        entry = make_entry(hass, minor_version=1, title="Bach")
        await setup(hass, entry)
        assert entry.title == "Bach"
        assert entry.minor_version == 3

    async def test_other_entities_are_left_alone(self, hass):
        entry = make_entry(hass, minor_version=1, title=EMAIL)
        registry = er.async_get(hass)
        other = registry.async_get_or_create(
            "sensor", DOMAIN, "something_else", config_entry=entry
        )

        await setup(hass, entry)

        assert registry.async_get(other.entity_id).unique_id == "something_else"

    async def test_current_entries_are_not_migrated(self, hass):
        entry = make_entry(hass, minor_version=2, title=EMAIL)
        with patch(
            "custom_components.contact_energy.er.async_migrate_entries"
        ) as migrate:
            await setup(hass, entry)
        migrate.assert_not_called()
        assert entry.title == EMAIL

    async def test_newer_major_version_is_refused(self, hass):
        entry = MockConfigEntry(
            domain=DOMAIN, version=2, minor_version=1, data={"email": EMAIL}
        )
        entry.add_to_hass(hass)

        assert not await setup(hass, entry)
        assert entry.state is ConfigEntryState.MIGRATION_ERROR

    async def test_migrate_entry_refuses_newer_versions_directly(self, hass):
        entry = MockConfigEntry(domain=DOMAIN, version=2, data={"email": EMAIL})
        assert await async_migrate_entry(hass, entry) is False


def entry_with(hass, *, minor_version=2, data=None, options=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id=EMAIL.lower(),
        version=1,
        minor_version=minor_version,
        data={"email": EMAIL, "password": "pw", "usage_days": 5, **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


class TestGasPriceMigration:
    async def test_the_price_in_the_options_becomes_a_schedule(self, hass):
        entry = entry_with(
            hass,
            data={"gas_price_per_kwh": 0.05},
            options={"usage_days": 30, "gas_price_per_kwh": 0.15},
        )
        assert await setup(hass, entry)

        assert (entry.version, entry.minor_version) == (1, 3)
        assert entry.options == {
            "usage_days": 30,
            "gas_prices": [{"from": "2000-01-01", "price": 0.15}],
        }
        assert "gas_price_per_kwh" not in entry.data
        assert entry.runtime_data.gas_prices == [(date(2000, 1, 1), 0.15)]

    async def test_the_setup_price_is_used_if_options_were_never_saved(self, hass):
        entry = entry_with(hass, data={"gas_price_per_kwh": "0.2"})
        await setup(hass, entry)
        assert entry.options == {"gas_prices": [{"from": "2000-01-01", "price": 0.2}]}
        data = {k: v for k, v in entry.data.items() if k != "account_hash"}
        assert data == {"email": EMAIL, "password": "pw", "usage_days": 5}

    @pytest.mark.parametrize("price", [0, 0.0, -1, "x", None, float("nan")])
    async def test_no_usable_price_is_an_empty_schedule(self, hass, price):
        entry = entry_with(hass, options={"gas_price_per_kwh": price})
        await setup(hass, entry)
        assert entry.options == {"gas_prices": []}

    async def test_no_price_at_all_is_an_empty_schedule(self, hass):
        entry = entry_with(hass)
        await setup(hass, entry)
        assert entry.options == {"gas_prices": []}

    async def test_an_existing_schedule_is_kept(self, hass):
        schedule = [{"from": "2026-01-01", "price": 0.3}]
        entry = entry_with(
            hass, options={"gas_price_per_kwh": 0.1, "gas_prices": schedule}
        )
        await setup(hass, entry)
        assert entry.options == {"gas_prices": schedule}

    async def test_from_version_1_1_runs_both_steps(self, hass):
        entry = entry_with(hass, minor_version=1, options={"gas_price_per_kwh": 0.12})
        await setup(hass, entry)
        assert entry.minor_version == 3
        assert entry.options == {"gas_prices": [{"from": "2000-01-01", "price": 0.12}]}

    async def test_current_entries_are_left_alone(self, hass):
        options = {"gas_prices": [], "gas_price_per_kwh": 0.12}
        entry = entry_with(hass, minor_version=3, options=options)
        await setup(hass, entry)
        assert entry.options == options


class TestRollBackAndForward:
    """2.2.0 loads a 1.3 entry and, if its options are saved, replaces them
    with a single gas price and no schedule. Coming back must keep that price."""

    async def test_a_price_saved_by_the_older_version_becomes_the_schedule(
        self, hass, client
    ):
        entry = entry_with(
            hass,
            minor_version=3,
            options={"usage_days": 30, "enable_gas": True, "gas_price_per_kwh": 0.2},
        )
        assert await setup(hass, entry)

        assert entry.options == {
            "usage_days": 30,
            "enable_gas": True,
            "gas_prices": [{"from": "2000-01-01", "price": 0.2}],
        }
        assert entry.runtime_data.gas_prices == [(date(2000, 1, 1), 0.2)]
        assert entry.minor_version == 3

    async def test_a_setup_price_left_in_the_data(self, hass):
        entry = entry_with(hass, minor_version=3, data={"gas_price_per_kwh": 0.3})
        await setup(hass, entry)
        assert entry.options == {"gas_prices": [{"from": "2000-01-01", "price": 0.3}]}
        assert "gas_price_per_kwh" not in entry.data

    async def test_saved_without_a_price(self, hass):
        entry = entry_with(
            hass, minor_version=3, options={"usage_days": 30, "gas_price_per_kwh": 0}
        )
        await setup(hass, entry)
        assert entry.options == {"usage_days": 30, "gas_prices": []}

    async def test_does_not_reload_the_entry(self, hass):
        entry = entry_with(hass, minor_version=3, options={"gas_price_per_kwh": 0.2})
        with patch(
            "custom_components.contact_energy.ContactEnergyCoordinator",
            wraps=ContactEnergyCoordinator,
        ) as made:
            await setup(hass, entry)
        assert made.call_count == 1


# ---------------------------------------------------------------------------
# The rebuild_history action
# ---------------------------------------------------------------------------


async def rebuild(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(DOMAIN, "rebuild_history", data, blocking=True)


@pytest.fixture
def rebuild_days() -> Generator[list[int]]:
    """Stop the rebuild before it fetches anything; yields the days it fetches."""
    asked: list[int] = []

    async def record_days(self, first_day, days: int, **kwargs) -> bool:
        asked.append(days)
        return False

    with patch.object(
        ContactEnergyCoordinator, "_async_refresh_electricity", record_days
    ):
        yield asked


@pytest.fixture
def stuck_rebuild() -> Generator[asyncio.Event]:
    """A rebuild that runs until unloaded; yields an event set once it starts."""
    started = asyncio.Event()

    async def never_finishes(self, days: int) -> None:
        started.set()
        await asyncio.Event().wait()

    with patch.object(ContactEnergyCoordinator, "_async_rebuild", never_finishes):
        yield started


class TestRebuildAction:
    async def test_only_an_administrator_can_run_it(
        self, hass, hass_read_only_user, rebuild_days
    ):
        await setup(hass, make_entry(hass))
        rebuild_days.clear()

        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "rebuild_history",
                {},
                blocking=True,
                context=Context(user_id=hass_read_only_user.id),
            )
        assert rebuild_days == []

    async def test_registered_with_its_description(self, hass):
        await setup(hass, make_entry(hass))

        assert hass.services.has_service(DOMAIN, "rebuild_history")
        description = (await async_get_all_descriptions(hass))[DOMAIN][
            "rebuild_history"
        ]
        assert description["fields"]["days"]["selector"] == {
            "number": {
                "min": 1,
                "max": MAX_USAGE_DAYS,
                "step": 1,
                "mode": "box",
                "unit_of_measurement": "days",
            }
        }
        assert description["fields"]["days"]["required"] is False

    async def test_refused_when_not_loaded(self, hass, client):
        client.errors["sign_in"] = CannotConnect()
        await setup(hass, make_entry(hass))

        with pytest.raises(ServiceValidationError) as err:
            await rebuild(hass)

        assert err.value.translation_key == "not_loaded"
        assert str(err.value) == (
            "Contact Energy isn't loaded. Check it's set up and signed in under "
            "Settings → Devices & services, then try again"
        )

    async def test_refused_after_unloading(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.config_entries.async_unload(entry.entry_id)

        with pytest.raises(ServiceValidationError) as err:
            await rebuild(hass)
        assert err.value.translation_key == "not_loaded"

    async def test_refused_while_history_loads(self, hass):
        async def never_finishes(self):
            await asyncio.Event().wait()

        with patch.object(ContactEnergyCoordinator, "async_backfill", never_finishes):
            entry = make_entry(hass, options={"usage_days": 30})
            await setup(hass, entry)

            with pytest.raises(ServiceValidationError) as err:
                await rebuild(hass)
            await hass.config_entries.async_unload(entry.entry_id)

        assert err.value.translation_key == "already_running"
        assert str(err.value) == (
            "Contact Energy is already loading or rebuilding usage history. Wait "
            "for it to finish, then try again"
        )

    async def test_refused_while_rebuilding(self, hass, stuck_rebuild):
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

        await rebuild(hass)
        await stuck_rebuild.wait()
        with pytest.raises(ServiceValidationError) as err:
            await rebuild(hass)

        assert err.value.translation_key == "already_running"

    async def test_runs_in_the_background_until_unloaded(self, hass, stuck_rebuild):
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data

        # Returns while the rebuild is still running.
        await asyncio.wait_for(rebuild(hass), timeout=5)
        await stuck_rebuild.wait()
        assert coordinator.history_busy

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert not coordinator.history_busy

    @pytest.mark.parametrize(
        ("data", "options", "expected"),
        [
            ({}, {}, 5),
            ({}, {"usage_days": 30}, 30),
            ({"days": 12}, {}, 12),
            ({"days": "12"}, {}, 12),
            ({"days": 0}, {}, 1),
            ({"days": 1000}, {}, MAX_USAGE_DAYS),
        ],
        ids=["setup days", "option days", "days", "text", "too few", "too many"],
    )
    async def test_days(self, hass, rebuild_days, data, options, expected):
        await setup(hass, make_entry(hass, options=options))
        await hass.async_block_till_done(wait_background_tasks=True)
        rebuild_days.clear()

        await rebuild(hass, **data)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert rebuild_days == [expected]

    async def test_days_must_be_a_number(self, hass, rebuild_days):
        await setup(hass, make_entry(hass))
        await hass.async_block_till_done(wait_background_tasks=True)
        rebuild_days.clear()
        with pytest.raises(vol.Invalid):
            await rebuild(hass, days="a week")
        assert rebuild_days == []

    async def test_fetches_the_days_and_writes_them(self, hass, client):
        entry = make_entry(hass)
        await setup(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        client.days.clear()

        await rebuild(hass, days=3)
        await hass.async_block_till_done(wait_background_tasks=True)

        today = client.days[-1] + timedelta(days=1)
        assert client.days == [today - timedelta(days=d) for d in (3, 2, 1)]
        assert not entry.runtime_data.history_busy


def test_action_errors_and_issues_are_translated():
    """Hassfest checks the format; this checks nothing is missing or stale."""
    folder = Path(__file__).parents[1] / "custom_components" / DOMAIN
    strings = json.loads((folder / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((folder / "translations/en.json").read_text(encoding="utf-8"))
    actions = yaml.safe_load((folder / "services.yaml").read_text(encoding="utf-8"))
    icons = json.loads((folder / "icons.json").read_text(encoding="utf-8"))

    assert english == strings
    assert set(strings["services"]) == set(actions)
    for name, action in actions.items():
        assert set(strings["services"][name]["fields"]) == set(action["fields"])
    assert set(icons["services"]) == set(actions)
    assert strings["entity"]["sensor"]["usage"] == {"name": "Usage"}
    assert strings["entity"]["sensor"]["gas_usage"] == {"name": "Gas usage"}
    assert icons["entity"]["sensor"]["usage"] == {"default": "mdi:meter-electric"}
    assert icons["entity"]["sensor"]["gas_usage"] == {"default": "mdi:meter-gas"}
    assert set(strings["exceptions"]) == {
        "not_loaded",
        "already_running",
        "invalid_auth",
        "cannot_connect",
        "no_account",
    }
    assert set(strings["issues"]) == {"stuck_day"}
    # The date is the only placeholder: no login or account details.
    for text in strings["issues"]["stuck_day"].values():
        assert set(re.findall(r"{(\w+)}", text)) == {"date"}

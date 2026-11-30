"""Tests for setting up, unloading and migrating the integration."""

from collections.abc import Generator
from datetime import date, timedelta
import logging
from unittest.mock import patch

import pytest
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_REAUTH,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.contact_energy import async_migrate_entry
from custom_components.contact_energy.api import CannotConnect, InvalidAuth, NoAccount
from custom_components.contact_energy.const import DOMAIN, RECENT_DAYS
from custom_components.contact_energy.coordinator import ContactEnergyCoordinator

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

    async def test_electricity_sensor(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)

        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_electricity"
        )
        assert entity_id == "sensor.contact_energy_usage"
        reg_entry = registry.async_get(entity_id)
        assert reg_entry.hidden_by is er.RegistryEntryHider.INTEGRATION
        assert reg_entry.config_entry_id == entry.entry_id

        state = hass.states.get(entity_id)
        assert state.state == "0"
        assert state.attributes["friendly_name"] == "Contact Energy Usage"
        assert state.attributes["unit_of_measurement"] == "kWh"
        assert state.attributes["icon"] == "mdi:meter-electric"
        # Its state is always 0, so it must not be offered as an Energy
        # dashboard source.
        assert "device_class" not in state.attributes
        assert "state_class" not in state.attributes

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
        await setup(hass, entry)

        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_gas"
        )
        assert entity_id == "sensor.contact_energy_gas_usage"
        assert (
            registry.async_get(entity_id).hidden_by is er.RegistryEntryHider.INTEGRATION
        )
        state = hass.states.get(entity_id)
        assert state.attributes["friendly_name"] == "Contact Energy Gas Usage"
        assert state.attributes["icon"] == "mdi:meter-gas"

    @pytest.mark.parametrize("error", [CannotConnect(), NoAccount()])
    async def test_outage_at_setup_retries_later(self, hass, client, error):
        client.errors["sign_in"] = error
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert not hass.states.async_entity_ids("sensor")

    async def test_refused_password_at_setup_asks_to_sign_in_again(self, hass, client):
        client.errors["sign_in"] = InvalidAuth()
        entry = make_entry(hass)

        assert not await setup(hass, entry)

        assert entry.state is ConfigEntryState.SETUP_ERROR
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]
        assert flows[0]["context"]["entry_id"] == entry.entry_id

    async def test_sensors_become_unavailable_when_a_refresh_fails(self, hass, client):
        entry = make_entry(hass)
        await setup(hass, entry)

        client.errors["sign_in"] = CannotConnect()
        await entry.runtime_data.async_refresh()

        assert hass.states.get("sensor.contact_energy_usage").state == STATE_UNAVAILABLE

    async def test_unload(self, hass):
        entry = make_entry(hass)
        await setup(hass, entry)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED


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
        assert entry.data == {"email": EMAIL, "password": "pw", "usage_days": 5}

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

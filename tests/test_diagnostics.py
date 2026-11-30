"""Tests for the config entry diagnostics."""

from collections.abc import Generator
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.contact_energy.api import CannotConnect
from custom_components.contact_energy.const import DOMAIN
from custom_components.contact_energy.nz_time import contact_today

from .common import FakeClient, hour_point
from .conftest import HA_FIXTURES

pytestmark = HA_FIXTURES

EMAIL = "Someone.Private@Example.com"
PASSWORD = "correct-horse-battery-staple"
SECRETS = [
    EMAIL,
    EMAIL.lower(),
    PASSWORD,
    "TOKEN-a1b2c3",
    "SESSION-d4e5f6",
    "ACCOUNT-778899",
    "CONTRACT-ELEC-4455",
    "CONTRACT-GAS-6677",
]


@pytest.fixture
def client() -> Generator[FakeClient]:
    client = FakeClient(gas=True)
    client.session = replace(
        client.session,
        token="TOKEN-a1b2c3",
        session="SESSION-d4e5f6",
        account_id="ACCOUNT-778899",
        electricity_contract="CONTRACT-ELEC-4455",
        gas_contract="CONTRACT-GAS-6677",
    )
    with patch(
        "custom_components.contact_energy.ContactEnergyClient",
        lambda email, password: client,
    ):
        yield client


async def set_up(hass: HomeAssistant, *, loads: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id=EMAIL.lower(),
        version=1,
        minor_version=2,
        data={"email": EMAIL, "password": PASSWORD, "usage_days": 5},
        options={"enable_gas": True, "gas_price_per_kwh": 0.25},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id) is loads
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_settings_and_state_without_the_login(hass, hass_client, client):
    yesterday = contact_today() - timedelta(days=1)
    for back in range(10):
        day = yesterday - timedelta(days=back)
        client.hourly[day] = [hour_point(day, 1, "1.0")]
    entry = await set_up(hass)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics == {
        "entry": {
            "title": "**REDACTED**",
            "unique_id": "**REDACTED**",
            "data": {
                "email": "**REDACTED**",
                "password": "**REDACTED**",
                "usage_days": 5,
                "account_hash": "**REDACTED**",
            },
            "options": {
                "enable_gas": True,
                "gas_prices": [{"from": "2000-01-01", "price": 0.25}],
            },
        },
        "state": "loaded",
        "coordinator": {
            "usage_days": 5,
            "enable_gas": True,
            "gas_prices": [{"from": "2000-01-01", "price": 0.25}],
            "last_update_success": True,
            "last_exception": None,
            "history_busy": False,
            "stuck_day": None,
            "last_data_day": yesterday.isoformat(),
            "gas_unavailable": False,
        },
    }
    text = json.dumps(diagnostics)
    for secret in [*SECRETS, entry.data["account_hash"]]:
        assert secret not in text


async def test_settings_only_when_not_loaded(hass, hass_client, client):
    client.errors["sign_in"] = CannotConnect()
    entry = await set_up(hass, loads=False)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["state"] == "setup_retry"
    assert "coordinator" not in diagnostics
    assert diagnostics["entry"]["options"] == {
        "enable_gas": True,
        "gas_prices": [{"from": "2000-01-01", "price": 0.25}],
    }
    text = json.dumps(diagnostics)
    for secret in SECRETS:
        assert secret not in text


async def test_failure_shows_the_exception_type_only(hass, hass_client, client):
    entry = await set_up(hass)
    client.errors["gas"] = CannotConnect()
    await entry.runtime_data.async_refresh()
    client.errors["sign_in"] = CannotConnect("ACCOUNT-778899 CONTRACT-ELEC-4455")
    await entry.runtime_data.async_refresh()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["coordinator"]["last_update_success"] is False
    assert diagnostics["coordinator"]["last_exception"] == "UpdateFailed"
    assert diagnostics["coordinator"]["gas_unavailable"] is True
    text = json.dumps(diagnostics)
    for secret in SECRETS:
        assert secret not in text

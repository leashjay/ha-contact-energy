"""Tests for the rate, bill, current price and history sensors."""

from collections.abc import Generator
import json
from pathlib import Path
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.contact_energy.api import URL_BASE, BillDetails, CannotConnect
from custom_components.contact_energy.const import DOMAIN

from .common import NZ, FakeClient, hour_point
from .conftest import HA_FIXTURES

pytestmark = HA_FIXTURES

TODAY = date(2026, 11, 30)
BILL = BillDetails(
    peak_rate=0.3,
    offpeak_rate=0.15,
    daily_charge=2.5,
    next_bill_date=date(2026, 12, 15),
    next_bill_amount=180.25,
)
VISIBLE = {
    "peak_rate": "sensor.contact_energy_peak_rate",
    "offpeak_rate": "sensor.contact_energy_off_peak_rate",
    "current_price": "sensor.contact_energy_current_price",
    "daily_charge": "sensor.contact_energy_daily_charge",
    "next_bill_date": "sensor.contact_energy_next_bill_date",
    "next_bill_amount": "sensor.contact_energy_next_bill_amount",
    "history_stored": "sensor.contact_energy_history_stored",
}


@pytest.fixture
async def nz_noon(recorder_mock, hass: HomeAssistant, freezer):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(datetime(2026, 11, 30, 12, 30, tzinfo=NZ))
    return freezer


@pytest.fixture
def client() -> FakeClient:
    fake = FakeClient()
    fake.bill = BILL
    yesterday = TODAY - timedelta(days=1)
    # Hours 1 and 2 (New Zealand time) wholly off-peak; 12 peak.
    fake.hourly = {
        yesterday: [
            hour_point(yesterday, 1, "1.0", offpeak="1.0"),
            hour_point(yesterday, 2, "1.0", offpeak="1.0"),
            hour_point(yesterday, 12, "1.0"),
        ]
    }
    return fake


@pytest.fixture(autouse=True)
def use_fake_client(client: FakeClient) -> Generator[None]:
    with patch(
        "custom_components.contact_energy.ContactEnergyClient",
        lambda email, password: client,
    ):
        yield


async def set_up(hass: HomeAssistant, options=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id="user@example.com",
        version=1,
        minor_version=2,
        data={"email": "user@example.com", "password": "pw", "usage_days": 3},
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def state(hass, key):
    return hass.states.get(VISIBLE[key])


@pytest.mark.usefixtures("nz_noon")
class TestSensors:
    async def test_one_device_with_the_visible_sensors(self, hass):
        entry = await set_up(hass)
        registry = er.async_get(hass)

        for key, entity_id in VISIBLE.items():
            reg = registry.async_get(entity_id)
            assert reg is not None, key
            assert reg.unique_id == f"{entry.entry_id}_{key}"
            assert reg.hidden_by is None
        device = dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, entry.entry_id), entry.entry_id
        )
        assert device.name == "Contact Energy"
        assert device.entry_type is dr.DeviceEntryType.SERVICE
        assert {
            e.entity_id for e in er.async_entries_for_device(registry, device.id)
        } == set(VISIBLE.values())
        assert (
            registry.async_get(VISIBLE["history_stored"]).entity_category
            is er.EntityCategory.DIAGNOSTIC
        )
        # The hidden statistics sensors are unchanged: no device.
        usage = registry.async_get("sensor.contact_energy_usage")
        assert usage.unique_id == f"{entry.entry_id}_electricity"
        assert usage.device_id is None

    async def test_values_from_the_bill(self, hass):
        await set_up(hass)

        peak = state(hass, "peak_rate")
        assert (peak.state, peak.attributes["source"]) == ("0.3", "bill")
        assert peak.attributes["unit_of_measurement"] == "NZD/kWh"
        assert peak.attributes["friendly_name"] == "Contact Energy Peak rate"
        offpeak = state(hass, "offpeak_rate")
        assert (offpeak.state, offpeak.attributes["source"]) == ("0.15", "bill")
        assert state(hass, "daily_charge").state == "2.5"
        assert state(hass, "daily_charge").attributes["unit_of_measurement"] == (
            "NZD/d"
        )
        bill_date = state(hass, "next_bill_date")
        assert bill_date.state == "2026-12-15"
        assert bill_date.attributes["device_class"] == "date"
        amount = state(hass, "next_bill_amount")
        assert amount.state == "180.25"
        assert amount.attributes["device_class"] == "monetary"
        assert amount.attributes["unit_of_measurement"] == "NZD"
        history = state(hass, "history_stored")
        # All 3 fetched days: a refresh writes every hour of the days it
        # fetches, including days Contact has no usage for.
        assert history.state == "3"
        assert history.attributes["unit_of_measurement"] == "d"

    async def test_unknown_without_a_bill(self, hass, client):
        client.bill = BillDetails()
        await set_up(hass)
        for key in ("peak_rate", "offpeak_rate", "current_price", "daily_charge"):
            assert state(hass, key).state == STATE_UNKNOWN, key
        assert state(hass, "peak_rate").attributes["source"] is None
        assert state(hass, "next_bill_date").state == STATE_UNKNOWN

    async def test_overrides_win_over_the_bill(self, hass):
        await set_up(hass, {"peak_rate": 0.35, "offpeak_rate": 0.0})
        peak = state(hass, "peak_rate")
        assert (peak.state, peak.attributes["source"]) == ("0.35", "override")
        offpeak = state(hass, "offpeak_rate")
        assert (offpeak.state, offpeak.attributes["source"]) == ("0.0", "override")
        assert state(hass, "current_price").state == "0.35"

    async def test_an_override_without_a_bill(self, hass, client):
        client.bill = BillDetails()
        await set_up(hass, {"offpeak_rate": 0.1})
        assert state(hass, "offpeak_rate").state == "0.1"
        assert state(hass, "peak_rate").state == STATE_UNKNOWN

    async def test_values_update_after_a_refresh(self, hass, client, nz_noon):
        entry = await set_up(hass)
        client.bill = BillDetails(peak_rate=0.4)
        nz_noon.tick(timedelta(days=1))
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert state(hass, "peak_rate").state == "0.4"
        assert state(hass, "daily_charge").state == STATE_UNKNOWN

    async def test_stay_available_while_usage_updates_fail(self, hass, client):
        entry = await set_up(hass, {"offpeak_rate": 0.1})
        client.bill = BillDetails(peak_rate=0.3)
        client.errors["sign_in"] = CannotConnect()
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        assert not entry.runtime_data.last_update_success
        assert state(hass, "peak_rate").state == "0.3"
        assert state(hass, "offpeak_rate").state == "0.1"
        assert state(hass, "current_price").state == "0.3"
        assert state(hass, "next_bill_date").state == "2026-12-15"
        # Nothing known, or not from the bill: unavailable as usual.
        assert state(hass, "history_stored").state == STATE_UNAVAILABLE
        assert hass.states.get("sensor.contact_energy_usage").state == (
            STATE_UNAVAILABLE
        )

    async def test_unavailable_without_a_value_when_updates_fail(self, hass, client):
        client.bill = BillDetails()
        entry = await set_up(hass)
        client.errors["sign_in"] = CannotConnect()
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        for key in ("peak_rate", "current_price", "daily_charge", "next_bill_date"):
            assert state(hass, key).state == STATE_UNAVAILABLE, key

    async def test_icons_come_from_icons_json(self, hass):
        await set_up(hass)
        registry = er.async_get(hass)
        for entity_id in VISIBLE.values():
            assert registry.async_get(entity_id).original_icon is None
        icons = json.loads(
            (
                Path(__file__).parent.parent
                / "custom_components/contact_energy/icons.json"
            ).read_text()
        )
        assert set(icons["entity"]["sensor"]) == set(VISIBLE)

    async def test_attributes_carry_no_ids(self, hass):
        await set_up(hass)
        for entity_id in VISIBLE.values():
            attributes = hass.states.get(entity_id).attributes
            assert set(attributes) <= {
                "source",
                "period",
                "unit_of_measurement",
                "friendly_name",
                "icon",
                "device_class",
            }


class TestCurrentPrice:
    async def test_follows_the_new_zealand_hour(self, hass, nz_noon):
        """Home Assistant is in UTC; the rate changes on New Zealand hours."""
        nz_noon.move_to(datetime(2026, 11, 30, 0, 30, tzinfo=NZ))
        await set_up(hass)

        price = state(hass, "current_price")
        assert (price.state, price.attributes["period"]) == ("0.3", "peak")

        for hour, expected, period in [
            (1, "0.15", "off_peak"),
            (2, "0.15", "off_peak"),
            (3, "0.3", "peak"),
        ]:
            now = datetime(2026, 11, 30, hour, 0, tzinfo=NZ)
            nz_noon.move_to(now)
            async_fire_time_changed(hass, now)
            await hass.async_block_till_done()
            price = state(hass, "current_price")
            assert (price.state, price.attributes["period"]) == (expected, period)

    async def test_off_peak_hour_without_an_off_peak_rate(self, hass, nz_noon, client):
        client.bill = BillDetails(peak_rate=0.3)
        nz_noon.move_to(datetime(2026, 11, 30, 1, 30, tzinfo=NZ))
        await set_up(hass)
        price = state(hass, "current_price")
        assert (price.state, price.attributes["period"]) == (STATE_UNKNOWN, "off_peak")

    async def test_stops_updating_when_unloaded(self, hass, nz_noon):
        entry = await set_up(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        now = datetime(2026, 11, 30, 13, 0, tzinfo=NZ)
        nz_noon.move_to(now)
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done()
        assert state(hass, "current_price").state == "unavailable"


# ---------------------------------------------------------------------------
# Privacy, end to end: a bill naming the customer leaves no trace
# ---------------------------------------------------------------------------

SECRETS = (
    "Pat Example",
    "1 Example Street",
    "Exampletown 9999",
    "ACC-7777777",
    "premise-77",
    "pat@example.com",
)
IDS = ("5550001", "contract-10", "account-7")


async def test_bill_contents_and_ids_go_nowhere(
    recorder_mock, hass, freezer, requests_mock, caplog
):
    caplog.set_level("DEBUG")
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(datetime(2026, 11, 30, 12, 30, tzinfo=NZ))
    requests_mock.post(f"{URL_BASE}/login/v2", json={"token": "tok", "bp": "5550001"})
    requests_mock.post(f"{URL_BASE}/login/v2/refresh", json={"session": "sess"})
    requests_mock.get(
        f"{URL_BASE}/customer/v2",
        json={
            "accounts": [
                {
                    "id": "account-7",
                    "address": "1 Example Street",
                    "contracts": [{"contractId": "contract-10"}],
                }
            ]
        },
    )

    def usage(request, context):
        day = date.fromisoformat(request.qs["from"][0])
        return [hour_point(day, h, "1.0", offpeak="1.0") for h in range(3)]

    requests_mock.post(f"{URL_BASE}/usage/v2/contract-10", json=usage)
    requests_mock.get(
        f"{URL_BASE}/interactive-bill",
        json={
            "CustomerName": "Pat Example",
            "PremiseAddress": "1 Example Street, Exampletown 9999",
            "Address": {"Line1": "1 Example Street", "City": "Exampletown 9999"},
            "AccountNumber": "ACC-7777777",
            "PremiseId": "premise-77",
            "Email": "pat@example.com",
            "TotalAmount": "180.25",
            "NextBillDate": "2026-12-15T00:00:00+13:00",
            "VariableCharges": [
                {"Description": "Pat Example 7AM - 9PM", "Price": "30"},
                {"Description": "9PM - 7AM", "Price": "15", "CurrencyType": "cents"},
            ],
            "FixedCharges": [{"LineItemType": "ZCODLY", "Price": "2.5"}],
        },
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id="user@example.com",
        version=1,
        minor_version=2,
        data={"email": "user@example.com", "password": "pw", "usage_days": 3},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.data.bill.next_bill_amount == 180.25
    assert state(hass, "peak_rate").state == "0.3"

    for value in (repr(coordinator.data), repr(coordinator.client.session)):
        for secret in SECRETS + IDS:
            assert secret not in value
    for entity_id in VISIBLE.values():
        current = hass.states.get(entity_id)
        text = f"{current.state} {dict(current.attributes)}"
        for secret in SECRETS + IDS:
            assert secret not in text
    for record in caplog.records:
        message = record.getMessage()
        for secret in SECRETS:
            assert secret not in message
        if record.name.startswith("custom_components.contact_energy"):
            for secret in IDS:
                assert secret not in message

"""Tests for the setup, reauth, reconfigure and options flows."""

from collections.abc import Generator
from http import HTTPStatus
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    SelectSelector,
    TextSelector,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.contact_energy.api import (
    CannotConnect,
    InvalidAuth,
    NoAccount,
    Session,
)
from custom_components.contact_energy.config_flow import ContactEnergyConfigFlow
from custom_components.contact_energy.const import DOMAIN
from custom_components.contact_energy.coordinator import account_hash

from .conftest import HA_FIXTURES

pytestmark = HA_FIXTURES

USER_INPUT = {
    "email": "User@Example.com",
    "password": "secret",
    "usage_days": 10,
    "enable_gas": True,
    "gas_price_per_kwh": 0.2,
}


@pytest.fixture
def client_cls() -> Generator[MagicMock]:
    """The client class the flow builds; sign_in succeeds unless told otherwise."""
    with patch(
        "custom_components.contact_energy.config_flow.ContactEnergyClient"
    ) as cls:
        yield cls


@pytest.fixture
def setup_entry() -> Generator[AsyncMock]:
    """Don't really set up the entry the flow creates."""
    with patch(
        "custom_components.contact_energy.async_setup_entry", return_value=True
    ) as mock:
        yield mock


def schema_fields(result) -> dict:
    return {
        str(key): (key, value) for key, value in result["data_schema"].schema.items()
    }


def make_entry(hass: HomeAssistant, **kwargs) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contact Energy",
        unique_id="user@example.com",
        version=1,
        minor_version=3,
        data={
            "email": "User@Example.com",
            "password": "old",
            "usage_days": 10,
            "enable_gas": False,
        },
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


async def start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


# ---------------------------------------------------------------------------
# Setting up
# ---------------------------------------------------------------------------


class TestUserStep:
    def test_version(self):
        assert (
            ContactEnergyConfigFlow.VERSION,
            ContactEnergyConfigFlow.MINOR_VERSION,
        ) == (
            1,
            3,
        )

    async def test_shows_the_form(self, hass):
        result = await start(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {}

    async def test_email_and_password_use_selectors_with_autocomplete(self, hass):
        fields = schema_fields(await start(hass))

        email = fields["email"][1]
        password = fields["password"][1]
        assert isinstance(email, TextSelector)
        assert isinstance(password, TextSelector)
        assert (email.config["type"], email.config["autocomplete"]) == (
            "email",
            "username",
        )
        assert (password.config["type"], password.config["autocomplete"]) == (
            "password",
            "current-password",
        )

    async def test_defaults(self, hass):
        fields = schema_fields(await start(hass))
        assert fields["usage_days"][0].default() == 90
        assert fields["enable_gas"][0].default() is False
        assert fields["gas_price_per_kwh"][0].default() == 0.0

    async def test_creates_the_entry(self, hass, client_cls, setup_entry):
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Contact Energy"
        expected_data = {
            k: v for k, v in USER_INPUT.items() if k != "gas_price_per_kwh"
        }
        assert result["data"] == expected_data
        entry = result["result"]
        assert entry.unique_id == "user@example.com"
        assert (entry.version, entry.minor_version) == (1, 3)
        assert entry.options == {"gas_prices": [{"from": "2000-01-01", "price": 0.2}]}
        client_cls.assert_called_once_with("User@Example.com", "secret")
        client_cls.return_value.sign_in.assert_called_once_with()
        setup_entry.assert_awaited_once()

    @pytest.mark.parametrize("price", ["nan", "inf", -0.1])
    async def test_unusable_gas_price_is_refused(self, hass, client_cls, price):
        result = await start(hass)
        with pytest.raises(InvalidData):
            await hass.config_entries.flow.async_configure(
                result["flow_id"], {**USER_INPUT, "gas_price_per_kwh": price}
            )
        client_cls.assert_not_called()

    async def test_form_loads_in_the_frontend(self, hass, hass_client):
        assert await async_setup_component(hass, "config", {})
        client = await hass_client()

        response = await client.post(
            "/api/config/config_entries/flow", json={"handler": DOMAIN}
        )

        assert response.status == HTTPStatus.OK, await response.text()
        fields = {f["name"]: f for f in (await response.json())["data_schema"]}
        assert fields["gas_price_per_kwh"]["valueMin"] == 0

    async def test_no_gas_price_means_no_schedule(self, hass, client_cls, setup_entry):
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, "gas_price_per_kwh": 0}
        )
        assert result["result"].options == {"gas_prices": []}
        assert "gas_price_per_kwh" not in result["result"].data

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (InvalidAuth, "invalid_auth"),
            (NoAccount, "no_account"),
            (CannotConnect, "cannot_connect"),
            (RuntimeError("boom"), "unknown"),
        ],
    )
    async def test_sign_in_failure_shows_the_error_and_can_recover(
        self, hass, client_cls, setup_entry, error, expected
    ):
        client_cls.return_value.sign_in.side_effect = error
        result = await start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": expected}

        client_cls.return_value.sign_in.side_effect = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY

    async def test_unexpected_error_is_logged_without_the_password(
        self, hass, client_cls, caplog
    ):
        client_cls.return_value.sign_in.side_effect = RuntimeError("boom")
        result = await start(hass)
        await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
        assert "Unexpected error while signing in" in caplog.text
        assert "secret" not in caplog.text

    async def test_single_entry_only(self, hass, client_cls):
        make_entry(hass)
        result = await start(hass)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "single_instance_allowed"
        client_cls.assert_not_called()

    async def test_already_configured_aborts_before_signing_in(self, hass, client_cls):
        """single_config_entry stops this in the UI; the unique ID check is
        what stops it before credentials are sent to Contact."""
        make_entry(hass)
        with patch(
            "homeassistant.config_entries.ConfigEntries.async_has_entries",
            return_value=False,
        ):
            result = await start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT, email="USER@example.com")
        )

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Signing in again
# ---------------------------------------------------------------------------


class TestReauth:
    async def test_asks_for_the_password_only(self, hass):
        entry = make_entry(hass)
        result = await entry.start_reauth_flow(hass)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"
        fields = schema_fields(result)
        assert list(fields) == ["password"]
        assert fields["password"][1].config["type"] == "password"

    async def test_new_password_is_checked_saved_and_the_entry_reloaded(
        self, hass, client_cls, setup_entry
    ):
        entry = make_entry(hass)
        result = await entry.start_reauth_flow(hass)

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "new"}
        )
        await hass.async_block_till_done()

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
        client_cls.assert_called_once_with("User@Example.com", "new")
        assert entry.data == {
            "email": "User@Example.com",
            "password": "new",
            "usage_days": 10,
            "enable_gas": False,
        }
        setup_entry.assert_awaited_once()

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (InvalidAuth, "invalid_auth"),
            (NoAccount, "no_account"),
            (CannotConnect, "cannot_connect"),
            (ValueError, "unknown"),
        ],
    )
    async def test_failure_keeps_the_old_password(
        self, hass, client_cls, setup_entry, error, expected
    ):
        client_cls.return_value.sign_in.side_effect = error
        entry = make_entry(hass)
        result = await entry.start_reauth_flow(hass)

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "wrong"}
        )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": expected}
        assert entry.data["password"] == "old"
        setup_entry.assert_not_awaited()

    async def test_after_a_refused_password_at_startup(self, hass, client_cls):
        """End to end: setup fails with a refused password, the user enters a
        new one, and the entry loads."""
        entry = make_entry(hass)
        with patch(
            "custom_components.contact_energy.ContactEnergyClient"
        ) as setup_client:
            setup_client.return_value.ensure_signed_in.side_effect = InvalidAuth
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.SETUP_ERROR
            (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)

            setup_client.return_value.ensure_signed_in.side_effect = None
            setup_client.return_value.fetch_hourly_usage.return_value = []
            setup_client.return_value.session.gas_contract = None
            with patch(
                "custom_components.contact_energy.coordinator.ContactEnergyCoordinator.async_backfill",
                AsyncMock(),
            ):
                result = await hass.config_entries.flow.async_configure(
                    flow["flow_id"], {"password": "new"}
                )
                await hass.async_block_till_done()

        assert result["reason"] == "reauth_successful"
        assert entry.state is ConfigEntryState.LOADED
        assert setup_client.call_args.args == ("User@Example.com", "new")


# ---------------------------------------------------------------------------
# Changing the login
# ---------------------------------------------------------------------------

NEW_LOGIN = {"email": "New@Example.com", "password": "new-secret-pw"}


def session(account_id: str) -> Session:
    return Session(
        token="tok",
        issued_at=0.0,
        session="sess",
        account_id=account_id,
        electricity_contract="10",
        gas_contract=None,
    )


def save_account(hass: HomeAssistant, entry: MockConfigEntry, account_id: str):
    """Store the account hash, as a successful update does."""
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "account_hash": account_hash(entry.entry_id, account_id)},
    )


@pytest.fixture
def no_unload() -> Generator[None]:
    with patch(
        "custom_components.contact_energy.async_unload_entry", return_value=True
    ):
        yield


async def load(hass, entry, account_id: str) -> None:
    """Load the entry (setup is mocked) signed in to account_id."""
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    entry.runtime_data = MagicMock()
    entry.runtime_data.client.session = session(account_id)


async def reconfigure(hass, entry, user_input=NEW_LOGIN):
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    return result


class TestReconfigure:
    async def test_asks_for_email_and_password(self, hass):
        entry = make_entry(hass)
        save_account(hass, entry, "A")
        result = await entry.start_reconfigure_flow(hass)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure"
        assert result["errors"] == {}
        fields = schema_fields(result)
        assert list(fields) == ["email", "password"]
        assert fields["email"][0].description == {"suggested_value": "User@Example.com"}
        assert fields["password"][1].config["type"] == "password"

    async def test_new_login_is_checked_saved_and_the_entry_reloaded(
        self, hass, client_cls, setup_entry
    ):
        client_cls.return_value.sign_in.return_value = session("A")
        entry = make_entry(hass)
        save_account(hass, entry, "A")

        result = await reconfigure(hass, entry)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        client_cls.assert_called_once_with("New@Example.com", "new-secret-pw")
        assert entry.unique_id == "new@example.com"
        assert entry.data == {
            "email": "New@Example.com",
            "password": "new-secret-pw",
            "usage_days": 10,
            "enable_gas": False,
            "account_hash": account_hash(entry.entry_id, "A"),
        }
        setup_entry.assert_awaited_once()

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (InvalidAuth, "invalid_auth"),
            (NoAccount, "no_account"),
            (CannotConnect, "cannot_connect"),
            (ValueError, "unknown"),
        ],
    )
    async def test_failure_keeps_the_old_login(
        self, hass, client_cls, setup_entry, error, expected
    ):
        client_cls.return_value.sign_in.side_effect = error
        entry = make_entry(hass)
        save_account(hass, entry, "A")

        result = await reconfigure(hass, entry)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure"
        assert result["errors"] == {"base": expected}
        assert (entry.data["email"], entry.data["password"]) == (
            "User@Example.com",
            "old",
        )
        assert entry.unique_id == "user@example.com"
        setup_entry.assert_not_awaited()

    @pytest.mark.parametrize(
        ("account", "reason"),
        [("A", "reconfigure_successful"), ("B", "wrong_account")],
    )
    async def test_after_a_refused_password_only_the_saved_account_is_accepted(
        self, hass, client_cls, account, reason
    ):
        entry = make_entry(hass)
        save_account(hass, entry, "A")
        with patch(
            "custom_components.contact_energy.ContactEnergyClient"
        ) as setup_client:
            setup_client.return_value.ensure_signed_in.side_effect = InvalidAuth
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_ERROR
        client_cls.return_value.sign_in.return_value = session(account)

        with patch(
            "custom_components.contact_energy.async_setup_entry", return_value=True
        ):
            result = await reconfigure(hass, entry)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == reason
        assert (entry.data["password"] == "new-secret-pw") is (account == "A")

    @pytest.mark.parametrize(
        ("account", "reason"),
        [("A", "reconfigure_successful"), ("B", "wrong_account")],
    )
    async def test_without_a_saved_account_the_loaded_sign_in_is_compared(
        self, hass, client_cls, setup_entry, no_unload, account, reason
    ):
        entry = make_entry(hass)
        await load(hass, entry, "A")
        client_cls.return_value.sign_in.return_value = session(account)

        result = await reconfigure(hass, entry)

        assert result["reason"] == reason
        assert entry.data.get("account_hash") == (
            account_hash(entry.entry_id, "A") if account == "A" else None
        )

    async def test_the_saved_account_wins_over_the_loaded_sign_in(
        self, hass, client_cls, setup_entry, no_unload
    ):
        entry = make_entry(hass)
        save_account(hass, entry, "A")
        await load(hass, entry, "B")
        client_cls.return_value.sign_in.return_value = session("B")

        result = await reconfigure(hass, entry)

        assert result["reason"] == "wrong_account"

    async def test_unknown_account_is_refused_before_signing_in(self, hass, client_cls):
        entry = make_entry(hass)
        result = await entry.start_reconfigure_flow(hass)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "account_unknown"
        client_cls.assert_not_called()

    async def test_an_email_another_entry_uses_is_refused_before_signing_in(
        self, hass, client_cls
    ):
        entry = make_entry(hass)
        save_account(hass, entry, "A")
        MockConfigEntry(domain=DOMAIN, unique_id="new@example.com").add_to_hass(hass)

        result = await reconfigure(hass, entry)

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        client_cls.assert_not_called()
        assert entry.unique_id == "user@example.com"

    async def test_keeping_the_same_email_is_not_a_clash(
        self, hass, client_cls, setup_entry
    ):
        client_cls.return_value.sign_in.return_value = session("A")
        entry = make_entry(hass)
        save_account(hass, entry, "A")

        result = await reconfigure(
            hass, entry, {"email": "USER@example.com", "password": "new-secret-pw"}
        )

        assert result["reason"] == "reconfigure_successful"

    @pytest.mark.parametrize("error", [None, RuntimeError("boom"), InvalidAuth])
    async def test_the_password_is_not_logged(
        self, hass, client_cls, setup_entry, caplog, error
    ):
        caplog.set_level(logging.DEBUG)
        client_cls.return_value.sign_in.side_effect = error
        client_cls.return_value.sign_in.return_value = session("A")
        entry = make_entry(hass)
        save_account(hass, entry, "A")

        await reconfigure(hass, entry)

        assert "new-secret-pw" not in caplog.text


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


async def open_options(hass, entry, step=None):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    if step is not None:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
    return result


SCHEDULE = [
    {"from": "2000-01-01", "price": 0.1},
    {"from": "2026-07-01", "price": 0.2},
]


class TestOptionsMenu:
    async def test_menu_shows_the_schedule(self, hass):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        result = await open_options(hass, entry)

        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "init"
        assert list(result["menu_options"]) == [
            "settings",
            "add_gas_price",
            "remove_gas_price",
        ]
        assert result["description_placeholders"]["schedule"] == (
            "- From the start: $0.1 per kWh\n- From 2026-07-01: $0.2 per kWh"
        )

    async def test_nothing_to_remove_without_prices(self, hass):
        result = await open_options(hass, make_entry(hass))
        assert list(result["menu_options"]) == ["settings", "add_gas_price"]
        assert "No gas prices set" in result["description_placeholders"]["schedule"]


class TestRateOverrides:
    async def test_fields_suggest_the_current_overrides(self, hass):
        entry = make_entry(hass, options={"peak_rate": 0.31})
        fields = schema_fields(await open_options(hass, entry, "settings"))

        assert isinstance(fields["peak_rate"][1], NumberSelector)
        assert fields["peak_rate"][0].description == {"suggested_value": 0.31}
        assert fields["offpeak_rate"][0].description == {"suggested_value": None}

    async def test_saving_overrides(self, hass):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        result = await open_options(hass, entry, "settings")
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"usage_days": 10, "peak_rate": 0.31, "offpeak_rate": 0},
        )
        assert entry.options == {
            "usage_days": 10,
            "enable_gas": False,
            "peak_rate": 0.31,
            "offpeak_rate": 0,
            "gas_prices": SCHEDULE,
        }

    async def test_an_emptied_override_goes_back_to_the_bill(self, hass):
        entry = make_entry(
            hass,
            options={
                "peak_rate": 0.31,
                "offpeak_rate": 0.1,
                "usage_days": 10,
                "gas_prices": SCHEDULE,
            },
        )
        result = await open_options(hass, entry, "settings")
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"usage_days": 10, "offpeak_rate": 0.12}
        )
        assert entry.options == {
            "usage_days": 10,
            "enable_gas": False,
            "offpeak_rate": 0.12,
            "gas_prices": SCHEDULE,
        }

    @pytest.mark.parametrize("rate", [-0.1, 2.5, 30])
    async def test_rates_outside_0_to_2_dollars_are_refused(self, hass, rate):
        """30 would be cents typed into a dollars field."""
        result = await open_options(hass, make_entry(hass), "settings")
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {"peak_rate": rate}
            )

    async def test_rate_fields_are_dollars_per_kwh(self, hass):
        fields = schema_fields(await open_options(hass, make_entry(hass), "settings"))
        for key in ("peak_rate", "offpeak_rate"):
            config = fields[key][1].config
            assert (config["min"], config["max"]) == (0, 2)
            assert config["unit_of_measurement"] == "$/kWh"


class TestSettings:
    async def test_defaults_fall_back_to_what_was_entered_at_setup(self, hass):
        result = await open_options(hass, make_entry(hass), "settings")

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "settings"
        fields = schema_fields(result)
        assert set(fields) == {"usage_days", "enable_gas", "peak_rate", "offpeak_rate"}
        assert fields["usage_days"][0].default() == 10
        assert fields["enable_gas"][0].default() is False

    async def test_defaults_prefer_current_options(self, hass):
        entry = make_entry(hass, options={"usage_days": 90, "enable_gas": True})
        fields = schema_fields(await open_options(hass, entry, "settings"))
        assert fields["usage_days"][0].default() == 90
        assert fields["enable_gas"][0].default() is True

    @pytest.mark.parametrize("bad", [{"usage_days": 0}, {"usage_days": 366}])
    async def test_out_of_range_values_are_refused(self, hass, bad):
        result = await open_options(hass, make_entry(hass), "settings")
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(result["flow_id"], bad)

    async def test_saving_keeps_the_gas_prices_and_reloads(self, hass, setup_entry):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        setup_entry.reset_mock()

        result = await open_options(hass, entry, "settings")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"usage_days": 365, "enable_gas": True}
        )
        await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "usage_days": 365,
            "enable_gas": True,
            "gas_prices": SCHEDULE,
        }
        setup_entry.assert_awaited_once()


async def add_price(hass, entry, user_input):
    result = await open_options(hass, entry, "add_gas_price")
    return await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )


class TestAddGasPrice:
    async def test_date_defaults_to_this_month_in_new_zealand(self, hass, freezer):
        # 11:30 UTC on 30 November is already 1 December in New Zealand.
        entry = make_entry(hass)
        freezer.move_to("2026-11-30 11:30:00+00:00")
        result = await open_options(hass, entry, "add_gas_price")
        assert schema_fields(result)["from"][0].default() == "2026-12-01"

        freezer.move_to("2026-11-30 10:30:00+00:00")
        result = await open_options(hass, entry, "add_gas_price")

        fields = schema_fields(result)
        assert isinstance(fields["from"][1], DateSelector)
        assert fields["from"][0].default() == "2026-11-01"
        assert "price" in fields

    async def test_adds_a_change_in_date_order(self, hass):
        entry = make_entry(hass, options={"usage_days": 30, "gas_prices": SCHEDULE})
        result = await add_price(hass, entry, {"price": 0.15, "from": "2026-03-01"})

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "usage_days": 30,
            "gas_prices": [
                {"from": "2000-01-01", "price": 0.1},
                {"from": "2026-03-01", "price": 0.15},
                {"from": "2026-07-01", "price": 0.2},
            ],
        }

    async def test_same_date_replaces_the_price(self, hass):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        await add_price(hass, entry, {"price": "0.25", "from": "2026-07-01"})
        assert entry.options["gas_prices"] == [
            {"from": "2000-01-01", "price": 0.1},
            {"from": "2026-07-01", "price": 0.25},
        ]

    async def test_first_price_on_an_entry_without_prices(self, hass):
        entry = make_entry(hass)
        await add_price(hass, entry, {"price": 0.3, "from": "2026-11-01"})
        assert entry.options == {"gas_prices": [{"from": "2026-11-01", "price": 0.3}]}

    @pytest.mark.parametrize(
        "bad",
        [
            {"price": 0, "from": "2026-07-01"},
            {"price": -0.1, "from": "2026-07-01"},
            {"price": "x", "from": "2026-07-01"},
            {"price": "nan", "from": "2026-07-01"},
            {"price": float("inf"), "from": "2026-07-01"},
            {"price": 0.1, "from": "2026-13-01"},
            {"price": 0.1, "from": "yesterday"},
        ],
    )
    async def test_bad_input_is_refused(self, hass, bad):
        result = await open_options(hass, make_entry(hass), "add_gas_price")
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(result["flow_id"], bad)

    async def test_form_loads_in_the_frontend(self, hass, hass_client):
        entry = make_entry(hass)
        assert await async_setup_component(hass, "config", {})
        client = await hass_client()

        response = await client.post(
            "/api/config/config_entries/options/flow", json={"handler": entry.entry_id}
        )
        assert response.status == HTTPStatus.OK, await response.text()
        flow_id = (await response.json())["flow_id"]
        response = await client.post(
            f"/api/config/config_entries/options/flow/{flow_id}",
            json={"next_step_id": "add_gas_price"},
        )

        assert response.status == HTTPStatus.OK, await response.text()
        fields = {f["name"]: f for f in (await response.json())["data_schema"]}
        assert fields["price"]["valueMin"] == 0


class TestRemoveGasPrice:
    async def test_offers_each_change(self, hass):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        result = await open_options(hass, entry, "remove_gas_price")

        selector = schema_fields(result)["from"][1]
        assert isinstance(selector, SelectSelector)
        assert selector.config["options"] == [
            {"value": "2000-01-01", "label": "From the start: $0.1 per kWh"},
            {"value": "2026-07-01", "label": "From 2026-07-01: $0.2 per kWh"},
        ]

    async def test_removes_the_chosen_change(self, hass):
        entry = make_entry(hass, options={"enable_gas": True, "gas_prices": SCHEDULE})
        result = await open_options(hass, entry, "remove_gas_price")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"from": "2026-07-01"}
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "enable_gas": True,
            "gas_prices": [{"from": "2000-01-01", "price": 0.1}],
        }

    async def test_unknown_choice_is_refused(self, hass):
        entry = make_entry(hass, options={"gas_prices": SCHEDULE})
        result = await open_options(hass, entry, "remove_gas_price")
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {"from": "2026-01-01"}
            )

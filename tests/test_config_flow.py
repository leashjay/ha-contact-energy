"""Tests for the setup, reauth, reconfigure and options flows."""

from collections.abc import Generator
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.selector import NumberSelector, TextSelector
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
        minor_version=2,
        data={
            "email": "User@Example.com",
            "password": "old",
            "usage_days": 10,
            "enable_gas": False,
            "gas_price_per_kwh": 0.0,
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
            2,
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
        assert result["data"] == USER_INPUT
        entry = result["result"]
        assert entry.unique_id == "user@example.com"
        assert (entry.version, entry.minor_version) == (1, 2)
        client_cls.assert_called_once_with("User@Example.com", "secret")
        client_cls.return_value.sign_in.assert_called_once_with()
        setup_entry.assert_awaited_once()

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
            "gas_price_per_kwh": 0.0,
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
            "gas_price_per_kwh": 0.0,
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


async def open_options(hass, entry):
    return await hass.config_entries.options.async_init(entry.entry_id)


class TestRateOverrides:
    async def test_fields_suggest_the_current_overrides(self, hass):
        entry = make_entry(hass, options={"peak_rate": 0.31})
        fields = schema_fields(await open_options(hass, entry))

        assert isinstance(fields["peak_rate"][1], NumberSelector)
        assert fields["peak_rate"][0].description == {"suggested_value": 0.31}
        assert fields["offpeak_rate"][0].description == {"suggested_value": None}

    async def test_saving_overrides(self, hass):
        entry = make_entry(hass)
        result = await open_options(hass, entry)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"usage_days": 10, "peak_rate": 0.31, "offpeak_rate": 0},
        )
        assert entry.options == {
            "usage_days": 10,
            "enable_gas": False,
            "gas_price_per_kwh": 0.0,
            "peak_rate": 0.31,
            "offpeak_rate": 0,
        }

    async def test_an_emptied_override_goes_back_to_the_bill(self, hass):
        entry = make_entry(
            hass, options={"peak_rate": 0.31, "offpeak_rate": 0.1, "usage_days": 10}
        )
        result = await open_options(hass, entry)
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"usage_days": 10, "offpeak_rate": 0.12}
        )
        assert entry.options == {
            "usage_days": 10,
            "enable_gas": False,
            "gas_price_per_kwh": 0.0,
            "offpeak_rate": 0.12,
        }

    @pytest.mark.parametrize("rate", [-0.1, 2.5, 30])
    async def test_rates_outside_0_to_2_dollars_are_refused(self, hass, rate):
        """30 would be cents typed into a dollars field."""
        result = await open_options(hass, make_entry(hass))
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {"peak_rate": rate}
            )

    async def test_rate_fields_are_dollars_per_kwh(self, hass):
        fields = schema_fields(await open_options(hass, make_entry(hass)))
        for key in ("peak_rate", "offpeak_rate"):
            config = fields[key][1].config
            assert (config["min"], config["max"]) == (0, 2)
            assert config["unit_of_measurement"] == "$/kWh"


class TestOptions:
    async def test_defaults_fall_back_to_what_was_entered_at_setup(self, hass):
        entry = make_entry(hass)
        result = await hass.config_entries.options.async_init(entry.entry_id)

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        fields = schema_fields(result)
        assert fields["usage_days"][0].default() == 10
        assert fields["enable_gas"][0].default() is False
        assert fields["gas_price_per_kwh"][0].default() == 0.0

    async def test_defaults_prefer_current_options(self, hass):
        entry = make_entry(
            hass,
            options={"usage_days": 90, "enable_gas": True, "gas_price_per_kwh": 0.12},
        )
        fields = schema_fields(
            await hass.config_entries.options.async_init(entry.entry_id)
        )
        assert fields["usage_days"][0].default() == 90
        assert fields["enable_gas"][0].default() is True
        assert fields["gas_price_per_kwh"][0].default() == 0.12

    @pytest.mark.parametrize(
        "bad", [{"usage_days": 0}, {"usage_days": 366}, {"gas_price_per_kwh": -1}]
    )
    async def test_out_of_range_values_are_refused(self, hass, bad):
        entry = make_entry(hass)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(result["flow_id"], bad)

    async def test_saving_changed_options_reloads_the_entry(self, hass, setup_entry):
        entry = make_entry(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        setup_entry.reset_mock()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"usage_days": 365, "enable_gas": True}
        )
        await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            "usage_days": 365,
            "enable_gas": True,
            "gas_price_per_kwh": 0.0,
        }
        setup_entry.assert_awaited_once()

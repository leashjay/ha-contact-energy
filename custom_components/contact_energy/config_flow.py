"""Config flow for Contact Energy."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import CannotConnect, ContactEnergyClient, InvalidAuth, NoAccount, Session
from .const import (
    CONF_ACCOUNT_HASH,
    CONF_ENABLE_GAS,
    CONF_GAS_PRICE_PER_KWH,
    CONF_OFFPEAK_RATE,
    CONF_PEAK_RATE,
    CONF_USAGE_DAYS,
    DEFAULT_USAGE_DAYS,
    DOMAIN,
    MAX_USAGE_DAYS,
    TITLE,
)
from .coordinator import account_hash

_LOGGER = logging.getLogger(__name__)

_USAGE_DAYS_VALIDATOR = vol.All(int, vol.Range(min=1, max=MAX_USAGE_DAYS))

# 0 means "don't track gas cost" — Contact Energy's API reports no gas cost
# data, so this is the only way to get a gas cost statistic at all.
_GAS_PRICE_VALIDATOR = vol.All(vol.Coerce(float), vol.Range(min=0))

# Dollars, not cents, per kWh: NZ rates are well under $2.
_RATE_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=2,
        step="any",
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="$/kWh",
    )
)

_EMAIL_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
)
_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)

_SETUP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): _EMAIL_SELECTOR,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
        vol.Optional(
            CONF_USAGE_DAYS, default=DEFAULT_USAGE_DAYS
        ): _USAGE_DAYS_VALIDATOR,
        vol.Optional(CONF_ENABLE_GAS, default=False): bool,
        vol.Optional(CONF_GAS_PRICE_PER_KWH, default=0.0): _GAS_PRICE_VALIDATOR,
    }
)

_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR})

_RECONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): _EMAIL_SELECTOR,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)


async def _async_sign_in(
    flow: ConfigFlow, email: str, password: str
) -> tuple[dict[str, str], Session | None]:
    """Sign in with the credentials; return the form errors and the sign-in."""
    client = ContactEnergyClient(email, password)
    try:
        session = await flow.hass.async_add_executor_job(client.sign_in)
    except InvalidAuth:
        return {"base": "invalid_auth"}, None
    except NoAccount:
        return {"base": "no_account"}, None
    except CannotConnect:
        return {"base": "cannot_connect"}, None
    except Exception:
        _LOGGER.exception("Unexpected error while signing in to Contact Energy")
        return {"base": "unknown"}, None
    return {}, session


def _loaded_account_id(entry: ConfigEntry) -> str | None:
    """Return the account ID the loaded entry is signed in to, if known."""
    if entry.state is not ConfigEntryState.LOADED:
        return None
    session = entry.runtime_data.client.session
    return None if session is None else session.account_id


class ContactEnergyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Contact Energy."""

    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the login and the history options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # Checked before sending anything to Contact.
            await self.async_set_unique_id(user_input[CONF_EMAIL].lower())
            self._abort_if_unique_id_configured()
            errors, _ = await _async_sign_in(
                self, user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
            )
            if not errors:
                return self.async_create_entry(title=TITLE, data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=_SETUP_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start signing in again after Contact refused the stored password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password and check it before saving it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self._get_reauth_entry()
            errors, _ = await _async_sign_in(
                self, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD]
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )

        return self.async_show_form(
            step_id="reauth_confirm", data_schema=_REAUTH_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the email address and password, for the same Contact account.

        The new login's account is compared with the hash saved after the
        last successful update, or else with the loaded entry's sign-in.
        """
        entry = self._get_reconfigure_entry()
        stored_hash = entry.data.get(CONF_ACCOUNT_HASH)
        loaded_account = _loaded_account_id(entry)
        if stored_hash is None and loaded_account is None:
            return self.async_abort(reason="account_unknown")
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL]
            unique_id = email.lower()
            if any(
                other.unique_id == unique_id
                for other in self._async_current_entries(include_ignore=False)
                if other.entry_id != entry.entry_id
            ):
                return self.async_abort(reason="already_configured")
            errors, session = await _async_sign_in(
                self, email, user_input[CONF_PASSWORD]
            )
            if session is not None:
                new_hash = account_hash(entry.entry_id, session.account_id)
                if (
                    new_hash != stored_hash
                    if stored_hash is not None
                    else session.account_id != loaded_account
                ):
                    return self.async_abort(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=unique_id,
                    data_updates={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_ACCOUNT_HASH: new_hash,
                    },
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _RECONFIGURE_SCHEMA, {CONF_EMAIL: entry.data[CONF_EMAIL]}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> ContactEnergyOptionsFlow:
        """Get the options flow for this handler."""
        return ContactEnergyOptionsFlow()


class ContactEnergyOptionsFlow(OptionsFlowWithReload):
    """Change the history and gas options; the entry reloads when they change."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage usage-history and gas-tracking options."""
        if user_input is not None:
            # A rate left empty isn't submitted, so saving drops it and the
            # bill's rate is used again.
            return self.async_create_entry(data=user_input)

        entry = self.config_entry
        current_usage_days = entry.options.get(
            CONF_USAGE_DAYS, entry.data.get(CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS)
        )
        current_enable_gas = entry.options.get(
            CONF_ENABLE_GAS, entry.data.get(CONF_ENABLE_GAS, False)
        )
        current_gas_price = entry.options.get(
            CONF_GAS_PRICE_PER_KWH, entry.data.get(CONF_GAS_PRICE_PER_KWH, 0.0)
        )
        options_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_USAGE_DAYS, default=current_usage_days
                ): _USAGE_DAYS_VALIDATOR,
                vol.Optional(CONF_ENABLE_GAS, default=current_enable_gas): bool,
                vol.Optional(
                    CONF_GAS_PRICE_PER_KWH, default=current_gas_price
                ): _GAS_PRICE_VALIDATOR,
                **{
                    vol.Optional(
                        key, description={"suggested_value": entry.options.get(key)}
                    ): _RATE_SELECTOR
                    for key in (CONF_PEAK_RATE, CONF_OFFPEAK_RATE)
                },
            }
        )
        return self.async_show_form(step_id="init", data_schema=options_schema)

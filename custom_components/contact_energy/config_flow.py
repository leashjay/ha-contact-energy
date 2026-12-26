"""Config flow for Contact Energy."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
import logging
import sys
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
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import CannotConnect, ContactEnergyClient, InvalidAuth, NoAccount, Session
from .const import (
    CONF_ACCOUNT_HASH,
    CONF_ENABLE_GAS,
    CONF_GAS_PRICE_PER_KWH,
    CONF_GAS_PRICES,
    CONF_OFFPEAK_RATE,
    CONF_PEAK_RATE,
    CONF_USAGE_DAYS,
    DEFAULT_USAGE_DAYS,
    DOMAIN,
    GAS_PRICE_FROM_START,
    MAX_USAGE_DAYS,
    TITLE,
)
from .coordinator import GasPrices, account_hash, gas_prices_of
from .nz_time import contact_today

_LOGGER = logging.getLogger(__name__)

_USAGE_DAYS_VALIDATOR = vol.All(int, vol.Range(min=1, max=MAX_USAGE_DAYS))


# 0 means "don't track gas cost" — Contact Energy's API reports no gas cost
# data, so this is the only way to get a gas cost statistic at all.
# Range refuses NaN, and its max refuses infinity. The frontend can only load a
# form whose validators it can describe, so a plain function won't do here.
_GAS_PRICE_VALIDATOR = vol.All(
    vol.Coerce(float), vol.Range(min=0, max=sys.float_info.max)
)
# A price change is a price: "no cost" is removing the change instead.
_GAS_PRICE_CHANGE_VALIDATOR = vol.All(
    vol.Coerce(float),
    vol.Range(min=0, min_included=False, max=sys.float_info.max),
)

CONF_PRICE = "price"
CONF_FROM = "from"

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
    MINOR_VERSION = 3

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
                data = dict(user_input)
                price = data.pop(CONF_GAS_PRICE_PER_KWH, 0.0)
                prices = (
                    [{CONF_FROM: GAS_PRICE_FROM_START, CONF_PRICE: price}]
                    if price > 0
                    else []
                )
                return self.async_create_entry(
                    title=TITLE, data=data, options={CONF_GAS_PRICES: prices}
                )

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


def _schedule_text(schedule: GasPrices) -> str:
    """Describe the gas price schedule for the options menu."""
    if not schedule:
        return "No gas prices set, so gas cost isn't tracked."
    lines = []
    for start, price in schedule:
        when = (
            "From the start"
            if start.isoformat() == GAS_PRICE_FROM_START
            else f"From {start.isoformat()}"
        )
        lines.append(f"- {when}: ${price:g} per kWh")
    return "\n".join(lines)


def _stored(schedule: GasPrices) -> list[dict[str, Any]]:
    """Return the schedule as stored in the options."""
    return [
        {CONF_FROM: start.isoformat(), CONF_PRICE: price} for start, price in schedule
    ]


class ContactEnergyOptionsFlow(OptionsFlowWithReload):
    """Change the history, gas and gas price options.

    Each step saves straight away; the entry reloads when the options change.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the menu, with the gas price schedule."""
        menu = ["settings", "add_gas_price"]
        if self._schedule():
            menu.append("remove_gas_price")
        return self.async_show_menu(
            step_id="init",
            menu_options=menu,
            description_placeholders={"schedule": _schedule_text(self._schedule())},
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage usage-history and gas-tracking options."""
        if user_input is not None:
            # A rate left empty isn't submitted, so saving drops it and the
            # bill's rate is used again.
            kept = {
                key: value
                for key, value in self.config_entry.options.items()
                if key not in (CONF_PEAK_RATE, CONF_OFFPEAK_RATE)
            }
            return self.async_create_entry(data={**kept, **user_input})

        entry = self.config_entry
        current_usage_days = entry.options.get(
            CONF_USAGE_DAYS, entry.data.get(CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS)
        )
        current_enable_gas = entry.options.get(
            CONF_ENABLE_GAS, entry.data.get(CONF_ENABLE_GAS, False)
        )
        options_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_USAGE_DAYS, default=current_usage_days
                ): _USAGE_DAYS_VALIDATOR,
                vol.Optional(CONF_ENABLE_GAS, default=current_enable_gas): bool,
                **{
                    vol.Optional(
                        key, description={"suggested_value": entry.options.get(key)}
                    ): _RATE_SELECTOR
                    for key in (CONF_PEAK_RATE, CONF_OFFPEAK_RATE)
                },
            }
        )
        return self.async_show_form(step_id="settings", data_schema=options_schema)

    async def async_step_add_gas_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a gas price that applies from a date, replacing one from the same date."""
        if user_input is not None:
            start = date.fromisoformat(user_input[CONF_FROM])
            schedule = [(s, p) for s, p in self._schedule() if s != start]
            schedule.append((start, user_input[CONF_PRICE]))
            schedule.sort()
            return self._save({CONF_GAS_PRICES: _stored(schedule)})

        schema = vol.Schema(
            {
                vol.Required(CONF_PRICE): _GAS_PRICE_CHANGE_VALIDATOR,
                vol.Required(
                    CONF_FROM, default=contact_today().replace(day=1).isoformat()
                ): DateSelector(),
            }
        )
        return self.async_show_form(
            step_id="add_gas_price",
            data_schema=schema,
            description_placeholders={"schedule": _schedule_text(self._schedule())},
        )

    async def async_step_remove_gas_price(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove one gas price change."""
        schedule = self._schedule()
        if user_input is not None:
            start = date.fromisoformat(user_input[CONF_FROM])
            return self._save(
                {CONF_GAS_PRICES: _stored([e for e in schedule if e[0] != start])}
            )

        choices = [
            SelectOptionDict(
                value=start.isoformat(),
                label=_schedule_text([(start, price)]).removeprefix("- "),
            )
            for start, price in schedule
        ]
        schema = vol.Schema(
            {
                vol.Required(CONF_FROM): SelectSelector(
                    SelectSelectorConfig(options=choices)
                )
            }
        )
        return self.async_show_form(step_id="remove_gas_price", data_schema=schema)

    def _schedule(self) -> GasPrices:
        return gas_prices_of(self.config_entry)

    def _save(self, changes: dict[str, Any]) -> ConfigFlowResult:
        """Save the options with these changes, keeping the others."""
        return self.async_create_entry(data={**self.config_entry.options, **changes})

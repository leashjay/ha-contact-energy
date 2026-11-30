"""Support for Contact Energy."""

from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .api import ContactEnergyClient
from .const import (
    CONF_GAS_PRICE_PER_KWH,
    CONF_GAS_PRICES,
    DOMAIN,
    GAS_PRICE_FROM_START,
    TITLE,
)
from .coordinator import ContactEnergyConfigEntry, ContactEnergyCoordinator
from .history import async_delete_stuck_day_issue
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, which exist whether or not the entry is loaded."""
    async_setup_services(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Set up Contact Energy from a config entry.

    The first refresh signs in and loads the last few days. If Contact can't
    be reached, Home Assistant retries setup later; if it refuses the
    password, Home Assistant asks the user to sign in again. Older history,
    and any days missed while Home Assistant was off, load in the background.
    """
    _warn_if_several_entries(hass)
    if CONF_GAS_PRICES not in entry.options:
        # Version 2.2.0 or earlier ran on this entry after it was migrated and
        # saved its options without the schedule (it only knows a single
        # price). Fold that price back in, as the migration does.
        data, options = _with_gas_schedule(entry)
        hass.config_entries.async_update_entry(entry, data=data, options=options)
        _LOGGER.info("Moved a single gas price into the gas price schedule")
    client = ContactEnergyClient(entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD])
    coordinator = ContactEnergyCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    # The coordinator only schedules updates while something listens to it.
    # The sensors are placeholders that may be disabled, and usage still has
    # to keep reaching the statistics, so it always has this listener.
    entry.async_on_unload(coordinator.async_add_listener(lambda: None))
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass, coordinator.async_load_history(), name=f"{DOMAIN}_usage_backfill"
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> bool:
    """Unload a config entry; a backfill or rebuild task is cancelled with it."""
    async_delete_stuck_day_issue(hass)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an entry created by an older version.

    1.1 → 1.2: entity unique IDs and the entry title contained the email
    address. The unique IDs move to the entry ID, keeping each entity's
    entity ID, name and history; a title that is just the email becomes
    "Contact Energy".

    1.2 → 1.3: the single gas price (in the options, or the setup data if
    the options were never saved) becomes a price schedule starting
    2000-01-01, so every month keeps the price it had; 0 becomes an empty
    schedule.
    """
    if entry.version > 1:
        return False
    if entry.version == 1 and entry.minor_version < 2:
        email = str(entry.data.get(CONF_EMAIL, ""))
        old_id = f"{DOMAIN}_{email.lower()}"
        new_ids = {
            old_id: f"{entry.entry_id}_electricity",
            f"{old_id}_gas": f"{entry.entry_id}_gas",
        }

        @callback
        def _migrate(entity: er.RegistryEntry) -> dict[str, str] | None:
            if (new_id := new_ids.get(entity.unique_id)) is None:
                return None
            return {"new_unique_id": new_id}

        await er.async_migrate_entries(hass, entry.entry_id, _migrate)
        if email and entry.title == email:
            hass.config_entries.async_update_entry(entry, title=TITLE, minor_version=2)
        else:
            hass.config_entries.async_update_entry(entry, minor_version=2)
        _LOGGER.debug("Migrated config entry to version 1.2")
    if entry.version == 1 and entry.minor_version < 3:
        data, options = _with_gas_schedule(entry)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=3
        )
        _LOGGER.debug("Migrated config entry to version 1.3")
    return True


def _with_gas_schedule(entry: ConfigEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the entry's data and options with a single gas price made a schedule.

    The price comes from the options, or the setup data if the options don't
    have one, and is removed from both. Above 0 it becomes one entry from
    2000-01-01, so every month keeps the price it had; otherwise the schedule
    is empty. A schedule already in the options is kept.
    """
    data = dict(entry.data)
    options = dict(entry.options)
    from_data = data.pop(CONF_GAS_PRICE_PER_KWH, None)
    from_options = options.pop(CONF_GAS_PRICE_PER_KWH, None)
    price = _price(from_options if from_options is not None else from_data)
    options.setdefault(
        CONF_GAS_PRICES,
        [{"from": GAS_PRICE_FROM_START, "price": price}] if price > 0 else [],
    )
    return data, options


def _price(value: Any) -> float:
    """Return a stored gas price as a float; 0 if it isn't a usable price."""
    try:
        price = float(value)
    except TypeError, ValueError:
        return 0.0
    return price if math.isfinite(price) and price > 0 else 0.0


@callback
def _warn_if_several_entries(hass: HomeAssistant) -> None:
    """Warn when entries created before single-entry was enforced are still set up."""
    entries = hass.config_entries.async_entries(
        DOMAIN, include_ignore=False, include_disabled=False
    )
    if len(entries) > 1:
        _LOGGER.warning(
            "%d Contact Energy entries are set up. They all write the same "
            "statistics and overwrite each other's usage; delete all but one",
            len(entries),
        )

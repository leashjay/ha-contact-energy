"""Actions (services) for Contact Energy."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN, MAX_USAGE_DAYS
from .coordinator import ContactEnergyConfigEntry

SERVICE_REBUILD_HISTORY = "rebuild_history"
ATTR_DAYS = "days"

REBUILD_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DAYS): vol.All(
            vol.Coerce(int), vol.Clamp(min=1, max=MAX_USAGE_DAYS)
        ),
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions, for administrators only.

    A rebuild makes up to a year of requests to Contact and rewrites the
    usage history, so only an administrator can start one.
    """
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REBUILD_HISTORY,
        _async_rebuild_history,
        schema=REBUILD_HISTORY_SCHEMA,
    )


async def _async_rebuild_history(call: ServiceCall) -> None:
    """Start rebuilding electricity history; it runs in the background."""
    entries: list[ContactEnergyConfigEntry] = (
        call.hass.config_entries.async_loaded_entries(DOMAIN)
    )
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    coordinator = entries[0].runtime_data
    if coordinator.history_busy:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="already_running"
        )
    coordinator.async_start_rebuild(call.data.get(ATTR_DAYS))

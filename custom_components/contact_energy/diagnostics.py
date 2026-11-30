"""Diagnostics for Contact Energy.

Only the entry's settings and how updates are going: never the login, the
sign-in token or session, account or contract numbers, or Contact's
responses.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_UNIQUE_ID
from homeassistant.core import HomeAssistant

from .coordinator import ContactEnergyConfigEntry

TO_REDACT = {CONF_EMAIL, CONF_PASSWORD, CONF_UNIQUE_ID}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ContactEnergyConfigEntry
) -> dict[str, Any]:
    """Return the entry's settings and the coordinator's state."""
    coordinator = entry.runtime_data
    last_exception = coordinator.last_exception
    return {
        "entry": async_redact_data(
            {
                "title": entry.title,
                "unique_id": entry.unique_id,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            TO_REDACT,
        ),
        "coordinator": {
            "usage_days": coordinator.usage_days,
            "enable_gas": coordinator.enable_gas,
            "gas_price_per_kwh": coordinator.gas_price_per_kwh,
            "last_update_success": coordinator.last_update_success,
            # The type only: the message could name a URL or account.
            "last_exception": (
                None if last_exception is None else type(last_exception).__name__
            ),
            "history_busy": coordinator.history_busy,
            "stuck_day": _isoformat(coordinator.stuck_day),
            "last_data_day": _isoformat(coordinator.last_data_day),
            "gas_unavailable": coordinator.gas_unavailable,
        },
    }


def _isoformat(day: date | None) -> str | None:
    return None if day is None else day.isoformat()

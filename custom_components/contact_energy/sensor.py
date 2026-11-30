"""Contact Energy sensors.

The usage itself is written to long-term statistics by the coordinator.
These entities exist so the integration has something to show and to
report the coordinator's availability; their state is always 0.
"""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import SENSOR_GAS_USAGE_NAME, SENSOR_USAGE_NAME
from .coordinator import ContactEnergyConfigEntry, ContactEnergyCoordinator

# Coordinator entities don't poll, so there is nothing to limit.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ContactEnergyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the electricity sensor, and the gas sensor if gas is enabled."""
    coordinator = entry.runtime_data
    entities: list[ContactEnergyUsageSensor] = [
        ContactEnergyUsageSensor(
            coordinator, "electricity", SENSOR_USAGE_NAME, "mdi:meter-electric"
        )
    ]
    if coordinator.enable_gas:
        entities.append(
            ContactEnergyUsageSensor(
                coordinator, "gas", SENSOR_GAS_USAGE_NAME, "mdi:meter-gas"
            )
        )
    async_add_entities(entities)


class ContactEnergyUsageSensor(
    CoordinatorEntity[ContactEnergyCoordinator], SensorEntity
):
    """A hidden placeholder entity for electricity or gas usage.

    It has no device or state class: its state is always 0, so it must not be
    offered as an Energy dashboard source. Users pick the statistics instead,
    so it is hidden by default too.
    """

    _attr_has_entity_name = True
    _attr_native_value = 0
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_entity_registry_visible_default = False

    def __init__(
        self,
        coordinator: ContactEnergyCoordinator,
        fuel: str,
        name: str,
        icon: str,
    ) -> None:
        """Initialise the sensor for one fuel ("electricity" or "gas")."""
        super().__init__(coordinator)
        self._fuel = fuel
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{fuel}"
        self._attr_name = name
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        """Return False while the last update, or for gas the last gas refresh, failed.

        A gas failure doesn't fail the update, so electricity carries on.
        """
        if self._fuel == "gas" and self.coordinator.gas_unavailable:
            return False
        return super().available

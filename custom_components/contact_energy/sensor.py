"""Contact Energy sensors.

The usage itself is written to long-term statistics by the coordinator.
These entities exist so the integration has something to show and to
report the coordinator's availability; their state is always 0.
"""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, TITLE
from .coordinator import ContactEnergyConfigEntry, ContactEnergyCoordinator

# Coordinator entities don't poll, so there is nothing to limit.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ContactEnergyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the electricity sensor, and the gas sensor if gas is enabled.

    With gas off, a gas sensor left from when it was on is removed.
    """
    coordinator = entry.runtime_data
    entities = [ContactEnergyUsageSensor(coordinator, "electricity", "usage")]
    if coordinator.enable_gas:
        entities.append(ContactEnergyUsageSensor(coordinator, "gas", "gas_usage"))
    else:
        registry = er.async_get(hass)
        if gas_entity_id := registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_gas"
        ):
            registry.async_remove(gas_entity_id)
    async_add_entities(entities)


def _device(coordinator: ContactEnergyCoordinator) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.config_entry.entry_id)},
        name=TITLE,
        manufacturer="Contact Energy",
        entry_type=DeviceEntryType.SERVICE,
    )


class ContactEnergyUsageSensor(
    CoordinatorEntity[ContactEnergyCoordinator], SensorEntity
):
    """A hidden, disabled diagnostic placeholder for electricity or gas usage.

    Its state is always 0. It has no state class, so it records no state
    statistics and isn't offered as an Energy dashboard source: the usage
    is in the long-term statistics instead.
    """

    _attr_has_entity_name = True
    _attr_native_value = 0
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_visible_default = False
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: ContactEnergyCoordinator,
        fuel: str,
        translation_key: str,
    ) -> None:
        """Initialise the sensor for one fuel ("electricity" or "gas")."""
        super().__init__(coordinator)
        self._fuel = fuel
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{fuel}"
        self._attr_translation_key = translation_key
        self._attr_device_info = _device(coordinator)

    @property
    def available(self) -> bool:
        """Return False if the last update failed, or for gas the last gas refresh."""
        if self._fuel == "gas" and self.coordinator.gas_unavailable:
            return False
        return super().available

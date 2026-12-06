"""Contact Energy sensors.

The usage itself is written to long-term statistics by the coordinator.
The hidden usage entities exist so the integration reports the
coordinator's availability; their state is always 0. The visible sensors
show the rates and next bill from the current bill, the rate for the
current hour, and how much hourly history is recorded.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, TITLE
from .coordinator import ContactEnergyConfigEntry, ContactEnergyCoordinator
from .nz_time import CONTACT_TIME_ZONE
from .statistics import DEFAULT_CURRENCY

RATE_UNIT = f"{DEFAULT_CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}"
DAILY_UNIT = f"{DEFAULT_CURRENCY}/{UnitOfTime.DAYS}"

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
    async_add_entities(
        [ContactEnergySensor(coordinator, d) for d in SENSORS]
        + [ContactEnergyCurrentPriceSensor(coordinator)]
    )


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


def _rate(
    coordinator: ContactEnergyCoordinator, peak: bool
) -> tuple[float | None, str | None]:
    """Return a rate (NZD per kWh) and where it came from: "override" or "bill"."""
    override = (
        coordinator.peak_rate_override if peak else coordinator.offpeak_rate_override
    )
    if override is not None:
        return override, "override"
    bill = coordinator.data.bill
    rate = None if bill is None else (bill.peak_rate if peak else bill.offpeak_rate)
    return rate, None if rate is None else "bill"


def _bill_value(name: str) -> Callable[[ContactEnergyCoordinator], Any]:
    def value(coordinator: ContactEnergyCoordinator) -> Any:
        bill = coordinator.data.bill
        return None if bill is None else getattr(bill, name)

    return value


@dataclass(frozen=True, kw_only=True)
class ContactEnergySensorDescription(SensorEntityDescription):
    """A Contact Energy sensor, read from the coordinator."""

    value_fn: Callable[[ContactEnergyCoordinator], float | date | int | None]
    # Whether the sensor stays available while the usage update fails: its
    # value comes from the bill or an override, not from usage.
    keeps_value: bool = True
    # Only the rate's source: never ids or anything else from Contact.
    source_fn: Callable[[ContactEnergyCoordinator], str | None] | None = None


SENSORS: tuple[ContactEnergySensorDescription, ...] = (
    ContactEnergySensorDescription(
        key="peak_rate",
        translation_key="peak_rate",
        native_unit_of_measurement=RATE_UNIT,
        suggested_display_precision=4,
        value_fn=lambda c: _rate(c, True)[0],
        source_fn=lambda c: _rate(c, True)[1],
    ),
    ContactEnergySensorDescription(
        key="offpeak_rate",
        translation_key="offpeak_rate",
        native_unit_of_measurement=RATE_UNIT,
        suggested_display_precision=4,
        value_fn=lambda c: _rate(c, False)[0],
        source_fn=lambda c: _rate(c, False)[1],
    ),
    ContactEnergySensorDescription(
        key="daily_charge",
        translation_key="daily_charge",
        native_unit_of_measurement=DAILY_UNIT,
        suggested_display_precision=2,
        value_fn=_bill_value("daily_charge"),
    ),
    ContactEnergySensorDescription(
        key="next_bill_date",
        translation_key="next_bill_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=_bill_value("next_bill_date"),
    ),
    ContactEnergySensorDescription(
        key="next_bill_amount",
        translation_key="next_bill_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=DEFAULT_CURRENCY,
        suggested_display_precision=2,
        value_fn=_bill_value("next_bill_amount"),
    ),
    ContactEnergySensorDescription(
        key="history_stored",
        translation_key="history_stored",
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        keeps_value=False,
        value_fn=lambda c: c.data.history_days,
    ),
)


class ContactEnergySensor(CoordinatorEntity[ContactEnergyCoordinator], SensorEntity):
    """A rate, bill or history sensor on the Contact Energy device."""

    _attr_has_entity_name = True
    entity_description: ContactEnergySensorDescription

    def __init__(
        self,
        coordinator: ContactEnergyCoordinator,
        description: ContactEnergySensorDescription,
    ) -> None:
        """Initialise the sensor from its description."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self._attr_device_info = _device(coordinator)

    @property
    def available(self) -> bool:
        """Return True while the last update worked, or a value is known anyway."""
        if self.entity_description.keeps_value and self.native_value is not None:
            return True
        return super().available

    @property
    def native_value(self) -> float | date | int | None:
        """Return the value from the coordinator."""
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return where a rate came from."""
        if self.entity_description.source_fn is None:
            return None
        return {"source": self.entity_description.source_fn(self.coordinator)}


class ContactEnergyCurrentPriceSensor(
    CoordinatorEntity[ContactEnergyCoordinator], SensorEntity
):
    """The rate for the current hour, updated on the hour.

    Off-peak in the hours of the day that recent usage was wholly off-peak,
    peak otherwise.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "current_price"
    _attr_native_unit_of_measurement = RATE_UNIT
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: ContactEnergyCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_current_price"
        self._attr_device_info = _device(coordinator)

    async def async_added_to_hass(self) -> None:
        """Start updating on the hour."""
        await super().async_added_to_hass()
        # On the hour in UTC, which is on the hour in New Zealand too,
        # whatever Home Assistant's own time zone is.
        self.async_on_remove(
            async_track_utc_time_change(
                self.hass, self._on_the_hour, minute=0, second=0
            )
        )

    @callback
    def _on_the_hour(self, _now: datetime) -> None:
        self.async_write_ha_state()

    def _offpeak_now(self) -> bool:
        hour = dt_util.now(CONTACT_TIME_ZONE).hour
        return hour in self.coordinator.data.offpeak_hours

    @property
    def available(self) -> bool:
        """Return True while the last update worked, or a rate is known anyway."""
        return self.native_value is not None or super().available

    @property
    def native_value(self) -> float | None:
        """Return the rate for the current New Zealand hour."""
        return _rate(self.coordinator, not self._offpeak_now())[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return which rate applies now."""
        return {"period": "off_peak" if self._offpeak_now() else "peak"}

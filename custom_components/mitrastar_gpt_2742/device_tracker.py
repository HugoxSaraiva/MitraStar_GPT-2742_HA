from __future__ import annotations

import logging

from homeassistant.components.device_tracker import ScannerEntity, SourceType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MitraStarCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MitraStarCoordinator = entry.runtime_data
    tracked_macs: set[str] = set(coordinator.known_macs) | set(
        coordinator.data.get("macs", []) if coordinator.data else []
    )

    entities = [
        MitraStarDeviceEntity(coordinator, mac) for mac in sorted(tracked_macs)
    ]
    async_add_entities(entities)

    @callback
    def _async_add_new_entities() -> None:
        if not coordinator.data:
            return
        current_macs = coordinator.data.get("macs", [])
        new_macs = [mac for mac in current_macs if mac not in tracked_macs]
        if not new_macs:
            return
        tracked_macs.update(new_macs)
        async_add_entities(
            [MitraStarDeviceEntity(coordinator, mac) for mac in new_macs]
        )

    entry.async_on_unload(
        coordinator.async_add_listener(_async_add_new_entities)
    )


class MitraStarDeviceEntity(
    CoordinatorEntity[MitraStarCoordinator], ScannerEntity
):
    """Device tracker entity for a device connected to MitraStar GPT-2742."""

    _attr_has_entity_name = False
    _attr_source_type = SourceType.ROUTER

    def __init__(self, coordinator: MitraStarCoordinator, mac: str) -> None:
        super().__init__(coordinator)
        self._mac = mac.lower()

    @property
    def name(self) -> str:
        return self.hostname or self._mac

    @property
    def mac_address(self) -> str:
        return self._mac

    @property
    def hostname(self) -> str | None:
        if self.coordinator.data:
            name = self.coordinator.data.get("hostnames", {}).get(self._mac)
            if name:
                return name
        return self.coordinator.known_devices.get(self._mac)

    @property
    def ip_address(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("ips", {}).get(self._mac)

    @property
    def is_connected(self) -> bool:
        if not self.coordinator.data:
            return False
        return self._mac in self.coordinator.data.get("macs", [])

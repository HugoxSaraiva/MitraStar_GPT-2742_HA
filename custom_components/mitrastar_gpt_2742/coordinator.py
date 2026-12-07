from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CONF_CONSIDER_HOME,
    CONF_SCAN_INTERVAL,
    DEFAULT_CONSIDER_HOME,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_REQUEST_TIMEOUT,
    DOMAIN,
)
from .router import RouterAuthError, RouterClient, RouterConnectionError

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


def compute_connected_macs(
    raw_macs: set[str],
    last_seen: dict[str, datetime],
    now: datetime,
    consider_home: timedelta,
) -> set[str]:
    """Return MACs currently seen or within the consider_home grace period."""
    for mac in raw_macs:
        last_seen[mac] = now

    connected = set(raw_macs)
    if consider_home.total_seconds() > 0:
        for mac, seen_at in last_seen.items():
            if now - seen_at <= consider_home:
                connected.add(mac)
    return connected


class MitraStarCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for polling connected devices from a MitraStar GPT-2742."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        scan_interval = int(
            entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        consider_home_secs = int(
            entry.options.get(CONF_CONSIDER_HOME, DEFAULT_CONSIDER_HOME)
        )

        self.entry = entry
        self.consider_home = timedelta(seconds=consider_home_secs)
        self.client = RouterClient(
            host=entry.data[CONF_HOST],
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.known_devices_{entry.entry_id}"
        )
        self._known_devices: dict[str, str | None] = {}
        self._last_seen: dict[str, datetime] = {}

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.data[CONF_HOST]}",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )

    @property
    def known_devices(self) -> dict[str, str | None]:
        return self._known_devices

    @property
    def known_macs(self) -> set[str]:
        return set(self._known_devices.keys())

    async def async_load_known_devices(self) -> dict[str, str | None]:
        stored = await self._store.async_load()
        devices: dict[str, str | None] = {}
        if isinstance(stored, dict):
            # Support legacy storage format {"macs": [...]}
            for mac in stored.get("macs", []):
                if isinstance(mac, str):
                    devices[mac.lower()] = None
            # Support current storage format {"devices": {"mac": "hostname"}}
            stored_devices = stored.get("devices", {})
            if isinstance(stored_devices, dict):
                for mac, hostname in stored_devices.items():
                    if isinstance(mac, str):
                        devices[mac.lower()] = hostname or None
        self._known_devices = devices
        return self._known_devices

    async def async_save_known_devices(self) -> None:
        await self._store.async_save({"devices": self._known_devices})

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            macs, dhcp_entries = await self.client.async_get_connected_devices(
                auto_login=True
            )
        except RouterAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RouterConnectionError as err:
            raise UpdateFailed(str(err)) from err

        now = datetime.now(timezone.utc)
        raw_macs = set(macs)
        connected_macs = compute_connected_macs(
            raw_macs, self._last_seen, now, self.consider_home
        )

        ips: dict[str, str] = {}
        fresh_hostnames: dict[str, str] = {}
        for hostname, mac, ip in dhcp_entries:
            mac_lower = mac.lower()
            if hostname:
                fresh_hostnames[mac_lower] = hostname
            if ip:
                ips[mac_lower] = ip

        dirty = False
        for mac in connected_macs:
            new_hostname = fresh_hostnames.get(mac)
            if mac not in self._known_devices:
                self._known_devices[mac] = new_hostname
                dirty = True
            elif new_hostname and self._known_devices[mac] != new_hostname:
                self._known_devices[mac] = new_hostname
                dirty = True

        if dirty:
            await self.async_save_known_devices()

        hostnames: dict[str, str] = {
            mac: name
            for mac, name in (
                (mac, fresh_hostnames.get(mac) or self._known_devices.get(mac))
                for mac in self._known_devices
            )
            if name
        }

        return {
            "macs": sorted(connected_macs),
            "raw_macs": macs,
            "hostnames": hostnames,
            "ips": ips,
        }

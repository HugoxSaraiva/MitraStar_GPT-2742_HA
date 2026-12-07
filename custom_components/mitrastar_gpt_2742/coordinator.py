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
    CONF_ADMIN_COOLDOWN,
    CONF_CONSIDER_HOME,
    CONF_SCAN_INTERVAL,
    DEFAULT_ADMIN_COOLDOWN,
    DEFAULT_CONSIDER_HOME,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_REQUEST_TIMEOUT,
    DOMAIN,
)
from .router import (
    RouterAuthError,
    RouterClient,
    RouterConnectionError,
    RouterSessionExpired,
)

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
        admin_cooldown_secs = int(
            entry.options.get(CONF_ADMIN_COOLDOWN, DEFAULT_ADMIN_COOLDOWN)
        )

        self.entry = entry
        self.consider_home = timedelta(seconds=consider_home_secs)
        self.admin_cooldown = timedelta(seconds=admin_cooldown_secs)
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
        self._has_active_session: bool = False
        self._cooldown_until: datetime | None = None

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
        now = datetime.now(timezone.utc)

        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                remaining = int((self._cooldown_until - now).total_seconds())
                _LOGGER.debug(
                    "Skipping router poll during admin yield cooldown (%ds remaining)",
                    remaining,
                )
                return self.data or {
                    "macs": [],
                    "raw_macs": [],
                    "hostnames": {},
                    "ips": {},
                }
            self._cooldown_until = None
            _LOGGER.info(
                "Admin yield cooldown elapsed; resuming router polling and re-authenticating"
            )

        should_yield = (
            self._has_active_session
            and self.admin_cooldown.total_seconds() > 0
        )

        try:
            macs, dhcp_entries = await self.client.async_get_connected_devices(
                auto_login=not should_yield
            )
        except RouterSessionExpired:
            self._has_active_session = False
            self._cooldown_until = now + self.admin_cooldown
            _LOGGER.info(
                "Router session was invalidated (another admin session is likely active); "
                "pausing polling for %d seconds and preserving last known device states",
                int(self.admin_cooldown.total_seconds()),
            )
            return self.data or {
                "macs": [],
                "raw_macs": [],
                "hostnames": {},
                "ips": {},
            }
        except RouterAuthError as err:
            self._has_active_session = False
            raise ConfigEntryAuthFailed(str(err)) from err
        except RouterConnectionError as err:
            raise UpdateFailed(str(err)) from err

        self._has_active_session = True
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

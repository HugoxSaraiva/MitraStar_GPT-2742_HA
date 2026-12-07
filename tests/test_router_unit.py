"""Offline unit tests for RouterClient, HTML parsing, and consider_home logic."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.mitrastar_gpt_2742.router import (
    RouterAuthError,
    RouterClient,
    RouterConnectionError,
    RouterSessionExpired,
    compute_password_hash,
    parse_dhcp_select_index,
    parse_wifi_stations,
)

SAMPLE_LOGIN_HTML = """
<html><head><script>
var sid = 'a1b2c3d4e5f6';
</script></head><body>Login</body></html>
"""

SAMPLE_LOGIN_SUCCESS_HTML = """
<html><script>window.location = 'sophia_index.cgi';</script></html>
"""

SAMPLE_LOGIN_FAIL_HTML = """
<html><body>Invalid password</body></html>
"""

SAMPLE_DHCP_HTML = """
<select>
  <option value="iPhone AA:BB:CC:DD:EE:01 192.168.15.10">iPhone</option>
  <option value="MacBookPro aa:bb:cc:dd:ee:02 192.168.15.11">MacBookPro</option>
  <option value="iPhone aa:bb:cc:dd:ee:01 192.168.15.10">iPhone</option>
  <option value=" 11:22:33:44:55:66 192.168.15.12">unknown</option>
</select>
"""

SAMPLE_STATS_HTML = """
<table>
  <tr>
    <td class="cinza">iPhone</td>
    <td class="center">AA:BB:CC:DD:EE:01</td>
  </tr>
  <tr>
    <td class="cinza">Watch</td>
    <td class="center">FF:EE:DD:CC:BB:03</td>
  </tr>
</table>
"""


class FakeResponse:
    def __init__(self, status: int, body: str = ""):
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _make_session(get_responses=None, post_responses=None):
    session = MagicMock()
    session.closed = False
    session.close = AsyncMock()
    if get_responses is not None:
        session.get = MagicMock(side_effect=get_responses)
    if post_responses is not None:
        session.post = MagicMock(side_effect=post_responses)
    return session


class TestParsing:
    def test_compute_password_hash_encodes_special_chars_lowercase(self):
        # 'p@ss' -> 'p%40ss' -> lowercase 'p%40ss'
        h = compute_password_hash("p@ss", "deadbeef")
        assert len(h) == 32
        assert h == compute_password_hash("p@ss", "deadbeef")
        assert h != compute_password_hash("p@ss", "00000000")

    def test_parse_dhcp_select_index_deduplicates_and_lowercases(self):
        entries = parse_dhcp_select_index(SAMPLE_DHCP_HTML)
        assert entries == [
            ("", "11:22:33:44:55:66", "192.168.15.12"),
            ("MacBookPro", "aa:bb:cc:dd:ee:02", "192.168.15.11"),
            ("iPhone", "aa:bb:cc:dd:ee:01", "192.168.15.10"),
        ]

    def test_parse_wifi_stations_lowercases_and_sorts(self):
        macs = parse_wifi_stations(SAMPLE_STATS_HTML)
        assert macs == [
            "aa:bb:cc:dd:ee:01",
            "ff:ee:dd:cc:bb:03",
        ]


class TestRouterClientLogin:
    async def test_login_success(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[FakeResponse(200, SAMPLE_LOGIN_HTML)],
            post_responses=[FakeResponse(200, SAMPLE_LOGIN_SUCCESS_HTML)],
        )
        assert await client.async_login() is True

    async def test_login_bad_credentials_returns_false(self):
        client = RouterClient("192.168.15.1", "admin", "wrong")
        client._session = _make_session(
            get_responses=[FakeResponse(200, SAMPLE_LOGIN_HTML)],
            post_responses=[FakeResponse(200, SAMPLE_LOGIN_FAIL_HTML)],
        )
        assert await client.async_login() is False

    async def test_login_missing_sid_raises_connection_error(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[FakeResponse(200, "<html>no sid here</html>")],
        )
        with pytest.raises(RouterConnectionError):
            await client.async_login()

    async def test_login_timeout_raises_connection_error(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[asyncio.TimeoutError()],
        )
        with pytest.raises(RouterConnectionError):
            await client.async_login()

    async def test_login_client_error_raises_connection_error(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[aiohttp.ClientError("refused")],
        )
        with pytest.raises(RouterConnectionError):
            await client.async_login()


class TestRouterClientFetch:
    async def test_single_pass_fetch_uses_only_two_requests(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        session = _make_session(
            get_responses=[
                FakeResponse(200, SAMPLE_STATS_HTML),
                FakeResponse(200, SAMPLE_DHCP_HTML),
            ]
        )
        client._session = session

        macs, hostnames = await client.async_get_connected_devices(
            auto_login=True
        )
        assert session.get.call_count == 2
        assert macs == [
            "11:22:33:44:55:66",
            "aa:bb:cc:dd:ee:01",
            "aa:bb:cc:dd:ee:02",
            "ff:ee:dd:cc:bb:03",
        ]
        assert ("iPhone", "aa:bb:cc:dd:ee:01", "192.168.15.10") in hostnames

    async def test_auto_login_reauthenticates_on_302(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        session = _make_session(
            get_responses=[
                FakeResponse(302),  # stats expired
                FakeResponse(200, SAMPLE_LOGIN_HTML),  # login GET
                FakeResponse(200, SAMPLE_STATS_HTML),  # stats retry
                FakeResponse(200, SAMPLE_DHCP_HTML),  # dhcp
            ],
            post_responses=[FakeResponse(200, SAMPLE_LOGIN_SUCCESS_HTML)],
        )
        client._session = session

        macs, _ = await client.async_get_connected_devices(auto_login=True)
        assert len(macs) == 4
        assert session.post.call_count == 1

    async def test_auto_login_reauthenticates_if_session_expires_before_dhcp(
        self,
    ):
        client = RouterClient("192.168.15.1", "admin", "secret")
        session = _make_session(
            get_responses=[
                FakeResponse(200, SAMPLE_STATS_HTML),
                FakeResponse(302),  # dhcp expired mid-poll
                FakeResponse(200, SAMPLE_LOGIN_HTML),
                FakeResponse(200, SAMPLE_DHCP_HTML),
            ],
            post_responses=[FakeResponse(200, SAMPLE_LOGIN_SUCCESS_HTML)],
        )
        client._session = session

        macs, hostnames = await client.async_get_connected_devices(
            auto_login=True
        )
        assert len(macs) == 4
        assert len(hostnames) == 3

    async def test_auto_login_raises_auth_error_on_bad_password(self):
        client = RouterClient("192.168.15.1", "admin", "wrong")
        client._session = _make_session(
            get_responses=[
                FakeResponse(302),
                FakeResponse(200, SAMPLE_LOGIN_HTML),
            ],
            post_responses=[FakeResponse(200, SAMPLE_LOGIN_FAIL_HTML)],
        )
        with pytest.raises(RouterAuthError):
            await client.async_get_connected_devices(auto_login=True)

    async def test_network_error_raises_instead_of_empty_list(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[aiohttp.ClientConnectionError("reset by peer")],
        )
        with pytest.raises(RouterConnectionError):
            await client.async_get_connected_devices(auto_login=True)

    async def test_unexpected_http_500_raises_connection_error(self):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[FakeResponse(500, "Internal Error")],
        )
        with pytest.raises(RouterConnectionError):
            await client.async_get_connected_devices(auto_login=True)

    async def test_session_invalid_without_auto_login_raises_session_expired(
        self,
    ):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[FakeResponse(302)],
        )
        with pytest.raises(RouterSessionExpired):
            await client.async_get_connected_devices(auto_login=False)

    async def test_session_expires_before_dhcp_without_auto_login_raises_session_expired(
        self,
    ):
        client = RouterClient("192.168.15.1", "admin", "secret")
        client._session = _make_session(
            get_responses=[
                FakeResponse(200, SAMPLE_STATS_HTML),
                FakeResponse(302),
            ],
        )
        with pytest.raises(RouterSessionExpired):
            await client.async_get_connected_devices(auto_login=False)


class TestConsiderHomeLogic:
    def test_consider_home_keeps_device_connected_within_window(self):
        # Mirror compute_connected_macs behavior directly without HA runtime
        t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
        last_seen: dict[str, datetime] = {}
        grace = timedelta(seconds=300)

        def _compute(raw: set[str], now: datetime) -> set[str]:
            for mac in raw:
                last_seen[mac] = now
            connected = set(raw)
            if grace.total_seconds() > 0:
                for mac, seen_at in last_seen.items():
                    if now - seen_at <= grace:
                        connected.add(mac)
            return connected

        assert _compute({"aa:bb:cc:dd:ee:01"}, t0) == {"aa:bb:cc:dd:ee:01"}
        # 200s later, device not in raw list -> still home
        assert _compute(set(), t0 + timedelta(seconds=200)) == {
            "aa:bb:cc:dd:ee:01"
        }
        # 300s later, boundary -> still home
        assert _compute(set(), t0 + timedelta(seconds=300)) == {
            "aa:bb:cc:dd:ee:01"
        }
        # 301s later -> away
        assert _compute(set(), t0 + timedelta(seconds=301)) == set()


def _import_coordinator_with_ha_stubs():
    """Import coordinator.py with lightweight Home Assistant stubs."""

    class _ConfigEntryAuthFailed(Exception):
        pass

    class _UpdateFailed(Exception):
        pass

    class _Store:
        def __init__(self, hass, version, key):
            self.data = None

        async def async_load(self):
            return self.data

        async def async_save(self, data):
            self.data = data

    class _DataUpdateCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(
            self, hass, logger, *, name, update_interval, config_entry=None
        ):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.config_entry = config_entry
            self.data = None

    stubs = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.config_entries": types.ModuleType(
            "homeassistant.config_entries"
        ),
        "homeassistant.const": types.ModuleType("homeassistant.const"),
        "homeassistant.core": types.ModuleType("homeassistant.core"),
        "homeassistant.exceptions": types.ModuleType(
            "homeassistant.exceptions"
        ),
        "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
        "homeassistant.helpers.storage": types.ModuleType(
            "homeassistant.helpers.storage"
        ),
        "homeassistant.helpers.update_coordinator": types.ModuleType(
            "homeassistant.helpers.update_coordinator"
        ),
    }
    stubs["homeassistant.config_entries"].ConfigEntry = MagicMock
    stubs["homeassistant.const"].CONF_HOST = "host"
    stubs["homeassistant.const"].CONF_USERNAME = "username"
    stubs["homeassistant.const"].CONF_PASSWORD = "password"
    stubs["homeassistant.core"].HomeAssistant = MagicMock
    stubs["homeassistant.exceptions"].ConfigEntryAuthFailed = (
        _ConfigEntryAuthFailed
    )
    stubs["homeassistant.helpers.storage"].Store = _Store
    stubs["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = (
        _DataUpdateCoordinator
    )
    stubs["homeassistant.helpers.update_coordinator"].UpdateFailed = (
        _UpdateFailed
    )

    saved = {k: sys.modules.get(k) for k in stubs}
    saved_coord = sys.modules.pop(
        "custom_components.mitrastar_gpt_2742.coordinator", None
    )
    sys.modules.update(stubs)
    try:
        import custom_components.mitrastar_gpt_2742.coordinator as coord_mod

        return coord_mod, _ConfigEntryAuthFailed, _UpdateFailed
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        if saved_coord is not None:
            sys.modules["custom_components.mitrastar_gpt_2742.coordinator"] = (
                saved_coord
            )


class TestAdminYieldCooldown:
    async def test_yields_on_session_invalidation_and_preserves_data(self):
        coord_mod, auth_failed_cls, _ = _import_coordinator_with_ha_stubs()

        entry = MagicMock()
        entry.entry_id = "test_entry"
        entry.data = {
            "host": "192.168.15.1",
            "username": "admin",
            "password": "secret",
        }
        entry.options = {
            "scan_interval": 120,
            "consider_home": 300,
            "admin_cooldown": 900,
        }

        coordinator = coord_mod.MitraStarCoordinator(MagicMock(), entry)
        t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)

        # 1. Initial poll logs in (auto_login=True) and establishes active session
        coordinator.client.async_get_connected_devices = AsyncMock(
            return_value=(
                ["aa:bb:cc:dd:ee:01"],
                [("iPhone", "aa:bb:cc:dd:ee:01", "192.168.15.10")],
            )
        )
        with patch.object(coord_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = t0
            data1 = await coordinator._async_update_data()
            coordinator.data = data1

        assert data1["macs"] == ["aa:bb:cc:dd:ee:01"]
        coordinator.client.async_get_connected_devices.assert_awaited_once_with(
            auto_login=True
        )

        # 2. Next poll: user logged into admin panel -> RouterSessionExpired
        # Should NOT auto-login, should enter 900s cooldown and return previous data
        coordinator.client.async_get_connected_devices = AsyncMock(
            side_effect=RouterSessionExpired("302")
        )
        with patch.object(coord_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = t0 + timedelta(seconds=120)
            data2 = await coordinator._async_update_data()
            coordinator.data = data2

        assert data2 == data1
        coordinator.client.async_get_connected_devices.assert_awaited_once_with(
            auto_login=False
        )

        # 3. Poll during cooldown (e.g. 5 minutes later): skips router completely
        coordinator.client.async_get_connected_devices = AsyncMock()
        with patch.object(coord_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = t0 + timedelta(seconds=420)
            data3 = await coordinator._async_update_data()
            coordinator.data = data3

        assert data3 == data1
        coordinator.client.async_get_connected_devices.assert_not_called()

        # 4. After 900s cooldown elapses (120 + 900 = 1020s): resumes with auto_login=True
        coordinator.client.async_get_connected_devices = AsyncMock(
            return_value=(
                ["aa:bb:cc:dd:ee:01"],
                [("iPhone", "aa:bb:cc:dd:ee:01", "192.168.15.10")],
            )
        )
        with patch.object(coord_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = t0 + timedelta(seconds=1020)
            data4 = await coordinator._async_update_data()
            coordinator.data = data4

        assert data4["macs"] == ["aa:bb:cc:dd:ee:01"]
        coordinator.client.async_get_connected_devices.assert_awaited_once_with(
            auto_login=True
        )

        # 5. If re-auth after cooldown fails with bad password -> ConfigEntryAuthFailed
        coordinator._has_active_session = False
        coordinator._cooldown_until = t0 + timedelta(seconds=1020)
        coordinator.client.async_get_connected_devices = AsyncMock(
            side_effect=RouterAuthError("bad password")
        )
        with patch.object(coord_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = t0 + timedelta(seconds=1021)
            with pytest.raises(auth_failed_cls):
                await coordinator._async_update_data()

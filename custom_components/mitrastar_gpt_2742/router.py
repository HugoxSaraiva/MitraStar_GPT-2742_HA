import asyncio
import hashlib
import logging
import re
from typing import Optional
from urllib.parse import quote

import aiohttp
from aiohttp import ClientTimeout, CookieJar

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 20

SID_RE = re.compile(r"var sid = '([a-f0-9]+)'")

DHCP_SELECT_RE = re.compile(
    r'<option value="([^"]*?) '
    r'((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}) '
    r'(\d+\.\d+\.\d+\.\d+)">'
)

WIFI_STATION_RE = re.compile(
    r'<td class="cinza">([^<]*)</td>\s*'
    r'<td class="center">((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})</td>'
)


class RouterError(Exception):
    """Base exception for MitraStar router errors."""


class RouterConnectionError(RouterError):
    """Raised when the router cannot be reached or returns an invalid response."""


class RouterAuthError(RouterError):
    """Raised when authentication with the router fails."""


class RouterSessionExpired(RouterError):
    """Raised when the router rejects the current session cookie."""


def compute_password_hash(password: str, sid: str) -> str:
    encoded = quote(password, safe="")
    passwd_val = re.sub(
        r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), encoded
    )
    return hashlib.md5(f"{passwd_val}:{sid}".encode()).hexdigest()


def parse_dhcp_select_index(html: str) -> list[tuple[str, str, str]]:
    return sorted(
        set(
            (hostname, mac.lower(), ip)
            for hostname, mac, ip in DHCP_SELECT_RE.findall(html)
        )
    )


def parse_wifi_stations(html: str) -> list[str]:
    return sorted(
        set(mac.lower() for _, mac in WIFI_STATION_RE.findall(html))
    )


class RouterClient:
    LOGIN_PATH = "/cgi-bin/login.cgi"
    DHCP_SELECT_INDEX_PATH = "/cgi-bin/sophia_dhcp_SelectIndex.cgi"
    STATISTICS_PATH = "/cgi-bin/device-management-statistics.cgi"

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.host = host
        self.username = username
        self.password = password
        self.base_url = f"http://{host}"
        self._timeout = timeout
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=False),
                cookie_jar=CookieJar(unsafe=True),
                timeout=ClientTimeout(total=self._timeout),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _extract_sid(self, html: str) -> Optional[str]:
        m = SID_RE.search(html)
        return m.group(1) if m else None

    async def async_login(self) -> bool:
        login_url = self._url(self.LOGIN_PATH)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36"
            ),
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": login_url,
        }
        try:
            async with self.session.get(login_url, headers=headers) as get_resp:
                if get_resp.status != 200:
                    raise RouterConnectionError(
                        f"Unexpected HTTP {get_resp.status} from login page"
                    )
                body = await get_resp.text()

            sid = self._extract_sid(body)
            if not sid:
                raise RouterConnectionError(
                    "Could not extract session ID (sid) from router login page"
                )

            pw_hash = compute_password_hash(self.password, sid)
            data = {
                "Loginuser": self.username,
                "LoginPasswordValue": pw_hash,
                "acceptLoginIndex": "1",
            }
            async with self.session.post(
                login_url, data=data, headers=headers, allow_redirects=False
            ) as post_resp:
                post_body = await post_resp.text()

            if "sophia_index.cgi" in post_body:
                return True

            _LOGGER.warning("Router login rejected for user '%s'", self.username)
            return False
        except RouterConnectionError:
            raise
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as exc:
            _LOGGER.warning(
                "Connection error during login to %s: %s: %s",
                self.host,
                type(exc).__name__,
                exc,
            )
            raise RouterConnectionError(
                f"Failed to connect to router {self.host}: {exc}"
            ) from exc

    async def _read_path(self, path: str) -> Optional[str]:
        url = self._url(path)
        try:
            async with self.session.get(url, allow_redirects=False) as resp:
                if resp.status == 200:
                    return await resp.text()
                if resp.status in (301, 302, 303, 307, 308, 401, 403):
                    _LOGGER.debug(
                        "Session expired or unauthorized for %s (HTTP %s)",
                        path,
                        resp.status,
                    )
                    return None
                raise RouterConnectionError(
                    f"Unexpected HTTP {resp.status} fetching {path}"
                )
        except RouterConnectionError:
            raise
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as exc:
            _LOGGER.warning(
                "Error fetching %s from %s: %s: %s",
                path,
                self.host,
                type(exc).__name__,
                exc,
            )
            raise RouterConnectionError(
                f"Error fetching {path} from {self.host}: {exc}"
            ) from exc

    async def async_is_session_valid(self) -> bool:
        html = await self._read_path(self.STATISTICS_PATH)
        return html is not None

    async def async_get_connected_devices(
        self,
        *,
        auto_login: bool = False,
    ) -> tuple[list[str], list[tuple[str, str, str]]]:
        """Fetch connected devices from WiFi statistics and DHCP client list.

        When auto_login is True, fetches the statistics page directly and only
        authenticates if the router rejects the current session (avoiding a
        redundant pre-flight request on every poll).
        """
        stats_html = await self._read_path(self.STATISTICS_PATH)
        if stats_html is None:
            if not auto_login:
                raise RouterSessionExpired("Router session is not valid")
            if not await self.async_login():
                raise RouterAuthError("Failed to log in to router")
            stats_html = await self._read_path(self.STATISTICS_PATH)
            if stats_html is None:
                raise RouterConnectionError(
                    "Router rejected statistics request immediately after login"
                )

        dhcp_html = await self._read_path(self.DHCP_SELECT_INDEX_PATH)
        if dhcp_html is None:
            if not auto_login:
                raise RouterSessionExpired(
                    "Router session expired before DHCP fetch"
                )
            _LOGGER.debug(
                "Session expired before DHCP fetch; re-authenticating"
            )
            if not await self.async_login():
                raise RouterAuthError("Failed to log in to router")
            dhcp_html = await self._read_path(self.DHCP_SELECT_INDEX_PATH)
            if dhcp_html is None:
                raise RouterConnectionError(
                    "Failed to fetch DHCP client list from router"
                )

        macs: set[str] = set()
        hostnames: list[tuple[str, str, str]] = []

        for hostname, mac, ip in parse_dhcp_select_index(dhcp_html):
            macs.add(mac)
            hostnames.append((hostname, mac, ip))

        macs.update(parse_wifi_stations(stats_html))

        return sorted(macs), hostnames

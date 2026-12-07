# MitraStar GPT-2742 Router — Home Assistant Integration

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-31A9F4.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/release/HugoxSaraiva/MitraStar_GPT-2742_HA.svg?style=for-the-badge&color=blue)](https://github.com/HugoxSaraiva/MitraStar_GPT-2742_HA/releases)
[![Downloads](https://img.shields.io/github/downloads/HugoxSaraiva/MitraStar_GPT-2742_HA/total.svg?style=for-the-badge&color=blue)](https://github.com/HugoxSaraiva/MitraStar_GPT-2742_HA/releases)
[![Maintainer](https://img.shields.io/badge/maintainer-@HugoxSaraiva-blue.svg?style=for-the-badge)](https://github.com/HugoxSaraiva)

Device tracker for the MitraStar GPT-2742 router (VIVO branded) using the modern config-flow pattern. Password is stored securely in Home Assistant's encrypted configuration entry storage.

```mermaid
flowchart TD
    subgraph HA ["Home Assistant"]
        CF[Config & Options Flow] -->|validates login| RC
        DC[MitraStarCoordinator] -->|polls every scan_interval| RC
        DT[Device Tracker] -->|reads| DC
    end

    subgraph RC ["RouterClient"]
        L[async_login]
        GD[async_get_connected_devices]
    end

    subgraph ROUTER ["MitraStar GPT-2742"]
        LG["GET /cgi-bin/login.cgi<br/>extracts sid"]
        LP["POST /cgi-bin/login.cgi<br/>sends password hash"]
        DHC["/cgi-bin/sophia_dhcp_SelectIndex.cgi<br/>DHCP client list"]
        ST["/cgi-bin/device-management-statistics.cgi<br/>WiFi station lists"]
    end

    DC --> GD
    GD -->|1. fetch stats| ST
    ST -->|302 session expired| L
    L --> LG --> LP --> ST
    GD -->|2. fetch DHCP| DHC
    RC -->|Set-Cookie: COOKIE_SESSION_KEY| L
    RC -->|CookieJar unsafe=true| GD
```

## Features

- Two-step session authentication (SID challenge + MD5 hash)
- Tracks connected devices from DHCP client list and WiFi station lists (2.4 GHz & 5 GHz)
- Exposes device hostnames and IP addresses, persisting known hostnames across restarts
- Configurable `scan_interval` (default: 120s), `consider_home` grace period (default: 300s), and `admin_cooldown` yield window (default: 900s / 15 min) via the Home Assistant UI
- Automatic yield-to-admin cooldown: if the router session is invalidated while you're using the admin panel, polling pauses and preserves last known device states instead of kicking you out
- Modern config flow with reconfigure, re-authentication, and encrypted credential storage

## Installation

[![HACS Repository](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=HugoxSaraiva&repository=MitraStar_GPT-2742_HA&category=integration)

1. Click the button above to add the repository to HACS
2. **Install** via the HACS dashboard
3. **Restart** Home Assistant
4. [![Config Flow](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=mitrastar_gpt_2742)
5. Enter the router IP, username (default: `admin`), and password

### Manual

1. Copy `custom_components/mitrastar_gpt_2742/` into your HA `custom_components/` directory
2. Restart Home Assistant
3. Go to **Settings → Devices & Services → Add Integration**
4. Search for **MitraStar GPT-2742 Router**
5. Enter the router IP, username (default: `admin`), and password

## Authentication Flow

1. `GET /cgi-bin/login.cgi` — retrieves a login page containing a `sid` (session ID) in JavaScript
2. `POST /cgi-bin/login.cgi` — sends `Loginuser`, `LoginPasswordValue = MD5(url_encoded(password).lowercase + ":" + sid)`, `acceptLoginIndex=1`
3. On success: the response contains `Set-Cookie: COOKIE_SESSION_KEY=...` and a JavaScript redirect to `sophia_index.cgi`
4. The session cookie is stored via `CookieJar(unsafe=True)` and automatically sent on all subsequent requests
5. `async_is_session_valid()` checks session health by requesting `/cgi-bin/device-management-statistics.cgi` — returns `True` if the page serves (HTTP 200), `False` if redirected to login (HTTP 302)

## Data Flow

The `RouterClient` manages its own `aiohttp.ClientSession` with `TCPConnector(ssl=False)`, `CookieJar(unsafe=True)`, and an explicit 20s request timeout (the router runs plain HTTP on port 80). Each poll cycle:

1. `async_get_connected_devices(auto_login=True)` fetches `/cgi-bin/device-management-statistics.cgi` directly — if the router redirects (HTTP 302), it calls `async_login()` and retries, avoiding a redundant pre-flight check when the session is still active
2. Fetches `/cgi-bin/sophia_dhcp_SelectIndex.cgi` for DHCP hostnames, MACs, and IP addresses (re-authenticating once if the session expired mid-poll)
3. Deduplicates MACs, applies the configured `consider_home` grace period, and persists discovered `{mac: hostname}` pairs so offline devices retain their names across restarts

## Component Architecture

```
custom_components/mitrastar_gpt_2742/
├── __init__.py          # Entry setup, unload, reload, and shutdown cleanup
├── coordinator.py       # MitraStarCoordinator (DataUpdateCoordinator + consider_home + storage)
├── manifest.json        # Component metadata (domain, version, requirements)
├── config_flow.py       # Config, reconfigure, reauth, and options flows
├── const.py             # Domain constants and default values
├── device_tracker.py    # CoordinatorEntity + ScannerEntity per tracked device
├── router.py            # RouterClient — all HTTP logic (no Home Assistant dependency)
├── strings.json         # UI localization strings
└── translations/
    └── en.json          # English UI translations
```

```mermaid
flowchart LR
    subgraph FILES ["File Map"]
        RI[__init__.py] -->|creates| CO[coordinator.py]
        CO -->|wraps| RC[router.py]
        RC -->|login + fetch| ROUTER
        CO -->|provides data| DT[device_tracker.py]
        DT -->|creates| SE[ScannerEntity per MAC]
        CF[config_flow.py] -->|validates via| RC
    end
```

## Testing

Unit tests run offline with mocked HTTP responses; integration tests hit a real router and require credentials:

```bash
# Run offline unit tests
python -m pytest tests/test_router_unit.py -v

# Set up for live integration tests
cp .env.example .env   # edit with your router credentials
source venv/bin/activate

# Run all tests (unit + live router integration)
python -m pytest tests/ -v
```

Tests verify:
- Login succeeds with correct credentials
- Login fails with incorrect credentials
- Connected devices return at least one MAC
- MAC addresses match valid format
- DHCP hostname MACs are a subset of connected device MACs

## Uninstall

1. **Delete the configuration:** Open the [integrations page](https://my.home-assistant.io/redirect/integration/?domain=mitrastar_gpt_2742), click the 3-dot menu (⋮), and select **Delete**
2. **Remove the integration files:**
   - If installed via **HACS**, use the HACS dashboard to remove
   - Otherwise, delete `custom_components/mitrastar_gpt_2742/`
3. **Restart** Home Assistant

## Support

- [Open an issue](https://github.com/HugoxSaraiva/MitraStar_GPT-2742_HA/issues)

## License

GNU General Public License v3.0

## Acknowledgments

- [joseska/MitraStar_GPT-2541GNAC_HA](https://github.com/joseska/MitraStar_GPT-2541GNAC_HA) — original implementation that this integration is based on

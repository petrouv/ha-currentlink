"""Asynchronous HTTP client for TP-Link PG2400P adapters."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from dataclasses import replace
from types import TracebackType
from typing import Any

import aiohttp

from .const import DEFAULT_TIMEOUT, RATE_SCALE, ZERO_MAC
from .errors import (
    AuthenticationError,
    ConnectionTimeoutError,
    PG2400PConnectionError,
    ResponseFormatError,
    TokenExpiredError,
)
from .models import (
    COMPATIBILITY_MODE_MAP,
    COMPATIBILITY_MODE_REVERSE_MAP,
    PHY_MODE_MAP,
    PHY_MODE_REVERSE_MAP,
    QOS_MODE_MAP,
    QOS_MODE_REVERSE_MAP,
    DeviceInfo,
    PeerLink,
    PollResult,
    PortStatus,
    PowerlineSettings,
    RebootSchedule,
    TelemetrySnapshot,
    adapter_rebooted,
    continue_uptime,
    decode_telemetry_snapshot,
    uptime_from_known_boot,
)
from .protocol import (
    ERROR_INVALID_PASSWORD,
    ERROR_OUT_OF_MEMORY,
    ERROR_SESSION_REJECTED,
    ERROR_SESSION_WARMUP,
    ERROR_SUCCESS,
    ERROR_TOKEN_INVALID,
    compute_password_hash,
    parse_response,
)

_LOGGER = logging.getLogger(__name__)

# TP-Link PG2400P protocol constants
LOGIN_PASSWORD_KEY = "TPLINK.GENERAL.LOGIN_PASSWORD"
LOGOUT_COMMAND = "logout"

# Device identification keys
PRODUCT_KEY = "SYSTEM.PRODUCTION.HW_PRODUCT"
HARDWARE_REVISION_KEY = "SYSTEM.PRODUCTION.HW_REVISION"
FIRMWARE_VERSION_KEY = "SYSTEM.GENERAL.FW_VERSION"
LOCAL_MAC_KEY = "SYSTEM.PRODUCTION.MAC_ADDR"
DEVICE_NAME_KEY = "NODE.GENERAL.DEVICE_NAME"
DOMAIN_NAME_KEY = "NODE.GENERAL.DOMAIN_NAME"
IP_ADDRESS_KEY = "TCPIP.IPV4.IP_ADDRESS"

# Peer topology keys
PEER_MACS_KEY = "DIDMNG.GENERAL.MACS"
PEER_RX_RATE_KEY = "DIDMNG.GENERAL.RX_BPS"
PEER_TX_RATE_KEY = "DIDMNG.GENERAL.TX_BPS"

# Control keys
LED_ENABLE_KEY = "TPLINK.LEDSCHEDULE.LED_ENABLE"
REBOOT_KEY = "SYSTEM.GENERAL.HW_RESET"
REBOOT_SCHEDULE_KEYS = (
    "TPLINK.REBOOTSCHEDULE.ENABLE",
    "TPLINK.REBOOTSCHEDULE.REPEAT",
    "TPLINK.REBOOTSCHEDULE.HOUR",
    "TPLINK.REBOOTSCHEDULE.MINUTE",
    "TPLINK.REBOOTSCHEDULE.WEEKDAY",
    "TPLINK.REBOOTSCHEDULE.MONTHDAY",
)
NTP_STATUS_KEY = "NTP.GENERAL.STATUS"

# Static radio configuration keys
PHY_MODE_KEY = "PHYMNG.GENERAL.RUNNING_PHYMODE_ID"
AUTOMATIC_COMPATIBILITY_KEY = "INTERFMITIGATION.XDSL.ENABLED"

# G.hn Wave-2 telemetry keys whose values change between polls, in two tiers.
# The adapter restarts after a fixed number of HTTP requests (firmware 1.1.0), so
# every poll reads only the fast tier; the slow tier is read about once an hour
# and right after the adapter reboots (see PG2400PClient.poll).
FAST_TELEMETRY_KEYS: tuple[str, ...] = (
    "FLOWMONITOR.INFO.XPUT_INDICATOR",
    "QOS.STATS.G9962",
    "MASTERSELECTION.STATS.INFO",
)
SLOW_TELEMETRY_KEYS: tuple[str, ...] = (
    "DIDMNG.GENERAL.AVG_ATTENUATION",
    "DIDMNG.GENERAL.WIRE_LENGTH",
    "QOS.STATS.INFO",
    "QOS.STATS.RX_LLC_ERRORS",
    "QOS.STATS.CHANNEL_INFO",
    "ETHIFDRIVER.STATS.INFO",
)
# Every telemetry value key (both tiers).
TELEMETRY_VALUE_KEYS: tuple[str, ...] = (
    "DIDMNG.GENERAL.AVG_ATTENUATION",
    "DIDMNG.GENERAL.WIRE_LENGTH",
    "FLOWMONITOR.INFO.XPUT_INDICATOR",
    "QOS.STATS.INFO",
    "QOS.STATS.G9962",
    "QOS.STATS.RX_LLC_ERRORS",
    "QOS.STATS.CHANNEL_INFO",
    "ETHIFDRIVER.STATS.INFO",
    "MASTERSELECTION.STATS.INFO",
)
# Peer keys, read on every poll. The adapter's own MAC (SYSTEM.PRODUCTION.MAC_ADDR)
# is not among them: the caller passes the one cached with the device info.
PEER_KEYS: tuple[str, ...] = (PEER_MACS_KEY, PEER_RX_RATE_KEY, PEER_TX_RATE_KEY)

# Telemetry that every poll reads whatever entities are enabled: it is cheap and
# the master-loss counter is not worth a decision.
ALWAYS_READ_KEYS: frozenset[str] = frozenset({"MASTERSELECTION.STATS.INFO"})
# Pseudo key for the Ethernet port speeds (a POST, read with the slow tier).
PORT_STATUS_FETCH = "port_status"
# Pseudo key for the reboot schedule (one GET, read with the slow tier).
REBOOT_SCHEDULE_FETCH = "reboot_schedule"

_G9962 = "QOS.STATS.G9962"
_QOS_INFO = "QOS.STATS.INFO"
_G9962_GROUP = frozenset({_G9962})

# What each entity needs from the adapter, by entity description key. The
# coordinator reads only the union over the enabled entities (their context);
# an entity that is disabled in Home Assistant costs no requests. Peer entities
# and the plc_link / active_peers entities need only the peer keys, which are
# read on every poll. Uptime also needs G9962: its counters are what reveals a
# reboot between two readings of the uptime itself.
ENTITY_FETCH_KEYS: dict[str, frozenset[str]] = {
    "reboot_schedule": frozenset({REBOOT_SCHEDULE_FETCH}),
    "reboot_time": frozenset({REBOOT_SCHEDULE_FETCH}),
    "port1_speed": frozenset({PORT_STATUS_FETCH}),
    "port2_speed": frozenset({PORT_STATUS_FETCH}),
    "uptime": frozenset({_QOS_INFO, _G9962}),
    "attenuation": frozenset({"DIDMNG.GENERAL.AVG_ATTENUATION"}),
    "wire_length": frozenset({"DIDMNG.GENERAL.WIRE_LENGTH"}),
    "throughput": frozenset({"FLOWMONITOR.INFO.XPUT_INDICATOR"}),
    "retransmission_rate": _G9962_GROUP,
    "receive_bler": _G9962_GROUP,
    "throughput_tx": _G9962_GROUP,
    "throughput_rx": _G9962_GROUP,
    "bytes_tx": _G9962_GROUP,
    "bytes_rx": _G9962_GROUP,
    "pkts_tx": _G9962_GROUP,
    "pkts_rx": _G9962_GROUP,
    "blocks_tx": _G9962_GROUP,
    "blocks_rx": _G9962_GROUP,
    "blocks_rtx": _G9962_GROUP,
    "blocks_error_rx": _G9962_GROUP,
    "channel_adaptations": frozenset({"QOS.STATS.CHANNEL_INFO"}),
    "ethernet_errors": frozenset({"ETHIFDRIVER.STATS.INFO"}),
    "qos_discarded_pkts": frozenset({_QOS_INFO}),
    "llc_errors": frozenset({"QOS.STATS.RX_LLC_ERRORS"}),
}


def wanted_fetch_keys(contexts: Iterable[object]) -> frozenset[str] | None:
    """Return the adapter keys needed by the entity contexts, or None for "everything".

    Contexts are entity description keys. With no contexts (first refresh, before
    any entity exists) nothing is known to be unneeded, so everything is read.
    """
    entity_keys = {c for c in contexts if isinstance(c, str)}
    if not entity_keys:
        return None
    wanted: set[str] = set()
    for entity_key in entity_keys:
        wanted |= ENTITY_FETCH_KEYS.get(entity_key, frozenset())
    return frozenset(wanted)


def _wants(wanted: Collection[str] | None, key: str) -> bool:
    """Return True if the telemetry key is to be read for the wanted set (None: all)."""
    return wanted is None or key in wanted or key in ALWAYS_READ_KEYS


# Column names for the counter series above. They are firmware constants, so the
# client reads them once and again only after an adapter reboot or on request.
TELEMETRY_DESC_KEYS: tuple[str, ...] = (
    "QOS.STATS.G9962_DESC",
    "QOS.STATS.RX_LLC_ERRORS_DESC",
    "QOS.STATS.CHANNEL_INFO_DESC",
    "ETHIFDRIVER.STATS.INFO_DESC",
)

# All telemetry keys the integration decodes.
TELEMETRY_KEYS: tuple[str, ...] = TELEMETRY_VALUE_KEYS + TELEMETRY_DESC_KEYS
_TELEMETRY_KEY_SET: frozenset[str] = frozenset(TELEMETRY_KEYS)

# --- Reply buffer of the adapter's web server ---
# Firmware 1.1.0 Build 20250710 builds the whole reply to a multi-key GET in a
# buffer of roughly 512 bytes. A live probe (23.11.2026) got complete replies up
# to 522 B; a 543 B reply came back as ERROR=009 with one key dropped, and a
# 525 B reply rebooted the adapter. Keys are therefore batched so that the
# worst-case reply stays well below that.
REPLY_HEADER_BYTES = 11  # "ERROR=000\r\n"
MAX_BATCH_REPLY_BYTES = 450
NUMBER_FIELD_BYTES = 12  # sign, up to 10 digits of a 32-bit value, separator
MAC_FIELD_BYTES = 18  # "aa:bb:cc:dd:ee:ff" and separator
# Extra entries allowed in per-device lists for nodes that join between polls.
PER_DID_HEADROOM = 4

# Firmware counter series with a fixed number of columns (see the *_DESC keys).
FIXED_FIELD_COUNTS: dict[str, int] = {
    "FLOWMONITOR.INFO.XPUT_INDICATOR": 1,
    "QOS.STATS.INFO": 21,
    "QOS.STATS.G9962": 23,
    "QOS.STATS.RX_LLC_ERRORS": 2,
    "QOS.STATS.CHANNEL_INFO": 10,
    "ETHIFDRIVER.STATS.INFO": 16,
    "MASTERSELECTION.STATS.INFO": 3,
    LOCAL_MAC_KEY: 1,
}

# Lists with one entry per G.hn device ID: they all have the network's length.
# Such a key is sized from the longest length seen so far (the list is short
# right after an adapter reboot and grows back), and it is batched only while the
# network is not growing: once any list grows (network forming, nodes joining),
# all of them are read alone until each has read the same length on two polls in
# a row. A dropped connection during a batch, which is how an overflow reboot
# looks from here, sends all of them back to single reads too.
PER_DID_KEYS: frozenset[str] = frozenset(
    {
        "DIDMNG.GENERAL.AVG_ATTENUATION",
        "DIDMNG.GENERAL.WIRE_LENGTH",
        PEER_MACS_KEY,
        PEER_RX_RATE_KEY,
        PEER_TX_RATE_KEY,
    }
)

_MAC_VALUE_KEYS: frozenset[str] = frozenset({LOCAL_MAC_KEY, PEER_MACS_KEY})


def plan_batches(
    keys: Sequence[str],
    line_bytes: Mapping[str, int | None],
    budget: int = MAX_BATCH_REPLY_BYTES - REPLY_HEADER_BYTES,
) -> list[list[str]]:
    """Group keys into GETs whose worst-case reply lines fit the budget.

    line_bytes gives each key's worst-case "KEY=VALUE\r\n" size; None means
    unknown, and such a key is read on its own. First-fit decreasing; keys keep
    their original order inside a batch.
    """
    order = {key: idx for idx, key in enumerate(keys)}
    batches: list[list[str]] = []
    room: list[int] = []
    sized = sorted(
        (key for key in keys if line_bytes.get(key) is not None),
        key=lambda key: -(line_bytes[key] or 0),
    )
    for key in sized:
        size = line_bytes[key] or 0
        for idx, free in enumerate(room):
            if size <= free:
                batches[idx].append(key)
                room[idx] -= size
                break
        else:
            batches.append([key])
            room.append(budget - size)
    batches.extend([key] for key in keys if line_bytes.get(key) is None)
    for batch in batches:
        batch.sort(key=order.__getitem__)
    return batches


def parse_peers(values: Mapping[str, str], local_mac: str) -> list[PeerLink]:
    """Build the peer list from the DIDMNG.GENERAL.* values, skipping zero and own MAC."""
    local_mac = local_mac.lower()
    macs = [m.strip().lower() for m in values[PEER_MACS_KEY].split(",") if m.strip()]
    try:
        rx_rates = [int(r.strip()) for r in values[PEER_RX_RATE_KEY].split(",") if r.strip()]
        tx_rates = [int(r.strip()) for r in values[PEER_TX_RATE_KEY].split(",") if r.strip()]
    except ValueError as exc:
        raise ResponseFormatError("Peer rate array contains non-integer values") from exc

    if not (len(macs) == len(rx_rates) == len(tx_rates)):
        raise ResponseFormatError("Peer MAC, RX and TX rate arrays have unequal lengths")

    peers: list[PeerLink] = []
    for mac, rx_raw, tx_raw in zip(macs, rx_rates, tx_rates, strict=True):
        if mac in (ZERO_MAC, local_mac):
            continue
        peers.append(
            PeerLink(
                peer_mac=mac,
                rx_rate_mbps=rx_raw // RATE_SCALE,
                tx_rate_mbps=tx_raw // RATE_SCALE,
                rx_raw=rx_raw,
                tx_raw=tx_raw,
                active=True,
            )
        )
    return peers


_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:143.0) Gecko/20100101 Firefox/143.0"
)

_PREFLIGHT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "User-Agent": _BROWSER_USER_AGENT,
}


def _ajax_headers(host: str) -> dict[str, str]:
    """Construct HTTP headers for browser AJAX requests."""
    return {
        "Accept": "text/plain, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.5",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": _BROWSER_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
        "Origin": f"http://{host}",
        "Referer": f"http://{host}/",
    }


def _normalize_host(host: str) -> str:
    """Validate and sanitize hostname or IP address."""
    cleaned = host.strip()
    if not cleaned:
        raise ValueError("host must not be empty")
    if "://" in cleaned or any(ch in cleaned for ch in ("/", "?", "#")):
        raise ValueError("host must not include scheme, path, query, or fragment")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("host must not contain whitespace")
    return cleaned


class PG2400PClient:
    """Asynchronous client for communicating with TP-Link PG2400P adapter."""

    def __init__(
        self,
        host: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Initialize client.

        Args:
            host: IP address or DNS hostname of adapter (e.g. '192.0.2.10').
            password: Administrator web interface password.
            session: External aiohttp ClientSession (e.g. from Home Assistant) or None.
            timeout: Operation timeout in seconds.
        """
        self.host = _normalize_host(host)
        self.password = password
        self.timeout = timeout
        self._session = session
        self._owns_session = session is None
        self._token: str | None = None
        self._lock = asyncio.Lock()
        # HTTP requests sent to the adapter (GET and POST, login and logout
        # included). The adapter restarts after a fixed number of them.
        self.requests_made = 0
        self._telemetry_descriptions: dict[str, str] | None = None
        self._last_telemetry: TelemetrySnapshot | None = None
        # Boot moment remembered across restarts of Home Assistant (first snapshot only).
        self._known_boot: float | None = None
        self._known_counters: dict[str, float] | None = None
        # Last raw values of the slow tier and when each was read; they are
        # carried into every poll that does not read that tier.
        self._slow_values: dict[str, str] = {}
        self._slow_primed = False
        self._slow_read_at: dict[str, float] = {}
        # Number of comma-separated fields last seen per key, for batch sizing.
        # Longest field count seen per key, and for per-device lists whether the
        # last read did not grow compared with the one before it.
        self._field_counts: dict[str, int] = {}
        self._last_did_counts: dict[str, int] = {}
        self._did_count_settled: set[str] = set()

    @property
    def authenticated(self) -> bool:
        """Return True if session token has been acquired and stored."""
        return self._token is not None

    async def _get_session(self) -> aiohttp.ClientSession:
        """Return existing or create internal aiohttp session."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            )
            self._owns_session = True
        return self._session

    async def __aenter__(self) -> PG2400PClient:
        """Enter asynchronous context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit asynchronous context manager and release resources."""
        await self.close()

    async def close(self) -> None:
        """End active adapter session and close session if owned by client."""
        try:
            if self._token is not None:
                await self.logout()
        except Exception as exc:
            _LOGGER.debug("Error logging out during client close on %s: %s", self.host, exc)
        finally:
            if self._owns_session and self._session is not None and not self._session.closed:
                await self._session.close()

    # --- Authentication and session token handling ---

    async def login(self) -> str:
        """Public login: acquire lock and obtain session token."""
        async with self._lock:
            return await self._do_login()

    async def _do_login(self) -> str:
        """Internal login without acquiring self._lock (must be called with lock held)."""
        session = await self._get_session()
        base_url = f"http://{self.host}/"

        # 1. Preflight GET /
        await self._raw_get(session, base_url, headers=_PREFLIGHT_HEADERS, expect_payload=False)

        # 2. Login POST / with password hash
        body = {LOGIN_PASSWORD_KEY: compute_password_hash(self.password)}
        headers = _ajax_headers(self.host)
        status, values = await self._raw_post(session, base_url, data=body, headers=headers)

        # 3. Session warmup retry on ERROR=004
        if status == ERROR_SESSION_WARMUP:
            _LOGGER.debug(
                "Device %s returned ERROR=004 on initial login, retrying warmup...",
                self.host,
            )
            await self._raw_get(session, base_url, headers=_PREFLIGHT_HEADERS, expect_payload=False)
            status, values = await self._raw_post(session, base_url, data=body, headers=headers)

        # 4. Check response status
        if status == ERROR_INVALID_PASSWORD:
            attempts_raw = values.get("LOGIN_TIMES")
            attempts = int(attempts_raw) if attempts_raw and attempts_raw.isdigit() else None
            detail = f" (failed attempts: {attempts})" if attempts else ""
            raise AuthenticationError(
                f"Device {self.host} rejected password{detail}",
                login_attempts=attempts,
            )

        if status != ERROR_SUCCESS:
            raise ResponseFormatError(f"Login failed on {self.host} with error code {status}")

        token = values.get("TOKEN")
        if not token:
            raise ResponseFormatError(f"Login response on {self.host} missing TOKEN")

        self._token = token
        _LOGGER.debug("Successfully authenticated to %s with token", self.host)
        return token

    async def logout(self) -> None:
        """Terminate active session on adapter via COMMAND=logout."""
        async with self._lock:
            if self._token is None:
                return
            token = self._token
            self._token = None
            try:
                session = await self._get_session()
                base_url = f"http://{self.host}/"
                headers = _ajax_headers(self.host)
                await self._raw_post(
                    session,
                    base_url,
                    data={"COMMAND": LOGOUT_COMMAND},
                    params={"_t": token},
                    headers=headers,
                )
            except Exception as exc:
                _LOGGER.debug("Logout failed on %s: %s", self.host, exc)

    # --- Base requests and automatic re-authentication ---

    async def query(self, keys: list[str]) -> dict[str, str]:
        """Query key values via GET /?_t=<token>&KEY1=&KEY2=...

        The caller is responsible for keeping the reply small enough for the
        adapter's buffer (see plan_batches); large key sets go through
        query_batched().
        """
        if not keys:
            return {}
        _, values = await self._query_with_status(keys, accept=(ERROR_SUCCESS,))
        self._raise_on_missing(keys, values)
        return values

    async def query_batched(self, keys: Sequence[str]) -> dict[str, str]:
        """Read keys in as few GETs as the adapter's reply buffer safely allows.

        Keys are grouped by worst-case reply size (plan_batches). If the adapter
        still answers ERROR=009, the keys it dropped are re-read one by one (all
        keys of the batch if it dropped none).
        """
        keys = list(dict.fromkeys(keys))
        line_bytes = {key: self._worst_case_line_bytes(key) for key in keys}
        values: dict[str, str] = {}
        for batch in plan_batches(keys, line_bytes):
            if len(batch) == 1:
                got = await self.query(batch)
            else:
                got = await self._query_batch(batch)
            self._learn_field_counts(got)
            values.update(got)
        return values

    async def _query_batch(self, batch: list[str]) -> dict[str, str]:
        """GET a multi-key batch; recover from ERROR=009 with single-key reads."""
        try:
            status, got = await self._query_with_status(
                batch, accept=(ERROR_SUCCESS, ERROR_OUT_OF_MEMORY)
            )
        except PG2400PConnectionError:
            # An oversized reply reboots the adapter, which looks like a timeout
            # or reset here. Do not trust the per-device list sizes any more.
            self._did_count_settled.clear()
            self._last_did_counts.clear()
            raise
        if status != ERROR_OUT_OF_MEMORY:
            self._raise_on_missing(batch, got)
            return {key: got[key] for key in batch}
        reread = [key for key in batch if key not in got] or list(batch)
        _LOGGER.warning(
            "Reply from %s did not fit the adapter buffer (ERROR=009), "
            "re-reading %d key(s) one by one: %s",
            self.host,
            len(reread),
            ", ".join(reread),
        )
        for key in reread:
            got.update(await self.query([key]))
        return {key: got[key] for key in batch}

    def _learn_field_counts(self, values: Mapping[str, str]) -> None:
        """Remember field counts: the maximum seen, and per-device list growth."""
        grew = False
        for key, value in values.items():
            count = value.count(",") + 1
            self._field_counts[key] = max(self._field_counts.get(key, 0), count)
            if key not in PER_DID_KEYS:
                continue
            last = self._last_did_counts.get(key)
            if last is not None and count <= last:
                self._did_count_settled.add(key)
            else:
                self._did_count_settled.discard(key)
                grew = grew or last is not None
            self._last_did_counts[key] = count
        if grew:
            # All per-device lists have the network's length: one grew, all did.
            self._did_count_settled.clear()

    def _worst_case_line_bytes(self, key: str) -> int | None:
        """Worst-case size of the "KEY=VALUE\r\n" reply line, or None if unknown."""
        field_bytes = MAC_FIELD_BYTES if key in _MAC_VALUE_KEYS else NUMBER_FIELD_BYTES
        seen = self._field_counts.get(key)
        if key in PER_DID_KEYS:
            if seen is None or key not in self._did_count_settled:
                return None
            fields = seen + PER_DID_HEADROOM
        elif key in FIXED_FIELD_COUNTS:
            fields = max(FIXED_FIELD_COUNTS[key], seen or 0)
        else:
            return None
        # key, "=", fields with separators (the last one has none), CRLF
        return len(key) + 1 + fields * field_bytes - 1 + 2

    async def _query_with_status(
        self, keys: Sequence[str], *, accept: tuple[str, ...]
    ) -> tuple[str, dict[str, str]]:
        """GET the keys and return the device status with whatever values came back."""
        async with self._lock:
            session = await self._get_session()
            base_url = f"http://{self.host}/"
            headers = _ajax_headers(self.host)

            async def _run_query(token: str) -> tuple[str, dict[str, str]]:
                params = [("_t", token)] + [(k, "") for k in keys]
                return await self._raw_get(session, base_url, params=params, headers=headers)

            return await self._execute_with_reauth(_run_query, accept=accept)

    def _raise_on_missing(self, keys: Sequence[str], values: Mapping[str, str]) -> None:
        missing = [k for k in keys if k not in values]
        if missing:
            raise ResponseFormatError(
                f"Device {self.host} omitted requested key(s): {', '.join(missing)}"
            )

    async def post(self, body: dict[str, str] | str) -> dict[str, str]:
        """Send form POST request to /?_t=<token>."""
        async with self._lock:
            session = await self._get_session()
            base_url = f"http://{self.host}/"
            headers = _ajax_headers(self.host)

            async def _run_post(token: str) -> tuple[str, dict[str, str]]:
                params = {"_t": token}
                return await self._raw_post(
                    session,
                    base_url,
                    data=body,
                    params=params,
                    headers=headers,
                )

            _, values = await self._execute_with_reauth(_run_post)
            return values

    async def _execute_with_reauth(
        self,
        operation: Callable[[str], Coroutine[Any, Any, tuple[str, dict[str, str]]]],
        *,
        accept: tuple[str, ...] = (ERROR_SUCCESS,),
    ) -> tuple[str, dict[str, str]]:
        """Execute operation, logging in or re-authenticating if required.

        Returns the device status and values; any status not in accept raises.
        Must be called with self._lock held.
        """
        if self._token is None:
            await self._do_login()

        assert self._token is not None
        status, values = await operation(self._token)

        # On expired token (ERROR=004), retry login exactly once
        if status == ERROR_TOKEN_INVALID:
            _LOGGER.debug("Token expired on %s (ERROR=004), re-authenticating...", self.host)
            await self._do_login()
            assert self._token is not None
            status, values = await operation(self._token)
            if status == ERROR_TOKEN_INVALID:
                raise TokenExpiredError(f"Session token expired on {self.host} and relogin failed")

        if status not in accept:
            if status == ERROR_SESSION_REJECTED:
                # Another login (web interface, a script) took the adapter's session over:
                # a token that gets this answer stays useless, so log in again on the next call.
                self._token = None
            raise ResponseFormatError(f"Operation failed on {self.host} with device error {status}")

        return status, values

    # --- Low-level HTTP handlers ---

    async def _raw_get(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        params: list[tuple[str, str]] | None = None,
        headers: dict[str, str] | None = None,
        expect_payload: bool = True,
    ) -> tuple[str, dict[str, str]]:
        """Low-level GET request with network exception handling."""
        self.requests_made += 1
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with session.get(url, params=params, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    raise PG2400PConnectionError(f"HTTP {resp.status} from {url}")
                text = await resp.text()
                if not expect_payload or headers == _PREFLIGHT_HEADERS:
                    return ERROR_SUCCESS, {}
                return parse_response(text)
        except TimeoutError as exc:
            raise ConnectionTimeoutError(f"Timeout communicating with {self.host}") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise PG2400PConnectionError(
                f"Network error communicating with {self.host}: {exc}"
            ) from exc

    async def _raw_post(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        data: dict[str, str] | str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[str, dict[str, str]]:
        """Low-level POST request with network exception handling."""
        self.requests_made += 1
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with session.post(
                url, data=data, params=params, headers=headers, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    raise PG2400PConnectionError(f"HTTP {resp.status} from {url}")
                text = await resp.text()
                return parse_response(text)
        except TimeoutError as exc:
            raise ConnectionTimeoutError(f"Timeout communicating with {self.host}") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise PG2400PConnectionError(
                f"Network error communicating with {self.host}: {exc}"
            ) from exc

    # --- High-level domain methods ---

    async def get_device_info(self) -> DeviceInfo:
        """Fetch device identification and hardware parameters."""
        keys = [
            PRODUCT_KEY,
            HARDWARE_REVISION_KEY,
            FIRMWARE_VERSION_KEY,
            LOCAL_MAC_KEY,
            DEVICE_NAME_KEY,
            DOMAIN_NAME_KEY,
        ]
        values = await self.query(keys)
        return DeviceInfo(
            model=values[PRODUCT_KEY],
            hw_revision=values[HARDWARE_REVISION_KEY],
            fw_version=values[FIRMWARE_VERSION_KEY],
            mac_address=values[LOCAL_MAC_KEY].lower(),
            device_name=values[DEVICE_NAME_KEY],
            domain_name=values[DOMAIN_NAME_KEY],
            ip_address=self.host,
        )

    async def get_peers(self, local_mac: str | None = None) -> list[PeerLink]:
        """Fetch remote peer links, excluding fictitious zero and local MAC.

        local_mac is the adapter's own MAC; if omitted it is read from the adapter.
        """
        keys = [*PEER_KEYS] if local_mac else [LOCAL_MAC_KEY, *PEER_KEYS]
        values = await self.query_batched(keys)
        return parse_peers(values, local_mac or values[LOCAL_MAC_KEY])

    async def get_telemetry(self) -> TelemetrySnapshot:
        """Fetch all G.hn Wave-2 telemetry fields (both tiers) and decode them."""
        _, snapshot, _ = await self._poll(peer_keys=False, slow=True)
        return snapshot

    async def poll(
        self,
        *,
        local_mac: str,
        slow: bool = False,
        wanted: Collection[str] | None = None,
    ) -> PollResult:
        """One regular poll: peers and telemetry from as few GETs as possible.

        Every poll reads the peer keys and the fast telemetry tier in one batched
        read. The slow tier is added when slow is set, on the first poll, and
        in the same poll in which a reboot is detected; otherwise its last values
        are carried over and uptime is extrapolated from the last reading.

        wanted limits the optional telemetry keys to those some enabled entity
        needs (see wanted_fetch_keys); None reads all of them. Peers and the
        master-loss counter are always read.
        """
        values, snapshot, rebooted = await self._poll(peer_keys=True, slow=slow, wanted=wanted)
        return PollResult(
            peers=parse_peers(values, local_mac),
            telemetry=snapshot,
            rebooted=rebooted,
        )

    async def _poll(
        self,
        *,
        peer_keys: bool,
        slow: bool,
        wanted: Collection[str] | None = None,
    ) -> tuple[dict[str, str], TelemetrySnapshot, bool]:
        """Read keys, decode telemetry and detect a reboot; commit state on success.

        Returns the raw values read (including slow ones if they were read), the
        snapshot and whether the adapter rebooted since the previous snapshot.
        """
        last = self._last_telemetry
        read_slow = slow or not self._slow_primed
        slow_keys = [k for k in SLOW_TELEMETRY_KEYS if _wants(wanted, k)]
        want_now = {k for k in FAST_TELEMETRY_KEYS if _wants(wanted, k)}
        if read_slow:
            want_now |= set(slow_keys)
        keys = [k for k in TELEMETRY_VALUE_KEYS if k in want_now]
        if peer_keys:
            keys = [*PEER_KEYS, *keys]
        values = await self.query_batched(keys)

        slow_values = dict(self._slow_values)
        slow_read_at = dict(self._slow_read_at)
        if read_slow:
            now = time.time()
            for key in slow_keys:
                slow_values[key] = values[key]
                slow_read_at[key] = now

        needed = [d for d in TELEMETRY_DESC_KEYS if _wants(wanted, d.removesuffix("_DESC"))]
        descriptions = self._telemetry_descriptions
        snapshot = self._decode(values, slow_values, slow_read_at, descriptions or {}, last)
        rebooted = (
            descriptions is not None and last is not None and adapter_rebooted(last, snapshot)
        )
        if rebooted:
            _LOGGER.debug("Adapter %s rebooted, re-reading slow keys and descriptions", self.host)
            if not read_slow:
                extra = await self.query_batched(slow_keys)
                values.update(extra)
                now = time.time()
                slow_values = dict(extra)
                slow_read_at = dict.fromkeys(slow_keys, now)
                read_slow = True
            descriptions = None
        missing = needed if descriptions is None else [d for d in needed if d not in descriptions]
        if descriptions is None or missing:
            fetched = await self._query_each(tuple(missing))
            descriptions = {**(descriptions or {}), **fetched}
            snapshot = self._decode(values, slow_values, slow_read_at, descriptions, last)

        self._telemetry_descriptions = descriptions
        self._slow_values = slow_values
        self._slow_read_at = slow_read_at
        self._slow_primed = self._slow_primed or read_slow
        self._last_telemetry = snapshot
        self._known_boot = None
        self._known_counters = None
        return values, snapshot, rebooted

    def _decode(
        self,
        values: Mapping[str, str],
        slow_values: Mapping[str, str],
        slow_read_at: Mapping[str, float],
        descriptions: Mapping[str, str],
        last: TelemetrySnapshot | None,
    ) -> TelemetrySnapshot:
        """Build a snapshot from fresh values, the carried slow tier and descriptions."""
        fresh = {k: v for k, v in values.items() if k in _TELEMETRY_KEY_SET}
        merged = {**slow_values, **fresh, **descriptions}
        snapshot = decode_telemetry_snapshot(merged, host=self.host)
        # Slow keys are not stamped with the poll time unless they were read now.
        key_times = {k: t for k, t in slow_read_at.items() if k in slow_values}
        snapshot = replace(snapshot, key_times=key_times)
        uptime_key = "QOS.STATS.INFO"
        if uptime_key in values:
            if last is None and self._known_boot is not None:
                return uptime_from_known_boot(snapshot, self._known_boot, self._known_counters)
            return continue_uptime(last, snapshot)
        if last is not None and last.uptime_seconds is not None:
            # Uptime was not read: it kept growing at the pace of the clock, so
            # the boot moment (timestamp - uptime) stays where it was.
            advance = snapshot.timestamp - last.timestamp
            return replace(snapshot, uptime_seconds=last.uptime_seconds + advance)
        return snapshot

    def set_known_boot(
        self, boot_timestamp: float | None, counters: Mapping[str, float] | None = None
    ) -> None:
        """Give the boot moment and counters remembered from an earlier run (first snapshot)."""
        self._known_boot = boot_timestamp
        self._known_counters = dict(counters) if counters else None

    def invalidate_telemetry_descriptions(self) -> None:
        """Re-read telemetry column descriptions on the next poll()."""
        self._telemetry_descriptions = None

    async def _query_each(self, keys: tuple[str, ...]) -> dict[str, str]:
        """Query keys one request per key and return their values.

        Used for keys whose reply size is not bounded by a known field count.
        """
        fields: dict[str, str] = {}
        for key in keys:
            res = await self.query([key])
            fields[key] = res[key]
        return fields

    async def get_port_status(self) -> PortStatus:
        """Retrieve Ethernet port connection status and speeds."""
        res = await self.post({"COMMAND": "lan link speed"})
        try:
            p1 = int(res.get("PORT1", 0))
            p2 = int(res.get("PORT2", 0))
        except (ValueError, TypeError):
            p1, p2 = 0, 0
        return PortStatus.from_codes(p1, p2)

    async def get_led_state(self) -> bool | None:
        """Retrieve the current LED indicator state."""
        res = await self.query([LED_ENABLE_KEY])
        val = res.get(LED_ENABLE_KEY, "").strip().upper()
        if val in ("1", "ON", "TRUE", "YES"):
            return True
        if val in ("0", "OFF", "FALSE", "NO"):
            return False
        return None

    async def set_led(self, enabled: bool) -> bool:
        """Turn adapter LED status indicators on or off."""
        val = "YES" if enabled else "NO"
        res = await self.post({LED_ENABLE_KEY: val})
        return res.get("ERROR", ERROR_SUCCESS) == ERROR_SUCCESS

    async def get_reboot_schedule(self) -> RebootSchedule | None:
        """Read the scheduled-reboot settings and the NTP status in one GET.

        Returns None if the adapter does not answer with every schedule value.
        """
        res = await self.query([*REBOOT_SCHEDULE_KEYS, NTP_STATUS_KEY])
        try:
            enabled, repeat, hour, minute, weekday, monthday = (
                res[key].strip() for key in REBOOT_SCHEDULE_KEYS
            )
            return RebootSchedule(
                enabled=enabled.upper() in ("YES", "1", "ON", "TRUE"),
                repeat=int(repeat),
                hour=int(hour),
                minute=int(minute),
                weekday=int(weekday),
                monthday=int(monthday),
                ntp_status=res.get(NTP_STATUS_KEY, "").strip() or None,
            )
        except (KeyError, ValueError):
            return None

    async def set_reboot_schedule(
        self,
        current: RebootSchedule,
        *,
        enabled: bool | None = None,
        hour: int | None = None,
        minute: int | None = None,
    ) -> bool:
        """Change the scheduled reboot: the full set of schedule keys is written in one POST.

        Keys that are not given keep their current values (including the repeat mode).
        """
        new_hour = current.hour if hour is None else hour
        new_minute = current.minute if minute is None else minute
        if not (0 <= new_hour <= 23 and 0 <= new_minute <= 59):
            raise ValueError(f"Invalid reboot time: {new_hour:02d}:{new_minute:02d}")
        on = current.enabled if enabled is None else enabled
        body = dict(
            zip(
                REBOOT_SCHEDULE_KEYS,
                (
                    "YES" if on else "NO",
                    str(current.repeat),
                    str(new_hour),
                    str(new_minute),
                    str(current.weekday),
                    str(current.monthday),
                ),
                strict=True,
            )
        )
        res = await self.post(body)
        return res.get("ERROR", ERROR_SUCCESS) == ERROR_SUCCESS

    async def get_powerline_settings(self) -> PowerlineSettings:
        """Fetch static radio parameters and adapter profiles."""
        res_keys = await self.query([PHY_MODE_KEY, AUTOMATIC_COMPATIBILITY_KEY])
        raw_phy = res_keys.get(PHY_MODE_KEY, "").strip()
        raw_xdsl = res_keys.get(AUTOMATIC_COMPATIBILITY_KEY, "").strip()

        compat_res = await self.post({"COMMAND": "get compatibility mode"})
        raw_compat = compat_res.get("RESULT", "").strip()

        qos_res = await self.post({"COMMAND": "get qos"})
        raw_qos = qos_res.get("RESULT", "").strip()

        phy_mode = PHY_MODE_MAP.get(raw_phy, f"Unknown ({raw_phy})")
        compatibility_mode = COMPATIBILITY_MODE_MAP.get(raw_compat, f"Unknown ({raw_compat})")
        qos_mode = QOS_MODE_MAP.get(raw_qos, f"Unknown ({raw_qos})")
        xdsl_mitigation = raw_xdsl.upper() == "YES"

        return PowerlineSettings(
            phy_mode=phy_mode,
            compatibility_mode=compatibility_mode,
            qos_mode=qos_mode,
            xdsl_mitigation=xdsl_mitigation,
        )

    async def set_automatic_compatibility(self, enabled: bool) -> bool:
        """Turn automatic xDSL compatibility mitigation on or off."""
        val = "YES" if enabled else "NO"
        res = await self.post({AUTOMATIC_COMPATIBILITY_KEY: val})
        return res.get("ERROR", ERROR_SUCCESS) == ERROR_SUCCESS

    async def set_phy_mode(self, mode: str) -> bool:
        """Set radio PHY mode (MIMO / SISO)."""
        code = PHY_MODE_REVERSE_MAP.get(mode)
        if not code:
            raise ValueError(f"Unknown PHY mode: {mode}")
        res = await self.post({PHY_MODE_KEY: code})
        return res.get("ERROR", ERROR_SUCCESS) == ERROR_SUCCESS

    async def set_compatibility_mode(self, mode: str) -> bool:
        """Set VDSL compatibility profile."""
        code = COMPATIBILITY_MODE_REVERSE_MAP.get(mode)
        if not code:
            raise ValueError(f"Unknown VDSL compatibility mode: {mode}")
        res = await self.post({"COMMAND": f"set compatibility mode {code}"})
        return res.get("RESULT", "0") == "0"

    async def set_qos_mode(self, mode: str) -> bool:
        """Set QoS profile."""
        code = QOS_MODE_REVERSE_MAP.get(mode)
        if not code:
            raise ValueError(f"Unknown QoS mode: {mode}")
        res = await self.post({"COMMAND": f"set qos {code}"})
        return res.get("RESULT", "0") == "0"

    async def reboot(self) -> bool:
        """Reboot adapter via SYSTEM.GENERAL.HW_RESET=1.

        During reboot, the socket connection may sever abruptly; the client
        catches the connection error and returns True.
        """
        try:
            res = await self.post({REBOOT_KEY: "1"})
            return res.get("ERROR", ERROR_SUCCESS) == ERROR_SUCCESS
        except (ConnectionTimeoutError, PG2400PConnectionError):
            _LOGGER.info("Device %s severed connection on reboot as expected", self.host)
            return True


__all__ = [
    "AUTOMATIC_COMPATIBILITY_KEY",
    "DEFAULT_TIMEOUT",
    "DEVICE_NAME_KEY",
    "DOMAIN_NAME_KEY",
    "FIRMWARE_VERSION_KEY",
    "HARDWARE_REVISION_KEY",
    "IP_ADDRESS_KEY",
    "LED_ENABLE_KEY",
    "LOCAL_MAC_KEY",
    "LOGIN_PASSWORD_KEY",
    "LOGOUT_COMMAND",
    "MAX_BATCH_REPLY_BYTES",
    "ENTITY_FETCH_KEYS",
    "FAST_TELEMETRY_KEYS",
    "PEER_KEYS",
    "PEER_MACS_KEY",
    "PEER_RX_RATE_KEY",
    "PEER_TX_RATE_KEY",
    "PG2400PClient",
    "PHY_MODE_KEY",
    "PORT_STATUS_FETCH",
    "PRODUCT_KEY",
    "RATE_SCALE",
    "REBOOT_KEY",
    "SLOW_TELEMETRY_KEYS",
    "TELEMETRY_DESC_KEYS",
    "TELEMETRY_KEYS",
    "TELEMETRY_VALUE_KEYS",
    "ZERO_MAC",
    "parse_peers",
    "plan_batches",
    "wanted_fetch_keys",
]

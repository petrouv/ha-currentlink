"""Data models and state structures for TP-Link PG2400P."""

from __future__ import annotations

import contextlib
import logging
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import IntEnum
from typing import overload

from .const import RATE_SCALE, ZERO_MAC

_LOGGER = logging.getLogger(__name__)

MAX_UINT32: int = 1 << 32

# MSEC in QOS.STATS.INFO counts milliseconds since boot modulo one day: on
# firmware 1.1.0 it dropped to zero 86 400.0 ± 0.3 s after boot three times
# in a row with no reboot. Uptime is therefore carried across the wrap.
UPTIME_WRAP_SECONDS: float = 86_400.0
# Allowed gap between the uptime advance and HA wall-clock time over one poll:
# request latency, re-authentication and scheduling jitter.
UPTIME_TOLERANCE_SECONDS: float = 60.0
# Upper bound on how fast a block or packet counter grows (G.hn blocks,
# Ethernet frames), used to tell a counter reset from a 32-bit rollover.
_MAX_COUNTER_RATE_PER_SECOND: int = 5_000_000
_RESET_G9962_COUNTERS: tuple[str, ...] = ("PKTS_TX", "PKTS_RX", "BLOCKS_TX", "BLOCKS_RX")
G9962_KEY = "QOS.STATS.G9962"
ETHIFDRIVER_KEY = "ETHIFDRIVER.STATS.INFO"
_RESET_ETH_COUNTERS: tuple[str, ...] = (
    "ETHA Tx packets",
    "ETHA Rx packets",
    "ETHB Tx packets",
    "ETHB Rx packets",
)

PORT_SPEED_MAP: dict[int, str] = {
    0: "Disconnected",
    1: "10M Half",
    2: "10M Full",
    3: "100M Half",
    4: "100M Full",
    5: "1000M Half",
    6: "1000M Full",
}

PHY_MODE_MAP: dict[str, str] = {
    "7": "MIMO",
    "23": "SISO",
}

COMPATIBILITY_MODE_MAP: dict[str, str] = {
    "1": "Full Power",
    "2": "VDSL 17a",
    "3": "VDSL 35b",
}

QOS_MODE_MAP: dict[str, str] = {
    "1": "Fair",
    "2": "Gaming",
    "3": "Streaming",
    "4": "Voice",
}

PHY_MODE_REVERSE_MAP: dict[str, str] = {v: k for k, v in PHY_MODE_MAP.items()}
COMPATIBILITY_MODE_REVERSE_MAP: dict[str, str] = {v: k for k, v in COMPATIBILITY_MODE_MAP.items()}
QOS_MODE_REVERSE_MAP: dict[str, str] = {v: k for k, v in QOS_MODE_MAP.items()}


@dataclass(frozen=True, kw_only=True)
class PowerlineSettings:
    """Static radio parameters and adapter profiles."""

    phy_mode: str = "Unknown"
    compatibility_mode: str = "Unknown"
    qos_mode: str = "Unknown"
    xdsl_mitigation: bool = False


class PortSpeedCode(IntEnum):
    """Ethernet physical port speed codes."""

    DISCONNECTED = 0
    SPEED_10M_HALF = 1
    SPEED_10M_FULL = 2
    SPEED_100M_HALF = 3
    SPEED_100M_FULL = 4
    SPEED_1000M_HALF = 5
    SPEED_1000M_FULL = 6


@dataclass(frozen=True, kw_only=True)
class PortStatus:
    """Status of physical RJ45 Ethernet ports."""

    port1_code: int = 0
    port1_speed: str = "Disconnected"
    port2_code: int = 0
    port2_speed: str = "Disconnected"

    @classmethod
    def from_codes(cls, port1: int, port2: int) -> PortStatus:
        """Create PortStatus from firmware numeric status codes."""
        return cls(
            port1_code=port1,
            port1_speed=PORT_SPEED_MAP.get(port1, f"Unknown ({port1})"),
            port2_code=port2,
            port2_speed=PORT_SPEED_MAP.get(port2, f"Unknown ({port2})"),
        )


@dataclass(frozen=True, kw_only=True)
class DeviceInfo:
    """Identification and network parameters of TP-Link PG2400P adapter."""

    model: str = "PG2400P"
    hw_revision: str
    fw_version: str
    mac_address: str
    device_name: str
    domain_name: str
    ip_address: str
    lan_power_saving: bool = False
    traffic_power_saving: bool = False


@dataclass(frozen=True, kw_only=True)
class PeerLink:
    """Connection parameters for a remote Powerline peer."""

    peer_mac: str
    rx_rate_mbps: float | int
    tx_rate_mbps: float | int
    rx_raw: int = 0
    tx_raw: int = 0
    active: bool = True

    @property
    def rx_raw_bps(self) -> int:
        """Raw receive rate in BPS."""
        return self.rx_raw

    @property
    def tx_raw_bps(self) -> int:
        """Raw transmit rate in BPS."""
        return self.tx_raw


@dataclass(frozen=True, kw_only=True)
class TelemetrySnapshot:
    """Instantaneous snapshot of physical layer telemetry and G.hn counters."""

    timestamp: float
    uptime_seconds: float | None
    attenuation_db: float | None
    wire_length_m: int | None
    xput_indicator_mbps: int
    g9962_counters: dict[str, int]
    channel_adaptations: dict[str, int]
    eth_stats: dict[str, int]
    master_losses: int
    qos_discarded_pkts: int = 0
    llc_errors: dict[str, int] = field(default_factory=dict)
    raw_fields: dict[str, str] = field(default_factory=dict)
    # When each adapter key was actually read, for keys read less often than
    # every poll (the slow tier). A key that is not listed was read at timestamp.
    key_times: dict[str, float] = field(default_factory=dict)

    def read_time(self, key: str) -> float:
        """Return when the adapter key was last read from the adapter."""
        return self.key_times.get(key, self.timestamp)


@dataclass(frozen=True, kw_only=True)
class TelemetryInterval:
    """Calculated interval metrics across a polling period."""

    duration_seconds: float
    tx_bytes: int
    rx_bytes: int
    throughput_tx_mbps: float
    throughput_rx_mbps: float
    retransmission_rate_pct: float | None
    receive_bler_pct: float | None
    blocks_tx: int
    blocks_rx: int
    blocks_rtx: int
    blocks_error_rx: int
    g9962_deltas: dict[str, int] = field(default_factory=dict)
    master_losses_delta: int = 0
    # Span of the counters behind retransmission_rate_pct and receive_bler_pct.
    rate_window_seconds: float = 0.0


@dataclass(frozen=True, kw_only=True)
class RebootSchedule:
    """The adapter's own scheduled reboot (System, Reboot, Reboot Schedule)."""

    enabled: bool
    repeat: int  # 1 every day, 2 every week, 3 every month
    hour: int
    minute: int
    weekday: int  # Sunday 0 ... Saturday 6, used when repeat is 2
    monthday: int  # 1-28, used when repeat is 3
    ntp_status: str | None = None  # the schedule only fires if this is "Synchronized"


@dataclass(frozen=True, kw_only=True)
class PollResult:
    """What one regular poll read from the adapter."""

    peers: list[PeerLink]
    telemetry: TelemetrySnapshot
    # The adapter rebooted since the previous poll.
    rebooted: bool = False


@dataclass(frozen=True, kw_only=True)
class PG2400PData:
    """Aggregated adapter state for DataUpdateCoordinator."""

    device_info: DeviceInfo
    peers: list[PeerLink]
    port_status: PortStatus | None = None
    telemetry: TelemetrySnapshot
    telemetry_interval: TelemetryInterval | None = None
    led_enabled: bool | None = None
    settings: PowerlineSettings | None = None
    # HTTP requests this integration sent since the adapter's last (detected) boot.
    requests_since_boot: int | None = None
    reboot_schedule: RebootSchedule | None = None

    @property
    def plc_link_active(self) -> bool:
        """Indicator whether at least one remote peer connection is active."""
        return any(peer.active for peer in self.peers) if self.peers else False


def compute_counter_delta(curr_val: int, prev_val: int) -> int | None:
    """Calculate counter delta with 32-bit rollover handling.

    Args:
        curr_val: Current counter value.
        prev_val: Previous counter value.

    Returns:
        Counter delta or None if an invalid counter reset occurred.
    """
    if curr_val >= prev_val:
        return curr_val - prev_val
    # 32-bit rollover without reboot
    wrapped = curr_val + MAX_UINT32 - prev_val
    if wrapped < MAX_UINT32:
        return wrapped
    return None


def _counters_reset(prev: TelemetrySnapshot, curr: TelemetrySnapshot) -> bool:
    """Return True if a block or packet counter went back further than a rollover allows.

    A series is compared only if it was read again between the two snapshots;
    the time between those two reads, not between the snapshots, bounds how far
    a counter can have grown.
    """
    for before_map, after_map, keys, source in (
        (prev.g9962_counters, curr.g9962_counters, _RESET_G9962_COUNTERS, G9962_KEY),
        (prev.eth_stats, curr.eth_stats, _RESET_ETH_COUNTERS, ETHIFDRIVER_KEY),
    ):
        read_gap = curr.read_time(source) - prev.read_time(source)
        if read_gap <= 0 and source in curr.key_times:
            continue  # the same reading carried over: nothing new to compare
        # A rollover needs the old value within one interval's growth of 2^32. For long
        # gaps that bound reaches zero, so it is kept in the upper half of the range:
        # a counter that fell from the lower half was reset, whatever the interval.
        rollover_floor = max(
            MAX_UINT32 - _MAX_COUNTER_RATE_PER_SECOND * max(read_gap, 1.0),
            MAX_UINT32 // 2,
        )
        for key in keys:
            before = before_map.get(key)
            after = after_map.get(key)
            if before is not None and after is not None and after < before < rollover_floor:
                return True
    return False


def continue_uptime(prev: TelemetrySnapshot | None, curr: TelemetrySnapshot) -> TelemetrySnapshot:
    """Carry the uptime of curr across the firmware's one-day wrap.

    curr holds the raw firmware value (seconds since boot modulo one day);
    prev is the previous snapshot as returned by this function. If the
    adapter kept running, its uptime advanced by the wall-clock time between
    the snapshots plus whole days, and the result continues prev's uptime.
    If it rebooted (block or packet counters reset, or no whole number of
    wraps fits), the raw value is the uptime since the new boot and curr is
    returned unchanged.

    An adapter that was up for more than a day before the first snapshot is
    known only modulo one day.
    """
    if prev is None or prev.uptime_seconds is None or curr.uptime_seconds is None:
        return curr
    if _counters_reset(prev, curr):
        return curr

    elapsed = curr.timestamp - prev.timestamp
    step = curr.uptime_seconds - prev.uptime_seconds % UPTIME_WRAP_SECONDS
    wraps = max(0 if step >= 0 else 1, round((elapsed - step) / UPTIME_WRAP_SECONDS))
    advance = step + wraps * UPTIME_WRAP_SECONDS
    if advance < elapsed - UPTIME_TOLERANCE_SECONDS:
        return curr  # uptime fell behind the clock: a new boot
    if wraps and advance > elapsed + UPTIME_TOLERANCE_SECONDS:
        return curr  # uptime went back and no whole wrap fits: a new boot
    return replace(curr, uptime_seconds=prev.uptime_seconds + advance)


def remembered_counters(snapshot: TelemetrySnapshot) -> dict[str, float]:
    """Packet and block counters saved with a boot moment: they restart from zero at a boot."""
    return {
        key: float(snapshot.g9962_counters[key])
        for key in _RESET_G9962_COUNTERS
        if key in snapshot.g9962_counters
    }


def uptime_from_known_boot(
    snapshot: TelemetrySnapshot,
    boot_timestamp: float,
    counters: Mapping[str, float] | None = None,
) -> TelemetrySnapshot:
    """Restore whole days of uptime from a boot moment remembered earlier.

    The firmware reports uptime modulo one day, so right after Home Assistant starts, the
    uptime of an adapter that has been up for days is not known. If the remembered boot
    moment agrees with the raw value (it differs by whole days, within the tolerance), the
    remembered moment is still the current boot and gives the true uptime. Otherwise the
    adapter rebooted since it was saved and the snapshot is returned unchanged.

    A daily scheduled reboot lands on nearly the same time of day, so the moments of two
    consecutive boots can agree within the tolerance. The counters saved with the boot
    tell them apart: a counter below its saved value has restarted from zero.
    """
    raw = snapshot.uptime_seconds
    if raw is None:
        return snapshot
    if counters and any(
        key in snapshot.g9962_counters and snapshot.g9962_counters[key] < value
        for key, value in counters.items()
    ):
        return snapshot
    days = round((snapshot.timestamp - boot_timestamp - raw) / UPTIME_WRAP_SECONDS)
    if days < 0:
        return snapshot
    expected = raw + days * UPTIME_WRAP_SECONDS
    if abs(snapshot.timestamp - boot_timestamp - expected) > UPTIME_TOLERANCE_SECONDS:
        return snapshot
    return replace(snapshot, uptime_seconds=expected)


def adapter_rebooted(prev: TelemetrySnapshot, curr: TelemetrySnapshot) -> bool:
    """Return True if the adapter rebooted between two snapshots.

    Expects uptimes made continuous by continue_uptime(). While the adapter
    runs, its boot moment (timestamp - uptime) stays put; a reboot moves it
    forward. Uptime going backwards and block or packet counters resetting
    also count as a reboot.
    """
    if _counters_reset(prev, curr):
        return True
    if prev.uptime_seconds is None or curr.uptime_seconds is None:
        return False
    if curr.uptime_seconds < prev.uptime_seconds:
        return True
    prev_boot = prev.timestamp - prev.uptime_seconds
    curr_boot = curr.timestamp - curr.uptime_seconds
    return curr_boot - prev_boot > UPTIME_TOLERANCE_SECONDS


def compute_telemetry_interval(
    prev: TelemetrySnapshot,
    curr: TelemetrySnapshot,
) -> TelemetryInterval | None:
    """Calculate interval metrics between two consecutive telemetry snapshots.

    Resilient to adapter reboots and 32-bit hardware counter rollover
    on Xtensa SoC.

    Args:
        prev: Previous telemetry snapshot.
        curr: Current telemetry snapshot.

    Returns:
        TelemetryInterval with calculated throughput and BLER, or None
        on reset/reboot or non-positive duration.
    """
    # 1. Detect adapter reboot (boot moment moved, counters reset)
    if adapter_rebooted(prev, curr):
        _LOGGER.info(
            "Detected TP-Link PG2400P reboot (uptime %s s, was %s s). Resetting baseline.",
            curr.uptime_seconds,
            prev.uptime_seconds,
        )
        return None

    # G.9962 counters are read only while some enabled entity needs them.
    if not prev.g9962_counters or not curr.g9962_counters:
        return None

    # 2. Determine interval duration
    uptime_delta = (
        curr.uptime_seconds - prev.uptime_seconds
        if curr.uptime_seconds is not None and prev.uptime_seconds is not None
        else None
    )
    duration = (
        uptime_delta
        if uptime_delta is not None and 0.5 <= uptime_delta <= 3600.0
        else (curr.timestamp - prev.timestamp)
    )

    if duration <= 0:
        _LOGGER.debug("Telemetry interval <= 0 seconds. Skipping delta calculation.")
        return None

    # 3. Compute G.9962 counter deltas
    deltas: dict[str, int] = {}
    for key, curr_val in curr.g9962_counters.items():
        prev_val = prev.g9962_counters.get(key)
        if prev_val is None:
            continue
        d = compute_counter_delta(curr_val, prev_val)
        if d is None:
            _LOGGER.debug("Counter %s decreased without indication of reboot.", key)
            return None
        deltas[key] = d

    tx_bytes = deltas.get("Bytes_TX", 0)
    rx_bytes = deltas.get("Bytes_RX", 0)
    blocks_tx = deltas.get("BLOCKS_TX", 0)
    blocks_rx = deltas.get("BLOCKS_RX", 0)
    blocks_rtx = deltas.get("BLOCKS_RTX", 0)
    blocks_error_rx = deltas.get("BLOCKS_ERROR_RX", 0)

    # 4. Calculate payload throughput (Mbit/s)
    throughput_tx_mbps = (tx_bytes * 8.0) / (duration * 1_000_000.0)
    throughput_rx_mbps = (rx_bytes * 8.0) / (duration * 1_000_000.0)

    # 5. Calculate error and retransmission percentages
    retransmission_rate_pct = (blocks_rtx / blocks_tx * 100.0) if blocks_tx > 0 else 0.0
    receive_bler_pct = (blocks_error_rx / blocks_rx * 100.0) if blocks_rx > 0 else 0.0

    master_losses_delta = max(0, curr.master_losses - prev.master_losses)

    return TelemetryInterval(
        duration_seconds=round(duration, 4),
        tx_bytes=tx_bytes,
        rx_bytes=rx_bytes,
        throughput_tx_mbps=round(throughput_tx_mbps, 4),
        throughput_rx_mbps=round(throughput_rx_mbps, 4),
        retransmission_rate_pct=round(retransmission_rate_pct, 4),
        receive_bler_pct=round(receive_bler_pct, 4),
        blocks_tx=blocks_tx,
        blocks_rx=blocks_rx,
        blocks_rtx=blocks_rtx,
        blocks_error_rx=blocks_error_rx,
        g9962_deltas=deltas,
        master_losses_delta=master_losses_delta,
    )


def trim_rate_window(
    window: deque[TelemetrySnapshot], curr: TelemetrySnapshot, min_seconds: float
) -> None:
    """Append curr and drop snapshots that are no longer needed.

    The baseline is the newest snapshot that is at least min_seconds older than curr,
    or the oldest one if none is that old yet.
    """
    window.append(curr)
    while len(window) > 2 and curr.timestamp - window[1].timestamp >= min_seconds:
        window.popleft()


def window_error_rates(
    window: Sequence[TelemetrySnapshot],
) -> tuple[float | None, float | None, float] | None:
    """Retransmission and block-error rates from the first to the last snapshot.

    Returns (retransmission_pct, bler_pct, span_seconds), or None if the counters are
    missing, went backwards or the span is not positive.
    """
    if len(window) < 2:
        return None
    first, last = window[0], window[-1]
    span = last.timestamp - first.timestamp
    if span <= 0 or not first.g9962_counters or not last.g9962_counters:
        return None
    deltas: dict[str, int] = {}
    for key in ("BLOCKS_TX", "BLOCKS_RX", "BLOCKS_RTX", "BLOCKS_ERROR_RX"):
        before = first.g9962_counters.get(key)
        after = last.g9962_counters.get(key)
        if before is None or after is None:
            return None
        delta = compute_counter_delta(after, before)
        if delta is None:
            return None
        deltas[key] = delta
    blocks_tx, blocks_rx = deltas["BLOCKS_TX"], deltas["BLOCKS_RX"]
    retransmission = deltas["BLOCKS_RTX"] / blocks_tx * 100.0 if blocks_tx > 0 else 0.0
    bler = deltas["BLOCKS_ERROR_RX"] / blocks_rx * 100.0 if blocks_rx > 0 else 0.0
    return round(retransmission, 4), round(bler, 4), round(span, 4)


def _parse_csv_integers(raw_str: str) -> list[int]:
    """Parse comma-separated values string into a list of integers."""
    if not raw_str:
        return []
    result: list[int] = []
    for item in raw_str.split(","):
        stripped = item.strip()
        if stripped:
            with contextlib.suppress(ValueError):
                result.append(int(stripped))
    return result


def _peer_slot_value(raw_str: str, *, upper_bound: int | None = None) -> int | None:
    """Pick the remote peer's entry from a per-device (DIDMNG.GENERAL.*) list.

    Entry 0 is a placeholder and the adapter's own entry is always 0; which slot
    is the adapter's own depends on the order devices joined the network, so it
    swaps when an adapter reboots. The peer is therefore the positive entry
    among slots 1 and up. With several peers the largest value is reported
    (the worst line). Values outside (0, upper_bound) mean "not measured".
    """
    candidates: list[int] = []
    for item in raw_str.split(",")[1:]:
        try:
            value = int(item.strip())
        except ValueError:
            continue
        if value > 0 and (upper_bound is None or value < upper_bound):
            candidates.append(value)
    return max(candidates) if candidates else None


def _parse_csv_strings(raw_str: str) -> list[str]:
    """Parse comma-separated values string into a list of strings."""
    if not raw_str:
        return []
    return [item.strip() for item in raw_str.split(",") if item.strip()]


def _map_series(desc_str: str, val_str: str) -> dict[str, int]:
    """Map metric names to their numeric values."""
    names = _parse_csv_strings(desc_str)
    values = _parse_csv_integers(val_str)
    result: dict[str, int] = {}
    for idx, val in enumerate(values):
        if idx < len(names):
            result[names[idx]] = val
        else:
            result[f"UNMAPPED_{idx - len(names) + 1}"] = val
    return result


@overload
def decode_telemetry_snapshot(
    fields: Mapping[str, str],
    *,
    host: str = "",
    timestamp: float | None = None,
) -> TelemetrySnapshot: ...


@overload
def decode_telemetry_snapshot(
    host: str,
    fields: Mapping[str, str],
    *,
    timestamp: float | None = None,
) -> TelemetrySnapshot: ...


def decode_telemetry_snapshot(
    fields_or_host: Mapping[str, str] | str,
    fields: Mapping[str, str] | None = None,
    *,
    host: str = "",
    timestamp: float | None = None,
) -> TelemetrySnapshot:
    """Decode adapter telemetry fields into a TelemetrySnapshot structure.

    Supports invocations as decode_telemetry_snapshot(host, fields)
    and decode_telemetry_snapshot(fields).

    Args:
        fields_or_host: Mapping of telemetry fields or host string.
        fields: Mapping of telemetry fields (if host was passed as first arg).
        host: Hostname or IP of the adapter.
        timestamp: Timestamp (defaults to time.time()).

    Returns:
        TelemetrySnapshot object populated with parsed fields.
    """
    if isinstance(fields_or_host, Mapping):
        raw_fields = dict(fields_or_host)
    elif fields is not None:
        raw_fields = dict(fields)
        if not host:
            host = fields_or_host
    else:
        raw_fields = {}

    current_ts = time.time() if timestamp is None else timestamp

    # 1. Adapter uptime (MSEC from QOS.STATS.INFO)
    qos_info_raw = raw_fields.get("QOS.STATS.INFO", "")
    qos_info_vals = _parse_csv_integers(qos_info_raw)
    uptime_seconds = qos_info_vals[1] / 1000.0 if len(qos_info_vals) > 1 else None
    qos_discarded_pkts = qos_info_vals[2] if len(qos_info_vals) > 2 else 0

    # 2. Attenuation (DIDMNG.GENERAL.AVG_ATTENUATION), tenths of dB; >= 2000 means "not measured"
    peer_atten_raw = _peer_slot_value(
        raw_fields.get("DIDMNG.GENERAL.AVG_ATTENUATION", ""), upper_bound=2000
    )
    attenuation_db = round(peer_atten_raw / 10.0, 1) if peer_atten_raw is not None else None

    # 3. Wire length (DIDMNG.GENERAL.WIRE_LENGTH), metres
    wire_length_m = _peer_slot_value(raw_fields.get("DIDMNG.GENERAL.WIRE_LENGTH", ""))

    # 4. Application throughput (FLOWMONITOR.INFO.XPUT_INDICATOR)
    xput_raw = raw_fields.get("FLOWMONITOR.INFO.XPUT_INDICATOR", "0").strip()
    try:
        xput_indicator_mbps = int(xput_raw)
    except ValueError:
        xput_indicator_mbps = 0

    # 5. G.9962 counters
    g9962_counters = _map_series(
        raw_fields.get("QOS.STATS.G9962_DESC", ""),
        raw_fields.get("QOS.STATS.G9962", ""),
    )

    # 6. Channel adaptation
    channel_adaptations = _map_series(
        raw_fields.get("QOS.STATS.CHANNEL_INFO_DESC", ""),
        raw_fields.get("QOS.STATS.CHANNEL_INFO", ""),
    )

    # 7. Ethernet statistics
    eth_stats = _map_series(
        raw_fields.get("ETHIFDRIVER.STATS.INFO_DESC", ""),
        raw_fields.get("ETHIFDRIVER.STATS.INFO", ""),
    )

    # 8. LLC RX errors (CRC and cipher MIC errors)
    llc_errors = _map_series(
        raw_fields.get("QOS.STATS.RX_LLC_ERRORS_DESC", ""),
        raw_fields.get("QOS.STATS.RX_LLC_ERRORS", ""),
    )

    # 9. Master Domain losses
    master_raw = raw_fields.get("MASTERSELECTION.STATS.INFO", "")
    master_vals = _parse_csv_integers(master_raw)
    master_losses = master_vals[2] if len(master_vals) > 2 else 0

    return TelemetrySnapshot(
        timestamp=current_ts,
        uptime_seconds=uptime_seconds,
        attenuation_db=attenuation_db,
        wire_length_m=wire_length_m,
        xput_indicator_mbps=xput_indicator_mbps,
        g9962_counters=g9962_counters,
        channel_adaptations=channel_adaptations,
        eth_stats=eth_stats,
        master_losses=master_losses,
        qos_discarded_pkts=qos_discarded_pkts,
        llc_errors=llc_errors,
        raw_fields=raw_fields,
    )


__all__ = [
    "COMPATIBILITY_MODE_MAP",
    "COMPATIBILITY_MODE_REVERSE_MAP",
    "DeviceInfo",
    "MAX_UINT32",
    "PHY_MODE_MAP",
    "PHY_MODE_REVERSE_MAP",
    "PG2400PData",
    "PORT_SPEED_MAP",
    "PeerLink",
    "PollResult",
    "PortSpeedCode",
    "PortStatus",
    "PowerlineSettings",
    "QOS_MODE_MAP",
    "QOS_MODE_REVERSE_MAP",
    "RATE_SCALE",
    "TelemetryInterval",
    "TelemetrySnapshot",
    "UPTIME_TOLERANCE_SECONDS",
    "UPTIME_WRAP_SECONDS",
    "ZERO_MAC",
    "adapter_rebooted",
    "compute_counter_delta",
    "compute_telemetry_interval",
    "continue_uptime",
    "remembered_counters",
    "uptime_from_known_boot",
    "decode_telemetry_snapshot",
]

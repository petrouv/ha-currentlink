"""DataUpdateCoordinator for TP-Link PG2400P integration."""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import replace
from datetime import timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    PORT_STATUS_FETCH,
    REBOOT_SCHEDULE_FETCH,
    PG2400PClient,
    wanted_fetch_keys,
)
from .const import (
    BOOT_MOMENT_TOLERANCE_SECONDS,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ERROR_RATE_WINDOW_SECONDS,
    MIN_SCAN_INTERVAL,
    STATIC_DATA_REFRESH_INTERVAL,
    STORAGE_VERSION,
)
from .errors import AuthenticationError, PG2400PError
from .models import (
    DeviceInfo,
    PG2400PData,
    PortStatus,
    PowerlineSettings,
    RebootSchedule,
    TelemetryInterval,
    TelemetrySnapshot,
    compute_telemetry_interval,
    remembered_counters,
    trim_rate_window,
    window_error_rates,
)

_LOGGER = logging.getLogger(__name__)

type PG2400PConfigEntry = ConfigEntry[PG2400PDataUpdateCoordinator]


def storage_key(entry: ConfigEntry) -> str:
    """Name of the storage file with this entry's remembered data."""
    return f"{DOMAIN}.{entry.entry_id}"


class PG2400PDataUpdateCoordinator(DataUpdateCoordinator[PG2400PData]):
    """Data coordinator for polling TP-Link PG2400P adapter state."""

    config_entry: PG2400PConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PG2400PConfigEntry,
        client: PG2400PClient,
    ) -> None:
        """Initialize coordinator.

        Args:
            hass: Home Assistant instance.
            entry: Integration config entry.
            client: PG2400PClient instance.
        """
        self.entry = entry
        self.client = client
        self._prev_telemetry: TelemetrySnapshot | None = None
        self._rate_window: deque[TelemetrySnapshot] = deque()
        self._powerline_settings: PowerlineSettings | None = None
        self._settings_stale = False
        # Each poll is an HTTP burst against the adapter's web server, and
        # firmware 1.1.0 reboots after a fixed number of them, so data that
        # rarely changes is cached and re-read only every few polls.
        self._device_info: DeviceInfo | None = None
        self._led_enabled: bool | None = None
        self._led_stale = True
        self._reboot_schedule: RebootSchedule | None = None
        self._schedule_stale = True
        # Port speeds change rarely too: read with the slow tier.
        self._port_status: PortStatus | None = None
        self._port_stale = True
        self._polls_since_static_refresh = 0
        # None until the first poll: it estimates the requests sent before the integration started.
        self._boot_request_baseline: int | None = None
        self._scan_interval_sec = 0
        # The firmware reports uptime modulo one day, so the boot moment of an adapter that has been
        # up for days is lost when Home Assistant restarts: it is kept in a Store.
        self._store: Store[dict[str, float]] = Store(hass, STORAGE_VERSION, storage_key(entry))
        self._boot_loaded = False
        self._saved_boot: float | None = None
        self._saved_counters: dict[str, float] = {}

        # Records saved before the minimum was raised may hold a shorter interval.
        scan_interval_sec: int = max(
            MIN_SCAN_INTERVAL,
            entry.options.get(
                CONF_SCAN_INTERVAL,
                entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ),
        )
        update_interval = timedelta(seconds=scan_interval_sec)
        self._scan_interval_sec = scan_interval_sec
        self._static_refresh_polls = max(
            1, math.ceil(STATIC_DATA_REFRESH_INTERVAL / max(scan_interval_sec, 1))
        )

        super().__init__(
            hass,
            logger=_LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} ({client.host})",
            update_interval=update_interval,
        )

    async def _async_update_data(self) -> PG2400PData:
        """Poll adapter and construct aggregated state."""
        requests_before = self._request_count()
        if not self._boot_loaded:
            await self._async_load_boot_moment()
        try:
            slow_due = self._static_refresh_due()
            # Entities disabled in Home Assistant need nothing from the adapter;
            # before the first entity exists everything is read.
            wanted = wanted_fetch_keys(self.async_contexts())
            refreshed_static = False
            firmware_changed = False
            if self._device_info is None:
                # The first poll needs the adapter's own MAC to sort out its peers.
                firmware_changed = await self._async_refresh_static_data()
                refreshed_static = True
            assert self._device_info is not None

            result = await self.client.poll(
                local_mac=self._device_info.mac_address,
                slow=slow_due or refreshed_static,
                wanted=wanted,
            )
            telemetry = result.telemetry
            peers = result.peers
            if result.rebooted:
                self._boot_request_baseline = requests_before or 0
                # Radio settings may have been changed on the adapter (web interface,
                # reset) since they were read: re-read them in this poll.
                self._settings_stale = True
                # The client has already taken the post-reboot snapshot as its baseline, so
                # a failure below must not lose the reboot: the next poll re-reads the slow
                # tier and static data (which also marks the LED and ports stale).
                self._polls_since_static_refresh = self._static_refresh_polls
            if self._boot_request_baseline is None:
                # First poll since Home Assistant started: the adapter has been counting
                # requests since it booted, so assume it was polled at this pace all along.
                self._boot_request_baseline = -self._estimate_requests_before_start(telemetry)
            if (slow_due or result.rebooted) and not refreshed_static:
                firmware_changed = await self._async_refresh_static_data()
            device_info = self._device_info

            if self._port_stale and (wanted is None or PORT_STATUS_FETCH in wanted):
                # Cleared before the read, so that an authentication error does not leave
                # the ports unread until the next hour.
                self._port_stale = False
                try:
                    port_status = await self._async_fetch_port_status()
                except BaseException:
                    self._port_stale = True
                    raise
                if port_status is None:
                    self._port_stale = True  # unreadable: retry, and keep the last good value
                else:
                    self._port_status = port_status
            port_status = self._port_status

            if self._led_stale:
                # Cleared before the read, so an invalidate_led_state() that lands
                # while the read is in flight is not lost.
                self._led_stale = False
                try:
                    led_enabled = await self._async_fetch_led_state()
                except BaseException:
                    self._led_stale = True
                    raise
                if led_enabled is None:
                    self._led_stale = True  # unreadable: retry, and keep the last good value
                else:
                    self._led_enabled = led_enabled
            led_enabled = self._led_enabled

            if self._schedule_stale and (wanted is None or REBOOT_SCHEDULE_FETCH in wanted):
                self._schedule_stale = False
                try:
                    self._reboot_schedule = await self._async_fetch_reboot_schedule()
                except BaseException:
                    self._schedule_stale = True
                    raise
                if self._reboot_schedule is None:
                    self._schedule_stale = True  # unreadable: retry on the next poll
            reboot_schedule = self._reboot_schedule

            if self._powerline_settings is None or self._settings_stale:
                try:
                    self._powerline_settings = await self.client.get_powerline_settings()
                    self._settings_stale = False
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "Failed to read radio settings for %s: %s",
                        self.client.host,
                        exc,
                    )

        except AuthenticationError as err:
            _LOGGER.error(
                "Authentication error on TP-Link PG2400P (%s): %s",
                self.client.host,
                err,
            )
            raise ConfigEntryAuthFailed(
                f"Invalid password for adapter {self.client.host} "
                f"(Неверный пароль для адаптера): {err}"
            ) from err

        except (PG2400PError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning(
                "Communication failure with TP-Link PG2400P (%s): %s",
                self.client.host,
                err,
            )
            raise UpdateFailed(
                f"Communication failure with adapter {self.client.host}: {err}"
            ) from err

        # Compute G.9962 interval metrics (BLER, Retransmissions, Throughput)
        telemetry_interval: TelemetryInterval | None = None
        if self._prev_telemetry is not None:
            try:
                telemetry_interval = compute_telemetry_interval(
                    prev=self._prev_telemetry,
                    curr=telemetry,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to compute interval telemetry for %s: %s",
                    self.client.host,
                    err,
                )
                telemetry_interval = None

        telemetry_interval = self._with_window_rates(telemetry, telemetry_interval)
        await self._async_remember_boot_moment(telemetry)
        self._prev_telemetry = telemetry
        if firmware_changed:
            # This snapshot was decoded with the old column names: it is no baseline.
            self._prev_telemetry = None
            self._rate_window.clear()
        self._polls_since_static_refresh += 1
        self._log_request_budget(requests_before)

        return PG2400PData(
            device_info=device_info,
            peers=peers,
            port_status=port_status,
            telemetry=telemetry,
            telemetry_interval=telemetry_interval,
            led_enabled=led_enabled,
            settings=self._powerline_settings,
            requests_since_boot=self._requests_since_boot(),
            reboot_schedule=reboot_schedule,
        )

    def _with_window_rates(
        self, telemetry: TelemetrySnapshot, interval: TelemetryInterval | None
    ) -> TelemetryInterval | None:
        """Replace the per-poll error shares with shares over a window of several minutes."""
        if interval is None:
            # Reboot, counter reset or no counters: the old window is worthless.
            self._rate_window.clear()
            if telemetry.g9962_counters:
                self._rate_window.append(telemetry)
            return None
        if not self._rate_window and self._prev_telemetry is not None:
            self._rate_window.append(self._prev_telemetry)
        trim_rate_window(self._rate_window, telemetry, ERROR_RATE_WINDOW_SECONDS)
        rates = window_error_rates(self._rate_window)
        if rates is None:
            return interval
        retransmission, bler, span = rates
        return replace(
            interval,
            retransmission_rate_pct=retransmission,
            receive_bler_pct=bler,
            rate_window_seconds=span,
        )

    async def _async_load_boot_moment(self) -> None:
        """Hand the boot moment remembered before the restart to the client."""
        self._boot_loaded = True
        try:
            stored = await self._store.async_load()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not load the boot moment for %s: %s", self.client.host, exc)
            return
        boot = stored.get("boot") if isinstance(stored, dict) else None
        if isinstance(boot, (int, float)) and not isinstance(boot, bool):
            self._saved_boot = float(boot)
            counters = stored.get("counters")
            self._saved_counters = (
                {
                    str(key): float(value)
                    for key, value in counters.items()
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                }
                if isinstance(counters, dict)
                else {}
            )
            set_known_boot = getattr(self.client, "set_known_boot", None)
            if callable(set_known_boot):
                set_known_boot(self._saved_boot, self._saved_counters)

    async def _async_remember_boot_moment(self, telemetry: TelemetrySnapshot) -> None:
        """Save the boot moment when it changed, and the counters with each hourly refresh."""
        if telemetry.uptime_seconds is None:
            return
        boot = telemetry.timestamp - telemetry.uptime_seconds
        boot_changed = (
            self._saved_boot is None or abs(boot - self._saved_boot) > BOOT_MOMENT_TOLERANCE_SECONDS
        )
        # The counters saved with the boot let a restart tell a new boot at the same time of
        # day from the old one; they are refreshed once per slow refresh (0 polls since it).
        counters = remembered_counters(telemetry)
        if not boot_changed and not (self._polls_since_static_refresh == 0 and counters):
            return
        self._saved_boot = boot if boot_changed else self._saved_boot
        self._saved_counters = counters
        try:
            await self._store.async_save({"boot": self._saved_boot, "counters": counters})
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not save the boot moment for %s: %s", self.client.host, exc)

    def _request_count(self) -> int | None:
        """Return the client's HTTP request counter, if it keeps one."""
        count = getattr(self.client, "requests_made", None)
        return count if isinstance(count, int) else None

    def _requests_since_boot(self) -> int | None:
        """Requests sent since the adapter booted, as far as this integration knows.

        Requests before the integration started are estimated from the adapter's uptime
        and the polling interval; the adapter's own web interface is not counted.
        """
        total = self._request_count()
        if total is None or self._boot_request_baseline is None:
            return None
        return max(0, total - self._boot_request_baseline)

    def _estimate_requests_before_start(self, telemetry: TelemetrySnapshot) -> int:
        """Estimate the requests sent to the adapter before this integration instance started."""
        uptime = telemetry.uptime_seconds
        if not uptime or uptime <= 0 or self._scan_interval_sec <= 0:
            return 0
        # Per poll: the two regular GETs; per hour: the slow tier adds about six more.
        estimate = uptime / self._scan_interval_sec * 2 + uptime / STATIC_DATA_REFRESH_INTERVAL * 6
        return int(estimate)

    def _log_request_budget(self, before: int | None) -> None:
        """Log how many HTTP requests this poll cost: the adapter's lifetime depends on it."""
        total = self._request_count()
        if before is None or total is None:
            return
        _LOGGER.debug(
            "Poll of %s used %d HTTP request(s), %d since the integration started",
            self.client.host,
            total - before,
            total,
        )

    async def async_refresh_settings(self) -> None:
        """Force refresh of radio parameters and adapter profiles."""
        try:
            self._powerline_settings = await self.client.get_powerline_settings()
            if self.data is not None:
                self.async_set_updated_data(
                    PG2400PData(
                        device_info=self.data.device_info,
                        peers=self.data.peers,
                        port_status=self.data.port_status,
                        telemetry=self.data.telemetry,
                        telemetry_interval=self.data.telemetry_interval,
                        led_enabled=self.data.led_enabled,
                        settings=self._powerline_settings,
                        requests_since_boot=self.data.requests_since_boot,
                        reboot_schedule=self.data.reboot_schedule,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to refresh radio settings for %s: %s",
                self.client.host,
                exc,
            )

    async def _async_refresh_static_data(self) -> bool:
        """Re-read device identity; port speeds and LED state are re-read in the same poll.

        Returns True if the firmware version changed.
        """
        device_info = await self.client.get_device_info()
        firmware_changed = (
            self._device_info is not None and device_info.fw_version != self._device_info.fw_version
        )
        if firmware_changed:
            # Telemetry column names may have changed with the firmware.
            self.client.invalidate_telemetry_descriptions()
            self._update_device_registry(device_info)
        self._device_info = device_info
        self._led_stale = True
        self._port_stale = True
        self._schedule_stale = True
        self._polls_since_static_refresh = 0
        return firmware_changed

    def _update_device_registry(self, device_info: DeviceInfo) -> None:
        """Push a changed firmware version into the device registry."""
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(identifiers={(DOMAIN, device_info.mac_address.lower())})
        if device is not None:
            registry.async_update_device(device.id, sw_version=device_info.fw_version)

    def _static_refresh_due(self) -> bool:
        """Return True when the slow tier and static data are due for a re-read."""
        return (
            self._device_info is None
            or self._polls_since_static_refresh >= self._static_refresh_polls
        )

    def invalidate_reboot_schedule(self) -> None:
        """Re-read the reboot schedule on the next poll (e.g. after it was changed)."""
        self._schedule_stale = True

    async def _async_fetch_reboot_schedule(self) -> RebootSchedule | None:
        """Fetch the scheduled-reboot settings; None if they cannot be read."""
        try:
            return await self.client.get_reboot_schedule()
        except AuthenticationError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to read reboot schedule for %s: %s",
                self.client.host,
                exc,
            )
            return None

    def invalidate_led_state(self) -> None:
        """Re-read the LED state on the next poll (e.g. after it was switched)."""
        self._led_stale = True

    async def _async_fetch_port_status(self) -> PortStatus | None:
        """Fetch status of physical Ethernet ports on adapter."""
        try:
            return await self.client.get_port_status()
        except AuthenticationError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to read port status for %s: %s",
                self.client.host,
                exc,
            )
            return None

    async def _async_fetch_led_state(self) -> bool | None:
        """Fetch adapter LED status."""
        try:
            return await self.client.get_led_state()
        except AuthenticationError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "Failed to read LED state for %s: %s",
                self.client.host,
                exc,
            )
            return None

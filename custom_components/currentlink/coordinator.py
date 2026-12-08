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
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    PORT_STATUS_FETCH,
    REBOOT_SCHEDULE_FETCH,
    PG2400PClient,
    wanted_fetch_keys,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ERROR_RATE_WINDOW_SECONDS,
    MIN_SCAN_INTERVAL,
    STATIC_DATA_REFRESH_INTERVAL,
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
    trim_rate_window,
    window_error_rates,
)

_LOGGER = logging.getLogger(__name__)

type PG2400PConfigEntry = ConfigEntry[PG2400PDataUpdateCoordinator]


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
        self._boot_request_baseline = 0

        # Records saved before the minimum was raised may hold a shorter interval.
        scan_interval_sec: int = max(
            MIN_SCAN_INTERVAL,
            entry.options.get(
                CONF_SCAN_INTERVAL,
                entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ),
        )
        update_interval = timedelta(seconds=scan_interval_sec)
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
        try:
            slow_due = self._static_refresh_due()
            # Entities disabled in Home Assistant need nothing from the adapter;
            # before the first entity exists everything is read.
            wanted = wanted_fetch_keys(self.async_contexts())
            refreshed_static = False
            if self._device_info is None:
                # The first poll needs the adapter's own MAC to sort out its peers.
                await self._async_refresh_static_data()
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
                # The client has already taken the post-reboot snapshot as its baseline, so
                # a failure below must not lose the reboot: the next poll re-reads the slow
                # tier and static data (which also marks the LED and ports stale).
                self._polls_since_static_refresh = self._static_refresh_polls
            if (slow_due or result.rebooted) and not refreshed_static:
                await self._async_refresh_static_data()
            device_info = self._device_info

            if self._port_stale and (wanted is None or PORT_STATUS_FETCH in wanted):
                self._port_stale = False
                self._port_status = await self._async_fetch_port_status()
                if self._port_status is None:
                    self._port_stale = True  # unreadable: retry on the next poll
            port_status = self._port_status

            if self._led_stale:
                # Cleared before the read, so an invalidate_led_state() that lands
                # while the read is in flight is not lost.
                self._led_stale = False
                try:
                    self._led_enabled = await self._async_fetch_led_state()
                except BaseException:
                    self._led_stale = True
                    raise
                if self._led_enabled is None:
                    self._led_stale = True  # unreadable: retry on the next poll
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

            if self._powerline_settings is None:
                try:
                    self._powerline_settings = await self.client.get_powerline_settings()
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
        self._prev_telemetry = telemetry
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

    def _request_count(self) -> int | None:
        """Return the client's HTTP request counter, if it keeps one."""
        count = getattr(self.client, "requests_made", None)
        return count if isinstance(count, int) else None

    def _requests_since_boot(self) -> int | None:
        """Requests sent since the adapter booted, as far as this integration knows.

        A lower bound: requests before the integration started and the adapter's own
        web interface are not counted, and a restart of Home Assistant starts it at zero.
        """
        total = self._request_count()
        return None if total is None else max(0, total - self._boot_request_baseline)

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

    async def _async_refresh_static_data(self) -> None:
        """Re-read device identity; port speeds and LED state are re-read in the same poll."""
        device_info = await self.client.get_device_info()
        if self._device_info is not None and device_info.fw_version != self._device_info.fw_version:
            # Firmware changed: telemetry column names may have changed with it.
            self.client.invalidate_telemetry_descriptions()
        self._device_info = device_info
        self._led_stale = True
        self._port_stale = True
        self._schedule_stale = True
        self._polls_since_static_refresh = 0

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

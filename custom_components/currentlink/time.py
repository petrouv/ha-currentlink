"""Time entity platform for TP-Link PG2400P integration."""

from __future__ import annotations

import dataclasses
from datetime import time

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PG2400PConfigEntry, PG2400PDataUpdateCoordinator
from .entity import PG2400PEntity

REBOOT_TIME_DESCRIPTION = TimeEntityDescription(
    key="reboot_time",
    translation_key="reboot_time",
    entity_category=EntityCategory.CONFIG,
    icon="mdi:clock-outline",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PG2400PConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up TP-Link PG2400P time entities from a config entry."""
    coordinator: PG2400PDataUpdateCoordinator = entry.runtime_data
    async_add_entities([PG2400PRebootTime(coordinator, REBOOT_TIME_DESCRIPTION)])


class PG2400PRebootTime(PG2400PEntity, TimeEntity):
    """Time of day of the adapter's scheduled reboot (adapter local time)."""

    entity_description: TimeEntityDescription

    def __init__(
        self,
        coordinator: PG2400PDataUpdateCoordinator,
        description: TimeEntityDescription = REBOOT_TIME_DESCRIPTION,
    ) -> None:
        """Initialize reboot time entity."""
        super().__init__(coordinator, description)

    @property
    def native_value(self) -> time | None:
        """Return the scheduled reboot time."""
        schedule = self.coordinator.data.reboot_schedule if self.coordinator.data else None
        return time(schedule.hour, schedule.minute) if schedule else None

    @property
    def available(self) -> bool:
        """Return True if adapter is online and the schedule could be read."""
        return (
            super().available
            and self.coordinator.data is not None
            and self.coordinator.data.reboot_schedule is not None
        )

    async def async_set_value(self, value: time) -> None:
        """Write a new reboot time (seconds are dropped: the adapter keeps minutes)."""
        schedule = self.coordinator.data.reboot_schedule if self.coordinator.data else None
        if schedule is None:
            raise HomeAssistantError("Reboot schedule is not known yet")
        try:
            ok = await self.coordinator.client.set_reboot_schedule(
                schedule, hour=value.hour, minute=value.minute
            )
        except Exception as err:
            raise HomeAssistantError(
                f"Could not set the reboot time on {self.coordinator.client.host}: {err}"
            ) from err
        finally:
            self.coordinator.invalidate_reboot_schedule()
        if not ok:
            raise HomeAssistantError(
                f"Adapter {self.coordinator.client.host} rejected the reboot time"
            )
        if self.coordinator.data is not None:
            updated = dataclasses.replace(schedule, hour=value.hour, minute=value.minute)
            self.coordinator.async_set_updated_data(
                dataclasses.replace(self.coordinator.data, reboot_schedule=updated)
            )
        await self.coordinator.async_request_refresh()

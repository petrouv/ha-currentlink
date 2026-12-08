"""Расписание перезагрузки адаптера: клиент, сущности и чтение координатором."""

from __future__ import annotations

from datetime import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.components.time import DOMAIN as TIME_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_switch import (  # noqa: I001
    TEST_HOST,
    TEST_MAC,
    TEST_PASSWORD,
    _build_mock_client,
    _setup_integration,
)

from custom_components.currentlink.client import (
    LED_ENABLE_KEY,
    NTP_STATUS_KEY,
    REBOOT_SCHEDULE_KEYS,
    PG2400PClient,
)
from custom_components.currentlink.models import RebootSchedule, TelemetrySnapshot

SCHEDULE_REPLY = {
    "TPLINK.REBOOTSCHEDULE.ENABLE": "YES",
    "TPLINK.REBOOTSCHEDULE.REPEAT": "1",
    "TPLINK.REBOOTSCHEDULE.HOUR": "4",
    "TPLINK.REBOOTSCHEDULE.MINUTE": "5",
    "TPLINK.REBOOTSCHEDULE.WEEKDAY": "0",
    "TPLINK.REBOOTSCHEDULE.MONTHDAY": "1",
    NTP_STATUS_KEY: "Synchronized",
}

SCHEDULE = RebootSchedule(
    enabled=True,
    repeat=1,
    hour=4,
    minute=5,
    weekday=0,
    monthday=1,
    ntp_status="Synchronized",
)


def _real_client() -> PG2400PClient:
    return PG2400PClient(TEST_HOST, TEST_PASSWORD, session=AsyncMock())


class TestClient:
    async def test_get_reads_all_keys_in_one_get(self) -> None:
        client = _real_client()
        with patch.object(client, "query", AsyncMock(return_value=SCHEDULE_REPLY)) as query:
            assert await client.get_reboot_schedule() == SCHEDULE
        query.assert_awaited_once_with([*REBOOT_SCHEDULE_KEYS, NTP_STATUS_KEY])

    @pytest.mark.parametrize(
        "broken",
        [
            {k: v for k, v in SCHEDULE_REPLY.items() if k != "TPLINK.REBOOTSCHEDULE.HOUR"},
            {**SCHEDULE_REPLY, "TPLINK.REBOOTSCHEDULE.HOUR": "soon"},
        ],
    )
    async def test_unreadable_schedule_is_none(self, broken: dict[str, str]) -> None:
        client = _real_client()
        with patch.object(client, "query", AsyncMock(return_value=broken)):
            assert await client.get_reboot_schedule() is None

    async def test_missing_ntp_status_is_none_not_failure(self) -> None:
        client = _real_client()
        reply = {k: v for k, v in SCHEDULE_REPLY.items() if k != NTP_STATUS_KEY}
        with patch.object(client, "query", AsyncMock(return_value=reply)):
            schedule = await client.get_reboot_schedule()
        assert schedule is not None
        assert schedule.ntp_status is None

    async def test_set_writes_every_schedule_key_in_one_post(self) -> None:
        client = _real_client()
        with patch.object(client, "post", AsyncMock(return_value={"ERROR": "000"})) as post:
            assert await client.set_reboot_schedule(SCHEDULE, enabled=False, hour=23) is True
        post.assert_awaited_once_with(
            {
                "TPLINK.REBOOTSCHEDULE.ENABLE": "NO",
                "TPLINK.REBOOTSCHEDULE.REPEAT": "1",
                "TPLINK.REBOOTSCHEDULE.HOUR": "23",
                "TPLINK.REBOOTSCHEDULE.MINUTE": "5",
                "TPLINK.REBOOTSCHEDULE.WEEKDAY": "0",
                "TPLINK.REBOOTSCHEDULE.MONTHDAY": "1",
            }
        )

    async def test_set_reports_a_rejected_write(self) -> None:
        client = _real_client()
        with patch.object(client, "post", AsyncMock(return_value={"ERROR": "009"})):
            assert await client.set_reboot_schedule(SCHEDULE, enabled=True) is False

    @pytest.mark.parametrize(("hour", "minute"), [(24, 0), (-1, 0), (0, 60), (0, -1)])
    async def test_set_rejects_an_impossible_time(self, hour: int, minute: int) -> None:
        client = _real_client()
        with patch.object(client, "post", AsyncMock()) as post, pytest.raises(ValueError):
            await client.set_reboot_schedule(SCHEDULE, hour=hour, minute=minute)
        post.assert_not_awaited()


def _client_with_schedule(snapshot: TelemetrySnapshot) -> AsyncMock:
    client = _build_mock_client()
    client.get_telemetry.return_value = snapshot
    state = {"schedule": SCHEDULE}

    async def _get() -> RebootSchedule | None:
        return state["schedule"]

    async def _set(current: RebootSchedule, **changes: object) -> bool:
        import dataclasses

        state["schedule"] = dataclasses.replace(current, **changes)
        return True

    client.get_reboot_schedule.side_effect = _get
    client.set_reboot_schedule.side_effect = _set
    client.query.return_value = {LED_ENABLE_KEY: "YES"}
    return client


def _entity_id(hass: HomeAssistant, domain: str, key: str) -> str:
    registry = er.async_get(hass)
    entity = next(
        e for e in registry.entities.values() if e.domain == domain and e.translation_key == key
    )
    return entity.entity_id


class TestEntities:
    async def test_switch_and_time_show_the_schedule(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        await _setup_integration(hass, _client_with_schedule(sample_snapshot_1))
        switch = hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "reboot_schedule"))
        assert switch is not None and switch.state == STATE_ON
        assert switch.attributes["time"] == "04:05"
        assert switch.attributes["repeat"] == "daily"
        assert switch.attributes["ntp_synchronized"] is True
        t = hass.states.get(_entity_id(hass, TIME_DOMAIN, "reboot_time"))
        assert t is not None and t.state == "04:05:00"

    async def test_unsynchronized_clock_is_visible(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        import dataclasses

        client = _client_with_schedule(sample_snapshot_1)

        async def _get() -> RebootSchedule:
            return dataclasses.replace(SCHEDULE, ntp_status="Error_FailedToSynchronize")

        client.get_reboot_schedule.side_effect = _get
        await _setup_integration(hass, client)
        switch = hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "reboot_schedule"))
        assert switch is not None
        assert switch.attributes["ntp_synchronized"] is False

    async def test_turn_off_writes_the_schedule(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        client = _client_with_schedule(sample_snapshot_1)
        await _setup_integration(hass, client)
        entity_id = _entity_id(hass, SWITCH_DOMAIN, "reboot_schedule")
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
        client.set_reboot_schedule.assert_awaited_once()
        assert client.set_reboot_schedule.await_args.kwargs == {"enabled": False}
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == STATE_OFF

    async def test_rejected_write_raises_and_restores_state(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        client = _client_with_schedule(sample_snapshot_1)
        client.set_reboot_schedule.side_effect = AsyncMock(return_value=False)
        await _setup_integration(hass, client)
        entity_id = _entity_id(hass, SWITCH_DOMAIN, "reboot_schedule")
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity_id}, blocking=True
            )
        assert hass.states.get(entity_id).state == STATE_ON

    async def test_set_time_writes_hour_and_minute(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        client = _client_with_schedule(sample_snapshot_1)
        await _setup_integration(hass, client)
        entity_id = _entity_id(hass, TIME_DOMAIN, "reboot_time")
        await hass.services.async_call(
            TIME_DOMAIN,
            "set_value",
            {ATTR_ENTITY_ID: entity_id, "time": time(3, 30, 45)},
            blocking=True,
        )
        assert client.set_reboot_schedule.await_args.kwargs == {"hour": 3, "minute": 30}
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == "03:30:00"

    async def test_unreadable_schedule_makes_entities_unavailable_and_is_retried(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        client = _client_with_schedule(sample_snapshot_1)
        client.get_reboot_schedule.side_effect = AsyncMock(return_value=None)
        entry = await _setup_integration(hass, client)
        assert (
            hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "reboot_schedule")).state
            == "unavailable"
        )
        calls = client.get_reboot_schedule.await_count
        await entry.runtime_data.async_refresh()
        assert client.get_reboot_schedule.await_count == calls + 1  # повтор на следующем опросе

    async def test_schedule_is_read_once_not_every_poll(
        self, hass: HomeAssistant, sample_snapshot_1: TelemetrySnapshot
    ) -> None:
        client = _client_with_schedule(sample_snapshot_1)
        entry = await _setup_integration(hass, client)
        calls = client.get_reboot_schedule.await_count
        await entry.runtime_data.async_refresh()
        await entry.runtime_data.async_refresh()
        assert client.get_reboot_schedule.await_count == calls
        assert TEST_MAC  # хелперы импортированы из test_switch

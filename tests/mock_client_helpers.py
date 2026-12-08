"""Вспомогательные функции для моков PG2400PClient."""

from __future__ import annotations

from unittest.mock import AsyncMock

from custom_components.currentlink.client import PG2400PClient
from custom_components.currentlink.models import PollResult, adapter_rebooted


def bind_real_aux_readers(client: AsyncMock) -> AsyncMock:
    """Привязывает к моку настоящие get_port_status, get_led_state и poll.

    Они разбирают ответы замоканных client.post и client.query, поэтому
    тесты по-прежнему управляют портами и LED через post/query.

    poll() собирается из замоканных get_telemetry() и get_peers(): тесты
    управляют данными опроса так же, как раньше. Перезагрузка определяется по
    двум последним снимкам, как это делает настоящий клиент.
    """
    last = {"telemetry": None}

    async def _get_port_status():
        return await PG2400PClient.get_port_status(client)

    async def _get_led_state():
        return await PG2400PClient.get_led_state(client)

    async def _get_reboot_schedule():
        return await PG2400PClient.get_reboot_schedule(client)

    async def _poll(*, local_mac: str, slow: bool = False, wanted=None) -> PollResult:
        telemetry = await client.get_telemetry()
        previous = last["telemetry"]
        rebooted = previous is not None and adapter_rebooted(previous, telemetry)
        peers = await client.get_peers()
        last["telemetry"] = telemetry
        return PollResult(peers=peers, telemetry=telemetry, rebooted=rebooted, slow_read=slow)

    client.get_port_status.side_effect = _get_port_status
    client.get_led_state.side_effect = _get_led_state
    client.get_reboot_schedule.side_effect = _get_reboot_schedule
    client.poll.side_effect = _poll
    return client

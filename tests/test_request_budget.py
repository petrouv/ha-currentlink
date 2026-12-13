"""Число HTTP-запросов к адаптеру на опрос: настоящие клиент и координатор, поддельная сессия.

Прошивка 1.1.0 Build 20250710 перезагружается после примерно 9 600 HTTP-запросов,
поэтому каждый лишний запрос на опрос стоит дорого. Тесты фиксируют бюджет запросов:
обычный опрос читает только быстрый уровень (2 GET в устоявшейся сети), медленный
уровень читается раз в STATIC_DATA_REFRESH_INTERVAL и сразу после перезагрузки.
"""

from __future__ import annotations

from datetime import timedelta
from types import TracebackType
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.currentlink import client as client_module
from custom_components.currentlink.client import (
    FAST_TELEMETRY_KEYS,
    LED_ENABLE_KEY,
    LOGIN_PASSWORD_KEY,
    MAX_BATCH_REPLY_BYTES,
    PEER_KEYS,
    SLOW_TELEMETRY_KEYS,
    TELEMETRY_DESC_KEYS,
    PG2400PClient,
)
from custom_components.currentlink.const import (
    CONF_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    STATIC_DATA_REFRESH_INTERVAL,
)
from custom_components.currentlink.coordinator import PG2400PDataUpdateCoordinator
from custom_components.currentlink.errors import AuthenticationError

TEST_HOST = "192.0.2.10"
TEST_MAC = "aa:bb:cc:dd:ee:ff"
TEST_PASSWORD = "pass"

DEVICE_VALUES = {
    "SYSTEM.PRODUCTION.HW_PRODUCT": "PG2400P",
    "SYSTEM.PRODUCTION.HW_REVISION": "1.0",
    "SYSTEM.GENERAL.FW_VERSION": "1.1.0 Build 20250710 Rel.56841",
    "SYSTEM.PRODUCTION.MAC_ADDR": TEST_MAC,
    "NODE.GENERAL.DEVICE_NAME": "Device_EEFF",
    "NODE.GENERAL.DOMAIN_NAME": "HomePlug",
    "DIDMNG.GENERAL.MACS": f"00:00:00:00:00:00,{TEST_MAC},11:22:33:44:55:66",
    "DIDMNG.GENERAL.RX_BPS": "0,0,40144",
    "DIDMNG.GENERAL.TX_BPS": "0,0,37768",
    LED_ENABLE_KEY: "YES",
    "PHYMNG.GENERAL.RUNNING_PHYMODE_ID": "7",
    "INTERFMITIGATION.XDSL.ENABLED": "NO",
    "TPLINK.REBOOTSCHEDULE.ENABLE": "YES",
    "TPLINK.REBOOTSCHEDULE.REPEAT": "1",
    "TPLINK.REBOOTSCHEDULE.HOUR": "4",
    "TPLINK.REBOOTSCHEDULE.MINUTE": "0",
    "TPLINK.REBOOTSCHEDULE.WEEKDAY": "0",
    "TPLINK.REBOOTSCHEDULE.MONTHDAY": "1",
    "NTP.GENERAL.STATUS": "Synchronized",
}


class _Resp:
    def __init__(self, text: str) -> None:
        self.status = 200
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        return False


class _AdapterSession:
    """Отвечает как адаптер на любые ключи и пишет журнал запросов."""

    closed = False

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.log: list[str] = []
        self.reply_sizes: list[int] = []

    def get(self, url: str, *, params: Any = None, headers: Any = None, **_: Any) -> _Resp:
        if headers == client_module._PREFLIGHT_HEADERS:
            self.log.append("GET /")
            return _Resp("<html></html>")
        keys = [k for k, _ in params[1:]]
        self.log.append("GET " + ",".join(keys))
        reply = "ERROR=000\r\n" + "".join(f"{k}={self.values[k]}\r\n" for k in keys)
        self.reply_sizes.append(len(reply.encode()))
        return _Resp(reply)

    def post(self, url: str, *, data: Any = None, **_: Any) -> _Resp:
        if LOGIN_PASSWORD_KEY in data:
            self.log.append("POST login")
            return _Resp("ERROR=000\nTOKEN=tok")
        self.log.append(f"POST {data}")
        return _Resp("ERROR=000\nPORT1=6\nPORT2=0\nRESULT=1")

    def take(self) -> list[str]:
        log, self.log = self.log, []
        return log

    def set_uptime_ms(self, uptime_ms: int) -> None:
        vals = self.values["QOS.STATS.INFO"].split(",")
        vals[1] = str(uptime_ms)
        self.values["QOS.STATS.INFO"] = ",".join(vals)

    def reboot(self, uptime_ms: int = 5_000) -> None:
        """Перезагрузка адаптера: счётчики и uptime начинаются заново."""
        self.set_uptime_ms(uptime_ms)
        for key in ("QOS.STATS.G9962", "ETHIFDRIVER.STATS.INFO"):
            n = len(self.values[key].split(","))
            self.values[key] = ",".join(["10"] * n)


async def _setup(
    hass: HomeAssistant,
    sample_telemetry_1_dict: dict[str, str],
    scan_interval: int = 300,
) -> tuple[PG2400PDataUpdateCoordinator, _AdapterSession]:
    session = _AdapterSession({**sample_telemetry_1_dict, **DEVICE_VALUES})
    client = PG2400PClient(TEST_HOST, TEST_PASSWORD, session=session)  # type: ignore[arg-type]
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_MAC,
        data={CONF_HOST: TEST_HOST, CONF_PASSWORD: TEST_PASSWORD},
        options={CONF_SCAN_INTERVAL: scan_interval},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    coordinator = PG2400PDataUpdateCoordinator(hass, entry, client)
    return coordinator, session


async def _second_poll(coordinator: PG2400PDataUpdateCoordinator, session: _AdapterSession) -> None:
    """Второй опрос: длины списков DIDMNG.* прочитаны лишь однажды, поэтому они ещё
    читаются по одному: быстрый GET 1 + MACS, RX, TX по одному = 4 запроса."""
    session.set_uptime_ms(3_500_000)
    await coordinator.async_refresh()
    log = session.take()
    assert coordinator.last_update_success is True
    assert len(log) == 4, log


def _desc_requests(log: list[str]) -> list[str]:
    return [r for r in log if any(k in r for k in TELEMETRY_DESC_KEYS)]


async def test_first_poll_request_budget(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Первый опрос: вход 2 + device_info 1 + peers и телеметрия обоих уровней 8 + описания 4
    + порты + LED + расписание + настройки 3 = 21 запрос. Списки по устройствам (DIDMNG.*)
    читаются по одному, пока их длина неизвестна."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()

    log = session.take()
    assert coordinator.last_update_success is True
    assert len(log) == 21, log
    assert len(_desc_requests(log)) == len(TELEMETRY_DESC_KEYS)
    assert coordinator.data.device_info.mac_address == TEST_MAC
    assert coordinator.data.led_enabled is True
    assert coordinator.data.telemetry.g9962_counters["Bytes_TX"] == 3816290040


async def test_regular_poll_makes_2_requests(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Обычный опрос в устоявшейся сети: быстрый уровень в 2 GET (было 5 запросов).
    Так с третьего опроса: на втором длины списков DIDMNG.* ещё не устоялись."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)

    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()

    log = session.take()
    assert coordinator.last_update_success is True
    assert len(log) == 2, log
    assert all(r.startswith("GET ") for r in log), log  # ни порта, ни LED, ни device_info
    # Ни один ответ не подходит к буферу адаптера (~512 Б).
    assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES
    assert _desc_requests(log) == []
    assert not any("SYSTEM.GENERAL.FW_VERSION" in r or LED_ENABLE_KEY in r for r in log)
    # Только быстрые ключи, и ни один не пропущен.
    read = {key for r in log for key in r.removeprefix("GET ").split(",")}
    assert read == set(PEER_KEYS) | set(FAST_TELEMETRY_KEYS)
    # Данные из кэша по-прежнему отдаются, описания применяются к новым значениям.
    assert coordinator.data.device_info.mac_address == TEST_MAC
    assert coordinator.data.led_enabled is True
    assert coordinator.data.port_status is not None
    assert "Bytes_TX" in coordinator.data.telemetry.g9962_counters
    assert "QOS.STATS.G9962_DESC" in coordinator.data.telemetry.raw_fields
    # Медленные значения перенесены, а не обнулены.
    assert coordinator.data.telemetry.attenuation_db is not None
    assert coordinator.data.telemetry.wire_length_m is not None
    assert coordinator.data.telemetry.eth_stats
    assert coordinator.data.telemetry.channel_adaptations


async def test_slow_tier_read_once_per_refresh_interval(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Медленный уровень, device_info, порты и LED перечитываются раз в
    STATIC_DATA_REFRESH_INTERVAL секунд опроса; остальные опросы — быстрый уровень."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=300)
    await coordinator.async_config_entry_first_refresh()
    session.take()

    polls_per_refresh = STATIC_DATA_REFRESH_INTERVAL // 300
    sizes = []
    slow_polls = []
    uptime_ms = 3_385_620
    for poll in range(1, 3 * polls_per_refresh + 1):
        uptime_ms += 300_000
        session.set_uptime_ms(uptime_ms)
        await coordinator.async_refresh()
        log = session.take()
        sizes.append(len(log))
        if any(key in r for r in log for key in SLOW_TELEMETRY_KEYS):
            slow_polls.append(poll)
    assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES

    # Второй опрос ещё читает списки DIDMNG.* по одному (4). Опрос с медленным уровнем в
    # устоявшейся сети: 4 GET (быстрый и медленный уровни вместе) + device_info + порты + LED
    # + расписание = 8;
    # первый такой опрос читает ещё два списка по DID по одному, пока они не устоялись (+2).
    assert slow_polls == [polls_per_refresh, 2 * polls_per_refresh, 3 * polls_per_refresh]
    regular = [2] * (polls_per_refresh - 1)
    assert sizes == [4] + regular[1:] + [10] + regular + [8] + regular + [8]


async def test_adapter_reboot_rereads_slow_tier_descriptions_and_static_data(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Перезагрузку видно по быстрым счётчикам. В том же опросе дочитываются медленные
    ключи, описания, device_info, порты, LED, расписание и радиопараметры: 2 + 4 + 4 + 4 + 3 = 17
    запросов (списки по DID в медленном уровне ещё не устоялись и читаются по одному)."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)

    session.values["QOS.STATS.G9962_DESC"] = "Renamed_TX, Renamed_RX"
    session.reboot(uptime_ms=5_000)
    await coordinator.async_refresh()

    log = session.take()
    assert len(log) == 17, log
    assert any(
        "get qos" in r for r in log
    )  # радиопараметры перечитаны: их могли сменить на адаптере
    assert len(_desc_requests(log)) == len(TELEMETRY_DESC_KEYS)
    read = {key for r in log if r.startswith("GET ") for key in r.removeprefix("GET ").split(",")}
    assert set(SLOW_TELEMETRY_KEYS) <= read
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)
    assert any(LED_ENABLE_KEY in r for r in log)
    assert any("lan link speed" in r for r in log)
    # Новые описания и свежий uptime применены уже в этом опросе.
    assert "Renamed_TX" in coordinator.data.telemetry.g9962_counters
    assert coordinator.data.telemetry.uptime_seconds == 5.0
    assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES

    session.set_uptime_ms(305_000)
    await coordinator.async_refresh()
    assert len(session.take()) == 2


async def test_slow_read_after_reboot_does_not_report_a_second_reboot(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Ближайшее плановое чтение медленного уровня после перезагрузки не считается
    новой перезагрузкой: описания не перечитываются."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=300)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)
    session.reboot(uptime_ms=5_000)
    await coordinator.async_refresh()
    session.take()

    polls_per_refresh = STATIC_DATA_REFRESH_INTERVAL // 300
    uptime_ms = 5_000
    for _ in range(polls_per_refresh):
        uptime_ms += 300_000
        session.set_uptime_ms(uptime_ms)
        await coordinator.async_refresh()
        log = session.take()
        assert _desc_requests(log) == [], log
    # Последний из них — плановое чтение медленного уровня: device_info тоже.
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)
    assert coordinator.data.telemetry.uptime_seconds == uptime_ms / 1000.0


async def test_firmware_change_invalidates_descriptions(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Если при плановом перечитывании device_info сменилась прошивка, описания
    перечитываются на следующем опросе."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=3600)
    await coordinator.async_config_entry_first_refresh()
    session.take()

    # При интервале 3600 с device_info перечитывается на каждом опросе.
    session.values["SYSTEM.GENERAL.FW_VERSION"] = "1.2.0 Build 20260101"
    session.set_uptime_ms(7_000_000)
    await coordinator.async_refresh()
    log = session.take()
    assert _desc_requests(log) == []
    assert coordinator.data.device_info.fw_version == "1.2.0 Build 20260101"

    session.set_uptime_ms(10_600_000)
    await coordinator.async_refresh()
    assert len(_desc_requests(session.take())) == len(TELEMETRY_DESC_KEYS)


async def test_led_invalidation_rereads_led_once(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """invalidate_led_state() (после переключения LED из HA) даёт ровно одно чтение LED."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)

    session.values[LED_ENABLE_KEY] = "NO"
    coordinator.invalidate_led_state()
    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    log = session.take()
    assert len(log) == 3, log  # быстрый уровень 2 + LED
    assert coordinator.data.led_enabled is False

    session.set_uptime_ms(4_000_000)
    await coordinator.async_refresh()
    assert len(session.take()) == 2
    assert coordinator.data.led_enabled is False


async def test_unreadable_led_state_is_retried_next_poll(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Нераспознанное значение LED не кэшируется: следующий опрос читает LED снова."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    session.values[LED_ENABLE_KEY] = "???"
    await coordinator.async_config_entry_first_refresh()
    session.take()
    assert coordinator.data.led_enabled is None

    session.values[LED_ENABLE_KEY] = "YES"
    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    assert len(session.take()) == 5  # второй опрос (4) + LED
    assert coordinator.data.led_enabled is True

    session.set_uptime_ms(4_000_000)
    await coordinator.async_refresh()
    assert len(session.take()) == 2


async def test_odd_scan_interval_rounds_refresh_period_up(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """При интервале, не делящем 3600 нацело, период округляется вверх: 77 с → 47 опросов."""
    coordinator, _ = await _setup(hass, sample_telemetry_1_dict, scan_interval=77)
    assert coordinator._static_refresh_polls == 47


@pytest.mark.parametrize("saved_interval", [1, 15, MIN_SCAN_INTERVAL - 1])
async def test_saved_interval_below_minimum_is_raised(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str], saved_interval: int
) -> None:
    """Запись с интервалом 15–29 с (до повышения минимума) опрашивается не чаще минимума."""
    coordinator, _ = await _setup(hass, sample_telemetry_1_dict, scan_interval=saved_interval)
    assert coordinator.update_interval == timedelta(seconds=MIN_SCAN_INTERVAL)
    assert coordinator._static_refresh_polls == STATIC_DATA_REFRESH_INTERVAL // MIN_SCAN_INTERVAL


async def test_interval_above_slow_tier_period_reads_slow_tier_every_poll(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """При интервале MAX_SCAN_INTERVAL (= период медленного уровня) каждый опрос полный."""
    coordinator, session = await _setup(
        hass, sample_telemetry_1_dict, scan_interval=MAX_SCAN_INTERVAL
    )
    assert coordinator._static_refresh_polls == 1
    await coordinator.async_config_entry_first_refresh()
    session.take()
    session.set_uptime_ms(7_000_000)
    await coordinator.async_refresh()
    log = session.take()
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)
    assert any(key in r for r in log for key in SLOW_TELEMETRY_KEYS)


async def test_device_info_failure_on_scheduled_reread_fails_poll_and_retries(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Сбой device_info на плановом перечитывании роняет опрос; следующий опрос
    перечитывает device_info снова, пока не получится."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=3600)
    await coordinator.async_config_entry_first_refresh()
    session.take()

    real_get = session.get

    def failing_get(url: str, **kwargs: Any) -> _Resp:
        params = kwargs.get("params") or []
        if any(k == "SYSTEM.GENERAL.FW_VERSION" for k, _ in params[1:]):
            raise aiohttp.ClientConnectionError("reset")
        return real_get(url, **kwargs)

    session.get = failing_get  # type: ignore[method-assign]
    session.set_uptime_ms(7_000_000)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False

    session.get = real_get  # type: ignore[method-assign]
    session.set_uptime_ms(7_300_000)
    await coordinator.async_refresh()
    log = session.take()
    assert coordinator.last_update_success is True
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)


async def test_auth_error_on_device_info_reread_triggers_reauth(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """AuthenticationError из device_info при плановом перечитывании ведёт к reauth."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=3600)
    await coordinator.async_config_entry_first_refresh()

    with patch.object(
        coordinator.client,
        "get_device_info",
        side_effect=AuthenticationError("password changed"),
    ):
        session.set_uptime_ms(7_000_000)
        await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)


async def test_led_invalidated_while_led_read_in_flight_is_not_lost(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """invalidate_led_state() во время чтения LED не теряется: следующий опрос читает LED."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    real_get_led_state = coordinator.client.get_led_state

    async def get_led_state_with_toggle() -> bool | None:
        result = await real_get_led_state()
        coordinator.invalidate_led_state()  # переключение из HA посреди чтения
        return result

    with patch.object(coordinator.client, "get_led_state", get_led_state_with_toggle):
        await coordinator.async_config_entry_first_refresh()
    session.take()

    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    assert any(LED_ENABLE_KEY in r for r in session.take())


async def test_auth_error_on_led_read_keeps_led_stale(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Если чтение LED уронило опрос ошибкой входа, LED читается на следующем опросе."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    with patch.object(
        coordinator.client, "get_led_state", side_effect=AuthenticationError("expired")
    ):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    session.take()

    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert any(LED_ENABLE_KEY in r for r in session.take())
    assert coordinator.data.led_enabled is True


class _Clock:
    """Управляемые часы: подменяют time.time() в клиенте и в моделях."""

    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


async def test_uptime_is_extrapolated_between_slow_reads(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Между чтениями QOS.STATS.INFO uptime растёт вместе с часами, а момент загрузки
    (timestamp − uptime) не меняется: датчик uptime не дрожит."""
    from custom_components.currentlink import models as models_module

    clock = _Clock(1_000_000.0)
    with (
        patch.object(client_module, "time", clock),
        patch.object(models_module, "time", clock),
    ):
        coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=300)
        session.set_uptime_ms(3_385_620)
        await coordinator.async_config_entry_first_refresh()
        first = coordinator.data.telemetry
        boot = first.timestamp - first.uptime_seconds

        # Настоящий uptime адаптера в быстрых опросах не читается: подсунем мусор.
        for step in range(1, 12):
            clock.now += 300
            session.set_uptime_ms(1_000)
            await coordinator.async_refresh()
            snap = coordinator.data.telemetry
            assert snap.uptime_seconds == first.uptime_seconds + 300 * step
            assert snap.timestamp - snap.uptime_seconds == boot

        # Двенадцатый опрос читает QOS.STATS.INFO заново: uptime совпал с прогнозом.
        clock.now += 300
        session.set_uptime_ms(3_385_620 + 3_600_000)
        await coordinator.async_refresh()
        snap = coordinator.data.telemetry
        assert snap.uptime_seconds == first.uptime_seconds + 3_600
        assert snap.timestamp - snap.uptime_seconds == boot


async def test_uptime_wrap_is_carried_across_an_hourly_step(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Прошивка отдаёт uptime по модулю суток. Часовое чтение через границу суток
    продолжает прежний uptime, а не принимается за перезагрузку."""
    from custom_components.currentlink import models as models_module

    clock = _Clock(2_000_000.0)
    with (
        patch.object(client_module, "time", clock),
        patch.object(models_module, "time", clock),
    ):
        coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=300)
        session.set_uptime_ms(86_000_000)  # 86 000 с, до границы суток 400 с
        await coordinator.async_config_entry_first_refresh()
        session.take()

        for _ in range(11):
            clock.now += 300
            await coordinator.async_refresh()
        clock.now += 300
        session.set_uptime_ms(3_200_000)  # 89 600 с по модулю суток
        await coordinator.async_refresh()

        log = session.take()
        assert coordinator.last_update_success is True
        assert _desc_requests(log) == [], log  # перезагрузкой не сочтено
        assert coordinator.data.telemetry.uptime_seconds == 89_600.0


async def test_unreadable_port_status_is_retried_next_poll(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Порты читаются с медленным уровнем; если чтение не удалось, оно повторяется на
    следующем опросе и затем снова только по сроку."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    real_post = session.post

    def failing_post(url: str, **kwargs: Any) -> _Resp:
        if "lan link speed" in str(kwargs.get("data")):
            raise aiohttp.ClientConnectionError("reset")
        return real_post(url, **kwargs)

    session.post = failing_post  # type: ignore[method-assign]
    await coordinator.async_config_entry_first_refresh()
    session.take()
    assert coordinator.data.port_status is None

    session.post = real_post  # type: ignore[method-assign]
    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    log = session.take()
    assert any("lan link speed" in r for r in log)
    assert coordinator.data.port_status is not None

    session.set_uptime_ms(4_000_000)
    await coordinator.async_refresh()
    assert not any("lan link speed" in r for r in session.take())
    assert coordinator.data.port_status is not None


async def test_client_counts_http_requests_and_coordinator_logs_each_poll(
    hass: HomeAssistant,
    sample_telemetry_1_dict: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Клиент считает все HTTP-запросы (вход тоже), координатор пишет в debug число за опрос."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    caplog.set_level("DEBUG", logger="custom_components.currentlink.coordinator")
    await coordinator.async_config_entry_first_refresh()
    first = len(session.take())
    assert coordinator.client.requests_made == first == 21
    assert f"used {first} HTTP request(s), {first} since" in caplog.text

    caplog.clear()
    await _second_poll(coordinator, session)
    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    assert len(session.take()) == 2
    assert coordinator.client.requests_made == 21 + 4 + 2
    assert "used 2 HTTP request(s), 27 since" in caplog.text


# --- Выбор ключей по включённым сущностям (контексты координатора) ---


def _with_contexts(coordinator: PG2400PDataUpdateCoordinator, *entity_keys: str):
    """Подменяет контексты слушателей координатора ключами описаний включённых сущностей."""
    return patch.object(coordinator, "async_contexts", side_effect=lambda: iter(entity_keys))


async def _warmed_up(
    coordinator: PG2400PDataUpdateCoordinator, session: _AdapterSession, *entity_keys: str
) -> None:
    """Первый опрос читает всё (контекстов ещё нет); два опроса затем устаканивают списки DID."""
    await coordinator.async_config_entry_first_refresh()
    session.take()
    with _with_contexts(coordinator, *entity_keys):
        for uptime_ms in (3_500_000, 3_800_000):
            session.set_uptime_ms(uptime_ms)
            await coordinator.async_refresh()
        session.take()


async def test_without_g9962_and_throughput_entities_a_poll_is_one_get(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Если включены только сущности пиров и атрибуты, которых нет в быстром уровне,
    обычный опрос — один GET: MACS, RX, TX и MASTERSELECTION (425 Б)."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    entities = ("plc_link", "active_peers", "tx_rate", "rx_rate", "attenuation")
    await _warmed_up(coordinator, session, *entities)

    with _with_contexts(coordinator, *entities):
        session.set_uptime_ms(4_100_000)
        await coordinator.async_refresh()
    log = session.take()
    assert log == [
        "GET DIDMNG.GENERAL.MACS,DIDMNG.GENERAL.RX_BPS,DIDMNG.GENERAL.TX_BPS,"
        "MASTERSELECTION.STATS.INFO"
    ]
    assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES
    assert coordinator.last_update_success is True
    data = coordinator.data
    # Интервальных метрик нет, но ничего не упало; быстрые данные на месте.
    assert data.telemetry.g9962_counters == {}
    assert data.telemetry_interval is None
    assert [p.peer_mac for p in data.peers] == ["11:22:33:44:55:66"]
    assert data.telemetry.attenuation_db is not None  # медленное значение перенесено


async def test_throughput_alone_keeps_a_second_get(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """XPUT (45 Б) не помещается в первый GET (425 Б): остаётся второй запрос."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    entities = ("plc_link", "throughput")
    await _warmed_up(coordinator, session, *entities)

    with _with_contexts(coordinator, *entities):
        session.set_uptime_ms(4_100_000)
        await coordinator.async_refresh()
    log = session.take()
    assert len(log) == 2, log
    assert not any("QOS.STATS.G9962" in r for r in log)
    assert any("FLOWMONITOR.INFO.XPUT_INDICATOR" in r for r in log)
    assert coordinator.data.telemetry.xput_indicator_mbps > 0


async def test_enabled_g9962_entity_reads_g9962_and_computes_intervals(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Включена сущность на G9962 — ключ читается, интервальные метрики считаются."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await _warmed_up(coordinator, session, "plc_link", "receive_bler")

    with _with_contexts(coordinator, "plc_link", "receive_bler"):
        session.set_uptime_ms(4_100_000)
        await coordinator.async_refresh()
    log = session.take()
    assert any("QOS.STATS.G9962" in r for r in log)
    assert coordinator.data.telemetry.g9962_counters
    assert coordinator.data.telemetry_interval is not None


async def test_enabled_uptime_entity_reads_g9962_to_see_reboots(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Экстраполированный uptime держится на обнаружении перезагрузки по G9962:
    включён uptime — читается G9962, и перезагрузка между чтениями QOS.STATS.INFO видна."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await _warmed_up(coordinator, session, "plc_link", "uptime")

    with _with_contexts(coordinator, "plc_link", "uptime"):
        session.set_uptime_ms(4_100_000)
        await coordinator.async_refresh()
        assert any("QOS.STATS.G9962" in r for r in session.take())

        session.reboot(uptime_ms=5_000)
        await coordinator.async_refresh()
    log = session.take()
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)
    assert any("QOS.STATS.INFO" in r for r in log)
    assert coordinator.data.telemetry.uptime_seconds == 5.0


async def test_slow_poll_reads_only_keys_of_enabled_entities(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Опрос с медленным уровнем читает только нужные включённым сущностям ключи,
    описания только для них, а порты — только если включены датчики портов."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict, scan_interval=3600)
    entities = ("plc_link", "attenuation")
    await _warmed_up(coordinator, session, *entities)  # интервал 3600 с: каждый опрос медленный

    with _with_contexts(coordinator, *entities):
        session.set_uptime_ms(4_100_000)
        await coordinator.async_refresh()
    log = session.take()
    read = {key for r in log if r.startswith("GET ") for key in r.removeprefix("GET ").split(",")}
    assert "DIDMNG.GENERAL.AVG_ATTENUATION" in read
    assert not read & {
        "ETHIFDRIVER.STATS.INFO",
        "QOS.STATS.CHANNEL_INFO",
        "QOS.STATS.RX_LLC_ERRORS",
        "QOS.STATS.INFO",
        "DIDMNG.GENERAL.WIRE_LENGTH",
    }
    assert _desc_requests(log) == []
    assert not any("lan link speed" in r for r in log)

    with _with_contexts(coordinator, "plc_link", "port1_speed"):
        session.set_uptime_ms(4_400_000)
        await coordinator.async_refresh()
    assert any("lan link speed" in r for r in session.take())

    # Расписание перезагрузки читается, только если включён его выключатель или время.
    assert not any("TPLINK.REBOOTSCHEDULE" in r for r in log)
    with _with_contexts(coordinator, "plc_link", "reboot_time"):
        session.set_uptime_ms(4_700_000)
        await coordinator.async_refresh()
    assert any("TPLINK.REBOOTSCHEDULE.ENABLE" in r for r in session.take())


async def test_first_poll_without_contexts_reads_everything(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Пока сущностей нет (первый опрос), читаются все ключи и все описания."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    log = session.take()
    read = {key for r in log if r.startswith("GET ") for key in r.removeprefix("GET ").split(",")}
    assert set(PEER_KEYS) | set(FAST_TELEMETRY_KEYS) | set(SLOW_TELEMETRY_KEYS) <= read
    assert len(_desc_requests(log)) == len(TELEMETRY_DESC_KEYS)
    assert any("lan link speed" in r for r in log)


async def test_unprimed_client_reads_slow_tier_even_when_not_asked(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Первый poll() читает медленный уровень и без slow=True; следующий берёт его из кеша,
    а key_times хранит момент чтения медленных ключей, не момент опроса."""
    _, session = await _setup(hass, sample_telemetry_1_dict)
    client = PG2400PClient(TEST_HOST, TEST_PASSWORD, session=session)  # type: ignore[arg-type]
    slow_key = "ETHIFDRIVER.STATS.INFO"
    assert slow_key in SLOW_TELEMETRY_KEYS

    first = await client.poll(local_mac=TEST_MAC, slow=False)
    assert slow_key in first.telemetry.key_times
    read_at = first.telemetry.key_times[slow_key]

    with patch.object(client_module.time, "time", return_value=read_at + 600):
        second = await client.poll(local_mac=TEST_MAC, slow=False)
    assert second.telemetry.key_times[slow_key] == read_at
    assert second.telemetry.timestamp != read_at


async def test_device_info_failure_right_after_reboot_is_retried_with_led_and_ports(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Перезагрузка замечена, но device_info сразу после неё не прочитался: клиент уже принял
    новый снимок за базу, поэтому следующий опрос сам перечитывает device_info, LED и порты."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)

    real_get = session.get

    def failing_get(url: str, **kwargs: Any) -> _Resp:
        params = kwargs.get("params") or []
        if any(k == "SYSTEM.GENERAL.FW_VERSION" for k, _ in params[1:]):
            raise aiohttp.ClientConnectionError("reset")
        return real_get(url, **kwargs)

    session.get = failing_get  # type: ignore[method-assign]
    session.reboot(uptime_ms=5_000)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    session.take()

    session.get = real_get  # type: ignore[method-assign]
    session.set_uptime_ms(305_000)
    await coordinator.async_refresh()
    log = session.take()
    assert coordinator.last_update_success is True
    assert any("SYSTEM.GENERAL.FW_VERSION" in r for r in log)
    assert any(LED_ENABLE_KEY in r for r in log)
    assert any("lan link speed" in r for r in log)


async def test_error_rates_are_taken_over_the_window_not_the_last_interval(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """При опросе раз в 30 с доли ретрансляций и ошибок считаются за 5 минут, а не за
    последний опрос; перезагрузка (интервала нет) начинает окно заново."""
    from dataclasses import replace

    from custom_components.currentlink.models import (
        TelemetryInterval,
        TelemetrySnapshot,
    )

    coordinator, _ = await _setup(hass, sample_telemetry_1_dict, scan_interval=30)

    def snap(ts: float, tx: int, rtx: int) -> TelemetrySnapshot:
        return TelemetrySnapshot(
            timestamp=ts,
            uptime_seconds=ts,
            attenuation_db=None,
            wire_length_m=None,
            xput_indicator_mbps=0,
            g9962_counters={
                "BLOCKS_TX": tx,
                "BLOCKS_RTX": rtx,
                "BLOCKS_RX": tx,
                "BLOCKS_ERROR_RX": rtx,
            },
            channel_adaptations={},
            eth_stats={},
            master_losses=0,
        )

    last_interval = TelemetryInterval(
        duration_seconds=30,
        tx_bytes=0,
        rx_bytes=0,
        throughput_tx_mbps=0,
        throughput_rx_mbps=0,
        retransmission_rate_pct=50.0,
        receive_bler_pct=50.0,
        blocks_tx=1000,
        blocks_rx=1000,
        blocks_rtx=500,
        blocks_error_rx=500,
    )
    # 1000 блоков за опрос, 10 % повторных; в последнем опросе 50 %.
    prev = None
    result = None
    for i in range(12):
        cur = snap(30.0 * i, 1000 * i, 100 * i if i < 11 else 1500)
        coordinator._prev_telemetry = prev
        result = coordinator._with_window_rates(cur, replace(last_interval) if prev else None)
        prev = cur
    assert result is not None
    assert result.rate_window_seconds == 300.0
    assert result.retransmission_rate_pct == pytest.approx(14.0)  # (1500 - 100) / 10 000
    assert result.receive_bler_pct == pytest.approx(14.0)

    coordinator._prev_telemetry = prev
    assert coordinator._with_window_rates(snap(400.0, 5, 0), None) is None
    assert len(coordinator._rate_window) == 1


async def test_requests_since_boot_restarts_after_a_detected_reboot(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    """Счётчик «запросов с загрузки» растёт с каждым опросом и начинается заново после
    перезагрузки адаптера (запросы самого опроса с перезагрузкой не теряются)."""
    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await coordinator.async_config_entry_first_refresh()
    # Запросы до запуска интеграции оцениваются по uptime адаптера и интервалу опроса:
    # 2 запроса на опрос и ~6 лишних в час на медленный уровень.
    uptime = coordinator.data.telemetry.uptime_seconds
    assert uptime
    before_start = int(uptime / 300 * 2 + uptime / 3600 * 6)
    assert before_start > 0
    assert coordinator.data.requests_since_boot == 21 + before_start
    session.take()
    await _second_poll(coordinator, session)
    assert coordinator.data.requests_since_boot == 25 + before_start

    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()
    assert coordinator.data.requests_since_boot == 27 + before_start

    session.reboot(uptime_ms=5_000)
    await coordinator.async_refresh()
    # Опрос с перезагрузкой стоит 17 запросов и целиком относится к новой загрузке.
    assert coordinator.data.requests_since_boot == 17
    session.set_uptime_ms(305_000)
    await coordinator.async_refresh()
    assert coordinator.data.requests_since_boot == 19

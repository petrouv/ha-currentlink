"""Доработки по TODO после ревью: часовое чтение не затирает прежние значения, смена прошивки,
закрытие клиента при неудачном первом опросе, сброс счётчиков списков по DID."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_request_budget import TEST_HOST, TEST_MAC, TEST_PASSWORD, _second_poll, _setup

from custom_components.currentlink import async_setup_entry
from custom_components.currentlink import client as client_module
from custom_components.currentlink.client import PG2400PClient
from custom_components.currentlink.const import DOMAIN
from custom_components.currentlink.errors import (
    AuthenticationError,
    PG2400PConnectionError,
)


async def _primed(hass: HomeAssistant, sample: dict[str, str]):
    coordinator, session = await _setup(hass, sample)
    await coordinator.async_config_entry_first_refresh()
    session.take()
    await _second_poll(coordinator, session)
    return coordinator, session


def _make_slow_due(coordinator) -> None:
    coordinator._polls_since_static_refresh = coordinator._static_refresh_polls


async def test_failed_hourly_read_keeps_the_last_ports_and_led(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, session = await _primed(hass, sample_telemetry_1_dict)
    ports, led = coordinator.data.port_status, coordinator.data.led_enabled
    assert ports is not None and led is not None

    _make_slow_due(coordinator)
    with (
        patch.object(coordinator.client, "get_port_status", side_effect=OSError("boom")),
        patch.object(coordinator.client, "get_led_state", side_effect=OSError("boom")),
    ):
        await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data.port_status == ports
    assert coordinator.data.led_enabled == led
    # Не читалось: повторить в следующем опросе, не через час.
    assert coordinator._port_stale is True
    assert coordinator._led_stale is True


async def test_authentication_error_in_port_read_keeps_the_ports_stale(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, _ = await _primed(hass, sample_telemetry_1_dict)
    _make_slow_due(coordinator)
    with patch.object(
        coordinator.client, "get_port_status", side_effect=AuthenticationError("bad")
    ):
        await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert coordinator._port_stale is True


async def test_firmware_change_updates_the_registry_and_drops_the_baseline(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, session = await _primed(hass, sample_telemetry_1_dict)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=coordinator.entry.entry_id,
        identifiers={(DOMAIN, TEST_MAC)},
        sw_version="1.1.0 Build 20250710 Rel.56841",
    )

    session.values["SYSTEM.GENERAL.FW_VERSION"] = "1.2.0 Build 20260101 Rel.1"
    _make_slow_due(coordinator)
    session.set_uptime_ms(3_700_000)
    await coordinator.async_refresh()

    assert registry.async_get(device.id).sw_version == "1.2.0 Build 20260101 Rel.1"
    # Снимок разобран по старым именам столбцов: он не годится как опорный.
    assert coordinator._prev_telemetry is None
    assert not coordinator._rate_window

    # Без смены прошивки реестр не трогают, опорный снимок на месте.
    session.set_uptime_ms(3_730_000)
    await coordinator.async_refresh()
    assert coordinator._prev_telemetry is not None


async def test_setup_closes_the_client_when_the_first_poll_fails(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_MAC,
        data={CONF_HOST: TEST_HOST, CONF_PASSWORD: TEST_PASSWORD},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    client = AsyncMock(spec=PG2400PClient)
    client.host = TEST_HOST
    client.requests_made = 0
    client.get_device_info.side_effect = PG2400PConnectionError("down")

    with (
        patch("custom_components.currentlink.PG2400PClient", return_value=client),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    client.close.assert_awaited_once()


async def test_connection_error_forgets_the_per_device_list_sizes() -> None:
    client = PG2400PClient(TEST_HOST, TEST_PASSWORD, session=AsyncMock())
    client._last_did_counts = {"DIDMNG.GENERAL.MACS": 3}
    client._did_count_settled = {"DIDMNG.GENERAL.MACS"}

    with (
        patch.object(client, "_query_with_status", side_effect=PG2400PConnectionError("reset")),
        pytest.raises(PG2400PConnectionError),
    ):
        await client._query_batch(["DIDMNG.GENERAL.MACS"])

    assert client._did_count_settled == set()
    assert client._last_did_counts == {}


async def test_device_error_003_drops_the_token_so_the_next_call_logs_in_again() -> None:
    """003: другая сессия заняла адаптер, токен больше не работает; без нового входа опрос
    застревал бы на часы (12.12.2026: 6 ч после чужого входа на адаптер)."""
    from test_request_budget import _AdapterSession, _Resp

    from custom_components.currentlink.errors import ResponseFormatError

    class _Rejecting(_AdapterSession):
        reject = True

        def get(self, url, *, params=None, headers=None, **kw):
            if self.reject and headers != client_module._PREFLIGHT_HEADERS:
                self.log.append("GET 003")
                return _Resp("ERROR=003\r\n")
            return super().get(url, params=params, headers=headers, **kw)

    session = _Rejecting({"SYSTEM.GENERAL.FW_VERSION": "1.1.0"})
    client = PG2400PClient(TEST_HOST, TEST_PASSWORD, session=session)  # type: ignore[arg-type]

    with pytest.raises(ResponseFormatError):
        await client.query(["SYSTEM.GENERAL.FW_VERSION"])
    assert client._token is None

    session.reject = False
    session.take()
    assert await client.query(["SYSTEM.GENERAL.FW_VERSION"]) == {
        "SYSTEM.GENERAL.FW_VERSION": "1.1.0"
    }
    assert "POST login" in session.take()


# --- Момент загрузки адаптера переживает перезапуск HA (helpers.storage.Store) ---

DAY = 86_400.0


class TestUptimeFromKnownBoot:
    @pytest.fixture(autouse=True)
    def _base(self, sample_snapshot_1) -> None:
        self.base = sample_snapshot_1

    def _snapshot_at(self, timestamp: float, uptime: float | None):
        from dataclasses import replace

        return replace(self.base, timestamp=timestamp, uptime_seconds=uptime)

    def test_restores_whole_days_when_the_remembered_boot_still_fits(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        boot = now - (30 * 3600)  # работает 30 ч; поле показывает 6 ч
        snap = uptime_from_known_boot(self._snapshot_at(now, 6 * 3600.0), boot)
        assert snap.uptime_seconds == pytest.approx(30 * 3600)

    def test_a_reboot_since_the_boot_was_saved_keeps_the_raw_uptime(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        old_boot = now - 5 * DAY - 3600  # старая загрузка не сходится с 10 минутами uptime
        snap = uptime_from_known_boot(self._snapshot_at(now, 600.0), old_boot)
        assert snap.uptime_seconds == 600.0

    def test_boot_in_the_future_and_missing_uptime_are_ignored(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        assert (
            uptime_from_known_boot(self._snapshot_at(now, 600.0), now + 3600).uptime_seconds
            == 600.0
        )
        assert (
            uptime_from_known_boot(self._snapshot_at(now, None), now - 3600).uptime_seconds is None
        )
        # Загрузка на двое суток в будущем сошлась бы с полем, но uptime не бывает отрицательным.
        ahead = now + 2 * DAY - 600.0
        assert uptime_from_known_boot(self._snapshot_at(now, 600.0), ahead).uptime_seconds == 600.0

    def test_within_the_tolerance_of_a_wrap(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        boot = now - DAY - 120.0 - 30.0  # 30 с расхождения: допустимо
        snap = uptime_from_known_boot(self._snapshot_at(now, 120.0), boot)
        assert snap.uptime_seconds == pytest.approx(DAY + 120.0)
        far = uptime_from_known_boot(self._snapshot_at(now, 120.0), now - DAY - 120.0 - 300.0)
        assert far.uptime_seconds == 120.0


async def test_restart_of_home_assistant_keeps_the_boot_moment_of_a_long_running_adapter(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    import time

    from homeassistant.helpers.storage import Store

    from custom_components.currentlink.const import STORAGE_VERSION
    from custom_components.currentlink.coordinator import storage_key

    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    # Адаптер работает 30 ч, а поле показывает 6 ч. До перезапуска HA запомнил загрузку.
    boot = time.time() - 30 * 3600
    await Store(hass, STORAGE_VERSION, storage_key(coordinator.entry)).async_save({"boot": boot})
    session.set_uptime_ms(6 * 3600 * 1000)

    await coordinator.async_config_entry_first_refresh()

    uptime = coordinator.data.telemetry.uptime_seconds
    assert uptime == pytest.approx(30 * 3600, abs=5)
    # Оценка запросов до запуска идёт от настоящего uptime, а не от остатка за сутки.
    assert coordinator.data.requests_since_boot > 20 + 30 * 3600 / 300 * 2


async def test_first_run_saves_the_boot_moment_and_a_reboot_saves_the_new_one(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    import time

    from homeassistant.helpers.storage import Store

    from custom_components.currentlink.const import STORAGE_VERSION
    from custom_components.currentlink.coordinator import storage_key

    coordinator, session = await _primed(hass, sample_telemetry_1_dict)
    store = Store(hass, STORAGE_VERSION, storage_key(coordinator.entry))
    telemetry = coordinator.data.telemetry
    saved = (await store.async_load())["boot"]
    assert saved == pytest.approx(telemetry.timestamp - telemetry.uptime_seconds, abs=1)

    # Опрос без перезагрузки не пишет файл заново.
    with patch.object(coordinator._store, "async_save") as save:
        session.set_uptime_ms(3_530_000)
        await coordinator.async_refresh()
    save.assert_not_called()

    session.reboot(uptime_ms=5_000)
    await coordinator.async_refresh()
    assert coordinator._saved_boot == pytest.approx(time.time() - 5, abs=5)
    assert (await Store(hass, STORAGE_VERSION, storage_key(coordinator.entry)).async_load())[
        "boot"
    ] == pytest.approx(coordinator._saved_boot)


async def test_unreadable_boot_memory_is_ignored(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, _ = await _setup(hass, sample_telemetry_1_dict)
    for bad in ({"boot": "yesterday"}, {"boot": True}, [], None):
        coordinator._boot_loaded = False
        coordinator._saved_boot = None
        with patch.object(coordinator._store, "async_load", return_value=bad):
            await coordinator._async_load_boot_moment()
        assert coordinator._saved_boot is None
    coordinator._boot_loaded = False
    with patch.object(coordinator._store, "async_load", side_effect=OSError("disk")):
        await coordinator._async_load_boot_moment()  # не падает
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.last_update_success is True


async def test_removing_the_entry_deletes_the_remembered_data(hass: HomeAssistant) -> None:
    from homeassistant.helpers.storage import Store

    from custom_components.currentlink import async_remove_entry
    from custom_components.currentlink.const import STORAGE_VERSION
    from custom_components.currentlink.coordinator import storage_key

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_MAC,
        data={CONF_HOST: TEST_HOST, CONF_PASSWORD: TEST_PASSWORD},
    )
    entry.add_to_hass(hass)
    store = Store(hass, STORAGE_VERSION, storage_key(entry))
    await store.async_save({"boot": 1.0})
    assert await store.async_load() == {"boot": 1.0}

    await async_remove_entry(hass, entry)

    assert await Store(hass, STORAGE_VERSION, storage_key(entry)).async_load() is None


# --- Замечания ревью 12.12: счётчики с моментом загрузки, радиопараметры ---


class TestKnownBootCounters:
    @pytest.fixture(autouse=True)
    def _base(self, sample_snapshot_1) -> None:
        self.base = sample_snapshot_1

    def _snap(self, timestamp: float, uptime: float, pkts_tx: float):
        from dataclasses import replace

        counters = {**self.base.g9962_counters, "PKTS_TX": pkts_tx}
        return replace(
            self.base, timestamp=timestamp, uptime_seconds=uptime, g9962_counters=counters
        )

    def test_a_new_boot_at_the_same_time_of_day_is_told_apart_by_the_counters(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        # Старая загрузка 25 ч назад совпала бы с полем 1 ч по модулю суток (расхождение 5 с),
        # но счётчик сохранён на 9 000 000, а сейчас 500: адаптер перезагружался.
        boot = now - 25 * 3600 - 5.0
        snap = self._snap(now, 3600.0, 500.0)
        assert uptime_from_known_boot(snap, boot, {"PKTS_TX": 9_000_000.0}).uptime_seconds == 3600.0

    def test_growing_counters_and_files_without_counters_still_restore_the_days(self) -> None:
        from custom_components.currentlink.models import uptime_from_known_boot

        now = 1_000_000_000.0
        boot = now - 25 * 3600
        snap = self._snap(now, 3600.0, 9_500_000.0)
        saved = {"PKTS_TX": 9_000_000.0}
        assert uptime_from_known_boot(snap, boot, saved).uptime_seconds == pytest.approx(25 * 3600)
        assert uptime_from_known_boot(snap, boot, None).uptime_seconds == pytest.approx(25 * 3600)
        assert uptime_from_known_boot(snap, boot, {}).uptime_seconds == pytest.approx(25 * 3600)

    def test_remembered_counters_take_the_reset_counters_only(self) -> None:
        from custom_components.currentlink.models import remembered_counters

        counters = remembered_counters(self._snap(1.0, 1.0, 42.0))
        assert counters["PKTS_TX"] == 42.0
        assert set(counters) <= {"PKTS_TX", "PKTS_RX", "BLOCKS_TX", "BLOCKS_RX"}


async def test_counters_are_saved_with_the_slow_refresh_not_with_every_poll(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, session = await _primed(hass, sample_telemetry_1_dict)
    with patch.object(coordinator._store, "async_save") as save:
        session.set_uptime_ms(3_510_000)
        await coordinator.async_refresh()
        save.assert_not_called()

        _make_slow_due(coordinator)
        # Адаптер идёт в ногу с часами: момент загрузки не меняется, меняются только счётчики.
        session.set_uptime_ms(int(coordinator.data.telemetry.uptime_seconds * 1000) + 5_000)
        await coordinator.async_refresh()
    save.assert_called_once()
    saved = save.call_args.args[0]
    assert saved["boot"] == coordinator._saved_boot
    assert set(saved["counters"]) == {"PKTS_TX", "PKTS_RX", "BLOCKS_TX", "BLOCKS_RX"}


async def test_restart_does_not_mistake_the_next_days_boot_for_the_saved_one(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    import time

    from homeassistant.helpers.storage import Store

    from custom_components.currentlink.const import STORAGE_VERSION
    from custom_components.currentlink.coordinator import storage_key

    coordinator, session = await _setup(hass, sample_telemetry_1_dict)
    await Store(hass, STORAGE_VERSION, storage_key(coordinator.entry)).async_save(
        {
            "boot": time.time() - 25 * 3600,  # сошлось бы с полем 1 ч
            "counters": {"PKTS_TX": 9e9, "PKTS_RX": 9e9, "BLOCKS_TX": 9e9, "BLOCKS_RX": 9e9},
        }
    )
    session.set_uptime_ms(3600 * 1000)

    await coordinator.async_config_entry_first_refresh()

    assert coordinator.data.telemetry.uptime_seconds == pytest.approx(3600, abs=5)


async def test_failed_radio_settings_read_after_a_reboot_keeps_the_old_values(
    hass: HomeAssistant, sample_telemetry_1_dict: dict[str, str]
) -> None:
    coordinator, session = await _primed(hass, sample_telemetry_1_dict)
    before = coordinator.data.settings
    assert before is not None

    session.reboot(uptime_ms=5_000)
    with patch.object(coordinator.client, "get_powerline_settings", side_effect=OSError("warm-up")):
        await coordinator.async_refresh()
    assert coordinator.data.settings == before  # не unknown: прежнее значение
    assert coordinator._settings_stale is True

    session.set_uptime_ms(35_000)
    await coordinator.async_refresh()  # следующий опрос перечитывает
    assert coordinator._settings_stale is False

"""Тесты моделей данных, декодирования телеметрии и расчёта интервалов."""

from __future__ import annotations

from collections import deque
from dataclasses import FrozenInstanceError, replace

import pytest

from custom_components.currentlink.models import (
    UPTIME_WRAP_SECONDS,
    DeviceInfo,
    PeerLink,
    PG2400PData,
    PortSpeedCode,
    PortStatus,
    TelemetrySnapshot,
    adapter_rebooted,
    compute_counter_delta,
    compute_telemetry_interval,
    continue_uptime,
    decode_telemetry_snapshot,
    trim_rate_window,
    window_error_rates,
)


class TestPortStatus:
    """Тесты модели статуса портов Ethernet."""

    def test_port_status_mapping(self) -> None:
        """Проверка маппинга стандартных кодов скорости портов."""
        status = PortStatus.from_codes(0, 6)
        assert status.port1_code == 0
        assert status.port1_speed == "Disconnected"
        assert status.port2_code == 6
        assert status.port2_speed == "1000M Full"

    def test_port_status_unknown_code(self) -> None:
        """Неизвестный код скорости маппится в строку Unknown."""
        status = PortStatus.from_codes(99, 4)
        assert status.port1_speed == "Unknown (99)"
        assert status.port2_speed == "100M Full"

    def test_port_speed_enum(self) -> None:
        """Проверка значений перечисления PortSpeedCode."""
        assert PortSpeedCode.DISCONNECTED == 0
        assert PortSpeedCode.SPEED_10M_HALF == 1
        assert PortSpeedCode.SPEED_10M_FULL == 2
        assert PortSpeedCode.SPEED_100M_HALF == 3
        assert PortSpeedCode.SPEED_100M_FULL == 4
        assert PortSpeedCode.SPEED_1000M_HALF == 5
        assert PortSpeedCode.SPEED_1000M_FULL == 6


class TestDeviceInfo:
    """Тесты модели информации об устройстве."""

    def test_device_info_immutability(self) -> None:
        """Модель DeviceInfo заморожена (неизменяема)."""
        info = DeviceInfo(
            model="PG2400P",
            hw_revision="1.0",
            fw_version="1.0.3",
            mac_address="aa:bb:cc:00:11:22",
            device_name="plc-main",
            domain_name="HomeGrid",
            ip_address="192.0.2.10",
        )
        assert info.model == "PG2400P"
        with pytest.raises(FrozenInstanceError):
            info.device_name = "new_name"  # type: ignore[misc]


class TestPeerLink:
    """Тесты модели канала до пира."""

    def test_peer_link_properties(self) -> None:
        """Проверка полей и вычисляемых свойств PeerLink."""
        peer = PeerLink(
            peer_mac="aa:bb:cc:00:11:33",
            rx_rate_mbps=500,
            tx_rate_mbps=400,
            rx_raw=16000,
            tx_raw=12800,
            active=True,
        )
        assert peer.peer_mac == "aa:bb:cc:00:11:33"
        assert peer.rx_rate_mbps == 500
        assert peer.tx_rate_mbps == 400
        assert peer.rx_raw_bps == 16000
        assert peer.tx_raw_bps == 12800
        assert peer.active is True


class TestTelemetryDecoding:
    """Тесты декодирования 20 полей скрытой телеметрии G.hn Wave-2."""

    def test_telemetry_decoding_sample_1(
        self,
        sample_snapshot_1: TelemetrySnapshot,
    ) -> None:
        """Проверка распаковки значений из реального снимка телеметрии."""
        snap = sample_snapshot_1
        assert snap.xput_indicator_mbps == 365
        assert snap.attenuation_db == 43.0
        assert snap.wire_length_m == 60
        assert snap.uptime_seconds == 3385.620
        assert snap.qos_discarded_pkts == 183
        assert snap.master_losses == 1
        assert snap.g9962_counters["Bytes_TX"] == 3816290040
        assert snap.g9962_counters["Bytes_RX"] == 3475136520
        assert snap.g9962_counters["BLOCKS_TX"] == 8447504
        assert snap.g9962_counters["BLOCKS_RX"] == 7337909
        assert snap.g9962_counters["BLOCKS_RTX"] == 1795573
        assert snap.g9962_counters["BLOCKS_ERROR_RX"] == 644888
        assert snap.channel_adaptations["First Time"] == 6
        assert snap.channel_adaptations["BLER Incr"] == 21
        assert snap.channel_adaptations["UNMAPPED_1"] == 0

    def test_telemetry_special_values_uncalculated(self) -> None:
        """Затухание >= 2000 или <= 0 и длина 0 декодируются в None."""
        fields = {
            "DIDMNG.GENERAL.AVG_ATTENUATION": "0,0,2000",
            "DIDMNG.GENERAL.WIRE_LENGTH": "0,0,0",
            "FLOWMONITOR.INFO.XPUT_INDICATOR": "100",
        }
        snap = decode_telemetry_snapshot(fields)
        assert snap.attenuation_db is None
        assert snap.wire_length_m is None
        assert snap.xput_indicator_mbps == 100

    def test_telemetry_zero_attenuation_is_none(self) -> None:
        """Затухание 0 декодируется в None."""
        fields = {
            "DIDMNG.GENERAL.AVG_ATTENUATION": "0,0,0",
            "DIDMNG.GENERAL.WIRE_LENGTH": "0,0,15",
        }
        snap = decode_telemetry_snapshot(fields)
        assert snap.attenuation_db is None
        assert snap.wire_length_m == 15

    @pytest.mark.parametrize(
        ("atten", "wire", "expected_db", "expected_m"),
        [
            # Живые ответы пары адаптеров 23.11.2026: слот 0 — заглушка, свой слот — 0.
            ("0,0,245", "0,0,36", 24.5, 36),  # адаптер с DID 1, пир в слоте 2
            ("0,317,0", "0,31,0", 31.7, 31),  # адаптер с DID 2, пир в слоте 1
            # Несколько пиров: худшая линия.
            ("0,300,0,450", "0,20,0,55", 45.0, 55),
            # Пир ещё не измерен (>= 2000 или 0) при другом измеренном пире.
            ("0,2000,0,250", "0,0,0,40", 25.0, 40),
            # Мусорное значение не сдвигает слоты.
            ("0,abc,0,250", "0,x,0,40", 25.0, 40),
            # Только заглушка — значения нет.
            ("430", "60", None, None),
        ],
    )
    def test_peer_slot_does_not_depend_on_did_order(
        self,
        atten: str,
        wire: str,
        expected_db: float | None,
        expected_m: int | None,
    ) -> None:
        """Значение пира берётся из его слота, где бы он ни был: порядок DID меняется
        после каждой перезагрузки адаптера."""
        fields = {
            "DIDMNG.GENERAL.AVG_ATTENUATION": atten,
            "DIDMNG.GENERAL.WIRE_LENGTH": wire,
        }
        snap = decode_telemetry_snapshot(fields)
        assert snap.attenuation_db == expected_db
        assert snap.wire_length_m == expected_m


class TestTelemetryIntervalCalculation:
    """Тесты математики дельт телеметрии и расчёта интервальных показателей."""

    def test_telemetry_interval_exact_match(
        self,
        sample_snapshot_1: TelemetrySnapshot,
        sample_snapshot_2: TelemetrySnapshot,
    ) -> None:
        """Строгое совпадение расчёта дельт и скоростей с эталоном реверс-инжиниринга."""
        interval = compute_telemetry_interval(sample_snapshot_1, sample_snapshot_2)
        assert interval is not None

        # Длительность: 3475.580 - 3385.620 = 89.96 с
        assert interval.duration_seconds == 89.96

        # Байты и счётчики G.9962
        assert interval.tx_bytes == 247680  # 3816537720 - 3816290040
        assert interval.rx_bytes == 108000  # 3475244520 - 3475136520
        assert interval.blocks_tx == 1697  # 8449201 - 8447504
        assert interval.blocks_rx == 698  # 7338607 - 7337909
        assert interval.blocks_rtx == 1  # 1795574 - 1795573
        assert interval.blocks_error_rx == 19  # 644907 - 644888

        # Скорости (Мбит/с): 247680 * 8 / (89.96 * 1e6) = 0.0220257...
        assert interval.throughput_tx_mbps == 0.022
        assert interval.throughput_rx_mbps == 0.0096

        # Проценты повторов и ошибок:
        # Retransmission: (1 / 1697) * 100 = 0.058927... -> 0.0589%
        assert interval.retransmission_rate_pct == 0.0589
        # Receive BLER: (19 / 698) * 100 = 2.72206... -> 2.7221%
        assert interval.receive_bler_pct == 2.7221

        # Потери Master Domain
        assert interval.master_losses_delta == 0

    def test_counter_wrap_around(self) -> None:
        """32-битное переполнение счётчика без перезагрузки рассчитывает верную дельту."""
        # 4_294_900_000 -> 100_000: разница = (100_000 + 2^32 - 4_294_900_000) = 167_296
        delta = compute_counter_delta(100_000, 4_294_900_000)
        assert delta == 167296

    def test_reboot_detection_resets_interval(
        self,
        sample_snapshot_1: TelemetrySnapshot,
    ) -> None:
        """При обнаружении уменьшения аптайма compute_telemetry_interval возвращает None."""
        rebooted_snap = TelemetrySnapshot(
            timestamp=sample_snapshot_1.timestamp + 30.0,
            uptime_seconds=12.5,  # Резкий сброс аптайма после перезагрузки
            attenuation_db=43.0,
            wire_length_m=60,
            xput_indicator_mbps=350,
            g9962_counters={"Bytes_TX": 5000, "Bytes_RX": 5000},
            channel_adaptations={},
            eth_stats={},
            master_losses=0,
        )
        assert compute_telemetry_interval(sample_snapshot_1, rebooted_snap) is None

    def test_zero_or_negative_duration_returns_none(
        self,
        sample_snapshot_1: TelemetrySnapshot,
    ) -> None:
        """Интервал с нулевой или отрицательной длительностью возвращает None."""
        same_snap = sample_snapshot_1
        assert compute_telemetry_interval(same_snap, same_snap) is None


def _uptime_snap(
    timestamp: float,
    uptime: float | None,
    *,
    blocks: int = 8_000_000,
    eth_packets: int = 3_000_000,
) -> TelemetrySnapshot:
    """Снимок с uptime и счётчиками, по которым узнаётся перезагрузка."""
    return TelemetrySnapshot(
        timestamp=timestamp,
        uptime_seconds=uptime,
        attenuation_db=None,
        wire_length_m=None,
        xput_indicator_mbps=0,
        g9962_counters={"BLOCKS_TX": blocks, "BLOCKS_RX": blocks},
        channel_adaptations={},
        eth_stats={"ETHB Rx packets": eth_packets},
        master_losses=0,
    )


DAY = UPTIME_WRAP_SECONDS


class TestUptimeWrap:
    """MSEC в QOS.STATS.INFO считает по модулю суток: перенос — не перезагрузка."""

    @pytest.mark.parametrize(
        ("prev_ts", "prev_uptime", "curr_ts", "curr_raw", "expected", "rebooted"),
        [
            # Перенос между опросами раз в 30 с.
            (1000, 86_390, 1030, 20, 86_420, False),
            # Второй перенос: прошлый uptime уже непрерывный.
            (1000, DAY + 86_390, 1030, 20, 2 * DAY + 20, False),
            (1000, 5000, 1030, 5030, 5030, False),
            # Перезагрузка сразу после опроса.
            (1000, 5000, 1030, 20, 20, True),
            # Опросы падали 2 ч, адаптер перезагрузился, новый uptime больше старого.
            (1000, 1000, 8200, 3000, 3000, True),
            # Опросы падали 2 ч, адаптер работал, за это время был перенос.
            (1000, 80_000, 8200, 800, 87_200, False),
            # Трое суток без опросов, адаптер работал.
            (0, 1000, 3 * DAY + 30, 1030, 3 * DAY + 1030, False),
            # Часы HA отстали (в тестах время не идёт): uptime ушёл вперёд — не перезагрузка.
            (1000, 1000, 1000, 1100, 1100, False),
        ],
    )
    def test_continue_uptime(
        self,
        prev_ts: float,
        prev_uptime: float,
        curr_ts: float,
        curr_raw: float,
        expected: float,
        rebooted: bool,
    ) -> None:
        """Непрерывный uptime и признак перезагрузки по паре снимков."""
        prev = _uptime_snap(prev_ts, prev_uptime)
        curr = continue_uptime(prev, _uptime_snap(curr_ts, curr_raw))
        assert curr.uptime_seconds == pytest.approx(expected)
        assert adapter_rebooted(prev, curr) is rebooted
        assert (compute_telemetry_interval(prev, curr) is None) is rebooted

    def test_reboot_on_the_wrap_is_found_by_counters(self) -> None:
        """Перезагрузка ровно через сутки после загрузки неотличима по uptime от
        переноса; её выдаёт сброс счётчиков блоков и пакетов."""
        prev = _uptime_snap(1000, 86_390)
        curr = continue_uptime(prev, _uptime_snap(1030, 20, blocks=1000, eth_packets=50))
        assert curr.uptime_seconds == 20
        assert adapter_rebooted(prev, curr) is True

    def test_counter_rollover_is_not_a_reset(self) -> None:
        """32-битное переполнение счётчика блоков — не перезагрузка."""
        prev = _uptime_snap(1000, 5000, blocks=4_294_000_000)
        curr = continue_uptime(prev, _uptime_snap(1030, 5030, blocks=500_000))
        assert curr.uptime_seconds == 5030
        assert adapter_rebooted(prev, curr) is False

    def test_missing_uptime_is_left_unknown(self) -> None:
        """Без uptime перенос не считается, перезагрузку выдают только счётчики."""
        prev = _uptime_snap(1000, None)
        curr = continue_uptime(prev, _uptime_snap(1030, 20))
        assert curr.uptime_seconds == 20
        assert adapter_rebooted(prev, curr) is False
        assert adapter_rebooted(prev, _uptime_snap(1030, None, blocks=10)) is True

    def test_three_days_of_polls(self) -> None:
        """Трое суток опросов раз в 300 с с разбросом ±2 с: uptime растёт непрерывно,
        ложных перезагрузок нет."""
        boot = 500.0
        prev: TelemetrySnapshot | None = None
        for i in range(3 * 288):
            ts = boot + 1000.0 + 300.0 * i
            jitter = (i * 7) % 5 - 2  # uptime прочитан чуть раньше или позже метки времени
            raw = (ts - boot + jitter) % DAY
            curr = continue_uptime(prev, _uptime_snap(ts, raw))
            if prev is not None:
                assert adapter_rebooted(prev, curr) is False, i
            assert curr.uptime_seconds == pytest.approx(ts - boot + jitter), i
            prev = curr


class TestSlowTierCounters:
    """Ряды, которые читаются реже каждого опроса, сравниваются по времени своего чтения."""

    def test_series_not_read_again_is_not_compared(self) -> None:
        """ETHIFDRIVER перенесён из прошлого чтения: меньшее значение — не перезагрузка."""
        prev = _uptime_snap(1000, 5000, eth_packets=3_000_000)
        prev = replace(prev, key_times={"ETHIFDRIVER.STATS.INFO": 1000})
        curr = replace(
            _uptime_snap(1030, 5030, eth_packets=50),
            key_times={"ETHIFDRIVER.STATS.INFO": 1000},
        )
        assert adapter_rebooted(prev, curr) is False

    def test_series_read_again_is_compared(self) -> None:
        """Свежее чтение ETHIFDRIVER с меньшим значением — перезагрузка."""
        prev = replace(_uptime_snap(1000, 5000), key_times={"ETHIFDRIVER.STATS.INFO": 1000})
        curr = replace(
            _uptime_snap(1030, 5030, eth_packets=50),
            key_times={"ETHIFDRIVER.STATS.INFO": 1030},
        )
        assert adapter_rebooted(prev, curr) is True

    def test_rollover_floor_uses_time_between_reads_of_the_series(self) -> None:
        """Ряд прочитан в прошлый раз час назад: за такой срок счётчик мог перейти через 2^32,
        поэтому уменьшение не считается перезагрузкой (её видно по быстрым счётчикам)."""
        prev = _uptime_snap(10_000, 5000, eth_packets=4_000_000_000)
        prev = replace(prev, key_times={"ETHIFDRIVER.STATS.INFO": 6_400})
        curr = replace(
            _uptime_snap(10_030, 5030, eth_packets=50),
            key_times={"ETHIFDRIVER.STATS.INFO": 10_030},
        )
        assert adapter_rebooted(prev, curr) is False
        # Те же значения при чтении подряд за 30 с — сброс.
        prev = replace(prev, key_times={"ETHIFDRIVER.STATS.INFO": 10_000})
        assert adapter_rebooted(prev, curr) is True

    @pytest.mark.parametrize("gap", [900, 1200, 3600])
    def test_reboot_is_found_at_long_intervals(self, gap: int) -> None:
        """Интервал от ~900 с: оценка роста счётчика перекрывает весь диапазон, но падение
        с малого значения всё равно перезагрузка (раньше она не замечалась)."""
        prev = _uptime_snap(10_000, 5000, blocks=300_000_000)
        curr = _uptime_snap(10_000 + gap, 5000 + gap, blocks=1_000_000)
        assert adapter_rebooted(prev, curr) is True
        assert continue_uptime(prev, curr).uptime_seconds == 5000 + gap

    def test_fast_series_is_compared_with_the_poll_interval(self) -> None:
        """G9962 читается каждый опрос и сравнивается как прежде."""
        prev = replace(_uptime_snap(1000, 5000), key_times={"ETHIFDRIVER.STATS.INFO": 400})
        curr = replace(
            _uptime_snap(1030, 5030, blocks=10, eth_packets=3_000_000),
            key_times={"ETHIFDRIVER.STATS.INFO": 400},
        )
        assert adapter_rebooted(prev, curr) is True

    @pytest.mark.parametrize(
        ("prev_uptime", "curr_raw", "expected"),
        [
            (5000, 8600, 8600),  # час без переноса
            (DAY - 1000, 2600, DAY + 2600),  # перенос внутри часа
            (2 * DAY - 1000, 2600, 2 * DAY + 2600),  # второй перенос
        ],
    )
    def test_uptime_wrap_with_an_hourly_step(
        self, prev_uptime: float, curr_raw: float, expected: float
    ) -> None:
        """Чтение раз в час: число переполнений берётся из round((elapsed − step) / сутки)."""
        prev = _uptime_snap(10_000, prev_uptime)
        curr = continue_uptime(prev, _uptime_snap(13_600, curr_raw))
        assert curr.uptime_seconds == pytest.approx(expected)
        assert adapter_rebooted(prev, curr) is False


class TestPG2400PData:
    """Тесты агрегированной модели PG2400PData."""

    def test_plc_link_active_property(
        self,
        sample_snapshot_1: TelemetrySnapshot,
    ) -> None:
        """Свойство plc_link_active истинно при наличии хотя бы одного активного пира."""
        info = DeviceInfo(
            hw_revision="1.0",
            fw_version="1.0.3",
            mac_address="aa:bb:cc:00:11:22",
            device_name="plc-main",
            domain_name="HomeGrid",
            ip_address="192.0.2.10",
        )
        data_no_peers = PG2400PData(
            device_info=info,
            peers=[],
            port_status=None,
            telemetry=sample_snapshot_1,
        )
        assert data_no_peers.plc_link_active is False

        data_active_peer = PG2400PData(
            device_info=info,
            peers=[
                PeerLink(
                    peer_mac="aa:bb:cc:00:11:33",
                    rx_rate_mbps=500,
                    tx_rate_mbps=400,
                    active=True,
                )
            ],
            port_status=None,
            telemetry=sample_snapshot_1,
        )
        assert data_active_peer.plc_link_active is True


def _blocks_snap(timestamp: float, tx: int, rtx: int, rx: int, err: int) -> TelemetrySnapshot:
    return replace(
        _uptime_snap(timestamp, timestamp),
        g9962_counters={
            "BLOCKS_TX": tx,
            "BLOCKS_RTX": rtx,
            "BLOCKS_RX": rx,
            "BLOCKS_ERROR_RX": err,
        },
    )


class TestErrorRateWindow:
    """Доли ретрансляций и ошибочных блоков считаются по окну в несколько минут."""

    def test_rates_from_first_to_last_snapshot(self) -> None:
        window = [_blocks_snap(0, 1000, 100, 2000, 400), _blocks_snap(300, 2000, 300, 4000, 1000)]
        assert window_error_rates(window) == (20.0, 30.0, 300.0)

    def test_needs_two_snapshots_and_a_positive_span(self) -> None:
        snap = _blocks_snap(0, 1000, 100, 2000, 400)
        assert window_error_rates([snap]) is None
        assert window_error_rates([snap, snap]) is None

    def test_missing_counter_gives_none(self) -> None:
        first = _blocks_snap(0, 1000, 100, 2000, 400)
        last = replace(_blocks_snap(300, 2000, 300, 4000, 1000), g9962_counters={"BLOCKS_TX": 1})
        assert window_error_rates([first, last]) is None

    def test_no_blocks_means_zero_rates(self) -> None:
        snap = _blocks_snap(0, 10, 0, 10, 0)
        assert window_error_rates([snap, replace(snap, timestamp=300)]) == (0.0, 0.0, 300.0)

    def test_window_keeps_newest_baseline_at_least_min_seconds_old(self) -> None:
        window: deque[TelemetrySnapshot] = deque()
        for i in range(0, 40):  # опрос раз в 30 с
            trim_rate_window(window, _blocks_snap(30.0 * i, i, 0, i, 0), 300.0)
            span = window[-1].timestamp - window[0].timestamp
            assert span <= 300.0 + 30.0
            if i >= 10:
                assert span >= 300.0
        assert len(window) == 11  # базовый снимок на 300 с раньше последнего

    def test_young_window_uses_what_it_has(self) -> None:
        window: deque[TelemetrySnapshot] = deque()
        for i in range(3):
            trim_rate_window(window, _blocks_snap(30.0 * i, i, 0, i, 0), 300.0)
        assert len(window) == 3

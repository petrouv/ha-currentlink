"""Изолированные юнит-тесты асинхронного клиента PG2400PClient."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace, TracebackType
from typing import Any

import aiohttp
import pytest

from custom_components.currentlink import models as models_module
from custom_components.currentlink.client import (
    DEFAULT_TIMEOUT,
    ENTITY_FETCH_KEYS,
    FIXED_FIELD_COUNTS,
    LED_ENABLE_KEY,
    LOGIN_PASSWORD_KEY,
    MAX_BATCH_REPLY_BYTES,
    PORT_STATUS_FETCH,
    REBOOT_KEY,
    REBOOT_SCHEDULE_FETCH,
    REPLY_HEADER_BYTES,
    TELEMETRY_DESC_KEYS,
    TELEMETRY_KEYS,
    TELEMETRY_VALUE_KEYS,
    PG2400PClient,
    plan_batches,
    wanted_fetch_keys,
)
from custom_components.currentlink.errors import (
    AuthenticationError,
    ConnectionTimeoutError,
    PG2400PConnectionError,
    ResponseFormatError,
    TokenExpiredError,
)
from custom_components.currentlink.protocol import (
    compute_password_hash,
)


class _FakeResp:
    """Имитатор ответа aiohttp.ClientResponse."""

    def __init__(self, status: int, text_body: str) -> None:
        self.status = status
        self._text = text_body

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        return False


class _FakeSession:
    """Имитатор aiohttp.ClientSession с детерминированной очередью ответов."""

    def __init__(self, scripted: list[tuple[int, str] | Exception]) -> None:
        self._scripted = list(scripted)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        if not self._scripted:
            raise RuntimeError(f"Unexpected GET call to {url}, queue is empty")
        item = self._scripted.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return _FakeResp(status, body)

    def post(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        if not self._scripted:
            raise RuntimeError(f"Unexpected POST call to {url}, queue is empty")
        item = self._scripted.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return _FakeResp(status, body)

    async def close(self) -> None:
        self.closed = True


class _KeyedSession:
    """Отвечает на GET значениями запрошенных ключей, как адаптер.

    reply_limit повторяет поведение прошивки 1.1.0: ключ, строка которого не влезает
    в ответ, пропускается, а статус становится ERROR=009. crash_above — перезагрузка
    адаптера от слишком большого ответа (525 Б на 1.1.0): соединение рвётся без ответа.
    """

    closed = False

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.requests: list[list[str]] = []
        self.replies: list[str] = []
        self.reply_sizes: list[int] = []
        self.reply_limit: int | None = None
        self.status = "000"
        self.omit: set[str] = set()
        self.errors: dict[int, Exception] = {}
        self.crash_above: int | None = None
        self.crashes = 0
        self.force_009_on_batches = False

    def get(self, url: str, *, params: Any = None, **_: Any) -> _FakeResp:
        keys = [k for k, _ in params[1:]]
        index = len(self.requests)
        self.requests.append(keys)
        if index in self.errors:
            raise self.errors.pop(index)
        status = self.status
        lines: list[str] = []
        size = len(f"ERROR={status}\r\n")
        for key in keys:
            if key in self.omit:
                continue
            line = f"{key}={self.values[key]}\r\n"
            if self.reply_limit is not None and size + len(line) > self.reply_limit:
                status = "009"
                continue
            lines.append(line)
            size += len(line)
        if self.force_009_on_batches and len(keys) > 1:
            status = "009"
        reply = f"ERROR={status}\r\n" + "".join(lines)
        if self.crash_above is not None and len(reply.encode()) > self.crash_above:
            self.crashes += 1
            raise aiohttp.ServerDisconnectedError()
        self.replies.append(reply)
        self.reply_sizes.append(len(reply.encode()))
        return _FakeResp(200, reply)

    async def close(self) -> None:
        self.closed = True


class TestClientHostValidation:
    """Тесты валидации хоста при создании клиента."""

    @pytest.mark.parametrize(
        "invalid_host",
        [
            "",
            "   ",
            "http://192.0.2.10",
            "https://192.0.2.10",
            "192.0.2.10/path",
            "192.0.2.10:80#frag",
            "192.0.2.10?param=1",
            "192.0.2.10 with space",
        ],
    )
    def test_client_rejects_invalid_host(self, invalid_host: str) -> None:
        """Клиент отклоняет некорректный хост до выполнения запросов."""
        with pytest.raises(ValueError):
            PG2400PClient(host=invalid_host, password="secret")

    def test_client_strips_valid_host(self) -> None:
        """Корректный хост с окружающими пробелами нормализуется."""
        client = PG2400PClient(host="  192.0.2.10  ", password="secret")
        assert client.host == "192.0.2.10"
        assert client.timeout == DEFAULT_TIMEOUT


class TestClientSessionLifecycle:
    """Тесты управления жизненным циклом сессии aiohttp."""

    @pytest.mark.asyncio
    async def test_session_lifecycle_external_not_closed(self) -> None:
        """Внешняя сессия (из Home Assistant) не закрывается при client.close()."""
        session = _FakeSession([])
        client = PG2400PClient(host="192.0.2.10", password="secret", session=session)  # type: ignore[arg-type]
        await client.close()
        assert session.closed is False

    @pytest.mark.asyncio
    async def test_session_lifecycle_internal_is_closed(self) -> None:
        """Внутренняя сессия закрывается при client.close()."""
        client = PG2400PClient(host="192.0.2.10", password="secret", session=None)
        session = await client._get_session()
        assert client._owns_session is True
        await client.close()
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_client_async_context_manager(self) -> None:
        """Клиент работает как асинхронный контекстный менеджер."""
        client = PG2400PClient(host="192.0.2.10", password="secret", session=None)
        async with client as c:
            session = await c._get_session()
            assert session.closed is False
        assert session.closed is True


class TestClientAuthentication:
    """Тесты аутентификации и механизма Session Warmup Retry."""

    @pytest.mark.asyncio
    async def test_login_success(self) -> None:
        """Успешный вход: Preflight GET / + Login POST / с хэшем пароля."""
        session = _FakeSession(
            [
                (200, "<html>SPA</html>"),  # Preflight
                (200, "ERROR=000\r\nTOKEN=token-abc-123\r\n"),  # Login POST
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="MyPassword", session=session)  # type: ignore[arg-type]
        token = await client.login()

        assert token == "token-abc-123"
        assert client.authenticated is True
        assert len(session.calls) == 2
        assert session.calls[0]["method"] == "GET"
        assert session.calls[1]["method"] == "POST"
        assert session.calls[1]["data"] == {LOGIN_PASSWORD_KEY: compute_password_hash("MyPassword")}

    @pytest.mark.asyncio
    async def test_login_session_warmup_retry(self) -> None:
        """При коде ERROR=004 на первом входе выполняется повторный preflight + login."""
        session = _FakeSession(
            [
                (200, "<html>SPA</html>"),  # Preflight 1
                (200, "ERROR=004\r\n"),  # Login POST 1 (Warmup)
                (200, "<html>SPA</html>"),  # Preflight 2
                (200, "ERROR=000\r\nTOKEN=warmup-token-777\r\n"),  # Login POST 2 (Success)
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="MyPassword", session=session)  # type: ignore[arg-type]
        token = await client.login()

        assert token == "warmup-token-777"
        assert client.authenticated is True
        assert len(session.calls) == 4

    @pytest.mark.asyncio
    async def test_login_invalid_password_raises_auth_error(self) -> None:
        """Неверный пароль (ERROR=006) вызывает AuthenticationError с числом попыток."""
        session = _FakeSession(
            [
                (200, "<html>SPA</html>"),
                (200, "ERROR=006\r\nLOGIN_TIMES=3\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="wrong", session=session)  # type: ignore[arg-type]
        with pytest.raises(AuthenticationError) as exc_info:
            await client.login()

        assert exc_info.value.login_attempts == 3
        assert "rejected password" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_login_missing_token_raises_format_error(self) -> None:
        """Ответ ERROR=000 без поля TOKEN вызывает ResponseFormatError."""
        session = _FakeSession(
            [
                (200, "<html>SPA</html>"),
                (200, "ERROR=000\r\nSOMETHING_ELSE=1\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        with pytest.raises(ResponseFormatError, match="missing TOKEN"):
            await client.login()


class TestClientQueryAndPost:
    """Тесты выполнения запросов query и post."""

    @pytest.mark.asyncio
    async def test_query_empty_keys_returns_empty(self) -> None:
        """Запрос без ключей возвращает пустой словарь без вызова сети."""
        session = _FakeSession([])
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        result = await client.query([])
        assert result == {}
        assert len(session.calls) == 0

    @pytest.mark.asyncio
    async def test_query_success_with_active_token(self) -> None:
        """Выполнение query с уже сохранённым токеном."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\nKEY1=VAL1\r\nKEY2=VAL2\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        result = await client.query(["KEY1", "KEY2"])
        assert result == {"KEY1": "VAL1", "KEY2": "VAL2"}
        assert len(session.calls) == 1
        assert session.calls[0]["params"] == [
            ("_t", "valid-tok"),
            ("KEY1", ""),
            ("KEY2", ""),
        ]

    @pytest.mark.asyncio
    async def test_query_omitted_key_raises_format_error(self) -> None:
        """Если адаптер опустил запрошенный ключ, поднимается ResponseFormatError."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\nKEY1=VAL1\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        with pytest.raises(ResponseFormatError, match="omitted requested key"):
            await client.query(["KEY1", "MISSING_KEY"])

    @pytest.mark.asyncio
    async def test_post_success_with_active_token(self) -> None:
        """Выполнение post с активным токеном передает параметры формы."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\nRESULT=OK\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        res = await client.post({"COMMAND": "test"})
        assert res == {"RESULT": "OK"}
        assert session.calls[0]["params"] == {"_t": "valid-tok"}
        assert session.calls[0]["data"] == {"COMMAND": "test"}


class TestClientAutoReconnectAndDeadlockFree:
    """Тесты прозрачного обновления протухшего токена и защиты от дедлока."""

    @pytest.mark.asyncio
    async def test_query_relogin_on_token_expiry_no_deadlock(self) -> None:
        """Протухание токена (ERROR=004) в query() выполняет re-login без дедлока."""
        session = _FakeSession(
            [
                (200, "ERROR=004\r\n"),  # 1. Запрос со старым токеном -> 004
                (200, "<html>SPA</html>"),  # 2. Re-login Preflight
                (200, "ERROR=000\r\nTOKEN=fresh-token\r\n"),  # 3. Re-login POST
                (200, "ERROR=000\r\nSYSTEM.PRODUCTION.HW_PRODUCT=PG2400P\r\n"),  # 4. Повтор запроса
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "stale-token"

        result = await asyncio.wait_for(
            client.query(["SYSTEM.PRODUCTION.HW_PRODUCT"]),
            timeout=3.0,
        )
        assert result["SYSTEM.PRODUCTION.HW_PRODUCT"] == "PG2400P"
        assert client._token == "fresh-token"
        assert len(session.calls) == 4

    @pytest.mark.asyncio
    async def test_token_expiry_fails_fast_on_repeated_error(self) -> None:
        """Если после re-login адаптер снова возвращает ERROR=004, поднимается TokenExpiredError."""
        session = _FakeSession(
            [
                (200, "ERROR=004\r\n"),  # 1. Запрос -> 004
                (200, "<html>SPA</html>"),  # 2. Re-login Preflight
                (200, "ERROR=000\r\nTOKEN=token2\r\n"),  # 3. Re-login POST
                (200, "ERROR=004\r\n"),  # 4. Повторный запрос снова 004!
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "token1"

        with pytest.raises(TokenExpiredError):
            await asyncio.wait_for(client.query(["KEY1"]), timeout=3.0)


class TestClientDomainMethods:
    """Тесты высокоуровневых методов предметной области."""

    @pytest.mark.asyncio
    async def test_get_device_info(self) -> None:
        """get_device_info считывает и нормализует поля адаптера."""
        session = _KeyedSession(
            {
                "SYSTEM.PRODUCTION.HW_PRODUCT": "PG2400P",
                "SYSTEM.PRODUCTION.HW_REVISION": "1.0",
                "SYSTEM.GENERAL.FW_VERSION": "1.0.3 Build 20221213",
                "SYSTEM.PRODUCTION.MAC_ADDR": "AA:BB:CC:00:11:22",
                "NODE.GENERAL.DEVICE_NAME": "plc-main",
                "NODE.GENERAL.DOMAIN_NAME": "HomeGrid",
            }
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        info = await client.get_device_info()
        assert info.model == "PG2400P"
        assert info.hw_revision == "1.0"
        assert info.fw_version == "1.0.3 Build 20221213"
        assert info.mac_address == "aa:bb:cc:00:11:22"
        assert info.device_name == "plc-main"
        assert info.domain_name == "HomeGrid"
        assert info.ip_address == "192.0.2.10"

    @pytest.mark.asyncio
    async def test_get_peers_filters_dummy_and_local_mac(self) -> None:
        """get_peers фильтрует нулевой MAC и MAC локального адаптера, деля rate на 32."""
        session = _KeyedSession(
            {
                "SYSTEM.PRODUCTION.MAC_ADDR": "aa:bb:cc:00:11:22",
                "DIDMNG.GENERAL.MACS": "00:00:00:00:00:00,aa:bb:cc:00:11:22,aa:bb:cc:00:11:33",
                "DIDMNG.GENERAL.RX_BPS": "0,0,16000",
                "DIDMNG.GENERAL.TX_BPS": "0,0,12800",
            }
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        peers = await client.get_peers()
        assert len(peers) == 1
        peer = peers[0]
        assert peer.peer_mac == "aa:bb:cc:00:11:33"
        assert peer.rx_raw == 16000
        assert peer.tx_raw == 12800
        assert peer.rx_rate_mbps == 500  # 16000 // 32
        assert peer.tx_rate_mbps == 400  # 12800 // 32
        assert peer.active is True

    @pytest.mark.asyncio
    async def test_get_peers_unequal_lengths_raises(self) -> None:
        """Несовпадение длин списков MAC и скоростей вызывает ResponseFormatError."""
        session = _KeyedSession(
            {
                "SYSTEM.PRODUCTION.MAC_ADDR": "aa:bb:cc:00:11:22",
                "DIDMNG.GENERAL.MACS": "00:00:00:00:00:00,aa:bb:cc:00:11:22",
                "DIDMNG.GENERAL.RX_BPS": "0",
                "DIDMNG.GENERAL.TX_BPS": "0,0",
            }
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        with pytest.raises(ResponseFormatError, match="unequal lengths"):
            await client.get_peers()

    @pytest.mark.asyncio
    async def test_get_peers_non_integer_rates_raises(self) -> None:
        """Нечисловые значения в массивах скоростей вызывают ResponseFormatError."""
        session = _KeyedSession(
            {
                "SYSTEM.PRODUCTION.MAC_ADDR": "aa:bb:cc:00:11:22",
                "DIDMNG.GENERAL.MACS": "00:00:00:00:00:00,aa:bb:cc:00:11:22",
                "DIDMNG.GENERAL.RX_BPS": "0,NaN",
                "DIDMNG.GENERAL.TX_BPS": "0,0",
            }
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        with pytest.raises(ResponseFormatError, match="non-integer"):
            await client.get_peers()

    @pytest.mark.asyncio
    async def test_set_led(self) -> None:
        """Включение и выключение LED отправляет соответствующие значения."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\n"),  # True -> "1"
                (200, "ERROR=000\r\n"),  # False -> "0"
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        assert await client.set_led(True) is True
        assert session.calls[0]["data"] == {LED_ENABLE_KEY: "YES"}

        assert await client.set_led(False) is True
        assert session.calls[1]["data"] == {LED_ENABLE_KEY: "NO"}

    @pytest.mark.asyncio
    async def test_reboot_success(self) -> None:
        """Перезагрузка отправляет HW_RESET=1 и возвращает True."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        assert await client.reboot() is True
        assert session.calls[0]["data"] == {REBOOT_KEY: "1"}

    @pytest.mark.asyncio
    async def test_reboot_catches_connection_reset(self) -> None:
        """При разрыве сокета во время перезагрузки клиент возвращает True."""
        session = _FakeSession(
            [
                aiohttp.ClientConnectionResetError("Connection reset by peer"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        assert await client.reboot() is True

    @pytest.mark.asyncio
    async def test_get_telemetry_first_call_batches_known_keys(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """Первый get_telemetry: ключи с известным числом полей идут пакетами, списки по
        устройствам и описания — по одному. 5 запросов значений + 4 описания."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        snapshot = await client.get_telemetry()

        assert len(session.requests) == 9, session.requests
        assert sorted(k for r in session.requests for k in r) == sorted(TELEMETRY_KEYS)
        assert ["DIDMNG.GENERAL.AVG_ATTENUATION"] in session.requests
        assert ["DIDMNG.GENERAL.WIRE_LENGTH"] in session.requests
        for key in TELEMETRY_DESC_KEYS:
            assert [key] in session.requests
        assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES
        assert snapshot.attenuation_db == 43.0
        assert snapshot.wire_length_m == 60
        assert snapshot.xput_indicator_mbps == 365
        assert snapshot.g9962_counters["Bytes_TX"] == 3816290040

    @pytest.mark.asyncio
    async def test_get_telemetry_caches_descriptions(
        self,
        sample_telemetry_1_dict: dict[str, str],
        sample_telemetry_2_dict: dict[str, str],
    ) -> None:
        """Когда длины списков DIDMNG.* устоялись (два чтения без роста), get_telemetry
        читает 9 ключей значений тремя пакетами, описания — из кэша."""
        session = _KeyedSession(dict(sample_telemetry_1_dict))
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        await client.get_telemetry()
        session.requests.clear()
        await client.get_telemetry()
        # Второй вызов: списки DIDMNG.* ещё по одному (первое чтение не с чем сравнить).
        assert len(session.requests) == 5, session.requests
        session.values.update(sample_telemetry_2_dict)
        session.requests.clear()
        session.reply_sizes.clear()
        snapshot = await client.get_telemetry()

        assert len(session.requests) == 3, session.requests
        assert sorted(k for r in session.requests for k in r) == sorted(TELEMETRY_VALUE_KEYS)
        assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES
        assert snapshot.g9962_counters["Bytes_TX"] == 3816537720
        for key in TELEMETRY_DESC_KEYS:
            assert snapshot.raw_fields[key] == sample_telemetry_1_dict[key]

    @pytest.mark.asyncio
    async def test_failed_description_read_is_retried(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """Сбой посреди чтения описаний не оставляет неполный кэш: следующий вызов
        читает все описания заново."""
        session = _KeyedSession(sample_telemetry_1_dict)
        # Запросы 0-4 — значения, 5 — первое описание, 6 — сбой.
        session.errors[6] = aiohttp.ClientConnectionError("reset")
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        with pytest.raises(PG2400PConnectionError):
            await client.get_telemetry()
        session.requests.clear()

        snapshot = await client.get_telemetry()
        # 3 пакета + 2 списка DIDMNG.* по одному (их длина прочитана лишь однажды).
        assert len(session.requests) == 5 + len(TELEMETRY_DESC_KEYS)
        assert snapshot.g9962_counters["Bytes_TX"] == 3816290040

    @pytest.mark.asyncio
    async def test_uptime_wrap_does_not_reread_descriptions(
        self,
        sample_telemetry_1_dict: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Через сутки MSEC в QOS.STATS.INFO обнуляется без перезагрузки: uptime
        продолжается, описания не перечитываются. После настоящей перезагрузки —
        перечитываются."""
        clock = [1000.0]
        monkeypatch.setattr(models_module, "time", SimpleNamespace(time=lambda: clock[0]))
        session = _KeyedSession(dict(sample_telemetry_1_dict))
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        def poll_at(ts: float, uptime_ms: int) -> None:
            clock[0] = ts
            fields = session.values["QOS.STATS.INFO"].split(",")
            fields[1] = str(uptime_ms)
            session.values["QOS.STATS.INFO"] = ",".join(fields)
            session.requests.clear()

        def descriptions_read() -> bool:
            return any([key] in session.requests for key in TELEMETRY_DESC_KEYS)

        poll_at(1000.0, 86_390_000)
        await client.get_telemetry()
        poll_at(1030.0, 20_000)
        snapshot = await client.get_telemetry()
        assert snapshot.uptime_seconds == 86_420.0
        assert not descriptions_read()

        poll_at(1060.0, 5_000)
        snapshot = await client.get_telemetry()
        assert snapshot.uptime_seconds == 5.0
        assert descriptions_read()

    @pytest.mark.asyncio
    async def test_invalidate_telemetry_descriptions(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """invalidate_telemetry_descriptions() заставляет перечитать описания."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        await client.get_telemetry()
        client.invalidate_telemetry_descriptions()
        session.requests.clear()
        await client.get_telemetry()
        # 3 пакета + 2 списка DIDMNG.* по одному (их длина прочитана лишь однажды).
        assert len(session.requests) == 5 + len(TELEMETRY_DESC_KEYS)

    @pytest.mark.asyncio
    async def test_reply_overflow_rereads_dropped_keys_one_by_one(
        self,
        sample_telemetry_1_dict: dict[str, str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Если ответ не влез в буфер, адаптер отвечает ERROR=009 и выкидывает ключи
        (как прошивка 1.1.0). Клиент дочитывает их по одному и пишет предупреждение."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"
        await client.get_telemetry()
        await client.get_telemetry()

        session.reply_limit = 200
        session.requests.clear()
        session.replies.clear()
        snapshot = await client.get_telemetry()

        batches = [r for r in session.requests if len(r) > 1]
        dropped = [
            key
            for request, reply in zip(session.requests, session.replies, strict=True)
            if len(request) > 1 and reply.startswith("ERROR=009")
            for key in request
            if f"\r\n{key}=" not in reply
        ]
        singles = [r[0] for r in session.requests if len(r) == 1]
        assert len(batches) == 3, session.requests
        assert dropped, session.replies
        # Дочитываются ровно выпавшие ключи, по одному на запрос.
        assert singles == dropped
        for key in TELEMETRY_VALUE_KEYS:
            assert snapshot.raw_fields[key] == sample_telemetry_1_dict[key], key
        assert "did not fit the adapter buffer" in caplog.text
        assert snapshot.g9962_counters["Bytes_TX"] == 3816290040
        assert (
            snapshot.raw_fields["ETHIFDRIVER.STATS.INFO"]
            == (sample_telemetry_1_dict["ETHIFDRIVER.STATS.INFO"])
        )

    @pytest.mark.asyncio
    async def test_single_key_overflow_raises(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """ERROR=009 на одиночном ключе — ошибка опроса, а не молча пропущенное значение."""
        session = _KeyedSession(sample_telemetry_1_dict)
        session.reply_limit = 40
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        with pytest.raises(ResponseFormatError, match="009"):
            await client.get_telemetry()

    @pytest.mark.asyncio
    async def test_batch_with_other_error_raises(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """Ошибка, отличная от 009, на пакете не маскируется дочитыванием."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"
        await client.get_telemetry()

        session.status = "002"
        with pytest.raises(ResponseFormatError, match="002"):
            await client.get_telemetry()

    @pytest.mark.asyncio
    async def test_batch_ok_status_with_missing_key_raises(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """ERROR=000 без запрошенного ключа — ошибка формата, как и для одиночного запроса."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"
        await client.get_telemetry()

        session.omit.add("QOS.STATS.CHANNEL_INFO")
        with pytest.raises(ResponseFormatError, match="omitted"):
            await client.get_telemetry()

    @pytest.mark.asyncio
    async def test_worst_case_estimate_covers_real_reply_lines(
        self,
        sample_telemetry_1_dict: dict[str, str],
    ) -> None:
        """Оценка худшего случая не меньше настоящей строки ответа для каждого ключа значений."""
        session = _KeyedSession(sample_telemetry_1_dict)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"
        await client.get_telemetry()
        await client.get_telemetry()

        for key in TELEMETRY_VALUE_KEYS:
            estimate = client._worst_case_line_bytes(key)
            assert estimate is not None, key
            real = len(f"{key}={sample_telemetry_1_dict[key]}\r\n".encode())
            assert real <= estimate, (key, real, estimate)

    @pytest.mark.asyncio
    async def test_large_network_splits_peer_lists(self) -> None:
        """В сети из 16 устройств списки DIDMNG.* делятся на несколько запросов, и худший
        случай каждого ответа укладывается в бюджет."""
        macs = ["00:00:00:00:00:00", "aa:bb:cc:00:11:22"] + [
            f"aa:bb:cc:00:22:{i:02x}" for i in range(14)
        ]
        values = {
            "SYSTEM.PRODUCTION.MAC_ADDR": "aa:bb:cc:00:11:22",
            "DIDMNG.GENERAL.MACS": ",".join(macs),
            "DIDMNG.GENERAL.RX_BPS": ",".join(["0", "0"] + ["4294967295"] * 14),
            "DIDMNG.GENERAL.TX_BPS": ",".join(["0", "0"] + ["4294967295"] * 14),
        }
        session = _KeyedSession(values)
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"

        await client.get_peers()
        assert len(session.requests) == 4  # длины списков ещё неизвестны
        await client.get_peers()
        assert len(session.requests) == 8  # прочитаны один раз — ещё не устоялись
        session.requests.clear()
        session.reply_sizes.clear()

        peers = await client.get_peers()
        assert len(peers) == 14
        assert len(session.requests) > 1
        for request in session.requests:
            worst = REPLY_HEADER_BYTES + sum(client._worst_case_line_bytes(k) or 0 for k in request)
            assert worst <= MAX_BATCH_REPLY_BYTES, request
        # Реальные ответы, разумеется, тоже.
        assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES

    @pytest.mark.asyncio
    async def test_logout(self) -> None:
        """logout отправляет команду завершения сессии и сбрасывает токен."""
        session = _FakeSession(
            [
                (200, "ERROR=000\r\n"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "token-to-close"

        await client.logout()
        assert client.authenticated is False
        assert client._token is None
        assert session.calls[0]["data"] == {"COMMAND": "logout"}
        assert session.calls[0]["params"] == {"_t": "token-to-close"}


class TestClientNetworkErrors:
    """Тесты обработки сетевых сбоев и таймаутов."""

    @pytest.mark.asyncio
    async def test_raw_get_timeout_raises_connection_timeout_error(self) -> None:
        """Таймаут сокета преобразуется в ConnectionTimeoutError."""
        session = _FakeSession(
            [
                TimeoutError("Socket read timeout"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        with pytest.raises(ConnectionTimeoutError, match="Timeout communicating"):
            await client.login()

    @pytest.mark.asyncio
    async def test_raw_get_client_error_raises_connection_error(self) -> None:
        """Сетевая ошибка aiohttp преобразуется в PG2400PConnectionError."""
        session = _FakeSession(
            [
                aiohttp.ClientConnectionError("Host unreachable"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        with pytest.raises(PG2400PConnectionError, match="Network error communicating"):
            await client.login()

    @pytest.mark.asyncio
    async def test_raw_get_http_500_raises_connection_error(self) -> None:
        """HTTP-статус != 200 вызывает PG2400PConnectionError."""
        session = _FakeSession(
            [
                (500, "Internal Server Error"),
            ]
        )
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        with pytest.raises(PG2400PConnectionError, match="HTTP 500"):
            await client.login()


class TestPlanBatches:
    """Раскладка ключей по запросам с учётом буфера ответа адаптера."""

    def test_respects_budget_and_keeps_every_key(self) -> None:
        sizes = {"A": 300, "B": 200, "C": 150, "D": 100, "E": 40}
        batches = plan_batches(list(sizes), sizes, budget=400)
        assert sorted(k for b in batches for k in b) == sorted(sizes)
        assert all(sum(sizes[k] for k in b) <= 400 for b in batches)
        assert len(batches) == 2

    def test_unknown_size_is_read_alone(self) -> None:
        sizes: dict[str, int | None] = {"A": 10, "B": None, "C": 10}
        batches = plan_batches(["A", "B", "C"], sizes, budget=400)
        assert ["B"] in batches
        assert ["A", "C"] in batches

    def test_oversized_key_gets_own_batch(self) -> None:
        sizes = {"A": 500, "B": 10}
        batches = plan_batches(["A", "B"], sizes, budget=400)
        assert ["A"] in batches
        assert ["B"] in batches

    def test_keys_keep_original_order_inside_batch(self) -> None:
        sizes = {"A": 10, "B": 30, "C": 20}
        assert plan_batches(["A", "B", "C"], sizes, budget=400) == [["A", "B", "C"]]


# Измерено на прошивке 1.1.0 (23.11.2026): полные ответы до 522 Б, ответ на 525 Б
# перезагрузил адаптер. Тесты держат ответы не выше 512 Б с худшими значениями полей.
MEASURED_SAFE_REPLY_BYTES = 512
_LOCAL_MAC = "aa:bb:cc:00:11:22"
_MAX_U32 = "4294967295"
_DID_NUMBER_KEYS = (
    "DIDMNG.GENERAL.AVG_ATTENUATION",
    "DIDMNG.GENERAL.WIRE_LENGTH",
    "DIDMNG.GENERAL.RX_BPS",
    "DIDMNG.GENERAL.TX_BPS",
)


def _set_worst_values(values: dict[str, str], devices: int) -> None:
    """Худшие по длине значения: 10-значные счётчики и devices записей DID."""
    for key, count in FIXED_FIELD_COUNTS.items():
        values[key] = ",".join([_MAX_U32] * count)
    values["SYSTEM.PRODUCTION.MAC_ADDR"] = _LOCAL_MAC
    macs = ["00:00:00:00:00:00", _LOCAL_MAC] + [
        f"aa:bb:cc:00:22:{i:02x}" for i in range(devices - 2)
    ]
    values["DIDMNG.GENERAL.MACS"] = ",".join(macs)
    for key in _DID_NUMBER_KEYS:
        values[key] = ",".join(["0", "0"] + [_MAX_U32] * (devices - 2))


def _batch_reply_sizes(session: _KeyedSession) -> list[int]:
    """Размеры ответов на запросы из нескольких ключей (без обрывов в журнале)."""
    return [
        size
        for request, size in zip(session.requests, session.reply_sizes, strict=True)
        if len(request) > 1
    ]


class TestReplySizeSafety:
    """Ответ адаптера не должен дорасти до размера, который его перезагружает."""

    @staticmethod
    def _client(values: dict[str, str]) -> tuple[PG2400PClient, _KeyedSession]:
        session = _KeyedSession(values)
        session.crash_above = MEASURED_SAFE_REPLY_BYTES
        client = PG2400PClient(host="192.0.2.10", password="pass", session=session)  # type: ignore[arg-type]
        client._token = "valid-tok"
        return client, session

    @staticmethod
    async def _poll(client: PG2400PClient) -> None:
        await client.get_telemetry()
        await client.get_peers()

    def test_fixed_field_counts_match_firmware(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Таблица числа столбцов совпадает с ответами прошивки: по ней планируется
        уже первый опрос, когда ни одного значения ещё не видно."""
        for key, count in FIXED_FIELD_COUNTS.items():
            if key == "SYSTEM.PRODUCTION.MAC_ADDR":
                continue
            assert sample_telemetry_1_dict[key].count(",") + 1 == count, key
        client = PG2400PClient(host="192.0.2.10", password="pass")
        # Самое длинное число — "-2147483648" (знак и 10 цифр), MAC — 17 символов.
        for key, count in FIXED_FIELD_COUNTS.items():
            field = "aa:bb:cc:dd:ee:ff" if key.endswith("MAC_ADDR") else "-2147483648"
            real = len(f"{key}={','.join([field] * count)}\r\n")
            estimate = client._worst_case_line_bytes(key)
            assert estimate is not None and estimate >= real, (key, estimate, real)

    @pytest.mark.asyncio
    # С 27 устройств даже одиночный ответ DIDMNG.GENERAL.MACS длиннее 512 Б —
    # такую сеть безопасно не прочитать ни пакетом, ни по одному ключу.
    @pytest.mark.parametrize("devices", [2, 3, 8, 16, 26])
    async def test_worst_case_values_stay_below_measured_limit(
        self, sample_telemetry_1_dict: dict[str, str], devices: int
    ) -> None:
        """С худшими значениями всех полей ни один пакетный ответ не выходит за 450 Б,
        а одиночный — за измеренный предел, от первого опроса до устоявшегося."""
        values = dict(sample_telemetry_1_dict)
        _set_worst_values(values, devices)
        client, session = self._client(values)
        for _ in range(4):
            await self._poll(client)
        assert session.crashes == 0
        assert max(_batch_reply_sizes(session)) <= MAX_BATCH_REPLY_BYTES

    @pytest.mark.asyncio
    async def test_device_list_regrowth_after_shrink_stays_safe(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Список DID сжался (сразу после перезагрузки адаптера) и вырос обратно:
        размер берётся по наибольшей виденной длине, а не по последней."""
        values = dict(sample_telemetry_1_dict)
        client, session = self._client(values)
        for devices in (14, 14, 14, 2, 2, 2, 14, 14):
            _set_worst_values(values, devices)
            await self._poll(client)
        assert session.crashes == 0
        assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES

    @pytest.mark.asyncio
    async def test_growing_list_is_read_alone_until_settled(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Выросший список читается по одному, пока два чтения подряд не совпадут."""
        values = dict(sample_telemetry_1_dict)
        _set_worst_values(values, 3)
        client, session = self._client(values)
        await self._poll(client)
        await self._poll(client)

        _set_worst_values(values, 5)  # в пределах запаса: этот опрос ещё пакетами
        await self._poll(client)
        did_keys = (*_DID_NUMBER_KEYS, "DIDMNG.GENERAL.MACS")
        for key in did_keys:  # рост замечен — размер неизвестен, ключ читается один
            assert client._worst_case_line_bytes(key) is None, key
        session.requests.clear()
        await self._poll(client)
        for key in did_keys:
            assert [key] in session.requests, key
        for key in did_keys:  # длина повторилась — снова в пакетах, с запасом
            assert client._worst_case_line_bytes(key) is not None, key
        assert session.crashes == 0

    @pytest.mark.asyncio
    async def test_dropped_batch_sends_lists_back_to_single_reads(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Скачок сети за один интервал больше запаса может уронить пакет. Обрыв
        соединения на пакете возвращает его списки к чтению по одному, и
        повторного падения нет."""
        values = dict(sample_telemetry_1_dict)
        client, session = self._client(values)
        _set_worst_values(values, 2)
        await self._poll(client)
        await self._poll(client)

        _set_worst_values(values, 26)
        with pytest.raises(PG2400PConnectionError):
            await self._poll(client)
        assert session.crashes == 1
        session.requests.clear()
        session.reply_sizes.clear()
        for _ in range(5):
            await self._poll(client)
        assert session.crashes == 1
        assert max(_batch_reply_sizes(session)) <= MAX_BATCH_REPLY_BYTES

    @pytest.mark.asyncio
    async def test_more_columns_than_table_raise_estimate(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Если прошивка отдала больше столбцов, чем в таблице, оценка растёт по ним."""
        values = dict(sample_telemetry_1_dict)
        values["QOS.STATS.G9962"] = ",".join(["1"] * 30)
        client, session = self._client(values)
        await client.get_telemetry()
        key = "QOS.STATS.G9962"
        assert client._worst_case_line_bytes(key) == len(key) + 1 + 30 * 12 - 1 + 2

        values["QOS.STATS.G9962"] = ",".join([_MAX_U32] * 30)
        session.reply_sizes.clear()
        await client.get_telemetry()
        assert max(session.reply_sizes) <= MAX_BATCH_REPLY_BYTES

    @pytest.mark.asyncio
    async def test_error_009_without_dropped_keys_rereads_whole_batch(
        self, sample_telemetry_1_dict: dict[str, str], caplog: pytest.LogCaptureFixture
    ) -> None:
        """ERROR=009 без выпавших ключей — значения пакета не принимаются на веру,
        все его ключи перечитываются по одному."""
        client, session = self._client(dict(sample_telemetry_1_dict))
        await client.get_telemetry()
        await client.get_telemetry()

        session.force_009_on_batches = True
        session.requests.clear()
        snapshot = await client.get_telemetry()

        batched = [k for r in session.requests if len(r) > 1 for k in r]
        singles = [r[0] for r in session.requests if len(r) == 1]
        assert sorted(singles) == sorted(batched) == sorted(TELEMETRY_VALUE_KEYS)
        assert "re-reading 9 key(s)" not in caplog.text  # по пакетам, не разом
        assert "did not fit the adapter buffer" in caplog.text
        assert snapshot.g9962_counters["Bytes_TX"] == 3816290040

    @pytest.mark.asyncio
    async def test_duplicate_keys_are_read_once(
        self, sample_telemetry_1_dict: dict[str, str]
    ) -> None:
        """Повторяющиеся ключи не попадают в запрос дважды."""
        client, session = self._client(dict(sample_telemetry_1_dict))
        keys = ["QOS.STATS.RX_LLC_ERRORS", "FLOWMONITOR.INFO.XPUT_INDICATOR"]
        values = await client.query_batched([*keys, *keys])
        assert session.requests == [keys]
        assert set(values) == set(keys)


# --- Ключи опроса по включённым сущностям ---


class TestEntityFetchKeys:
    """ENTITY_FETCH_KEYS и wanted_fetch_keys: что читать для включённых сущностей."""

    def test_no_contexts_means_everything(self) -> None:
        assert wanted_fetch_keys([]) is None
        assert wanted_fetch_keys([None, None]) is None  # слушатели без контекста не в счёт

    def test_union_of_entity_groups(self) -> None:
        wanted = wanted_fetch_keys(["attenuation", "throughput", "plc_link"])
        assert wanted == {"DIDMNG.GENERAL.AVG_ATTENUATION", "FLOWMONITOR.INFO.XPUT_INDICATOR"}

    def test_entities_without_adapter_keys_give_an_empty_set(self) -> None:
        assert wanted_fetch_keys(["plc_link", "active_peers"]) == frozenset()

    def test_uptime_needs_g9962_to_see_reboots(self) -> None:
        assert "QOS.STATS.G9962" in ENTITY_FETCH_KEYS["uptime"]
        assert "QOS.STATS.INFO" in ENTITY_FETCH_KEYS["uptime"]

    def test_every_sensor_is_mapped_or_listed_as_needing_nothing(self) -> None:
        """Новая сущность не должна остаться без решения, что ей читать."""
        from custom_components.currentlink.binary_sensor import BINARY_SENSOR_DESCRIPTIONS
        from custom_components.currentlink.sensor import (
            PEER_SENSOR_DESCRIPTIONS,
            STATIC_SENSOR_DESCRIPTIONS,
        )

        keys = {d.key for d in STATIC_SENSOR_DESCRIPTIONS}
        keys |= {d.key for d in PEER_SENSOR_DESCRIPTIONS}
        keys |= {d.key for d in BINARY_SENSOR_DESCRIPTIONS}
        keys |= {"reboot_schedule", "reboot_time"}  # switch и time
        needs_nothing = {
            "active_peers",
            "master_losses",  # MASTERSELECTION читается всегда
            "requests_since_boot",  # счётчик самого клиента
            "phy_mode",
            "compatibility_mode",
            "qos_mode",
            "tx_rate",
            "rx_rate",
            "plc_link",
            "power_saving",
            "xdsl_mitigation",
        }
        assert set(ENTITY_FETCH_KEYS) <= keys
        assert keys - set(ENTITY_FETCH_KEYS) == needs_nothing

    def test_every_mapped_key_is_a_known_adapter_key(self) -> None:
        known = set(TELEMETRY_VALUE_KEYS) | {PORT_STATUS_FETCH, REBOOT_SCHEDULE_FETCH}
        for entity_key, fetch in ENTITY_FETCH_KEYS.items():
            assert fetch <= known, entity_key

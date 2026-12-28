from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time
from typing import Callable

from .const import (
    DEFAULT_POLL_INTERVAL,
    DEFAULT_SLAVE_ID,
    HR_FAN_TARGET_1,
    HR_FAN_TARGET_2,
    HR_POWER_DEV,
    HR_TEMP_TARGET,
    HR_TYPE_DEV,
    IR_STATE_0,
)

_LOGGER = logging.getLogger(__name__)

# Межпакетная пауза (30 мс) для стабильной работы через RS-485 шлюзы (Promodem WiFi-485 и др.)
INTER_FRAME_DELAY = 0.03
SOCKET_TIMEOUT = 3.0
READ_RETRY_DELAY = 0.25
OFFLINE_FAILURE_THRESHOLD = 3
OFFLINE_TIMEOUT_SECONDS = 120.0

HEATER_MAP = {
    1: "Эл. калорифер",
    2: "Вод. калорифер",
    3: "Комб. калорифер",
}

COOLER_MAP = {
    1: "ККБ",
    2: "Фанкойл",
    3: "Вод. охладитель",
    4: "Инвертор. ККБ",
    5: "Комб. ККБ",
    6: "Двойной ККБ",
    7: "Двойной ККБ (ротация)",
    8: "Ротация ККБ",
}

RECUP_MAP = {
    1: "Пласт. рекуператор",
    2: "Ротор. рекуператор",
    3: "Гликол. рекуператор",
    4: "Хладон. рекуператор",
}


class GTCVentHub:
    """Хаб обмена данными с контроллером GTC (Оазис v.5 / Syberia 5) по Modbus TCP."""

    def __init__(self, host: str, port: int, slave_id: int = DEFAULT_SLAVE_ID) -> None:
        self.host = host
        self.port = port
        self.slave_id = slave_id
        self.data: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self.poll_interval: int = DEFAULT_POLL_INTERVAL
        self.poll_task: asyncio.Task | None = None

        self.online: bool = True
        self._consecutive_failures: int = 0
        self._last_success_mono: float | None = None
        self._offline_logged: bool = False
        self._listeners: list[Callable[[], None]] = []

        self.mac: str | None = None
        self.ip: str = host
        self.sw_version: str | None = None
        self.hw_config: str = "Стандартная"

    def register_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Регистрирует callback сущности и возвращает функцию отписки."""
        self._listeners.append(callback)

        def _remove() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return _remove

    def notify_listeners(self) -> None:
        """Уведомляет все зарегистрированные сущности о новых данных."""
        for callback in list(self._listeners):
            try:
                callback()
            except Exception as err:
                _LOGGER.debug("Ошибка при обновлении слушателя GTC: %s", err)


    def _open_socket(self, timeout: float = SOCKET_TIMEOUT) -> socket.socket:
        """Открывает короткоживущий TCP-сокет с отключённым алгоритмом Нейгла."""
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return sock

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int) -> bytes:
        """Читает ровно size байт из TCP-сокета (защита от фрагментации на Wi-Fi шлюзах)."""
        buf = bytearray()
        while len(buf) < size:
            chunk = sock.recv(size - len(buf))
            if not chunk:
                raise ConnectionError("Connection closed by Modbus peer")
            buf.extend(chunk)
        return bytes(buf)

    def _read_registers_on_socket(
        self, sock: socket.socket, func: int, start: int, count: int
    ) -> list[int] | None:
        """Отправляет запрос чтения регистров (tx_id=0x0000) и разбирает полный MBAP/PDU кадр."""
        packet = struct.pack(
            ">HHHBBHH", 0x0000, 0x0000, 0x0006, self.slave_id, func, start, count
        )
        sock.sendall(packet)
        header = self._recv_exact(sock, 7)
        _rx_tx_id, rx_proto, rx_len, _rx_unit = struct.unpack(">HHHB", header)
        if rx_proto != 0 or rx_len < 2 or rx_len > 260:
            raise ValueError(f"Invalid MBAP header: proto={rx_proto}, len={rx_len}")
        pdu = self._recv_exact(sock, rx_len - 1)
        rx_func = pdu[0]
        if rx_func & 0x80:
            exc_code = pdu[1] if len(pdu) > 1 else 0
            _LOGGER.debug(
                "GTC Modbus exception: func=0x%02X start=%d count=%d code=0x%02X",
                func,
                start,
                count,
                exc_code,
            )
            return None
        expected_bytes = count * 2
        if rx_func != func or len(pdu) < 2 + expected_bytes or pdu[1] != expected_bytes:
            raise ValueError(
                f"Unexpected Modbus PDU: func=0x{rx_func:02X}, len={len(pdu)}, expected={2 + expected_bytes}"
            )
        payload = pdu[2 : 2 + expected_bytes]
        return list(struct.unpack(f">{count}H", payload))

    async def async_init_device_info(self) -> None:
        """Одиночный запрос при запуске для чтения MAC-адреса, версии ПО и конфигурации оборудования."""
        async with self._lock:
            await asyncio.to_thread(self._init_device_info_sync)

    def _init_device_info_sync(self) -> None:
        for attempt in range(2):
            try:
                with self._open_socket(timeout=SOCKET_TIMEOUT) as s:
                    # 1. Версия прошивки (Input Reg 1, count 1)
                    fw_regs = self._read_registers_on_socket(s, 0x04, 1, 1)
                    if fw_regs:
                        fw_val = fw_regs[0]
                        self.sw_version = f"{fw_val >> 8}.{fw_val & 0xFF}"
                    time.sleep(INTER_FRAME_DELAY)

                    # 2. MAC-адрес (Holding Reg 354..356, count 3)
                    mac_regs = self._read_registers_on_socket(s, 0x03, 354, 3)
                    if mac_regs and len(mac_regs) == 3:
                        m0, m1, m2 = mac_regs
                        mac_bytes = [
                            m0 & 0xFF,
                            (m0 >> 8) & 0xFF,
                            m1 & 0xFF,
                            (m1 >> 8) & 0xFF,
                            m2 & 0xFF,
                            (m2 >> 8) & 0xFF,
                        ]
                        if any(b != 0x00 for b in mac_bytes) and any(
                            b != 0xFF for b in mac_bytes
                        ):
                            self.mac = ":".join(f"{b:02x}" for b in mac_bytes)
                    time.sleep(INTER_FRAME_DELAY)

                    # 3. Определение аппаратной конфигурации (Holding Reg 0 [Type_Dev], count 1)
                    hw_regs = self._read_registers_on_socket(s, 0x03, HR_TYPE_DEV, 1)
                    if hw_regs:
                        hw_val = hw_regs[0]
                        heater = hw_val & 0x0F
                        cooler = (hw_val >> 4) & 0x0F
                        recup = (hw_val >> 8) & 0x0F

                        parts = []
                        if heater in HEATER_MAP:
                            parts.append(HEATER_MAP[heater])
                        if cooler in COOLER_MAP:
                            parts.append(COOLER_MAP[cooler])
                        if recup in RECUP_MAP:
                            parts.append(RECUP_MAP[recup])

                        self.hw_config = " + ".join(parts) if parts else "Стандартная"
                return
            except (socket.timeout, OSError, ValueError) as err:
                if attempt == 0:
                    time.sleep(READ_RETRY_DELAY)
                    continue
                _LOGGER.warning(
                    "Не удалось прочитать системную информацию (MAC/версия ПО/конфигурация): %s",
                    err,
                )
            except Exception as err:
                _LOGGER.warning(
                    "Не удалось прочитать системную информацию (MAC/версия ПО/конфигурация): %s",
                    err,
                )
                return

    async def async_update(self) -> bool:
        was_online = self.online
        async with self._lock:
            ok = await asyncio.to_thread(self._fetch_sync)
        if ok or was_online != self.online:
            self.notify_listeners()
        return ok

    def _fetch_sync(self) -> bool:
        poll_map = [
            # (2, 13) -> 2..14 (State_0, State_1, Errors, Last_Time, T1..T3, Filter1)
            # (25, 6) -> 25..30 (Fan_State_1, Next_Timer, Max_Holding, Fan_State_2 [in_30])
            # (57, 2) -> 57..58 (TKomn_x10_P, Room_Hum_P)
            # (69, 2) -> 69..70 (Error_Code_2, Error_Code_3)
            # (81, 2) -> 81..82 (Fan1_RPM, Fan2_RPM)
            (0x04, [(2, 13), (25, 6), (57, 2), (69, 2), (81, 2)]),
            # (31, 3) -> 31..33 (Temp_Target [in_31], Fan_Target_1 [in_32], Fan_Target_2 [in_33])
            (0x03, [(31, 3)]),
        ]

        any_read = False
        last_err: Exception | None = None
        max_attempts = 2 if self._consecutive_failures == 0 else 1

        for attempt in range(max_attempts):
            try:
                with self._open_socket(timeout=SOCKET_TIMEOUT) as s:
                    for func, blocks in poll_map:
                        for start, count in blocks:
                            regs = self._read_registers_on_socket(s, func, start, count)
                            if regs is not None:
                                for i, reg_val in enumerate(regs):
                                    self.data[f"in_{start + i}"] = reg_val
                                any_read = True
                            time.sleep(INTER_FRAME_DELAY)
                if any_read:
                    break
            except (socket.timeout, OSError, ValueError) as err:
                last_err = err
                if any_read:
                    _LOGGER.debug(
                        "GTC partial poll interrupted (%s:%s): %s",
                        self.host,
                        self.port,
                        err,
                    )
                    break
                if attempt + 1 < max_attempts:
                    time.sleep(READ_RETRY_DELAY)
                    continue
            except Exception as err:
                _LOGGER.error("GTC Unexpected Error: %s", err)
                last_err = err
                break

        now_mono = time.monotonic()
        if any_read:
            if self._offline_logged:
                _LOGGER.info(
                    "GTC controller (%s:%s) is back online",
                    self.host,
                    self.port,
                )
            self._consecutive_failures = 0
            self._last_success_mono = now_mono
            self._offline_logged = False
            self.online = True
            return True

        self._consecutive_failures += 1
        elapsed_offline = (
            (now_mono - self._last_success_mono)
            if self._last_success_mono is not None
            else None
        )
        should_mark_offline = (
            self._consecutive_failures >= OFFLINE_FAILURE_THRESHOLD
            and (
                elapsed_offline is None
                or elapsed_offline >= OFFLINE_TIMEOUT_SECONDS
            )
        )
        if should_mark_offline:
            self.online = False
            if not self._offline_logged:
                _LOGGER.warning(
                    "GTC controller (%s:%s) unreachable after %d consecutive polls%s: %s",
                    self.host,
                    self.port,
                    self._consecutive_failures,
                    f" ({int(elapsed_offline)}s)" if elapsed_offline is not None else "",
                    last_err,
                )
                self._offline_logged = True
        else:
            _LOGGER.debug(
                "GTC transient poll timeout/error (%d polls%s) on %s:%s: %s",
                self._consecutive_failures,
                f", {int(elapsed_offline)}s/{int(OFFLINE_TIMEOUT_SECONDS)}s"
                if elapsed_offline is not None
                else "",
                self.host,
                self.port,
                last_err,
            )
        return False

    async def async_set_power(self, turn_on: bool) -> bool:
        """Включает или выключает установку (с импульсом 1 -> 0 при выключении)."""
        if turn_on:
            return await self.async_write(HR_POWER_DEV, 1)
        await self.async_write(HR_POWER_DEV, 1)
        await asyncio.sleep(0.4)
        return await self.async_write(HR_POWER_DEV, 0)

    async def async_write(self, address: int, value: int) -> bool:
        async with self._lock:
            await asyncio.sleep(0.15)
            ok = await asyncio.to_thread(self._write_sync, address, int(value))
        if ok:
            int_val = int(value) & 0xFFFF
            if address == HR_POWER_DEV:
                cur_state = self.data.get(f"in_{IR_STATE_0}", 0)
                self.data[f"in_{IR_STATE_0}"] = (cur_state | 1) if (int_val & 1) else (cur_state & ~1)
            elif address in (HR_TEMP_TARGET, HR_FAN_TARGET_1, HR_FAN_TARGET_2):
                self.data[f"in_{address}"] = int_val
            self.notify_listeners()
        return ok

    def _write_sync(self, address: int, value: int) -> bool:
        packet = struct.pack(
            ">HHHBBHH", 0x0000, 0x0000, 0x0006, self.slave_id, 0x06, address, int(value) & 0xFFFF
        )
        for attempt in range(2):
            try:
                with self._open_socket(timeout=SOCKET_TIMEOUT) as s:
                    s.sendall(packet)
                    try:
                        s.recv(1024)
                    except (socket.timeout, OSError):
                        pass
                    return True
            except Exception as err:
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                _LOGGER.error("GTC Write Error: %s", err)
        return False

    def close(self) -> None:
        pass



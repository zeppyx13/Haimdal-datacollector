"""Satu koneksi GATT ke perangkat: baca, tulis, langganan, dan pencocokan perintah.

Semua metode berjalan di event loop thread BLE. `bleak` diimpor di dalam fungsi supaya
WinRT pertama kali dimuat di thread BLE, bukan di thread GUI yang dipakai Qt sebagai STA.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, TypeVar

from .journal import Source
from .models import UserError
from .protocol import (
    CHARACTERISTIC_NAMES,
    CONFIG_UUID,
    CONTROL_UUID,
    DATA_UUID,
    REQUIRED_CHARACTERISTICS,
    SERVICE_UUID,
    STATUS_UUID,
    SUMMARY_UUID,
    Command,
    Config,
    ProtocolError,
    Status,
    Summary,
    TornValue,
    TruncatedValue,
    counter_is_newer,
    parse_config,
    parse_status,
    parse_summary,
)

log = logging.getLogger(__name__)

GATT_TIMEOUT_S = 6.0
READ_ATTEMPTS = 6
T = TypeVar("T")


class LinkLost(Exception):
    """Koneksi putus. `pending` terisi bila ada perintah yang hasilnya belum diketahui."""

    def __init__(self, pending: PendingCommand | None = None) -> None:
        super().__init__("Koneksi ke perangkat terputus.")
        self.pending = pending


class GattFailure(Exception):
    """Operasi GATT gagal tetapi koneksi belum dinyatakan putus."""


class CommandUnresolved(Exception):
    """Batas waktu habis tanpa Status yang cocok dengan perintah."""

    def __init__(self, pending: PendingCommand, detail: str) -> None:
        super().__init__(detail)
        self.pending = pending


class Verdict(Enum):
    EXECUTED = auto()
    NOT_SEEN = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class PendingCommand:
    command: Command
    counter_before: int
    session_id_before: int

    def classify(self, status: Status) -> Verdict:
        """Cocokkan Status terbaru dengan perintah. Reason tidak menentukan: refresh
        (reason 3) memuat last_command dan last_result yang sama dengan responsnya."""
        if status.command_counter == (self.counter_before + 1) & 0xFF:
            return Verdict.EXECUTED if status.last_command == self.command else Verdict.UNKNOWN
        if status.command_counter == self.counter_before:
            return Verdict.NOT_SEEN
        return Verdict.UNKNOWN


Sink = Callable[["Link", Source, bytes, bool], None]


class Link:
    def __init__(
        self,
        link_id: int,
        device: Any,
        *,
        sink: Sink,
        on_status: Callable[[Link, Status], None],
        on_summary: Callable[[Link, Summary], None],
        on_lost: Callable[[Link], None],
    ) -> None:
        self.id = link_id
        self.device = device
        self.address: str = device.address
        self.alive = False
        self.closed = False
        self.config: Config | None = None
        self.config_raw = b""
        self.status: Status | None = None
        self.status_raw = b""
        self.summary: Summary | None = None
        self.data_subscribed = False
        self.status_subscribed = False
        self._client: Any = None
        self._sink = sink
        self._on_status = on_status
        self._on_summary = on_summary
        self._on_lost = on_lost
        self._gatt_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._waiters: list[asyncio.Future[None]] = []
        self._rereads: set[asyncio.Task[None]] = set()

    # --- Koneksi ------------------------------------------------------------

    async def connect(self, timeout: float, *, fresh_cache: bool) -> None:
        from bleak import BleakClient

        # fresh_cache menghindari layout GATT lama dari firmware lain di board yang sama.
        self._client = BleakClient(
            self.device,
            disconnected_callback=self._disconnected,
            services=[SERVICE_UUID],
            timeout=timeout,
            winrt={"use_cached_services": False} if fresh_cache else {},
        )
        await asyncio.wait_for(self._client.connect(), timeout + 5.0)
        self.alive = True
        self._verify_services()

    def _verify_services(self) -> None:
        service = self._client.services.get_service(SERVICE_UUID)
        if service is None:
            raise UserError(
                "Perangkat tidak kompatibel.",
                "Service Heimdal tidak ditemukan. Pastikan firmware heimdal_pendant 1.0.0 terpasang.",
            )
        for uuid, properties in REQUIRED_CHARACTERISTICS.items():
            characteristic = service.get_characteristic(uuid)
            name = CHARACTERISTIC_NAMES[uuid]
            if characteristic is None:
                raise UserError("Perangkat tidak kompatibel.", f"Characteristic {name} tidak ditemukan.")
            absent = [p for p in properties if p not in characteristic.properties]
            if absent:
                raise UserError(
                    "Perangkat tidak kompatibel.",
                    f"Characteristic {name} tidak mendukung {', '.join(absent)}.",
                )

    async def close(self) -> None:
        """Putuskan dan lepaskan sumber daya WinRT. Aman dipanggil berulang."""
        self.closed = True
        self.alive = False
        self._pulse()
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await asyncio.wait_for(client.disconnect(), 10.0)
        except Exception as exc:  # sumber daya mungkin sudah ditutup Windows
            log.warning("pemutusan koneksi %s tidak bersih: %r", self.id, exc)

    def _disconnected(self, _client: Any) -> None:
        self.alive = False
        self._pulse()
        if not self.closed:
            self._on_lost(self)

    # --- Langganan ----------------------------------------------------------

    async def subscribe(self, *, data: bool) -> None:
        """Aktifkan Status dan Summary, lalu Data. Data selalu terakhir karena langsung mengalir."""
        client = self._client
        if not self.status_subscribed:
            await self._gatt(lambda: client.start_notify(STATUS_UUID, self._status_callback))
            await self._gatt(lambda: client.start_notify(SUMMARY_UUID, self._summary_callback))
            self.status_subscribed = True
        if data and not self.data_subscribed:
            await self._gatt(lambda: client.start_notify(DATA_UUID, self._data_callback))
            self.data_subscribed = True

    def _data_callback(self, _characteristic: Any, value: bytearray) -> None:
        if not self.closed:
            self._sink(self, Source.DATA, bytes(value), True)

    def _status_callback(self, _characteristic: Any, value: bytearray) -> None:
        if self.closed:
            return
        payload = bytes(value)
        self._sink(self, Source.STATUS, payload, True)
        try:
            self._accept_status(parse_status(payload), payload)
        except (TruncatedValue, TornValue):
            self._reread(self.read_status())
        except ProtocolError as exc:
            log.error("indikasi Status ditolak: %s", exc)

    def _summary_callback(self, _characteristic: Any, value: bytearray) -> None:
        if self.closed:
            return
        payload = bytes(value)
        self._sink(self, Source.SUMMARY, payload, True)
        try:
            self._accept_summary(parse_summary(payload))
        except (TruncatedValue, TornValue):
            self._reread(self.read_summary())
        except ProtocolError as exc:
            log.error("indikasi Summary ditolak: %s", exc)

    def _reread(self, operation: Awaitable[Any]) -> None:
        """Indikasi terpotong pada MTU kecil: ambil nilai lengkap lewat Read."""

        async def run() -> None:
            try:
                await operation
            except (LinkLost, GattFailure, ProtocolError) as exc:
                log.warning("baca ulang setelah indikasi terpotong gagal: %s", exc)

        task = asyncio.get_running_loop().create_task(run())
        self._rereads.add(task)
        task.add_done_callback(self._rereads.discard)

    def _accept_status(self, status: Status, payload: bytes) -> None:
        current = self.status
        # Hasil Read yang dimulai sebelum indikasi dapat tiba belakangan; jangan mundur.
        if current is None or counter_is_newer(status.update_counter, current.update_counter):
            self.status = status
            self.status_raw = payload
            self._on_status(self, status)
        self._pulse()

    def _accept_summary(self, summary: Summary) -> None:
        current = self.summary
        if current is None or counter_is_newer(summary.update_counter, current.update_counter):
            self.summary = summary
            self._on_summary(self, summary)
        self._pulse()

    # --- Baca ---------------------------------------------------------------

    async def read_config(self) -> Config:
        raw = await self._read_until_valid(CONFIG_UUID, Source.CONFIG, parse_config)
        self.config_raw = raw
        self.config = parse_config(raw)
        return self.config

    async def read_status(self) -> Status:
        raw = await self._read_until_valid(STATUS_UUID, Source.STATUS, parse_status)
        self._accept_status(parse_status(raw), raw)
        assert self.status is not None
        return self.status

    async def read_summary(self) -> Summary:
        raw = await self._read_until_valid(SUMMARY_UUID, Source.SUMMARY, parse_summary)
        self._accept_summary(parse_summary(raw))
        assert self.summary is not None
        return self.summary

    async def _read_until_valid(
        self, uuid: str, source: Source, parse: Callable[[bytes], Any]
    ) -> bytes:
        """Baca nilai lengkap yang konsisten, dengan jumlah percobaan terbatas."""
        failure: Exception | None = None
        for attempt in range(READ_ATTEMPTS):
            if attempt:
                await asyncio.sleep(0.05 * attempt)
            client = self._client
            raw = bytes(await self._gatt(lambda: client.read_gatt_char(uuid)))
            self._sink(self, source, raw, False)
            try:
                parse(raw)
                return raw
            except (TruncatedValue, TornValue) as exc:
                failure = exc
        raise GattFailure(f"{CHARACTERISTIC_NAMES[uuid]} tidak konsisten setelah {READ_ATTEMPTS} kali baca: {failure}")

    async def _gatt(self, operation: Callable[[], Awaitable[T]]) -> T:
        from bleak.exc import BleakError

        async with self._gatt_lock:
            if not self.alive or self._client is None:
                raise LinkLost()
            try:
                return await asyncio.wait_for(operation(), GATT_TIMEOUT_S)
            except (BleakError, OSError) as exc:  # TimeoutError termasuk OSError
                if not self.alive or not self._client_connected():
                    # Tandai putus sekarang; callback Bleak bisa baru dijadwalkan belakangan.
                    self.alive = False
                    self._pulse()
                    raise LinkLost() from exc
                raise GattFailure(str(exc) or type(exc).__name__) from exc

    def _client_connected(self) -> bool:
        return self._client is not None and bool(self._client.is_connected)

    # --- Perintah -----------------------------------------------------------

    async def command(
        self,
        command: Command,
        timeout: float,
        before_write: Callable[[PendingCommand], None] | None = None,
    ) -> Status:
        """Tulis satu perintah dan tunggu Status yang membuktikan perintah itu diproses.

        Keberhasilan write bukan hasil perintah. Perintah tidak pernah ditulis ulang di sini.
        """
        async with self._command_lock:
            baseline = await self.read_status()
            pending = PendingCommand(command, baseline.command_counter, baseline.session_id)
            if before_write is not None:
                before_write(pending)
            self._sink(self, Source.CONTROL, command.payload, False)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            client = self._client
            try:
                await self._gatt(
                    lambda: client.write_gatt_char(CONTROL_UUID, command.payload, response=True)
                )
            except LinkLost as exc:
                raise LinkLost(pending) from exc
            except GattFailure as exc:
                # Perintah mungkin tetap sampai. Status yang memutuskan.
                log.warning("write %s melaporkan kegagalan: %s", command.name, exc)
                deadline = min(deadline, loop.time() + 3.0)
            while True:
                status = self.status
                if status is not None:
                    verdict = pending.classify(status)
                    if verdict is Verdict.EXECUTED:
                        return status
                    if verdict is Verdict.UNKNOWN:
                        raise CommandUnresolved(
                            pending, "Penghitung perintah perangkat berubah di luar perintah ini."
                        )
                if not self.alive:
                    raise LinkLost(pending)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise CommandUnresolved(pending, f"Tidak ada konfirmasi {command.name} dari perangkat.")
                if await self.wait_update(min(0.7, remaining)):
                    continue
                try:
                    await self.read_status()  # indikasi mungkin terlewat
                except LinkLost as exc:
                    raise LinkLost(pending) from exc
                except (GattFailure, ProtocolError) as exc:
                    log.warning("Status tidak terbaca saat menunggu %s: %s", command.name, exc)
                    await asyncio.sleep(0.1)

    # --- Sinyal internal ----------------------------------------------------

    def _pulse(self) -> None:
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def wait_update(self, timeout: float) -> bool:
        """Tunggu Status, Summary, atau perubahan koneksi berikutnya."""
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter, timeout)
            return True
        except TimeoutError:
            return False
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

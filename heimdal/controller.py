"""Pengendali aplikasi: satu event loop asyncio persisten di thread BLE.

GUI memanggil metode publik (aman dari thread mana pun) dan membaca `state`, sebuah snapshot
yang diganti utuh. Tidak ada widget yang disentuh dari sini.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import queue
import threading
import time
from collections.abc import Coroutine, Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .ble_link import (
    CommandUnresolved,
    GattFailure,
    Link,
    LinkLost,
    PendingCommand,
    Verdict,
)
from .journal import Source
from .library import LocalMatch, find_local_matches, seed_frames
from .models import Integrity, SessionResult, TrialLabels, UserError
from .protocol import (
    DEVICE_FLAGS,
    DEVICE_NAME,
    FULL_MTU,
    LINK_DATA_NOTIFY,
    LINK_STATUS_INDICATE,
    LINK_SUBSCRIPTIONS,
    SERVICE_UUID,
    SESSION_STATES,
    Command,
    Config,
    DeviceState,
    ProtocolError,
    Result,
    Status,
    Summary,
    UnsupportedVersion,
    config_blockers,
    config_mismatches,
    flag_descriptions,
    result_text,
    state_text,
    stop_reason_text,
)
from .recorder import SessionRecorder
from .storage import check_storage, now_iso, plan_paths, storage_advice, write_json_atomic

log = logging.getLogger(__name__)

SCAN_SECONDS = 12.0
CONNECT_TIMEOUT_S = 20.0
RECONNECT_TIMEOUT_S = 12.0
RECONNECT_WINDOW_S = 60.0
IDLE_RECONNECT_ATTEMPTS = 3
READY_WAIT_S = 8.0
MTU_WAIT_S = 3.0
START_TIMEOUT_S = 6.0
STOP_TIMEOUT_S = 6.0
RESET_TIMEOUT_S = 12.0
STATUS_TIMEOUT_S = 6.0
DRAIN_STALL_S = 30.0
LATE_DATA_GRACE_S = 5.0
STATUS_POLL_S = 1.0
SUMMARY_POLL_S = 3.0
STORAGE_ERROR_PATIENCE_S = 2.0

TRANSIENT = (GattFailure, ProtocolError)


class Phase(StrEnum):
    DISCONNECTED = "Terputus"
    CONNECTING = "Menghubungkan"
    READY = "Siap"
    PREPARING = "Persiapan"
    WAITING_START = "Menunggu START"
    RECORDING = "Merekam"
    FINISHING = "Menyelesaikan"
    DONE = "Selesai"
    PROBLEM = "Bermasalah"


@dataclass(frozen=True)
class FoundDevice:
    address: str
    name: str
    rssi: int | None


@dataclass(frozen=True)
class ForeignSession:
    """Sesi yang masih dipegang perangkat dan bukan sesi yang sedang dikelola aplikasi."""

    session_id: int
    state: int
    records_acquired: int
    matches: tuple[LocalMatch, ...]

    @property
    def finished(self) -> bool:
        return self.state == DeviceState.SESSION_FINISHED

    @property
    def saved_complete(self) -> bool:
        return any(match.status == Integrity.COMPLETE for match in self.matches)


@dataclass(frozen=True)
class StartRequest:
    labels: TrialLabels
    root: Path
    countdown_s: int
    cue_delay_s: float
    duration_s: float | None


@dataclass(frozen=True)
class Notice:
    level: str  # "info", "warning", "error"
    title: str
    text: str


@dataclass(frozen=True)
class ControllerState:
    phase: Phase = Phase.DISCONNECTED
    detail: str = "Pindai lalu pilih perangkat Heimdal."
    busy: str = ""
    scanning: bool = False
    devices: tuple[FoundDevice, ...] = ()
    connected: bool = False
    address: str = ""
    status: Status | None = None
    config: Config | None = None
    blockers: tuple[str, ...] = ()
    mismatches: tuple[str, ...] = ()
    sensor_error: bool = False
    countdown: int | None = None
    recording_since: float | None = None
    cue_at: float | None = None
    stop_at: float | None = None
    can_stop: bool = False
    can_retry_save: bool = False
    session_active: bool = False
    session_base: str = ""
    foreign: ForeignSession | None = None
    result: SessionResult | None = None
    measured_rate_hz: float | None = None
    trial_epoch: int = 0


class ActiveSession:
    """Konteks sesi lokal. Callback dan keputusan selalu merujuk ke objek ini."""

    def __init__(self, recorder: SessionRecorder, boot_nonce: int, session_id: int | None) -> None:
        self.recorder = recorder
        self.boot_nonce = boot_nonce
        self.session_id = session_id
        self.stop_reason: str | None = None
        self.stop_pending: PendingCommand | None = None
        self.stop_at: float | None = None
        self.cue_at: float | None = None
        self.abort_reason: str | None = None
        self.final: Summary | None = None
        self.overflow_handled = False
        self.storage_error_since: float | None = None
        self.storage_handled = False
        self.recovery = False
        self.reopen: asyncio.Task[Link] | None = None

    def request_stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason


def explain(exc: BaseException) -> UserError:
    """Ubah kesalahan teknis menjadi pesan dengan langkah perbaikan."""
    from bleak.exc import (
        BleakBluetoothNotAvailableError,
        BleakBluetoothNotAvailableReason,
        BleakDeviceNotFoundError,
    )

    if isinstance(exc, UserError):
        return exc
    if isinstance(exc, BleakBluetoothNotAvailableError):
        reason = exc.reason
        if reason is BleakBluetoothNotAvailableReason.POWERED_OFF:
            return UserError(
                "Bluetooth mati.",
                "Nyalakan di Settings > Bluetooth & devices, lalu pindai lagi.",
            )
        if reason is BleakBluetoothNotAvailableReason.NO_BLUETOOTH:
            return UserError(
                "Adaptor Bluetooth tidak ditemukan.",
                "Pasang adaptor BLE atau aktifkan di Device Manager, lalu pindai lagi.",
            )
        if reason is BleakBluetoothNotAvailableReason.NO_BLE_CENTRAL_ROLE:
            return UserError(
                "Adaptor ini tidak mendukung BLE Central.",
                "Pakai adaptor Bluetooth 4.0 atau lebih baru yang mendukung Low Energy.",
            )
        return _access_denied()
    if isinstance(exc, UnsupportedVersion):
        return UserError(
            "Versi protokol tidak didukung.", f"{exc}. Pasang firmware heimdal_pendant 1.0.0."
        )
    if isinstance(exc, ProtocolError):
        return UserError("Data perangkat tidak dapat dipahami.", str(exc))
    if isinstance(exc, BleakDeviceNotFoundError):
        return UserError(
            "Perangkat tidak ditemukan.",
            "Pastikan perangkat menyala dan dekat dengan PC, lalu pindai lagi.",
        )
    if isinstance(exc, LinkLost):
        return UserError("Koneksi terputus.", "Dekatkan perangkat ke PC, lalu hubungkan lagi.")
    if isinstance(exc, CommandUnresolved):
        return UserError(
            f"Perintah {exc.pending.command.name} belum terkonfirmasi.",
            f"{exc} Pilih Muat ulang status untuk memeriksa keadaan perangkat.",
        )
    if isinstance(exc, TimeoutError):
        return UserError(
            "Perangkat tidak menjawab tepat waktu.",
            "Dekatkan perangkat, tutup aplikasi lain yang memakainya, lalu coba lagi.",
        )
    if "access denied" in str(exc).lower() or getattr(exc, "winerror", None) in (5, -2147024891):
        return _access_denied()
    detail = str(exc) or type(exc).__name__
    return UserError(
        "Operasi Bluetooth gagal.",
        f"Coba lagi. Bila berulang, matikan dan nyalakan Bluetooth serta perangkat. Detail: {detail}",
    )


def _access_denied() -> UserError:
    return UserError(
        "Akses Bluetooth ditolak.",
        "Izinkan aplikasi desktop di Settings > Privacy & security > Radios, "
        "dan tutup aplikasi lain yang memakai perangkat.",
    )


class Controller:
    def __init__(self) -> None:
        self.state = ControllerState()
        self.notices: queue.SimpleQueue[Notice] = queue.SimpleQueue()
        self.recorder: SessionRecorder | None = None  # tetap terisi setelah sesi agar grafik terbaca
        self._sink_recorder: SessionRecorder | None = None
        self._root: Path | None = None
        self._loop = asyncio.new_event_loop()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._operation: str | None = None
        self._ble_devices: dict[str, Any] = {}
        self._scan_task: asyncio.Task[Any] | None = None
        self._connect_task: asyncio.Task[Any] | None = None
        self._session_task: asyncio.Task[Any] | None = None
        self._session: ActiveSession | None = None
        self._cancel_prepare = asyncio.Event()
        self._link: Link | None = None
        self._next_link_id = 1
        self._starting: ActiveSession | None = None
        self._idle_reconnects = 0
        self._results: dict[int, SessionResult] = {}
        self._unsaved = False
        self._closing = False
        self._thread = threading.Thread(target=self._run_loop, name="ble", daemon=True)
        self._thread.start()

    # ======================================================================
    # Antarmuka untuk GUI
    # ======================================================================

    def set_storage_root(self, root: Path) -> None:
        self._root = root

    def scan(self) -> None:
        self._submit(self._start_scan())

    def connect(self, address: str) -> None:
        self._submit(self._launch_connect(address, 1, "Menghubungkan ke perangkat…"))

    def disconnect(self) -> None:
        self._submit(self._disconnect())

    def refresh_status(self) -> None:
        self._submit(self._refresh())

    def start(self, request: StartRequest) -> None:
        self._submit(self._start_flow(request))

    def cancel_prepare(self) -> None:
        self._loop.call_soon_threadsafe(self._cancel_prepare.set)

    def stop(self) -> None:
        self._submit(self._request_stop("operator"))

    def abort_session(self, reason: str) -> None:
        """Akhiri di sisi PC tanpa menunggu perangkat. Hasilnya rekaman parsial.

        Koneksi ikut diputus supaya sisa data tetap di perangkat dan bisa dipulihkan.
        """
        self._submit(self._abort(reason))

    def retry_save(self) -> None:
        self._submit(self._retry_save())

    def mark(self, note: str) -> bool:
        recorder = self._sink_recorder
        if recorder is None or self.state.phase is not Phase.RECORDING:
            return False
        return recorder.mark(note)

    def next_trial(self) -> None:
        self._submit(self._next_trial())

    def reinit_sensor(self) -> None:
        self._submit(self._reinit_sensor())

    def recover_foreign(self, labels: TrialLabels, root: Path) -> None:
        self._submit(self._recover_foreign(labels, root))

    def close_foreign(self, root: Path) -> None:
        self._submit(self._close_foreign(root))

    def shutdown(self) -> None:
        """Lepaskan koneksi dan hentikan thread BLE. Memblokir paling lama belasan detik."""
        if not self._thread.is_alive():
            return
        self._closing = True
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        try:
            future.result(timeout=15.0)
        except Exception as exc:
            log.warning("penutupan BLE tidak bersih: %r", exc)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)

    # ======================================================================
    # Infrastruktur
    # ======================================================================

    def _run_loop(self) -> None:
        try:
            self._loop.run_forever()
        finally:
            for task in asyncio.all_tasks(self._loop):
                task.cancel()
            self._loop.run_until_complete(asyncio.sleep(0))
            self._loop.close()

    def _submit(self, coroutine: Coroutine[Any, Any, None]) -> None:
        if self._closing or not self._thread.is_alive():
            coroutine.close()
            return
        asyncio.run_coroutine_threadsafe(self._guard(coroutine), self._loop)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[Any]:
        task = self._loop.create_task(self._guard(coroutine))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _guard(self, coroutine: Coroutine[Any, Any, None]) -> None:
        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            problem = explain(exc)
            if not isinstance(exc, UserError):
                log.exception("operasi gagal")
            self._notify("error", problem.title, problem.advice)
        finally:
            self._check_idle_link()

    def _set(self, **changes: Any) -> None:
        self.state = dataclasses.replace(self.state, **changes)

    def _notify(self, level: str, title: str, text: str = "") -> None:
        log.info("[%s] %s %s", level, title, text)
        self.notices.put(Notice(level, title, text))

    @contextlib.contextmanager
    def _exclusive(self, name: str) -> Iterator[None]:
        """Cegah dua operasi perangkat berjalan bersamaan (perintah ganda)."""
        if self._operation is not None:
            raise UserError(f"Masih memproses: {self._operation}.", "Tunggu sampai selesai, lalu coba lagi.")
        if self._session is not None:
            raise UserError("Sesi masih berjalan.", "Hentikan rekaman dan tunggu penyimpanan selesai.")
        self._operation = name
        self._set(busy=name)
        try:
            yield
        finally:
            self._operation = None
            self._set(busy="")

    def _require_link(self) -> Link:
        if self._link is None or not self._link.alive:
            raise UserError("Perangkat belum terhubung.", "Pindai lalu hubungkan perangkat lebih dahulu.")
        return self._link

    def _sink(self, link: Link, source: Source, payload: bytes, indication: bool) -> None:
        recorder = self._sink_recorder
        if recorder is not None:
            recorder.push(source, payload, link.id, indication=indication)

    # ======================================================================
    # Pindai dan hubungkan
    # ======================================================================

    async def _start_scan(self) -> None:
        if self._scan_task is not None or self._operation or self._session:
            return
        self._scan_task = self._spawn(self._scan())

    async def _scan(self) -> None:
        from bleak import BleakScanner

        found: dict[str, FoundDevice] = {}

        def detected(device: Any, advertisement: Any) -> None:
            previous = found.get(device.address)
            name = advertisement.local_name or device.name or (previous.name if previous else "")
            self._ble_devices[device.address] = device
            found[device.address] = FoundDevice(device.address, name, advertisement.rssi)
            self._set(devices=tuple(found.values()))

        self._set(scanning=True, devices=())
        try:
            async with BleakScanner(detected, service_uuids=[SERVICE_UUID]):
                await asyncio.sleep(SCAN_SECONDS)
            if not found:
                self._notify(
                    "warning",
                    "Perangkat Heimdal tidak ditemukan.",
                    "Pastikan perangkat menyala, dekat, dan tidak sedang terhubung ke PC lain. Lalu pindai lagi.",
                )
        finally:
            self._scan_task = None
            self._set(scanning=False)

    async def _stop_scan(self) -> None:
        task = self._scan_task
        if task is not None:
            task.cancel()
            await asyncio.wait([task], timeout=5.0)
            self._scan_task = None
            self._set(scanning=False)

    async def _launch_connect(self, address: str, attempts: int, detail: str) -> None:
        if self._connect_task is not None and not self._connect_task.done():
            raise UserError("Sedang menghubungkan.", "Tunggu, atau pilih Putuskan untuk membatalkan.")
        self._connect_task = self._spawn(self._connect(address, attempts, detail))

    async def _connect(self, address: str, attempts: int, detail: str) -> None:
        device = self._ble_devices.get(address)
        if device is None:
            raise UserError("Perangkat belum dipindai.", "Pindai lagi, lalu pilih perangkat dari daftar.")
        with self._exclusive("Menghubungkan"):
            await self._stop_scan()
            old, self._link = self._link, None
            if old is not None:
                await old.close()
            self._set(
                phase=Phase.CONNECTING,
                detail=detail,
                connected=False,
                address=address,
                status=None,
                config=None,
                foreign=None,
                sensor_error=False,
            )
            link: Link | None = None
            for attempt in range(1, attempts + 1):
                if attempts > 1:
                    self._set(detail=f"{detail} Percobaan {attempt} dari {attempts}.")
                try:
                    link = await self._open_link(device, CONNECT_TIMEOUT_S, fresh_cache=True)
                    break
                except Exception as exc:
                    problem = explain(exc)
                    final = attempt == attempts or isinstance(exc, (UserError, ProtocolError))
                    log.warning("koneksi gagal: %r", exc)
                    if final:
                        self._set(phase=Phase.DISCONNECTED, detail=problem.title)
                        if problem is exc:
                            raise
                        raise problem from exc
                    await asyncio.sleep(1.5)
            assert link is not None
            self._link = link
            self._show_link(link)
            await self._settle(link)

    async def _open_link(self, device: Any, timeout: float, *, fresh_cache: bool) -> Link:
        """Hubungkan, verifikasi GATT, dan baca Configuration serta Status. Belum berlangganan."""
        link = Link(
            self._next_link_id,
            device,
            sink=self._sink,
            on_status=self._status_changed,
            on_summary=self._summary_changed,
            on_lost=self._link_lost,
        )
        self._next_link_id += 1
        try:
            await link.connect(timeout, fresh_cache=fresh_cache)
            await link.read_config()
            await link.read_status()
            return link
        except BaseException:
            await link.close()
            raise

    def _show_link(self, link: Link) -> None:
        assert link.config is not None
        self._set(
            connected=True,
            address=link.address,
            status=link.status,
            config=link.config,
            blockers=tuple(config_blockers(link.config)),
            mismatches=tuple(config_mismatches(link.config)),
        )

    async def _disconnect(self) -> None:
        connecting = self._connect_task
        if connecting is not None and not connecting.done():
            connecting.cancel()
            await asyncio.wait([connecting], timeout=12.0)
        self._cancel_prepare.set()
        if self._starting is not None:
            self._starting.abort_reason = "Koneksi diputus operator saat START"
            if self._starting.reopen is not None:
                self._starting.reopen.cancel()
        if self._session is not None:
            await self._abort("Koneksi diputus operator sebelum sesi selesai")
        link, self._link = self._link, None
        if link is not None:
            await link.close()
        self._set(
            phase=Phase.DISCONNECTED,
            detail="Koneksi diputus.",
            connected=False,
            status=None,
            foreign=None,
            sensor_error=False,
        )

    async def _shutdown(self) -> None:
        await self._stop_scan()
        await self._disconnect()
        for _ in range(100):  # START yang terputus masih menyimpan rekaman parsialnya
            if self._operation is None:
                break
            await asyncio.sleep(0.1)

    # --- Peristiwa koneksi --------------------------------------------------

    def _link_lost(self, link: Link) -> None:
        log.warning("koneksi %s terputus", link.id)
        if link is self._link:
            self._set(connected=False)
            self._check_idle_link()

    def _check_idle_link(self) -> None:
        """Tangani koneksi yang putus di luar sesi. Selama operasi, pemiliknya yang menangani."""
        link = self._link
        if link is None or link.alive or self._operation or self._session or self._closing:
            return
        self._link = None
        self._set(
            phase=Phase.DISCONNECTED,
            detail="Koneksi terputus.",
            connected=False,
            status=None,
            foreign=None,
            sensor_error=False,
        )
        self._idle_reconnects += 1
        if self._idle_reconnects > IDLE_RECONNECT_ATTEMPTS:
            self._spawn(link.close())
            return
        self._spawn(self._reconnect_idle(link))

    async def _reconnect_idle(self, old: Link) -> None:
        await old.close()
        await self._launch_connect(
            old.address, IDLE_RECONNECT_ATTEMPTS, "Koneksi terputus, menyambung lagi…"
        )

    def _status_changed(self, link: Link, status: Status) -> None:
        if link is not self._link:
            return
        self._set(status=status)
        if self._session is not None or self._operation is not None:
            return
        phase = self.state.phase
        if phase is Phase.READY and status.state != DeviceState.READY:
            self._spawn(self._resettle(link))
        elif (
            phase is Phase.PROBLEM
            and status.state == DeviceState.READY
            and self.state.foreign is None
            and self.state.result is None
        ):
            self._spawn(self._resettle(link))

    def _summary_changed(self, link: Link, summary: Summary) -> None:
        session = self._session
        if session is not None and summary.session_id == session.session_id and summary.measured_rate_mhz:
            self._set(measured_rate_hz=summary.measured_rate_mhz / 1000)

    async def _resettle(self, link: Link) -> None:
        if self._operation or self._session or link is not self._link or not link.alive:
            return
        with self._exclusive("Memeriksa perangkat"):
            await self._settle(link)

    # ======================================================================
    # Kesiapan perangkat di luar sesi
    # ======================================================================

    async def _settle(self, link: Link) -> None:
        """Tentukan apakah perangkat siap, bermasalah, atau masih memegang sesi lama."""
        try:
            await self._inspect(link)
        except TRANSIENT:
            self._set(
                phase=Phase.PROBLEM,
                detail="Keadaan perangkat tidak terbaca. Pilih Muat ulang status.",
            )
            raise

    async def _inspect(self, link: Link) -> None:
        status = await link.read_status()
        if status.state in SESSION_STATES:
            await self._show_existing_session(link, status)
            return
        self._set(foreign=None)
        if self.state.phase is not Phase.CONNECTING:
            self._set(phase=Phase.CONNECTING, detail="Memeriksa kesiapan perangkat…")
        # Sesi lama sudah dipastikan tidak ada, jadi Data tidak akan menguras sesi lain.
        await link.subscribe(data=True)

        loop = asyncio.get_running_loop()
        began = loop.time()
        while True:
            status = await link.read_status()
            waited = loop.time() - began
            if status.state in SESSION_STATES:
                await self._show_existing_session(link, status)
                return
            if status.state == DeviceState.ERROR:
                self._show_sensor_error(status)
                return
            subscribed = status.link_flags & LINK_SUBSCRIPTIONS == LINK_SUBSCRIPTIONS
            if status.state == DeviceState.READY and subscribed:
                if status.att_mtu >= FULL_MTU or waited > MTU_WAIT_S:
                    break
            if waited > READY_WAIT_S:
                self._set(phase=Phase.PROBLEM, detail=self._not_ready_reason(status))
                return
            await link.wait_update(0.25)

        await link.read_config()
        self._show_link(link)
        self._set(sensor_error=False)
        if self.state.blockers:
            self._set(phase=Phase.PROBLEM, detail=" ".join(self.state.blockers))
            return
        detail = "Perangkat siap merekam."
        if status.att_mtu < FULL_MTU:
            detail = (
                f"Siap, tetapi MTU hanya {status.att_mtu}. Pengiriman bisa terlalu lambat, "
                "coba sambungkan ulang sebelum merekam."
            )
        self._idle_reconnects = 0
        if self.state.result is not None:
            # Sesi sebelumnya sudah tidak ada di perangkat, misalnya karena reboot.
            self._set(result=None, trial_epoch=self.state.trial_epoch + 1)
        self._set(phase=Phase.READY, detail=detail, status=status)

    @staticmethod
    def _not_ready_reason(status: Status) -> str:
        if not status.link_flags & LINK_DATA_NOTIFY or not status.link_flags & LINK_STATUS_INDICATE:
            return "Notifikasi perangkat belum aktif. Putuskan, lalu hubungkan lagi."
        return f"Perangkat belum siap: {state_text(status.state)}. Pilih Muat ulang status."

    def _show_sensor_error(self, status: Status) -> None:
        causes = flag_descriptions(status.device_flags, DEVICE_FLAGS)
        detail = "Sensor bermasalah. Periksa kabel sensor, lalu pilih Inisialisasi ulang sensor."
        if causes:
            detail += " Catatan perangkat: " + "; ".join(causes) + "."
        self._set(phase=Phase.PROBLEM, detail=detail, sensor_error=True, status=status)

    async def _refresh(self) -> None:
        link = self._require_link()
        if self._session is not None:
            await link.read_status()
            return
        with self._exclusive("Memuat ulang status"):
            if link.status_subscribed:
                await link.command(Command.STATUS, STATUS_TIMEOUT_S)
            else:
                await link.read_status()
            if self.state.phase is not Phase.DONE:
                await self._settle(link)

    async def _reinit_sensor(self) -> None:
        link = self._require_link()
        with self._exclusive("Menginisialisasi ulang sensor"):
            status = await link.read_status()
            if status.state in SESSION_STATES:
                await self._show_existing_session(link, status)
                return
            status = await link.command(Command.RESET_SESSION, RESET_TIMEOUT_S)
            if status.last_result != Result.OK:
                self._notify("error", "Sensor belum pulih.", result_text(status.last_result))
            await self._settle(link)

    # ======================================================================
    # Sesi lama di perangkat
    # ======================================================================

    async def _show_existing_session(self, link: Link, status: Status) -> None:
        # Data sengaja tidak diaktifkan: langganan Data langsung menguras buffer perangkat.
        await link.subscribe(data=False)
        with contextlib.suppress(*TRANSIENT):
            await link.read_summary()
        finished = status.state == DeviceState.SESSION_FINISHED
        known = self._results.get(status.session_id)
        if (
            finished
            and known is not None
            and known.saved
            and known.metadata.get("firmware_summary_final")
        ):
            self._set(
                phase=Phase.DONE,
                result=known,
                foreign=None,
                detail="Sesi sudah tersimpan. Pilih Percobaan berikutnya untuk menutupnya di perangkat.",
            )
            return
        matches: list[LocalMatch] = []
        if self._root is not None:
            matches = await asyncio.to_thread(
                find_local_matches, self._root, status.session_id, link.address
            )
        foreign = ForeignSession(
            status.session_id, status.state, status.records_acquired, tuple(matches)
        )
        self._set(
            phase=Phase.PROBLEM,
            detail=f"Perangkat masih memegang sesi lama 0x{status.session_id:08X}. "
            "Pulihkan sesi itu sebelum merekam yang baru.",
            foreign=foreign,
        )

    async def _recover_foreign(self, labels: TrialLabels, root: Path) -> None:
        link = self._require_link()
        self._require_saved()
        with self._exclusive("Memulihkan sesi lama"):
            foreign = self.state.foreign
            status = await link.read_status()
            if foreign is None or status.session_id != foreign.session_id or status.state not in SESSION_STATES:
                await self._settle(link)
                raise UserError("Sesi lama sudah berubah.", "Keadaan perangkat sudah dimuat ulang.")
            await asyncio.to_thread(check_storage, root)
            match = foreign.matches[0] if foreign.matches else None
            seed = await asyncio.to_thread(seed_frames, match.journal) if match else []
            chosen = match.labels if match and match.labels else labels
            recorder = await self._create_recorder(
                root,
                chosen,
                link,
                suffix="pulihan",
                origin="device_recovery",
                recovered_from=[match.base] if match else None,
                seed=seed,
            )
            recorder.event("attached", session_id=status.session_id, device_state=status.state)
            recorder.push(Source.STATUS, link.status_raw, link.id, indication=False)
            recorder.accepting = True
            assert link.config is not None
            session = ActiveSession(recorder, link.config.boot_nonce, status.session_id)
            session.recovery = True
            if status.state == DeviceState.RECORDING:
                session.request_stop("pemulihan sesi lama")
        self._begin_session(session)
        self._set(phase=Phase.FINISHING, detail="Mengambil sisa data sesi lama…", foreign=None)

    async def _close_foreign(self, root: Path) -> None:
        """Tutup sesi lama yang datanya sudah tidak ada di perangkat. Summary disimpan dulu."""
        link = self._require_link()
        with self._exclusive("Menutup sesi lama"):
            status = await link.read_status()
            if status.state != DeviceState.SESSION_FINISHED:
                raise UserError(
                    "Sesi lama belum selesai dikirim.",
                    "Pilih Pulihkan sesi lama supaya data yang tersisa tidak hilang.",
                )
            summary = await link.read_summary()
            record = {
                "saved_at": now_iso(),
                "device_address": link.address,
                "firmware_session_id": f"0x{status.session_id:08X}",
                "status": dict(status._asdict()),
                "summary": dict(summary._asdict()),
                "note": "Sesi ditutup operator tanpa dipulihkan. Data sampel tidak ada di perangkat.",
            }
            folder = root / "sesi_lama_perangkat"
            stamp = time.strftime("%Y%m%dT%H%M%S")
            path = folder / f"0x{status.session_id:08X}_{stamp}.json"
            try:
                await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(write_json_atomic, path, record)
            except OSError as exc:
                raise UserError("Summary sesi lama gagal disimpan.", storage_advice(exc)) from exc
            await self._reset_device(link)
            self._set(foreign=None, result=None)
            await self._settle(link)

    async def _reset_device(self, link: Link) -> None:
        status = await link.command(Command.RESET_SESSION, RESET_TIMEOUT_S)
        # SENSOR_ERROR tetap menutup sesi di firmware; _settle akan menampilkan masalah sensornya.
        if status.last_result not in (Result.OK, Result.SENSOR_ERROR):
            raise UserError("Sesi belum dapat ditutup.", result_text(status.last_result))

    # ======================================================================
    # Memulai rekaman
    # ======================================================================

    async def _create_recorder(
        self,
        root: Path,
        labels: TrialLabels,
        link: Link,
        *,
        suffix: str = "",
        origin: str = "recording",
        recovered_from: list[str] | None = None,
        seed: list[Any] | None = None,
    ) -> SessionRecorder:
        paths = plan_paths(root, labels, suffix)
        device = {"name": DEVICE_NAME, "address": link.address}
        recorder = SessionRecorder(
            paths, labels, device, origin=origin, recovered_from=recovered_from
        )
        try:
            await asyncio.to_thread(recorder.open, seed or [])
        except OSError as exc:
            await asyncio.to_thread(recorder.discard_empty)
            raise UserError("Berkas sesi tidak dapat dibuat.", storage_advice(exc)) from exc
        recorder.push(Source.CONFIG, link.config_raw, link.id, indication=False)
        self.recorder = recorder
        self._sink_recorder = recorder
        return recorder

    async def _check_ready(self, link: Link) -> None:
        status = await link.read_status()
        if status.state != DeviceState.READY:
            raise UserError("Perangkat belum siap.", state_text(status.state) + ". Pilih Muat ulang status.")
        if status.link_flags & LINK_SUBSCRIPTIONS != LINK_SUBSCRIPTIONS:
            raise UserError("Notifikasi perangkat tidak aktif.", "Putuskan, lalu hubungkan lagi.")

    async def _start_flow(self, request: StartRequest) -> None:
        link = self._require_link()
        if self.state.phase is not Phase.READY:
            raise UserError("Perangkat belum siap merekam.", self.state.detail)
        self._require_saved()
        with self._exclusive("Memulai rekaman"):
            try:
                session = await self._start_session(link, request)
            except BaseException:
                self._sink_recorder = None
                self._starting = None
                self._set(countdown=None)
                current = self._link  # bisa berganti bila sempat tersambung ulang
                if current is None:
                    self._set(phase=Phase.DISCONNECTED, detail="Koneksi terputus.", connected=False)
                elif current.alive and not self._closing:
                    self._set(phase=Phase.CONNECTING, detail="Memeriksa keadaan perangkat…")
                    with contextlib.suppress(LinkLost, *TRANSIENT):
                        await self._settle(current)
                raise
            if session is None:  # dibatalkan
                self._set(countdown=None)
                if link.alive:
                    self._set(phase=Phase.READY, detail="Persiapan dibatalkan.")
                return
        self._starting = None
        self._begin_session(session)
        now = time.monotonic()
        session.cue_at = now + request.cue_delay_s
        session.stop_at = now + request.duration_s if request.duration_s else None
        self._set(
            phase=Phase.RECORDING,
            detail="Merekam. Minta relawan tetap diam sampai isyarat mulai.",
            recording_since=now,
            cue_at=session.cue_at,
            stop_at=session.stop_at,
            can_stop=True,
        )

    async def _start_session(self, link: Link, request: StartRequest) -> ActiveSession | None:
        await asyncio.to_thread(check_storage, request.root)
        await self._check_ready(link)
        self._cancel_prepare.clear()
        self._set(result=None, can_retry_save=False, measured_rate_hz=None, detail="Bersiap. Perekaman belum dimulai.")
        for remaining in range(request.countdown_s, 0, -1):
            self._set(phase=Phase.PREPARING, countdown=remaining)
            try:
                await asyncio.wait_for(self._cancel_prepare.wait(), 1.0)
                return None
            except TimeoutError:
                pass
            if not link.alive:
                raise LinkLost()
        self._set(phase=Phase.WAITING_START, countdown=None, detail="Menyiapkan berkas dan mengirim START…")
        await self._check_ready(link)
        link.summary = None
        recorder = await self._create_recorder(request.root, request.labels, link)
        self._set(session_base=recorder.paths.base)
        assert link.config is not None
        session = ActiveSession(recorder, link.config.boot_nonce, None)
        self._starting = session

        def arm(pending: PendingCommand) -> None:
            recorder.event(
                "start_sent",
                counter_before=pending.counter_before,
                session_id_before=pending.session_id_before,
            )
            recorder.accepting = True

        try:
            status = await self._send_start(link, session, arm)
        except BaseException:
            # Hasil START tidak diketahui. Simpan apa pun yang sudah diterima sebagai bukti.
            await self._drop_or_keep(recorder, "START tidak terkonfirmasi")
            raise
        if status is None or status.last_result != Result.OK:
            await self._drop_or_keep(recorder, "START tidak dijalankan perangkat")
            if status is None:
                raise UserError("START tidak diterima perangkat.", "Perekaman tidak dimulai. Coba mulai lagi.")
            raise UserError("Perangkat menolak START.", result_text(status.last_result))
        session.session_id = status.session_id
        recorder.event(
            "start_confirmed",
            session_id=status.session_id,
            command_counter=status.command_counter,
        )
        if status.session_id >> 16 != session.boot_nonce:
            log.error("session_id 0x%08X tidak cocok dengan boot_nonce", status.session_id)
        return session

    async def _send_start(self, link: Link, session: ActiveSession, arm: Any) -> Status | None:
        """Kirim START tepat sekali. None berarti terbukti tidak pernah diproses."""
        try:
            return await link.command(Command.START, START_TIMEOUT_S, before_write=arm)
        except CommandUnresolved as exc:
            pending = exc.pending
        except LinkLost as exc:
            if exc.pending is None:
                raise
            pending = exc.pending
            problem = await self._restore_link(session)
            if problem:
                raise UserError("Koneksi putus saat START.", problem) from exc
        unprocessed = 0
        for _ in range(6):
            current = self._link
            if current is None or not current.alive:
                raise LinkLost(pending)
            with contextlib.suppress(*TRANSIENT):
                status = await current.read_status()
                verdict = pending.classify(status)
                if verdict is Verdict.EXECUTED:
                    return status
                if verdict is Verdict.UNKNOWN:
                    break
                unprocessed += 1
            await asyncio.sleep(0.5)
        else:
            if unprocessed:
                return None
        raise CommandUnresolved(pending, "Keadaan perangkat tidak cocok dengan perintah START.")

    async def _drop_or_keep(self, recorder: SessionRecorder, reason: str) -> None:
        self._sink_recorder = None
        recorder.event("session_ended", reason=reason)
        if await asyncio.to_thread(recorder.discard_empty):
            return
        result = await asyncio.to_thread(recorder.finalize)
        self._notify("warning", "Rekaman parsial disimpan.", f"{reason}. Berkas: {result.base}")

    # ======================================================================
    # Sesi berjalan
    # ======================================================================

    def _begin_session(self, session: ActiveSession) -> None:
        self._session = session
        self._set(
            session_active=True,
            session_base=session.recorder.paths.base,
            result=None,
            can_stop=False,
            recording_since=None,
            cue_at=None,
            stop_at=None,
        )
        self._session_task = self._spawn(self._run_session(session))

    async def _request_stop(self, reason: str) -> None:
        if self._session is not None:
            self._session.request_stop(reason)
            self._set(can_stop=False)

    async def _abort(self, reason: str) -> None:
        session, task = self._session, self._session_task
        if session is None or task is None:
            return
        session.abort_reason = reason
        if session.reopen is not None:
            session.reopen.cancel()
        await self._release_link()
        await asyncio.wait([task])

    async def _release_link(self) -> None:
        """Tutup koneksi agar perangkat berhenti mengirim data yang tidak lagi direkam."""
        link, self._link = self._link, None
        if link is not None:
            self._set(connected=False)
            await link.close()

    async def _run_session(self, session: ActiveSession) -> None:
        try:
            reason = await self._drive_session(session)
        except Exception as exc:
            log.exception("sesi berhenti karena kesalahan")
            reason = f"Kesalahan aplikasi: {exc}"
        if session.final is None and self._link is not None and self._link.data_subscribed:
            await self._release_link()
        await self._store_session(session, reason)

    async def _drive_session(self, s: ActiveSession) -> str:
        """Jalankan sesi sampai data lengkap. Mengembalikan alasan bila berakhir tidak normal."""
        next_status = next_summary = 0.0
        while True:
            if s.abort_reason:
                return s.abort_reason
            link = self._link
            if link is None or not link.alive:
                problem = await self._restore_link(s)
                if problem:
                    return problem
                continue
            try:
                await link.subscribe(data=True)
                now = time.monotonic()
                status = link.status
                if status is not None and status.session_id == s.session_id:
                    if status.state in (DeviceState.DRAINING, DeviceState.SESSION_FINISHED):
                        if s.stop_reason is None and not s.recovery:
                            cause = stop_reason_text(status.stop_reason)
                            self._notify("warning", "Perangkat menghentikan sesi.", f"Penyebab: {cause}.")
                        break
                self._watch_recorder(s, now)
                if s.stop_at is not None and now >= s.stop_at:
                    s.stop_at = None
                    s.request_stop("durasi habis")
                if s.stop_reason is not None:
                    if await self._send_stop(s, link):
                        break
                    continue
                if s.cue_at is not None and now >= s.cue_at:
                    s.cue_at = None
                    s.recorder.event("movement_cue", last_received_seq=s.recorder.last_received_seq)
                    self._set(detail="Relawan boleh mulai bergerak.")
                if now >= next_status:
                    next_status = now + STATUS_POLL_S
                    await link.read_status()
                if now >= next_summary and (status is None or status.att_mtu >= 100):
                    next_summary = now + SUMMARY_POLL_S
                    await link.read_summary()
            except LinkLost:
                continue
            except TRANSIENT as exc:
                log.warning("pemantauan sesi: %s", exc)
            await link.wait_update(0.1)
        return await self._drain(s)

    def _watch_recorder(self, s: ActiveSession, now: float) -> None:
        recorder = s.recorder
        if recorder.overflowed and not s.overflow_handled:
            s.overflow_handled = True
            s.request_stop("antrean PC penuh")
            self._notify(
                "error",
                "Antrean data PC penuh.",
                "Sebagian paket hilang. Rekaman dihentikan dan akan ditandai bila tidak lengkap.",
            )
        if recorder.storage_error is None:
            s.storage_error_since = None
        elif s.storage_error_since is None:
            s.storage_error_since = now
        elif not s.storage_handled and now - s.storage_error_since > STORAGE_ERROR_PATIENCE_S:
            s.storage_handled = True
            s.request_stop("penyimpanan gagal")
            self._notify(
                "error",
                "Jurnal tidak dapat ditulis.",
                f"{recorder.storage_error} Rekaman dihentikan. Data ditahan di memori dan terus dicoba simpan.",
            )

    async def _send_stop(self, s: ActiveSession, link: Link) -> bool:
        """Kirim STOP satu kali. True berarti akuisisi perangkat terbukti berakhir."""
        self._set(phase=Phase.FINISHING, detail="Menghentikan perekaman…", can_stop=False)
        ended = (DeviceState.DRAINING, DeviceState.SESSION_FINISHED)
        if s.stop_pending is not None:
            status = await link.read_status()
            verdict = s.stop_pending.classify(status)
            if verdict is Verdict.EXECUTED or status.state in ended:
                return self._stop_accepted(s, status)
            # Penghitung tidak berubah: STOP sebelumnya terbukti tidak pernah diproses.
            s.stop_pending = None
        else:
            s.recorder.event("stop_requested", reason=s.stop_reason)
        try:
            status = await link.command(Command.STOP, STOP_TIMEOUT_S)
        except LinkLost as exc:
            s.stop_pending = exc.pending
            raise
        except CommandUnresolved as exc:
            status = link.status
            if status is not None and status.session_id == s.session_id and status.state in ended:
                return self._stop_accepted(s, status)
            s.stop_pending = exc.pending
            s.stop_reason = None
            self._set(phase=Phase.RECORDING, can_stop=True, detail="STOP belum dikonfirmasi, rekaman masih berjalan.")
            self._notify(
                "warning",
                "STOP belum dikonfirmasi perangkat.",
                "Rekaman masih berjalan. Tekan Berhenti sekali lagi untuk memeriksa dan mengulang.",
            )
            return False
        return self._stop_accepted(s, status)

    def _stop_accepted(self, s: ActiveSession, status: Status) -> bool:
        s.stop_pending = None
        if status.session_id != s.session_id or status.state not in SESSION_STATES:
            s.abort_reason = "Perangkat tidak lagi memegang sesi ini"
            return False
        if status.last_command == Command.STOP and status.last_result == Result.OK:
            s.recorder.event("stop_confirmed", records_acquired=status.records_acquired)
        return True

    async def _drain(self, s: ActiveSession) -> str:
        """Terima sisa data sampai Summary FINAL, lalu tunggu seluruh seq tersimpan."""
        self._set(phase=Phase.FINISHING, detail="Menerima sisa data dari perangkat…", can_stop=False)
        progress: tuple[int, int] | None = None
        progress_at = time.monotonic()
        next_poll = 0.0
        while s.final is None:
            if s.abort_reason:
                return s.abort_reason
            link = self._link
            if link is None or not link.alive:
                problem = await self._restore_link(s)
                if problem:
                    return problem
                progress_at = time.monotonic()
                continue
            now = time.monotonic()
            try:
                await link.subscribe(data=True)
                summary = link.summary
                if summary is not None and summary.session_id == s.session_id and summary.is_final:
                    s.final = await self._confirm_final(link, summary)
                    break
                mark = (s.recorder.data_packets, link.status.records_acked if link.status else 0)
                if mark != progress:
                    progress, progress_at = mark, now
                elif now - progress_at > DRAIN_STALL_S:
                    return "Penanda akhir dari perangkat tidak datang"
                if now >= next_poll:
                    next_poll = now + STATUS_POLL_S
                    await link.read_status()
                    await link.read_summary()
            except LinkLost:
                continue
            except TRANSIENT as exc:
                log.warning("pengosongan buffer: %s", exc)
            await link.wait_update(0.25)

        # Summary dapat tiba lebih dulu daripada callback Data terakhir, jadi periksa seq-nya.
        self._set(detail="Mencocokkan seluruh sampel…")
        packets, quiet_since = s.recorder.data_packets, time.monotonic()
        while not s.abort_reason:
            if s.recorder.queue_empty and s.recorder.missing_below(s.final.records_acquired) == 0:
                break
            now = time.monotonic()
            if s.recorder.data_packets != packets:
                packets, quiet_since = s.recorder.data_packets, now
            elif now - quiet_since > LATE_DATA_GRACE_S:
                break  # kekurangan akan dicatat sebagai INCOMPLETE oleh penilaian integritas
            await asyncio.sleep(0.05)
        return s.abort_reason or ""

    async def _confirm_final(self, link: Link, received: Summary) -> Summary:
        try:
            confirmed = await link.read_summary()
        except (LinkLost, *TRANSIENT) as exc:
            log.warning("Summary final tidak dapat dibaca ulang: %s", exc)
            return received
        if confirmed.session_id == received.session_id and confirmed.is_final:
            return confirmed
        return received

    async def _restore_link(self, s: ActiveSession) -> str:
        """Sambung ulang terbatas ke perangkat yang sama. String kosong berarti berhasil."""
        old, self._link = self._link, None
        previous = self.state
        s.recorder.event("disconnected", conn=old.id if old else None)
        self._set(connected=False, detail="Koneksi putus. Perangkat tetap merekam, menyambung lagi…")
        device = old.device if old is not None else self._ble_devices.get(previous.address)
        if old is not None:
            await old.close()
        if device is None:
            return "Perangkat tidak dikenal untuk sambung ulang"
        deadline = time.monotonic() + RECONNECT_WINDOW_S
        attempt = 0
        while time.monotonic() < deadline and not s.abort_reason:
            attempt += 1
            self._set(detail=f"Koneksi putus. Menyambung lagi, percobaan {attempt}…")
            link: Link | None = None
            try:
                # Cache GATT mempercepat sambung ulang; buffer perangkat hanya sekitar 9,8 detik.
                s.reopen = asyncio.create_task(
                    self._open_link(device, RECONNECT_TIMEOUT_S, fresh_cache=attempt > 2)
                )
                link = await s.reopen
                problem = self._identity_problem(s, link)
                if problem:
                    self._link = link
                    self._show_link(link)
                    return problem
                await link.subscribe(data=True)
            except asyncio.CancelledError:
                if s.abort_reason:
                    return s.abort_reason
                raise
            except UnsupportedVersion as exc:
                return f"Sambung ulang gagal: {exc}"
            except Exception as exc:
                log.warning("sambung ulang %s gagal: %r", attempt, exc)
                if link is not None:
                    await link.close()
                await asyncio.sleep(1.0)
                continue
            self._link = link
            self._show_link(link)
            s.recorder.event("reconnected", conn=link.id, attempt=attempt)
            self._set(phase=previous.phase, detail=previous.detail)
            self._notify("info", "Koneksi tersambung lagi.", "Data yang tertunda sedang dikirim ulang.")
            return ""
        return s.abort_reason or "Perangkat tidak tersambung lagi dalam batas waktu"

    @staticmethod
    def _identity_problem(s: ActiveSession, link: Link) -> str:
        assert link.config is not None and link.status is not None
        if link.config.boot_nonce != s.boot_nonce:
            s.recorder.event("reboot_detected", boot_nonce=link.config.boot_nonce)
            return "Perangkat reboot, sisa sesi di memorinya hilang"
        if s.session_id is not None and link.status.session_id != s.session_id:
            return "Perangkat sudah memegang sesi lain"
        return ""

    async def _finalize(self, recorder: SessionRecorder) -> SessionResult | None:
        try:
            return await asyncio.to_thread(recorder.finalize)
        except Exception:
            log.exception("finalisasi gagal")
            return None

    async def _store_session(self, session: ActiveSession, reason: str) -> None:
        self._set(phase=Phase.FINISHING, detail="Menyimpan berkas…", can_stop=False)
        recorder = session.recorder
        recorder.event("session_ended", reason=reason or "selesai normal")
        result = await self._finalize(recorder)
        self._sink_recorder = None
        self._session = None
        self._session_task = None
        self._unsaved = result is not None and not result.saved
        self._set(
            session_active=False,
            recording_since=None,
            cue_at=None,
            stop_at=None,
            result=result,
            can_retry_save=result is None or result.retryable,
        )
        if result is None:
            self._set(phase=Phase.PROBLEM, detail="Penyimpanan gagal.")
            self._notify(
                "error",
                "Sesi gagal difinalisasi.",
                f"Jurnal mentah tetap ada di {recorder.paths.folder}. Pulihkan lewat halaman Riwayat.",
            )
            return
        if session.session_id is not None:
            self._results[session.session_id] = result
        detail = "Rekaman selesai dan tersimpan."
        if not result.saved:
            detail = "Rekaman belum tersimpan. Perbaiki penyimpanan, lalu pilih Coba simpan lagi."
        elif reason:
            detail = f"{reason}. Data yang diterima sudah disimpan."
            if session.final is None:
                detail += " Hubungkan lagi untuk memeriksa sisa data di perangkat."
        self._set(phase=Phase.DONE if result.saved else Phase.PROBLEM, detail=detail)
        if reason:
            self._notify("warning", "Sesi berakhir tidak normal.", reason + ".")
        for problem in result.problems:
            self._notify("error", "Penyimpanan bermasalah.", problem)

    async def _retry_save(self) -> None:
        recorder = self.recorder
        if recorder is None or not self.state.can_retry_save:
            return
        with self._exclusive("Menyimpan ulang"):
            result = await self._finalize(recorder)
            if result is None:
                raise UserError("Penyimpanan ulang gagal.", f"Jurnal mentah ada di {recorder.paths.folder}.")
            self._unsaved = not result.saved
            session_id = recorder.data.session_id
            if session_id is not None:
                self._results[session_id] = result
            self._set(result=result, can_retry_save=result.retryable)
            if result.saved and self.state.phase is Phase.PROBLEM and self.state.foreign is None:
                self._set(phase=Phase.DONE, detail="Rekaman tersimpan.")
        if result.problems:
            for problem in result.problems:
                self._notify("error", "Penyimpanan bermasalah.", problem)
        else:
            self._notify("info", "Rekaman tersimpan.", result.base)

    def _require_saved(self) -> None:
        if self._unsaved:
            raise UserError(
                "Rekaman sebelumnya belum tersimpan.",
                "Data itu hanya ada di memori. Kosongkan disk, lalu pilih Coba simpan lagi.",
            )

    async def _next_trial(self) -> None:
        link = self._require_link()
        with self._exclusive("Menyiapkan percobaan berikutnya"):
            status = await link.read_status()
            if status.state in SESSION_STATES:
                stored = self._results.get(status.session_id)
                if status.state != DeviceState.SESSION_FINISHED or stored is None or not stored.saved:
                    await self._show_existing_session(link, status)
                    return
                await self._reset_device(link)
            self._set(result=None, foreign=None, trial_epoch=self.state.trial_epoch + 1)
            await self._settle(link)

"""Perekam satu sesi: antrean terbatas dan thread penulis jurnal.

Callback BLE hanya memanggil `push`. Penulisan disk, decoding, dan deduplikasi terjadi di
thread penulis. GUI hanya membaca `stats` dan `live_window`.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import APP_NAME, APP_VERSION
from .finalizer import finalize_session
from .journal import (
    FLAG_INDICATION,
    FLAG_OUTSIDE_SESSION,
    Frame,
    JournalWriter,
    Source,
    encode_frame,
)
from .models import SessionPaths, SessionResult, TrialLabels
from .protocol import RECORD_SIZE
from .samples import EMPTY_WINDOW, LiveWindow, make_live_window
from .session_data import SessionData
from .storage import now_iso, storage_advice

log = logging.getLogger(__name__)

QUEUE_CAPACITY = 8192
MAX_BATCH = 256
SYNC_INTERVAL_S = 1.0
RETRY_INTERVAL_S = 1.0
RATE_WINDOW_S = 3.0


@dataclass(frozen=True)
class RecorderStats:
    unique: int
    journaled_records: int
    missing: int
    duplicates: int
    conflicts: int
    malformed: int
    out_of_order: int
    lost_packets: int
    queue_size: int
    queue_capacity: int
    receive_rate_hz: float | None
    device_seconds: float
    markers: int
    storage_error: str | None
    journal_bytes: int
    last_seq: int


class SessionRecorder:
    """Satu objek per sesi lokal. Sesi baru selalu memakai objek baru."""

    def __init__(
        self,
        paths: SessionPaths,
        labels: TrialLabels,
        device: dict[str, Any],
        *,
        origin: str = "recording",
        recovered_from: list[str] | None = None,
    ) -> None:
        self.paths = paths
        self.labels = labels
        self.data = SessionData()
        self._header = {
            "format": 1,
            "app": {"name": APP_NAME, "version": APP_VERSION},
            "pc_session_id": paths.pc_session_id,
            "base_name": paths.base,
            "labels": labels.to_dict(),
            "device": device,
            "origin": origin,
            "recovered_from": recovered_from,
            "created": now_iso(),
            "created_mono_ns": time.monotonic_ns(),
        }
        self._queue: queue.Queue[tuple[int, int, int, int, bytes]] = queue.Queue(QUEUE_CAPACITY)
        self._loss_lock = threading.Lock()
        self._loss = {"packets": 0, "records": 0, "other_frames": 0}
        self._lost_total = 0
        self._folder_created = False
        self._journal: JournalWriter | None = None
        self._backlog = bytearray()
        self._backlog_records = 0
        self._journaled_records = 0
        self._next_index = 0
        self._next_retry = 0.0
        self._storage_error: str | None = None
        self._writer_error: str | None = None
        self._close_error: str | None = None
        self._finish = threading.Event()
        self._finalized = False
        self._thread = threading.Thread(target=self._run, name="penulis-jurnal", daemon=True)
        self._arrivals: deque[tuple[float, int]] = deque()
        # Diset thread BLE tepat sebelum START ditulis; Data sebelum itu bukan bagian sesi.
        self.accepting = False
        self.last_received_seq: int | None = None
        self.data_packets = 0

    # --- Siklus hidup -------------------------------------------------------

    def open(self, seed: Iterable[Frame] = ()) -> None:
        """Buat folder dan jurnal lalu mulai thread penulis. Melempar OSError bila gagal.

        `seed` adalah frame dari jurnal lokal lain untuk sesi perangkat yang sama. Frame
        disalin ke jurnal baru; berkas sumber tidak disentuh.
        """
        self.paths.folder.mkdir(parents=True, exist_ok=False)
        self._folder_created = True
        self._journal = JournalWriter(self.paths.journal)
        block = bytearray()
        self._encode(block, Source.HEADER, 0, 0, time.monotonic_ns(), _dump(self._header))
        seeded = False
        for frame in seed:
            if not seeded:
                self._encode_event(block, "seed_begin", {})
                seeded = True
            self._encode(block, frame.source, frame.flags, frame.conn, frame.t_mono_ns, frame.payload)
        if seeded:
            self._encode_event(block, "seed_end", {})
        self._journal.append(block)
        self._journal.sync()
        self._journaled_records = self.data.store.counters.unique
        self._thread.start()

    def discard_empty(self) -> bool:
        """Hapus folder sesi yang belum pernah menerima sampel (START ditolak)."""
        self._stop_writer()
        if not self._folder_created:
            return False
        if self.data.store.counters.records or self.data.store.counters.malformed_packets:
            return False
        try:
            if self._journal is not None:
                self._journal.close()
            self.paths.journal.unlink(missing_ok=True)
            self.paths.folder.rmdir()
        except OSError as exc:
            log.warning("folder sesi kosong tidak dapat dihapus: %s", exc)
            return False
        return True

    def finalize(self) -> SessionResult:
        """Kosongkan antrean, tutup jurnal, lalu buat CSV dan metadata.

        Boleh dipanggil lagi setelah disk penuh: sampel dan sisa jurnal masih ada di memori.
        """
        self._stop_writer()
        errors = []
        if self._writer_error:
            errors.append(f"Penulis jurnal berhenti karena kesalahan: {self._writer_error}.")
        if self._close_error:
            errors.append(f"Jurnal gagal ditutup dengan benar. {self._close_error}")
        if self._backlog:
            errors.append(
                f"{len(self._backlog)} byte jurnal tidak dapat ditulis. {self._storage_error or ''}".strip()
            )
        retry, self._finalized = self._finalized, True
        return finalize_session(self.data, self.paths, storage_errors=errors, retry=retry)

    def _stop_writer(self) -> None:
        self.accepting = False
        self._finish.set()
        if self._thread.is_alive():
            self._thread.join()
        self._flush_backlog(force=True)
        journal = self._journal
        if journal is not None and not self._backlog:  # sisa jurnal masih bisa dicoba lagi nanti
            try:
                journal.close()
            except OSError as exc:
                self._close_error = storage_advice(exc)
                log.exception("jurnal gagal ditutup")

    # --- Masukan dari thread BLE dan GUI ------------------------------------

    def push(self, source: Source, payload: bytes, conn: int, *, indication: bool) -> bool:
        """Masukkan payload mentah. Tidak pernah memblokir. False berarti antrean penuh."""
        flags = FLAG_INDICATION if indication else 0
        if source is Source.DATA:
            if self.accepting:
                self.data_packets += 1
                if len(payload) >= RECORD_SIZE:
                    self.last_received_seq = int.from_bytes(payload[-RECORD_SIZE:][:4], "little")
            else:
                flags |= FLAG_OUTSIDE_SESSION
        return self._put(source, flags, conn, payload)

    def event(self, kind: str, **fields: Any) -> bool:
        return self._put(Source.EVENT, 0, 0, _dump(_event(kind, fields)))

    def mark(self, note: str) -> bool:
        """Penanda manual. Bukan waktu benturan terukur."""
        fields = {
            "note": note,
            "mono_ns": time.monotonic_ns(),
            "last_received_seq": self.last_received_seq,
            "meaning": "penanda operator, bukan waktu benturan terukur",
        }
        return self.event("marker", **fields)

    def _put(self, source: int, flags: int, conn: int, payload: bytes) -> bool:
        try:
            self._queue.put_nowait((source, flags, conn, time.monotonic_ns(), payload))
            return True
        except queue.Full:
            with self._loss_lock:
                if source == Source.DATA:
                    self._loss["packets"] += 1
                    self._loss["records"] += len(payload) // RECORD_SIZE
                    self._lost_total += 1
                else:
                    self._loss["other_frames"] += 1
            return False

    # --- Pembacaan ----------------------------------------------------------

    @property
    def queue_empty(self) -> bool:
        return self._queue.unfinished_tasks == 0

    @property
    def overflowed(self) -> bool:
        return self._lost_total > 0

    @property
    def storage_error(self) -> str | None:
        return self._storage_error or self._writer_error

    def missing_below(self, count: int) -> int:
        with self.data.lock:
            return self.data.store.missing_below(count)

    def stats(self) -> RecorderStats:
        data = self.data
        with data.lock:
            store = data.store
            counters = store.counters
            last = store.record(store.highest)
            now = time.monotonic()
            while self._arrivals and now - self._arrivals[0][0] > RATE_WINDOW_S:
                self._arrivals.popleft()
            rate = None
            if len(self._arrivals) >= 2:
                span = now - self._arrivals[0][0]
                if span > 0.5:
                    rate = (sum(n for _, n in self._arrivals) - self._arrivals[0][1]) / span
            final = data.summary is not None and data.summary.is_final
            return RecorderStats(
                unique=counters.unique,
                journaled_records=self._journaled_records,
                missing=store.missing_below(data.expected_count() if final else store.highest + 1),
                duplicates=counters.duplicates,
                conflicts=counters.conflicts,
                malformed=counters.malformed_packets + counters.invalid_seq,
                out_of_order=counters.out_of_order,
                lost_packets=self._lost_total,
                queue_size=self._queue.qsize(),
                queue_capacity=QUEUE_CAPACITY,
                receive_rate_hz=rate,
                device_seconds=int(last["t_us"]) / 1e6 if last is not None else 0.0,
                markers=len(data.markers),
                storage_error=self.storage_error,
                journal_bytes=self._journal.size if self._journal else 0,
                last_seq=store.highest,
            )

    def live_window(self, seconds: float) -> LiveWindow:
        data = self.data
        with data.lock:
            config = data.config
            if config is None or data.store.highest < 0:
                return EMPTY_WINDOW
            # Cadangan 15% karena laju nyata sensor dapat sedikit di atas nominal.
            count = int(seconds * config.odr_nominal_mhz / 1000 * 1.15) + 32
            rec, have = data.store.tail(count)
        return make_live_window(
            rec,
            have,
            seconds,
            config.nominal_period_us,
            config.accel_ug_per_lsb / 1e6,
            config.gyro_udps_per_lsb / 1e6,
        )

    def event_times(self) -> list[tuple[float, str]]:
        """Posisi isyarat gerak dan penanda pada sumbu waktu perangkat, untuk grafik."""
        data = self.data
        with data.lock:
            found = []
            for event in data.events:
                kind = event.get("event")
                if kind not in ("marker", "movement_cue"):
                    continue
                sample = data.store.record(event.get("last_received_seq") or 0)
                if sample is not None:
                    label = "isyarat gerak" if kind == "movement_cue" else event.get("note") or "tanda"
                    found.append((int(sample["t_us"]) / 1e6, label))
            return found

    # --- Thread penulis -----------------------------------------------------

    def _run(self) -> None:
        last_sync = time.monotonic()
        unsynced = False
        while True:
            batch = self._next_batch()
            try:
                block = bytearray()
                self._report_loss(block)
                for source, flags, conn, t_ns, payload in batch:
                    self._encode(block, source, flags, conn, t_ns, payload)
                self._note_arrivals(batch)
                if block:
                    self._backlog += block
                    self._backlog_records = self.data.store.counters.unique
                self._flush_backlog(force=self._finish.is_set())
                unsynced = unsynced or bool(block)
                now = time.monotonic()
                if unsynced and not self._backlog and now - last_sync >= SYNC_INTERVAL_S:
                    self._sync()
                    last_sync, unsynced = now, False
            except Exception as exc:  # thread ini tidak boleh mati diam-diam
                log.exception("thread penulis gagal")
                self._writer_error = f"{type(exc).__name__}: {exc}"
            finally:
                for _ in batch:
                    self._queue.task_done()
            if self._finish.is_set() and not batch and self._queue.empty():
                break

    def _note_arrivals(self, batch: list[tuple[int, int, int, int, bytes]]) -> None:
        with self.data.lock:
            for source, flags, _, t_ns, payload in batch:
                if source == Source.DATA and not flags & FLAG_OUTSIDE_SESSION:
                    self._arrivals.append((t_ns / 1e9, len(payload) // RECORD_SIZE))

    def _next_batch(self) -> list[tuple[int, int, int, int, bytes]]:
        batch = []
        try:
            batch.append(self._queue.get(timeout=0.1))
            while len(batch) < MAX_BATCH:
                batch.append(self._queue.get_nowait())
        except queue.Empty:
            pass
        return batch

    def _report_loss(self, block: bytearray) -> None:
        with self._loss_lock:
            if not any(self._loss.values()):
                return
            loss, self._loss = self._loss, {"packets": 0, "records": 0, "other_frames": 0}
        self._encode_event(block, "queue_loss", loss)

    def _encode_event(self, block: bytearray, kind: str, fields: dict[str, Any]) -> None:
        self._encode(block, Source.EVENT, 0, 0, time.monotonic_ns(), _dump(_event(kind, fields)))

    def _encode(
        self, block: bytearray, source: int, flags: int, conn: int, t_ns: int, payload: bytes
    ) -> None:
        frame = Frame(self._next_index, source, flags, conn, t_ns, payload)
        self._next_index += 1
        block += encode_frame(frame)
        self.data.apply(frame)

    def _flush_backlog(self, *, force: bool) -> None:
        """Tulis sisa jurnal. Bila disk penuh, data ditahan di RAM dan dicoba lagi tiap detik."""
        if not self._backlog or self._journal is None:
            return
        now = time.monotonic()
        if self._storage_error and not force and now < self._next_retry:
            return
        try:
            self._journal.append(self._backlog)
        except OSError as exc:
            if self._storage_error is None:
                log.exception("jurnal gagal ditulis")
            self._storage_error = storage_advice(exc)
            self._next_retry = now + RETRY_INTERVAL_S
            return
        self._backlog = bytearray()
        self._journaled_records = self._backlog_records
        self._storage_error = None

    def _sync(self) -> None:
        if self._journal is None:
            return
        try:
            self._journal.sync()
        except OSError as exc:
            log.exception("fsync jurnal gagal")
            self._storage_error = storage_advice(exc)
            self._next_retry = time.monotonic() + RETRY_INTERVAL_S


def _event(kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {"event": kind, "wall": now_iso(), **fields}


def _dump(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

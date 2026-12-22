"""Keputusan COMPLETE / INCOMPLETE / UNVERIFIED untuk satu sesi.

Bukti kehilangan selalu mengalahkan ketidakpastian. COMPLETE hanya diberikan bila tidak ada
bukti kehilangan dan tidak ada satu pun keraguan yang tersisa.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .models import Integrity
from .protocol import (
    SESSION_FLAGS,
    SESSION_LOSS_MASK,
    StopReason,
    config_blockers,
    config_mismatches,
    flag_descriptions,
    flag_names,
    stop_reason_text,
)
from .samples import AXES, Timeline
from .session_data import SessionData


@dataclass(frozen=True)
class IntegrityResult:
    status: Integrity
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]


def describe_ranges(ranges: list[tuple[int, int]], limit: int = 5) -> str:
    parts = [str(a) if a == b else f"{a}–{b}" for a, b in ranges[:limit]]
    if len(ranges) > limit:
        parts.append(f"dan {len(ranges) - limit} rentang lain")
    return ", ".join(parts)


def saturation_counts(rows: np.ndarray) -> dict[str, int]:
    """Jumlah sampel di ujung rentang int16 per sumbu. Hanya untuk tinjauan."""
    values = rows["v"]
    hits = np.count_nonzero((values == 32767) | (values == -32768), axis=0)
    return {axis: int(n) for axis, n in zip(AXES, hits)}


def evaluate(
    data: SessionData,
    timeline: Timeline,
    saturation: dict[str, int],
    *,
    csv_rows: int | None,
    storage_errors: list[str],
    journal_damaged: bool = False,
) -> IntegrityResult:
    """Nilai kelengkapan. `csv_rows` None berarti CSV tidak dibuat."""
    store = data.store
    counters = store.counters
    summary = data.summary
    final = summary if summary is not None and summary.is_final else None
    count = data.expected_count()

    losses: list[str] = []
    doubts: list[str] = []
    warnings: list[str] = []

    # --- Bukti kehilangan ---
    missing = store.missing_below(count)
    if missing:
        where = describe_ranges(store.missing_ranges(count))
        losses.append(f"{missing} dari {count} sampel tidak tersimpan di PC (seq {where}).")
    if final is not None:
        extra = store.beyond(final.records_acquired)
        if extra:
            losses.append(f"{extra} sampel bernomor di luar batas akhir yang dilaporkan firmware.")
    if counters.conflicts:
        losses.append(f"{counters.conflicts} sampel datang dengan nomor sama tetapi isi berbeda.")
    loss_flags = data.flags_seen & SESSION_LOSS_MASK
    if loss_flags:
        detail = "; ".join(flag_descriptions(loss_flags, SESSION_FLAGS))
        losses.append(f"Firmware menandai kehilangan data: {detail}.")
    stop_reason = final.stop_reason if final is not None else data.stop_reason_seen
    if stop_reason not in (StopReason.NONE, StopReason.STOP_COMMAND):
        losses.append(f"Firmware menghentikan sesi: {stop_reason_text(stop_reason)}.")
    if summary is not None and summary.samples_dropped_at_stop:
        losses.append(f"Firmware membuang {summary.samples_dropped_at_stop} sampel di akhir sesi.")
    if data.reboot_detected:
        losses.append("Perangkat reboot saat sesi berjalan, data di memorinya hilang.")
    losses.extend(storage_errors)
    if csv_rows is not None and csv_rows != counters.unique:
        losses.append(f"CSV berisi {csv_rows} baris, sampel unik {counters.unique}.")

    # --- Keraguan ---
    if counters.unique == 0:
        doubts.append("Tidak ada sampel yang diterima.")
    if data.session_id is None:
        doubts.append("START tidak terkonfirmasi, identitas sesi perangkat tidak diketahui.")
    elif data.config is not None and data.session_id >> 16 != data.config.boot_nonce:
        doubts.append("ID sesi tidak cocok dengan boot_nonce perangkat.")
    if final is None:
        doubts.append("Session Summary final tidak diterima, jumlah sampel akhir tidak dapat dibuktikan.")
    else:
        n = final.records_acquired
        if n == 0:
            doubts.append("Firmware melaporkan 0 sampel.")
        else:
            if final.first_seq != 0 or final.last_seq != n - 1:
                doubts.append(f"Rentang seq di Summary tidak konsisten ({final.first_seq}–{final.last_seq}).")
            last = store.record(n - 1)
            if last is not None and int(last["t_us"]) != final.last_timestamp_us:
                doubts.append("Timestamp sampel terakhir berbeda dari Summary.")
        if not final.firmware_complete:
            doubts.append("Firmware tidak menandai sesi ini FIRMWARE_COMPLETE.")
        if final.records_acked != n:
            doubts.append(f"Firmware mencatat {final.records_acked} dari {n} sampel terkonfirmasi.")
        if final.stop_reason == StopReason.NONE:
            doubts.append("Summary final tidak memuat alasan berhenti.")
    first = store.record(0)
    if first is not None and int(first["t_us"]) != 0:
        doubts.append("Sampel pertama tidak bertimestamp 0.")
    if timeline.backwards:
        doubts.append(f"Timestamp mundur atau berhenti di {timeline.backwards} tempat.")
    if timeline.ambiguous_gaps:
        doubts.append("Ada celah terlalu panjang sehingga rollover timestamp tidak dapat dipastikan.")
    if counters.invalid_seq:
        doubts.append(f"{counters.invalid_seq} sampel bernomor tidak wajar diabaikan.")
    if data.config is None:
        doubts.append("Configuration tidak tersedia, satuan fisik tidak dapat dihitung.")
    else:
        doubts.extend(config_blockers(data.config))
    if csv_rows is None and counters.unique:
        doubts.append("CSV tidak dibuat.")

    # --- Catatan tinjauan ---
    if data.config is not None:
        warnings.extend(config_mismatches(data.config))
    other_flags = data.flags_seen & ~SESSION_LOSS_MASK
    if other_flags:
        warnings.append("Flag sesi: " + ", ".join(flag_names(other_flags, SESSION_FLAGS)) + ".")
    if summary is not None:
        if summary.anchors_rejected:
            warnings.append(f"{summary.anchors_rejected} anchor timestamp ditolak firmware.")
        if summary.samples_extrapolated:
            warnings.append(f"{summary.samples_extrapolated} timestamp hasil ekstrapolasi.")
        if summary.ts_monotonic_fixes:
            warnings.append(f"{summary.ts_monotonic_fixes} koreksi monotonik timestamp.")
    if timeline.interval_outliers:
        warnings.append(f"{timeline.interval_outliers} jarak waktu antarsampel di luar ±15% nominal.")
    if timeline.epoch_estimated:
        warnings.append("Rollover sebelum sampel pertama diperkirakan dari nomor seq.")
    if counters.malformed_packets:
        warnings.append(f"{counters.malformed_packets} paket Data berukuran tidak sah disimpan di jurnal saja.")
    if data.lost_packets or data.lost_frames:
        warnings.append(
            f"Antrean PC pernah penuh: {data.lost_packets} paket data ({data.lost_records} sampel) "
            f"dan {data.lost_frames} frame lain tidak masuk jurnal."
        )
    if data.outside_packets:
        warnings.append(f"{data.outside_packets} paket Data tiba sebelum START dan tidak dipakai.")
    if data.value_errors:
        warnings.append(f"{data.value_errors} nilai Status, Summary, atau Configuration tidak dapat diuraikan.")
    if journal_damaged:
        warnings.append("Sebagian jurnal mentah rusak dan dilewati.")
    saturated = [f"{axis} {n}" for axis, n in saturation.items() if n]
    if saturated:
        warnings.append("Sensor menyentuh batas rentang: " + ", ".join(saturated) + " sampel.")

    if losses:
        return IntegrityResult(Integrity.INCOMPLETE, tuple(losses + doubts), tuple(warnings))
    if doubts:
        return IntegrityResult(Integrity.UNVERIFIED, tuple(doubts), tuple(warnings))
    reason = f"Seluruh {count} sampel (seq 0–{count - 1}) cocok dengan Summary firmware dan tersimpan di CSV."
    return IntegrityResult(Integrity.COMPLETE, (reason,), tuple(warnings))

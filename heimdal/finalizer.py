"""Finalisasi sesi: CSV, penilaian integritas, metadata JSON, dan indeks."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import APP_NAME, APP_VERSION
from .integrity import IntegrityResult, evaluate, saturation_counts
from .models import Integrity, LabelReview, SessionPaths, SessionResult, TrialLabels
from .protocol import (
    DEVICE_FLAGS,
    FLAG_HFCLK_NOT_XTAL,
    SESSION_FLAGS,
    PROTOCOL_VERSION,
    Config,
    StopReason,
    config_blockers,
    config_mismatches,
    enum_name,
    flag_names,
)
from .samples import Timeline, build_timeline
from .session_data import SessionData
from .storage import (
    CsvVerificationError,
    move_without_overwrite,
    now_iso,
    storage_advice,
    update_index,
    verify_csv,
    write_csv,
    write_json_atomic,
)

log = logging.getLogger(__name__)

MAX_LISTED_GAPS = 2000


def finalize_session(
    data: SessionData,
    paths: SessionPaths,
    *,
    storage_errors: list[str],
    journal_damaged: bool = False,
    retry: bool = False,
) -> SessionResult:
    """Buat CSV, metadata, dan baris indeks. Tidak pernah mengubah jurnal.

    Kegagalan disk tidak menghentikan proses: hasil tetap dikembalikan berstatus
    INCOMPLETE dan `problems` menjelaskan apa yang tidak tersimpan. `retry` mengganti CSV
    dari percobaan finalisasi sebelumnya untuk sesi yang sama.

    Dipanggil setelah penulis berhenti, jadi `data` tidak berubah lagi dan tidak dikunci;
    mengunci di sini akan membekukan GUI selama CSV ditulis.
    """
    errors = list(storage_errors)
    problems: list[str] = []
    rows = data.store.rows()
    timeline = build_timeline(rows, data.period_us)
    saturation = saturation_counts(rows)
    config = data.config
    csv_rows: int | None = None
    partial_ready = False

    if len(rows) and config is not None and not config_blockers(config):
        try:
            csv_rows = _write_verified_csv(paths.csv_partial, timeline, rows, config)
            partial_ready = True
        except OSError as exc:
            errors.append(f"CSV gagal ditulis. {storage_advice(exc)}")
        except CsvVerificationError as exc:
            errors.append(f"CSV gagal diverifikasi: {exc}.")

    def judge() -> IntegrityResult:
        return evaluate(
            data,
            timeline,
            saturation,
            csv_rows=csv_rows,
            storage_errors=errors,
            journal_damaged=journal_damaged,
        )

    verdict = judge()
    ready = _export_ready(verdict, config)
    csv_path: Path | None = None
    if partial_ready:
        target = paths.csv_final(ready)
        try:
            if retry:
                for earlier in (paths.csv_final(True), paths.csv_final(False)):
                    earlier.unlink(missing_ok=True)
            move_without_overwrite(paths.csv_partial, target)
            csv_path = target
        except OSError as exc:
            errors.append(f"CSV gagal dipindahkan ke {target.parent.name}. {storage_advice(exc)}")
            csv_rows = None
            verdict = judge()
            ready = False

    meta = _build_metadata(
        data, paths, rows, timeline, saturation, verdict, ready, csv_path, csv_rows
    )

    metadata_path: Path | None = None
    try:
        write_json_atomic(paths.metadata, meta)
        metadata_path = paths.metadata
    except OSError as exc:
        log.exception("metadata gagal ditulis")
        problems.append(f"Metadata JSON gagal ditulis. {storage_advice(exc)}")
    if metadata_path is not None:
        try:
            update_index(paths.root, meta)
        except OSError as exc:
            log.warning("indeks gagal diperbarui: %s", exc)
            problems.append(
                "metadata.csv gagal diperbarui, mungkin sedang dibuka di Excel. "
                "Tutup berkas itu, lalu pilih Bangun ulang indeks di halaman Riwayat."
            )
    return SessionResult(
        base=paths.base,
        status=verdict.status,
        reasons=verdict.reasons,
        warnings=verdict.warnings,
        export_ready=ready,
        metadata=meta,
        csv_path=csv_path,
        metadata_path=metadata_path,
        folder=paths.folder,
        csv_rows=csv_rows or 0,
        problems=tuple(errors + problems),
        retryable=bool(errors) or metadata_path is None,
    )


def _write_verified_csv(path: Path, timeline: Timeline, rows: np.ndarray, config: Config) -> int:
    path.unlink(missing_ok=True)  # sisa percobaan finalisasi sebelumnya untuk sesi yang sama
    args = (timeline.t_us, rows["v"], config.accel_ug_per_lsb, config.gyro_udps_per_lsb)
    write_csv(path, *args)
    return verify_csv(path, *args)


def _export_ready(verdict: IntegrityResult, config: Config | None) -> bool:
    return (
        verdict.status is Integrity.COMPLETE
        and config is not None
        and not config_mismatches(config)
    )


def _seconds_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds(), 3)


def _relative(path: Path | None, root: Path) -> str | None:
    return path.relative_to(root).as_posix() if path is not None else None


def _build_metadata(
    data: SessionData,
    paths: SessionPaths,
    rows: np.ndarray,
    timeline: Timeline,
    saturation: dict[str, int],
    verdict: IntegrityResult,
    ready: bool,
    csv_path: Path | None,
    csv_rows: int | None,
) -> dict[str, Any]:
    header = data.header
    config = data.config
    summary = data.summary
    final = summary if summary is not None and summary.is_final else None
    counters = data.store.counters
    count = data.expected_count()
    gaps = data.store.missing_ranges(count)
    labels = (data.labels or TrialLabels("", "", "", 0)).to_dict()
    has_rows = len(timeline.t_us) > 0
    measured = summary.measured_rate_mhz / 1000 if summary and summary.measured_rate_mhz else None
    stop_code = summary.stop_reason if summary is not None else data.stop_reason_seen

    return {
        "schema_version": 1,
        "app": {"name": APP_NAME, "version": APP_VERSION, "finalized_at": now_iso()},
        "session": {
            "pc_session_id": paths.pc_session_id,
            "base_name": paths.base,
            "firmware_session_id": f"0x{data.session_id:08X}" if data.session_id is not None else None,
            "start_confirmed": data.start_confirmed,
            "origin": header.get("origin", "recording"),
            "recovered_from": header.get("recovered_from"),
        },
        "labels": labels,
        "labels_original": dict(labels),
        "label_history": [],
        "label_review": {"status": str(LabelReview.PENDING), "note": "", "reviewed_at": None},
        "time": {
            "start": data.start_wall,
            "end": data.end_wall,
            "pc_elapsed_s": _seconds_between(data.start_wall, data.end_wall),
            "duration_s": round(int(timeline.t_us[-1]) / 1e6, 6) if has_rows else None,
            "duration_source": "timestamp perangkat pada sampel terakhir yang tersimpan" if has_rows else None,
            "note": "start dan end adalah jam PC saat START/OK dan akhir sesi terkonfirmasi",
        },
        "device": {
            "name": header.get("device", {}).get("name"),
            "address": header.get("device", {}).get("address"),
            "firmware_version": config.firmware_version if config else None,
            "protocol_version": config.version if config else PROTOCOL_VERSION,
            "boot_nonce": f"0x{config.boot_nonce:04X}" if config else None,
            "sensor_model": config.sensor_name if config else None,
            "sensor_who_am_i": f"0x{config.sensor_id:02X}" if config else None,
            "device_flags": (
                flag_names(data.last_status.device_flags, DEVICE_FLAGS) if data.last_status else None
            ),
        },
        "sampling": {
            "odr_nominal_hz": config.odr_nominal_mhz / 1000 if config else None,
            "measured_rate_hz": measured,
            "measured_period_ns": summary.measured_period_ns or None if summary else None,
            "measured_rate_basis": (
                "TIMER3 nRF52840 dari kristal HFXO, antara anchor pertama dan terakhir" if measured else None
            ),
            "measured_rate_clock_ok": (
                not data.flags_seen & FLAG_HFCLK_NOT_XTAL if measured else None
            ),
            "accel_range_g": config.accel_fs_g if config else None,
            "gyro_range_dps": config.gyro_fs_dps if config else None,
            "accel_g_per_lsb": config.accel_ug_per_lsb / 1e6 if config else None,
            "gyro_dps_per_lsb": config.gyro_udps_per_lsb / 1e6 if config else None,
            "accel_unit": "g",
            "gyro_unit": "dps",
            "timestamp_unit": "ms",
            "timestamp_source": "timestamp_us perangkat relatif terhadap seq 0",
            "timestamp_is_estimate": True,
            "timestamp_note": (
                "Hanya sampel anchor (sekitar setiap 8 sampel) diukur langsung. Sampel lain "
                "direkonstruksi firmware dengan interpolasi linear antara dua anchor."
            ),
            "config_mismatches": config_mismatches(config) if config else None,
            "config_raw_hex": data.config_raw.hex() if data.config_raw else None,
            "config": _config_dict(config),
        },
        "counts": {
            "firmware_acquired": final.records_acquired if final else None,
            "firmware_acquired_at_least": data.acquired_floor or None,
            "firmware_acked": final.records_acked if final else None,
            "received_records": counters.records,
            "received_packets": counters.packets,
            "unique": counters.unique,
            "csv_rows": csv_rows,
            "missing": data.store.missing_below(count) if (final or count) else None,
            "duplicates": counters.duplicates,
            "conflicts": counters.conflicts,
            "out_of_order": counters.out_of_order,
            "malformed_packets": counters.malformed_packets,
            "invalid_seq": counters.invalid_seq,
            "outside_session_packets": data.outside_packets,
            "pc_queue_lost_packets": data.lost_packets,
            "pc_queue_lost_records": data.lost_records,
        },
        "sequence": {
            "first": data.store.first_seq(),
            "last": data.store.highest if data.store.highest >= 0 else None,
            "firmware_last": final.last_seq if final and final.records_acquired else None,
            "missing_ranges": [list(pair) for pair in gaps[:MAX_LISTED_GAPS]],
            "missing_ranges_total": len(gaps),
        },
        "conflicts": data.store.conflict_list,
        "timeline": {
            "rollovers": timeline.rollovers,
            "backwards": timeline.backwards,
            "interval_outliers": timeline.interval_outliers,
            "ambiguous_gaps": timeline.ambiguous_gaps,
            "epoch_estimated": timeline.epoch_estimated,
            "examples": timeline.examples,
        },
        "saturation_samples": saturation,
        "overflow": {
            "ring_overflows": summary.ring_overflows if summary else None,
            "fifo_overruns": summary.fifo_overruns if summary else None,
            "samples_dropped_at_stop": summary.samples_dropped_at_stop if summary else None,
        },
        "stop": {
            "pc_request": data.stop_request,
            "firmware_reason": enum_name(StopReason, stop_code) if stop_code else None,
        },
        "session_flags": flag_names(data.flags_seen, SESSION_FLAGS) if data.last_status or summary else None,
        "firmware_summary": dict(summary._asdict()) if summary else None,
        "firmware_summary_final": final is not None,
        "markers": [_with_device_time(event, rows, timeline) for event in data.markers],
        "movement_cue": next(
            (
                _with_device_time(event, rows, timeline)
                for event in data.events
                if event.get("event") == "movement_cue"
            ),
            None,
        ),
        "events": data.events,
        "integrity": {
            "status": str(verdict.status),
            "reasons": list(verdict.reasons),
            "warnings": list(verdict.warnings),
            "export_ready": ready,
            "note": "Status integritas tidak menilai kebenaran label atau kelayakan untuk training.",
        },
        "files": {
            "csv": _relative(csv_path, paths.root),
            "metadata": _relative(paths.metadata, paths.root),
            "journal": _relative(paths.journal, paths.root),
        },
    }


def _with_device_time(event: dict[str, Any], rows: np.ndarray, timeline: Timeline) -> dict[str, Any]:
    """Tambahkan timestamp sampel terakhir yang sudah diterima PC saat kejadian dicatat."""
    seq = event.get("last_received_seq")
    stamp = None
    if seq is not None and len(rows):
        at = int(np.searchsorted(rows["seq"], seq))
        if at < len(rows) and int(rows["seq"][at]) == seq:
            stamp = int(timeline.t_us[at]) / 1000
    return dict(event, last_received_timestamp_ms=stamp)


def _config_dict(config: Config | None) -> dict[str, Any] | None:
    if config is None:
        return None
    value = dict(config._asdict())
    value["regs"] = config.regs.hex()
    return value

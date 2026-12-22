"""Keadaan satu sesi yang dibangun dari frame jurnal.

Perekaman langsung dan pemulihan memakai kode yang sama: apa pun yang diketahui aplikasi
tentang sebuah sesi harus dapat dibangun ulang dari jurnalnya.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from .journal import FLAG_OUTSIDE_SESSION, Frame, Source
from .models import TrialLabels
from .protocol import (
    Command,
    Config,
    DeviceState,
    ProtocolError,
    Result,
    Status,
    Summary,
    TornValue,
    TruncatedValue,
    parse_config,
    parse_status,
    parse_summary,
)
from .samples import SampleStore

log = logging.getLogger(__name__)

MAX_EVENTS = 5000


class SessionData:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.store = SampleStore()
        self.header: dict[str, Any] = {}
        self.labels: TrialLabels | None = None
        self.config: Config | None = None
        self.config_raw: bytes | None = None
        self.session_id: int | None = None
        self.start_confirmed = False
        self.summary: Summary | None = None
        self.last_status: Status | None = None
        self.flags_seen = 0
        self.stop_reason_seen = 0
        self.acquired_floor = 0
        self.reboot_detected = False
        self.outside_packets = 0
        self.value_errors = 0
        self.lost_packets = 0
        self.lost_records = 0
        self.lost_frames = 0
        self.markers: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.start_wall: str | None = None
        self.end_wall: str | None = None
        self.stop_request: str | None = None
        self._start_counter_before: int | None = None

    # --- Masukan ------------------------------------------------------------

    def apply(self, frame: Frame) -> None:
        with self.lock:
            match frame.source:
                case Source.DATA:
                    if frame.flags & FLAG_OUTSIDE_SESSION:
                        self.outside_packets += 1
                    else:
                        self.store.ingest(frame.payload, frame.index)
                case Source.STATUS:
                    self._apply_status(frame.payload)
                case Source.SUMMARY:
                    self._apply_summary(frame.payload)
                case Source.CONFIG:
                    self._apply_config(frame.payload)
                case Source.HEADER:
                    if not self.header:
                        self.header = frame.json()
                        self.labels = TrialLabels.from_dict(self.header.get("labels", {}))
                case Source.EVENT:
                    self._apply_event(frame.json())
                case _:
                    pass  # CONTROL hanya bukti, tidak mengubah keadaan

    def _apply_config(self, payload: bytes) -> None:
        if self.config is not None:
            return
        try:
            self.config = parse_config(payload)
            self.config_raw = payload
        except ProtocolError as exc:
            self._value_error("Configuration", exc)

    def _apply_status(self, payload: bytes) -> None:
        try:
            status = parse_status(payload)
        except (TruncatedValue, TornValue):
            return
        except ProtocolError as exc:
            self._value_error("Status", exc)
            return
        if self.session_id is None and self._is_start_response(status):
            self.session_id = status.session_id
            self.start_confirmed = True
        if self.session_id is None or status.session_id != self.session_id:
            return
        self.last_status = status
        self.flags_seen |= status.session_flags
        self.acquired_floor = max(self.acquired_floor, status.records_acquired)
        if status.stop_reason:
            self.stop_reason_seen = status.stop_reason

    def _is_start_response(self, status: Status) -> bool:
        return (
            self._start_counter_before is not None
            and status.command_counter == (self._start_counter_before + 1) & 0xFF
            and status.last_command == Command.START
            and status.last_result == Result.OK
            and status.session_id != 0
            and status.state in (DeviceState.RECORDING, DeviceState.DRAINING, DeviceState.SESSION_FINISHED)
        )

    def _apply_summary(self, payload: bytes) -> None:
        try:
            summary = parse_summary(payload)
        except (TruncatedValue, TornValue):
            return
        except ProtocolError as exc:
            self._value_error("Session Summary", exc)
            return
        if self.session_id is None or summary.session_id != self.session_id:
            return
        if self.summary is not None and self.summary.is_final and not summary.is_final:
            return
        self.summary = summary
        self.flags_seen |= summary.session_flags
        self.acquired_floor = max(self.acquired_floor, summary.records_acquired)

    def _apply_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if len(self.events) < MAX_EVENTS:
            self.events.append(event)
        match kind:
            case "start_sent":
                self._start_counter_before = int(event["counter_before"])
            case "start_confirmed":
                self.session_id = int(event["session_id"])
                self.start_confirmed = True
                self.start_wall = event.get("wall")
            case "attached":
                self.session_id = int(event["session_id"])
            case "stop_requested":
                self.stop_request = event.get("reason")
            case "stop_confirmed":
                self.end_wall = event.get("wall")
            case "session_ended":
                self.end_wall = self.end_wall or event.get("wall")
            case "marker":
                self.markers.append({k: v for k, v in event.items() if k != "event"})
            case "queue_loss":
                self.lost_packets += int(event.get("packets", 0))
                self.lost_records += int(event.get("records", 0))
                self.lost_frames += int(event.get("other_frames", 0))
            case "reboot_detected":
                self.reboot_detected = True

    def _value_error(self, name: str, exc: Exception) -> None:
        self.value_errors += 1
        log.warning("%s tidak dapat diuraikan: %s", name, exc)

    # --- Turunan ------------------------------------------------------------

    @property
    def period_us(self) -> float:
        return self.config.nominal_period_us if self.config else 1e6 / 208

    def expected_count(self) -> int:
        """Jumlah sampel acuan: angka final firmware, atau batas bawah yang sudah diketahui."""
        if self.summary is not None and self.summary.is_final:
            return self.summary.records_acquired
        return max(self.acquired_floor, self.store.highest + 1)

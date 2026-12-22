"""Protokol BLE HEIMDAL-PENDANT-01 versi 1.

Layout biner mengikuti struct packed little-endian di heimdal_pendant.ino
(ImuRecord, StatusMsg, SummaryMsg, ConfigMsg). Modul ini hanya berisi konstanta,
decoding, dan teks penjelasan. Tidak ada I/O di sini.
"""

from __future__ import annotations

import struct
from enum import IntEnum
from typing import NamedTuple

DEVICE_NAME = "HEIMDAL-PENDANT-01"
PROTOCOL_VERSION = 1

_UUID_SUFFIX = "-5441-4e44-8b3f-1c2d3e4f5a6b"
SERVICE_UUID = "7a1e1000" + _UUID_SUFFIX
DATA_UUID = "7a1e1001" + _UUID_SUFFIX
CONTROL_UUID = "7a1e1002" + _UUID_SUFFIX
STATUS_UUID = "7a1e1003" + _UUID_SUFFIX
CONFIG_UUID = "7a1e1004" + _UUID_SUFFIX
SUMMARY_UUID = "7a1e1005" + _UUID_SUFFIX

# UUID -> properti GATT yang semuanya harus ada
REQUIRED_CHARACTERISTICS: dict[str, tuple[str, ...]] = {
    DATA_UUID: ("notify",),
    CONTROL_UUID: ("write",),
    STATUS_UUID: ("read", "indicate"),
    CONFIG_UUID: ("read",),
    SUMMARY_UUID: ("read", "indicate"),
}
CHARACTERISTIC_NAMES = {
    DATA_UUID: "Data",
    CONTROL_UUID: "Control",
    STATUS_UUID: "Status",
    CONFIG_UUID: "Configuration",
    SUMMARY_UUID: "Session Summary",
}

RECORD_STRUCT = struct.Struct("<II6h")
STATUS_STRUCT = struct.Struct("<6BH6I3H2BH2B2I2H")
SUMMARY_STRUCT = struct.Struct("<4B2H12I2HI6HI4H")
CONFIG_STRUCT = struct.Struct("<4BI2H2I4H6BHI16sI")

RECORD_SIZE = 20
MAX_DATA_PAYLOAD = 240
FULL_MTU = 247
NO_LAST_SEQ = 0xFFFFFFFF
TIMESTAMP_WRAP_US = 1 << 32

assert RECORD_STRUCT.size == RECORD_SIZE
assert STATUS_STRUCT.size == 56
assert SUMMARY_STRUCT.size == 88
assert CONFIG_STRUCT.size == 60


class ProtocolError(Exception):
    """Nilai dari perangkat tidak dapat dipakai."""


class TruncatedValue(ProtocolError):
    """Isi hanya awalan nilai (indikasi pada MTU kecil). Baca ulang characteristic."""


class TornValue(ProtocolError):
    """update_counter berbeda dari update_counter_tail. Baca ulang characteristic."""


class UnsupportedVersion(ProtocolError):
    """Versi protokol tidak dikenal."""


class DeviceState(IntEnum):
    INITIALIZING = 0
    ADVERTISING = 1
    CONNECTED = 2
    READY = 3
    RECORDING = 4
    DRAINING = 5
    SESSION_FINISHED = 6
    ERROR = 7


SESSION_STATES = (
    DeviceState.RECORDING,
    DeviceState.DRAINING,
    DeviceState.SESSION_FINISHED,
)


class Command(IntEnum):
    NONE = 0
    START = 1
    STOP = 2
    STATUS = 3
    RESET_SESSION = 4
    INVALID = 255

    @property
    def payload(self) -> bytes:
        return self.name.encode("ascii")


class Result(IntEnum):
    OK = 0
    UNKNOWN_COMMAND = 1
    NOT_SUBSCRIBED = 2
    ALREADY_RECORDING = 3
    NOT_RECORDING = 4
    SESSION_NOT_RESET = 5
    DATA_PENDING = 6
    SENSOR_ERROR = 7
    SENSOR_SETTLING = 8
    TIMEBASE_FAULT = 9
    RECORDING_ACTIVE = 10
    INTERNAL_ERROR = 11


class Reason(IntEnum):
    COMMAND_RESPONSE = 1
    STATE_CHANGE = 2
    REFRESH = 3


class StopReason(IntEnum):
    NONE = 0
    STOP_COMMAND = 1
    RING_FULL = 2
    FIFO_OVERRUN = 3
    I2C_ERROR = 4
    SENSOR_RESET = 5
    SENSOR_STALL = 6
    FIFO_PATTERN = 7
    TIMEBASE_FAULT = 8
    INTERNAL = 9


SUMMARY_FINAL = 0x01
SUMMARY_ACTIVE = 0x02
SUMMARY_FIRMWARE_COMPLETE = 0x04
SUMMARY_HAS_DATA = 0x08

LINK_CONNECTED = 0x01
LINK_DATA_NOTIFY = 0x02
LINK_STATUS_INDICATE = 0x04
LINK_SUMMARY_INDICATE = 0x08
LINK_HFXO = 0x10
LINK_PHY_2M = 0x20
LINK_DLE = 0x40
LINK_SUBSCRIPTIONS = LINK_DATA_NOTIFY | LINK_STATUS_INDICATE | LINK_SUMMARY_INDICATE

SESSION_LOSS_MASK = 0x0000F037
FLAG_HFCLK_NOT_XTAL = 1 << 11
FLAG_DURATION_WRAP = 1 << 17

# (nama, arti) per bit
SESSION_FLAGS: tuple[tuple[str, str], ...] = (
    ("INCOMPLETE", "sesi berhenti bukan karena STOP"),
    ("RING_OVERFLOW", "buffer perangkat penuh, sesi dihentikan"),
    ("FIFO_OVERRUN", "FIFO sensor penuh dan menimpa data"),
    ("I2C_ERROR", "pernah terjadi error I2C, termasuk yang pulih"),
    ("I2C_DATA_LOSS", "error I2C saat membaca data FIFO"),
    ("LOSS_UNMEASURED", "ada sampel hilang di akhir dengan jumlah tidak terukur"),
    ("BLE_DISCONNECTED", "koneksi pernah putus selama sesi"),
    ("RESUBMITTED", "ada sampel yang dikirim ulang"),
    ("TS_EXTRAPOLATED", "sebagian timestamp diekstrapolasi"),
    ("ANCHOR_REJECTED", "ada anchor timestamp yang ditolak"),
    ("TS_MONOTONIC_FIX", "ada koreksi monotonik timestamp"),
    ("HFCLK_NOT_XTAL", "kristal HFXO sempat tidak berjalan"),
    ("SENSOR_RESET", "register sensor berubah karena reset atau brownout"),
    ("SENSOR_STALL", "sensor berhenti menghasilkan data"),
    ("FIFO_PATTERN", "posisi baca FIFO tidak selaras"),
    ("TIMEBASE_FAULT", "anchor timestamp tidak wajar terlalu lama"),
    ("BLE_SUBMIT_FAIL", "ada kegagalan mengirim notifikasi"),
    ("DURATION_WRAP", "sesi lebih dari 71,6 menit, timestamp melewati batas 32 bit"),
    ("INT1_MISSED", "interrupt sensor pernah terlambat, FIFO dibaca lewat polling"),
)

DEVICE_FLAGS: tuple[tuple[str, str], ...] = (
    ("LFXO_FAIL", "kristal 32,768 kHz tidak berjalan"),
    ("BLE_INIT_FAIL", "inisialisasi BLE gagal"),
    ("SENSOR_NOT_FOUND", "sensor tidak menjawab di alamat I2C 0x6A maupun 0x6B"),
    ("SENSOR_UNKNOWN_ID", "WHO_AM_I sensor tidak dikenal"),
    ("SENSOR_CONFIG_FAIL", "penulisan register sensor gagal"),
    ("I2C_100K_FALLBACK", "I2C berjalan di 100 kHz karena 390 kHz gagal"),
    ("FIFO_WORD_READ", "FIFO dibaca per word, lebih lambat dengan data yang sama"),
    ("INT1_NO_EDGE", "interrupt INT1 tidak terdeteksi"),
    ("PPI_CAPTURE_FAIL", "capture waktu hardware gagal"),
    ("SENSOR_CONFIG_LOST", "register sensor berubah saat berjalan"),
    ("SENSOR_REINIT", "sensor pernah diinisialisasi ulang"),
    ("HFXO_FAIL", "kristal HFXO tidak berjalan saat boot"),
    ("CMD_DROPPED", "ada perintah yang dibuang karena antrean penuh"),
    ("GATT_TIMEOUT", "indikasi tidak dikonfirmasi sehingga koneksi diputus perangkat"),
    ("PIN_MAP_MISMATCH", "board yang dipilih saat kompilasi tidak sesuai"),
    ("SENSOR_RUNTIME_FAULT", "sensor pernah terganggu saat berjalan"),
    ("POST_BLE_RECONFIG", "sensor dikonfigurasi ulang setelah BLE aktif"),
)

STATE_TEXT = {
    DeviceState.INITIALIZING: "Perangkat sedang boot",
    DeviceState.ADVERTISING: "Menunggu koneksi",
    DeviceState.CONNECTED: "Terhubung, syarat rekam belum lengkap",
    DeviceState.READY: "Siap merekam",
    DeviceState.RECORDING: "Sedang merekam",
    DeviceState.DRAINING: "Mengirim sisa data",
    DeviceState.SESSION_FINISHED: "Sesi selesai, menunggu ditutup",
    DeviceState.ERROR: "Sensor bermasalah",
}

RESULT_TEXT = {
    Result.OK: "Berhasil.",
    Result.UNKNOWN_COMMAND: "Perangkat tidak mengenal perintah. Pastikan firmware 1.0.0 terpasang.",
    Result.NOT_SUBSCRIBED: "Notifikasi Data atau indikasi Status belum aktif. Putuskan lalu hubungkan lagi.",
    Result.ALREADY_RECORDING: "Perangkat sudah merekam. Muat ulang status untuk melihat sesi yang berjalan.",
    Result.NOT_RECORDING: "Perangkat tidak sedang merekam.",
    Result.SESSION_NOT_RESET: "Sesi sebelumnya belum ditutup. Pilih Percobaan berikutnya atau pulihkan sesi lama.",
    Result.DATA_PENDING: "Perangkat masih menyimpan data yang belum terkirim. Pulihkan sesi lama lebih dahulu.",
    Result.SENSOR_ERROR: "Sensor tidak siap. Periksa kabel sensor, lalu pilih Inisialisasi ulang sensor.",
    Result.SENSOR_SETTLING: "Sensor baru dikonfigurasi. Tunggu sebentar lalu coba lagi.",
    Result.TIMEBASE_FAULT: "Interrupt sensor tidak datang atau waktunya tidak wajar. Periksa kabel INT1, lalu coba lagi.",
    Result.RECORDING_ACTIVE: "Perangkat masih merekam. Hentikan rekaman lebih dahulu.",
    Result.INTERNAL_ERROR: "Kondisi internal perangkat tidak konsisten. Matikan lalu nyalakan perangkat.",
}

STOP_REASON_TEXT = {
    StopReason.NONE: "belum berhenti",
    StopReason.STOP_COMMAND: "perintah STOP",
    StopReason.RING_FULL: "buffer perangkat penuh",
    StopReason.FIFO_OVERRUN: "FIFO sensor penuh",
    StopReason.I2C_ERROR: "error I2C",
    StopReason.SENSOR_RESET: "sensor reset",
    StopReason.SENSOR_STALL: "sensor berhenti mengirim data",
    StopReason.FIFO_PATTERN: "posisi baca FIFO tidak selaras",
    StopReason.TIMEBASE_FAULT: "basis waktu perangkat bermasalah",
    StopReason.INTERNAL: "kesalahan internal perangkat",
}

SENSOR_MODELS = {1: "LSM6DS3", 2: "LSM6DS3TR-C"}
_SENSOR_ID_FOR_MODEL = {1: 0x69, 2: 0x6A}


class Status(NamedTuple):
    version: int
    reason: int
    state: int
    last_command: int
    last_result: int
    command_counter: int
    update_counter: int
    session_id: int
    session_flags: int
    device_flags: int
    records_acquired: int
    records_submitted: int
    records_acked: int
    ring_used: int
    ring_max_used: int
    att_mtu: int
    records_per_notification: int
    link_flags: int
    conn_interval: int
    stop_reason: int
    sensor_id: int
    uptime_ms: int
    last_timestamp_us: int
    disconnects: int
    update_counter_tail: int


class Summary(NamedTuple):
    version: int
    flags: int
    stop_reason: int
    sensor_id: int
    update_counter: int
    reserved0: int
    session_id: int
    session_flags: int
    records_acquired: int
    first_seq: int
    last_seq: int
    records_submitted: int
    records_acked: int
    records_resubmitted: int
    last_timestamp_us: int
    measured_rate_mhz: int
    measured_period_ns: int
    anchors_valid: int
    anchors_rejected: int
    ts_monotonic_fixes: int
    samples_extrapolated: int
    fifo_overruns: int
    ring_overflows: int
    i2c_errors: int
    ble_submit_failures: int
    disconnects: int
    ring_max_used: int
    samples_dropped_at_stop: int
    fallback_drains: int
    hfclk_lost: int
    reserved1: int
    update_counter_tail: int

    @property
    def is_final(self) -> bool:
        return bool(self.flags & SUMMARY_FINAL)

    @property
    def firmware_complete(self) -> bool:
        return bool(self.flags & SUMMARY_FIRMWARE_COMPLETE)


class Config(NamedTuple):
    version: int
    sensor_id: int
    sensor_model: int
    i2c_addr: int
    odr_nominal_mhz: int
    record_size: int
    ring_capacity: int
    accel_ug_per_lsb: int
    gyro_udps_per_lsb: int
    accel_fs_g: int
    gyro_fs_dps: int
    fifo_watermark_sets: int
    i2c_khz: int
    fifo_read_mode: int
    ext_vcc: int
    fw_major: int
    fw_minor: int
    fw_patch: int
    max_records_per_notification: int
    boot_nonce: int
    timestamp_tick_hz: int
    regs: bytes
    device_flags: int

    @property
    def firmware_version(self) -> str:
        return f"{self.fw_major}.{self.fw_minor}.{self.fw_patch}"

    @property
    def sensor_name(self) -> str:
        return SENSOR_MODELS.get(self.sensor_model, "tidak dikenal")

    @property
    def nominal_period_us(self) -> float:
        return 1e9 / self.odr_nominal_mhz if self.odr_nominal_mhz else 0.0


def _check(data: bytes, layout: struct.Struct, label: str) -> None:
    if not data:
        raise TruncatedValue(f"{label} kosong")
    if data[0] != PROTOCOL_VERSION:
        raise UnsupportedVersion(
            f"{label} memakai protokol versi {data[0]}, aplikasi ini hanya mendukung versi {PROTOCOL_VERSION}"
        )
    if len(data) < layout.size:
        raise TruncatedValue(f"{label} hanya {len(data)} dari {layout.size} byte")
    if len(data) > layout.size:
        raise ProtocolError(f"{label} berukuran {len(data)} byte, seharusnya {layout.size}")


def parse_status(data: bytes) -> Status:
    _check(data, STATUS_STRUCT, "Status")
    value = Status._make(STATUS_STRUCT.unpack(data))
    if value.update_counter != value.update_counter_tail:
        raise TornValue("Status berubah saat dibaca")
    return value


def parse_summary(data: bytes) -> Summary:
    _check(data, SUMMARY_STRUCT, "Session Summary")
    value = Summary._make(SUMMARY_STRUCT.unpack(data))
    if value.update_counter != value.update_counter_tail:
        raise TornValue("Session Summary berubah saat dibaca")
    return value


def parse_config(data: bytes) -> Config:
    # Configuration tidak punya penghitung ekor, jadi hanya versi dan ukuran yang diperiksa.
    _check(data, CONFIG_STRUCT, "Configuration")
    return Config._make(CONFIG_STRUCT.unpack(data))


def data_payload_valid(size: int) -> bool:
    return RECORD_SIZE <= size <= MAX_DATA_PAYLOAD and size % RECORD_SIZE == 0


def counter_is_newer(new: int, old: int) -> bool:
    """Bandingkan update_counter uint16 dengan memperhitungkan rollover."""
    return 0 < ((new - old) & 0xFFFF) < 0x8000


def flag_names(value: int, table: tuple[tuple[str, str], ...]) -> list[str]:
    names = [name for bit, (name, _) in enumerate(table) if value & (1 << bit)]
    unknown = value >> len(table)
    if unknown:
        names.append(f"BIT_TIDAK_DIKENAL_0x{unknown << len(table):08X}")
    return names


def flag_descriptions(value: int, table: tuple[tuple[str, str], ...]) -> list[str]:
    return [f"{name}: {text}" for bit, (name, text) in enumerate(table) if value & (1 << bit)]


def enum_name(enum_type: type[IntEnum], value: int) -> str:
    try:
        return enum_type(value).name
    except ValueError:
        return f"TIDAK_DIKENAL_{value}"


def state_text(value: int) -> str:
    try:
        return STATE_TEXT[DeviceState(value)]
    except ValueError:
        return f"State {value} tidak dikenal"


def result_text(value: int) -> str:
    try:
        return RESULT_TEXT[Result(value)]
    except ValueError:
        return f"Kode hasil {value} tidak dikenal."


def stop_reason_text(value: int) -> str:
    try:
        return STOP_REASON_TEXT[StopReason(value)]
    except ValueError:
        return f"kode {value} tidak dikenal"


# FS_XL[3:2] CTRL1_XL -> (rentang g, ug/LSB); FS_G[3:2] CTRL2_G -> (rentang dps, udps/LSB)
_ACCEL_FS = {0: (2, 61), 1: (16, 488), 2: (4, 122), 3: (8, 244)}
_GYRO_FS = {0: (245, 8750), 1: (500, 17500), 2: (1000, 35000), 3: (2000, 70000)}
_ODR_208_CODE = 0b0101

# indeks di regs -> (nama, nilai yang diharapkan saat idle), BLE_CONTRACT.md bagian 12
_EXPECTED_REGS = {
    0: ("CTRL1_XL", 0x54),
    1: ("CTRL2_G", 0x5C),
    2: ("CTRL3_C", 0x44),
    3: ("CTRL4_C", 0x00),
    4: ("CTRL5_C", 0x00),
    5: ("CTRL6_C", 0x00),
    6: ("CTRL7_G", 0x00),
    7: ("CTRL8_XL", 0x00),
    10: ("FIFO_CTRL1", 0x30),
    11: ("FIFO_CTRL2", 0x00),
    12: ("FIFO_CTRL3", 0x09),
    13: ("FIFO_CTRL4", 0x00),
    15: ("INT1_CTRL", 0x08),
}


def config_blockers(config: Config) -> list[str]:
    """Masalah yang membuat data tidak dapat dikonversi. Perekaman harus dicegah."""
    problems = []
    if config.record_size != RECORD_SIZE:
        problems.append(f"Ukuran record {config.record_size} byte, seharusnya {RECORD_SIZE}.")
    if config.sensor_model not in SENSOR_MODELS:
        problems.append("Model sensor tidak dikenal atau sensor tidak terdeteksi.")
    elif _SENSOR_ID_FOR_MODEL[config.sensor_model] != config.sensor_id:
        problems.append(
            f"WHO_AM_I 0x{config.sensor_id:02X} tidak cocok dengan model {config.sensor_name}."
        )
    if config.accel_ug_per_lsb == 0 or config.gyro_udps_per_lsb == 0:
        problems.append("Skala sensor tidak tersedia, satuan g dan dps tidak dapat dihitung.")
    if config.timestamp_tick_hz != 1_000_000:
        problems.append(f"Basis timestamp {config.timestamp_tick_hz} Hz, seharusnya 1000000 Hz.")
    if config.odr_nominal_mhz == 0:
        problems.append("ODR nominal tidak tersedia.")
    return problems


def config_mismatches(config: Config) -> list[str]:
    """Perbedaan terhadap target dataset. Rekaman boleh, tetapi CSV masuk folder tinjauan."""
    issues = []
    if config.firmware_version != "1.0.0":
        issues.append(f"Firmware {config.firmware_version}, aplikasi dibuat untuk 1.0.0.")
    if config.odr_nominal_mhz != 208_000:
        issues.append(f"ODR nominal {config.odr_nominal_mhz / 1000:g} Hz, target 208 Hz.")
    if config.accel_fs_g != 16:
        issues.append(f"Rentang percepatan ±{config.accel_fs_g} g, target ±16 g.")
    if config.gyro_fs_dps != 2000:
        issues.append(f"Rentang gyroscope ±{config.gyro_fs_dps} dps, target ±2000 dps.")
    if config.accel_ug_per_lsb != 488:
        issues.append(f"Skala percepatan {config.accel_ug_per_lsb / 1e6:.6f} g/LSB, target 0.000488.")
    if config.gyro_udps_per_lsb != 70_000:
        issues.append(f"Skala gyroscope {config.gyro_udps_per_lsb / 1e6:.6f} dps/LSB, target 0.070.")

    regs = config.regs
    if not any(regs):
        issues.append("Isi register sensor tidak tersedia, skala tidak dapat dicocokkan dengan register.")
        return issues
    for index, (name, expected) in _EXPECTED_REGS.items():
        if regs[index] != expected:
            issues.append(f"Register {name} = 0x{regs[index]:02X}, seharusnya 0x{expected:02X}.")
    accel_range, accel_scale = _ACCEL_FS[(regs[0] >> 2) & 0x03]
    if regs[1] & 0x02:
        gyro_range, gyro_scale = 125, 4375
    else:
        gyro_range, gyro_scale = _GYRO_FS[(regs[1] >> 2) & 0x03]
    if (accel_range, accel_scale) != (config.accel_fs_g, config.accel_ug_per_lsb):
        issues.append(
            f"Register percepatan menunjukkan ±{accel_range} g, tidak sesuai skala yang dilaporkan."
        )
    if (gyro_range, gyro_scale) != (config.gyro_fs_dps, config.gyro_udps_per_lsb):
        issues.append(
            f"Register gyroscope menunjukkan ±{gyro_range} dps, tidak sesuai skala yang dilaporkan."
        )
    if (regs[0] >> 4) != _ODR_208_CODE or (regs[1] >> 4) != _ODR_208_CODE:
        issues.append("Kode ODR di register sensor bukan 208 Hz.")
    return issues

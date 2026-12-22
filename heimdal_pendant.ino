/*
  heimdal_pendant.ino
  HEIMDAL-PENDANT-01 - firmware akuisisi data IMU untuk dataset Machine Learning
  (Tugas Akhir Heimdal).

  Target   : Pro Micro nRF52840 (bootloader UF2 0.6.0, SoftDevice S140 6.1.1, FWID 0x00B6)
  Core     : Adafruit nRF52 1.7.0, board "Nordic nRF52840 DK" (variant pca10056)
  Sensor   : modul GY-LSM6DS3. Model dibaca dari WHO_AM_I saat boot:
             0x69 = LSM6DS3 / LSM6DS33, 0x6A = LSM6DS3TR-C. Nilai lain ditolak.
  Protokol : BLE_CONTRACT.md, versi protokol 1. Semua konstanta protokol di file ini
             (UUID, kode, layout struct) harus identik dengan dokumen tersebut.

 PIN Wiring (variant pca10056):
  P0.17 = SDA IMU, P0.20 = SCL IMU, P0.22 = INT1 IMU, P0.13 = EXT_VCC_ENABLE
  P0.24 dicadangkan untuk tombol SOS, P1.00 dicadangkan untuk motor getar,
  P0.31 dicadangkan untuk monitoring baterai.
*/

#include <Arduino.h>
#include <bluefruit.h>
#include <nrf_gpio.h>
#include <nrf_sdm.h>
#include <nrf_soc.h>
#include <string.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdarg.h>

// ============================================================================
// Pemeriksaan lingkungan build
// ============================================================================
#if !defined(ARDUINO_NRF52_ADAFRUIT)
#error "Butuh core Adafruit nRF52 (Board Manager: Adafruit nRF52 1.7.0)."
#endif
#if !defined(ARDUINO_NRF52840_PCA10056)
#error "Pilih Tools > Board > Adafruit nRF52 > Nordic nRF52840 DK (variant pca10056)."
#endif
#if (SD_MAJOR_VERSION != 6) || (SD_MINOR_VERSION != 1) || (SD_BUGFIX_VERSION != 1)
#error "Pilih Tools > SoftDevice: S140 6.1.1 (sesuai bootloader di board)."
#endif

// ============================================================================
// Konfigurasi build
// ============================================================================
#define DEBUG_MODE 1          // 1 = log diagnostik ke Serial USB 115200 baud (non-blocking, dengan replay)
#define USE_EXT_VCC_ENABLE 1  // 1 = P0.13 mengendalikan VCC eksternal (VIN sensor)
#define EXT_VCC_ACTIVE_HIGH 1 // 1 = P0.13 HIGH berarti VCC eksternal hidup

// Wiring. Variant pca10056 memakai pemetaan identitas: pin Arduino N = GPIO N, P1.x = 32 + x.
#define PIN_IMU_SDA 17        // P0.17
#define PIN_IMU_SCL 20        // P0.20
#define PIN_IMU_INT1 22       // P0.22 (FIFO watermark)
#define PIN_EXT_VCC_ENABLE 13 // P0.13

// Dicadangkan untuk pengembangan berikutnya; firmware ini tidak menyentuhnya.
#define PIN_RESERVED_SOS 24   // P0.24 tombol SOS
#define PIN_RESERVED_MOTOR 32 // P1.00 motor getar
#define PIN_RESERVED_VBAT 31  // P0.31 monitoring baterai

#define BLE_DEVICE_NAME "HEIMDAL-PENDANT-01"
#define BLE_TX_POWER_DBM 4
#define BLE_MTU_MAX 247          // sama dengan configPrphBandwidth(BANDWIDTH_MAX)
#define BLE_CONN_MIN_INTERVAL 6  // 7,5 ms (satuan 1,25 ms)
#define BLE_CONN_MAX_INTERVAL 12 // 15 ms
#define BLE_CONN_SUP_TIMEOUT 400 // 4 s (satuan 10 ms)
#define ADV_FAST_INTERVAL 32     // 20 ms (satuan 0,625 ms)
#define ADV_SLOW_INTERVAL 244    // 152,5 ms
#define ADV_FAST_TIMEOUT_S 30

#define RING_CAPACITY 2048u   // record; 2048 x 20 B = 40.960 B (~9,85 s pada 208 Hz)
#define FIFO_WM_SETS 8u       // watermark FIFO (1 set = 6 word = 12 byte)
#define MAX_BURST_SETS 32u    // set per transaksi I2C (384 byte)
#define STAGE_CAPACITY 128u   // sampel yang menunggu anchor berikutnya
#define STAGE_FAULT_LIMIT 64u // ~308 ms tanpa anchor valid -> TIMEBASE_FAULT
#define BATCH_TIMEOUT_MS 50u  // batch parsial dikirim setelah menunggu selama ini
#define INFLIGHT_CAPACITY 32u // notifikasi yang belum dikonfirmasi SoftDevice

#define IMU_ODR_HZ 208     // ODR nominal datasheet (kode 0101)
#define ODR_TOL_PCT 10     // batas kewajaran periode anchor terhadap nominal
#define ANCHOR_TIGHT_PCT 3 // batas periode anchor terhadap estimasi berjalan
#define ANCHOR_MAX_CONSEC_REJECT 8

#define ACQ_POLL_MS 20   // timeout tunggu task acq (housekeeping)
#define MISSED_INT_MS 60 // tanpa INT1 selama ini -> cek level FIFO (fallback polling)
#define START_ANCHOR_TIMEOUT_MS 250
#define STOP_ANCHOR_TIMEOUT_MS 150
#define STALL_TIMEOUT_MS 250
#define VERIFY_PERIOD_MS 1000
#define SENSOR_SETTLE_MS 200       // jeda setelah konfigurasi sebelum START diizinkan
#define SENSOR_BOOT_MS 50          // AN4650: boot internal ~20 ms setelah daya; sisanya untuk rampa VCC
#define SENSOR_FIND_TIMEOUT_MS 200 // WHO_AM_I di-poll sampai sensor menjawab (390 kHz)
#define SENSOR_FIND_RETRY_MS 50    // poll WHO_AM_I pada fallback 100 kHz
#define SENSOR_RESET_TIMEOUT_MS 50 // AN4650: bit SW_RESET kembali 0 dalam ~50 us
#define SENSOR_INIT_ATTEMPTS 3     // percobaan inisialisasi penuh (pemulihan bus + power-cycle di antaranya)
#define REG_WRITE_ATTEMPTS 3       // percobaan tulis + readback per register
#define EXT_VCC_OFF_MS 200
#define INT1_SELFTEST_MS 200

#define LOOP_WAIT_MS 5
#define STATUS_REFRESH_MS 500
#define SUMMARY_REFRESH_MS 1000
#define LINK_STEP_DELAY_MS 300
#define IND_CONFIRM_TIMEOUT_MS 35000 // SoftDevice memutus prosedur ATT setelah 30 s

#define CMD_MAX_LEN 20
#define ACQ_STACK_WORDS 1024 // 4 KB (log diagnostik memakai vsnprintf di task acq)

#define LOG_LINE_MAX 160            // satu baris log, termasuk CRLF
#define LOG_LIVE_SIZE 4096u         // ring log live (pangkat 2)
#define LOG_BOOT_SIZE 4096u         // salinan log sejak boot sampai READY / NOT READY
#define LOG_ERR_SIZE 1536u          // blok error terakhir
#define LOG_TX_CHUNK 96u            // byte per Serial.write (buffer CDC TinyUSB 256 byte)
#define PPI_CH_INT1 9               // kanal PPI aplikasi (SoftDevice S140 memakai 17..31)
#define TWIM_FREQ_390K 0x06200000UL // 390 kHz: workaround errata nRF52840 [219]

#define FW_VERSION_MAJOR 1
#define FW_VERSION_MINOR 0
#define FW_VERSION_PATCH 0
#define PROTO_VERSION 1

// ============================================================================
// Konstanta protokol (identik dengan BLE_CONTRACT.md)
// ============================================================================
enum : uint8_t
{
  HM_ST_INITIALIZING = 0,
  HM_ST_ADVERTISING = 1,
  HM_ST_CONNECTED = 2,
  HM_ST_READY = 3,
  HM_ST_RECORDING = 4,
  HM_ST_DRAINING = 5,
  HM_ST_SESSION_FINISHED = 6,
  HM_ST_ERROR = 7
};
enum : uint8_t
{
  HM_CMD_NONE = 0,
  HM_CMD_START = 1,
  HM_CMD_STOP = 2,
  HM_CMD_STATUS = 3,
  HM_CMD_RESET_SESSION = 4,
  HM_CMD_INVALID = 0xFF
};
enum : uint8_t
{
  HM_RES_OK = 0,
  HM_RES_UNKNOWN_COMMAND = 1,
  HM_RES_NOT_SUBSCRIBED = 2,
  HM_RES_ALREADY_RECORDING = 3,
  HM_RES_NOT_RECORDING = 4,
  HM_RES_SESSION_NOT_RESET = 5,
  HM_RES_DATA_PENDING = 6,
  HM_RES_SENSOR_ERROR = 7,
  HM_RES_SENSOR_SETTLING = 8,
  HM_RES_TIMEBASE_FAULT = 9,
  HM_RES_RECORDING_ACTIVE = 10,
  HM_RES_INTERNAL_ERROR = 11
};
enum : uint8_t
{
  HM_RSN_COMMAND_RESPONSE = 1,
  HM_RSN_STATE_CHANGE = 2,
  HM_RSN_REFRESH = 3
};
enum : uint8_t
{
  HM_STOP_NONE = 0,
  HM_STOP_COMMAND = 1,
  HM_STOP_RING_FULL = 2,
  HM_STOP_FIFO_OVERRUN = 3,
  HM_STOP_I2C_ERROR = 4,
  HM_STOP_SENSOR_RESET = 5,
  HM_STOP_SENSOR_STALL = 6,
  HM_STOP_FIFO_PATTERN = 7,
  HM_STOP_TIMEBASE_FAULT = 8,
  HM_STOP_INTERNAL = 9
};
enum : uint8_t
{
  HM_MODEL_NONE = 0,
  HM_MODEL_LSM6DS3 = 1,
  HM_MODEL_LSM6DS3TRC = 2
};

// Flag session (uint32)
#define HM_SF_INCOMPLETE (1UL << 0)
#define HM_SF_RING_OVERFLOW (1UL << 1)
#define HM_SF_FIFO_OVERRUN (1UL << 2)
#define HM_SF_I2C_ERROR (1UL << 3)
#define HM_SF_I2C_DATA_LOSS (1UL << 4)
#define HM_SF_LOSS_UNMEASURED (1UL << 5)
#define HM_SF_BLE_DISCONNECTED (1UL << 6)
#define HM_SF_RESUBMITTED (1UL << 7)
#define HM_SF_TS_EXTRAPOLATED (1UL << 8)
#define HM_SF_ANCHOR_REJECTED (1UL << 9)
#define HM_SF_TS_MONOTONIC_FIX (1UL << 10)
#define HM_SF_HFCLK_NOT_XTAL (1UL << 11)
#define HM_SF_SENSOR_RESET (1UL << 12)
#define HM_SF_SENSOR_STALL (1UL << 13)
#define HM_SF_FIFO_PATTERN (1UL << 14)
#define HM_SF_TIMEBASE_FAULT (1UL << 15)
#define HM_SF_BLE_SUBMIT_FAIL (1UL << 16)
#define HM_SF_DURATION_WRAP (1UL << 17)
#define HM_SF_INT1_MISSED (1UL << 18)
#define HM_SF_LOSS_MASK (HM_SF_INCOMPLETE | HM_SF_RING_OVERFLOW | HM_SF_FIFO_OVERRUN |      \
                         HM_SF_I2C_DATA_LOSS | HM_SF_LOSS_UNMEASURED | HM_SF_SENSOR_RESET | \
                         HM_SF_SENSOR_STALL | HM_SF_FIFO_PATTERN | HM_SF_TIMEBASE_FAULT)

// Flag perangkat (uint32, lengket sejak boot)
#define HM_DF_LFXO_FAIL (1UL << 0)
#define HM_DF_BLE_INIT_FAIL (1UL << 1)
#define HM_DF_SENSOR_NOT_FOUND (1UL << 2)
#define HM_DF_SENSOR_UNKNOWN_ID (1UL << 3)
#define HM_DF_SENSOR_CONFIG_FAIL (1UL << 4)
#define HM_DF_I2C_100K_FALLBACK (1UL << 5)
#define HM_DF_FIFO_WORD_READ (1UL << 6)
#define HM_DF_INT1_NO_EDGE (1UL << 7)
#define HM_DF_PPI_CAPTURE_FAIL (1UL << 8)
#define HM_DF_SENSOR_CONFIG_LOST (1UL << 9)
#define HM_DF_SENSOR_REINIT (1UL << 10)
#define HM_DF_HFXO_FAIL (1UL << 11)
#define HM_DF_CMD_DROPPED (1UL << 12)
#define HM_DF_GATT_TIMEOUT (1UL << 13)
#define HM_DF_PIN_MAP_MISMATCH (1UL << 14)
#define HM_DF_SENSOR_RUNTIME_FAULT (1UL << 15)
#define HM_DF_POST_BLE_RECONFIG (1UL << 16)

// Flag summary (uint8)
#define HM_SUMF_FINAL 0x01
#define HM_SUMF_ACTIVE 0x02
#define HM_SUMF_FW_COMPLETE 0x04
#define HM_SUMF_HAS_DATA 0x08

// Flag link (uint8)
#define HM_LF_CONNECTED 0x01
#define HM_LF_DATA_NOTIFY 0x02
#define HM_LF_STATUS_INDICATE 0x04
#define HM_LF_SUMMARY_INDICATE 0x08
#define HM_LF_HFXO_RUNNING 0x10
#define HM_LF_PHY_2M 0x20
#define HM_LF_DLE 0x40

#define HM_RECORD_SIZE 20u
#define HM_DATA_MAX_PAYLOAD (BLE_MTU_MAX - 3)             // 244
#define HM_MAX_RPN (HM_DATA_MAX_PAYLOAD / HM_RECORD_SIZE) // 12
#define RING_MASK (RING_CAPACITY - 1u)
#define STAGE_MASK (STAGE_CAPACITY - 1u)

// UUID 128-bit dalam urutan byte little-endian (urutan yang dipakai SoftDevice/Bluefruit).
// Bentuk string: 7a1e100X-5441-4e44-8b3f-1c2d3e4f5a6b
static const uint8_t HM_UUID_SVC[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x00, 0x10, 0x1e, 0x7a};
static const uint8_t HM_UUID_DATA[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x01, 0x10, 0x1e, 0x7a};
static const uint8_t HM_UUID_CONTROL[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x02, 0x10, 0x1e, 0x7a};
static const uint8_t HM_UUID_STATUS[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x03, 0x10, 0x1e, 0x7a};
static const uint8_t HM_UUID_CONFIG[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x04, 0x10, 0x1e, 0x7a};
static const uint8_t HM_UUID_SUMMARY[16] = {0x6b, 0x5a, 0x4f, 0x3e, 0x2d, 0x1c, 0x3f, 0x8b, 0x44, 0x4e, 0x41, 0x54, 0x05, 0x10, 0x1e, 0x7a};

// ============================================================================
// Register LSM6DS3 / LSM6DS3TR-C (alamat dan nilai sama untuk kedua model)
// ============================================================================
#define LSM_FIFO_CTRL1 0x06
#define LSM_FIFO_CTRL2 0x07
#define LSM_FIFO_CTRL3 0x08
#define LSM_FIFO_CTRL4 0x09
#define LSM_FIFO_CTRL5 0x0A
#define LSM_INT1_CTRL 0x0D
#define LSM_INT2_CTRL 0x0E
#define LSM_WHO_AM_I 0x0F
#define LSM_CTRL1_XL 0x10
#define LSM_CTRL2_G 0x11
#define LSM_CTRL3_C 0x12
#define LSM_CTRL4_C 0x13
#define LSM_CTRL5_C 0x14
#define LSM_CTRL6_C 0x15
#define LSM_CTRL7_G 0x16
#define LSM_CTRL8_XL 0x17
#define LSM_CTRL9_XL 0x18
#define LSM_CTRL10_C 0x19
#define LSM_FIFO_STATUS1 0x3A
#define LSM_FIFO_DATA_OUT_L 0x3E

#define LSM_VAL_CTRL1_XL 0x54       // ODR_XL=0101 (208 Hz), FS_XL=01 (+-16 g), bit1..0 = 0
#define LSM_VAL_CTRL2_G 0x5C        // ODR_G=0101 (208 Hz), FS_G=11 (2000 dps), FS_125=0
#define LSM_VAL_CTRL3_C 0x44        // BDU=1, IF_INC=1, INT push-pull aktif HIGH, little-endian
#define LSM_VAL_FIFO_CTRL3 0x09     // gyro dan accel masuk FIFO tanpa decimation
#define LSM_VAL_FIFO_CTRL5_RUN 0x2E // ODR_FIFO=0101 (208 Hz), FIFO_MODE=110 (continuous)
#define LSM_VAL_FIFO_CTRL5_OFF 0x00 // bypass: FIFO dikosongkan dan berhenti mengisi
#define LSM_VAL_INT1_CTRL 0x08      // INT1_FTH (FIFO threshold)
#define LSM_DS3_AXES_MASK 0x38      // LSM6DS3: Xen/Yen/Zen di CTRL9_XL dan CTRL10_C
#define LSM_FTH_WORDS (FIFO_WM_SETS * 6u)

// ============================================================================
// Pemeriksaan konfigurasi saat compile
// ============================================================================
#define HM_PIN_FREE(p) ((p) != PIN_RESERVED_SOS && (p) != PIN_RESERVED_MOTOR && (p) != PIN_RESERVED_VBAT)
static_assert(HM_PIN_FREE(PIN_IMU_SDA) && HM_PIN_FREE(PIN_IMU_SCL) && HM_PIN_FREE(PIN_IMU_INT1) &&
                  HM_PIN_FREE(PIN_EXT_VCC_ENABLE),
              "Pin P0.24, P1.00 dan P0.31 dicadangkan");
static_assert((RING_CAPACITY & (RING_CAPACITY - 1u)) == 0 && RING_CAPACITY <= 32768u, "RING_CAPACITY harus pangkat 2 dan <= 32768");
static_assert((STAGE_CAPACITY & (STAGE_CAPACITY - 1u)) == 0, "STAGE_CAPACITY harus pangkat 2");
static_assert(STAGE_FAULT_LIMIT < STAGE_CAPACITY, "STAGE_FAULT_LIMIT terlalu besar");
static_assert(LSM_FTH_WORDS <= 0xFFu, "FTH harus muat di FIFO_CTRL1 (FIFO_CTRL2 ditulis 0)");
static_assert(HM_MAX_RPN == 12, "MTU 247 harus memberi 12 record per notifikasi");
static_assert((LOG_LIVE_SIZE & (LOG_LIVE_SIZE - 1u)) == 0, "LOG_LIVE_SIZE harus pangkat 2");
static_assert(LOG_LINE_MAX >= 64u && LOG_LINE_MAX <= LOG_ERR_SIZE && LOG_TX_CHUNK >= 64u, "ukuran log");

// ============================================================================
// Format biner protokol (little-endian, packed)
// ============================================================================
#pragma pack(push, 1)
struct ImuRecord
{ // 20 byte, Python struct '<II6h'
  uint32_t seq;
  uint32_t t_us;
  int16_t ax, ay, az, gx, gy, gz;
};

struct StatusMsg
{                             // 56 byte, karakteristik Status
  uint8_t version;            // 0
  uint8_t reason;             // 1
  uint8_t state;              // 2
  uint8_t lastCmd;            // 3
  uint8_t lastResult;         // 4
  uint8_t cmdCounter;         // 5
  uint16_t updateCounter;     // 6
  uint32_t sessionId;         // 8
  uint32_t sessionFlags;      // 12
  uint32_t deviceFlags;       // 16
  uint32_t recordsAcquired;   // 20
  uint32_t recordsSubmitted;  // 24
  uint32_t recordsAcked;      // 28
  uint16_t ringUsed;          // 32
  uint16_t ringMaxUsed;       // 34
  uint16_t attMtu;            // 36
  uint8_t recordsPerNotif;    // 38
  uint8_t linkFlags;          // 39
  uint16_t connInterval;      // 40 (satuan 1,25 ms)
  uint8_t stopReason;         // 42
  uint8_t sensorId;           // 43
  uint32_t uptimeMs;          // 44
  uint32_t lastTimestampUs;   // 48
  uint16_t disconnects;       // 52
  uint16_t updateCounterTail; // 54
};

struct SummaryMsg
{                                // 88 byte, karakteristik Session Summary
  uint8_t version;               // 0
  uint8_t flags;                 // 1
  uint8_t stopReason;            // 2
  uint8_t sensorId;              // 3
  uint16_t updateCounter;        // 4
  uint16_t reserved0;            // 6
  uint32_t sessionId;            // 8
  uint32_t sessionFlags;         // 12
  uint32_t recordsAcquired;      // 16
  uint32_t firstSeq;             // 20
  uint32_t lastSeq;              // 24
  uint32_t recordsSubmitted;     // 28
  uint32_t recordsAcked;         // 32
  uint32_t recordsResubmitted;   // 36
  uint32_t lastTimestampUs;      // 40
  uint32_t measuredRateMilliHz;  // 44
  uint32_t measuredPeriodNs;     // 48
  uint32_t anchorsValid;         // 52
  uint16_t anchorsRejected;      // 56
  uint16_t tsMonotonicFixes;     // 58
  uint32_t samplesExtrapolated;  // 60
  uint16_t fifoOverruns;         // 64
  uint16_t ringOverflows;        // 66
  uint16_t i2cErrors;            // 68
  uint16_t bleSubmitFailures;    // 70
  uint16_t disconnects;          // 72
  uint16_t ringMaxUsed;          // 74
  uint32_t samplesDroppedAtStop; // 76
  uint16_t fallbackDrains;       // 80
  uint16_t hfclkLost;            // 82
  uint16_t reserved1;            // 84
  uint16_t updateCounterTail;    // 86
};

struct ConfigMsg
{                              // 60 byte, karakteristik Configuration
  uint8_t version;             // 0
  uint8_t sensorId;            // 1  nilai WHO_AM_I
  uint8_t sensorModel;         // 2
  uint8_t i2cAddr;             // 3
  uint32_t odrNominalMilliHz;  // 4
  uint16_t recordSize;         // 8
  uint16_t ringCapacity;       // 10
  uint32_t accelMicroGPerLsb;  // 12
  uint32_t gyroMicroDpsPerLsb; // 16
  uint16_t accelFullScaleG;    // 20
  uint16_t gyroFullScaleDps;   // 22
  uint16_t fifoWatermarkSets;  // 24
  uint16_t i2cKhz;             // 26
  uint8_t fifoReadMode;        // 28  1 = burst, 2 = per word
  uint8_t extVcc;              // 29  bit0 USE_EXT_VCC_ENABLE, bit1 EXT_VCC_ACTIVE_HIGH
  uint8_t fwMajor;             // 30
  uint8_t fwMinor;             // 31
  uint8_t fwPatch;             // 32
  uint8_t maxRecordsPerNotif;  // 33
  uint16_t bootNonce;          // 34
  uint32_t timestampTickHz;    // 36
  uint8_t regs[16];            // 40  0x10..0x19, 0x06..0x0A, 0x0D
  uint32_t deviceFlags;        // 56
};
#pragma pack(pop)

static_assert(sizeof(ImuRecord) == HM_RECORD_SIZE, "ImuRecord harus 20 byte");
static_assert(offsetof(ImuRecord, t_us) == 4 && offsetof(ImuRecord, ax) == 8 && offsetof(ImuRecord, gz) == 18, "offset ImuRecord");
static_assert(sizeof(StatusMsg) == 56, "StatusMsg harus 56 byte");
static_assert(offsetof(StatusMsg, sessionId) == 8 && offsetof(StatusMsg, recordsAcquired) == 20 &&
                  offsetof(StatusMsg, ringUsed) == 32 && offsetof(StatusMsg, connInterval) == 40 &&
                  offsetof(StatusMsg, uptimeMs) == 44 && offsetof(StatusMsg, updateCounterTail) == 54,
              "offset StatusMsg");
static_assert(sizeof(SummaryMsg) == 88, "SummaryMsg harus 88 byte");
static_assert(offsetof(SummaryMsg, sessionId) == 8 && offsetof(SummaryMsg, recordsAcquired) == 16 &&
                  offsetof(SummaryMsg, lastTimestampUs) == 40 && offsetof(SummaryMsg, anchorsRejected) == 56 &&
                  offsetof(SummaryMsg, fifoOverruns) == 64 && offsetof(SummaryMsg, samplesDroppedAtStop) == 76 &&
                  offsetof(SummaryMsg, updateCounterTail) == 86,
              "offset SummaryMsg");
static_assert(sizeof(ConfigMsg) == 60, "ConfigMsg harus 60 byte");
static_assert(offsetof(ConfigMsg, odrNominalMilliHz) == 4 && offsetof(ConfigMsg, accelMicroGPerLsb) == 12 &&
                  offsetof(ConfigMsg, fifoReadMode) == 28 && offsetof(ConfigMsg, bootNonce) == 34 &&
                  offsetof(ConfigMsg, regs) == 40 && offsetof(ConfigMsg, deviceFlags) == 56,
              "offset ConfigMsg");
static_assert(sizeof(ImuRecord) * HM_MAX_RPN <= HM_DATA_MAX_PAYLOAD, "batch melebihi payload MTU");

// ============================================================================
// Tipe internal
// ============================================================================
enum I2cSt : uint8_t
{
  HM_I2C_OK = 0,
  HM_I2C_ANACK,
  HM_I2C_DNACK,
  HM_I2C_OVERRUN,
  HM_I2C_SHORT,
  HM_I2C_TIMEOUT,
  HM_I2C_BUSERR
};
enum I2cOp : uint8_t
{
  I2C_OP_NONE = 0,
  I2C_OP_READ,
  I2C_OP_WRITE
};
enum InitStage : uint8_t
{
  IS_NONE = 0,
  IS_PINMAP,
  IS_POWER,
  IS_I2C,
  IS_FIND,
  IS_STRESS,
  IS_MODEL,
  IS_RESET,
  IS_CONFIG,
  IS_INT1,
  IS_FIFO,
  IS_VERIFY,
  IS_POSTBLE,
  IS_RUNTIME
};
enum VerifyRes : uint8_t
{
  VR_OK = 0,
  VR_I2C,
  VR_MISMATCH
};
enum PushRes : uint8_t
{
  PR_OK = 0,
  PR_RING_FULL
};
enum AcqPhase : uint8_t
{
  ACQ_PH_IDLE = 0,
  ACQ_PH_WAIT_FIRST,
  ACQ_PH_RUNNING,
  ACQ_PH_STOP_WAIT
};
enum SessState : uint8_t
{
  SESS_IDLE = 0,
  SESS_STARTING,
  SESS_RECORDING,
  SESS_STOPPING,
  SESS_DRAINING,
  SESS_FINISHED
};
enum IndKind : uint8_t
{
  IND_NONE = 0,
  IND_STATUS,
  IND_SUMMARY
};
enum : uint8_t
{
  AE_INIT_DONE = 1,
  AE_VERIFY_DONE,
  AE_START_RESULT,
  AE_SESSION_ENDED,
  AE_SENSOR_STATE,
  AE_REINIT_DONE
};

// Bit notifikasi ke task acq
#define NB_INT1 (1UL << 0)
#define NB_REQ_INIT (1UL << 1)
#define NB_REQ_VERIFY (1UL << 2)
#define NB_REQ_START (1UL << 3)
#define NB_REQ_STOP (1UL << 4)
#define NB_REQ_REINIT (1UL << 5)

struct FifoStatus
{
  uint16_t words;
  uint16_t pattern;
  bool overrun;
};
struct Anchor
{
  uint32_t idx;
  uint64_t t;
}; // idx = indeks set FIFO sejak FIFO aktif, t = us 64-bit
struct RawSet
{
  int16_t v[6];
}; // urutan FIFO: gx gy gz ax ay az
struct AcqEvt
{
  uint8_t type;
  uint8_t code;
  uint16_t aux;
  uint32_t arg;
};
struct CmdMsg
{
  uint16_t len;
  uint8_t data[CMD_MAX_LEN];
};

struct I2cDiag
{                              // satu transaksi TWIM, untuk log diagnostik
  uint8_t op;                  // I2C_OP_READ / I2C_OP_WRITE
  uint8_t addr;                // alamat 7-bit
  uint8_t reg;                 // byte pertama TX (alamat register)
  uint8_t status;              // I2cSt
  uint8_t errEvt;              // EVENTS_ERROR terlihat
  uint8_t timeout;             // 1 = transaksi melewati batas waktu
  uint16_t txLen, rxLen;       // panjang yang diminta
  uint16_t txAmount, rxAmount; // TXD.AMOUNT / RXD.AMOUNT setelah transaksi
  uint32_t errorsrc;           // ERRORSRC sebelum dibersihkan
  uint32_t freq;               // register FREQUENCY
  uint32_t elapsedUs;
};

// Model sensor untuk tabel register
#define HM_MDL_DS3 0x01
#define HM_MDL_TRC 0x02
#define HM_MDL_ALL (HM_MDL_DS3 | HM_MDL_TRC)

// Satu register konfigurasi. Mask = bit yang dibandingkan saat readback, diturunkan dari peta bit
// register ST (lsm6ds3_reg.h, lsm6ds3tr-c_reg.h): bit reserved ("must be set to 0"), bit
// self-clearing (BOOT, SW_RESET) dan bit perintah (PEDO_RST_STEP) tidak dibandingkan.
struct RegCfg
{
  uint8_t reg;
  uint8_t val;
  uint8_t maskDs3;
  uint8_t maskTrc;
  uint8_t models;
  const char *name;
};
struct VerifyInfo
{
  uint8_t reg;
  uint8_t expected;
  uint8_t actual;
  uint8_t mask;
  const char *name;
};

struct SensorInfo
{
  uint8_t addr;
  uint8_t whoami;
  uint8_t model;
  uint8_t diffHiMask; // DIFF_FIFO bit tinggi: 0x0F (LSM6DS3), 0x07 (LSM6DS3TR-C)
  bool burst;         // FIFO_DATA_OUT dapat dibaca burst (alamat kembali ke 0x3E)
  uint16_t i2cKhz;
  uint8_t regs[16];
};

struct AcqSession
{ // ditulis task acq, dibaca loop untuk Status/Summary
  uint32_t sessionId;
  uint32_t flags;
  uint32_t recordsStored;
  uint32_t lastTimestampUs;
  uint32_t anchorsValid;
  uint32_t samplesExtrapolated;
  uint32_t droppedAtStop;
  uint32_t rateMilliHz;
  uint32_t periodNs;
  uint16_t anchorsRejected;
  uint16_t tsMonotonicFixes;
  uint16_t fifoOverruns;
  uint16_t ringOverflows;
  uint16_t i2cErrors;
  uint16_t ringMaxUsed;
  uint16_t fallbackDrains;
  uint16_t hfclkLost;
  uint8_t stopReason;
  bool active;
};

struct TxStats
{ // ditulis dan dibaca hanya oleh loop
  uint32_t submittedUnique;
  uint32_t acked;
  uint32_t resubmitted;
  uint32_t flags;
  uint16_t submitFailures;
  uint16_t disconnects;
};

// Versi core diperiksa saat compile (definisikan HEIMDAL_ALLOW_OTHER_BSP untuk melewati).
#if !defined(HEIMDAL_ALLOW_OTHER_BSP) && defined(ARDUINO_BSP_VERSION)
constexpr bool hmStrEq(const char *a, const char *b) { return (*a == *b) && ((*a == '\0') || hmStrEq(a + 1, b + 1)); }
static_assert(hmStrEq(ARDUINO_BSP_VERSION, "1.7.0"), "Firmware ini ditulis untuk Adafruit nRF52 core 1.7.0");
#endif

// LOG(fmt, ...): satu baris log tanpa CRLF (ditambahkan otomatis). Lihat bagian "Log diagnostik".
#if DEBUG_MODE
#define LOG(...) hmLog(__VA_ARGS__)
#else
#define LOG(...) \
  do             \
  {              \
  } while (0)
#endif

#define HM_TMR NRF_TIMER3
#define HM_TMR_CC_ACQ 0  // dipakai hanya oleh task acq
#define HM_TMR_CC_INT1 1 // ditulis hardware lewat PPI saat tepi naik INT1
#define HM_TWIM NRF_TWIM1

// ============================================================================
// Objek BLE
// ============================================================================
BLEService g_svc(HM_UUID_SVC);
BLECharacteristic g_chrData(HM_UUID_DATA);
BLECharacteristic g_chrControl(HM_UUID_CONTROL);
BLECharacteristic g_chrStatus(HM_UUID_STATUS);
BLECharacteristic g_chrConfig(HM_UUID_CONFIG);
BLECharacteristic g_chrSummary(HM_UUID_SUMMARY);

// ============================================================================
// State bersama antar task
// ============================================================================
static TaskHandle_t g_acqTask = nullptr;
static SemaphoreHandle_t g_semLoop = nullptr;
static QueueHandle_t g_qCmd = nullptr;
static QueueHandle_t g_qAcqEvt = nullptr;

static volatile uint32_t g_devFlags = 0;
static volatile bool g_sensorOk = false;
static volatile bool g_sdEnabled = false;
static volatile bool g_bleOk = false;
static volatile bool g_initDone = false;
static volatile bool g_hfxoRunning = false;
static volatile uint32_t g_sensorReadyAtMs = 0;
static volatile uint32_t g_reqSessionId = 0;
static volatile uint32_t g_int1Count = 0;

// Ring buffer SPSC: head ditulis task acq, acked ditulis loop. Indeks berjalan bebas.
static ImuRecord g_ring[RING_CAPACITY] __attribute__((aligned(4)));
static volatile uint32_t g_ringHead = 0;
static volatile uint32_t g_ringAcked = 0;

static AcqSession g_acq;
static SensorInfo s_sens;

// Ditulis di callback BLE (task BLE), dibaca loop
static volatile uint16_t g_connHandle = BLE_CONN_HANDLE_INVALID;
static volatile uint16_t g_mtu = BLE_GATT_ATT_MTU_DEFAULT;
static volatile uint16_t g_connInterval = 0;
static volatile uint16_t g_dleOctets = 27;
static volatile uint8_t g_phy2M = 0;
static volatile uint8_t g_lastDiscReason = 0;
static volatile uint16_t g_cccdData = 0;
static volatile uint16_t g_cccdStatus = 0;
static volatile uint16_t g_cccdSummary = 0;
static volatile uint32_t g_connectCount = 0;
static volatile uint32_t g_discCount = 0;
static volatile uint32_t g_hvnDone = 0;
static volatile uint32_t g_hvcCount = 0;
static volatile uint8_t g_gattsTimeout = 0;
static uint16_t g_hData = 0, g_hStatus = 0, g_hSummary = 0;

// ============================================================================
// State task acq
// ============================================================================
static uint8_t s_i2cAddr = 0x6A;
static uint32_t s_twimFreq = TWIM_FREQ_390K;
static uint8_t s_i2cTx[4]; // buffer EasyDMA harus di RAM
static uint8_t s_i2cRx[16];
static uint8_t s_fifoBuf[MAX_BURST_SETS * 12u] __attribute__((aligned(4)));

static uint32_t s_tLast32 = 0;
static uint64_t s_tHigh = 0;

static AcqPhase s_phase = ACQ_PH_IDLE;
static RawSet s_stage[STAGE_CAPACITY];
static uint32_t s_stgFirstIdx = 0, s_stgCount = 0;
static uint32_t s_fifoIdxNext = 0, s_idxAfterPrevDrain = 0, s_lastCap = 0;
static uint64_t s_tPrevDrainEnd = 0, s_tFifoEnable = 0, s_tStopReq = 0, s_tLastNewData = 0;
static Anchor s_aFirst, s_aPrev, s_aLast;
static uint32_t s_anchorCount = 0, s_consecReject = 0, s_sessOffset = 0;
static uint64_t s_t0 = 0, s_lastTsAbs = 0;
static bool s_haveLastTs = false;
static uint32_t s_stopBoundaryIdx = 0;
static bool s_stopBoundarySet = false, s_stopForceNow = false;
static bool s_recoverPending = false, s_hfReqPending = false;
static int8_t s_gpioteCh = -1;
static bool s_ppiDone = false;
static uint32_t s_lastVerifyMs = 0, s_verifyI2cFails = 0;

// Diagnostik I2C / inisialisasi (hanya task acq)
static I2cDiag s_i2cLast;     // transaksi terakhir
static I2cDiag s_findDiag[2]; // hasil terakhir di 0x6A dan 0x6B
static I2cDiag s_stressDiag;
static I2cDiag s_vfyDiag;
static VerifyInfo s_vfy;
static uint8_t s_vfyBuf[17]; // 0x06..0x0A, 0x0D..0x0E, 0x10..0x19
static uint8_t s_initStage = IS_NONE;
static uint32_t s_i2cRecoveries = 0;
static bool s_rxAmountNoted = false;

// ============================================================================
// State loop (BLE)
// ============================================================================
static SessState s_sess = SESS_IDLE;
static uint8_t s_cmdBusy = HM_CMD_NONE;
static uint8_t s_lastCmd = HM_CMD_NONE, s_lastResult = HM_RES_OK, s_cmdCounter = 0;
static bool s_pendCmdResp = false, s_pendStateChange = false, s_pendSummaryFinal = false;
static IndKind s_indInFlight = IND_NONE;
static uint32_t s_indSentMs = 0;
static bool s_linkUp = false;
static uint16_t s_conn = BLE_CONN_HANDLE_INVALID;
static uint32_t s_seenConnect = 0, s_seenDisc = 0, s_seenHvc = 0;
static uint8_t s_linkStep = 0, s_linkRetries = 0;
static uint32_t s_linkNextMs = 0;
static uint32_t s_ringSent = 0, s_ringSubmitHigh = 0;
static uint8_t s_infl[INFLIGHT_CAPACITY];
static uint32_t s_inflHead = 0, s_inflTail = 0, s_inflCount = 0;
static uint32_t s_pendingSinceMs = 0;
static TxStats s_tx;
static uint8_t s_txBuf[HM_DATA_MAX_PAYLOAD] __attribute__((aligned(4)));
static StatusMsg s_statusBuf;
static SummaryMsg s_summaryBuf;
static ConfigMsg s_configBuf;
static uint16_t s_statusUpd = 0, s_summaryUpd = 0;
static uint32_t s_lastStatusRefreshMs = 0, s_lastSummaryRefreshMs = 0;
static uint8_t s_lastReportedState = 0xFF;
static uint16_t s_bootNonce = 0, s_sessionCounter = 0;
static uint16_t s_lastMtuLogged = 0;
static uint32_t s_lastDebugMs = 0;
static const char *s_bleStep = "-"; // langkah bleInit() terakhir, untuk log

// Deklarasi awal
static void acqFault(uint8_t reason, uint32_t flags, bool sensorLevel);
static void acqFinish(uint8_t reason, uint32_t flags, uint32_t knownFifoLeft);
static void acqDrain();
static uint8_t deriveState();
static void hmLog(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

// ============================================================================
// Utilitas umum
// ============================================================================
static inline uint32_t hmMinU32(uint32_t a, uint32_t b) { return (a < b) ? a : b; }
static inline void devFlagSet(uint32_t f) { (void)__atomic_fetch_or(&g_devFlags, f, __ATOMIC_RELAXED); }
static inline void wakeLoop()
{
  if (g_semLoop != nullptr)
    (void)xSemaphoreGive(g_semLoop);
}

static void postEvt(uint8_t type, uint8_t code, uint32_t arg)
{
  AcqEvt e;
  e.type = type;
  e.code = code;
  e.aux = 0;
  e.arg = arg;
  (void)xQueueSend(g_qAcqEvt, &e, 0);
  wakeLoop();
}

// ============================================================================
// Log diagnostik (DEBUG_MODE = 1). Tidak pernah memblok dan tidak menunggu port dibuka.
// - Setiap baris disalin ke RAM (ring live). loop() mengirimnya ke Serial USB hanya sebanyak
//   ruang kosong buffer CDC (availableForWrite), jadi tanpa PC firmware tetap berjalan normal.
// - Log sejak boot (sampai READY / NOT READY) dan blok error terakhir disimpan terpisah, lalu
//   diputar ulang setiap kali Serial Monitor dibuka (DTR naik).
// - Kolom pertama setiap baris = millis() sejak boot. Dipanggil dari task acq dan loop, tidak
//   dari ISR dan tidak dari callback BLE.
// ============================================================================
#if DEBUG_MODE
enum : uint8_t
{
  LTX_OFF = 0,
  LTX_BOOT,
  LTX_ERR_HDR,
  LTX_ERR,
  LTX_LIVE_HDR,
  LTX_LIVE
};
static char s_logLive[LOG_LIVE_SIZE];
static char s_logBoot[LOG_BOOT_SIZE];
static char s_logErr[LOG_ERR_SIZE];
static volatile uint32_t s_logLiveW = 0; // posisi tulis absolut ring live (berjalan bebas)
static volatile uint32_t s_logBootLen = 0;
static volatile uint32_t s_logLiveAfterBoot = 0; // posisi live tepat sesudah baris terakhir log boot
static volatile uint32_t s_logErrLen = 0;
static volatile uint32_t s_logErrSeq = 0; // nomor blok error, bertambah tiap blok baru
static volatile bool s_logBootOpen = true;
static volatile bool s_logErrCapture = false;
static uint32_t s_logLiveR = 0; // hanya loop
static uint32_t s_logTxPos = 0, s_logTxSeq = 0, s_logDropped = 0;
static bool s_logDropNote = false;
static uint8_t s_logTxState = LTX_OFF;
#endif

static void logPut(const char *s, uint32_t n)
{
#if DEBUG_MODE
  taskENTER_CRITICAL();
  const uint32_t w = s_logLiveW;
  for (uint32_t i = 0; i < n; i++)
    s_logLive[(w + i) & (LOG_LIVE_SIZE - 1u)] = s[i];
  s_logLiveW = w + n;
  if (s_logBootOpen)
  {
    if (s_logBootLen + n <= LOG_BOOT_SIZE)
    {
      memcpy(&s_logBoot[s_logBootLen], s, n);
      s_logBootLen = s_logBootLen + n;
      s_logLiveAfterBoot = w + n;
    }
    else
    {
      s_logBootOpen = false; // log boot tetap berupa awalan yang utuh
    }
  }
  if (s_logErrCapture && s_logErrLen + n <= LOG_ERR_SIZE)
  {
    memcpy(&s_logErr[s_logErrLen], s, n);
    s_logErrLen = s_logErrLen + n;
  }
  taskEXIT_CRITICAL();
#else
  (void)s;
  (void)n;
#endif
}

static void hmLog(const char *fmt, ...)
{
#if DEBUG_MODE
  char line[LOG_LINE_MAX];
  int p = snprintf(line, sizeof(line), "%7lu ", (unsigned long)millis());
  if (p < 0)
    p = 0;
  va_list ap;
  va_start(ap, fmt);
  const int n = vsnprintf(line + p, sizeof(line) - (size_t)p, fmt, ap);
  va_end(ap);
  uint32_t len = (uint32_t)p + ((n > 0) ? (uint32_t)n : 0u);
  if (len > sizeof(line) - 3u)
    len = sizeof(line) - 3u; // terpotong: tetap diakhiri CRLF
  line[len++] = '\r';
  line[len++] = '\n';
  logPut(line, len);
#else
  (void)fmt;
#endif
}

// Blok error: baris yang ditulis sejak logErrBegin() sampai logErrEnd() disimpan sebagai
// "error terakhir" dan ikut diputar ulang saat Serial Monitor dibuka.
static void logErrBegin()
{
#if DEBUG_MODE
  taskENTER_CRITICAL();
  s_logErrLen = 0;
  s_logErrSeq = s_logErrSeq + 1u;
  s_logErrCapture = true;
  taskEXIT_CRITICAL();
#endif
}

static void logErrEnd()
{
#if DEBUG_MODE
  s_logErrCapture = false;
#endif
}

static bool logErrActive()
{
#if DEBUG_MODE
  return s_logErrCapture;
#else
  return false;
#endif
}

static void logBootClose()
{
#if DEBUG_MODE
  s_logBootOpen = false;
#endif
}

#if DEBUG_MODE
static uint32_t logFmt(char *buf, uint32_t cap, const char *fmt, ...) __attribute__((format(printf, 3, 4)));
static uint32_t logFmt(char *buf, uint32_t cap, const char *fmt, ...)
{
  va_list ap;
  va_start(ap, fmt);
  const int n = vsnprintf(buf, cap, fmt, ap);
  va_end(ap);
  if (n <= 0)
    return 0;
  return ((uint32_t)n < cap) ? (uint32_t)n : (cap - 1u);
}

// Potongan berikutnya untuk Serial. 0 = hanya pindah state.
static uint32_t logNextChunk(char *buf, uint32_t cap)
{
  uint32_t n = 0;
  switch (s_logTxState)
  {
  case LTX_OFF:
    n = logFmt(buf, cap, "\r\n===== %s fw %u.%u.%u: replay log boot (%lu byte) =====\r\n",
               BLE_DEVICE_NAME, (unsigned)FW_VERSION_MAJOR, (unsigned)FW_VERSION_MINOR,
               (unsigned)FW_VERSION_PATCH, (unsigned long)s_logBootLen);
    s_logTxState = LTX_BOOT;
    s_logTxPos = 0;
    break;
  case LTX_BOOT:
  {
    taskENTER_CRITICAL();
    const uint32_t len = s_logBootLen;
    if (s_logTxPos < len)
    {
      n = hmMinU32(len - s_logTxPos, cap);
      memcpy(buf, &s_logBoot[s_logTxPos], n);
      s_logTxPos += n;
    }
    else
    {
      const uint32_t w = s_logLiveW;
      uint32_t start = s_logBootOpen ? w : s_logLiveAfterBoot; // masih boot: semua sudah di log boot
      const uint32_t oldest = (w > LOG_LIVE_SIZE) ? (w - LOG_LIVE_SIZE) : 0u;
      if ((int32_t)(start - oldest) < 0)
      {
        s_logDropped += oldest - start;
        s_logDropNote = true;
        start = oldest;
      }
      s_logLiveR = start;
      s_logTxState = LTX_ERR_HDR;
    }
    taskEXIT_CRITICAL();
    break;
  }
  case LTX_ERR_HDR:
  {
    taskENTER_CRITICAL();
    const uint32_t seq = s_logErrSeq, len = s_logErrLen;
    taskEXIT_CRITICAL();
    if (seq == 0u || len == 0u)
    {
      s_logTxState = LTX_LIVE_HDR;
      break;
    }
    n = logFmt(buf, cap, "===== replay error terakhir (blok #%lu, %lu byte) =====\r\n",
               (unsigned long)seq, (unsigned long)len);
    s_logTxSeq = seq;
    s_logTxPos = 0;
    s_logTxState = LTX_ERR;
    break;
  }
  case LTX_ERR:
  {
    taskENTER_CRITICAL();
    const bool same = (s_logErrSeq == s_logTxSeq);
    const uint32_t len = s_logErrLen;
    if (same && s_logTxPos < len)
    {
      n = hmMinU32(len - s_logTxPos, cap);
      memcpy(buf, &s_logErr[s_logTxPos], n);
      s_logTxPos += n;
    }
    taskEXIT_CRITICAL();
    if (n == 0u)
    {
      if (!same)
        n = logFmt(buf, cap, "[LOG] blok error diganti saat replay; lihat log live\r\n");
      s_logTxState = LTX_LIVE_HDR;
    }
    break;
  }
  case LTX_LIVE_HDR:
    n = logFmt(buf, cap, "===== log live (uptime %lu ms) =====\r\n", (unsigned long)millis());
    s_logTxState = LTX_LIVE;
    break;
  default:
  { // LTX_LIVE
    if (s_logDropNote)
    {
      n = logFmt(buf, cap, "[LOG] %lu byte log hilang (buffer penuh sebelum terkirim)\r\n",
                 (unsigned long)s_logDropped);
      s_logDropNote = false;
      break;
    }
    taskENTER_CRITICAL();
    const uint32_t w = s_logLiveW;
    if (w - s_logLiveR > LOG_LIVE_SIZE)
    { // pembaca tertinggal: data tertua sudah tertimpa
      s_logDropped += (w - LOG_LIVE_SIZE) - s_logLiveR;
      s_logLiveR = w - LOG_LIVE_SIZE;
      s_logDropNote = true;
    }
    if (!s_logDropNote)
    {
      const uint32_t r = s_logLiveR & (LOG_LIVE_SIZE - 1u);
      n = hmMinU32(hmMinU32(w - s_logLiveR, cap), LOG_LIVE_SIZE - r);
      memcpy(buf, &s_logLive[r], n);
      s_logLiveR += n;
    }
    taskEXIT_CRITICAL();
    break;
  }
  }
  return n;
}
#endif

// Dipanggil dari loop(): kirim log sebanyak ruang kosong buffer CDC, tanpa menunggu.
static void logService()
{
#if DEBUG_MODE
  if (Serial.dtr() == 0)
  { // port tertutup: log tetap tersimpan di RAM
    s_logTxState = LTX_OFF;
    return;
  }
  char buf[LOG_TX_CHUNK];
  bool wrote = false;
  for (uint32_t guard = 0; guard < 24u; guard++)
  {
    const int room = Serial.availableForWrite();
    if (room < (int)LOG_TX_CHUNK)
      break; // header selalu muat utuh dalam satu potongan
    const uint32_t n = logNextChunk(buf, LOG_TX_CHUNK);
    if (n == 0u)
    {
      if (s_logTxState == LTX_LIVE && !s_logDropNote)
        break; // tidak ada log baru
      continue;
    }
    (void)Serial.write((const uint8_t *)buf, n);
    wrote = true;
  }
  if (wrote)
    Serial.flush();
#endif
}

// ============================================================================
// TIMER3: 1 tick = 1 us. Sumber 16 MHz = HFXO selama di-request (lihat hfxoService()).
// ============================================================================
static void timerStart()
{
  HM_TMR->TASKS_STOP = 1;
  HM_TMR->MODE = TIMER_MODE_MODE_Timer;
  HM_TMR->BITMODE = TIMER_BITMODE_BITMODE_32Bit;
  HM_TMR->PRESCALER = 4; // 16 MHz / 2^4 = 1 MHz
  HM_TMR->SHORTS = 0;
  HM_TMR->INTENCLR = 0xFFFFFFFFUL;
  HM_TMR->TASKS_CLEAR = 1;
  HM_TMR->TASKS_START = 1;
}

static inline uint32_t tmrNowAcq()
{
  HM_TMR->TASKS_CAPTURE[HM_TMR_CC_ACQ] = 1;
  return HM_TMR->CC[HM_TMR_CC_ACQ];
}

// Waktu 64-bit (us). Dipanggil setiap iterasi task acq (<= 20 ms), jauh di bawah periode wrap 71 menit.
static uint64_t acqNow64()
{
  const uint32_t t = tmrNowAcq();
  if (t < s_tLast32)
    s_tHigh += 0x100000000ULL;
  s_tLast32 = t;
  return s_tHigh + t;
}

// Capture 32-bit yang terjadi sebelum 'now' diubah ke skala 64-bit.
static inline uint64_t acqExtend(uint32_t cap, uint64_t now)
{
  return now - (uint64_t)(uint32_t)((uint32_t)now - cap);
}

static void acqWaitUs(uint32_t us)
{
  const uint32_t t0 = tmrNowAcq();
  while ((uint32_t)(tmrNowAcq() - t0) < us)
  {
  }
}

// ============================================================================
// I2C: TWIM1 langsung ke P0.17/P0.20 (library Wire tidak dipakai). Hanya dari task acq.
//
// Penyelesaian transaksi mengikuti driver resmi Nordic nrfx_twim (xfer_completeness_check):
// TXD.AMOUNT dibandingkan bila ada fase tulis, RXD.AMOUNT hanya bila ada fase baca.
// Transaksi write-only tidak memulai kanal RXD, sehingga RXD.AMOUNT ("bytes transferred in the
// last transaction") tidak menggambarkan transaksi tersebut dan dapat masih berisi jumlah byte
// pembacaan sebelumnya. Membandingkannya dengan 0 membuat setiap penulisan register gagal.
// ============================================================================
static const char *i2cStName(uint8_t st)
{
  switch (st)
  {
  case HM_I2C_OK:
    return "HM_I2C_OK";
  case HM_I2C_ANACK:
    return "HM_I2C_ANACK";
  case HM_I2C_DNACK:
    return "HM_I2C_DNACK";
  case HM_I2C_OVERRUN:
    return "HM_I2C_OVERRUN";
  case HM_I2C_SHORT:
    return "HM_I2C_SHORT";
  case HM_I2C_TIMEOUT:
    return "HM_I2C_TIMEOUT";
  case HM_I2C_BUSERR:
    return "HM_I2C_BUSERR";
  default:
    return "HM_I2C_?";
  }
}

static const char *stageName(uint8_t s)
{
  switch (s)
  {
  case IS_PINMAP:
    return "PIN_MAP";
  case IS_POWER:
    return "POWER";
  case IS_I2C:
    return "I2C_INIT";
  case IS_FIND:
    return "FIND_ADDRESS";
  case IS_STRESS:
    return "I2C_STRESS";
  case IS_MODEL:
    return "WHO_AM_I_MODEL";
  case IS_RESET:
    return "SOFTWARE_RESET";
  case IS_CONFIG:
    return "REGISTER_CONFIG";
  case IS_INT1:
    return "INT1_PPI";
  case IS_FIFO:
    return "FIFO_INT1_SELFTEST";
  case IS_VERIFY:
    return "FINAL_VERIFY";
  case IS_POSTBLE:
    return "POST_BLE_VERIFY";
  case IS_RUNTIME:
    return "RUNTIME";
  default:
    return "NONE";
  }
}

static uint32_t twimFreqHz(uint32_t f)
{
  if (f == TWIM_FREQ_390K)
    return 390000UL; // errata nRF52840 [219]
  if (f == TWIM_FREQUENCY_FREQUENCY_K400)
    return 400000UL;
  if (f == TWIM_FREQUENCY_FREQUENCY_K250)
    return 250000UL;
  if (f == TWIM_FREQUENCY_FREQUENCY_K100)
    return 100000UL;
  return 0;
}

static unsigned long pselPin(uint32_t psel)
{ // PSEL: port*32 + pin; bit CONNECT = 1 -> tidak terhubung
  if (psel & TWIM_PSEL_SDA_CONNECT_Msk)
    return 0xFFFFFFFFUL;
  return (unsigned long)(psel & (TWIM_PSEL_SDA_PIN_Msk | TWIM_PSEL_SDA_PORT_Msk));
}

static const char *modelName(uint8_t m)
{
  return (m == HM_MODEL_LSM6DS3) ? "LSM6DS3" : (m == HM_MODEL_LSM6DS3TRC) ? "LSM6DS3TR-C"
                                                                          : "tidak dikenal";
}

static void logI2cDiag(const I2cDiag &d)
{
  LOG("[ERROR] Transaction=%s addr=0x%02X reg=0x%02X tx_len=%u rx_len=%u",
      (d.op == I2C_OP_READ) ? "READ" : (d.op == I2C_OP_WRITE) ? "WRITE"
                                                              : "-",
      (unsigned)d.addr, (unsigned)d.reg, (unsigned)d.txLen, (unsigned)d.rxLen);
  LOG("[ERROR] I2C_STATUS=%s", i2cStName(d.status));
  LOG("[ERROR] TXD.AMOUNT=%u RXD.AMOUNT=%u%s", (unsigned)d.txAmount, (unsigned)d.rxAmount,
      (d.rxLen == 0u) ? " (RXD tidak dipakai pada transaksi write-only)" : "");
  LOG("[ERROR] ERRORSRC=0x%08lX (sebelum dibersihkan) ERROR_EVENT=%u", (unsigned long)d.errorsrc, (unsigned)d.errEvt);
  LOG("[ERROR] Timeout=%s elapsed=%lu us clock=%lu Hz", d.timeout ? "YA" : "tidak",
      (unsigned long)d.elapsedUs, (unsigned long)twimFreqHz(d.freq));
}

// Memulai blok error baru (lihat logErrBegin) dengan nama fungsi dan tahap inisialisasi.
static void logFailBegin(const char *what, const char *fn)
{
  logErrBegin();
  LOG("[ERROR] %s", what);
  LOG("[ERROR] Function=%s Stage=%s", fn, stageName(s_initStage));
}

static void logRegFail(const char *fn, const char *name, uint8_t reg, uint8_t expected, uint8_t mask,
                       bool haveActual, uint8_t actual, const char *why, const I2cDiag &d,
                       uint32_t tries, uint32_t maxTries)
{
  logFailBegin("Register configuration failed", fn);
  LOG("[ERROR] Register=%s", name);
  LOG("[ERROR] Address=0x%02X", (unsigned)reg);
  LOG("[ERROR] Expected=0x%02X Mask=0x%02X", (unsigned)expected, (unsigned)mask);
  if (haveActual)
    LOG("[ERROR] Actual=0x%02X", (unsigned)actual);
  else
    LOG("[ERROR] Actual=tidak terbaca");
  LOG("[ERROR] Failure=%s Attempts=%lu/%lu", why, (unsigned long)tries, (unsigned long)maxTries);
  logI2cDiag(d);
}

static void i2cPinsCfg(nrf_gpio_pin_dir_t dir, nrf_gpio_pin_pull_t pull)
{
  nrf_gpio_cfg(PIN_IMU_SCL, dir, NRF_GPIO_PIN_INPUT_CONNECT, pull, NRF_GPIO_PIN_S0D1, NRF_GPIO_PIN_NOSENSE);
  nrf_gpio_cfg(PIN_IMU_SDA, dir, NRF_GPIO_PIN_INPUT_CONNECT, pull, NRF_GPIO_PIN_S0D1, NRF_GPIO_PIN_NOSENSE);
}

static void twimEnable(uint32_t freq)
{
  HM_TWIM->ENABLE = TWIM_ENABLE_ENABLE_Disabled;
  i2cPinsCfg(NRF_GPIO_PIN_DIR_INPUT, NRF_GPIO_PIN_PULLUP); // pull-up internal tambahan (~13 kOhm)
  HM_TWIM->PSEL.SCL = PIN_IMU_SCL;                         // PSEL = port*32 + pin, CONNECT = 0
  HM_TWIM->PSEL.SDA = PIN_IMU_SDA;
  HM_TWIM->FREQUENCY = freq;
  HM_TWIM->INTENCLR = 0xFFFFFFFFUL; // polling, tanpa interrupt
  HM_TWIM->SHORTS = 0;
  HM_TWIM->ENABLE = TWIM_ENABLE_ENABLE_Enabled;
  s_twimFreq = freq;
}

static void twimDisable()
{
  HM_TWIM->ENABLE = TWIM_ENABLE_ENABLE_Disabled;
  HM_TWIM->PSEL.SCL = 0xFFFFFFFFUL;
  HM_TWIM->PSEL.SDA = 0xFFFFFFFFUL;
  nrf_gpio_cfg_default(PIN_IMU_SCL); // input terputus tanpa pull
  nrf_gpio_cfg_default(PIN_IMU_SDA);
}

// Bila sensor menahan SDA: hingga 9 pulsa SCL, lalu kondisi STOP.
static void i2cBusRecover()
{
  const uint32_t freq = s_twimFreq;
  twimDisable();
  nrf_gpio_pin_set(PIN_IMU_SCL);
  nrf_gpio_pin_set(PIN_IMU_SDA);
  i2cPinsCfg(NRF_GPIO_PIN_DIR_OUTPUT, NRF_GPIO_PIN_PULLUP); // S0D1: 1 = dilepas, 0 = ditarik ke GND
  acqWaitUs(10);
  const uint32_t sdaBefore = nrf_gpio_pin_read(PIN_IMU_SDA);
  const uint32_t sclBefore = nrf_gpio_pin_read(PIN_IMU_SCL);
  uint32_t pulses = 0;
  for (; pulses < 9u && !nrf_gpio_pin_read(PIN_IMU_SDA); pulses++)
  {
    nrf_gpio_pin_clear(PIN_IMU_SCL);
    acqWaitUs(5);
    nrf_gpio_pin_set(PIN_IMU_SCL);
    acqWaitUs(5);
  }
  nrf_gpio_pin_clear(PIN_IMU_SCL);
  acqWaitUs(5);
  nrf_gpio_pin_clear(PIN_IMU_SDA);
  acqWaitUs(5);
  nrf_gpio_pin_set(PIN_IMU_SCL);
  acqWaitUs(5);
  nrf_gpio_pin_set(PIN_IMU_SDA);
  acqWaitUs(5);
  const uint32_t sdaAfter = nrf_gpio_pin_read(PIN_IMU_SDA);
  twimEnable(freq);
  s_i2cRecoveries++;
  LOG("[I2C] Bus recovery #%lu: sebelum SDA=%lu SCL=%lu, %lu pulsa SCL, sesudah SDA=%lu",
      (unsigned long)s_i2cRecoveries, (unsigned long)sdaBefore, (unsigned long)sclBefore,
      (unsigned long)pulses, (unsigned long)sdaAfter);
}

// Satu transaksi: tulis tx (alamat register [+ data]), lalu repeated start dan baca rx bila rxLen > 0.
// Hasil dan isi register TWIM dicatat di s_i2cLast untuk log.
static I2cSt twimXfer(const uint8_t *tx, uint32_t txLen, uint8_t *rx, uint32_t rxLen)
{
  const uint32_t bitUs = (s_twimFreq == TWIM_FREQUENCY_FREQUENCY_K100) ? 10UL : 3UL;
  const uint32_t timeoutUs = 2000UL + (txLen + rxLen + 2UL) * 9UL * bitUs * 2UL;
  I2cDiag &d = s_i2cLast;
  d.op = (rxLen != 0u) ? I2C_OP_READ : I2C_OP_WRITE;
  d.addr = s_i2cAddr;
  d.reg = (txLen != 0u) ? tx[0] : 0u;
  d.status = HM_I2C_OK;
  d.errEvt = 0;
  d.timeout = 0;
  d.txLen = (uint16_t)txLen;
  d.rxLen = (uint16_t)rxLen;
  d.txAmount = 0;
  d.rxAmount = 0;
  d.errorsrc = 0;
  d.freq = s_twimFreq;
  d.elapsedUs = 0;

  HM_TWIM->ADDRESS = s_i2cAddr;
  HM_TWIM->EVENTS_STOPPED = 0;
  HM_TWIM->EVENTS_ERROR = 0;
  HM_TWIM->EVENTS_SUSPENDED = 0;
  HM_TWIM->EVENTS_LASTTX = 0;
  HM_TWIM->EVENTS_LASTRX = 0;
  HM_TWIM->ERRORSRC = TWIM_ERRORSRC_ANACK_Msk | TWIM_ERRORSRC_DNACK_Msk | TWIM_ERRORSRC_OVERRUN_Msk;
  HM_TWIM->TXD.PTR = (uint32_t)tx;
  HM_TWIM->TXD.MAXCNT = txLen;
  if (rxLen != 0u)
  {
    HM_TWIM->RXD.PTR = (uint32_t)rx;
    HM_TWIM->RXD.MAXCNT = rxLen;
    HM_TWIM->SHORTS = TWIM_SHORTS_LASTTX_STARTRX_Msk | TWIM_SHORTS_LASTRX_STOP_Msk;
  }
  else
  {
    HM_TWIM->SHORTS = TWIM_SHORTS_LASTTX_STOP_Msk; // kanal RXD tidak dipakai sama sekali
  }
  HM_TWIM->TASKS_RESUME = 1;
  HM_TWIM->TASKS_STARTTX = 1;

  const uint32_t t0 = tmrNowAcq();
  while (!HM_TWIM->EVENTS_STOPPED)
  {
    if (HM_TWIM->EVENTS_ERROR)
    { // NACK: RESUME lalu STOP (pola blocking nrfx_twim)
      HM_TWIM->EVENTS_ERROR = 0;
      d.errEvt = 1;
      HM_TWIM->SHORTS = 0; // tidak ada fase lanjutan dari shortcut
      HM_TWIM->TASKS_RESUME = 1;
      HM_TWIM->TASKS_STOP = 1;
    }
    if ((uint32_t)(tmrNowAcq() - t0) > timeoutUs)
    {
      d.timeout = 1;
      d.elapsedUs = (uint32_t)(tmrNowAcq() - t0);
      d.errorsrc = HM_TWIM->ERRORSRC;
      d.txAmount = (uint16_t)HM_TWIM->TXD.AMOUNT;
      d.rxAmount = (uint16_t)HM_TWIM->RXD.AMOUNT;
      d.status = HM_I2C_TIMEOUT;
      HM_TWIM->SHORTS = 0;
      i2cBusRecover();
      return HM_I2C_TIMEOUT;
    }
  }
  d.elapsedUs = (uint32_t)(tmrNowAcq() - t0);
  HM_TWIM->EVENTS_STOPPED = 0;
  HM_TWIM->SHORTS = 0;
  d.txAmount = (uint16_t)HM_TWIM->TXD.AMOUNT;
  d.rxAmount = (uint16_t)HM_TWIM->RXD.AMOUNT;
  const uint32_t src = HM_TWIM->ERRORSRC;
  d.errorsrc = src;        // dicatat sebelum dibersihkan
  HM_TWIM->ERRORSRC = src; // tulis 1 untuk membersihkan
  I2cSt r = HM_I2C_OK;
  if (d.errEvt || src)
  {
    if (src & TWIM_ERRORSRC_ANACK_Msk)
      r = HM_I2C_ANACK;
    else if (src & TWIM_ERRORSRC_DNACK_Msk)
      r = HM_I2C_DNACK;
    else if (src & TWIM_ERRORSRC_OVERRUN_Msk)
      r = HM_I2C_OVERRUN;
    else
      r = HM_I2C_BUSERR;
  }
  else if ((txLen != 0u && d.txAmount != txLen) || (rxLen != 0u && d.rxAmount != rxLen))
  {
    r = HM_I2C_SHORT; // tidak lengkap tanpa error: reset state machine TWIM (nrfx)
    HM_TWIM->ENABLE = TWIM_ENABLE_ENABLE_Disabled;
    HM_TWIM->ENABLE = TWIM_ENABLE_ENABLE_Enabled;
  }
  d.status = (uint8_t)r;
  if (rxLen == 0u && r == HM_I2C_OK && !s_rxAmountNoted)
  { // sekali per boot: bukti perilaku RXD.AMOUNT
    s_rxAmountNoted = true;
    LOG("[I2C] Write-only pertama: TXD.AMOUNT=%u RXD.AMOUNT=%u (%s)", (unsigned)d.txAmount, (unsigned)d.rxAmount,
        (d.rxAmount != 0u) ? "RXD.AMOUNT sisa transaksi baca sebelumnya; cek lama menolak ini sebagai HM_I2C_SHORT"
                           : "RXD.AMOUNT tidak tersisa");
  }
  return r;
}

static I2cSt regRead(uint8_t reg, uint8_t *dst, uint32_t len)
{ // dst harus di RAM
  s_i2cTx[0] = reg;
  return twimXfer(s_i2cTx, 1, dst, len);
}

static I2cSt regWrite(uint8_t reg, uint8_t val)
{
  s_i2cTx[0] = reg;
  s_i2cTx[1] = val;
  return twimXfer(s_i2cTx, 2, nullptr, 0);
}

// ============================================================================
// Sensor LSM6DS3 / LSM6DS3TR-C
// ============================================================================
// Urutan tulis: BDU/IF_INC, FIFO bypass, filter dan mode, sumbu (DS3), FIFO, interrupt, lalu ODR
// accel dan gyro paling akhir. Mask per model dari peta bit ST:
//   CTRL3_C  b7 BOOT, b0 SW_RESET self-clearing          CTRL2_G  b0 reserved
//   CTRL4_C  DS3 b1 / TR-C b0 reserved                     CTRL5_C  DS3 b4 reserved
//   CTRL6_C  DS3 b3..0 / TR-C b2 reserved                  CTRL7_G  DS3 b1..0 / TR-C b3,b1..0 reserved
//   CTRL8_XL DS3 b4,b3,b1 / TR-C b1 reserved               CTRL9_XL DS3 b7..6,b1..0 reserved
//   CTRL10_C DS3 b7..6 reserved, b1 PEDO_RST_STEP perintah FIFO_CTRL2 b5..4 reserved
//   FIFO_CTRL3 b7..6 reserved   FIFO_CTRL4 DS3 b7 reserved FIFO_CTRL5 b7 reserved
static const RegCfg kRegCfg[] = {
    {LSM_CTRL3_C, LSM_VAL_CTRL3_C, 0x7E, 0x7E, HM_MDL_ALL, "CTRL3_C"},
    {LSM_FIFO_CTRL5, LSM_VAL_FIFO_CTRL5_OFF, 0x7F, 0x7F, HM_MDL_ALL, "FIFO_CTRL5"},
    {LSM_CTRL4_C, 0x00, 0xFD, 0xFE, HM_MDL_ALL, "CTRL4_C"},                // DS3: XL_BW_SCAL_ODR=0 (bandwidth dari ODR); TR-C: LPF1_SEL_G=0
    {LSM_CTRL5_C, 0x00, 0xEF, 0xFF, HM_MDL_ALL, "CTRL5_C"},                // tanpa self-test, tanpa rounding
    {LSM_CTRL6_C, 0x00, 0xF0, 0xFB, HM_MDL_ALL, "CTRL6_C"},                // XL_HM_MODE=0 -> accel high-performance
    {LSM_CTRL7_G, 0x00, 0xFC, 0xF4, HM_MDL_ALL, "CTRL7_G"},                // G_HM_MODE=0 -> gyro high-performance, HPF mati
    {LSM_CTRL8_XL, 0x00, 0xE5, 0xFD, HM_MDL_ALL, "CTRL8_XL"},              // LPF2/HPF accel mati
    {LSM_CTRL9_XL, LSM_DS3_AXES_MASK, 0x3C, 0x00, HM_MDL_DS3, "CTRL9_XL"}, // DS3: Xen/Yen/Zen accel (= default)
    {LSM_CTRL10_C, LSM_DS3_AXES_MASK, 0x3D, 0x00, HM_MDL_DS3, "CTRL10_C"}, // DS3: Xen/Yen/Zen gyro (= default)
    {LSM_FIFO_CTRL1, (uint8_t)(LSM_FTH_WORDS & 0xFFu), 0xFF, 0xFF, HM_MDL_ALL, "FIFO_CTRL1"},
    {LSM_FIFO_CTRL2, 0x00, 0xCF, 0xCF, HM_MDL_ALL, "FIFO_CTRL2"}, // FTH[11:8]=0, timer/pedometer tidak masuk FIFO
    {LSM_FIFO_CTRL3, LSM_VAL_FIFO_CTRL3, 0x3F, 0x3F, HM_MDL_ALL, "FIFO_CTRL3"},
    {LSM_FIFO_CTRL4, 0x00, 0x7F, 0xFF, HM_MDL_ALL, "FIFO_CTRL4"}, // data set 3 dan 4 tidak dipakai
    {LSM_INT1_CTRL, LSM_VAL_INT1_CTRL, 0xFF, 0xFF, HM_MDL_ALL, "INT1_CTRL"},
    {LSM_INT2_CTRL, 0x00, 0xFF, 0xFF, HM_MDL_ALL, "INT2_CTRL"},
    {LSM_CTRL1_XL, LSM_VAL_CTRL1_XL, 0xFF, 0xFF, HM_MDL_ALL, "CTRL1_XL"},
    {LSM_CTRL2_G, LSM_VAL_CTRL2_G, 0xFE, 0xFE, HM_MDL_ALL, "CTRL2_G"},
};

// AN4650 (alur software reset): gyro power-down dan accel high-performance sebelum SW_RESET.
static const RegCfg kPreReset[] = {
    {LSM_CTRL2_G, 0x00, 0xFE, 0xFE, HM_MDL_ALL, "CTRL2_G"},
    {LSM_CTRL6_C, 0x00, 0xF0, 0xFB, HM_MDL_ALL, "CTRL6_C"},
};

static inline uint8_t modelBit() { return (s_sens.model == HM_MODEL_LSM6DS3) ? HM_MDL_DS3 : HM_MDL_TRC; }
static inline uint8_t cfgMask(const RegCfg &c) { return (s_sens.model == HM_MODEL_LSM6DS3) ? c.maskDs3 : c.maskTrc; }

static uint32_t odrHz(uint8_t code)
{ // kode ODR 4-bit -> Hz (0001 = 12,5 Hz dibulatkan 13)
  static const uint16_t t[11] = {0, 13, 26, 52, 104, 208, 416, 833, 1660, 3330, 6660};
  return (code < 11u) ? t[code] : 0u;
}

// Tulis lalu baca balik satu register. Bit di luar mask tidak dibandingkan; semua bit fungsi
// yang ditulis firmware ikut dibandingkan. Percobaan dibatasi REG_WRITE_ATTEMPTS.
static bool regWriteVerifyM(const RegCfg &c, const char *fn, bool quietOk)
{
  const uint8_t mask = cfgMask(c);
  I2cDiag fail;
  memset(&fail, 0, sizeof(fail));
  bool haveActual = false;
  uint8_t actual = 0;
  const char *why = "-";
  for (uint32_t a = 1; a <= REG_WRITE_ATTEMPTS; a++)
  {
    if (regWrite(c.reg, c.val) != HM_I2C_OK)
    {
      fail = s_i2cLast;
      haveActual = false;
      why = "write";
    }
    else if (regRead(c.reg, s_i2cRx, 1) != HM_I2C_OK)
    {
      fail = s_i2cLast;
      haveActual = false;
      why = "readback";
    }
    else
    {
      actual = s_i2cRx[0];
      if (((actual ^ c.val) & mask) == 0u)
      {
        if (!quietOk)
        {
          if (mask == 0xFFu)
            LOG("[REG] %s write=0x%02X read=0x%02X OK", c.name, (unsigned)c.val, (unsigned)actual);
          else
            LOG("[REG] %s write=0x%02X read=0x%02X mask=0x%02X OK", c.name, (unsigned)c.val, (unsigned)actual, (unsigned)mask);
        }
        if (a > 1u)
          LOG("[WARN] %s berhasil pada percobaan %lu/%u", c.name, (unsigned long)a, (unsigned)REG_WRITE_ATTEMPTS);
        return true;
      }
      fail = s_i2cLast;
      haveActual = true;
      why = "mismatch";
    }
    if (a < REG_WRITE_ATTEMPTS)
      vTaskDelay(pdMS_TO_TICKS(1));
  }
  logRegFail(fn, c.name, c.reg, c.val, mask, haveActual, actual, why, fail, REG_WRITE_ATTEMPTS, REG_WRITE_ATTEMPTS);
  return false;
}

static void extVccSet(bool on)
{
#if USE_EXT_VCC_ENABLE
  const bool level = on ? (EXT_VCC_ACTIVE_HIGH != 0) : (EXT_VCC_ACTIVE_HIGH == 0);
  digitalWrite(PIN_EXT_VCC_ENABLE, level ? HIGH : LOW);
#else
  (void)on;
#endif
}

static void acqNoteI2cError()
{
  if (s_phase != ACQ_PH_IDLE)
  {
    if (g_acq.i2cErrors < 0xFFFFu)
      g_acq.i2cErrors++;
    g_acq.flags |= HM_SF_I2C_ERROR;
  }
}

static bool sensFindOnce()
{
  static const uint8_t cand[2] = {0x6A, 0x6B}; // SA0 ke GND / SA0 ke VDD
  for (uint32_t i = 0; i < 2u; i++)
  {
    s_i2cAddr = cand[i];
    if (regRead(LSM_WHO_AM_I, s_i2cRx, 1) == HM_I2C_OK)
    {
      s_sens.addr = cand[i];
      s_sens.whoami = s_i2cRx[0];
      return true;
    }
    s_findDiag[i] = s_i2cLast;
  }
  return false;
}

// Sensor baru menjawab setelah boot internal selesai, jadi WHO_AM_I di-poll sampai timeout.
static bool sensFind(uint32_t timeoutMs)
{
  memset(s_findDiag, 0, sizeof(s_findDiag));
  const uint32_t t0 = millis();
  uint32_t tries = 0;
  for (;;)
  {
    tries++;
    if (sensFindOnce())
    {
      LOG("[I2C] Sensor menjawab di 0x%02X (percobaan ke-%lu, %lu ms)", (unsigned)s_sens.addr,
          (unsigned long)tries, (unsigned long)(millis() - t0));
      return true;
    }
    if ((uint32_t)(millis() - t0) >= timeoutMs)
      break;
    vTaskDelay(pdMS_TO_TICKS(5));
  }
  LOG("[I2C] Tidak ada jawaban: 0x6A=%s 0x6B=%s (%lu percobaan, %lu ms)", i2cStName(s_findDiag[0].status),
      i2cStName(s_findDiag[1].status), (unsigned long)tries, (unsigned long)(millis() - t0));
  return false;
}

// Uji ketahanan bus pada kecepatan yang dipilih.
static bool i2cStress()
{
  for (uint32_t i = 0; i < 16u; i++)
  {
    if (regRead(LSM_WHO_AM_I, s_i2cRx, 1) != HM_I2C_OK)
    {
      s_stressDiag = s_i2cLast;
      LOG("[I2C] Uji WHO_AM_I gagal pada pembacaan %lu/16: %s", (unsigned long)(i + 1u), i2cStName(s_stressDiag.status));
      return false;
    }
    if (s_i2cRx[0] != s_sens.whoami)
    {
      s_stressDiag = s_i2cLast;
      LOG("[I2C] Uji WHO_AM_I: nilai berubah 0x%02X -> 0x%02X pada pembacaan %lu/16", (unsigned)s_sens.whoami,
          (unsigned)s_i2cRx[0], (unsigned long)(i + 1u));
      return false;
    }
  }
  LOG("[I2C] Uji 16x WHO_AM_I OK pada %lu Hz", (unsigned long)twimFreqHz(s_twimFreq));
  return true;
}

// Alur reset AN4650: gyro power-down, accel high-performance, SW_RESET = 1 (BOOT tidak boleh
// bersamaan), lalu tunggu bit SW_RESET kembali 0. NACK sesaat selama reset ditoleransi.
static bool sensSoftReset()
{
  for (uint32_t i = 0; i < sizeof(kPreReset) / sizeof(kPreReset[0]); i++)
  {
    if (!regWriteVerifyM(kPreReset[i], "sensSoftReset", false))
      return false;
  }
  if (regRead(LSM_CTRL3_C, s_i2cRx, 1) != HM_I2C_OK)
  {
    const I2cDiag d = s_i2cLast;
    logFailBegin("Software reset: CTRL3_C tidak terbaca", "sensSoftReset");
    logI2cDiag(d);
    return false;
  }
  const uint8_t before = s_i2cRx[0];
  const uint8_t cmd = (uint8_t)((before & 0x7Eu) | 0x01u);
  if (regWrite(LSM_CTRL3_C, cmd) != HM_I2C_OK)
  {
    const I2cDiag d = s_i2cLast;
    logRegFail("sensSoftReset", "CTRL3_C (SW_RESET)", LSM_CTRL3_C, cmd, 0x01, false, 0, "write", d, 1, 1);
    return false;
  }
  const uint32_t t0 = millis();
  uint32_t polls = 0, fails = 0;
  uint8_t last = 0;
  bool haveLast = false, done = false;
  acqWaitUs(100);
  for (;;)
  {
    polls++;
    if (regRead(LSM_CTRL3_C, s_i2cRx, 1) == HM_I2C_OK)
    {
      last = s_i2cRx[0];
      haveLast = true;
      if ((last & 0x01u) == 0u)
      {
        done = true;
        break;
      }
    }
    else
    {
      fails++;
    }
    if ((uint32_t)(millis() - t0) >= SENSOR_RESET_TIMEOUT_MS)
      break;
    vTaskDelay(pdMS_TO_TICKS(1));
  }
  if (!done)
  {
    const I2cDiag d = s_i2cLast;
    logFailBegin("Software reset tidak selesai: bit SW_RESET tidak kembali 0", "sensSoftReset");
    LOG("[ERROR] Register=CTRL3_C Address=0x%02X write=0x%02X", (unsigned)LSM_CTRL3_C, (unsigned)cmd);
    if (haveLast)
      LOG("[ERROR] Actual=0x%02X setelah %lu poll / %lu ms (I2C gagal %lu kali)", (unsigned)last,
          (unsigned long)polls, (unsigned long)(millis() - t0), (unsigned long)fails);
    else
      LOG("[ERROR] Actual=tidak terbaca selama %lu ms (%lu poll gagal)",
          (unsigned long)(millis() - t0), (unsigned long)fails);
    logI2cDiag(d);
    return false;
  }
  LOG("[IMU] Software reset OK (CTRL3_C sebelum=0x%02X sesudah=0x%02X, %lu poll, %lu ms, I2C gagal %lu)",
      (unsigned)before, (unsigned)last, (unsigned long)polls, (unsigned long)(millis() - t0), (unsigned long)fails);
  return true;
}

static bool sensConfigure()
{
  const uint8_t mb = modelBit();
  for (uint32_t i = 0; i < sizeof(kRegCfg) / sizeof(kRegCfg[0]); i++)
  {
    if ((kRegCfg[i].models & mb) == 0u)
      continue;
    if (!regWriteVerifyM(kRegCfg[i], "sensConfigure", false))
      return false;
  }
  return true;
}

static const RegCfg kFifoMode[2] = {
    {LSM_FIFO_CTRL5, LSM_VAL_FIFO_CTRL5_OFF, 0x7F, 0x7F, HM_MDL_ALL, "FIFO_CTRL5"}, // bypass
    {LSM_FIFO_CTRL5, LSM_VAL_FIFO_CTRL5_RUN, 0x7F, 0x7F, HM_MDL_ALL, "FIFO_CTRL5"}, // continuous 208 Hz
};

static bool fifoWriteMode(bool run)
{
  return regWriteVerifyM(kFifoMode[run ? 1 : 0], "fifoWriteMode", true);
}

static I2cSt fifoReadStatus(FifoStatus *st)
{
  const I2cSt r = regRead(LSM_FIFO_STATUS1, s_i2cRx, 4); // FIFO_STATUS1..4
  if (r != HM_I2C_OK)
    return r;
  st->words = (uint16_t)(s_i2cRx[0] | ((uint16_t)(s_i2cRx[1] & s_sens.diffHiMask) << 8));
  st->overrun = (s_i2cRx[1] & 0x40) != 0;
  st->pattern = (uint16_t)(s_i2cRx[2] | ((uint16_t)(s_i2cRx[3] & 0x03) << 8));
  return HM_I2C_OK;
}

static I2cSt fifoReadStatusRetry(FifoStatus *st)
{
  I2cSt r = HM_I2C_OK;
  for (uint32_t i = 0; i < 3u; i++)
  { // pembacaan status tidak mengonsumsi data FIFO
    r = fifoReadStatus(st);
    if (r == HM_I2C_OK)
      return r;
    acqNoteI2cError();
  }
  return r;
}

// Baca 'sets' set lengkap ke s_fifoBuf. Pemanggil menjamin posisi baca di awal set (pattern 0).
static I2cSt fifoReadSets(uint32_t sets)
{
  if (s_sens.burst)
  {
    s_i2cTx[0] = LSM_FIFO_DATA_OUT_L;
    return twimXfer(s_i2cTx, 1, s_fifoBuf, sets * 12u);
  }
  for (uint32_t w = 0; w < sets * 6u; w++)
  { // fallback: satu word per transaksi
    const I2cSt r = regRead(LSM_FIFO_DATA_OUT_L, &s_fifoBuf[w * 2u], 2);
    if (r != HM_I2C_OK)
      return r;
  }
  return HM_I2C_OK;
}

static bool vfyLookup(uint8_t reg, uint8_t *out)
{
  if (reg >= LSM_FIFO_CTRL1 && reg <= LSM_FIFO_CTRL5)
  {
    *out = s_vfyBuf[reg - LSM_FIFO_CTRL1];
    return true;
  }
  if (reg >= LSM_INT1_CTRL && reg <= LSM_INT2_CTRL)
  {
    *out = s_vfyBuf[5u + (reg - LSM_INT1_CTRL)];
    return true;
  }
  if (reg >= LSM_CTRL1_XL && reg <= LSM_CTRL10_C)
  {
    *out = s_vfyBuf[7u + (reg - LSM_CTRL1_XL)];
    return true;
  }
  return false;
}

// Bandingkan seluruh register konfigurasi (dengan mask per model) terhadap tabel kRegCfg.
static VerifyRes sensVerify(bool fifoRunning)
{
  memset(&s_vfy, 0, sizeof(s_vfy));
  if (regRead(LSM_FIFO_CTRL1, s_i2cRx, 5) != HM_I2C_OK)
  {
    s_vfyDiag = s_i2cLast;
    s_vfy.reg = LSM_FIFO_CTRL1;
    s_vfy.name = "FIFO_CTRL1..FIFO_CTRL5";
    return VR_I2C;
  }
  memcpy(&s_vfyBuf[0], s_i2cRx, 5);
  if (regRead(LSM_INT1_CTRL, s_i2cRx, 2) != HM_I2C_OK)
  {
    s_vfyDiag = s_i2cLast;
    s_vfy.reg = LSM_INT1_CTRL;
    s_vfy.name = "INT1_CTRL..INT2_CTRL";
    return VR_I2C;
  }
  memcpy(&s_vfyBuf[5], s_i2cRx, 2);
  if (regRead(LSM_CTRL1_XL, s_i2cRx, 10) != HM_I2C_OK)
  {
    s_vfyDiag = s_i2cLast;
    s_vfy.reg = LSM_CTRL1_XL;
    s_vfy.name = "CTRL1_XL..CTRL10_C";
    return VR_I2C;
  }
  memcpy(&s_vfyBuf[7], s_i2cRx, 10);
  const uint8_t mb = modelBit();
  for (uint32_t i = 0; i < sizeof(kRegCfg) / sizeof(kRegCfg[0]); i++)
  {
    const RegCfg &c = kRegCfg[i];
    if ((c.models & mb) == 0u)
      continue;
    uint8_t exp = c.val;
    if (c.reg == LSM_FIFO_CTRL5)
      exp = fifoRunning ? (uint8_t)LSM_VAL_FIFO_CTRL5_RUN : (uint8_t)LSM_VAL_FIFO_CTRL5_OFF;
    uint8_t act = 0;
    if (!vfyLookup(c.reg, &act))
      continue;
    const uint8_t m = cfgMask(c);
    if (((act ^ exp) & m) != 0u)
    {
      s_vfy.reg = c.reg;
      s_vfy.expected = exp;
      s_vfy.actual = act;
      s_vfy.mask = m;
      s_vfy.name = c.name;
      return VR_MISMATCH;
    }
  }
  return VR_OK;
}

static void logVerifyFail(const char *fn, VerifyRes v)
{
  if (v == VR_I2C)
  {
    logFailBegin("Verifikasi register gagal: I2C", fn);
    LOG("[ERROR] Register=%s Address=0x%02X", s_vfy.name, (unsigned)s_vfy.reg);
    logI2cDiag(s_vfyDiag);
  }
  else
  {
    logFailBegin("Verifikasi register gagal: nilai tidak sesuai", fn);
    LOG("[ERROR] Register=%s", s_vfy.name);
    LOG("[ERROR] Address=0x%02X", (unsigned)s_vfy.reg);
    LOG("[ERROR] Expected=0x%02X Mask=0x%02X", (unsigned)s_vfy.expected, (unsigned)s_vfy.mask);
    LOG("[ERROR] Actual=0x%02X", (unsigned)s_vfy.actual);
  }
}

// Snapshot register untuk karakteristik Configuration (diisi juga saat inisialisasi gagal).
static void sensReadRegs()
{
  memset(s_sens.regs, 0, sizeof(s_sens.regs));
  bool ok = true;
  if (regRead(LSM_CTRL1_XL, s_i2cRx, 10) == HM_I2C_OK)
    memcpy(&s_sens.regs[0], s_i2cRx, 10);
  else
    ok = false;
  if (regRead(LSM_FIFO_CTRL1, s_i2cRx, 5) == HM_I2C_OK)
    memcpy(&s_sens.regs[10], s_i2cRx, 5);
  else
    ok = false;
  if (regRead(LSM_INT1_CTRL, s_i2cRx, 1) == HM_I2C_OK)
    s_sens.regs[15] = s_i2cRx[0];
  else
    ok = false;
  const uint8_t *g = s_sens.regs;
  LOG("[REG] Snapshot%s 0x10..0x19: %02X %02X %02X %02X %02X %02X %02X %02X %02X %02X",
      ok ? "" : " (sebagian tidak terbaca = 00)", (unsigned)g[0], (unsigned)g[1], (unsigned)g[2], (unsigned)g[3],
      (unsigned)g[4], (unsigned)g[5], (unsigned)g[6], (unsigned)g[7], (unsigned)g[8], (unsigned)g[9]);
  LOG("[REG] Snapshot 0x06..0x0A: %02X %02X %02X %02X %02X  0x0D: %02X", (unsigned)g[10], (unsigned)g[11],
      (unsigned)g[12], (unsigned)g[13], (unsigned)g[14], (unsigned)g[15]);
}

// ISR INT1: hanya menghitung dan membangunkan task acq. Waktu tepi dicap hardware oleh PPI.
static void int1Isr()
{
  g_int1Count = g_int1Count + 1u;
  BaseType_t woken = pdFALSE;
  if (g_acqTask != nullptr)
    (void)xTaskNotifyFromISR(g_acqTask, NB_INT1, eSetBits, &woken);
  portYIELD_FROM_ISR(woken);
}

// force = pasang ulang kanal PPI walaupun sudah pernah dipasang (dipakai setelah SoftDevice aktif).
static bool int1AndPpiSetup(bool force)
{
  const int mask = attachInterrupt(PIN_IMU_INT1, int1Isr, RISING);
  if (mask == 0)
  {
    logFailBegin("attachInterrupt(INT1) gagal: tidak ada kanal GPIOTE", "int1AndPpiSetup");
    return false;
  }
  const int ch = __builtin_ctz((unsigned)mask);
  if (!force && s_ppiDone && ch == s_gpioteCh)
    return true;
  const uint32_t eep = (uint32_t)&NRF_GPIOTE->EVENTS_IN[ch];
  const uint32_t tep = (uint32_t)&HM_TMR->TASKS_CAPTURE[HM_TMR_CC_INT1];
  if (!g_sdEnabled)
  { // sebelum SoftDevice aktif: akses register langsung
    NRF_PPI->CH[PPI_CH_INT1].EEP = eep;
    NRF_PPI->CH[PPI_CH_INT1].TEP = tep;
    NRF_PPI->CHENSET = (1UL << PPI_CH_INT1);
  }
  else
  { // setelah SoftDevice aktif: lewat API SoftDevice
    const uint32_t e1 = sd_ppi_channel_assign(PPI_CH_INT1, (const volatile void *)eep, (const volatile void *)tep);
    const uint32_t e2 = (e1 == NRF_SUCCESS) ? sd_ppi_channel_enable_set(1UL << PPI_CH_INT1) : e1;
    if (e1 != NRF_SUCCESS || e2 != NRF_SUCCESS)
    {
      logFailBegin("PPI INT1 -> TIMER3 gagal dipasang lewat SoftDevice", "int1AndPpiSetup");
      LOG("[ERROR] sd_ppi_channel_assign=0x%08lX sd_ppi_channel_enable_set=0x%08lX", (unsigned long)e1, (unsigned long)e2);
      return false;
    }
  }
  s_gpioteCh = (int8_t)ch;
  s_ppiDone = true;
  LOG("[INT1] P0.%u -> GPIOTE ch %d -> PPI ch %u -> TIMER3 CAPTURE[%u] (%s)", (unsigned)PIN_IMU_INT1, ch,
      (unsigned)PPI_CH_INT1, (unsigned)HM_TMR_CC_INT1, g_sdEnabled ? "lewat SoftDevice" : "register langsung");
  return true;
}

// Uji INT1 + PPI + mode baca FIFO dengan data nyata, lalu kembali ke bypass.
static bool fifoSelfTest()
{
  const uint32_t cnt0 = g_int1Count;
  const uint32_t cap0 = HM_TMR->CC[HM_TMR_CC_INT1];
  if (!fifoWriteMode(true))
  {
    devFlagSet(HM_DF_SENSOR_CONFIG_FAIL);
    return false;
  }
  const uint32_t t0 = millis();
  while (g_int1Count == cnt0 && (uint32_t)(millis() - t0) < INT1_SELFTEST_MS)
    vTaskDelay(1);
  const uint32_t edgeMs = millis() - t0;
  const bool edge = (g_int1Count != cnt0);
  const uint32_t cap1 = HM_TMR->CC[HM_TMR_CC_INT1];
  const bool capOk = (cap1 != cap0);
  FifoStatus s0;
  memset(&s0, 0, sizeof(s0));
  const I2cSt rs0 = fifoReadStatus(&s0);
  const uint32_t pinLevel = nrf_gpio_pin_read(PIN_IMU_INT1);

  // Burst: bila alamat kembali ke 0x3E setelah 0x3F, membaca 12 byte mengonsumsi 6 word.
  // Tanpa rollover, hanya 1 word yang terkonsumsi. Set baru (6 word) bisa masuk di antaranya.
  s_sens.burst = false;
  if (edge)
  {
    bool decided = false;
    for (uint32_t a = 0; a < 4u && !decided; a++)
    {
      FifoStatus s1, s2;
      if (fifoReadStatus(&s1) != HM_I2C_OK || s1.words < 12u)
      {
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
      s_i2cTx[0] = LSM_FIFO_DATA_OUT_L;
      if (twimXfer(s_i2cTx, 1, s_fifoBuf, 12) != HM_I2C_OK)
        break;
      if (fifoReadStatus(&s2) != HM_I2C_OK)
        break;
      const int d = (int)s1.words - (int)s2.words;
      if (d == 6 || d == 0)
      {
        s_sens.burst = true;
        decided = true;
      }
      else if (d == 1 || d == -5)
      {
        s_sens.burst = false;
        decided = true;
      }
    }
  }
  (void)fifoWriteMode(false); // bypass juga menyelaraskan ulang pattern FIFO
  if (!edge)
  {
    devFlagSet(HM_DF_INT1_NO_EDGE);
    logFailBegin("INT1 watermark tidak muncul", "fifoSelfTest");
    LOG("[ERROR] Tidak ada tepi naik di P0.%u dalam %u ms (watermark %u word), level pin=%lu",
        (unsigned)PIN_IMU_INT1, (unsigned)INT1_SELFTEST_MS, (unsigned)LSM_FTH_WORDS, (unsigned long)pinLevel);
    if (rs0 == HM_I2C_OK)
      LOG("[ERROR] FIFO saat itu: %u word, overrun=%u", (unsigned)s0.words, (unsigned)s0.overrun);
    else
      LOG("[ERROR] FIFO_STATUS tidak terbaca: %s", i2cStName(rs0));
    return false;
  }
  if (!capOk)
  {
    devFlagSet(HM_DF_PPI_CAPTURE_FAIL);
    uint32_t chen = 0;
    if (g_sdEnabled)
      (void)sd_ppi_channel_enable_get(&chen);
    else
      chen = NRF_PPI->CHEN;
    logFailBegin("Tepi INT1 terdeteksi tetapi TIMER3 CAPTURE[1] tidak berubah (PPI)", "fifoSelfTest");
    LOG("[ERROR] CC[1] sebelum=0x%08lX sesudah=0x%08lX, PPI CHEN=0x%08lX (kanal %u)", (unsigned long)cap0,
        (unsigned long)cap1, (unsigned long)chen, (unsigned)PPI_CH_INT1);
    return false;
  }
  if (!s_sens.burst)
    devFlagSet(HM_DF_FIFO_WORD_READ);
  LOG("[FIFO] Configuration OK (watermark %u set, mode baca=%s, %u word saat uji)", (unsigned)FIFO_WM_SETS,
      s_sens.burst ? "burst" : "per word", (unsigned)s0.words);
  LOG("[INT1] Watermark interrupt OK (tepi pertama %lu ms setelah FIFO continuous, capture TIMER3 OK)",
      (unsigned long)edgeMs);
  return true;
}

// Satu percobaan langkah 1-8: daya, I2C, alamat, WHO_AM_I, model, software reset,
// konfigurasi + readback, FIFO dan interrupt (beserta uji INT1/PPI/burst), verifikasi akhir.
static bool sensorInitOnce(bool powerCycle)
{
  g_sensorOk = false;
  memset(&s_sens, 0, sizeof(s_sens));

  s_initStage = IS_PINMAP;
  if (g_ADigitalPinMap[PIN_IMU_INT1] != 22u || g_ADigitalPinMap[PIN_EXT_VCC_ENABLE] != 13u)
  {
    devFlagSet(HM_DF_PIN_MAP_MISMATCH); // board yang dipilih bukan variant identitas
    logFailBegin("Pemetaan pin bukan identitas: pilih board Nordic nRF52840 DK (pca10056)", "sensorInitOnce");
    LOG("[ERROR] g_ADigitalPinMap[%u]=%lu g_ADigitalPinMap[%u]=%lu", (unsigned)PIN_IMU_INT1,
        (unsigned long)g_ADigitalPinMap[PIN_IMU_INT1], (unsigned)PIN_EXT_VCC_ENABLE,
        (unsigned long)g_ADigitalPinMap[PIN_EXT_VCC_ENABLE]);
    return false;
  }
  pinMode(PIN_IMU_INT1, INPUT_PULLDOWN);

  // 1) Daya sensor
  s_initStage = IS_POWER;
#if USE_EXT_VCC_ENABLE
  pinMode(PIN_EXT_VCC_ENABLE, OUTPUT);
  if (powerCycle)
  {
    twimDisable(); // SDA/SCL tanpa pull agar sensor tidak tertenagai lewat pin I2C
    extVccSet(false);
    LOG("[POWER] EXT_VCC_ENABLE = %s (power-cycle %u ms)",
        nrf_gpio_pin_out_read(PIN_EXT_VCC_ENABLE) ? "HIGH" : "LOW", (unsigned)EXT_VCC_OFF_MS);
    vTaskDelay(pdMS_TO_TICKS(EXT_VCC_OFF_MS));
  }
  extVccSet(true);
  LOG("[POWER] EXT_VCC_ENABLE = %s", nrf_gpio_pin_out_read(PIN_EXT_VCC_ENABLE) ? "HIGH" : "LOW");
#else
  (void)powerCycle;
  LOG("[POWER] EXT_VCC_ENABLE tidak dipakai (USE_EXT_VCC_ENABLE = 0)");
#endif
  vTaskDelay(pdMS_TO_TICKS(SENSOR_BOOT_MS));

  // 2-3) I2C 390 kHz lalu cek alamat 0x6A / 0x6B; fallback 100 kHz
  s_initStage = IS_I2C;
  twimEnable(TWIM_FREQ_390K);
  LOG("[I2C] Bus initialized (TWIM1, pull-up internal aktif)");
  LOG("[I2C] SDA=%lu SCL=%lu", pselPin(HM_TWIM->PSEL.SDA), pselPin(HM_TWIM->PSEL.SCL));
  LOG("[I2C] Clock=%lu (FREQUENCY=0x%08lX)", (unsigned long)twimFreqHz(HM_TWIM->FREQUENCY),
      (unsigned long)HM_TWIM->FREQUENCY);
  bool found = false;
  s_initStage = IS_FIND;
  if (sensFind(SENSOR_FIND_TIMEOUT_MS))
  {
    s_initStage = IS_STRESS;
    if (i2cStress())
    {
      s_sens.i2cKhz = 390;
      found = true;
    }
  }
  if (!found)
  {
    LOG("[WARN] I2C 390 kHz gagal; mencoba 100 kHz");
    twimEnable(TWIM_FREQUENCY_FREQUENCY_K100);
    LOG("[I2C] Clock=%lu (FREQUENCY=0x%08lX)", (unsigned long)twimFreqHz(HM_TWIM->FREQUENCY),
        (unsigned long)HM_TWIM->FREQUENCY);
    s_initStage = IS_FIND;
    if (sensFind(SENSOR_FIND_RETRY_MS))
    {
      s_initStage = IS_STRESS;
      if (i2cStress())
      {
        s_sens.i2cKhz = 100;
        found = true;
        devFlagSet(HM_DF_I2C_100K_FALLBACK);
      }
    }
  }
  if (!found)
  {
    devFlagSet(HM_DF_SENSOR_NOT_FOUND);
    if (s_initStage == IS_FIND)
    {
      logFailBegin("Sensor tidak menjawab di 0x6A maupun 0x6B", "sensFind");
      LOG("[ERROR] Hasil terakhir di 0x6A:");
      logI2cDiag(s_findDiag[0]);
      LOG("[ERROR] Hasil terakhir di 0x6B:");
      logI2cDiag(s_findDiag[1]);
    }
    else
    {
      logFailBegin("Bus I2C tidak stabil: uji 16x WHO_AM_I gagal pada 390 kHz dan 100 kHz", "i2cStress");
      logI2cDiag(s_stressDiag);
    }
    return false;
  }
  LOG("[IMU] Address=0x%02X", (unsigned)s_sens.addr);
  LOG("[IMU] WHO_AM_I=0x%02X", (unsigned)s_sens.whoami);

  // 4-5) WHO_AM_I -> model. Alamat I2C bukan nilai WHO_AM_I.
  s_initStage = IS_MODEL;
  if (s_sens.whoami == 0x69)
  {
    s_sens.model = HM_MODEL_LSM6DS3;
    s_sens.diffHiMask = 0x0F; // DIFF_FIFO 12 bit, FIFO 8 KB
  }
  else if (s_sens.whoami == 0x6A)
  {
    s_sens.model = HM_MODEL_LSM6DS3TRC;
    s_sens.diffHiMask = 0x07; // DIFF_FIFO 11 bit, FIFO 4 KB
  }
  else
  {
    devFlagSet(HM_DF_SENSOR_UNKNOWN_ID);
    logFailBegin("WHO_AM_I tidak dikenal", "sensorInitOnce");
    LOG("[ERROR] WHO_AM_I=0x%02X (diterima: 0x69 LSM6DS3, 0x6A LSM6DS3TR-C)", (unsigned)s_sens.whoami);
    return false;
  }
  LOG("[IMU] Model=%s", modelName(s_sens.model));

  // 6) Software reset ke nilai default
  s_initStage = IS_RESET;
  if (!sensSoftReset())
  {
    devFlagSet(HM_DF_SENSOR_CONFIG_FAIL);
    return false;
  }

  // 7) Konfigurasi + readback
  s_initStage = IS_CONFIG;
  if (!sensConfigure())
  {
    devFlagSet(HM_DF_SENSOR_CONFIG_FAIL);
    return false;
  }

  // 8) FIFO dan interrupt
  s_initStage = IS_INT1;
  if (!int1AndPpiSetup(false))
  {
    devFlagSet(HM_DF_PPI_CAPTURE_FAIL);
    return false;
  }
  s_initStage = IS_FIFO;
  if (!fifoSelfTest())
    return false;
  s_initStage = IS_VERIFY;
  const VerifyRes v = sensVerify(false);
  if (v != VR_OK)
  {
    devFlagSet(HM_DF_SENSOR_CONFIG_FAIL);
    logVerifyFail("sensVerify", v);
    return false;
  }

  sensReadRegs();
#if DEBUG_MODE
  const uint8_t c1 = s_sens.regs[0], c2 = s_sens.regs[1], c3 = s_sens.regs[2]; // nilai dari readback
  static const uint8_t fsXl[4] = {2, 16, 4, 8};
  static const uint16_t fsG[4] = {250, 500, 1000, 2000};
  LOG("[IMU] Aktif (readback): accel %lu Hz +-%u g, gyro %lu Hz %u dps, BDU=%u IF_INC=%u, I2C %u kHz",
      (unsigned long)odrHz((uint8_t)(c1 >> 4)), (unsigned)fsXl[(c1 >> 2) & 3u], (unsigned long)odrHz((uint8_t)(c2 >> 4)),
      (unsigned)((c2 & 0x02u) ? 125u : fsG[(c2 >> 2) & 3u]), (unsigned)((c3 >> 6) & 1u), (unsigned)((c3 >> 2) & 1u),
      (unsigned)s_sens.i2cKhz);
#endif
  g_sensorReadyAtMs = millis() + SENSOR_SETTLE_MS;
  s_verifyI2cFails = 0;
  g_sensorOk = true;
  return true;
}

// Inisialisasi dengan percobaan terbatas. Di antara percobaan: pemulihan bus dan power-cycle VCC.
// Hanya dipanggil saat akuisisi tidak aktif (boot, setelah BLE, RESET_SESSION, pemulihan idle).
static bool sensorInitAll(bool powerCycle)
{
  bool pc = powerCycle;
  for (uint32_t attempt = 1; attempt <= SENSOR_INIT_ATTEMPTS; attempt++)
  {
    LOG("[IMU] Inisialisasi sensor: percobaan %lu/%u, power-cycle=%s", (unsigned long)attempt,
        (unsigned)SENSOR_INIT_ATTEMPTS, pc ? "ya" : "tidak");
    if (sensorInitOnce(pc))
    {
      if (attempt > 1u)
      {
        devFlagSet(HM_DF_SENSOR_REINIT);
        LOG("[WARN] Sensor siap pada percobaan %lu/%u; flag perangkat dari percobaan sebelumnya tetap tercatat",
            (unsigned long)attempt, (unsigned)SENSOR_INIT_ATTEMPTS);
      }
      return true;
    }
    if (s_sens.addr != 0u)
      sensReadRegs(); // snapshot untuk Configuration dan log
    LOG("[ERROR] Percobaan %lu/%u gagal pada tahap %s (device flags=0x%08lX)", (unsigned long)attempt,
        (unsigned)SENSOR_INIT_ATTEMPTS, stageName(s_initStage), (unsigned long)g_devFlags);
    if (s_initStage == IS_PINMAP)
      break; // salah pilih board: percobaan ulang tidak membantu
    if (attempt < SENSOR_INIT_ATTEMPTS)
    {
      logErrEnd();
      i2cBusRecover();
      pc = (USE_EXT_VCC_ENABLE != 0);
      vTaskDelay(pdMS_TO_TICKS(20));
    }
  }
  LOG("[ERROR] Sensor TIDAK siap. Perbaiki penyebab di atas lalu kirim RESET_SESSION untuk mencoba lagi.");
  logErrEnd();
  return false;
}

// ============================================================================
// HFXO: TIMER3 harus berjalan dari kristal. TinyUSB melepas HFXO saat kabel USB dicabut.
// ============================================================================
static void hfxoService()
{
  if (!g_sdEnabled)
    return;
  uint32_t running = 0;
  if (sd_clock_hfclk_is_running(&running) != NRF_SUCCESS)
    return;
  if (running)
  {
    s_hfReqPending = false;
    g_hfxoRunning = true;
    return;
  }
  g_hfxoRunning = false;
  if (!s_hfReqPending)
  {
    s_hfReqPending = true;
    LOG("[CLK] HFXO tidak berjalan (mis. USB dicabut); request ulang, akuisisi %s",
        (s_phase != ACQ_PH_IDLE) ? "aktif -> flag HFCLK_NOT_XTAL" : "tidak aktif");
    if (s_phase != ACQ_PH_IDLE)
    {
      if (g_acq.hfclkLost < 0xFFFFu)
        g_acq.hfclkLost++;
      g_acq.flags |= HM_SF_HFCLK_NOT_XTAL;
    }
  }
  (void)sd_clock_hfclk_request();
}

// ============================================================================
// Timebase: anchor dari tepi INT1, interpolasi, ring buffer
// ============================================================================
static int64_t divRound(int64_t num, int64_t den)
{ // den > 0
  return (num >= 0) ? ((num + den / 2) / den) : -((-num + den / 2) / den);
}

// Nilai t pada garis yang melewati 'base' dengan kemiringan (s1 -> s2).
static uint64_t lineEval(const Anchor &base, const Anchor &s1, const Anchor &s2, uint32_t idx)
{
  const int64_t dI = (int64_t)s2.idx - (int64_t)s1.idx;
  if (dI <= 0)
    return base.t;
  const int64_t dT = (int64_t)(s2.t - s1.t);
  const int64_t di = (int64_t)idx - (int64_t)base.idx;
  return (uint64_t)((int64_t)base.t + divRound(di * dT, dI));
}

// |dT/dI - 1e6/ODR| <= tol% dari periode nominal
static bool periodPlausible(int64_t dI, int64_t dT, int64_t tolPct)
{
  const int64_t lhs = dT * (int64_t)IMU_ODR_HZ - dI * 1000000LL;
  const int64_t lim = dI * 1000000LL * tolPct / 100;
  return (lhs <= lim) && (lhs >= -lim);
}

// Periode segmen baru dibanding estimasi garis dasar panjang (anchor pertama -> terakhir).
static bool periodConsistent(int64_t dI, int64_t dT)
{
  const int64_t bI = (int64_t)s_aLast.idx - (int64_t)s_aFirst.idx;
  const int64_t bT = (int64_t)(s_aLast.t - s_aFirst.t);
  if (bI < (int64_t)(4u * FIFO_WM_SETS) || bT <= 0)
    return true; // garis dasar belum cukup panjang
  const int64_t diff = dT * bI - bT * dI;
  const int64_t lim = bT * dI * (int64_t)ANCHOR_TIGHT_PCT / 100;
  return (diff <= lim) && (diff >= -lim);
}

static void updateRate()
{
  if (s_anchorCount < 2u)
    return;
  const uint64_t bI = (uint64_t)(s_aLast.idx - s_aFirst.idx);
  const uint64_t bT = s_aLast.t - s_aFirst.t;
  if (bI == 0 || bT == 0)
    return;
  g_acq.rateMilliHz = (uint32_t)((bI * 1000000000ULL + bT / 2u) / bT);
  g_acq.periodNs = (uint32_t)((bT * 1000ULL + bI / 2u) / bI);
}

static void anchorReject()
{
  if (g_acq.anchorsRejected < 0xFFFFu)
    g_acq.anchorsRejected++;
  g_acq.flags |= HM_SF_ANCHOR_REJECTED;
}

static bool ringPush(const ImuRecord &r)
{
  const uint32_t head = g_ringHead;
  const uint32_t acked = g_ringAcked;
  if ((uint32_t)(head - acked) >= RING_CAPACITY)
    return false; // penuh: tidak pernah menimpa
  g_ring[head & RING_MASK] = r;
  __DMB();
  g_ringHead = head + 1u;
  const uint32_t used = head + 1u - acked;
  if (used > g_acq.ringMaxUsed)
    g_acq.ringMaxUsed = (uint16_t)used;
  return true;
}

static inline void stagePush(const uint8_t *p)
{ // 12 byte little-endian: gx gy gz ax ay az
  RawSet &s = s_stage[(s_stgFirstIdx + s_stgCount) & STAGE_MASK];
  for (uint32_t k = 0; k < 6u; k++)
  {
    s.v[k] = (int16_t)((uint16_t)p[2u * k] | ((uint16_t)p[2u * k + 1u] << 8));
  }
  s_stgCount++;
}

static inline void stagePop()
{
  s_stgFirstIdx++;
  s_stgCount--;
}

// Beri timestamp sampel staging dan masukkan ke ring. final=true: sampel setelah anchor
// terakhir diekstrapolasi (hanya saat session berakhir), dan dihitung.
static PushRes processStaging(bool final)
{
  while (s_stgCount != 0u)
  {
    const uint32_t idx = s_stgFirstIdx;
    if (s_anchorCount == 0u)
    { // session belum dimulai (menunggu anchor pertama)
      if (!final)
        return PR_OK;
      s_stgFirstIdx += s_stgCount; // sampel pra-session: bukan bagian session
      s_stgCount = 0;
      return PR_OK;
    }
    if (idx < s_sessOffset)
    {
      stagePop();
      continue;
    } // sebelum seq 0

    uint64_t t = 0;
    bool extrap = false;
    if (idx == s_aLast.idx)
    {
      t = s_aLast.t; // waktu terukur langsung
    }
    else if (idx < s_aLast.idx)
    {
      t = lineEval(s_aPrev, s_aPrev, s_aLast, idx); // interpolasi antara dua anchor
    }
    else
    {
      if (!final)
        return PR_OK; // tunggu anchor berikutnya
      if (s_anchorCount < 2u)
      { // tanpa periode terukur: tidak diberi waktu karangan
        g_acq.droppedAtStop += s_stgCount;
        s_stgFirstIdx += s_stgCount;
        s_stgCount = 0;
        return PR_OK;
      }
      t = lineEval(s_aLast, s_aFirst, s_aLast, idx);
      extrap = true;
    }
    if (s_haveLastTs && t <= s_lastTsAbs)
    { // jaring pengaman monotonik (seharusnya tidak terjadi)
      t = s_lastTsAbs + 1u;
      if (g_acq.tsMonotonicFixes < 0xFFFFu)
        g_acq.tsMonotonicFixes++;
      g_acq.flags |= HM_SF_TS_MONOTONIC_FIX;
    }
    const RawSet &rs = s_stage[idx & STAGE_MASK];
    const uint64_t rel = t - s_t0;
    if (rel > 0xFFFFFFFFULL)
      g_acq.flags |= HM_SF_DURATION_WRAP;
    ImuRecord r;
    r.seq = idx - s_sessOffset;
    r.t_us = (uint32_t)rel;
    r.ax = rs.v[3];
    r.ay = rs.v[4];
    r.az = rs.v[5];
    r.gx = rs.v[0];
    r.gy = rs.v[1];
    r.gz = rs.v[2];
    if (!ringPush(r))
      return PR_RING_FULL; // sampel tetap di staging
    if (extrap)
    {
      g_acq.samplesExtrapolated++;
      g_acq.flags |= HM_SF_TS_EXTRAPOLATED;
    }
    s_lastTsAbs = t;
    s_haveLastTs = true;
    g_acq.recordsStored++;
    g_acq.lastTimestampUs = r.t_us;
    stagePop();
  }
  return PR_OK;
}

static void acqAbortStart(uint8_t result)
{
  (void)regWrite(LSM_FIFO_CTRL5, LSM_VAL_FIFO_CTRL5_OFF);
  s_stgFirstIdx += s_stgCount;
  s_stgCount = 0;
  g_acq.active = false;
  s_phase = ACQ_PH_IDLE;
  postEvt(AE_START_RESULT, result, g_acq.sessionId);
}

static void onAnchor(uint32_t idx, uint64_t t)
{
  if (s_phase == ACQ_PH_WAIT_FIRST)
  {
    // Set ke-idx ditulis antara idx*P dan (idx+1)*P setelah FIFO diaktifkan. Datasheet menulis
    // flag watermark naik "after the next write", jadi selisih satu set tetap diterima. Selisih
    // konstan seperti itu tidak mengubah timestamp relatif karena berlaku sama untuk semua anchor.
    const int64_t dt = (int64_t)(t - s_tFifoEnable);
    const int64_t idxS = (int64_t)idx;
    const int64_t lo = ((idxS - 1) * 1000000LL * (100 - ODR_TOL_PCT)) / (100LL * IMU_ODR_HZ);
    const int64_t hi = ((idxS + 1) * 1000000LL * (100 + ODR_TOL_PCT)) / (100LL * IMU_ODR_HZ) + 2000LL;
    if (dt < lo || dt > hi)
    {
      anchorReject();
      acqAbortStart(HM_RES_TIMEBASE_FAULT);
      return;
    }
    s_aFirst.idx = idx;
    s_aFirst.t = t;
    s_aPrev = s_aFirst;
    s_aLast = s_aFirst;
    s_anchorCount = 1;
    s_sessOffset = idx; // sampel anchor pertama = seq 0, t_us = 0
    s_t0 = t;
    g_acq.anchorsValid = 1;
    s_phase = ACQ_PH_RUNNING;
    postEvt(AE_START_RESULT, HM_RES_OK, g_acq.sessionId);
    return;
  }
  if (idx <= s_aLast.idx)
  {
    anchorReject();
    return;
  }
  const int64_t dI = (int64_t)idx - (int64_t)s_aLast.idx;
  const int64_t dT = (int64_t)(t - s_aLast.t);
  if (dT <= 0 || !periodPlausible(dI, dT, ODR_TOL_PCT) || !periodConsistent(dI, dT))
  {
    anchorReject();
    if (++s_consecReject >= ANCHOR_MAX_CONSEC_REJECT)
      acqFault(HM_STOP_TIMEBASE_FAULT, HM_SF_TIMEBASE_FAULT, true);
    return;
  }
  s_consecReject = 0;
  s_aPrev = s_aLast;
  s_aLast.idx = idx;
  s_aLast.t = t;
  s_anchorCount++;
  g_acq.anchorsValid++;
  updateRate();
  if (s_phase == ACQ_PH_STOP_WAIT && !s_stopBoundarySet)
  { // batas akhir STOP = sampel anchor ini
    s_stopBoundaryIdx = idx;
    s_stopBoundarySet = true;
  }
}

static void acqFinish(uint8_t reason, uint32_t flags, uint32_t knownFifoLeft)
{
  (void)regWrite(LSM_FIFO_CTRL5, LSM_VAL_FIFO_CTRL5_OFF); // hentikan pengisian FIFO
  g_acq.flags |= flags;
  if (processStaging(true) != PR_OK)
  {
    g_acq.flags |= HM_SF_RING_OVERFLOW;
    if (reason == HM_STOP_COMMAND)
      reason = HM_STOP_RING_FULL;
  }
  if (s_stgCount != 0u)
  { // tidak muat di ring: dibuang, jumlahnya diketahui
    g_acq.droppedAtStop += s_stgCount;
    s_stgFirstIdx += s_stgCount;
    s_stgCount = 0;
  }
  g_acq.droppedAtStop += knownFifoLeft;
  if (reason != HM_STOP_COMMAND)
    g_acq.flags |= HM_SF_INCOMPLETE;
  g_acq.stopReason = reason;
  updateRate();
  g_acq.active = false;
  s_phase = ACQ_PH_IDLE;
  postEvt(AE_SESSION_ENDED, reason, g_acq.recordsStored);
}

static void acqFault(uint8_t reason, uint32_t flags, bool sensorLevel)
{
  s_initStage = IS_RUNTIME;
  if (logErrActive())
    LOG("[ERROR] Akuisisi/sensor fault (acqFault)"); // lanjutkan blok pemanggil
  else
    logFailBegin("Akuisisi/sensor fault", "acqFault");
  LOG("[ERROR] StopReason=%u SessionFlags=0x%08lX SensorLevel=%u Phase=%u Records=%lu",
      (unsigned)reason, (unsigned long)(g_acq.flags | flags), (unsigned)sensorLevel, (unsigned)s_phase,
      (unsigned long)g_acq.recordsStored);
  if (reason == HM_STOP_I2C_ERROR)
    logI2cDiag(s_i2cLast);
  if (sensorLevel)
    LOG("[ERROR] Sensor ditandai tidak siap; inisialisasi ulang otomatis setelah akuisisi berhenti");
  logErrEnd();
  if (s_phase == ACQ_PH_WAIT_FIRST)
  {
    acqAbortStart((reason == HM_STOP_TIMEBASE_FAULT) ? HM_RES_TIMEBASE_FAULT : HM_RES_SENSOR_ERROR);
  }
  else if (s_phase != ACQ_PH_IDLE)
  {
    acqFinish(reason, flags, 0u);
  }
  if (sensorLevel)
  {
    devFlagSet(HM_DF_SENSOR_RUNTIME_FAULT);
    g_sensorOk = false;
    s_recoverPending = true; // satu kali inisialisasi ulang otomatis saat idle
    postEvt(AE_SENSOR_STATE, 0, reason);
  }
}

// Baca FIFO setelah tepi INT1 (atau fallback polling). Lihat BLE_CONTRACT.md bagian timestamp.
static void acqDrain()
{
  const uint64_t tStart = acqNow64();

  // 1) Anchor. Antara dua pembacaan FIFO hanya mungkin ada satu tepi naik, dan tepi itu terjadi
  //    tepat saat set ke-(idxAfterPrevDrain + WM - 1) ditulis. Tepi yang terjadi selama pembacaan
  //    sebelumnya (capture <= tPrevDrainEnd) ambigu sehingga diabaikan.
  const uint32_t cap = HM_TMR->CC[HM_TMR_CC_INT1];
  if (cap != s_lastCap)
  {
    s_lastCap = cap;
    const uint64_t capT = acqExtend(cap, tStart);
    if (capT > s_tPrevDrainEnd)
    {
      onAnchor(s_idxAfterPrevDrain + FIFO_WM_SETS - 1u, capT);
      if (s_phase == ACQ_PH_IDLE)
        return;
    }
  }

  // 2) Baca set lengkap dari FIFO
  uint32_t setsRead = 0, knownLeft = 0;
  for (uint32_t iter = 0; iter < 8u; iter++)
  {
    FifoStatus st;
    if (fifoReadStatusRetry(&st) != HM_I2C_OK)
    {
      acqFault(HM_STOP_I2C_ERROR, HM_SF_I2C_ERROR | HM_SF_LOSS_UNMEASURED, true);
      return;
    }
    if (st.overrun)
    {
      if (g_acq.fifoOverruns < 0xFFFFu)
        g_acq.fifoOverruns++;
      acqFault(HM_STOP_FIFO_OVERRUN, HM_SF_FIFO_OVERRUN | HM_SF_LOSS_UNMEASURED, false);
      return;
    }
    const uint32_t avail = st.words / 6u;
    if (avail == 0u)
    {
      knownLeft = 0;
      break;
    }
    if (st.pattern != 0u)
    { // posisi baca tidak di awal set gx
      acqFault(HM_STOP_FIFO_PATTERN, HM_SF_FIFO_PATTERN | HM_SF_LOSS_UNMEASURED, true);
      return;
    }
    uint32_t n = avail;
    if (s_phase == ACQ_PH_STOP_WAIT && s_stopBoundarySet)
      n = hmMinU32(n, (s_stopBoundaryIdx + 1u) - s_fifoIdxNext);
    n = hmMinU32(n, MAX_BURST_SETS);
    n = hmMinU32(n, STAGE_CAPACITY - s_stgCount);
    if (n == 0u)
    {
      knownLeft = avail;
      break;
    }
    if (fifoReadSets(n) != HM_I2C_OK)
    {
      acqNoteI2cError();
      acqFault(HM_STOP_I2C_ERROR, HM_SF_I2C_ERROR | HM_SF_I2C_DATA_LOSS | HM_SF_LOSS_UNMEASURED, true);
      return;
    }
    for (uint32_t k = 0; k < n; k++)
      stagePush(&s_fifoBuf[k * 12u]);
    s_fifoIdxNext += n;
    setsRead += n;
    knownLeft = avail - n;
    if (s_phase == ACQ_PH_STOP_WAIT && s_stopBoundarySet && s_fifoIdxNext > s_stopBoundaryIdx)
      break;
    if (knownLeft < FIFO_WM_SETS)
      break; // level di bawah watermark: tepi berikutnya valid
  }
  s_tPrevDrainEnd = acqNow64();
  s_idxAfterPrevDrain = s_fifoIdxNext;
  if (setsRead != 0u)
    s_tLastNewData = s_tPrevDrainEnd;

  // 3) Timestamp dan ring buffer
  if (processStaging(false) != PR_OK)
  {
    if (g_acq.ringOverflows < 0xFFFFu)
      g_acq.ringOverflows++;
    acqFinish(HM_STOP_RING_FULL, HM_SF_RING_OVERFLOW, knownLeft);
    return;
  }
  if (setsRead != 0u)
    wakeLoop();

  // 4) Batas akhir STOP tercapai
  if (s_phase == ACQ_PH_STOP_WAIT &&
      (s_stopForceNow || (s_stopBoundarySet && s_fifoIdxNext > s_stopBoundaryIdx)))
  {
    acqFinish(HM_STOP_COMMAND, 0u, 0u);
    return;
  }

  // 5) Anchor tidak datang terlalu lama: timestamp tidak dapat diverifikasi
  if ((s_phase == ACQ_PH_RUNNING || s_phase == ACQ_PH_STOP_WAIT) && s_stgCount >= STAGE_FAULT_LIMIT)
  {
    acqFault(HM_STOP_TIMEBASE_FAULT, HM_SF_TIMEBASE_FAULT, true);
  }
}

static void acqCheckMissedInt()
{
  FifoStatus st;
  if (fifoReadStatus(&st) != HM_I2C_OK)
  {
    acqNoteI2cError();
    return;
  }
  if (st.overrun || (st.words / 6u) >= FIFO_WM_SETS)
  {
    if (g_acq.fallbackDrains < 0xFFFFu)
      g_acq.fallbackDrains++;
    g_acq.flags |= HM_SF_INT1_MISSED;
    acqDrain();
  }
}

static void acqStart()
{
  if (s_phase != ACQ_PH_IDLE)
  {
    postEvt(AE_START_RESULT, HM_RES_INTERNAL_ERROR, 0);
    return;
  }
  if (!g_sensorOk)
  {
    postEvt(AE_START_RESULT, HM_RES_SENSOR_ERROR, 0);
    return;
  }

  memset(&g_acq, 0, sizeof(g_acq));
  g_acq.sessionId = g_reqSessionId;
  g_acq.active = true;
  s_anchorCount = 0;
  s_consecReject = 0;
  s_sessOffset = 0;
  s_haveLastTs = false;
  s_lastTsAbs = 0;
  s_t0 = 0;
  s_stgFirstIdx = 0;
  s_stgCount = 0;
  s_fifoIdxNext = 0;
  s_idxAfterPrevDrain = 0;
  s_stopBoundarySet = false;
  s_stopForceNow = false;
  s_stopBoundaryIdx = 0;

  if (g_sdEnabled)
  { // HFXO harus berjalan sebelum timestamp pertama
    uint32_t run = 0;
    (void)sd_clock_hfclk_is_running(&run);
    for (uint32_t i = 0; i < 5u && !run; i++)
    {
      (void)sd_clock_hfclk_request();
      vTaskDelay(1);
      (void)sd_clock_hfclk_is_running(&run);
    }
    if (!run)
    {
      g_acq.flags |= HM_SF_HFCLK_NOT_XTAL;
      g_acq.hfclkLost = 1;
    }
  }

  s_lastCap = HM_TMR->CC[HM_TMR_CC_INT1];
  if (!fifoWriteMode(true))
  { // FIFO lama sudah kosong (bypass); mulai continuous
    LOG("[ERROR] START gagal: FIFO_CTRL5 tidak dapat diubah ke continuous");
    logErrEnd();
    acqNoteI2cError();
    g_acq.active = false;
    postEvt(AE_START_RESULT, HM_RES_SENSOR_ERROR, g_acq.sessionId);
    return;
  }
  s_tFifoEnable = acqNow64();
  s_tPrevDrainEnd = s_tFifoEnable;
  s_tLastNewData = s_tFifoEnable;
  s_phase = ACQ_PH_WAIT_FIRST;
}

static void acqStopRequest(uint64_t now)
{
  if (s_phase != ACQ_PH_RUNNING)
    return;
  s_phase = ACQ_PH_STOP_WAIT;
  s_tStopReq = now;
  s_stopBoundarySet = false;
  s_stopForceNow = false;
}

static void acqTimeouts(uint64_t now)
{
  if (s_phase == ACQ_PH_WAIT_FIRST)
  {
    if (now - s_tFifoEnable > (uint64_t)START_ANCHOR_TIMEOUT_MS * 1000ULL)
    {
      devFlagSet(HM_DF_INT1_NO_EDGE);
      acqFault(HM_STOP_TIMEBASE_FAULT, HM_SF_TIMEBASE_FAULT, true);
    }
    return;
  }
  if (s_phase == ACQ_PH_STOP_WAIT && !s_stopBoundarySet &&
      now - s_tStopReq > (uint64_t)STOP_ANCHOR_TIMEOUT_MS * 1000ULL)
  {
    s_stopForceNow = true; // baca sisa FIFO lalu akhiri; ekor diekstrapolasi
    acqDrain();
    return;
  }
  if ((s_phase == ACQ_PH_RUNNING || s_phase == ACQ_PH_STOP_WAIT) &&
      now - s_tLastNewData > (uint64_t)STALL_TIMEOUT_MS * 1000ULL)
  {
    acqFault(HM_STOP_SENSOR_STALL, HM_SF_SENSOR_STALL | HM_SF_LOSS_UNMEASURED, true);
  }
}

static void periodicVerify()
{
  if (!g_sensorOk)
    return;
  const uint32_t ms = millis();
  if ((uint32_t)(ms - s_lastVerifyMs) < VERIFY_PERIOD_MS)
    return;
  s_lastVerifyMs = ms;
  const VerifyRes v = sensVerify(s_phase != ACQ_PH_IDLE);
  if (v == VR_OK)
  {
    s_verifyI2cFails = 0;
    return;
  }
  s_initStage = IS_RUNTIME;
  if (v == VR_I2C)
  {
    acqNoteI2cError();
    if (++s_verifyI2cFails < 3u)
    {
      LOG("[WARN] Verifikasi periodik: I2C gagal (%lu/3) pada %s: %s", (unsigned long)s_verifyI2cFails,
          s_vfy.name, i2cStName(s_vfyDiag.status));
      return;
    }
    logVerifyFail("periodicVerify", v);
    acqFault(HM_STOP_I2C_ERROR, HM_SF_I2C_ERROR | HM_SF_LOSS_UNMEASURED, true);
    return;
  }
  logVerifyFail("periodicVerify", v);
  LOG("[ERROR] Register sensor berubah saat runtime: kemungkinan sensor reset/brownout (mis. P0.13 = LED_BUILTIN ditarik LOW)");
  devFlagSet(HM_DF_SENSOR_CONFIG_LOST); // register berubah: sensor kemungkinan reset/brownout
  acqFault(HM_STOP_SENSOR_RESET, HM_SF_SENSOR_RESET | HM_SF_LOSS_UNMEASURED, true);
}

// Verifikasi setelah Bluefruit.begin(): bond_init() dapat menulis flash, dan modul flash core
// menyalakan LED_BUILTIN (= P0.13 di variant pca10056) selama penulisan sehingga VCC sensor bisa padam.
// Selain register, kanal PPI dipasang ulang lewat API SoftDevice lalu INT1 + capture TIMER3 diuji
// ulang dengan data FIFO nyata, karena kanal awal dipasang sebelum SoftDevice aktif.
static void postBleVerify()
{
  if (!g_sensorOk)
  {
    LOG("[IMU] Post-BLE verification dilewati: sensor belum siap");
    return;
  }
  s_initStage = IS_POSTBLE;
  const VerifyRes v = sensVerify(false);
  if (v == VR_OK)
  {
    if (int1AndPpiSetup(true) && fifoSelfTest())
    {
      const VerifyRes v2 = sensVerify(false);
      if (v2 == VR_OK)
      {
        sensReadRegs();
        LOG("[IMU] Post-BLE verification OK");
        return;
      }
      logVerifyFail("postBleVerify", v2);
    }
  }
  else
  {
    logVerifyFail("postBleVerify", v);
  }
  LOG("[ERROR] Post-BLE verification gagal; sensor dikonfigurasi ulang");
  logErrEnd();
  devFlagSet(HM_DF_POST_BLE_RECONFIG);
  g_sensorOk = false;
  vTaskDelay(pdMS_TO_TICKS(50));
  if (sensorInitAll(false))
    LOG("[IMU] Post-BLE verification OK (setelah konfigurasi ulang)");
}

static void acqTask(void *arg)
{
  (void)arg;
  for (;;)
  {
    uint32_t bits = 0;
    (void)xTaskNotifyWait(0, 0xFFFFFFFFUL, &bits, pdMS_TO_TICKS(ACQ_POLL_MS));
    const uint64_t now = acqNow64();
    hfxoService();

    if (bits & NB_REQ_INIT)
    {
      const bool ok = sensorInitAll(true);
      s_lastVerifyMs = millis();
      postEvt(AE_INIT_DONE, ok ? 1 : 0, 0);
    }
    if (bits & NB_REQ_VERIFY)
    {
      postBleVerify();
      s_lastVerifyMs = millis();
      postEvt(AE_VERIFY_DONE, g_sensorOk ? 1 : 0, 0);
    }
    if (bits & NB_REQ_REINIT)
    {
      bool ok = false;
      if (s_phase == ACQ_PH_IDLE)
      {
        LOG("[IMU] Inisialisasi ulang diminta (RESET_SESSION dari state ERROR), power-cycle VCC");
        ok = sensorInitAll(true);
        devFlagSet(HM_DF_SENSOR_REINIT);
        s_recoverPending = false;
        s_lastVerifyMs = millis();
      }
      else
      {
        LOG("[WARN] Inisialisasi ulang ditolak: akuisisi masih aktif");
      }
      postEvt(AE_REINIT_DONE, ok ? 1 : 0, 0);
    }
    if (bits & NB_REQ_START)
      acqStart();
    if (bits & NB_REQ_STOP)
      acqStopRequest(now);

    if (s_phase != ACQ_PH_IDLE)
    {
      if (bits & NB_INT1)
      {
        acqDrain();
      }
      else
      {
        const uint64_t t = acqNow64(); // segar: acqStart() di atas bisa memajukan tPrevDrainEnd
        if (t > s_tPrevDrainEnd && (t - s_tPrevDrainEnd) > (uint64_t)MISSED_INT_MS * 1000ULL)
          acqCheckMissedInt();
      }
      if (s_phase != ACQ_PH_IDLE)
        acqTimeouts(acqNow64());
    }

    periodicVerify();

    if (s_recoverPending && s_phase == ACQ_PH_IDLE)
    {
      s_recoverPending = false;
      LOG("[IMU] Pemulihan otomatis sensor (akuisisi sudah berhenti), power-cycle VCC");
      const bool ok = sensorInitAll(true);
      devFlagSet(HM_DF_SENSOR_REINIT);
      s_lastVerifyMs = millis();
      postEvt(AE_SENSOR_STATE, ok ? 1 : 0, 0);
    }
  }
}

// ============================================================================
// BLE: callback dari task BLE Bluefruit (harus singkat, tanpa blocking)
// ============================================================================
static inline uint16_t clampMtu(uint16_t m)
{
  if (m > BLE_MTU_MAX)
    m = BLE_MTU_MAX;
  if (m < BLE_GATT_ATT_MTU_DEFAULT)
    m = BLE_GATT_ATT_MTU_DEFAULT;
  return m;
}

static void bleEventCb(ble_evt_t *evt)
{
  switch (evt->header.evt_id)
  {
  case BLE_GAP_EVT_CONNECTED:
    if (evt->evt.gap_evt.params.connected.role == BLE_GAP_ROLE_PERIPH)
    {
      g_cccdData = 0;
      g_cccdStatus = 0;
      g_cccdSummary = 0;
      g_mtu = BLE_GATT_ATT_MTU_DEFAULT;
      g_connInterval = evt->evt.gap_evt.params.connected.conn_params.max_conn_interval;
      g_phy2M = 0;
      g_dleOctets = 27;
      g_connHandle = evt->evt.gap_evt.conn_handle;
      g_connectCount = g_connectCount + 1u;
      wakeLoop();
    }
    break;
  case BLE_GAP_EVT_DISCONNECTED:
    if (evt->evt.gap_evt.conn_handle == g_connHandle)
    {
      g_lastDiscReason = evt->evt.gap_evt.params.disconnected.reason;
      g_connHandle = BLE_CONN_HANDLE_INVALID;
      g_discCount = g_discCount + 1u;
      wakeLoop();
    }
    break;
  case BLE_GAP_EVT_CONN_PARAM_UPDATE:
    if (evt->evt.gap_evt.conn_handle == g_connHandle)
    {
      g_connInterval = evt->evt.gap_evt.params.conn_param_update.conn_params.max_conn_interval;
    }
    break;
  case BLE_GAP_EVT_PHY_UPDATE:
    if (evt->evt.gap_evt.conn_handle == g_connHandle &&
        evt->evt.gap_evt.params.phy_update.status == BLE_HCI_STATUS_CODE_SUCCESS)
    {
      g_phy2M = (evt->evt.gap_evt.params.phy_update.tx_phy == BLE_GAP_PHY_2MBPS) ? 1 : 0;
    }
    break;
  case BLE_GAP_EVT_DATA_LENGTH_UPDATE:
    if (evt->evt.gap_evt.conn_handle == g_connHandle)
    {
      g_dleOctets = evt->evt.gap_evt.params.data_length_update.effective_params.max_tx_octets;
    }
    break;
  case BLE_GATTS_EVT_EXCHANGE_MTU_REQUEST: // PC memulai: MTU = min(client, 247)
    if (evt->evt.gatts_evt.conn_handle == g_connHandle)
    {
      g_mtu = clampMtu(evt->evt.gatts_evt.params.exchange_mtu_request.client_rx_mtu);
      wakeLoop();
    }
    break;
  case BLE_GATTC_EVT_EXCHANGE_MTU_RSP: // perangkat memulai: MTU = min(server, 247)
    if (evt->evt.gattc_evt.conn_handle == g_connHandle &&
        evt->evt.gattc_evt.gatt_status == BLE_GATT_STATUS_SUCCESS)
    {
      g_mtu = clampMtu(evt->evt.gattc_evt.params.exchange_mtu_rsp.server_rx_mtu);
      wakeLoop();
    }
    break;
  case BLE_GATTS_EVT_HVN_TX_COMPLETE: // notifikasi di-ACK link layer, buffer dilepas
    if (evt->evt.gatts_evt.conn_handle == g_connHandle)
    {
      (void)__atomic_fetch_add(&g_hvnDone, (uint32_t)evt->evt.gatts_evt.params.hvn_tx_complete.count, __ATOMIC_RELAXED);
      wakeLoop();
    }
    break;
  case BLE_GATTS_EVT_HVC: // konfirmasi indikasi dari PC
    if (evt->evt.gatts_evt.conn_handle == g_connHandle)
    {
      g_hvcCount = g_hvcCount + 1u;
      wakeLoop();
    }
    break;
  case BLE_GATTS_EVT_TIMEOUT:
    if (evt->evt.gatts_evt.conn_handle == g_connHandle)
    {
      g_gattsTimeout = 1;
      wakeLoop();
    }
    break;
  default:
    break;
  }
}

static void onCccdWrite(uint16_t conn_hdl, BLECharacteristic *chr, uint16_t value)
{
  if (conn_hdl != g_connHandle)
    return;
  if (chr == &g_chrData)
    g_cccdData = value;
  else if (chr == &g_chrStatus)
    g_cccdStatus = value;
  else if (chr == &g_chrSummary)
    g_cccdSummary = value;
  wakeLoop();
}

static void onControlWrite(uint16_t conn_hdl, BLECharacteristic *chr, uint8_t *data, uint16_t len)
{
  (void)conn_hdl;
  (void)chr;
  CmdMsg m;
  m.len = (len > CMD_MAX_LEN) ? (uint16_t)(CMD_MAX_LEN + 1u) : len;
  memcpy(m.data, data, (len > CMD_MAX_LEN) ? CMD_MAX_LEN : len);
  if (xQueueSend(g_qCmd, &m, 0) != pdTRUE)
    devFlagSet(HM_DF_CMD_DROPPED);
  wakeLoop();
}

static bool bleInit()
{
  Bluefruit.configPrphBandwidth(BANDWIDTH_MAX); // MTU 247, event length 100, antrean HVN 3
  Bluefruit.autoConnLed(false);                 // LED koneksi (P0.14) tidak dipakai
  s_bleStep = "Bluefruit.begin";
  if (!Bluefruit.begin(1, 0))
    return false;
  g_sdEnabled = true;
  Bluefruit.autoConnLed(false);
  Bluefruit.setTxPower(BLE_TX_POWER_DBM);
  Bluefruit.setName(BLE_DEVICE_NAME);
  Bluefruit.setEventCallback(bleEventCb);
  Bluefruit.Periph.setConnInterval(BLE_CONN_MIN_INTERVAL, BLE_CONN_MAX_INTERVAL);

  s_bleStep = "service";
  if (g_svc.begin() != ERROR_NONE)
    return false;

  g_chrData.setProperties(CHR_PROPS_NOTIFY);
  g_chrData.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  g_chrData.setMaxLen(HM_DATA_MAX_PAYLOAD);
  g_chrData.setCccdWriteCallback(onCccdWrite, false);
  s_bleStep = "Data characteristic";
  if (g_chrData.begin() != ERROR_NONE)
    return false;

  g_chrControl.setProperties(CHR_PROPS_WRITE); // write with response
  g_chrControl.setPermission(SECMODE_NO_ACCESS, SECMODE_OPEN);
  g_chrControl.setMaxLen(CMD_MAX_LEN);
  g_chrControl.setWriteCallback(onControlWrite, false);
  s_bleStep = "Control characteristic";
  if (g_chrControl.begin() != ERROR_NONE)
    return false;

  g_chrStatus.setProperties(CHR_PROPS_READ | CHR_PROPS_INDICATE);
  g_chrStatus.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  g_chrStatus.setFixedLen(sizeof(StatusMsg));
  g_chrStatus.setCccdWriteCallback(onCccdWrite, false);
  s_bleStep = "Status characteristic";
  if (g_chrStatus.begin() != ERROR_NONE)
    return false;

  g_chrConfig.setProperties(CHR_PROPS_READ);
  g_chrConfig.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  g_chrConfig.setFixedLen(sizeof(ConfigMsg));
  s_bleStep = "Configuration characteristic";
  if (g_chrConfig.begin() != ERROR_NONE)
    return false;

  g_chrSummary.setProperties(CHR_PROPS_READ | CHR_PROPS_INDICATE);
  g_chrSummary.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  g_chrSummary.setFixedLen(sizeof(SummaryMsg));
  g_chrSummary.setCccdWriteCallback(onCccdWrite, false);
  s_bleStep = "Summary characteristic";
  if (g_chrSummary.begin() != ERROR_NONE)
    return false;

  g_hData = g_chrData.handles().value_handle;
  g_hStatus = g_chrStatus.handles().value_handle;
  g_hSummary = g_chrSummary.handles().value_handle;

  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(g_svc);
  Bluefruit.ScanResponse.addName();
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(ADV_FAST_INTERVAL, ADV_SLOW_INTERVAL);
  Bluefruit.Advertising.setFastTimeout(ADV_FAST_TIMEOUT_S);
  return true;
}

// ============================================================================
// Loop: transmisi data
// ============================================================================
static inline uint8_t rpnForMtu(uint16_t mtu)
{
  uint32_t n = (uint32_t)(mtu - 3u) / HM_RECORD_SIZE;
  if (n > HM_MAX_RPN)
    n = HM_MAX_RPN;
  if (n == 0u)
    n = 1u;
  return (uint8_t)n;
}

static void applyHvnCompletions()
{
  uint32_t k = __atomic_exchange_n(&g_hvnDone, 0u, __ATOMIC_ACQ_REL);
  uint32_t acked = 0;
  while (k != 0u && s_inflCount != 0u)
  {
    acked += s_infl[s_inflTail];
    s_inflTail = (s_inflTail + 1u) % INFLIGHT_CAPACITY;
    s_inflCount--;
    k--;
  }
  if (acked != 0u)
  {
    __DMB(); // slot ring selesai dipakai sebelum dilepas
    g_ringAcked = g_ringAcked + acked;
    s_tx.acked += acked;
  }
}

// Dipanggil setelah koneksi putus: semua HVN_TX_COMPLETE koneksi lama sudah tercatat sebelum
// event DISCONNECTED, jadi sisa in-flight pasti belum dikonfirmasi dan dikirim ulang nanti.
static void txRewindAfterDisconnect()
{
  applyHvnCompletions();
  s_inflCount = 0;
  s_inflHead = 0;
  s_inflTail = 0;
  s_ringSent = g_ringAcked;
  s_pendingSinceMs = 0;
}

static void txService(uint32_t nowMs)
{
  applyHvnCompletions();
  if (!s_linkUp || !(g_cccdData & BLE_GATT_HVX_NOTIFICATION))
    return;
  const uint32_t head = g_ringHead;
  __DMB();
  const bool flushNow = (s_sess == SESS_STOPPING || s_sess == SESS_DRAINING);
  const uint32_t rpn = rpnForMtu(g_mtu);

  while (s_inflCount < INFLIGHT_CAPACITY)
  {
    const uint32_t avail = head - s_ringSent;
    if (avail == 0u)
    {
      s_pendingSinceMs = 0;
      break;
    }
    const uint32_t n = hmMinU32(avail, rpn);
    if (n < rpn && !flushNow)
    { // batch belum penuh: tunggu sampai timeout
      if (s_pendingSinceMs == 0u)
      {
        s_pendingSinceMs = nowMs | 1u;
        break;
      }
      if ((uint32_t)(nowMs - s_pendingSinceMs) < BATCH_TIMEOUT_MS)
        break;
    }
    const uint32_t start = s_ringSent & RING_MASK;
    const uint32_t first = hmMinU32(n, RING_CAPACITY - start);
    memcpy(s_txBuf, &g_ring[start], first * HM_RECORD_SIZE);
    if (n > first)
      memcpy(s_txBuf + first * HM_RECORD_SIZE, &g_ring[0], (n - first) * HM_RECORD_SIZE);

    uint16_t len = (uint16_t)(n * HM_RECORD_SIZE);
    ble_gatts_hvx_params_t hvx;
    memset(&hvx, 0, sizeof(hvx));
    hvx.handle = g_hData;
    hvx.type = BLE_GATT_HVX_NOTIFICATION;
    hvx.offset = 0;
    hvx.p_len = &len;
    hvx.p_data = s_txBuf; // SoftDevice menyalin data ke antreannya
    const uint32_t err = sd_ble_gatts_hvx(s_conn, &hvx);
    if (err == NRF_SUCCESS)
    {
      s_infl[s_inflHead] = (uint8_t)n;
      s_inflHead = (s_inflHead + 1u) % INFLIGHT_CAPACITY;
      s_inflCount++;
      const uint32_t end = s_ringSent + n;
      const uint32_t fresh = ((int32_t)(end - s_ringSubmitHigh) > 0) ? (end - s_ringSubmitHigh) : 0u;
      if (fresh != 0u)
        s_ringSubmitHigh = end;
      s_tx.submittedUnique += fresh;
      if (n > fresh)
      {
        s_tx.resubmitted += n - fresh;
        s_tx.flags |= HM_SF_RESUBMITTED;
      }
      s_ringSent = end;
      s_pendingSinceMs = 0;
      continue;
    }
    if (err == NRF_ERROR_RESOURCES)
      break; // antrean SoftDevice penuh: tunggu HVN_TX_COMPLETE
    if (err == NRF_ERROR_INVALID_STATE || err == NRF_ERROR_BUSY ||
        err == BLE_ERROR_GATTS_SYS_ATTR_MISSING || err == BLE_ERROR_INVALID_CONN_HANDLE)
      break; // sementara
    if (s_tx.submitFailures < 0xFFFFu)
      s_tx.submitFailures++; // data tetap di ring, dicoba lagi
    s_tx.flags |= HM_SF_BLE_SUBMIT_FAIL;
    if (err == NRF_ERROR_DATA_SIZE)
      g_mtu = BLE_GATT_ATT_MTU_DEFAULT;
    break;
  }
}

// ============================================================================
// Loop: Status, Summary, Configuration
// ============================================================================
static bool sessLive()
{
  return s_sess == SESS_STARTING || s_sess == SESS_RECORDING || s_sess == SESS_STOPPING || s_sess == SESS_DRAINING;
}

static bool startConditionsOk(uint32_t nowMs)
{
  return g_sensorOk && s_linkUp && s_sess == SESS_IDLE &&
         (g_cccdData & BLE_GATT_HVX_NOTIFICATION) && (g_cccdStatus & BLE_GATT_HVX_INDICATION) &&
         (int32_t)(nowMs - g_sensorReadyAtMs) >= 0;
}

static uint8_t deriveState()
{
  if (!g_initDone)
    return HM_ST_INITIALIZING;
  switch (s_sess)
  {
  case SESS_STARTING:
  case SESS_RECORDING:
    return HM_ST_RECORDING;
  case SESS_STOPPING:
  case SESS_DRAINING:
    return HM_ST_DRAINING;
  case SESS_FINISHED:
    return HM_ST_SESSION_FINISHED;
  default:
    break;
  }
  if (!g_sensorOk || !g_bleOk)
    return HM_ST_ERROR;
  if (!s_linkUp)
    return HM_ST_ADVERTISING;
  if (startConditionsOk(millis()))
    return HM_ST_READY;
  return HM_ST_CONNECTED;
}

static uint8_t linkFlags()
{
  uint8_t f = 0;
  if (s_linkUp)
  {
    f |= HM_LF_CONNECTED;
    if (g_cccdData & BLE_GATT_HVX_NOTIFICATION)
      f |= HM_LF_DATA_NOTIFY;
    if (g_cccdStatus & BLE_GATT_HVX_INDICATION)
      f |= HM_LF_STATUS_INDICATE;
    if (g_cccdSummary & BLE_GATT_HVX_INDICATION)
      f |= HM_LF_SUMMARY_INDICATE;
    if (g_phy2M)
      f |= HM_LF_PHY_2M;
    if (g_dleOctets > 27u)
      f |= HM_LF_DLE;
  }
  if (g_hfxoRunning)
    f |= HM_LF_HFXO_RUNNING;
  return f;
}

static void buildStatus(uint8_t reason)
{
  StatusMsg &m = s_statusBuf;
  memset(&m, 0, sizeof(m));
  const uint32_t head = g_ringHead, acked = g_ringAcked;
  s_statusUpd++;
  m.version = PROTO_VERSION;
  m.reason = reason;
  m.state = deriveState();
  m.lastCmd = s_lastCmd;
  m.lastResult = s_lastResult;
  m.cmdCounter = s_cmdCounter;
  m.updateCounter = s_statusUpd;
  m.sessionId = g_acq.sessionId;
  m.sessionFlags = g_acq.flags | s_tx.flags;
  m.deviceFlags = g_devFlags;
  m.recordsAcquired = g_acq.recordsStored;
  m.recordsSubmitted = s_tx.submittedUnique;
  m.recordsAcked = s_tx.acked;
  m.ringUsed = (uint16_t)(head - acked);
  m.ringMaxUsed = g_acq.ringMaxUsed;
  m.attMtu = s_linkUp ? g_mtu : 0;
  m.recordsPerNotif = s_linkUp ? rpnForMtu(g_mtu) : 0;
  m.linkFlags = linkFlags();
  m.connInterval = s_linkUp ? g_connInterval : 0;
  m.stopReason = g_acq.stopReason;
  m.sensorId = s_sens.whoami;
  m.uptimeMs = millis();
  m.lastTimestampUs = g_acq.lastTimestampUs;
  m.disconnects = s_tx.disconnects;
  m.updateCounterTail = s_statusUpd;
}

static void buildSummary(bool final)
{
  SummaryMsg &m = s_summaryBuf;
  memset(&m, 0, sizeof(m));
  s_summaryUpd++;
  const uint32_t flags = g_acq.flags | s_tx.flags;
  const uint32_t n = g_acq.recordsStored;
  m.version = PROTO_VERSION;
  m.flags = (uint8_t)((final ? HM_SUMF_FINAL : 0) | (sessLive() ? HM_SUMF_ACTIVE : 0) | (n ? HM_SUMF_HAS_DATA : 0));
  if (final && n != 0u && s_tx.acked == n && g_acq.stopReason == HM_STOP_COMMAND && (flags & HM_SF_LOSS_MASK) == 0u)
  {
    m.flags |= HM_SUMF_FW_COMPLETE;
  }
  m.stopReason = g_acq.stopReason;
  m.sensorId = s_sens.whoami;
  m.updateCounter = s_summaryUpd;
  m.sessionId = g_acq.sessionId;
  m.sessionFlags = flags;
  m.recordsAcquired = n;
  m.firstSeq = 0;
  m.lastSeq = n ? (n - 1u) : 0xFFFFFFFFUL;
  m.recordsSubmitted = s_tx.submittedUnique;
  m.recordsAcked = s_tx.acked;
  m.recordsResubmitted = s_tx.resubmitted;
  m.lastTimestampUs = g_acq.lastTimestampUs;
  m.measuredRateMilliHz = g_acq.rateMilliHz;
  m.measuredPeriodNs = g_acq.periodNs;
  m.anchorsValid = g_acq.anchorsValid;
  m.anchorsRejected = g_acq.anchorsRejected;
  m.tsMonotonicFixes = g_acq.tsMonotonicFixes;
  m.samplesExtrapolated = g_acq.samplesExtrapolated;
  m.fifoOverruns = g_acq.fifoOverruns;
  m.ringOverflows = g_acq.ringOverflows;
  m.i2cErrors = g_acq.i2cErrors;
  m.bleSubmitFailures = s_tx.submitFailures;
  m.disconnects = s_tx.disconnects;
  m.ringMaxUsed = g_acq.ringMaxUsed;
  m.samplesDroppedAtStop = g_acq.droppedAtStop;
  m.fallbackDrains = g_acq.fallbackDrains;
  m.hfclkLost = g_acq.hfclkLost;
  m.updateCounterTail = s_summaryUpd;
}

static void writeStatusValue(uint32_t nowMs)
{
  (void)g_chrStatus.write(&s_statusBuf, sizeof(s_statusBuf));
  s_lastStatusRefreshMs = nowMs;
}

static void writeSummaryValue(uint32_t nowMs)
{
  (void)g_chrSummary.write(&s_summaryBuf, sizeof(s_summaryBuf));
  s_lastSummaryRefreshMs = nowMs;
}

static void publishConfig()
{
  if (!g_bleOk)
    return;
  ConfigMsg &c = s_configBuf;
  memset(&c, 0, sizeof(c));
  c.version = PROTO_VERSION;
  c.sensorId = s_sens.whoami;
  c.sensorModel = s_sens.model;
  c.i2cAddr = s_sens.addr;
  c.odrNominalMilliHz = (uint32_t)IMU_ODR_HZ * 1000UL;
  c.recordSize = HM_RECORD_SIZE;
  c.ringCapacity = RING_CAPACITY;
  c.accelMicroGPerLsb = 488;    // 0,488 mg/LSB pada +-16 g (DS3 dan TR-C)
  c.gyroMicroDpsPerLsb = 70000; // 70 mdps/LSB pada 2000 dps (DS3 dan TR-C)
  c.accelFullScaleG = 16;
  c.gyroFullScaleDps = 2000;
  c.fifoWatermarkSets = FIFO_WM_SETS;
  c.i2cKhz = s_sens.i2cKhz;
  c.fifoReadMode = s_sens.burst ? 1 : 2;
  c.extVcc = (uint8_t)((USE_EXT_VCC_ENABLE ? 1 : 0) | (EXT_VCC_ACTIVE_HIGH ? 2 : 0));
  c.fwMajor = FW_VERSION_MAJOR;
  c.fwMinor = FW_VERSION_MINOR;
  c.fwPatch = FW_VERSION_PATCH;
  c.maxRecordsPerNotif = HM_MAX_RPN;
  c.bootNonce = s_bootNonce;
  c.timestampTickHz = 1000000UL;
  memcpy(c.regs, s_sens.regs, sizeof(c.regs));
  c.deviceFlags = g_devFlags;
  (void)g_chrConfig.write(&c, sizeof(c));
}

static uint32_t indicateValue(uint16_t handle, uint16_t valueLen)
{
  uint16_t len = valueLen;
  const uint16_t maxLen = (uint16_t)(g_mtu - 3u);
  if (len > maxLen)
    len = maxLen; // MTU kecil: hanya awal nilai; sisanya lewat READ
  ble_gatts_hvx_params_t hvx;
  memset(&hvx, 0, sizeof(hvx));
  hvx.handle = handle;
  hvx.type = BLE_GATT_HVX_INDICATION;
  hvx.offset = 0;
  hvx.p_len = &len;
  hvx.p_data = NULL; // kirim nilai atribut yang sudah ditulis
  return sd_ble_gatts_hvx(s_conn, &hvx);
}

static void indService(uint32_t nowMs)
{
  const bool chanFree = s_linkUp && (s_indInFlight == IND_NONE);
  const bool stInd = s_linkUp && (g_cccdStatus & BLE_GATT_HVX_INDICATION);
  const bool smInd = s_linkUp && (g_cccdSummary & BLE_GATT_HVX_INDICATION);

  // 1) Respons command (satu indikasi per command)
  if (s_pendCmdResp)
  {
    if (stInd && !chanFree)
      return; // tunggu konfirmasi indikasi sebelumnya
    buildStatus(HM_RSN_COMMAND_RESPONSE);
    writeStatusValue(nowMs);
    if (stInd)
    {
      const uint32_t err = indicateValue(g_hStatus, sizeof(StatusMsg));
      if (err == NRF_ERROR_BUSY)
        return; // coba lagi; nilai sudah tersimpan untuk READ
      if (err == NRF_SUCCESS)
      {
        s_indInFlight = IND_STATUS;
        s_indSentMs = nowMs;
      }
    }
    s_pendCmdResp = false;
    s_pendStateChange = false;
    return;
  }
  // 2) Summary final = penanda akhir session
  if (s_pendSummaryFinal && smInd && chanFree)
  {
    const uint32_t err = indicateValue(g_hSummary, sizeof(SummaryMsg));
    if (err == NRF_SUCCESS)
    {
      s_indInFlight = IND_SUMMARY;
      s_indSentMs = nowMs;
    }
    else if (err != NRF_ERROR_BUSY)
      s_pendSummaryFinal = false; // tetap dapat dibaca lewat READ
    return;
  }
  // 3) Perubahan state
  if (s_pendStateChange)
  {
    if (stInd && !chanFree)
      return;
    buildStatus(HM_RSN_STATE_CHANGE);
    writeStatusValue(nowMs);
    if (stInd)
    {
      const uint32_t err = indicateValue(g_hStatus, sizeof(StatusMsg));
      if (err == NRF_ERROR_BUSY)
        return;
      if (err == NRF_SUCCESS)
      {
        s_indInFlight = IND_STATUS;
        s_indSentMs = nowMs;
      }
    }
    s_pendStateChange = false;
    return;
  }
  // 4) Penyegaran nilai untuk READ (tanpa indikasi). Nilai yang sedang diindikasikan tidak diubah.
  if (s_indInFlight != IND_STATUS && (uint32_t)(nowMs - s_lastStatusRefreshMs) >= STATUS_REFRESH_MS)
  {
    buildStatus(HM_RSN_REFRESH);
    writeStatusValue(nowMs);
  }
  if (sessLive() && s_indInFlight != IND_SUMMARY && (uint32_t)(nowMs - s_lastSummaryRefreshMs) >= SUMMARY_REFRESH_MS)
  {
    buildSummary(false);
    writeSummaryValue(nowMs);
  }
}

// ============================================================================
// Loop: koneksi, command, session
// ============================================================================
static void handleLinkChanges(uint32_t nowMs)
{
  const uint32_t dc = g_discCount;
  if (dc != s_seenDisc)
  {
    s_seenDisc = dc;
    txRewindAfterDisconnect();
    s_indInFlight = IND_NONE;
    s_pendCmdResp = false; // nilai Status terakhir tetap dapat dibaca
    s_pendStateChange = false;
    if (sessLive())
    {
      if (s_tx.disconnects < 0xFFFFu)
        s_tx.disconnects++;
      s_tx.flags |= HM_SF_BLE_DISCONNECTED;
    }
    LOG("[BLE] putus, reason=0x%02X", (unsigned)g_lastDiscReason);
  }
  const uint32_t cc = g_connectCount;
  if (cc != s_seenConnect)
  {
    s_seenConnect = cc;
    s_linkStep = 0;
    s_linkRetries = 0;
    s_linkNextMs = nowMs + 100u;
    s_lastMtuLogged = 0;
    s_pendStateChange = true;
    LOG("[BLE] terhubung, interval=%u x1.25ms", (unsigned)g_connInterval);
  }
  const uint16_t h = g_connHandle;
  s_linkUp = (h != BLE_CONN_HANDLE_INVALID);
  s_conn = h;
}

static void handleBleFlags(uint32_t nowMs)
{
  const uint32_t hv = g_hvcCount;
  if (hv != s_seenHvc)
  {
    s_seenHvc = hv;
    if (s_indInFlight == IND_SUMMARY)
      s_pendSummaryFinal = false; // summary final diterima PC
    s_indInFlight = IND_NONE;
  }
  bool dropLink = false;
  if (g_gattsTimeout)
  {
    g_gattsTimeout = 0;
    devFlagSet(HM_DF_GATT_TIMEOUT);
    dropLink = true;
  }
  if (s_indInFlight != IND_NONE && (uint32_t)(nowMs - s_indSentMs) > IND_CONFIRM_TIMEOUT_MS)
  {
    devFlagSet(HM_DF_GATT_TIMEOUT);
    dropLink = true;
  }
  if (dropLink)
  {
    s_indInFlight = IND_NONE;
    if (s_linkUp)
      (void)sd_ble_gap_disconnect(s_conn, BLE_HCI_REMOTE_USER_TERMINATED_CONNECTION);
  }
}

// Urutan permintaan setelah terhubung: MTU 247, data length, PHY 2M, interval koneksi.
static void linkSetupService(uint32_t nowMs)
{
  if (!s_linkUp || s_linkStep >= 4u || (int32_t)(nowMs - s_linkNextMs) < 0)
    return;
  uint32_t err = NRF_SUCCESS;
  if (s_linkStep == 0u)
  {
    err = sd_ble_gattc_exchange_mtu_request(s_conn, BLE_MTU_MAX);
  }
  else if (s_linkStep == 1u)
  {
    err = sd_ble_gap_data_length_update(s_conn, NULL, NULL);
  }
  else if (s_linkStep == 2u)
  {
    ble_gap_phys_t phys;
    phys.tx_phys = BLE_GAP_PHY_2MBPS;
    phys.rx_phys = BLE_GAP_PHY_2MBPS;
    err = sd_ble_gap_phy_update(s_conn, &phys);
  }
  else
  {
    ble_gap_conn_params_t cp;
    cp.min_conn_interval = BLE_CONN_MIN_INTERVAL;
    cp.max_conn_interval = BLE_CONN_MAX_INTERVAL;
    cp.slave_latency = 0;
    cp.conn_sup_timeout = BLE_CONN_SUP_TIMEOUT;
    err = sd_ble_gap_conn_param_update(s_conn, &cp);
  }
  if (err == NRF_ERROR_BUSY && s_linkRetries < 5u)
  {
    s_linkRetries++;
    s_linkNextMs = nowMs + 200u;
    return;
  }
  s_linkStep++; // sukses atau ditolak: lanjut ke langkah berikutnya
  s_linkRetries = 0;
  s_linkNextMs = nowMs + LINK_STEP_DELAY_MS;
}

static void finishCommand(uint8_t cmd, uint8_t result)
{
  s_lastCmd = cmd;
  s_lastResult = result;
  s_cmdCounter++;
  s_pendCmdResp = true;
  s_cmdBusy = HM_CMD_NONE;
  LOG("[CMD] cmd=%u result=%u", (unsigned)cmd, (unsigned)result);
}

static bool cmdEquals(const uint8_t *d, uint16_t len, const char *s)
{
  const size_t n = strlen(s);
  return len == n && memcmp(d, s, n) == 0;
}

static uint8_t parseCommand(const uint8_t *d, uint16_t len)
{
  if (len > CMD_MAX_LEN)
    return HM_CMD_INVALID;
  while (len != 0u && (d[len - 1u] == '\r' || d[len - 1u] == '\n' || d[len - 1u] == ' ' || d[len - 1u] == 0))
    len--;
  if (cmdEquals(d, len, "START"))
    return HM_CMD_START;
  if (cmdEquals(d, len, "STOP"))
    return HM_CMD_STOP;
  if (cmdEquals(d, len, "STATUS"))
    return HM_CMD_STATUS;
  if (cmdEquals(d, len, "RESET_SESSION"))
    return HM_CMD_RESET_SESSION;
  return HM_CMD_INVALID;
}

static void cmdStart(uint32_t nowMs)
{
  uint8_t res = HM_RES_OK;
  if (s_sess == SESS_STARTING || s_sess == SESS_RECORDING)
    res = HM_RES_ALREADY_RECORDING; // tidak me-reset session
  else if (s_sess == SESS_STOPPING || s_sess == SESS_DRAINING)
    res = HM_RES_DATA_PENDING;
  else if (s_sess == SESS_FINISHED)
    res = HM_RES_SESSION_NOT_RESET;
  else if (!g_sensorOk)
    res = HM_RES_SENSOR_ERROR;
  else if (!(g_cccdData & BLE_GATT_HVX_NOTIFICATION) || !(g_cccdStatus & BLE_GATT_HVX_INDICATION))
    res = HM_RES_NOT_SUBSCRIBED;
  else if ((int32_t)(nowMs - g_sensorReadyAtMs) < 0)
    res = HM_RES_SENSOR_SETTLING;
  else if (g_ringHead != g_ringAcked || s_ringSent != g_ringAcked)
    res = HM_RES_INTERNAL_ERROR;
  if (res != HM_RES_OK)
  {
    finishCommand(HM_CMD_START, res);
    return;
  }

  s_sessionCounter++;
  if (s_sessionCounter == 0u)
    s_sessionCounter = 1u;
  g_reqSessionId = ((uint32_t)s_bootNonce << 16) | s_sessionCounter;
  memset(&s_tx, 0, sizeof(s_tx));
  s_ringSubmitHigh = g_ringHead;
  s_pendSummaryFinal = false;
  s_sess = SESS_STARTING;
  s_cmdBusy = HM_CMD_START;
  (void)xTaskNotify(g_acqTask, NB_REQ_START, eSetBits);
}

static void cmdStop()
{
  if (s_sess == SESS_RECORDING)
  {
    s_sess = SESS_STOPPING;
    s_cmdBusy = HM_CMD_STOP; // dijawab setelah batas akhir session ditetapkan
    (void)xTaskNotify(g_acqTask, NB_REQ_STOP, eSetBits);
    return;
  }
  finishCommand(HM_CMD_STOP, HM_RES_NOT_RECORDING);
}

static void cmdReset()
{
  if (s_sess == SESS_STARTING || s_sess == SESS_RECORDING || s_sess == SESS_STOPPING)
  {
    finishCommand(HM_CMD_RESET_SESSION, HM_RES_RECORDING_ACTIVE);
    return;
  }
  if (s_sess == SESS_DRAINING)
  { // data belum terkirim tidak dibuang
    finishCommand(HM_CMD_RESET_SESSION, HM_RES_DATA_PENDING);
    return;
  }
  if (s_sess == SESS_FINISHED)
  { // summary terakhir tetap dapat dibaca sampai START berikutnya
    s_sess = SESS_IDLE;
    s_pendSummaryFinal = false;
  }
  if (!g_sensorOk)
  { // dari state ERROR: coba inisialisasi ulang sensor
    if (g_acqTask == nullptr)
    {
      finishCommand(HM_CMD_RESET_SESSION, HM_RES_SENSOR_ERROR);
      return;
    }
    s_cmdBusy = HM_CMD_RESET_SESSION;
    (void)xTaskNotify(g_acqTask, NB_REQ_REINIT, eSetBits);
    return;
  }
  finishCommand(HM_CMD_RESET_SESSION, HM_RES_OK);
}

static void cmdService(uint32_t nowMs)
{
  if (s_cmdBusy != HM_CMD_NONE)
    return; // command sebelumnya menunggu task acq
  if (s_pendCmdResp || s_indInFlight == IND_STATUS)
    return; // satu command, satu respons
  CmdMsg m;
  if (xQueueReceive(g_qCmd, &m, 0) != pdTRUE)
    return;
  switch (parseCommand(m.data, m.len))
  {
  case HM_CMD_START:
    cmdStart(nowMs);
    break;
  case HM_CMD_STOP:
    cmdStop();
    break;
  case HM_CMD_STATUS:
    finishCommand(HM_CMD_STATUS, HM_RES_OK);
    break;
  case HM_CMD_RESET_SESSION:
    cmdReset();
    break;
  default:
    finishCommand(HM_CMD_INVALID, HM_RES_UNKNOWN_COMMAND);
    break;
  }
}

static void handleAcqEvents(uint32_t nowMs)
{
  AcqEvt e;
  while (xQueueReceive(g_qAcqEvt, &e, 0) == pdTRUE)
  {
    switch (e.type)
    {
    case AE_START_RESULT:
      if (s_sess == SESS_STARTING)
      {
        s_sess = (e.code == HM_RES_OK) ? SESS_RECORDING : SESS_IDLE;
        buildSummary(false);
        writeSummaryValue(nowMs);
        finishCommand(HM_CMD_START, e.code);
        LOG("[SES] start id=0x%08lX hasil=%u", (unsigned long)g_acq.sessionId, (unsigned)e.code);
      }
      break;
    case AE_SESSION_ENDED:
      if (s_sess == SESS_RECORDING || s_sess == SESS_STOPPING || s_sess == SESS_STARTING)
      {
        const bool byStop = (s_cmdBusy == HM_CMD_STOP);
        s_sess = SESS_DRAINING;
        buildSummary(false);
        writeSummaryValue(nowMs);
        if (byStop)
          finishCommand(HM_CMD_STOP, HM_RES_OK);
        else
          s_pendStateChange = true;
        LOG("[SES] berhenti reason=%u record=%lu flags=0x%08lX", (unsigned)e.code,
            (unsigned long)g_acq.recordsStored, (unsigned long)g_acq.flags);
      }
      break;
    case AE_REINIT_DONE:
      publishConfig();
      if (s_cmdBusy == HM_CMD_RESET_SESSION)
        finishCommand(HM_CMD_RESET_SESSION, e.code ? HM_RES_OK : HM_RES_SENSOR_ERROR);
      s_pendStateChange = true;
      LOG("[SENS] init ulang %s, device flags=0x%08lX", e.code ? "OK" : "GAGAL", (unsigned long)g_devFlags);
      if (e.code && g_sensorOk && g_bleOk)
        LOG("[SYSTEM] READY (setelah inisialisasi ulang)");
      else if (!e.code)
        LOG("[SYSTEM] NOT READY: sensor gagal diinisialisasi ulang (lihat [ERROR] di atas)");
      break;
    case AE_SENSOR_STATE:
      if (e.code)
        publishConfig();
      s_pendStateChange = true;
      LOG("[SENS] status sensor=%u info=%lu flags=0x%08lX", (unsigned)e.code, (unsigned long)e.arg,
          (unsigned long)g_devFlags);
      if (e.code && g_sensorOk && g_bleOk)
        LOG("[SYSTEM] READY (setelah pemulihan otomatis sensor)");
      break;
    default:
      publishConfig();
      s_pendStateChange = true;
      break;
    }
  }
}

static void sessionProgress(uint32_t nowMs)
{
  if (s_sess != SESS_DRAINING)
    return;
  const uint32_t head = g_ringHead;
  __DMB();
  if (g_ringAcked != head)
    return; // masih ada record yang belum dikonfirmasi
  s_sess = SESS_FINISHED;
  buildSummary(true);
  writeSummaryValue(nowMs);
  s_pendSummaryFinal = true;
  s_pendStateChange = true;
  LOG("[SES] selesai id=0x%08lX record=%lu acked=%lu flags=0x%08lX stop=%u",
      (unsigned long)g_acq.sessionId, (unsigned long)g_acq.recordsStored, (unsigned long)s_tx.acked,
      (unsigned long)(g_acq.flags | s_tx.flags), (unsigned)g_acq.stopReason);
}

static void stateWatch()
{
  const uint8_t st = deriveState();
  if (st != s_lastReportedState)
  {
    LOG("[STATE] %u -> %u", (unsigned)s_lastReportedState, (unsigned)st);
    s_lastReportedState = st;
    s_pendStateChange = true;
  }
}

static void debugService(uint32_t nowMs)
{
#if DEBUG_MODE
  if (s_linkUp && g_mtu != s_lastMtuLogged)
  {
    s_lastMtuLogged = g_mtu;
    LOG("[BLE] MTU=%u record/notif=%u", (unsigned)g_mtu, (unsigned)rpnForMtu(g_mtu));
  }
  if ((uint32_t)(nowMs - s_lastDebugMs) >= 5000u)
  {
    s_lastDebugMs = nowMs;
    LOG("[STAT] st=%u rec=%lu sub=%lu ack=%lu ring=%lu rate_mHz=%lu sflags=0x%08lX dflags=0x%08lX",
        (unsigned)deriveState(), (unsigned long)g_acq.recordsStored, (unsigned long)s_tx.submittedUnique,
        (unsigned long)s_tx.acked, (unsigned long)(g_ringHead - g_ringAcked), (unsigned long)g_acq.rateMilliHz,
        (unsigned long)(g_acq.flags | s_tx.flags), (unsigned long)g_devFlags);
    LOG("[STAT] sensor=%u int1=%lu i2c_recover=%lu stack_free acq=%lu loop=%lu word",
        (unsigned)g_sensorOk, (unsigned long)g_int1Count, (unsigned long)s_i2cRecoveries,
        (unsigned long)((g_acqTask != nullptr) ? uxTaskGetStackHighWaterMark(g_acqTask) : 0u),
        (unsigned long)uxTaskGetStackHighWaterMark(nullptr));
  }
#else
  (void)nowMs;
#endif
}

// ============================================================================
// Inisialisasi
// ============================================================================
static bool lfxoRunning()
{
  const uint32_t s = NRF_CLOCK->LFCLKSTAT;
  return (s & CLOCK_LFCLKSTAT_STATE_Msk) &&
         (((s & CLOCK_LFCLKSTAT_SRC_Msk) >> CLOCK_LFCLKSTAT_SRC_Pos) == CLOCK_LFCLKSTAT_SRC_Xtal);
}

// Variant pca10056 (USE_LFXO) membuat SoftDevice menunggu kristal 32,768 kHz. Tanpa kristal,
// Bluefruit.begin() tidak kembali, jadi kristal diperiksa lebih dulu.
static bool waitLfxo(uint32_t timeoutMs)
{
  const uint32_t t0 = millis();
  while (!lfxoRunning())
  {
    if ((uint32_t)(millis() - t0) > timeoutMs)
      return false;
    delay(5);
  }
  return true;
}

// Menunggu event dari task acq sambil tetap mengirim log ke Serial bila port terbuka.
static bool waitAcqEvent(uint8_t type, uint32_t timeoutMs)
{
  const uint32_t t0 = millis();
  for (;;)
  {
    logService();
    const uint32_t el = millis() - t0;
    if (el >= timeoutMs)
      return false;
    AcqEvt e;
    const uint32_t w = hmMinU32(timeoutMs - el, 20u);
    if (xQueueReceive(g_qAcqEvt, &e, pdMS_TO_TICKS(w)) == pdTRUE && e.type == type)
      return true;
  }
}

static uint16_t makeBootNonce()
{
  uint16_t v = 0;
  if (g_sdEnabled)
  {
    for (uint32_t i = 0; i < 25u && v == 0u; i++)
    {
      uint8_t avail = 0;
      uint8_t b[2] = {0, 0};
      if (sd_rand_application_bytes_available_get(&avail) == NRF_SUCCESS && avail >= 2u &&
          sd_rand_application_vector_get(b, 2) == NRF_SUCCESS)
      {
        v = (uint16_t)(b[0] | ((uint16_t)b[1] << 8));
      }
      else
      {
        delay(2);
      }
    }
  }
  if (v == 0u)
    v = (uint16_t)(NRF_FICR->DEVICEID[0] ^ (NRF_FICR->DEVICEID[0] >> 16) ^ millis());
  if (v == 0u)
    v = 1u;
  return v;
}

void setup()
{
#if DEBUG_MODE
  Serial.begin(115200); // tidak menunggu port dibuka: tetap jalan dengan baterai
#endif
  LOG("[SYSTEM] %s fw %u.%u.%u protokol %u, build %s %s", BLE_DEVICE_NAME, (unsigned)FW_VERSION_MAJOR,
      (unsigned)FW_VERSION_MINOR, (unsigned)FW_VERSION_PATCH, (unsigned)PROTO_VERSION, __DATE__, __TIME__);
  LOG("[SYSTEM] RESETREAS=0x%08lX; kolom pertama log = millis() sejak boot", (unsigned long)readResetReason());
  g_semLoop = xSemaphoreCreateBinary();
  g_qCmd = xQueueCreate(4, sizeof(CmdMsg));
  g_qAcqEvt = xQueueCreate(16, sizeof(AcqEvt));
  timerStart();
  if (xTaskCreate(acqTask, "acq", ACQ_STACK_WORDS, NULL, TASK_PRIO_NORMAL, &g_acqTask) != pdPASS)
  {
    g_acqTask = nullptr;
    logErrBegin();
    LOG("[ERROR] Task acq gagal dibuat (stack %u word); sensor tidak diinisialisasi", (unsigned)ACQ_STACK_WORDS);
    logErrEnd();
  }

  // Langkah 1-8: sensor, di task acq (satu-satunya pemilik I2C)
  if (g_acqTask != nullptr)
  {
    (void)xTaskNotify(g_acqTask, NB_REQ_INIT, eSetBits);
    if (!waitAcqEvent(AE_INIT_DONE, 10000))
      LOG("[WARN] Inisialisasi sensor belum selesai setelah 10 s; boot dilanjutkan");
  }
  LOG("[INIT] sensor=%s addr=0x%02X who=0x%02X model=%u i2c=%ukHz burst=%u dflags=0x%08lX",
      g_sensorOk ? "OK" : "GAGAL", (unsigned)s_sens.addr, (unsigned)s_sens.whoami, (unsigned)s_sens.model,
      (unsigned)s_sens.i2cKhz, (unsigned)s_sens.burst, (unsigned long)g_devFlags);

  // Langkah 9: BLE
  if (waitLfxo(1500))
  {
    g_bleOk = bleInit();
    if (g_bleOk)
    {
      LOG("[BLE] Initialization OK (nama %s, MTU maks %u, SoftDevice S140 %u.%u.%u)", BLE_DEVICE_NAME,
          (unsigned)BLE_MTU_MAX, (unsigned)SD_MAJOR_VERSION, (unsigned)SD_MINOR_VERSION, (unsigned)SD_BUGFIX_VERSION);
    }
    else
    {
      devFlagSet(HM_DF_BLE_INIT_FAIL);
      logErrBegin();
      LOG("[ERROR] BLE initialization failed pada langkah: %s", s_bleStep);
      logErrEnd();
    }
  }
  else
  {
    devFlagSet(HM_DF_LFXO_FAIL);
    logErrBegin();
    LOG("[ERROR] LFXO 32,768 kHz tidak berjalan dalam 1500 ms (LFCLKSTAT=0x%08lX); BLE tidak dimulai",
        (unsigned long)NRF_CLOCK->LFCLKSTAT);
    logErrEnd();
  }
  if (g_bleOk)
  {
    (void)sd_clock_hfclk_request(); // TIMER3 dari kristal 32 MHz
    uint32_t run = 0;
    for (uint32_t i = 0; i < 10u && !run; i++)
    {
      delay(1);
      (void)sd_clock_hfclk_is_running(&run);
    }
    if (!run)
      devFlagSet(HM_DF_HFXO_FAIL);
    g_hfxoRunning = (run != 0u);
    LOG("[CLK] HFXO %s", run ? "berjalan (TIMER3 dari kristal 32 MHz)" : "BELUM berjalan 10 ms setelah request");
    if (g_sensorOk && g_acqTask != nullptr)
    {
      (void)xTaskNotify(g_acqTask, NB_REQ_VERIFY, eSetBits);
      if (!waitAcqEvent(AE_VERIFY_DONE, 8000))
        LOG("[WARN] Post-BLE verification belum selesai setelah 8 s");
    }
  }
  s_bootNonce = makeBootNonce();
  LOG("[INIT] lfxo=%u ble=%u nonce=0x%04X sensor=%u dflags=0x%08lX", (unsigned)lfxoRunning(),
      (unsigned)g_bleOk, (unsigned)s_bootNonce, (unsigned)g_sensorOk, (unsigned long)g_devFlags);

  // Langkah 10: siap
  g_initDone = true;
  s_lastReportedState = deriveState();
  if (g_bleOk)
  {
    const uint32_t nowMs = millis();
    publishConfig();
    buildStatus(HM_RSN_STATE_CHANGE);
    writeStatusValue(nowMs);
    buildSummary(false);
    writeSummaryValue(nowMs);
    const bool adv = Bluefruit.Advertising.start(0);
    LOG("[BLE] Advertising %s sebagai %s", adv ? "dimulai" : "GAGAL dimulai", BLE_DEVICE_NAME);
  }
  LOG("[STATE] %u", (unsigned)s_lastReportedState);
  if (g_sensorOk && g_bleOk)
  {
    LOG("[SYSTEM] READY (sensor dan BLE tervalidasi; START diterima setelah PC subscribe)");
  }
  else
  {
    LOG("[SYSTEM] NOT READY: sensor=%s ble=%s device flags=0x%08lX (lihat [ERROR] di atas)",
        g_sensorOk ? "OK" : "GAGAL", g_bleOk ? "OK" : "GAGAL", (unsigned long)g_devFlags);
  }
  logBootClose(); // log boot = awal sampai baris ini
}

void loop()
{
  (void)xSemaphoreTake(g_semLoop, pdMS_TO_TICKS(LOOP_WAIT_MS));
  const uint32_t nowMs = millis();
  if (!g_bleOk)
  { // tanpa BLE hanya status debug
    handleAcqEvents(nowMs);
    debugService(nowMs);
    logService();
    return;
  }
  handleLinkChanges(nowMs);
  handleBleFlags(nowMs);
  handleAcqEvents(nowMs);
  sessionProgress(nowMs);
  cmdService(nowMs);
  txService(nowMs);
  sessionProgress(nowMs);
  linkSetupService(nowMs);
  stateWatch();
  indService(nowMs);
  debugService(nowMs);
  logService();
}
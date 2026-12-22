# Heimdal Data Collector

Aplikasi desktop Windows untuk merekam data IMU dari liontin lewat BLE.

## Menjalankan

Semua dependensi sudah ada di `.venv` (Python 3.15.2). Daftar lengkapnya di `requirements.txt`. Paket utamanya Bleak 3.1.0, PySide6 6.12.1, PyQtGraph 0.14.0, NumPy 2.5.5, dan PyInstaller 6.22.3.

PowerShell, dari `L:\Python\IMU`:

```powershell
.\.venv\Scripts\python.exe main.py
```

PyCharm: buka `main.py`, pastikan interpreter proyek adalah `L:\Python\IMU\.venv\Scripts\python.exe`, lalu pilih Run 'main'.

Di PC lain, buat environment dengan Python 3.15, lalu pasang paketnya:

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Membuat `.exe`:

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --windowed --name HeimdalDataCollector main.py
```

Hasilnya `dist\HeimdalDataCollector\HeimdalDataCollector.exe`. Salin seluruh foldernya, bukan `.exe` saja.

## Merekam

1. Pilih **Pindai**, pilih perangkat dari daftar, lalu **Hubungkan**. Tunggu sampai pita status menunjukkan Siap.
2. Isi relawan, kelas, aktivitas, dan percobaan. Periksa lokasi penyimpanan.
3. Pilih **Mulai rekam** (F6). Hitung mundur berarti belum merekam dan masih bisa dibatalkan.
4. Setelah pita berubah menjadi Merekam, relawan tetap diam sampai isyarat Mulai bergerak.
5. **Tandai kejadian** (F7) mencatat penanda. Penanda ini bukan waktu benturan yang terukur.
6. Pilih **Berhenti** (F8) atau tunggu durasi habis. Jangan matikan perangkat sampai status Selesai.
7. Baca hasilnya, lalu pilih **Percobaan berikutnya**. Baru pada langkah ini sesi di perangkat ditutup.

Lokasi bawaan adalah `recordings` di folder proyek, atau `Documents\HeimdalRecordings` untuk versi `.exe`.

## Berkas yang dihasilkan

| Lokasi                    | Isi                                                         |
| ------------------------- | ----------------------------------------------------------- |
| `csv_lengkap\`            | CSV sesi COMPLETE dengan konfigurasi sesuai target          |
| `csv_perlu_tinjauan\`     | CSV sesi lain                                               |
| `sesi\<nama>\<nama>.hmj`  | Jurnal mentah: semua paket BLE apa adanya                   |
| `sesi\<nama>\<nama>.json` | Metadata, status integritas, penanda, riwayat koreksi label |
| `metadata.csv`            | Indeks, satu baris per sesi                                 |
| `sesi_lama_perangkat\`    | Summary sesi yang ditutup tanpa dipulihkan                  |

Metadata JSON adalah acuan. Nama berkas tetap memakai label awal walaupun label sudah dikoreksi. `metadata.csv` bisa dibuat ulang lewat **Bangun ulang indeks** di halaman Riwayat.

## Dari protokol ke CSV

Setiap record Data berukuran 20 byte, little-endian `<II6h`.

| Field BLE              | Kolom CSV              | Konversi                                            |
| ---------------------- | ---------------------- | --------------------------------------------------- |
| `seq` uint32           | tidak ditulis          | Mengurutkan, mendeteksi celah dan duplikat          |
| `timestamp_us` uint32  | `timestamp` (ms)       | Unwrap 32 bit, lalu dibagi 1000, tiga desimal       |
| `ax`, `ay`, `az` int16 | `ax`, `ay`, `az` (g)   | raw × `accel_ug_per_lsb` / 1.000.000, enam desimal  |
| `gx`, `gy`, `gz` int16 | `gx`, `gy`, `gz` (dps) | raw × `gyro_udps_per_lsb` / 1.000.000, enam desimal |

Skala dibaca dari Configuration, targetnya 488 µg/LSB dan 70.000 µdps/LSB. Perhitungan memakai bilangan bulat, jadi tidak ada pembulatan. Tidak ada resampling, penyaringan, atau pengisian celah.

Timestamp adalah estimasi: firmware mengukur satu sampel anchor sekitar setiap 8 sampel dan menginterpolasi sisanya.

## Membaca status integritas

| Status     | Arti                                                                                       | Tindakan                               |
| ---------- | ------------------------------------------------------------------------------------------ | -------------------------------------- |
| COMPLETE   | Semua seq 0 sampai N−1 ada, cocok dengan Summary firmware, dan sudah dibaca ulang dari CSV | Tinjau label                           |
| INCOMPLETE | Ada bukti data hilang, konflik, atau penyimpanan gagal                                     | Baca alasannya, rekam ulang bila perlu |
| UNVERIFIED | Tidak ada bukti hilang, tetapi bukti awal atau akhir kurang                                | Jangan dianggap lengkap                |

Alasan tercatat di `integrity.reasons` dalam metadata JSON. `integrity.warnings` berisi hal yang perlu ditinjau tetapi tidak menurunkan status, misalnya saturasi sensor. `sequence.missing_ranges` berisi rentang seq yang hilang.

COMPLETE hanya menilai keutuhan data. Kebenaran label dinilai terpisah lewat **Tinjau label**.

## Pemulihan

- **Koneksi putus saat merekam.** Aplikasi menyambung ulang sampai 60 detik. Buffer perangkat hanya menampung sekitar 9,8 detik, jadi dekatkan perangkat secepatnya.
- **Aplikasi atau PC mati saat merekam.** Jangan matikan perangkat. Buka lagi aplikasi, hubungkan, lalu pilih **Pulihkan sesi lama**. Data di jurnal PC digabung dengan sisa data di perangkat untuk sesi yang sama.
- **Perangkat sudah mati atau reboot.** Sisa data di perangkat hilang. Di halaman Riwayat, pilih sesi berstatus Belum difinalisasi, lalu **Pulihkan dari jurnal**.
- **Disk penuh.** Rekaman dihentikan dan data ditahan di memori. Kosongkan disk, lalu pilih **Coba simpan lagi**. Jangan tutup aplikasi sebelum tersimpan.

Pemulihan selalu membuat sesi baru berakhiran `pulihan` dan mencatat sumbernya di `recovered_from`. Sesi asal tidak diubah, jadi keduanya muncul di Riwayat. Pilih salah satu saat ekspor.

Log aplikasi ada di `%LOCALAPPDATA%\Heimdal\DataCollector\aplikasi.log`.

## Perbedaan kontrak dan sketch

Ukuran dan urutan semua field sama. Perilaku berikut berbeda, dan aplikasi mengikuti sketch:

1. `state=4` sudah muncul sebelum START/OK, dan `state=5` sebelum STOP/OK. Aplikasi hanya percaya pada respons dengan `command_counter` yang cocok.
2. START yang ditolak dengan TIMEBASE_FAULT atau SENSOR_ERROR setelah akuisisi dimulai tetap memakai satu nomor sesi dan menimpa Summary sebelumnya.
3. `samples_dropped_at_stop` bisa lebih dari 0 walaupun firmware menandai FIRMWARE_COMPLETE, bila STOP datang segera setelah START. Aplikasi menilainya INCOMPLETE.
4. STOP/OK bisa membawa `stop_reason` selain 1.
5. RESET_SESSION yang menjawab SENSOR_ERROR sebenarnya sudah menutup sesi lama.

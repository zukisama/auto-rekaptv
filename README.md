# Auto Rekap Scoring TV (`auto-rekaptv`)

Aplikasi otomatisasi rekap video Google Drive dan judul materi Excel ke format file Excel (`.xlsx`) lokal sekaligus **Google Sheets** di folder tujuan Google Drive secara *background*, dilengkapi 3 pintu akses: **Web Dashboard Lokal**, **Bot Telegram**, dan **Bot WhatsApp (Baileys)**.

![Arsitektur Aplikasi Auto Rekap Scoring TV](arsitektur_aplikasi.jpg)

## Fitur Utama

- **Parser Excel Sumber (`app/excel_parser.py`):**
  - Mengunduh file Excel sumber terbaru dari Google Drive.
  - Mendukung pilih **sheet bulan manual** (`OKT 2026`, `NOV 2026`, `DES 2026`, dst.) maupun **Auto-detect** otomatis berdasarkan tanggal.
  - Mengekstrak 6 judul berurutan per tanggal dan memetakannya ke grup file video `A`–`F`.
- **Parallel Drive Scanner (`app/google_client.py`):**
  - Menelusuri struktur folder `[Nama TV] / [Tahun] / [Bulan] / [PART 1/2/dst] / [DD MM YYYY]` secara otomatis.
  - Memindai hingga 5 stasiun TV (`BANTEN TV`, `MGS TV`, `TV MU`, `CAHAYA TV`, `JAWAPOS TV`) secara paralel dengan `pageSize=1000`.
- **Report Generator (`app/generator.py`):**
  - *Natural sort* file video (`A01, A02, ..., A10, ..., F850`).
  - Menulis data mulai **baris 11** (baris 1–10 dan kolom lain sengaja dikosongkan) pada kolom **M** (tanggal `dd-mmm-yyyy`), **R** (judul), **S** (link Google Drive dengan hyperlink aktif), dan **T** (nama TV).
  - Menyimpan `.xlsx` lokal dan langsung mengunggah + mengonversinya menjadi Google Sheets di folder tujuan dalam 1 request.
- **Background Queue (`app/job_manager.py`):**
  - Antrean FIFO di belakang layar dengan pembaruan progress real-time dan penyimpanan riwayat di `data/jobs.json`.
- **3 Antarmuka Kontrol:**
  - **Web Dashboard (`http://127.0.0.1:8000`):** input 1 atau banyak tanggal sekaligus, pilih sheet / auto-detect, checkbox TV, pagination & filter riwayat, tombol Login/Logout Google OAuth, serta indikator status Google, Telegram, dan WhatsApp.
  - **Bot Telegram:** `/proses DD-MM-YYYY` (tombol centang TV & pilih sheet interaktif), `/cepat DD-MM-YYYY`, `/status`, otomatis mengirim link Google Sheets + file `.xlsx`.
  - **Bot WhatsApp (Baileys):** kirim tanggal langsung (`03-11-2026`) → pilih TV lewat angka (`0`, `1`, `1,3,5`), dukungan grup WA khusus (`!groupid`), `!menu`, `!status`, `!sheet`, otomatis mengirim link Google Sheets + file `.xlsx`.

## Struktur Proyek

```text
auto-rekaptv/
├── app/
│   ├── config.py          # Konfigurasi & override pengaturan
│   ├── excel_parser.py    # Parser sheet & ekstraksi 6 judul per tanggal
│   ├── generator.py       # Scan paralel, natural sort, generator .xlsx & Google Sheets
│   ├── google_client.py   # Klien Google Drive API v3 & OAuth 2.0
│   ├── job_manager.py     # Antrean background worker & riwayat job
│   ├── telegram_bot.py    # Bot Telegram interaktif
│   └── web_server.py      # FastAPI REST API & Web Dashboard
├── static/
│   └── index.html         # UI Web Dashboard lokal
├── wa_bot/
│   ├── index.js           # Bot WhatsApp Baileys (bridge ke FastAPI)
│   └── package.json
├── run.py                 # Entry point Web Dashboard + Bot Telegram
├── auth_setup.py          # Helper login Google OAuth 2.0 via CLI
├── start.bat              # Peluncur Windows (Backend + Web + Telegram)
├── start_wa.bat           # Peluncur Windows (Bot WhatsApp Baileys)
├── requirements.txt
└── .env.example
```

## Instalasi & Menjalankan

### 1. Persiapan Environment Python
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 2. Konfigurasi Kredensial
1. Salin `.env.example` menjadi `.env`, lalu sesuaikan ID Drive/Excel dan isi `TELEGRAM_BOT_TOKEN` (jika memakai Telegram) serta `WA_SELF_ONLY` / `WA_ALLOWED_GROUP_IDS` (jika memakai WhatsApp).
2. Letakkan file OAuth Desktop App **`credentials.json`** dari Google Cloud Console (dengan **Google Drive API** & **Google Sheets API** aktif) di root folder proyek.

### 3. Jalankan Aplikasi (Web Dashboard + Bot Telegram)
Klik ganda `start.bat` atau jalankan:
```powershell
.\.venv\Scripts\python.exe run.py
```
Buka `http://127.0.0.1:8000` di browser, lalu klik **Login Google OAuth** untuk autentikasi pertama kali.

### 4. Jalankan Bot WhatsApp Baileys *(Opsional)*
```powershell
cd wa_bot
npm install
```
Lalu klik ganda `start_wa.bat` (pastikan `start.bat` sudah berjalan) dan scan QR Code dari WhatsApp (**Perangkat Tertaut / Linked Devices**).

# Episode Splitter

Bagi video panjang (film, podcast, rekaman live) menjadi **N episode** secara otomatis, lengkap dengan opsi **watermark / logo**. Berjalan lokal di **macOS dan Windows**, tanpa upload, tanpa langganan.

## Fitur

- Bagi berdasarkan **jumlah episode** (misal 30) atau **menit per episode** (misal 4).
- **Geser titik potong ke jeda hening terdekat** agar episode tidak terpotong di tengah dialog.
- **Label episode otomatis** di tengah atas setiap video ("Episode 1", "Episode 2", dst.). Templat bisa diubah, misalnya `Episode {n}/{total}`, lengkap dengan nomor awal, warna, dan ukuran.
- **Watermark logo (gambar) atau teks**: 5 posisi, ukuran dan opasitas bisa diatur. Teks mendukung warna, huruf tebal, bayangan, dan semua huruf (termasuk emoji), tanpa bergantung pada fitur `drawtext` FFmpeg.
- **Pengaturan Facebook & Reels** (bagian yang bisa dilipat):
  - **Kamera wajah (picture-in-picture)** untuk konten ulasan / reaksi: rekamanmu sendiri tampil bulat atau kotak di pojok, atau sebagai layar terbagi (atas-bawah untuk video vertikal, kiri-kanan untuk landscape). Isi detik saat kamera mulai merekam, dan setiap episode otomatis memakai bagian rekaman yang sesuai. Suara kamera ikut dicampur, dengan opsi mengecilkan audio video dan musik saat kamu bicara.
  - **Format video**: 9:16 Reels (1080x1920), 4:5 Feed, 1:1, atau 16:9. Jika rasio berbeda, video ditampilkan utuh dengan latar blur dari video itu sendiri, atau dipotong agar memenuhi layar. Pada format vertikal, judul dan subtitle otomatis menjauhi area tombol Reels.
  - **Audio & narasi**: atur volume audio asli (sampai mute), tambahkan musik latar atau voice over (diulang otomatis bila lebih pendek), dengan opsi mengecilkan musik saat ada suara di video asli.
  - **Subtitle `.srt`**: dibakar ke video dengan kotak latar semi-transparan agar mudah dibaca di HP.
  - **Templat nama file** (misalnya `Ep_{nn}_{judul}`) dan **metadata_upload.csv / .txt** berisi caption dan komentar sematan tiap episode dari templatmu sendiri, termasuk slot link afiliasi.
- 3 mode render:
  | Mode | Kecepatan | Presisi |
  | :--- | :--- | :--- |
  | Cepat (tanpa re-encode) | Sangat cepat | Titik potong diselaraskan ke keyframe |
  | GPU (VideoToolbox / NVENC / QSV / AMF) | Cepat | Presisi, otomatis kembali ke CPU jika GPU gagal |
  | Presisi (libx264) | Paling lambat | Presisi |
- **Pratinjau cepat**: render hanya 15 detik pertama tiap episode untuk mengecek label dan watermark dalam hitungan detik.
- **Progres jelas**: tahap proses, persentase, perkiraan sisa waktu, tombol **Batal**, dan tombol **Buka folder** setelah selesai. Semua isian terkunci selama proses berjalan.
- Dialog **Pilih file / folder** native.

> Watermark, label episode, subtitle, kamera wajah, perubahan format, dan perubahan audio memerlukan re-encode, jadi mode **Cepat** otomatis berpindah ke mode **GPU**. Matikan semuanya jika ingin pemotongan tanpa re-encode.

## Persyaratan

- **FFmpeg 4.4 atau lebih baru** (termasuk `ffprobe`) di PATH
  - macOS: `brew install ffmpeg`
  - Windows: `winget install Gyan.FFmpeg`
- **Python 3.10 - 3.12** (hanya jika menjalankan dari source)

## Unduh aplikasi

Ambil dari halaman **[Releases](../../releases)**:

| Platform | File |
| :--- | :--- |
| macOS Apple Silicon (M1 - M4) | `EpisodeSplitter-mac-apple-silicon.zip` |
| macOS Intel | `EpisodeSplitter-mac-intel.zip` |
| Windows x64 | `EpisodeSplitter-windows-x64.zip` |

Aplikasi belum ditandatangani, jadi sistem akan memberi peringatan saat pertama kali dibuka:

- **macOS** ("Apple could not verify..."): klik **Done**, buka **System Settings → Privacy & Security**, gulir ke bagian **Security**, lalu klik **Open Anyway**. Alternatif lewat Terminal: `xattr -dr com.apple.quarantine /Applications/EpisodeSplitter.app`.
- **Windows SmartScreen**: klik **More info**, lalu **Run anyway**.

### Windows: jendela tidak mau terbuka?

File zip dari internet diberi tanda "diblokir" oleh Windows, dan .NET menolak memuat DLL di dalamnya. Gejalanya pesan *"Failed to resolve Python.Runtime.Loader.Initialize"*. Cara memperbaikinya:

1. **Sebelum di-extract**: klik kanan file zip, pilih **Properties**, centang **Unblock**, klik **OK**, lalu extract ulang.
2. Atau, kalau sudah terlanjur di-extract, buka PowerShell dan jalankan:
   ```powershell
   Get-ChildItem -Recurse "C:\path\ke\EpisodeSplitter-windows-x64" | Unblock-File
   ```
3. Pastikan seluruh isi zip sudah di-extract (jangan menjalankan dari dalam zip) dan antivirus tidak mengkarantina file `Python.Runtime.dll`.

Mulai versi terbaru, jika jendela aplikasi gagal dibuat, aplikasi otomatis berpindah ke **browser** dengan fitur yang sama dan tombol **Keluar aplikasi**.

## Jalankan dari source

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python3 episode_splitter.py
```

Tanpa pywebview, gunakan mode browser: `python3 episode_splitter.py --browser`, lalu buka `http://127.0.0.1:8800`.

## Build sendiri

```bash
./build_mac.sh        # macOS  -> dist/EpisodeSplitter.app
build_win.bat         # Windows -> dist\EpisodeSplitter\EpisodeSplitter.exe
```

Ingin FFmpeg ikut dibundel? Taruh build FFmpeg **statis** (`ffmpeg` dan `ffprobe`) di folder `bin/` sebelum build. Perhatikan lisensi FFmpeg (LGPL/GPL) jika kamu membagikannya.

Build otomatis: buat tag versi (`git tag v1.0.0 && git push origin v1.0.0`) dan GitHub Actions akan membangun ketiga platform lalu melampirkannya ke Releases.

## Mengganti ikon aplikasi

1. Siapkan logo berformat **PNG persegi**, minimal 1024x1024 (latar transparan lebih baik).
2. Ganti file `assets/icon.png` dengan logomu.
3. Jalankan:
   ```bash
   pip install pillow
   python3 tools/make_icons.py
   ```
   Skrip ini membuat `assets/icon.icns` (macOS) dan `assets/icon.ico` (Windows). Logo kotak penuh otomatis diberi sudut membulat untuk macOS.
4. Commit ketiga file di folder `assets/`, lalu bangun ulang aplikasi (`./build_mac.sh`, `build_win.bat`, atau buat tag versi baru).

Ikon hanya muncul pada aplikasi hasil build. Saat dijalankan dengan `python3 episode_splitter.py`, Dock di Mac tetap menampilkan ikon Python.

## Catatan hak cipta

Gunakan hanya untuk video milikmu sendiri atau yang kamu punya izinnya. Mengunggah ulang film atau konten berhak cipta milik orang lain dapat berujung pada klaim hak cipta atau penghapusan konten.

## Lisensi

[MIT](LICENSE)

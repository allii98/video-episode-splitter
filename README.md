# Episode Splitter

Bagi video panjang (film, podcast, rekaman live) menjadi **N episode** secara otomatis, lengkap dengan opsi **watermark / logo**. Berjalan lokal di **macOS dan Windows**, tanpa upload, tanpa langganan.

## Fitur

- Bagi berdasarkan **jumlah episode** (misal 30) atau **menit per episode** (misal 4).
- **Geser titik potong ke jeda hening terdekat** agar episode tidak terpotong di tengah dialog.
- **Label episode otomatis** di tengah atas setiap video ("Episode 1", "Episode 2", dst.). Templat bisa diubah, misalnya `Episode {n}/{total}`, lengkap dengan nomor awal, warna, dan ukuran.
- **Watermark logo (gambar) atau teks**: 5 posisi, ukuran dan opasitas bisa diatur. Teks mendukung warna, huruf tebal, bayangan, dan semua huruf (termasuk emoji), tanpa bergantung pada fitur `drawtext` FFmpeg.
- 3 mode render:
  | Mode | Kecepatan | Presisi |
  | :--- | :--- | :--- |
  | Cepat (tanpa re-encode) | Sangat cepat | Titik potong diselaraskan ke keyframe |
  | GPU (VideoToolbox / NVENC / QSV / AMF) | Cepat | Presisi, otomatis kembali ke CPU jika GPU gagal |
  | Presisi (libx264) | Paling lambat | Presisi |
- **Pratinjau cepat**: render hanya 15 detik pertama tiap episode untuk mengecek label dan watermark dalam hitungan detik.
- **Progres jelas**: tahap proses, persentase, perkiraan sisa waktu, tombol **Batal**, dan tombol **Buka folder** setelah selesai. Semua isian terkunci selama proses berjalan.
- Dialog **Pilih file / folder** native.

> Watermark dan label episode memerlukan re-encode, jadi mode **Cepat** otomatis berpindah ke mode **GPU**. Matikan keduanya jika ingin pemotongan tanpa re-encode.

## Persyaratan

- **FFmpeg** (termasuk `ffprobe`) di PATH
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

Aplikasi belum ditandatangani, jadi sistem mungkin memberi peringatan:

- **macOS:** klik kanan aplikasi, pilih **Open**. Atau jalankan `xattr -dr com.apple.quarantine /Applications/EpisodeSplitter.app`.
- **Windows SmartScreen:** klik **More info**, lalu **Run anyway**.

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

## Catatan hak cipta

Gunakan hanya untuk video milikmu sendiri atau yang kamu punya izinnya. Mengunggah ulang film atau konten berhak cipta milik orang lain dapat berujung pada klaim hak cipta atau penghapusan konten.

## Lisensi

[MIT](LICENSE)

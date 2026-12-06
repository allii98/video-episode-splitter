#!/usr/bin/env bash
# Bangun EpisodeSplitter.app (jalankan di Mac, hasilnya sesuai arsitektur Mac ini)
set -e
cd "$(dirname "$0")"

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip pyinstaller pywebview

EXTRA=()
if [[ -x bin/ffmpeg && -x bin/ffprobe ]]; then
  EXTRA+=(--add-binary "bin/ffmpeg:bin" --add-binary "bin/ffprobe:bin")
  echo ">> FFmpeg statis ditemukan di ./bin, akan dibundel ke dalam app."
else
  echo ">> FFmpeg tidak dibundel. Pengguna perlu: brew install ffmpeg"
fi

ICON=()
if [[ -f assets/icon.icns ]]; then
  ICON=(--icon assets/icon.icns)
  echo ">> Memakai ikon assets/icon.icns"
fi

pyinstaller --noconfirm --windowed --name EpisodeSplitter "${ICON[@]}" "${EXTRA[@]}" episode_splitter.py

echo
echo "Selesai: dist/EpisodeSplitter.app"
echo "Jika macOS menolak membuka: klik kanan > Open, atau"
echo "  xattr -dr com.apple.quarantine dist/EpisodeSplitter.app"

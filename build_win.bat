@echo off
REM Bangun EpisodeSplitter untuk Windows (jalankan di Windows, Python 3.10-3.12 disarankan)
cd /d "%~dp0"

python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip pyinstaller pywebview

set HAVE=0
if exist bin\ffmpeg.exe if exist bin\ffprobe.exe set HAVE=1
set EXTRA=
if "%HAVE%"=="1" set EXTRA=--add-binary "bin\ffmpeg.exe;bin" --add-binary "bin\ffprobe.exe;bin"
if "%HAVE%"=="1" echo FFmpeg ditemukan di bin, akan dibundel.
if "%HAVE%"=="0" echo FFmpeg tidak dibundel. Pengguna perlu memasang FFmpeg dan menambahkannya ke PATH.

pyinstaller --noconfirm --windowed --name EpisodeSplitter %EXTRA% episode_splitter.py

echo.
echo Selesai: dist\EpisodeSplitter\EpisodeSplitter.exe
echo Bagikan seluruh folder dist\EpisodeSplitter (zip), bukan hanya file exe.
pause

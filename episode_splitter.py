#!/usr/bin/env python3
"""
Episode Splitter - bagi video panjang jadi N episode, dengan watermark logo/teks.
Tanpa dependensi Python untuk inti (stdlib saja). Butuh ffmpeg + ffprobe di PATH.

Mac & Windows. Mode jendela desktop (butuh: pip install pywebview):
    python3 episode_splitter.py
Mode browser (tanpa pywebview):
    python3 episode_splitter.py --browser   ->  http://127.0.0.1:8800
"""
import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8800
PREVIEW_SEC = 15  # durasi pratinjau cepat per episode
IDLE_EXIT_SEC = int(os.environ.get("EPISODE_IDLE_EXIT", "150"))  # mode cadangan: keluar bila tab ditutup
MODE = {"fallback": False}
LAST_PING = {"t": time.time()}
LOCK = threading.Lock()
PROC = {"p": None}
# Windows: jangan munculkan jendela konsol hitam tiap ffmpeg dipanggil
NOWIN = {"creationflags": 0x08000000} if os.name == "nt" else {}


class Cancelled(Exception):
    pass


def fresh_state():
    return {"running": False, "result": None, "error": None,
            "stage_key": "", "stage": "", "frac": None,
            "done": 0, "total": 0, "log": [], "outdir": "",
            "cancel": False, "started": 0.0, "ended": 0.0, "cut_started": 0.0,
            "preview": False, "speed": None}


STATE = fresh_state()


def _setup_path():
    """App macOS yang dibuka dari Finder tidak mewarisi PATH Terminal,
    jadi tambahkan lokasi Homebrew dan folder bin bawaan app."""
    extra = [] if os.name == "nt" else ["/opt/homebrew/bin", "/usr/local/bin"]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        extra.insert(0, os.path.join(base, "bin"))
    after = _win_ffmpeg_dirs() if os.name == "nt" else []
    have = set(os.environ.get("PATH", "").lower().split(os.pathsep))
    after = [d for d in after if d.lower() not in have]
    os.environ["PATH"] = os.pathsep.join(
        extra + [os.environ.get("PATH", "")] + after)


def _win_ffmpeg_dirs():
    """Di Windows, terminal/aplikasi yang sudah terbuka sebelum FFmpeg dipasang
    (mis. lewat winget) tidak melihat PATH baru. Baca PATH terkini dari registry
    dan cari lokasi pemasangan FFmpeg yang umum."""
    dirs = []
    try:
        import winreg
        for root, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                          (winreg.HKEY_LOCAL_MACHINE,
                           r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(root, key) as k:
                    val = winreg.QueryValueEx(k, "Path")[0]
                dirs += [os.path.expandvars(d) for d in val.split(";") if d]
            except OSError:
                pass
    except ImportError:
        pass
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        wg = Path(local) / "Microsoft" / "WinGet"
        dirs.append(str(wg / "Links"))
        dirs += [str(p.parent) for p in wg.glob("Packages/*FFmpeg*/*/bin/ffmpeg.exe")]
    for d in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin",
              os.path.expandvars(r"%USERPROFILE%\scoop\shims"), r"C:\ProgramData\chocolatey\bin"):
        dirs.append(d)
    return [d for d in dirs if os.path.isdir(d)]


_setup_path()


# ---------------------------------------------------------------- state utils
def log(msg):
    with LOCK:
        STATE["log"].append(msg)
        STATE["log"] = STATE["log"][-300:]


def set_stage(key, text, frac=None):
    with LOCK:
        STATE["stage_key"], STATE["stage"], STATE["frac"] = key, text, frac
        if key == "cut" and not STATE["cut_started"]:
            STATE["cut_started"] = time.time()


def set_frac(frac):
    with LOCK:
        STATE["frac"] = max(0.0, min(1.0, frac))


def snapshot():
    with LOCK:
        s = dict(STATE)
        s["log"] = list(STATE["log"])
    now = time.time()
    s["elapsed"] = ((s["ended"] or now) - s["started"]) if s["started"] else 0
    eta = None
    if s["running"] and s["stage_key"] == "cut" and s["frac"]:
        ce = now - s["cut_started"]
        if s["frac"] > 0.02 and ce > 3:
            eta = ce * (1 - s["frac"]) / s["frac"]
    s["eta"] = eta
    s["fallback"] = MODE["fallback"]
    return s


def check_cancel():
    if STATE["cancel"]:
        raise Cancelled()


# ---------------------------------------------------------------- ffmpeg utils
def decode_png(data):
    """Data URL / base64 -> bytes PNG, atau b'' jika tidak valid."""
    data = str(data or "")
    if "," in data:
        data = data.split(",", 1)[1]
    try:
        raw = base64.b64decode(data) if data else b""
    except ValueError:
        return b""
    return raw if raw.startswith(b"\x89PNG") else b""


def clean_path(s):
    s = s.strip().strip('"').strip("'")
    if os.name != "nt":
        s = s.replace("\\ ", " ")  # hasil drag file ke Terminal
    return Path(os.path.expanduser(s))


def probe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True, **NOWIN).stdout.strip()
    return float(out)


def probe_size(path):
    """Ukuran frame seperti yang dilihat filter ffmpeg (sudah memperhitungkan rotasi video HP)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json",
         "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
         str(path)],
        capture_output=True, text=True, check=True, **NOWIN).stdout
    st = json.loads(out)["streams"][0]
    w, h = int(st["width"]), int(st["height"])
    rot = st.get("tags", {}).get("rotate")
    for sd in st.get("side_data_list", []):
        if "rotation" in sd:
            rot = sd["rotation"]
    try:
        if abs(int(float(rot or 0))) % 180 == 90:
            w, h = h, w
    except ValueError:
        pass
    return w, h


def probe_sample_rate(path, default=48000):
    """Sample rate stream audio pertama, atau default jika tidak ada audio."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, **NOWIN).stdout.strip()
    try:
        return int(out.split()[0]) or default
    except (ValueError, IndexError):
        return default


def ffmpeg_major():
    """Versi utama ffmpeg (0 jika tidak terbaca)."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-version"],
                         capture_output=True, text=True, **NOWIN).stdout
    m = re.search(r"version\s+n?(\d+)\.", out)
    return int(m.group(1)) if m else 0


def has_audio(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, **NOWIN).stdout.strip()
    return bool(out)


# Format output: ukuran (lebar, tinggi) tujuan
FORMATS = {"9x16": (1080, 1920), "4x5": (1080, 1350),
           "1x1": (1080, 1080), "16x9": (1920, 1080)}
# Post-Processing Enhancement
ENH_SPEED, ENH_ZOOM, ENH_ROTATE, ENH_AMB_VOL = 1.035, 1.14, 0.012, 0.12  # rotasi dalam radian
# Rapatkan tempo: jeda hening lebih dari TRIM_MIN detik dipendekkan menjadi TRIM_KEEP detik
TRIM_MIN, TRIM_KEEP = 1.2, 0.3
SUB_W, SUB_H = 1080, 340  # ukuran kanvas subtitle dari UI (SUBW/SUBH di JS)


def _fit_blur(src, w, h, t):
    """Video utuh di tengah kotak w x h, sisa area diisi versi blur dari video itu sendiri."""
    bw, bh = max(16, w // 4 // 2 * 2), max(16, h // 4 // 2 * 2)
    return (f"{src}split[{t}a][{t}b];"
            f"[{t}a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"boxblur=10:2,scale={w}:{h},setsar=1[{t}bg];"
            f"[{t}b]scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"setsar=1[{t}fg];[{t}bg][{t}fg]overlay=(W-w)/2:(H-h)/2")


def _fill(src, w, h):
    """Penuhi kotak w x h, tepi yang berlebih dipotong."""
    return f"{src}scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"


def _backdrop(bg, fg, w, h):
    """Latar: video sumber memenuhi w x h, diblur & digelapkan; video utama di tengah atasnya."""
    # blur di 1/8 resolusi lalu diperbesar: tampilan setara boxblur=30:5 di 1080x1920,
    # tapi jauh lebih cepat (boxblur besar di resolusi penuh sangat lambat)
    bw, bh = max(16, w // 8 // 2 * 2), max(16, h // 8 // 2 * 2)
    return (f"{bg}scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
            f"crop={bw}:{bh},boxblur=4:5,eq=brightness=-0.18,scale={w}:{h}:flags=bilinear,"
            f"setsar=1[bdb];"
            f"{fg}scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"setsar=1[bdf];[bdb][bdf]overlay=(W-w)/2:(H-h)/2")


def episode_trims(silences, start, length):
    """Rentang yang dibuang [(a, b)] relatif ke awal episode: tiap jeda hening > TRIM_MIN
    detik disisakan TRIM_KEEP detik (separuh di awal, separuh di akhir jeda)."""
    out, h = [], TRIM_KEEP / 2
    for s, e in silences:
        a, b = max(s, start) - start, min(e, start + length) - start
        if b - a > TRIM_MIN:
            out.append((a + h, b - h))
    return out


def trim_map(rem, x):
    """Waktu x (relatif episode) setelah rentang rem dibuang."""
    return x - sum(min(max(x - a, 0.0), b - a) for a, b in rem)


def _trim_v(rem):
    """Filter video untuk membuang rentang rem (timeline harus mulai di 0)."""
    keep = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in rem)
    shift = "+".join(f"clip(T-{a:.3f},0,{b - a:.3f})" for a, b in rem)
    return f"select='not({keep})',setpts='PTS-({shift})/TB'"


def _trim_a(rem):
    keep = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in rem)
    shift = "+".join(f"clip(T-{a:.3f},0,{b - a:.3f})" for a, b in rem)
    return f"aselect='not({keep})',asetpts='PTS-({shift})/TB',aresample=async=1000"


def input_order(wm=None, label=None, sub=None, face=None, bgm=False, amb=False):
    """Indeks input ffmpeg. HARUS sama dengan urutan -i di run_job: 0=video, lalu
    watermark, label, subtitle, kamera, masker bulat, bingkai bulat, BGM, audio ambient
    (hanya yang aktif)."""
    circle = bool(face) and face["layout"] != "split" and face["shape"] == "circle"
    idx, k = {}, 1
    for key, on in (("wm", wm), ("label", label), ("sub", sub), ("face", face),
                    ("mask", circle), ("ring", circle and face["border"]), ("bgm", bgm),
                    ("amb", amb)):
        if on:
            idx[key], k = k, k + 1
    return idx


def build_filter(src_w, src_h, fmt="orig", fit="blur", wm=None, label=None,
                 sub=None, audio=None, face=None, enh=None, trim=None):
    """Susun filter_complex. Indeks input mengikuti input_order().
    wm: {"pos","size","op"}. label: {"size"} (tengah atas). sub: {"size"}.
    audio: {"orig","bgm","duck","has","bgm_file"}.
    face: {"layout": tl/tr/bl/br/split, "shape": rect/circle, "size", "border",
           "delay" (detik kamera mulai setelah awal episode), "audio", "vol", "duck"}.
    fit: "blur" / "fill" / "backdrop" (latar blur gelap 1080x1920, lihat _backdrop).
    enh: {"speed", "zoom", "rotate", "sr", "amb" (ada file ambient), "ambvol"} =
    Post-Processing Enhancement. Rotasi, zoom & warna hanya untuk video utama, grain setelah
    format; semuanya sebelum overlay PNG. Percepatan diterapkan di akhir rantai sehingga
    subtitle, label & kamera tetap sinkron.
    trim: rentang [(a, b)] relatif episode yang dibuang (Rapatkan tempo), diterapkan ke video,
    audio & kamera di awal rantai (subtitle dipetakan ulang di run_job).
    Hasil: (filter, audio_diubah). Video keluar di [v], audio di [a] jika audio_diubah."""
    I = input_order(wm, label, sub, face, bool(audio and audio["bgm_file"]),
                    bool(enh and enh["amb"]))
    chains, cur = [], "[0:v]"
    W, H = FORMATS.get(fmt, (src_w, src_h))
    portrait = H > W * 1.2
    d = face["delay"] if face else 0.0
    vt = f"setpts=PTS-STARTPTS,{_trim_v(trim)}," if trim else ""
    at = f"asetpts=PTS-STARTPTS,{_trim_a(trim)}," if trim else ""
    backdrop = fit == "backdrop" and fmt in FORMATS and not (face and face["layout"] == "split")
    if trim:
        chains.append(f"[0:v]{vt}null[t0]")
        cur = "[t0]"
    if backdrop:
        chains.append(f"{cur}split[bgraw][t1]")
        cur = "[t1]"
    if enh:
        z, r = enh["zoom"], enh["rotate"]
        # ukuran video utama di hasil akhir (agar rotasi tidak dikerjakan di resolusi penuh
        # bila nanti toh diperkecil, misalnya 1920x1080 di kanvas 1080x1920)
        sc = 1.0
        if fmt in FORMATS and not (face and face["layout"] == "split"):
            sc = (max if fit == "fill" else min)(W / src_w, H / src_h)
        tw, th = int(src_w * sc) // 2 * 2, int(src_h * sc) // 2 * 2
        pre = min(1.0, sc * z)
        # rotasi tipis + zoom tengah (menutup sudut hitam bekas rotasi), lalu ke ukuran tujuan
        # (genap, aman untuk yuv420p / encoder GPU) dan sedikit naikkan kontras & warna
        pw, ph = int(src_w * pre) // 2 * 2, int(src_h * pre) // 2 * 2
        cw, ch = int(pw / z) // 2 * 2, int(ph / z) // 2 * 2
        chains.append(f"{cur}" + (f"scale={pw}:{ph}," if pre < 1 else "")
                      + f"rotate={r}:ow=rotw({r}):oh=roth({r}),crop={cw}:{ch},"
                      f"scale={tw}:{th},setsar=1,eq=contrast=1.04:saturation=1.05[e0]")
        cur = "[e0]"

    if face and face["layout"] == "split":
        # layar terbagi: video utama di atas (atau kiri), kamera di bawah (atau kanan)
        fv = f"[{I['face']}:v]" + (f"tpad=start_duration={d:.3f}:color=black," if d > 0 else "")
        if trim:
            fv += vt
        if H >= W:
            h1 = H // 2 // 2 * 2
            chains.append(_fit_blur(cur, W, h1, "m") + "[p1]")
            chains.append(_fill(fv, W, H - h1) + "[p2]")
            chains.append("[p1][p2]vstack[f0]")
        else:
            w1 = W // 2 // 2 * 2
            chains.append(_fit_blur(cur, w1, H, "m") + "[p1]")
            chains.append(_fill(fv, W - w1, H) + "[p2]")
            chains.append("[p1][p2]hstack[f0]")
        cur = "[f0]"
    elif backdrop:
        chains.append(_backdrop("[bgraw]", cur, W, H) + "[f0]")
        cur = "[f0]"
    elif fmt in FORMATS:
        chains.append((_fill(cur, W, H) if fit == "fill" else _fit_blur(cur, W, H, "f")) + "[f0]")
        cur = "[f0]"
    if enh:  # grain halus di resolusi akhir, sebelum kamera & overlay PNG
        chains.append(f"{cur}noise=alls=3:allf=t+u[g0]")
        cur = "[g0]"

    if face and face["layout"] != "split":
        pw = max(32, int(W * face["size"] / 100) // 2 * 2)
        fv = f"[{I['face']}:v]setpts=PTS-STARTPTS+{d:.3f}/TB," + (_trim_v(trim) + "," if trim else "")
        if face["shape"] == "circle":
            chains.append(f"{fv}scale={pw}:{pw}:force_original_aspect_ratio=increase,"
                          f"crop={pw}:{pw},format=yuva420p[fc];"
                          f"[{I['mask']}:v]scale={pw}:{pw},format=gray[fm];[fc][fm]alphamerge[pip]")
            if face["border"]:
                chains.append(f"[{I['ring']}:v]scale={pw}:{pw},format=rgba[rg];"
                              f"[pip][rg]overlay=0:0:format=auto[pipr]")
                pip = "[pipr]"
            else:
                pip = "[pip]"
        else:
            b = max(2, int(W * 0.004) // 2 * 2) if face["border"] else 0
            chains.append(f"{fv}scale={pw}:-2"
                          + (f",pad=iw+{2 * b}:ih+{2 * b}:{b}:{b}:color=white" if b else "")
                          + "[pip]")
            pip = "[pip]"
        m = max(8, int(W * 0.03))
        # video vertikal: jauhi tombol Reels di atas dan caption di bawah
        mt, mb = (int(H * 0.09), int(H * 0.12)) if portrait else (m, m)
        if sub:  # kamera di pojok bawah naik ke atas area subtitle
            sw = max(16, int(min(W, H) * sub["size"] / 100) // 2 * 2)
            mb = (int(H * 0.2) if portrait else int(H * 0.05)) + sw * SUB_H // SUB_W
        xy = {"tl": f"{m}:{mt}", "tr": f"W-w-{m}:{mt}",
              "bl": f"{m}:H-h-{mb}"}.get(face["layout"], f"W-w-{m}:H-h-{mb}")
        chains.append(f"{cur}{pip}overlay={xy}:eof_action=pass:format=auto[f1]")
        cur = "[f1]"

    if wm:
        w = max(16, int(W * wm["size"] / 100) // 2 * 2)
        m = max(4, int(W * 0.02))
        xy = {
            "tl": f"{m}:{m}", "tr": f"W-w-{m}:{m}",
            "bl": f"{m}:H-h-{m}", "br": f"W-w-{m}:H-h-{m}",
            "c": "(W-w)/2:(H-h)/2",
        }.get(wm["pos"], f"W-w-{m}:H-h-{m}")
        alpha = min(1.0, max(0.05, wm["op"] / 100))
        chains.append(f"[{I['wm']}:v]scale={w}:-1,format=rgba,colorchannelmixer=aa={alpha:.2f}[wm];"
                      f"{cur}[wm]overlay={xy}:format=auto[o1]")
        cur = "[o1]"
    if label:
        w = max(16, int(W * label["size"] / 100) // 2 * 2)
        # video vertikal: turunkan sedikit agar tidak tertutup tombol Reels di atas
        m = int(H * 0.09) if portrait else max(8, int(W * 0.03))
        chains.append(f"[{I['label']}:v]scale={w}:-1,format=rgba[lb];"
                      f"{cur}[lb]overlay=(W-w)/2:{m}:format=auto[o2]")
        cur = "[o2]"
    if sub:
        w = max(16, int(min(W, H) * sub["size"] / 100) // 2 * 2)
        # video vertikal: naikkan agar tidak tertutup caption & tombol Reels di bawah
        m = int(H * 0.2) if portrait else int(H * 0.05)
        chains.append(f"[{I['sub']}:v]scale={w}:-1,format=rgba[sb];"
                      f"{cur}[sb]overlay=(W-w)/2:H-h-{m}:format=auto[o3]")
        cur = "[o3]"
    chains.append(f"{cur}setpts=PTS/{enh['speed']}[v]" if enh else f"{cur}null[v]")

    aout = False
    afin = "[a0]" if enh else "[a]"  # dengan enhancement, audio masih diproses setelah ini
    if audio:
        norm = "aformat=sample_rates=48000:channel_layouts=stereo"
        src = {}  # sumber audio yang dicampur: o=asli, f=suara kamera, b=musik/narasi
        if audio["has"] and audio["orig"] > 0:
            chains.append(f"[0:a]{at}volume={audio['orig'] / 100:.2f},{norm}[ao]")
            src["o"] = "[ao]"
        if face and face["audio"]:
            dl = f"adelay=delays={int(d * 1000)}:all=1," if d > 0 else ""
            chains.append(f"[{I['face']}:a]asetpts=PTS-STARTPTS,{dl}"
                          + (_trim_a(trim) + "," if trim else "") + f"volume={face['vol'] / 100:.2f},{norm}[af]")
            src["f"] = "[af]"
        if audio["bgm_file"]:
            chains.append(f"[{I['bgm']}:a]volume={audio['bgm'] / 100:.2f},{norm}[ab]")
            src["b"] = "[ab]"
        if audio["duck"] and "o" in src and "b" in src:
            # musik mengecil otomatis saat audio asli berbunyi
            chains.append("[ao]asplit[ao1][sco];[ab][sco]sidechaincompress=threshold=0.03:"
                          "ratio=8:attack=20:release=400[ab1]")
            src["o"], src["b"] = "[ao1]", "[ab1]"
        others = [k for k in ("o", "b") if k in src]
        if face and face["audio"] and face["duck"] and others:
            # audio asli & musik mengecil otomatis saat kamu bicara
            keys = "".join(f"[kf{k}]" for k in others)
            chains.append(f"[af]asplit={len(others) + 1}[af1]{keys}")
            src["f"] = "[af1]"
            for k in others:
                chains.append(f"{src[k]}[kf{k}]sidechaincompress=threshold=0.02:ratio=10:"
                              f"attack=15:release=500[{k}d]")
                src[k] = f"[{k}d]"
        ins = list(src.values())
        if len(ins) > 1:
            chains.append("".join(ins) + f"amix=inputs={len(ins)}:duration=longest:"
                          f"dropout_transition=0:normalize=0{afin}")
            aout = True
        elif ins:
            chains.append(f"{ins[0]}anull{afin}")
            aout = True
        elif audio["has"]:
            chains.append(f"[0:a]{at}volume=0{afin}")
            aout = True
    if enh:
        # percepat + naikkan nada lewat sample rate asli (seperti memutar pita lebih cepat),
        # geser sedikit profil vokal dengan EQ lalu lebarkan stereo
        sr = enh["sr"]
        sfmt = f"aformat=sample_rates={sr}:channel_layouts=stereo"
        if aout:
            chains.append(f"[a0]aresample={sr},asetrate={round(sr * enh['speed'])},"
                          f"aresample={sr},{sfmt},"
                          "equalizer=f=300:t=q:w=1:g=-2,equalizer=f=3200:t=q:w=1:g=2,"
                          f"stereotools=mlev=0.95:slev=1.08,{sfmt}"
                          + ("[a1]" if enh["amb"] else "[a]"))
        if enh["amb"]:
            chains.append(f"[{I['amb']}:a]volume={enh['ambvol']:.2f},{sfmt}"
                          + ("[am]" if aout else "[a]"))
            if aout:
                chains.append("[a1][am]amix=inputs=2:duration=first:"
                              "dropout_transition=0:normalize=0[a]")
            aout = True
    return ";".join(chains), aout


def write_png(path, size, channels, fn):
    """PNG sederhana tanpa Pillow. fn(x, y) -> tuple byte sebanyak channels (1=abu, 4=RGBA)."""
    import struct
    import zlib
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            rows.extend(fn(x, y))

    def chunk(t, data):
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)

    ctype = {1: 0, 4: 6}[channels]
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\n"
                           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, ctype, 0, 0, 0))
                           + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b""))


def make_circle_pngs(folder, size=320):
    """mask.png (lingkaran untuk alphamerge) dan ring.png (bingkai putih), tepi halus."""
    c, r, t = (size - 1) / 2, size / 2, size * 0.035

    def edge(v):
        return max(0, min(255, int(v * 255)))

    write_png(os.path.join(folder, "mask.png"), size, 1,
              lambda x, y: (edge(r - math.hypot(x - c, y - c)),))
    write_png(os.path.join(folder, "ring.png"), size, 4,
              lambda x, y: (255, 255, 255, edge(min(r - (dd := math.hypot(x - c, y - c)),
                                                    dd - (r - t) + 1))))


# ---------------------------------------------------------------- subtitle & nama
def parse_srt(path):
    """File .srt -> [{"s","e","t"}] (detik). Tag HTML/ASS sederhana dibuang."""
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    ts = r"(\d+):(\d+):(\d+)[,.](\d+)"
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("\r\n", "\n")):
        lines = [x for x in block.strip().split("\n")]
        for k, line in enumerate(lines):
            m = re.search(ts + r"\s*-->\s*" + ts, line)
            if not m:
                continue
            g = [int(x) for x in m.groups()]
            s = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 10 ** len(m.group(4))
            e = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 10 ** len(m.group(8))
            t = "\n".join(lines[k + 1:])
            t = re.sub(r"<[^>]+>|\{\\[^}]*\}", "", t).strip()
            if t and e > s:
                cues.append({"s": round(s, 3), "e": round(e, 3), "t": t})
            break
    cues.sort(key=lambda c: c["s"])
    return cues


def write_sub_list(path, cues, start, length):
    """Daftar concat (ffconcat) subtitle untuk satu episode.
    cues: [(mulai, selesai, nama_png)] terurut, waktu relatif ke video asli."""
    lines, t = ["ffconcat version 1.0"], 0.0

    def add(name, d):
        if d > 0.001:
            lines.extend([f"file '{name}'", f"duration {d:.3f}"])

    for s, e, name in cues:
        s, e = max(s - start, t), min(e - start, length)
        if e <= s:
            continue
        add("blank.png", s - t)
        add(name, e - s)
        t = e
    add("blank.png", max(length - t, 0.0) + 1.0)
    lines.append("file 'blank.png'")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def fill(tpl, ctx):
    """Ganti {kunci} di templat. Kurung kurawal lain dibiarkan apa adanya."""
    return re.sub(r"\{(\w+)\}", lambda m: str(ctx.get(m.group(1), m.group(0))), tpl)


def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip().strip(".")
    return s[:150] or "part"


def hms(sec):
    sec = int(round(sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def write_metadata(outdir, rows):
    """metadata_upload.csv (UTF-8 BOM agar terbaca Excel) dan metadata_upload.txt."""
    import csv
    keys = ["part", "file", "mulai", "selesai", "durasi", "caption", "komentar_sematan"]
    with open(outdir / "metadata_upload.csv", "w", newline="", encoding="utf-8-sig") as f:
        wr = csv.DictWriter(f, fieldnames=keys)
        wr.writeheader()
        wr.writerows(rows)
    parts = []
    for r in rows:
        parts.append(f"===== PART {r['part']} =====\n"
                     f"File   : {r['file']}\n"
                     f"Bagian : {r['mulai']} - {r['selesai']} ({r['durasi']})\n\n"
                     f"[CAPTION]\n{r['caption']}\n\n"
                     f"[KOMENTAR SEMATAN]\n{r['komentar_sematan']}\n")
    (outdir / "metadata_upload.txt").write_text("\n".join(parts), encoding="utf-8")


def _hw_works(enc):
    """Coba encode 1 frame: encoder bisa ada di build ffmpeg tapi GPU-nya tidak ada."""
    try:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "color=s=256x256:d=0.1", "-frames:v", "1", "-pix_fmt", "yuv420p",
             "-c:v", enc, "-f", "null", "-"],
            capture_output=True, timeout=20, **NOWIN).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pick_hw_encoder():
    """Encoder H.264 hardware yang benar-benar jalan di komputer ini:
    VideoToolbox (Mac) atau NVENC/QSV/AMF (Windows)."""
    cands = ["h264_videotoolbox"] if sys.platform == "darwin" \
        else ["h264_nvenc", "h264_qsv", "h264_amf"]
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                         capture_output=True, text=True, **NOWIN).stdout
    return next((c for c in cands if c in out and _hw_works(c)), None)


def find_silences(path, dur, noise_db=-35, min_dur=0.4):
    """Rentang jeda hening [(mulai, selesai)] dalam detik. Sambil melaporkan progres analisis."""
    cmd = ["ffmpeg", "-hide_banner", "-i", str(path), "-vn",
           "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}",
           "-f", "null", "-"]
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True,
                         errors="replace", **NOWIN)
    PROC["p"] = p
    starts, ranges = [], []
    for line in p.stderr:
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            starts.append(max(0.0, float(m.group(1))))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and starts:
            ranges.append((starts.pop(), float(m.group(1))))
        tm = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", line)
        if tm and dur > 0:
            t = int(tm.group(1)) * 3600 + int(tm.group(2)) * 60 + float(tm.group(3))
            set_frac(t / dur)
        if STATE["cancel"]:
            p.terminate()
            break
    p.wait()
    check_cancel()
    return ranges


def keyframes(path):
    """Daftar waktu keyframe video (detik), tanpa decode jadi cukup cepat."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, **NOWIN).stdout
    kfs = []
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                kfs.append(float(parts[0]))
            except ValueError:
                pass
    return sorted(kfs)


def make_cuts(duration, n, silences, window):
    cuts = [duration * i / n for i in range(n + 1)]
    if silences:
        for i in range(1, n):
            near = min(silences, key=lambda s: abs(s - cuts[i]))
            if abs(near - cuts[i]) <= window:
                cuts[i] = near
    return cuts


def fmt_dur(sec):
    sec = int(round(sec))
    return f"{sec // 60} mnt {sec % 60} dtk" if sec >= 60 else f"{sec} dtk"


# ---------------------------------------------------------------- main job
def run_job(p):
    tmp_png = None
    label_dir = None
    sub_dir = None
    face_dir = None
    tmp_dir = tempfile.mkdtemp(prefix="epjob_")
    out = None
    try:
        set_stage("prepare", "Memeriksa video…")
        src = clean_path(p["path"])
        if not src.is_file():
            raise ValueError(f"File video tidak ditemukan: {src}")
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            _setup_path()  # mungkin baru dipasang saat aplikasi sudah berjalan
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise ValueError(
                    f"{tool} tidak ditemukan. Windows: winget install Gyan.FFmpeg "
                    "(lalu tutup & buka lagi terminal/aplikasi). Mac: brew install ffmpeg")

        dur = probe_duration(src)
        if p.get("by") == "minutes":
            n = max(1, math.ceil(dur / (float(p["minutes"]) * 60)))
        else:
            n = max(1, int(float(p["episodes"])))
        log(f"Durasi {dur/60:.1f} menit -> {n} part")

        # --- watermark: logo (file gambar) atau teks (PNG dari jendela aplikasi)
        wmtype = p.get("wmtype") or ("logo" if str(p.get("wm", "")).strip() else "none")
        wm_file = None
        if wmtype == "logo":
            wm_file = clean_path(p.get("wm", ""))
            if not wm_file.is_file():
                raise ValueError(f"File logo tidak ditemukan: {wm_file}")
        elif wmtype == "text":
            raw = decode_png(p.get("wmpng", ""))
            if not raw:
                raise ValueError("Teks watermark kosong atau tidak valid")
            fd, tmp_png = tempfile.mkstemp(suffix=".png")
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            wm_file = Path(tmp_png)

        # --- label episode (satu gambar PNG per episode, dibuat di jendela aplikasi)
        label_files = []
        labels = p.get("labels") or []
        if labels:
            if len(labels) != n:
                raise ValueError("Jumlah label tidak sama dengan jumlah part")
            label_dir = tempfile.mkdtemp(prefix="eplabel_")
            for i, d in enumerate(labels):
                raw = decode_png(d)
                if not raw:
                    raise ValueError("Gambar label part tidak valid")
                fp = os.path.join(label_dir, f"l{i}.png")
                with open(fp, "wb") as f:
                    f.write(raw)
                label_files.append(fp)
            log(f"Label part aktif ({n} gambar)")

        # --- subtitle: satu PNG per teks unik (dibuat di jendela aplikasi)
        sub_cues = []
        if p.get("subs"):
            imgs = p.get("subimgs") or []
            sub_dir = tempfile.mkdtemp(prefix="epsub_")
            blank = decode_png(p.get("subblank"))
            if not blank:
                raise ValueError("Gambar subtitle tidak valid")
            Path(sub_dir, "blank.png").write_bytes(blank)
            for k, d in enumerate(imgs):
                raw = decode_png(d)
                if not raw:
                    raise ValueError("Gambar subtitle tidak valid")
                Path(sub_dir, f"s{k}.png").write_bytes(raw)
            for q in p["subs"]:
                k = int(q["i"])
                if 0 <= k < len(imgs):
                    sub_cues.append((float(q["s"]), float(q["e"]), f"s{k}.png"))
            sub_cues.sort()
            log(f"Subtitle aktif ({len(sub_cues)} baris)")

        # --- audio: volume asli + musik latar / narasi
        bgm = None
        if str(p.get("bgm", "")).strip():
            bgm = clean_path(p["bgm"])
            if not bgm.is_file():
                raise ValueError(f"File audio tidak ditemukan: {bgm}")
        # --- Post-Processing Enhancement: kecepatan/nada, rotasi/zoom, warna, grain, EQ, ambient
        enh = None
        if p.get("enh"):
            amb = None
            if str(p.get("amb", "")).strip():
                amb = clean_path(p["amb"])
                if not amb.is_file():
                    raise ValueError(f"File audio ambient tidak ditemukan: {amb}")
            sr = probe_sample_rate(src)
            enh = {"speed": ENH_SPEED, "zoom": ENH_ZOOM, "rotate": ENH_ROTATE, "sr": sr,
                   "amb": bool(amb), "ambvol": ENH_AMB_VOL}
            log(f"Post-Processing Enhancement aktif: kecepatan {ENH_SPEED}x (audio {sr} Hz), "
                f"rotasi {math.degrees(ENH_ROTATE):.1f}°, zoom {ENH_ZOOM}x, kontras +4%, "
                "saturasi +5%, grain, EQ vokal, stereo lebar"
                + (f", audio ambient {ENH_AMB_VOL * 100:.0f}%" if amb else ""))
        speed = enh["speed"] if enh else 1.0
        backdrop = bool(p.get("backdrop"))
        tighten = bool(p.get("tighten"))
        if tighten:
            log(f"Rapatkan tempo: jeda hening > {TRIM_MIN:g} dtk dipendekkan jadi {TRIM_KEEP:g} dtk")
        # --- kamera wajah (picture-in-picture): rekaman diri sendiri untuk ulasan / reaksi
        face_file, face = None, None
        if str(p.get("face", "")).strip():
            face_file = clean_path(p["face"])
            if not face_file.is_file():
                raise ValueError(f"File kamera wajah tidak ditemukan: {face_file}")
            face_dur = probe_duration(face_file)
            fvol = max(0.0, min(200.0, float(p.get("fvol", 100))))
            layout = p.get("facelayout") if p.get("facelayout") in \
                ("tl", "tr", "bl", "br", "split") else "br"
            face = {"layout": layout,
                    "shape": "circle" if p.get("faceshape") == "circle" else "rect",
                    "size": max(10.0, min(60.0, float(p.get("facesize", 30)))),
                    "border": bool(p.get("faceborder")),
                    "audio": fvol > 0 and has_audio(face_file), "vol": fvol,
                    "duck": bool(p.get("faceduck")), "delay": 0.0}
            face_at = float(p.get("facestart", 0) or 0)  # detik video utama saat kamera mulai
            log(f"Kamera wajah aktif ({face_dur/60:.1f} menit, mulai di detik {face_at:g} video)")
            if face["layout"] != "split" and face["shape"] == "circle":
                face_dir = tempfile.mkdtemp(prefix="epface_")
                make_circle_pngs(face_dir)

        ovol = max(0.0, min(200.0, float(p.get("ovol", 100))))
        bvol = max(0.0, min(200.0, float(p.get("bvol", 100))))
        audio = None
        if bgm or ovol != 100 or (face and face["audio"]) or enh or tighten:
            audio = {"orig": ovol, "bgm": bvol, "duck": bool(p.get("duck")),
                     "has": has_audio(src), "bgm_file": bool(bgm)}
            log(f"Audio asli {ovol:.0f}%" + (f", musik/narasi {bvol:.0f}%" if bgm else "")
                + (f", suara kamera {face['vol']:.0f}%" if face and face["audio"] else ""))

        fmt = p.get("fmt") if p.get("fmt") in FORMATS else "orig"
        fit = p.get("fit", "blur")
        if backdrop:
            fmt, fit = "9x16", "backdrop"
            if face and face["layout"] == "split":
                log("Latar blur 1080x1920 tidak dipakai bersama kamera layar terbagi")
            else:
                log("Latar blur 1080x1920 aktif (Blurred Backdrop Canvas)")
        if fmt != "orig":
            log(f"Format output {FORMATS[fmt][0]}x{FORMATS[fmt][1]}")

        reencode = bool(wm_file or label_files or sub_cues or audio or face or enh or tighten
                        or fmt != "orig")
        src_w = src_h = 0
        if reencode:
            src_w, src_h = probe_size(src)

        def make_filter(face_ep, trim):
            """filter_complex untuk satu episode (posisi kamera & jeda bisa berbeda tiap episode)."""
            return build_filter(
                src_w, src_h, fmt, fit,
                {"pos": p.get("wmpos", "br"), "size": float(p.get("wmsize", 15)),
                 "op": float(p.get("wmop", 80))} if wm_file else None,
                {"size": float(p.get("lbsize", 30))} if label_files else None,
                {"size": float(p.get("subsize", 100))} if sub_cues else None,
                audio, face_ep, enh, trim)

        mode = p.get("mode", "copy")
        if reencode and mode == "copy":
            mode = "hw"
            log("Format/watermark/label/subtitle/audio/kamera/enhancement/tempo butuh re-encode: "
                "mode cepat diganti ke mode GPU")

        preview = bool(p.get("preview"))
        with LOCK:
            STATE["preview"] = preview
        if preview:
            log(f"Pratinjau cepat: hanya {PREVIEW_SEC} detik pertama tiap part")

        # --- analisis titik potong
        silences, pauses = [], []
        snap = bool(p.get("snap")) and not preview
        if snap or tighten:
            set_stage("analyze", "Mencari jeda hening…", 0.0)
            ranges = find_silences(src, dur, min_dur=0.4 if snap else TRIM_MIN)
            if snap:
                silences = [(a + b) / 2 for a, b in ranges]
                log(f"Ditemukan {len(silences)} jeda hening")
            if tighten:
                pauses = [(a, b) for a, b in ranges if b - a > TRIM_MIN]
                log(f"Ditemukan {len(pauses)} jeda panjang (> {TRIM_MIN:g} dtk)")
        check_cancel()

        cuts = make_cuts(dur, n, silences, float(p.get("window", 20)))

        if mode == "copy" and not preview:
            set_stage("analyze", "Menyelaraskan titik potong ke keyframe…", None)
            log("Mode cepat: menyelaraskan titik potong ke keyframe...")
            kfs = keyframes(src)
            if len(kfs) > 1:
                uniq = [0.0]
                for c in cuts[1:-1]:
                    k = min(kfs, key=lambda x: abs(x - c))
                    if uniq[-1] + 1 < k < dur - 1:
                        uniq.append(k)
                uniq.append(dur)
                cuts = uniq
                if len(cuts) - 1 != n:
                    log(f"Keyframe jarang, jumlah part menjadi {len(cuts) - 1}")
                    n = len(cuts) - 1
        check_cancel()

        outdir = clean_path(p["outdir"]) if str(p.get("outdir", "")).strip() \
            else src.parent / f"{src.stem}_parts"
        outdir.mkdir(parents=True, exist_ok=True)
        with LOCK:
            STATE["outdir"] = str(outdir)
            STATE["total"] = n
            STATE["done"] = 0

        hw_enc = pick_hw_encoder() if mode == "hw" else None
        fc_flag = "-filter_complex_script" if 0 < ffmpeg_major() < 7 else "-/filter_complex"
        if mode == "hw":
            log(f"Encoder GPU: {hw_enc}" if hw_enc
                else "Encoder GPU tidak ditemukan, memakai libx264")

        try:
            first = int(float(p.get("start", 1)))
        except ValueError:
            first = 1
        judul = str(p.get("judul", "")).strip()
        nametpl = str(p.get("nametpl", "")).strip() or "{nama}_part{nn}"
        if "{n}" not in nametpl and "{nn}" not in nametpl:
            nametpl += "_{nn}"
        pad = max(2, len(str(first + n - 1)))
        rows = []
        set_stage("cut", f"Memotong part 1 dari {n}…", 0.0)
        for i in range(n):
            check_cancel()
            start, length = cuts[i], cuts[i + 1] - cuts[i]
            ext = src.suffix if mode == "copy" else ".mp4"
            rlen = min(length, PREVIEW_SEC) if preview else length
            trim = episode_trims(pauses, start, rlen) if pauses else []
            cut = sum(b - a for a, b in trim)
            if trim:
                log(f"Part {i+1}: {len(trim)} jeda dirapatkan (-{cut:.1f} dtk)")
            # durasi hasil (lebih pendek jika jeda dirapatkan / enhancement mempercepat)
            olen = (rlen - cut) / speed
            tag = "_pratinjau" if preview else ""
            no = first + i
            fname = safe_name(fill(nametpl, {"nama": src.stem, "judul": judul or src.stem,
                                             "n": no, "nn": f"{no:0{pad}d}"}))
            out = outdir / f"{fname}{tag}{ext}"

            base = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start:.3f}", "-i", str(src)]
            if wm_file:
                base += ["-i", str(wm_file)]
            if label_files:
                base += ["-i", label_files[i]]
            if sub_cues:
                lst = os.path.join(sub_dir, f"ep{i}.ffconcat")
                cues = [(start + trim_map(trim, s - start), start + trim_map(trim, e - start), f)
                        for s, e, f in sub_cues] if trim else sub_cues
                write_sub_list(lst, cues, start, rlen - cut)
                base += ["-f", "concat", "-safe", "0", "-i", lst]
            # kamera: bagian rekaman yang sejajar dengan episode ini (bisa mulai di tengah)
            face_ep = None
            if face:
                off = start - face_at
                face_ss, delay = (off, 0.0) if off >= 0 else (0.0, -off)
                if face_ss < face_dur - 0.05 and delay < rlen - 0.05:
                    face_ep = dict(face, delay=delay)
                    base += ["-ss", f"{face_ss:.3f}", "-i", str(face_file)]
                    I = input_order(face=face_ep)
                    if "mask" in I:
                        base += ["-i", os.path.join(face_dir, "mask.png")]
                    if "ring" in I:
                        base += ["-i", os.path.join(face_dir, "ring.png")]
                else:
                    log(f"Part {i+1}: di luar rekaman kamera, tanpa kamera wajah")
            if audio and audio["bgm_file"]:
                base += ["-stream_loop", "-1", "-i", str(bgm)]
            if enh and enh["amb"]:
                base += ["-stream_loop", "-1", "-i", str(amb)]
            base += ["-t", f"{olen:.3f}"]
            if reencode:
                vfilter, aout = make_filter(face_ep, trim)
                if len(vfilter) > 8000:  # banyak jeda: hindari batas panjang perintah Windows
                    fpath = os.path.join(tmp_dir, f"ep{i}.filter")
                    Path(fpath).write_text(vfilter, encoding="utf-8")
                    base += [fc_flag, fpath]
                else:
                    base += ["-filter_complex", vfilter]
                base += ["-map", "[v]",
                         "-map", "[a]" if aout else "0:a?", "-pix_fmt", "yuv420p"]
            enc_sw = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                      "-c:a", "aac", "-b:a", "160k"]
            if mode == "copy":
                attempts = [["-c", "copy", "-avoid_negative_ts", "make_zero"]]
            elif mode == "hw" and hw_enc:
                attempts = [["-c:v", hw_enc, "-b:v", "6M",
                             "-c:a", "aac", "-b:a", "160k"], enc_sw]
            else:
                attempts = [enc_sw]

            log(f"Part {i+1}/{n}: {cuts[i]/60:.1f}m - {cuts[i+1]/60:.1f}m")
            set_stage("cut", f"Memotong part {i+1} dari {n}…", i / n)
            tail = []
            for a, args in enumerate(attempts):
                tail = []
                pr = subprocess.Popen(
                    base + args + ["-map_metadata", "-1", "-fflags", "+bitexact",
                                   "-progress", "pipe:1", "-nostats", str(out)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", **NOWIN)
                PROC["p"] = pr
                for line in pr.stdout:
                    line = line.strip()
                    m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
                    if m:
                        t = int(m.group(1)) / 1e6
                        set_frac((i + min(1.0, t / max(olen, 0.1))) / n)
                    elif line.startswith("speed="):
                        sm = re.match(r"speed=\s*([\d.]+)x", line)
                        if sm:
                            with LOCK:
                                STATE["speed"] = float(sm.group(1))
                    elif line and not re.match(r"^[A-Za-z_0-9]+=", line):
                        tail.append(line)
                pr.wait()
                check_cancel()
                if pr.returncode == 0:
                    break
                if a + 1 < len(attempts):
                    log("Encoder GPU gagal, beralih ke libx264")
                    hw_enc = None
                    set_frac(i / n)
            else:
                raise RuntimeError(
                    f"ffmpeg gagal di part {i+1}: {' '.join(tail[-3:])[-300:]}")
            with LOCK:
                STATE["done"] = i + 1
            set_frac((i + 1) / n)
            rows.append({"no": no, "file": out.name, "start": start, "end": start + length,
                         "dur": olen})

        if p.get("meta") and not preview:
            last = first + n - 1
            link = str(p.get("link", "")).strip()
            meta = []
            for r in rows:
                ctx = {"n": r["no"], "nn": f"{r['no']:0{pad}d}", "total": last,
                       "judul": judul, "file": r["file"], "link_afiliasi": link,
                       "ep_berikutnya": r["no"] + 1 if r["no"] < last else ""}
                cmt = p.get("cmtlast") if r["no"] == last and str(p.get("cmtlast", "")).strip() \
                    else p.get("cmttpl", "")
                meta.append({"part": r["no"], "file": r["file"],
                             "mulai": hms(r["start"]), "selesai": hms(r["end"]),
                             "durasi": hms(r["dur"]),
                             "caption": fill(str(p.get("captpl", "")), ctx).strip(),
                             "komentar_sematan": fill(str(cmt or ""), ctx).strip()})
            write_metadata(outdir, meta)
            log("Metadata tersimpan: metadata_upload.csv dan metadata_upload.txt")

        log("Selesai.")
        with LOCK:
            STATE["result"] = "ok"
            STATE["stage"], STATE["stage_key"], STATE["frac"] = "Selesai", "done", 1.0
    except Cancelled:
        if out and out.exists():
            out.unlink(missing_ok=True)
        log("Dibatalkan oleh pengguna.")
        with LOCK:
            STATE["result"] = "cancel"
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: {e}")
        with LOCK:
            STATE["result"], STATE["error"] = "error", str(e)
    finally:
        if tmp_png:
            try:
                os.unlink(tmp_png)
            except OSError:
                pass
        if label_dir:
            shutil.rmtree(label_dir, ignore_errors=True)
        for d in (sub_dir, face_dir, tmp_dir):
            if d:
                shutil.rmtree(d, ignore_errors=True)
        with LOCK:
            STATE["running"] = False
            STATE["ended"] = time.time()


def open_folder(path):
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    elif os.name == "nt":
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", path])


# Dialog pilih file untuk mode browser: dibuka oleh server (di komputer yang sama),
# lewat alat bawaan OS, karena browser tidak memberi path lengkap file.
PICK_KINDS = {
    "pick_file": ("Video", ["mp4", "mkv", "mov", "avi", "webm", "m4v"]),
    "pick_logo": ("Gambar", ["png", "jpg", "jpeg", "webp"]),
    "pick_audio": ("Audio", ["mp3", "m4a", "aac", "wav", "ogg", "flac"]),
    "pick_srt": ("Subtitle", ["srt"]),
    "pick_folder": ("Folder", None),
}
PICK_LOCK = threading.Lock()


def _win_front(tid, stop):
    """Bawa dialog milik thread `tid` ke paling depan. Windows melarang proses latar
    (server ini) merebut fokus, sehingga tanpa ini dialog muncul di belakang browser."""
    import ctypes
    from ctypes import wintypes as W
    u = ctypes.windll.user32
    u.GetForegroundWindow.restype = W.HWND
    found = []
    cb = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)(
        lambda h, _l: (found.append(h) if u.IsWindowVisible(h) else None) is None)
    for _ in range(200):  # maks. ~10 detik
        if stop.is_set():
            return
        found.clear()
        u.EnumThreadWindows(tid, cb, 0)
        if found:
            h = found[0]
            fg = u.GetForegroundWindow()
            ftid = u.GetWindowThreadProcessId(fg, None) if fg else 0
            if ftid and ftid != tid:
                u.AttachThreadInput(ftid, tid, True)
            u.SetWindowPos(h, W.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # TOPMOST
            u.ShowWindow(h, 5)
            u.BringWindowToTop(h)
            u.SetForegroundWindow(h)
            if ftid and ftid != tid:
                u.AttachThreadInput(ftid, tid, False)
            return
        time.sleep(0.05)


def _win_pick(label, exts):
    import ctypes
    from ctypes import wintypes as W
    tid = ctypes.windll.kernel32.GetCurrentThreadId()
    try:  # dialog tajam di layar HiDPI
        ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass
    stop = threading.Event()
    threading.Thread(target=_win_front, args=(tid, stop), daemon=True).start()
    try:
        if exts:
            class OFN(ctypes.Structure):
                _fields_ = [
                    ("lStructSize", W.DWORD), ("hwndOwner", W.HWND), ("hInstance", W.HINSTANCE),
                    ("lpstrFilter", W.LPCWSTR), ("lpstrCustomFilter", W.LPWSTR),
                    ("nMaxCustFilter", W.DWORD), ("nFilterIndex", W.DWORD),
                    ("lpstrFile", W.LPWSTR), ("nMaxFile", W.DWORD),
                    ("lpstrFileTitle", W.LPWSTR), ("nMaxFileTitle", W.DWORD),
                    ("lpstrInitialDir", W.LPCWSTR), ("lpstrTitle", W.LPCWSTR),
                    ("Flags", W.DWORD), ("nFileOffset", W.WORD), ("nFileExtension", W.WORD),
                    ("lpstrDefExt", W.LPCWSTR), ("lCustData", W.LPARAM),
                    ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", W.LPCWSTR),
                    ("pvReserved", ctypes.c_void_p), ("dwReserved", W.DWORD),
                    ("FlagsEx", W.DWORD)]
            pat = ";".join("*." + e for e in exts)
            flt = ctypes.create_unicode_buffer(
                f"{label} ({pat})\0{pat}\0Semua file (*.*)\0*.*\0\0")
            buf = ctypes.create_unicode_buffer(4096)
            o = OFN()
            o.lStructSize = ctypes.sizeof(OFN)
            o.lpstrFilter = ctypes.cast(flt, W.LPCWSTR)
            o.lpstrFile = ctypes.cast(buf, W.LPWSTR)
            o.nMaxFile = 4096
            o.lpstrTitle = f"Pilih file {label.lower()}"
            # OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR
            o.Flags = 0x00080000 | 0x00001000 | 0x00000800 | 0x00000008
            ok = ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(o))
            return buf.value if ok else ""

        class BI(ctypes.Structure):
            _fields_ = [("hwndOwner", W.HWND), ("pidlRoot", ctypes.c_void_p),
                        ("pszDisplayName", W.LPWSTR), ("lpszTitle", W.LPCWSTR),
                        ("ulFlags", W.UINT), ("lpfn", ctypes.c_void_p),
                        ("lParam", W.LPARAM), ("iImage", ctypes.c_int)]
        shell = ctypes.windll.shell32
        shell.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, W.LPWSTR]
        ctypes.windll.ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.ole32.OleInitialize(None)
        name = ctypes.create_unicode_buffer(260)
        b = BI()
        b.pszDisplayName = ctypes.cast(name, W.LPWSTR)
        b.lpszTitle = "Pilih folder output"
        b.ulFlags = 0x0001 | 0x0040  # BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE
        pidl = shell.SHBrowseForFolderW(ctypes.byref(b))
        if not pidl:
            return ""
        out = ctypes.create_unicode_buffer(4096)
        shell.SHGetPathFromIDListW(pidl, out)
        ctypes.windll.ole32.CoTaskMemFree(pidl)
        return out.value
    finally:
        stop.set()


def native_pick(kind):
    label, exts = PICK_KINDS[kind]
    if os.name == "nt":
        if not PICK_LOCK.acquire(blocking=False):
            raise RuntimeError("dialog lain masih terbuka")
        try:
            return _win_pick(label, exts)
        finally:
            PICK_LOCK.release()
    if sys.platform == "darwin":
        if exts:
            types = ",".join(f'"{e}"' for e in exts)
            what = f"choose file of type {{{types}}}"
        else:
            what = "choose folder"
        cmd = ["osascript", "-e", "activate", "-e", f"POSIX path of ({what})"]
    else:
        cmd = ["zenity", "--file-selection"]
        cmd += ["--file-filter", f"{label} | " + " ".join("*." + e for e in exts)] if exts \
            else ["--directory"]
    with PICK_LOCK:
        r = subprocess.run(cmd, capture_output=True, **NOWIN)
    out = r.stdout.decode("utf-8", "replace").strip()
    return out.splitlines()[-1].strip() if r.returncode == 0 and out else ""


# ---------------------------------------------------------------- UI
HTML = r"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Episode Splitter</title>
<style>
:root{--bg:#fff;--fg:#1a1a1a;--mut:#6b6b6b;--line:#d9d9d9;--acc:#2563eb;--card:#f5f5f7;
--ok:#15803d;--okbg:#e8f5ec;--err:#b91c1c;--errbg:#fdecec}
@media(prefers-color-scheme:dark){:root{--bg:#141414;--fg:#eee;--mut:#9a9a9a;--line:#333;--acc:#60a5fa;--card:#1d1d1f;
--ok:#4ade80;--okbg:#12281a;--err:#f87171;--errbg:#2c1515}}
*{box-sizing:border-box}
body{font:15px system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg);max-width:660px;margin:26px auto;padding:0 18px 48px}
h1{font-size:22px;margin:0 0 2px}.lead{color:var(--mut);margin:0 0 6px}
label.t{display:block;margin:16px 0 5px;font-weight:600}
input,select,button{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit}
input[type=text],input[type=number],select{width:100%}
input[type=color]{padding:2px;width:46px;height:38px;flex:0 0 auto}
input[type=checkbox]{width:auto;margin:0}
.row{display:flex;gap:10px}.row>*{flex:1;min-width:0}
.pr{display:flex;gap:8px}.pr input{flex:1;min-width:0}.pr input[type=color]{flex:0 0 52px;width:52px}.pr button{flex:0 0 auto}
.chk{display:flex;align-items:center;gap:8px;margin-top:10px}
.hint{color:var(--mut);font-size:13px;margin-top:5px}
.sec{margin-top:22px;padding-top:4px;border-top:1px solid var(--line)}
.sec>h2{font-size:13px;letter-spacing:.04em;text-transform:uppercase;color:var(--mut);margin:14px 0 0}
button{cursor:pointer}
button.main{background:var(--acc);color:#fff;border:0;padding:11px 24px;font-weight:600}
button.sec2{border:1px solid var(--line)}
.actions{display:flex;gap:10px;margin-top:22px;align-items:center}
#form .busy-note{display:none}
#form.busy{opacity:.62}
button:disabled,input:disabled,select:disabled{cursor:not-allowed;opacity:.6}
#msg{color:var(--err);margin-top:12px;min-height:0}
.card{margin-top:22px;border:1px solid var(--line);background:var(--card);border-radius:12px;padding:16px}
.top{display:flex;justify-content:space-between;align-items:baseline;gap:10px}
#title{font-weight:600}#pct{font-variant-numeric:tabular-nums;color:var(--mut)}
.bar{height:12px;border-radius:99px;background:var(--line);overflow:hidden;margin:10px 0 8px}
.bar>i{display:block;height:100%;width:0;background:var(--acc);border-radius:99px;transition:width .35s}
.bar.ind>i{width:35%;animation:sl 1.1s ease-in-out infinite alternate}
@keyframes sl{from{margin-left:0}to{margin-left:65%}}
#info{color:var(--mut);font-size:13px}
.ban{margin-top:12px;padding:11px 13px;border-radius:9px;font-size:14px;word-break:break-word}
.ban.ok{background:var(--okbg);color:var(--ok)}.ban.err{background:var(--errbg);color:var(--err)}
.ban.cn{background:var(--line)}
.ban button{margin-top:9px;display:block}
details{margin-top:12px}summary{cursor:pointer;color:var(--mut);font-size:13px}
pre{background:rgba(127,127,127,.12);padding:10px;border-radius:8px;max-height:200px;overflow:auto;font-size:12px;white-space:pre-wrap;margin:8px 0 0}
#pv,#pvl,#pvs{display:block;max-height:54px;max-width:100%;margin-top:10px;background:#8a8a8a;border-radius:6px;padding:4px}
#pvs{max-height:80px}
textarea{font:inherit;width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;resize:vertical;min-height:64px}
input[type=range]{width:100%;padding:0;border:0}
details.grp{margin-top:22px;border:1px solid var(--line);border-radius:12px;padding:0 16px}
details.grp>summary{font-size:15px;font-weight:600;color:var(--fg);padding:14px 0;list-style-position:outside}
details.grp[open]>summary{border-bottom:1px solid var(--line)}
details.grp h3{font-size:13px;letter-spacing:.04em;text-transform:uppercase;color:var(--mut);margin:20px 0 0}
details.grp>div:last-child{padding-bottom:18px}
.val{float:right;font-weight:400;color:var(--mut);font-variant-numeric:tabular-nums}
[hidden]{display:none!important}
</style>
<h1>Episode Splitter</h1>
<p class=lead>Bagi video panjang jadi beberapa part, lengkap dengan watermark.</p>

<div id=form>
<label class=t>Video</label>
<div class=pr><input id=path type=text placeholder="Pilih file video, atau tempel path-nya di sini">
<button class="pick sec2" hidden onclick="pick('pick_file','path')">Pilih&hellip;</button></div>

<div class=row>
 <div><label class=t>Bagi berdasarkan</label>
  <select id=by><option value=episodes>Jumlah part</option><option value=minutes>Menit per part</option></select></div>
 <div><label class=t id=vl>Jumlah</label><input id=val type=number value=30 min=1 step=any></div>
</div>

<label class=t>Kecepatan &amp; kualitas</label>
<select id=mode>
 <option value=copy>Cepat (tanpa re-encode, titik potong menyesuaikan keyframe)</option>
 <option value=hw>Presisi + cepat (akselerasi GPU)</option>
 <option value=enc>Presisi (CPU, paling lambat)</option>
</select>
<label class=chk><input id=snap type=checkbox checked> Potong di jeda hening terdekat (dialog tidak terpotong)</label>
<label class=chk><input id=preview type=checkbox> Pratinjau cepat: hanya 15 detik pertama tiap part</label>
<div class=hint>Cocok untuk mengecek label dan watermark tanpa menunggu seluruh video. Hasilnya diberi akhiran _pratinjau.</div>
<div class=hint>Titik potong boleh bergeser maksimal <input id=window type=number value=20 style="width:64px;padding:3px 6px"> detik.</div>

<div class=sec><h2>Judul hook / label part</h2>
<label class=chk style="margin-top:10px"><input id=lbon type=checkbox checked onchange="updateLb()"> Tampilkan judul di tengah atas setiap part</label>
<div id=p_lb>
 <div class=pr style="margin-top:10px"><input id=lbtext type=text value="Part {n}" oninput="previewLb()">
 <input id=lbcolor type=color value="#ffffff" oninput="previewLb()" title="Warna teks"></div>
 <div class=hint>Pakai {n} untuk nomor part dan {total} untuk nomor terakhir. Contoh: Part {n}/{total}</div>
 <label class=chk><input id=lbbox type=checkbox onchange="previewLb()"> Kotak latar gelap (lebih mudah dibaca di HP)</label>
 <div class=row>
  <div><label class=t>Ukuran (% lebar video)</label><input id=lbsize type=number value=30 min=5 max=80></div>
 </div>
 <img id=pvl alt="Pratinjau label" hidden>
 <div class=hint>Label memerlukan re-encode, jadi mode Cepat otomatis berpindah ke mode GPU.</div>
</div>
</div>

<div class=sec><h2>Watermark</h2>
<select id=wmtype style="margin-top:10px" onchange="updateWm()">
 <option value=none>Tanpa watermark</option><option value=logo>Logo (gambar)</option><option value=text>Teks</option></select>

<div id=p_logo hidden>
 <label class=t>File logo <span class=hint>(PNG transparan disarankan)</span></label>
 <div class=pr><input id=wm type=text placeholder="Pilih file logo, atau tempel path-nya">
 <button class="pick sec2" hidden onclick="pick('pick_logo','wm')">Pilih&hellip;</button></div>
</div>

<div id=p_text hidden>
 <label class=t>Teks watermark</label>
 <div class=pr><input id=wmtext type=text placeholder="Contoh: nama Facebook Page kamu" oninput="preview()">
 <input id=wmcolor type=color value="#ffffff" oninput="preview()" title="Warna teks"></div>
 <label class=chk><input id=wmbold type=checkbox checked onchange="preview()"> Huruf tebal</label>
 <label class=chk><input id=wmshadow type=checkbox checked onchange="preview()"> Bayangan (agar mudah dibaca)</label>
 <img id=pv alt="Pratinjau teks" hidden>
</div>

<div id=p_common hidden>
 <div class=row>
  <div><label class=t>Posisi</label><select id=wmpos>
   <option value=br>Kanan bawah</option><option value=bl>Kiri bawah</option>
   <option value=tr>Kanan atas</option><option value=tl>Kiri atas</option>
   <option value=c>Tengah</option></select></div>
  <div><label class=t>Ukuran (%)</label><input id=wmsize type=number value=15 min=3 max=60></div>
  <div><label class=t>Opasitas (%)</label><input id=wmop type=number value=80 min=5 max=100></div>
 </div>
 <div class=hint>Watermark memerlukan re-encode, jadi mode Cepat otomatis berpindah ke mode GPU.</div>
</div>
</div>

<details class=grp id=fbgrp><summary>Pengaturan Facebook &amp; Reels</summary>
<div>
 <h3>Kamera wajah (picture-in-picture)</h3>
 <label class=t>Rekaman kamera <span class=hint>(opsional, untuk ulasan / reaksi)</span></label>
 <div class=pr><input id=face type=text placeholder="Pilih video rekaman dirimu, atau tempel path-nya" oninput="updateFace()">
 <button class="pick sec2" hidden onclick="pick('pick_file','face').then(updateFace)">Pilih&hellip;</button></div>
 <div id=p_face hidden>
  <div class=row>
   <div><label class=t>Tata letak</label><select id=facelayout onchange="updateFace()">
    <option value=br>Pojok kanan bawah</option><option value=bl>Pojok kiri bawah</option>
    <option value=tr>Pojok kanan atas</option><option value=tl>Pojok kiri atas</option>
    <option value=split>Layar terbagi (video &amp; kamera)</option></select></div>
   <div id=p_faceshape><label class=t>Bentuk</label><select id=faceshape>
    <option value=circle>Bulat</option><option value=rect>Kotak</option></select></div>
   <div id=p_facesize><label class=t>Ukuran (% lebar)</label><input id=facesize type=number value=30 min=10 max=60></div>
  </div>
  <label class=chk id=p_faceborder><input id=faceborder type=checkbox checked> Bingkai putih</label>
  <div class=hint id=h_split hidden>Vertikal: video di atas, kamera di bawah. Landscape: video di kiri, kamera di kanan.</div>
  <label class=t>Kamera mulai di detik ke- (video utama)</label>
  <input id=facestart type=number value=0 step=any>
  <div class=hint>Isi 0 jika rekaman kamera dimulai bersamaan dengan video. Jika kamera mulai saat video di menit 2, isi 120. Setiap part otomatis memakai bagian rekaman kamera yang sesuai.</div>
  <label class=t>Volume suara kamera <span class=val id=fvolv>100%</span></label>
  <input id=fvol type=range min=0 max=200 step=5 value=100 oninput="$('fvolv').textContent=this.value==0?'Mute':this.value+'%'">
  <label class=chk><input id=faceduck type=checkbox checked> Kecilkan audio video &amp; musik otomatis saat kamu bicara</label>
 </div>

 <h3>Format video</h3>
 <div class=row>
  <div><label class=t>Rasio</label><select id=fmt onchange="updateFmt()">
   <option value=orig>Asli (tidak diubah)</option>
   <option value=9x16>9:16 Reels (1080×1920)</option>
   <option value=4x5>4:5 Feed (1080×1350)</option>
   <option value=1x1>1:1 Persegi (1080×1080)</option>
   <option value=16x9>16:9 Landscape (1920×1080)</option></select></div>
  <div id=p_fit hidden><label class=t>Jika rasio berbeda</label><select id=fit>
   <option value=blur>Video utuh + latar blur</option>
   <option value=fill>Penuhi layar (potong tepi)</option></select></div>
 </div>
 <div class=hint>Pada format vertikal, judul dan subtitle otomatis digeser menjauhi area tombol Reels.</div>

 <h3>Audio &amp; narasi</h3>
 <label class=t>Volume audio asli <span class=val id=ovolv>100%</span></label>
 <input id=ovol type=range min=0 max=150 step=5 value=100 oninput="$('ovolv').textContent=this.value==0?'Mute':this.value+'%'">
 <label class=t>Musik latar / voice over <span class=hint>(opsional, diulang bila lebih pendek)</span></label>
 <div class=pr><input id=bgm type=text placeholder="Pilih file audio, atau tempel path-nya" oninput="updateAud()">
 <button class="pick sec2" hidden onclick="pick('pick_audio','bgm').then(updateAud)">Pilih&hellip;</button></div>
 <div id=p_bgm hidden>
  <label class=t>Volume musik / narasi <span class=val id=bvolv>100%</span></label>
  <input id=bvol type=range min=0 max=200 step=5 value=100 oninput="$('bvolv').textContent=this.value+'%'">
  <label class=chk><input id=duck type=checkbox> Kecilkan musik otomatis saat ada suara di video asli</label>
 </div>

 <h3>Post-Processing Enhancement</h3>
 <label class=chk><input id=enh type=checkbox onchange="$('p_enh').hidden=!this.checked"> Aktifkan enhancement sebelum video dipotong</label>
 <div id=p_enh hidden>
  <div class=hint>Kecepatan 1.035&times; (nada audio ikut naik), rotasi tipis 0.7&deg; + zoom tengah 1.14&times;, kontras +4% &amp; saturasi +5%, grain halus, EQ vokal &amp; stereo sedikit lebih lebar, metadata file asli dihapus. Durasi tiap part jadi sedikit lebih pendek. Berlaku untuk mode GPU maupun CPU (mode cepat otomatis diganti ke GPU).</div>
  <label class=t>Audio ambient / latar <span class=hint>(opsional, volume 12%, diulang bila lebih pendek)</span></label>
  <div class=pr><input id=amb type=text placeholder="Pilih file audio, atau tempel path-nya">
  <button class="pick sec2" hidden onclick="pick('pick_audio','amb')">Pilih&hellip;</button></div>
 </div>
 <label class=chk><input id=backdrop type=checkbox onchange="updateFmt()"> Latar blur 1080&times;1920 (Blurred Backdrop Canvas)</label>
 <div class=hint id=h_backdrop hidden>Video utama di tengah, di atas versi blur &amp; lebih gelap dari video itu sendiri; label &amp; watermark di lapisan paling atas. Menggantikan pilihan Format video.</div>
 <label class=chk><input id=tighten type=checkbox> Rapatkan tempo (jeda hening &gt; 1.2 dtk dipotong jadi 0.3 dtk)</label>

 <h3>Subtitle</h3>
 <label class=t>File subtitle <span class=hint>(.srt, opsional)</span></label>
 <div class=pr><input id=srt type=text placeholder="Pilih file .srt, atau tempel path-nya" oninput="updateSub()">
 <button class="pick sec2" hidden onclick="pick('pick_srt','srt').then(updateSub)">Pilih&hellip;</button></div>
 <div id=p_sub hidden>
  <div class=row>
   <div><label class=t>Ukuran (%)</label><input id=subsize type=number value=100 min=40 max=200></div>
   <div><label class=t>Warna teks</label><input id=subcolor type=color value="#ffffff" oninput="previewSub()"></div>
  </div>
  <label class=chk><input id=subbox type=checkbox checked onchange="previewSub()"> Kotak latar semi-transparan</label>
  <img id=pvs alt="Pratinjau subtitle">
 </div>

 <h3>Nama file</h3>
 <div class=row>
  <div style="flex:2"><label class=t>Templat nama file</label><input id=nametpl type=text value="{nama}_part{nn}"></div>
  <div><label class=t>Nomor pertama</label><input id=lbstart type=number value=1 min=0 oninput="previewLb()"></div>
 </div>
 <div class=hint>{nama} = nama video asli, {judul} = judul seri, {nn} = nomor 01, 02…, {n} = nomor 1, 2… Contoh: Part_{nn}_{judul}</div>

 <h3>Caption &amp; komentar sematan</h3>
 <label class=chk><input id=meta type=checkbox checked onchange="$('p_meta').hidden=!this.checked"> Buat metadata_upload.csv dan .txt di folder hasil</label>
 <div id=p_meta>
  <label class=t>Judul seri</label><input id=judul type=text placeholder="Contoh: Kisah Perjalanan Kami">
  <label class=t>Templat caption</label>
  <textarea id=captpl>{judul} | Part {n} dari {total}</textarea>
  <label class=t>Templat komentar sematan</label>
  <textarea id=cmttpl>Lanjut ke Part {ep_berikutnya} di postingan berikutnya ya!
Produk di video: {link_afiliasi}</textarea>
  <label class=t>Komentar sematan part terakhir <span class=hint>(opsional)</span></label>
  <textarea id=cmtlast>Ini part terakhir, terima kasih sudah menonton sampai habis!
Produk di video: {link_afiliasi}</textarea>
  <label class=t>Link afiliasi</label><input id=link type=text placeholder="https://…">
  <div class=hint>Variabel: {judul} {n} {nn} {total} {ep_berikutnya} {link_afiliasi} {file}</div>
 </div>
</div>
</details>

<div class=sec><h2>Hasil</h2>
<label class=t>Folder output <span class=hint>(opsional)</span></label>
<div class=pr><input id=outdir type=text placeholder="Kosong = otomatis di samping file video">
<button class="pick sec2" hidden onclick="pick('pick_folder','outdir')">Pilih&hellip;</button></div>
</div>
</div>

<div id=msg></div>
<div class=actions>
 <button id=go class=main>Mulai potong</button>
 <button id=stop class=sec2 disabled>Batal</button>
</div>

<div class=card id=card hidden>
 <div class=top><span id=title></span><span id=pct></span></div>
 <div class=bar id=bar><i></i></div>
 <div id=info></div>
 <div class="ban ok" id=ok hidden><span id=oktxt></span><button class=sec2 id=openf>Buka folder</button></div>
 <div class="ban err" id=err hidden></div>
 <div class="ban cn" id=cn hidden>Proses dibatalkan. Part yang belum selesai sudah dihapus.</div>
 <details><summary>Detail proses</summary><pre id=log></pre></details>
</div>

<div id=fb hidden style="margin-top:26px;padding-top:14px;border-top:1px solid var(--line)">
 <div class=hint>Jendela aplikasi tidak bisa dibuka di komputer ini, jadi tampil di browser. Semua fitur tetap sama.</div>
 <button class=sec2 id=quit style="margin-top:10px">Keluar aplikasi</button>
</div>

<script>
const $=id=>document.getElementById(id);
setInterval(()=>fetch('/ping').catch(()=>{}),5000);
const fmt=s=>{s=Math.max(0,Math.round(s));const m=Math.floor(s/60),d=s%60;return m?m+' mnt '+d+' dtk':d+' dtk'};
const msg=t=>{$('msg').textContent=t||''};
document.getElementById('form').addEventListener('input',()=>msg(''));

$('by').onchange=()=>{const e=$('by').value=='episodes';$('vl').textContent=e?'Jumlah':'Menit';$('val').value=e?30:4;previewLb()};
$('val').addEventListener('input',previewLb);
document.querySelectorAll('.pick').forEach(b=>b.hidden=false);
async function pick(fn,id){
  let v='';
  if(window.pywebview&&pywebview.api&&pywebview.api[fn]) v=await pywebview.api[fn]();
  else{
    try{const r=await(await fetch('/pick',{method:'POST',body:JSON.stringify({kind:fn})})).json();
      if(r.error) return msg(r.error); v=r.path}
    catch(e){return msg('Dialog pilih file gagal: '+e)}
  }
  if(v)$(id).value=v}

const FONT='-apple-system,"Segoe UI",Helvetica,Arial,sans-serif';
function rrect(x,X,Y,w,h,r){x.beginPath();if(x.roundRect)x.roundRect(X,Y,w,h,r);else x.rect(X,Y,w,h);x.fill()}
function textCanvas(t,color,bold,shadow,fs,box){
  const f=(bold?'700 ':'400 ')+fs+'px '+FONT;
  const m=document.createElement('canvas').getContext('2d'); m.font=f;
  const w=Math.ceil(m.measureText(t).width),pad=Math.round(fs*(box?.5:.3));
  const c=document.createElement('canvas'); c.width=w+pad*2; c.height=Math.round(fs*1.6);
  const x=c.getContext('2d');
  if(box){x.fillStyle='rgba(0,0,0,.6)';rrect(x,0,0,c.width,c.height,fs*.3)}
  x.font=f; x.textBaseline='middle'; x.fillStyle=color;
  if(shadow){x.shadowColor='rgba(0,0,0,.7)';x.shadowBlur=fs*.1;x.shadowOffsetX=x.shadowOffsetY=fs*.04}
  x.fillText(t,pad,c.height/2);
  return c;
}
// Subtitle: kanvas berukuran tetap (wajib sama untuk semua baris), teks rata bawah-tengah
const SUBW=1080,SUBH=340,SUBFS=50;
function wrapLines(x,t,maxw){
  const out=[];
  for(const para of t.split('\n')){
    let line='';
    for(const w of para.split(/\s+/).filter(Boolean)){
      const test=line?line+' '+w:w;
      if(line&&x.measureText(test).width>maxw){out.push(line);line=w}else line=test;
    }
    if(line)out.push(line);
  }
  return out;
}
function subCanvas(t){
  const c=document.createElement('canvas');c.width=SUBW;c.height=SUBH;
  if(!t) return c;
  const x=c.getContext('2d'),lh=Math.round(SUBFS*1.35),box=$('subbox').checked;
  x.font='600 '+SUBFS+'px '+FONT;
  let lines=wrapLines(x,t,SUBW-100);
  const maxl=Math.floor((SUBH-10)/lh); if(lines.length>maxl)lines=lines.slice(lines.length-maxl);
  const y0=SUBH-lines.length*lh-6;
  x.textAlign='center';x.textBaseline='middle';
  lines.forEach((l,i)=>{
    const w=x.measureText(l).width,y=y0+i*lh;
    if(box){x.shadowColor='transparent';x.fillStyle='rgba(0,0,0,.6)';rrect(x,(SUBW-w)/2-16,y,w+32,lh,10)}
    else{x.shadowColor='rgba(0,0,0,.9)';x.shadowBlur=6;x.shadowOffsetX=x.shadowOffsetY=2}
    x.fillStyle=$('subcolor').value;x.fillText(l,SUBW/2,y+lh/2);
  });
  return c;
}
function previewSub(){$('pvs').src=subCanvas('Contoh subtitle yang mudah dibaca\ndi layar HP').toDataURL('image/png')}
function updateSub(){$('p_sub').hidden=!$('srt').value.trim();previewSub()}
function updateAud(){$('p_bgm').hidden=!$('bgm').value.trim()}
function updateFmt(){
  const bd=$('backdrop').checked;$('h_backdrop').hidden=!bd;$('fmt').disabled=bd;
  $('p_fit').hidden=bd||$('fmt').value=='orig';
}
function updateFace(){
  $('p_face').hidden=!$('face').value.trim();
  const sp=$('facelayout').value=='split';
  ['p_faceshape','p_facesize','p_faceborder'].forEach(id=>$(id).hidden=sp);
  $('h_split').hidden=!sp;
}
async function buildSubs(path){
  const r=await (await fetch('/srt',{method:'POST',body:JSON.stringify({path})})).json();
  if(r.error) throw new Error(r.error);
  if(!r.cues.length) throw new Error('File subtitle tidak berisi teks yang bisa dibaca.');
  const idx={},imgs=[],subs=[];
  for(const q of r.cues){
    if(!(q.t in idx)){idx[q.t]=imgs.length;imgs.push(subCanvas(q.t).toDataURL('image/png'))}
    subs.push({s:q.s,e:q.e,i:idx[q.t]});
  }
  return {subs,subimgs:imgs,subblank:subCanvas('').toDataURL('image/png')};
}
function renderText(){
  const t=$('wmtext').value.trim(); if(!t) return null;
  return textCanvas(t,$('wmcolor').value,$('wmbold').checked,$('wmshadow').checked,120);
}
function preview(){const c=renderText(),i=$('pv');if(c){i.src=c.toDataURL('image/png');i.hidden=false}else i.hidden=true}
function lbCanvas(i,start,n){
  const t=$('lbtext').value.replace(/\{n\}/g,start+i).replace(/\{total\}/g,start+n-1).trim();
  return t?textCanvas(t,$('lbcolor').value,true,!$('lbbox').checked,100,$('lbbox').checked):null;
}
function previewLb(){
  const i=$('pvl'),st=Math.trunc(parseFloat($('lbstart').value)),n=$('by').value=='episodes'?Math.max(1,Math.trunc(parseFloat($('val').value)||30)):30;
  const c=$('lbon').checked?lbCanvas(0,isNaN(st)?1:st,n):null;
  if(c){i.src=c.toDataURL('image/png');i.hidden=false}else i.hidden=true;
}
function updateLb(){$('p_lb').hidden=!$('lbon').checked;previewLb()}
function updateWm(){
  const t=$('wmtype').value;
  $('p_logo').hidden=t!='logo';$('p_text').hidden=t!='text';$('p_common').hidden=t=='none';
  if(t=='text'){if($('wmsize').value==15)$('wmsize').value=25;preview()}
  else if(t=='logo'&&$('wmsize').value==25)$('wmsize').value=15;
}

function setBusy(b){
  document.querySelectorAll('#form input,#form select,#form button,#form textarea').forEach(e=>e.disabled=b);
  $('go').disabled=b;$('stop').disabled=!b;if(!b)updateFmt();
  $('go').textContent=b?'Memproses…':'Mulai potong';
  $('form').classList.toggle('busy',b);
}

$('go').onclick=async()=>{
  msg('');
  const wmtype=$('wmtype').value,v=$('val').value,by=$('by').value,lbon=$('lbon').checked;
  const body={path:$('path').value,by,episodes:v,minutes:v,mode:$('mode').value,
    snap:$('snap').checked,preview:$('preview').checked,window:$('window').value,outdir:$('outdir').value,
    wmtype,wm:$('wm').value,wmpos:$('wmpos').value,wmsize:$('wmsize').value,wmop:$('wmop').value,
    fmt:$('fmt').value,fit:$('fit').value,ovol:$('ovol').value,bgm:$('bgm').value,bvol:$('bvol').value,
    duck:$('duck').checked,subsize:$('subsize').value,start:$('lbstart').value,nametpl:$('nametpl').value,
    meta:$('meta').checked,judul:$('judul').value,captpl:$('captpl').value,cmttpl:$('cmttpl').value,
    cmtlast:$('cmtlast').value,link:$('link').value,
    face:$('face').value,facelayout:$('facelayout').value,faceshape:$('faceshape').value,
    facesize:$('facesize').value,faceborder:$('faceborder').checked,facestart:$('facestart').value,
    fvol:$('fvol').value,faceduck:$('faceduck').checked,
    enh:$('enh').checked,amb:$('enh').checked?$('amb').value:'',
    backdrop:$('backdrop').checked,tighten:$('tighten').checked};
  if(!body.path.trim()) return msg('Pilih file video dulu.');
  if(!(parseFloat(v)>0)) return msg('Isi jumlah part atau menit dengan angka lebih dari 0.');
  if(wmtype=='logo'&&!body.wm.trim()) return msg('Pilih file logo dulu, atau ubah ke "Tanpa watermark".');
  if(wmtype=='text'){const c=renderText();if(!c) return msg('Isi teks watermark dulu, atau ubah ke "Tanpa watermark".');body.wmpng=c.toDataURL('image/png')}
  if(lbon&&!$('lbtext').value.trim()) return msg('Isi teks label part, atau matikan label part.');
  setBusy(true);
  try{
    if($('srt').value.trim()){$('go').textContent='Menyiapkan subtitle…';Object.assign(body,await buildSubs($('srt').value))}
    if(lbon){
      let n=Math.trunc(parseFloat(v));
      if(by=='minutes'){
        const pr=await (await fetch('/probe',{method:'POST',body:JSON.stringify({path:body.path})})).json();
        if(pr.error) throw new Error(pr.error);
        n=Math.ceil(pr.duration/(parseFloat(v)*60));
      }
      n=Math.max(1,n);
      if(n>300) throw new Error('Label part maksimal untuk 300 part. Kurangi jumlah part atau matikan label.');
      const st=Math.trunc(parseFloat($('lbstart').value));
      body.by='episodes';body.episodes=n;body.lbsize=$('lbsize').value;body.labels=[];
      for(let i=0;i<n;i++)body.labels.push(lbCanvas(i,isNaN(st)?1:st,n).toDataURL('image/png'));
    }
    const r=await fetch('/start',{method:'POST',body:JSON.stringify(body)});
    const j=await r.json();
    if(j.error) throw new Error(j.error);
  }catch(e){setBusy(false);return msg(e.message||'Tidak bisa menghubungi server lokal.')}
  poll();
};
$('stop').onclick=()=>{$('stop').disabled=true;$('stop').textContent='Membatalkan…';fetch('/cancel',{method:'POST'})};
$('quit').onclick=()=>fetch('/quit',{method:'POST'}).finally(()=>{document.body.innerHTML='<p style="padding:40px;font:16px system-ui">Aplikasi sudah ditutup. Kamu boleh menutup tab ini.</p>'});
$('openf').onclick=()=>fetch('/open_folder',{method:'POST'});

function render(s){
  $('fb').hidden=!s.fallback;
  setBusy(s.running);
  $('stop').textContent='Batal';
  const show=s.running||!!s.result;
  $('card').hidden=!show; if(!show) return;
  const bar=$('bar'),ind=s.running&&s.frac===null;
  const pct=s.result=='ok'?100:(s.frac===null?0:Math.round(s.frac*100));
  bar.classList.toggle('ind',ind);
  bar.firstElementChild.style.width=ind?'':pct+'%';
  $('pct').textContent=(ind||(!s.running&&s.result!='ok'))?'':pct+'%';
  let title=s.stage||'Memproses…',info='';
  if(s.running){
    info=s.stage_key=='cut'
      ?'Part '+Math.min(s.done+1,s.total)+' dari '+s.total+' · berjalan '+fmt(s.elapsed)+(s.speed?' · kecepatan '+s.speed.toFixed(1)+'×':'')+(s.eta!=null?' · sisa ± '+fmt(s.eta):'')
      :'Berjalan '+fmt(s.elapsed)+' · mohon tunggu sebentar';
  }else if(s.result=='ok'){title=s.preview?'Pratinjau selesai':'Selesai';info=s.total+' part · '+fmt(s.elapsed)}
  else if(s.result=='error'){title='Gagal'}
  else if(s.result=='cancel'){title='Dibatalkan'}
  $('title').textContent=title;$('info').textContent=info;
  $('ok').hidden=s.result!='ok';$('err').hidden=s.result!='error';$('cn').hidden=s.result!='cancel';
  $('oktxt').textContent=(s.preview?'Pratinjau selesai! ':'Berhasil! ')+s.total+' part tersimpan di: '+s.outdir;
  if(s.result=='error')$('err').textContent=s.error||'Terjadi kesalahan.';
  const lg=$('log');lg.textContent=s.log.join('\n');lg.scrollTop=1e9;
}
async function poll(){
  let s;
  try{s=await (await fetch('/status')).json()}catch(e){return setTimeout(poll,1500)}
  render(s);
  if(s.running)setTimeout(poll,600);
}
previewLb();
previewSub();
poll();
</script>"""


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/status":
            return self._send(200, json.dumps(snapshot()))
        if self.path == "/ping":
            LAST_PING["t"] = time.time()
            return self._send(200, "{}")
        if self.path == "/":
            return self._send(200, HTML, "text/html")
        self._send(404, "{}")

    def do_POST(self):
        if self.path == "/start":
            n = int(self.headers.get("Content-Length", 0))
            try:
                params = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, json.dumps({"error": "Permintaan tidak valid"}))
            with LOCK:
                if STATE["running"]:
                    return self._send(409, json.dumps({"error": "Masih berjalan"}))
                STATE.update(fresh_state())
                STATE.update(running=True, started=time.time(),
                             stage="Memulai…", stage_key="prepare")
            threading.Thread(target=run_job, args=(params,), daemon=True).start()
            return self._send(200, "{}")
        if self.path == "/probe":
            n = int(self.headers.get("Content-Length", 0))
            try:
                src = clean_path(json.loads(self.rfile.read(n) or b"{}").get("path", ""))
                if not src.is_file():
                    raise ValueError(f"File video tidak ditemukan: {src}")
                return self._send(200, json.dumps({"duration": probe_duration(src)}))
            except Exception as e:  # noqa: BLE001
                return self._send(200, json.dumps({"error": str(e)}))
        if self.path == "/srt":
            n = int(self.headers.get("Content-Length", 0))
            try:
                src = clean_path(json.loads(self.rfile.read(n) or b"{}").get("path", ""))
                if not src.is_file():
                    raise ValueError(f"File subtitle tidak ditemukan: {src}")
                return self._send(200, json.dumps({"cues": parse_srt(src)}))
            except Exception as e:  # noqa: BLE001
                return self._send(200, json.dumps({"error": str(e)}))
        if self.path == "/cancel":
            STATE["cancel"] = True
            p = PROC.get("p")
            if p and p.poll() is None:
                p.terminate()
            return self._send(200, "{}")
        if self.path == "/quit" and MODE["fallback"]:
            STATE["cancel"] = True
            pr = PROC.get("p")
            if pr and pr.poll() is None:
                pr.terminate()
            self._send(200, "{}")
            threading.Timer(0.4, os._exit, (0,)).start()
            return
        if self.path == "/pick":
            n = int(self.headers.get("Content-Length", 0))
            try:
                kind = json.loads(self.rfile.read(n) or b"{}").get("kind", "")
                if kind not in PICK_KINDS:
                    raise ValueError("Jenis dialog tidak dikenal")
                return self._send(200, json.dumps({"path": native_pick(kind)}))
            except Exception as e:  # noqa: BLE001  (mis. zenity tidak terpasang)
                return self._send(200, json.dumps(
                    {"error": f"Dialog pilih file tidak bisa dibuka ({e}). Tempel path-nya saja."}))
        if self.path == "/open_folder":
            d = STATE.get("outdir", "")
            if d and Path(d).is_dir():
                try:
                    open_folder(d)
                except OSError as e:
                    return self._send(500, json.dumps({"error": str(e)}))
            return self._send(200, "{}")
        self._send(404, "{}")

    def log_message(self, *a):
        pass


class Api:
    """Dialog native, hanya aktif di mode jendela."""

    def _dlg(self, kind, **kw):
        import webview
        fd = getattr(webview, "FileDialog", None)
        t = getattr(fd, kind) if fd else getattr(webview, kind + "_DIALOG")
        r = webview.windows[0].create_file_dialog(t, **kw)
        return r[0] if r else ""

    def pick_file(self):
        return self._dlg("OPEN", file_types=("Video (*.mp4;*.mkv;*.mov;*.avi;*.webm;*.m4v)",))

    def pick_logo(self):
        return self._dlg("OPEN", file_types=("Gambar (*.png;*.jpg;*.jpeg;*.webp)",))

    def pick_audio(self):
        return self._dlg("OPEN", file_types=("Audio (*.mp3;*.m4a;*.aac;*.wav;*.ogg;*.flac)",))

    def pick_srt(self):
        return self._dlg("OPEN", file_types=("Subtitle (*.srt)",))

    def pick_folder(self):
        return self._dlg("FOLDER")


if __name__ == "__main__":
    use_app = "--browser" not in sys.argv
    webview = None
    if use_app:
        try:
            import webview
        except ImportError:
            print("pywebview belum terpasang, memakai mode browser. "
                  "(pip install pywebview)")
            use_app = False

    srv = ThreadingHTTPServer(("127.0.0.1", 0 if use_app else PORT), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}"

    if use_app:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            webview.create_window("Episode Splitter", url, js_api=Api(),
                                  width=720, height=860)
            webview.start()
        except Exception as e:  # noqa: BLE001  (mis. pythonnet/WebView2 gagal di Windows)
            print(f"Jendela aplikasi gagal ({e}). Beralih ke browser: {url}")
            MODE["fallback"] = True
            LAST_PING["t"] = time.time()
            webbrowser.open(url)
            try:
                while True:  # keluar otomatis jika tab ditutup dan tidak sedang memproses
                    time.sleep(2)
                    if not STATE["running"] and time.time() - LAST_PING["t"] > IDLE_EXIT_SEC:
                        break
            except KeyboardInterrupt:
                pass
        STATE["cancel"] = True  # jendela ditutup: hentikan proses ffmpeg
        p = PROC.get("p")
        if p and p.poll() is None:
            p.terminate()
    else:
        print(f"Buka {url}  (Ctrl+C untuk berhenti)")
        try:
            webbrowser.open(url)
            srv.serve_forever()
        except KeyboardInterrupt:
            pass

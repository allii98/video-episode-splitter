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
    os.environ["PATH"] = os.pathsep.join(extra + [os.environ.get("PATH", "")])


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
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True, **NOWIN).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def build_filter(video_w, wm, label):
    """Susun filter_complex. Input: 0=video, 1=watermark (jika ada), berikutnya=label (jika ada).
    wm: {"pos","size","op"} atau None. label: {"size"} atau None (selalu di tengah atas)."""
    chains, cur, idx = [], "[0:v]", 1
    if wm:
        w = max(16, int(video_w * wm["size"] / 100) // 2 * 2)
        m = max(4, int(video_w * 0.02))
        xy = {
            "tl": f"{m}:{m}", "tr": f"W-w-{m}:{m}",
            "bl": f"{m}:H-h-{m}", "br": f"W-w-{m}:H-h-{m}",
            "c": "(W-w)/2:(H-h)/2",
        }.get(wm["pos"], f"W-w-{m}:H-h-{m}")
        alpha = min(1.0, max(0.05, wm["op"] / 100))
        out = "[vw]" if label else "[v]"
        chains.append(f"[{idx}:v]scale={w}:-1,format=rgba,colorchannelmixer=aa={alpha:.2f}[wm];"
                      f"{cur}[wm]overlay={xy}:format=auto{out}")
        cur, idx = out, idx + 1
    if label:
        w = max(16, int(video_w * label["size"] / 100) // 2 * 2)
        m = max(8, int(video_w * 0.03))
        chains.append(f"[{idx}:v]scale={w}:-1,format=rgba[lb];"
                      f"{cur}[lb]overlay=(W-w)/2:{m}:format=auto[v]")
    return ";".join(chains)


def pick_hw_encoder():
    """Encoder H.264 hardware: VideoToolbox (Mac) atau NVENC/QSV/AMF (Windows)."""
    cands = ["h264_videotoolbox"] if sys.platform == "darwin" \
        else ["h264_nvenc", "h264_qsv", "h264_amf"]
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                         capture_output=True, text=True, **NOWIN).stdout
    return next((c for c in cands if c in out), None)


def find_silences(path, dur, noise_db=-35, min_dur=0.4):
    """Titik tengah jeda hening (detik). Sambil melaporkan progres analisis."""
    cmd = ["ffmpeg", "-hide_banner", "-i", str(path), "-vn",
           "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}",
           "-f", "null", "-"]
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True,
                         errors="replace", **NOWIN)
    PROC["p"] = p
    starts, mids = [], []
    for line in p.stderr:
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            starts.append(max(0.0, float(m.group(1))))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and starts:
            mids.append((starts.pop() + float(m.group(1))) / 2)
        tm = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", line)
        if tm and dur > 0:
            t = int(tm.group(1)) * 3600 + int(tm.group(2)) * 60 + float(tm.group(3))
            set_frac(t / dur)
        if STATE["cancel"]:
            p.terminate()
            break
    p.wait()
    check_cancel()
    return mids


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
    out = None
    try:
        set_stage("prepare", "Memeriksa video…")
        src = clean_path(p["path"])
        if not src.is_file():
            raise ValueError(f"File video tidak ditemukan: {src}")
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise ValueError(f"{tool} tidak ditemukan. Mac: brew install ffmpeg")

        dur = probe_duration(src)
        if p.get("by") == "minutes":
            n = max(1, math.ceil(dur / (float(p["minutes"]) * 60)))
        else:
            n = max(1, int(float(p["episodes"])))
        log(f"Durasi {dur/60:.1f} menit -> {n} episode")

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
                raise ValueError("Jumlah label tidak sama dengan jumlah episode")
            label_dir = tempfile.mkdtemp(prefix="eplabel_")
            for i, d in enumerate(labels):
                raw = decode_png(d)
                if not raw:
                    raise ValueError("Gambar label episode tidak valid")
                fp = os.path.join(label_dir, f"l{i}.png")
                with open(fp, "wb") as f:
                    f.write(raw)
                label_files.append(fp)
            log(f"Label episode aktif ({n} gambar)")

        wm_filter = None
        if wm_file or label_files:
            vw, _ = probe_size(src)
            wm_filter = build_filter(
                vw,
                {"pos": p.get("wmpos", "br"), "size": float(p.get("wmsize", 15)),
                 "op": float(p.get("wmop", 80))} if wm_file else None,
                {"size": float(p.get("lbsize", 30))} if label_files else None)

        mode = p.get("mode", "copy")
        if wm_filter and mode == "copy":
            mode = "hw"
            log("Watermark/label butuh re-encode: mode cepat diganti ke mode GPU")

        preview = bool(p.get("preview"))
        with LOCK:
            STATE["preview"] = preview
        if preview:
            log(f"Pratinjau cepat: hanya {PREVIEW_SEC} detik pertama tiap episode")

        # --- analisis titik potong
        silences = []
        if p.get("snap") and not preview:
            set_stage("analyze", "Mencari jeda hening supaya dialog tidak terpotong…", 0.0)
            silences = find_silences(src, dur)
            log(f"Ditemukan {len(silences)} jeda hening")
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
                    log(f"Keyframe jarang, jumlah episode menjadi {len(cuts) - 1}")
                    n = len(cuts) - 1
        check_cancel()

        outdir = clean_path(p["outdir"]) if str(p.get("outdir", "")).strip() \
            else src.parent / f"{src.stem}_episodes"
        outdir.mkdir(parents=True, exist_ok=True)
        with LOCK:
            STATE["outdir"] = str(outdir)
            STATE["total"] = n
            STATE["done"] = 0

        hw_enc = pick_hw_encoder() if mode == "hw" else None
        if mode == "hw":
            log(f"Encoder GPU: {hw_enc}" if hw_enc
                else "Encoder GPU tidak ditemukan, memakai libx264")

        pad = max(2, len(str(n)))
        set_stage("cut", f"Memotong episode 1 dari {n}…", 0.0)
        for i in range(n):
            check_cancel()
            start, length = cuts[i], cuts[i + 1] - cuts[i]
            ext = src.suffix if mode == "copy" else ".mp4"
            rlen = min(length, PREVIEW_SEC) if preview else length
            tag = "_pratinjau" if preview else ""
            out = outdir / f"{src.stem}_ep{i+1:0{pad}d}{tag}{ext}"

            base = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start:.3f}", "-i", str(src)]
            if wm_file:
                base += ["-i", str(wm_file)]
            if label_files:
                base += ["-i", label_files[i]]
            base += ["-t", f"{rlen:.3f}"]
            if wm_filter:
                base += ["-filter_complex", wm_filter, "-map", "[v]",
                         "-map", "0:a?", "-pix_fmt", "yuv420p"]
            sw = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                  "-c:a", "aac", "-b:a", "160k"]
            if mode == "copy":
                attempts = [["-c", "copy", "-avoid_negative_ts", "make_zero"]]
            elif mode == "hw" and hw_enc:
                attempts = [["-c:v", hw_enc, "-b:v", "6M",
                             "-c:a", "aac", "-b:a", "160k"], sw]
            else:
                attempts = [sw]

            log(f"Episode {i+1}/{n}: {cuts[i]/60:.1f}m - {cuts[i+1]/60:.1f}m")
            set_stage("cut", f"Memotong episode {i+1} dari {n}…", i / n)
            tail = []
            for a, args in enumerate(attempts):
                tail = []
                pr = subprocess.Popen(
                    base + args + ["-progress", "pipe:1", "-nostats", str(out)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", **NOWIN)
                PROC["p"] = pr
                for line in pr.stdout:
                    line = line.strip()
                    m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
                    if m:
                        t = int(m.group(1)) / 1e6
                        set_frac((i + min(1.0, t / max(rlen, 0.1))) / n)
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
                    f"ffmpeg gagal di episode {i+1}: {' '.join(tail[-3:])[-300:]}")
            with LOCK:
                STATE["done"] = i + 1
            set_frac((i + 1) / n)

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
#pv,#pvl{display:block;max-height:54px;max-width:100%;margin-top:10px;background:#8a8a8a;border-radius:6px;padding:4px}
[hidden]{display:none!important}
</style>
<h1>Episode Splitter</h1>
<p class=lead>Bagi video panjang jadi beberapa episode, lengkap dengan watermark.</p>

<div id=form>
<label class=t>Video</label>
<div class=pr><input id=path type=text placeholder="Pilih file video, atau tempel path-nya di sini">
<button class="pick sec2" hidden onclick="pick('pick_file','path')">Pilih&hellip;</button></div>

<div class=row>
 <div><label class=t>Bagi berdasarkan</label>
  <select id=by><option value=episodes>Jumlah episode</option><option value=minutes>Menit per episode</option></select></div>
 <div><label class=t id=vl>Jumlah</label><input id=val type=number value=30 min=1 step=any></div>
</div>

<label class=t>Kecepatan &amp; kualitas</label>
<select id=mode>
 <option value=copy>Cepat (tanpa re-encode, titik potong menyesuaikan keyframe)</option>
 <option value=hw>Presisi + cepat (akselerasi GPU)</option>
 <option value=enc>Presisi (CPU, paling lambat)</option>
</select>
<label class=chk><input id=snap type=checkbox checked> Potong di jeda hening terdekat (dialog tidak terpotong)</label>
<label class=chk><input id=preview type=checkbox> Pratinjau cepat: hanya 15 detik pertama tiap episode</label>
<div class=hint>Cocok untuk mengecek label dan watermark tanpa menunggu seluruh video. Hasilnya diberi akhiran _pratinjau.</div>
<div class=hint>Titik potong boleh bergeser maksimal <input id=window type=number value=20 style="width:64px;padding:3px 6px"> detik.</div>

<div class=sec><h2>Label episode</h2>
<label class=chk style="margin-top:10px"><input id=lbon type=checkbox checked onchange="updateLb()"> Tampilkan label di tengah atas setiap episode</label>
<div id=p_lb>
 <div class=pr style="margin-top:10px"><input id=lbtext type=text value="Episode {n}" oninput="previewLb()">
 <input id=lbcolor type=color value="#ffffff" oninput="previewLb()" title="Warna teks"></div>
 <div class=hint>Pakai {n} untuk nomor episode dan {total} untuk nomor terakhir. Contoh: Episode {n}/{total}</div>
 <div class=row>
  <div><label class=t>Mulai dari nomor</label><input id=lbstart type=number value=1 min=0 oninput="previewLb()"></div>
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
 <div class=pr><input id=wmtext type=text placeholder="Contoh: @namakamu" oninput="preview()">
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
 <div class="ban cn" id=cn hidden>Proses dibatalkan. Episode yang belum selesai sudah dihapus.</div>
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
window.addEventListener('pywebviewready',()=>document.querySelectorAll('.pick').forEach(b=>b.hidden=false));
async function pick(fn,id){const v=await pywebview.api[fn]();if(v)$(id).value=v}

function textCanvas(t,color,bold,shadow,fs){
  const f=(bold?'700 ':'400 ')+fs+'px -apple-system,"Segoe UI",Helvetica,Arial,sans-serif';
  const m=document.createElement('canvas').getContext('2d'); m.font=f;
  const w=Math.ceil(m.measureText(t).width),pad=Math.round(fs*.3);
  const c=document.createElement('canvas'); c.width=w+pad*2; c.height=Math.round(fs*1.6);
  const x=c.getContext('2d'); x.font=f; x.textBaseline='middle'; x.fillStyle=color;
  if(shadow){x.shadowColor='rgba(0,0,0,.7)';x.shadowBlur=fs*.1;x.shadowOffsetX=x.shadowOffsetY=fs*.04}
  x.fillText(t,pad,c.height/2);
  return c;
}
function renderText(){
  const t=$('wmtext').value.trim(); if(!t) return null;
  return textCanvas(t,$('wmcolor').value,$('wmbold').checked,$('wmshadow').checked,120);
}
function preview(){const c=renderText(),i=$('pv');if(c){i.src=c.toDataURL('image/png');i.hidden=false}else i.hidden=true}
function lbCanvas(i,start,n){
  const t=$('lbtext').value.replace(/\{n\}/g,start+i).replace(/\{total\}/g,start+n-1).trim();
  return t?textCanvas(t,$('lbcolor').value,true,true,100):null;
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
  document.querySelectorAll('#form input,#form select,#form button').forEach(e=>e.disabled=b);
  $('go').disabled=b;$('stop').disabled=!b;
  $('go').textContent=b?'Memproses…':'Mulai potong';
  $('form').classList.toggle('busy',b);
}

$('go').onclick=async()=>{
  msg('');
  const wmtype=$('wmtype').value,v=$('val').value,by=$('by').value,lbon=$('lbon').checked;
  const body={path:$('path').value,by,episodes:v,minutes:v,mode:$('mode').value,
    snap:$('snap').checked,preview:$('preview').checked,window:$('window').value,outdir:$('outdir').value,
    wmtype,wm:$('wm').value,wmpos:$('wmpos').value,wmsize:$('wmsize').value,wmop:$('wmop').value};
  if(!body.path.trim()) return msg('Pilih file video dulu.');
  if(!(parseFloat(v)>0)) return msg('Isi jumlah episode atau menit dengan angka lebih dari 0.');
  if(wmtype=='logo'&&!body.wm.trim()) return msg('Pilih file logo dulu, atau ubah ke "Tanpa watermark".');
  if(wmtype=='text'){const c=renderText();if(!c) return msg('Isi teks watermark dulu, atau ubah ke "Tanpa watermark".');body.wmpng=c.toDataURL('image/png')}
  if(lbon&&!$('lbtext').value.trim()) return msg('Isi teks label episode, atau matikan label episode.');
  setBusy(true);
  try{
    if(lbon){
      let n=Math.trunc(parseFloat(v));
      if(by=='minutes'){
        const pr=await (await fetch('/probe',{method:'POST',body:JSON.stringify({path:body.path})})).json();
        if(pr.error) throw new Error(pr.error);
        n=Math.ceil(pr.duration/(parseFloat(v)*60));
      }
      n=Math.max(1,n);
      if(n>300) throw new Error('Label episode maksimal untuk 300 episode. Kurangi jumlah episode atau matikan label.');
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
      ?'Episode '+Math.min(s.done+1,s.total)+' dari '+s.total+' · berjalan '+fmt(s.elapsed)+(s.speed?' · kecepatan '+s.speed.toFixed(1)+'×':'')+(s.eta!=null?' · sisa ± '+fmt(s.eta):'')
      :'Berjalan '+fmt(s.elapsed)+' · mohon tunggu sebentar';
  }else if(s.result=='ok'){title=s.preview?'Pratinjau selesai':'Selesai';info=s.total+' episode · '+fmt(s.elapsed)}
  else if(s.result=='error'){title='Gagal'}
  else if(s.result=='cancel'){title='Dibatalkan'}
  $('title').textContent=title;$('info').textContent=info;
  $('ok').hidden=s.result!='ok';$('err').hidden=s.result!='error';$('cn').hidden=s.result!='cancel';
  $('oktxt').textContent=(s.preview?'Pratinjau selesai! ':'Berhasil! ')+s.total+' episode tersimpan di: '+s.outdir;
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

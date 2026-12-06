#!/usr/bin/env python3
"""
Buat ikon aplikasi (.icns untuk macOS, .ico untuk Windows) dari satu gambar PNG.

Pemakaian:
    pip install pillow
    python3 tools/make_icons.py                      # memakai assets/icon.png
    python3 tools/make_icons.py logo-saya.png        # atau file lain

Saran gambar: PNG persegi, minimal 1024x1024, latar transparan.
Gambar tidak persegi akan ditaruh di tengah kanvas persegi transparan.
Gambar yang tidak transparan (kotak penuh) otomatis diberi sudut membulat
dan jarak tepi untuk ikon macOS, supaya serasi dengan ikon aplikasi lain.
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
SIZE = 1024


def to_square(img):
    img = img.convert("RGBA")
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    return canvas.resize((SIZE, SIZE), Image.LANCZOS)


def is_opaque(img):
    return img.getchannel("A").getextrema()[0] == 255


def mac_style(img):
    """Sudut membulat + jarak tepi ~10% (gaya ikon macOS) untuk gambar kotak penuh."""
    inner = int(SIZE * 0.80)
    art = img.resize((inner, inner), Image.LANCZOS)
    mask = Image.new("L", (inner, inner), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, inner - 1, inner - 1),
                                           radius=int(inner * 0.225), fill=255)
    out = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    out.paste(art, ((SIZE - inner) // 2, (SIZE - inner) // 2), mask)
    return out


def main():
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else ASSETS / "icon.png"
    if not src.is_file():
        sys.exit(f"File tidak ditemukan: {src}")
    img = to_square(Image.open(src))
    ASSETS.mkdir(exist_ok=True)

    img.save(ASSETS / "icon.png")  # versi baku 1024x1024

    ico_sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]
    img.save(ASSETS / "icon.ico", format="ICO", sizes=ico_sizes)

    mac = mac_style(img) if is_opaque(img) else img
    mac.save(ASSETS / "icon.icns", format="ICNS")

    print("Selesai:")
    for n in ("icon.png", "icon.ico", "icon.icns"):
        print(f"  assets/{n}  ({(ASSETS / n).stat().st_size // 1024} KB)")
    if is_opaque(img):
        print("Catatan: gambar tidak transparan, ikon macOS diberi sudut membulat otomatis.")


if __name__ == "__main__":
    main()

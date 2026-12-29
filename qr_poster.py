#!/usr/bin/env python3
"""Step 5: QR poster generator.

Shop name + customer-page URL -> printable A4 poster PNG + PDF with a
big QR code. Prices are printed on the poster only if configured in
shop_config.json. Bangla text uses a Bengali font if found on the
system (Noto Sans Bengali); falls back to DejaVu (Bangla may not
render then -- install a Bengali font on the shop PC).

Run:
  .venv/bin/python qr_poster.py --name "রহিম ফটো স্টুডিও" \
      --url http://192.168.1.10:8765/ --out tests/poster
  (name/url default to shop_config.json values)
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont

import shop_config

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
W, H = 2480, 3508  # A4 @300dpi
GREEN = (22, 101, 52)
DARK = (28, 42, 30)

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
    "C:/Windows/Fonts/NirmalaB.ttf",   # Windows Bengali font
    "C:/Windows/Fonts/Nirmala.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def bn(n) -> str:
    return str(n).replace(".", "।").translate(
        str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


LATIN_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _is_latin(ch):
    return ord(ch) < 0x0980  # Bengali block starts at U+0980


def centered(draw, text, y, fnt, fill=DARK):
    """Center text; Latin runs use DejaVu (Bengali font lacks Latin)."""
    runs = []
    for ch in text:
        latin = _is_latin(ch)
        if runs and runs[-1][1] == latin:
            runs[-1][0] += ch
        else:
            runs.append([ch, latin])
    sized = []
    for run, latin in runs:
        f = fnt
        if latin and Path(LATIN_FONT).is_file():
            f = ImageFont.truetype(LATIN_FONT, int(fnt.size * 0.92))
        box = draw.textbbox((0, 0), run, font=f)
        sized.append((run, f, box))
    total = sum(b[2] - b[0] for _, _, b in sized)
    height = max(b[3] - b[1] for _, _, b in sized)
    x = (W - total) / 2
    for run, f, box in sized:
        draw.text((x - box[0], y), run, font=f, fill=fill)
        x += box[2] - box[0]
    return y + height


def make_poster(name: str, url: str, out_prefix: str,
                prices: dict | None = None,
                ai_price=None) -> dict:
    if not url:
        raise ValueError("URL লাগবে (QR কোথায় যাবে)। --url দিন বা "
                         "shop_config.json-এ url বসান।")
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 520], fill=GREEN)
    # FormPilot AI logo, top-left of the header band (shop name
    # stays the shop's own, centred).
    for cand in (Path(__file__).resolve().parent / "assets" / "logo.png",
                 BASE / "assets" / "logo.png"):
        if cand.is_file():
            logo = Image.open(cand).convert("RGBA")
            logo.thumbnail((300, 300))
            img.paste(logo, (90, 110), logo)
            break
    y = 110
    if name:
        y = centered(d, name, y, font(170), "white") + 40
    centered(d, "ছবি প্রিন্ট করুন", y, font(150), "white")

    y = 650
    y = centered(d, "QR স্ক্যান করে নিজের মোবাইল থেকে", y, font(105)) + 30
    y = centered(d, "পাসপোর্ট সাইজ ছবি প্রিন্ট করুন", y,
                 font(105)) + 90

    qr = qrcode.QRCode(border=2, box_size=10,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white") \
        .convert("RGB").resize((1500, 1500), Image.NEAREST)
    img.paste(qr_img, ((W - 1500) // 2, y))
    y += 1500 + 80

    y = centered(d, "১. QR স্ক্যান করুন   ২. ছবি দিন   ৩. প্রিন্ট চাপুন",
                 y, font(95)) + 70
    if prices:
        # Two lines of three so all six default prices fit the page.
        parts = [f"{bn(q)}টা {bn(p)} টাকা" for q, p in sorted(prices.items())]
        for i in range(0, len(parts), 3):
            label = "দাম: " if i == 0 else ""
            y = centered(d, label + "   ".join(parts[i:i + 3]), y,
                         font(95), GREEN) + 45
        y += 15
    if ai_price:
        # Owner 2026-12-29: AI edit costs +2 taka extra.
        y = centered(d, f"ভালো এডিট (AI) নিলে মাত্র +{bn(ai_price)} টাকা",
                     y, font(85), GREEN) + 55
    centered(d, url, y, font(64), (90, 90, 90))
    centered(d, "FormPilot AI", H - 150, font(72), GREEN)

    out = Path(out_prefix)
    out.parent.mkdir(parents=True, exist_ok=True)
    png, pdf = out.with_suffix(".png"), out.with_suffix(".pdf")
    img.save(png)
    img.save(pdf, resolution=300.0)
    return {"png": str(png), "pdf": str(pdf), "url": url,
            "shop_name": name, "prices_shown": bool(prices)}


def main():
    cfg = shop_config.load()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--name", default=cfg["shop_name"])
    ap.add_argument("--url", default=cfg["url"])
    ap.add_argument("--out", default=str(BASE / "tests" / "qr-poster"))
    args = ap.parse_args()
    result = make_poster(args.name, args.url, args.out,
                         prices=cfg["prices_taka"] or None,
                         ai_price=shop_config.ai_price(cfg) or None)
    print(result)


if __name__ == "__main__":
    main()

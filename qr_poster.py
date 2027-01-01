#!/usr/bin/env python3
"""Step 5: QR poster generator.

Shop name + customer-page URL -> printable A4 poster PNG + PDF with a
big QR code. Prices are printed on the poster only if configured in
shop_config.json. Bangla text uses a bundled Bengali font if present
(assets/fonts/ or static/fonts/, bundled into the .exe by the
PyInstaller spec's assets/static datas), else a system Bengali font
(Noto Sans Bengali / Windows Nirmala); falls back to DejaVu (Bangla
may not render then). make_poster() reports which font was used and
whether it really covers Bangla, so the desktop app can warn instead
of silently printing broken text (UPDATE-PLAN MUST 10).

QR: quiet zone is the spec's 4 modules and every module is an exact
integer number of pixels (no resize), so phone cameras scan it
reliably. Long shop names / URLs shrink, then wrap, instead of
running off the page. The finished poster QR is decoded back
(OpenCV when available) and must match the URL exactly, or the
poster is refused instead of printing a wrong QR. The poster
lists all services (passport photo, document PDF/Word/JPG,
ID card), not only passport photos.

Run:
  .venv/bin/python qr_poster.py --name "রহিম ফটো স্টুডিও" \
      --url http://192.168.1.10:8765/ --out tests/poster
  (name/url default to shop_config.json values)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont, features

import shop_config

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
W, H = 2480, 3508  # A4 @300dpi
GREEN = (22, 101, 52)
DARK = (28, 42, 30)
MARGIN_X = 140          # text must stay inside W - 2*MARGIN_X
QR_TARGET_PX = 1500     # QR drawn at integer module size <= this
QR_QUIET_MODULES = 4    # QR spec quiet zone (was 2: scan risk)


def _resource_roots() -> list[Path]:
    """Where bundled files (logo, fonts) may live, best first:
    PyInstaller _MEIPASS, the .exe's own folder (onedir build),
    this file's folder (source run), app-data home."""
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    roots.append(BASE)
    seen, out = set(), []
    for r in roots:
        if str(r) not in seen:
            seen.add(str(r))
            out.append(r)
    return out


def _find_resource(*parts: str) -> Path | None:
    for root in _resource_roots():
        cand = root.joinpath(*parts)
        if cand.is_file():
            return cand
    return None


# Bundled Bangla font (packaging: drop HindSiliguri-Bold.ttf or
# NotoSansBengali-Bold.ttf into assets/fonts/ -- the spec already
# bundles assets/ and static/ wholesale, no spec change needed).
_BUNDLED_FONT_NAMES = ("HindSiliguri-Bold.ttf",
                       "NotoSansBengali-Bold.ttf",
                       "HindSiliguri-Regular.ttf",
                       "NotoSansBengali-Regular.ttf")
_SYSTEM_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
    "C:/Windows/Fonts/NirmalaB.ttf",   # Windows Bengali font
    "C:/Windows/Fonts/Nirmala.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


def _font_candidates() -> list[Path]:
    out = []
    for root in _resource_roots():
        for folder in ("assets", "static"):
            for name in _BUNDLED_FONT_NAMES:
                out.append(root / folder / "fonts" / name)
    out += [Path(p) for p in _SYSTEM_FONT_CANDIDATES]
    return out


def bangla_font_status() -> dict:
    """Which font the poster will use, and whether Bangla (incl.
    conjunct shaping via libraqm) will really render. Desktop app
    can surface `warning_bn` instead of a silently broken poster."""
    chosen = next((p for p in _font_candidates() if p.is_file()), None)
    name = chosen.name.lower() if chosen else ""
    bangla_ok = any(k in name for k in
                    ("bengali", "hindsiliguri", "nirmala"))
    raqm = bool(features.check("raqm"))
    warning = ""
    if not bangla_ok:
        warning = ("বাংলা ফন্ট পাওয়া যায়নি — পোস্টারের বাংলা লেখা "
                   "ভাঙতে পারে। assets/fonts/ ফোল্ডারে "
                   "HindSiliguri-Bold.ttf রাখুন।")
    elif not raqm:
        warning = ("যুক্তাক্ষর ঠিকমতো বসার libraqm নেই — পোস্টারে "
                   "কিছু যুক্তাক্ষর ভাঙতে পারে।")
    return {"font_path": str(chosen) if chosen else None,
            "bangla_font": bangla_ok, "raqm_shaping": raqm,
            "warning_bn": warning}


def font(size: int) -> ImageFont.FreeTypeFont:
    for path in _font_candidates():
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def bn(n) -> str:
    return str(n).replace(".", "।").translate(
        str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


LATIN_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _is_latin(ch):
    return ord(ch) < 0x0980  # Bengali block starts at U+0980


def _runs(draw, text, fnt):
    """Split text into Latin/Bangla runs with per-run fonts
    (some Bengali fonts lack Latin glyphs)."""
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
    return sized


def text_width(draw, text, fnt) -> float:
    return sum(b[2] - b[0] for _, _, b in _runs(draw, text, fnt))


def centered(draw, text, y, fnt, fill=DARK):
    """Center text; Latin runs use DejaVu (Bengali font lacks Latin)."""
    sized = _runs(draw, text, fnt)
    total = sum(b[2] - b[0] for _, _, b in sized)
    height = max(b[3] - b[1] for _, _, b in sized)
    x = (W - total) / 2
    for run, f, box in sized:
        draw.text((x - box[0], y), run, font=f, fill=fill)
        x += box[2] - box[0]
    return y + height


def fit_font(draw, text, start_size, max_width, min_size=40):
    """Largest font <= start_size at which text fits max_width
    (long shop name / URL shrink instead of overflowing)."""
    size = start_size
    while size > min_size and \
            text_width(draw, text, font(size)) > max_width:
        size = max(min_size, int(size * 0.92))
    return font(size)


def wrap_lines(draw, text, fnt, max_width, max_lines=2):
    """Word-wrap to at most max_lines; a single over-long word
    (e.g. a URL with no spaces) is hard-split at / . - breaks."""
    if text_width(draw, text, fnt) <= max_width:
        return [text]
    words = text.split()
    if len(words) == 1:  # URL-like: break after separators
        words, buf = [], ""
        for ch in text:
            buf += ch
            if ch in "/.-_?=&":
                words.append(buf)
                buf = ""
        if buf:
            words.append(buf)
        joiner = ""
    else:
        joiner = " "
    lines, cur = [], ""
    for i, word in enumerate(words):
        trial = word if not cur else cur + joiner + word
        if cur and text_width(draw, trial, fnt) > max_width:
            lines.append(cur)
            cur = word
            if len(lines) == max_lines - 1:
                # last line takes the rest (shrunk by caller if needed)
                rest = words[i:]
                lines.append(joiner.join(rest))
                return lines
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines[:max_lines]


def centered_fit(draw, text, y, start_size, fill=DARK,
                 max_width=W - 2 * MARGIN_X, max_lines=1,
                 line_gap=18):
    """Center text, shrinking the font and (if allowed) wrapping
    so it never runs off the page. Returns new y."""
    fnt = fit_font(draw, text, start_size, max_width)
    lines = wrap_lines(draw, text, fnt, max_width, max_lines)
    if len(lines) > 1:  # wrapped: prefer a bigger font that fits lines
        size = start_size
        while size > fnt.size:
            cand = font(size)
            cand_lines = wrap_lines(draw, text, cand, max_width,
                                    max_lines)
            if all(text_width(draw, ln, cand) <= max_width
                   for ln in cand_lines):
                fnt, lines = cand, cand_lines
                break
            size = int(size * 0.94)
    for line in lines:
        # final safety: shrink any single line still too wide
        lf = fit_font(draw, line, fnt.size, max_width)
        y = centered(draw, line, y, lf, fill) + line_gap
    return y - line_gap


def make_qr_image(url: str, target_px: int = QR_TARGET_PX):
    """QR image with spec quiet zone (4 modules) and exact integer
    module pixels -- never resized, so modules stay perfectly even.
    Returns (image, modules_incl_quiet_zone, box_px)."""
    qr = qrcode.QRCode(border=QR_QUIET_MODULES, box_size=1,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    modules = qr.modules_count + 2 * QR_QUIET_MODULES
    box = max(1, target_px // modules)
    qr.box_size = box
    img = qr.make_image(fill_color="black", back_color="white") \
        .convert("RGB")
    assert img.size == (modules * box, modules * box)
    return img, modules, box


def decode_qr_image(img) -> str | None:
    """Decode a QR from a PIL image. None = no decoder available
    or nothing decoded."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    try:
        arr = cv2.cvtColor(np.array(img.convert("RGB")),
                           cv2.COLOR_RGB2BGR)
        data, _points, _straight = \
            cv2.QRCodeDetector().detectAndDecode(arr)
        return data or None
    except Exception:
        return None


def verify_poster_qr(qr_img, poster_img, url: str) -> dict:
    """Decode-back check: the QR as drawn, then the whole poster.
    checked=False only when OpenCV is unavailable (warning, not
    silent success); a decoded mismatch is a hard failure."""
    decoded = decode_qr_image(qr_img)
    if decoded is None:
        decoded = decode_qr_image(poster_img)
    try:
        import cv2  # noqa: F401
        decoder_available = True
    except Exception:
        decoder_available = False
    if not decoder_available:
        return {"checked": False, "decoded_url": None,
                "warning_bn": "QR যাচাই করার OpenCV নেই — ছাপার "
                              "আগে নিজের মোবাইলে scan করে দেখুন।"}
    if decoded != url:
        raise ValueError(
            "পোস্টারের QR যাচাইয়ে মেলেনি — ভুল QR ছাপা ঠেকাতে "
            "পোস্টার বানানো বন্ধ রাখা হয়েছে। URL দেখে আবার "
            "চেষ্টা করুন।")
    return {"checked": True, "decoded_url": decoded,
            "warning_bn": ""}


SERVICES_LINE_BN = "পাসপোর্ট ছবি · ডকুমেন্ট (PDF/Word/JPG) · ID কার্ড প্রিন্ট"


def make_poster(name: str, url: str, out_prefix: str,
                prices: dict | None = None,
                ai_price=None,
                doc_prices: dict | tuple | None = None) -> dict:
    """doc_prices: {"bw": taka, "colour": taka} (or (bw, colour))
    per-page document rates, printed under the photo prices."""
    if not url:
        raise ValueError("URL লাগবে (QR কোথায় যাবে)। --url দিন বা "
                         "shop_config.json-এ url বসান।")
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    # Header band grows if a long shop name wraps to two lines.
    # Name/title stay clear of the logo (90..390px) on both sides.
    head_w = W - 2 * 430
    name_lines = 0
    if name:
        probe = fit_font(d, name, 170, head_w)
        name_lines = len(wrap_lines(d, name, probe, head_w, 2))
    band_h = 520 if name_lines <= 1 else 700
    d.rectangle([0, 0, W, band_h], fill=GREEN)
    # FormPilot AI logo, top-left of the header band (shop name
    # stays the shop's own, centred). _MEIPASS-aware: in the frozen
    # exe the logo lives under sys._MEIPASS/assets, not next to
    # this file (UPDATE-PLAN MUST 10).
    logo_path = _find_resource("assets", "logo.png") or \
        _find_resource("static", "logo.png")
    if logo_path is not None:
        logo = Image.open(logo_path).convert("RGBA")
        logo.thumbnail((300, 300))
        # Soft cream plate (never pure white) so the FormPilot AI
        # logo reads clearly on the green header band.
        d.rounded_rectangle(
            [78, 98, 78 + logo.width + 24, 98 + logo.height + 24],
            radius=36, fill=(238, 244, 255))
        img.paste(logo, (90, 110), logo)
    y = 110
    if name:
        y = centered_fit(d, name, y, 170, "white",
                         max_width=head_w, max_lines=2) + 40
    centered_fit(d, "ছবি প্রিন্ট করুন", y, 150, "white",
                 max_width=head_w)

    y = band_h + 130
    y = centered_fit(d, "QR স্ক্যান করে নিজের মোবাইল থেকে", y, 105) + 30
    y = centered_fit(d, "পাসপোর্ট সাইজ ছবি প্রিন্ট করুন", y, 105) + 90

    # Reserve room for the lines below the QR so a long name/URL
    # can never push text off the bottom; QR shrinks (still exact
    # integer modules) only if space is really tight.
    below = 165 + 70 + 130                # steps + services lines
    if prices:
        below += 140 * ((len(prices) + 2) // 3) + 15
    if doc_prices:
        below += 140
    if ai_price:
        below += 140
    below += 2 * 85 + 80                  # URL (<=2 lines) + gap
    qr_target = min(QR_TARGET_PX, H - 190 - y - below)
    qr_img, qr_modules, qr_box = make_qr_image(
        url, max(600, qr_target))
    img.paste(qr_img, ((W - qr_img.width) // 2, y))
    y += qr_img.height + 80

    y = centered_fit(d, "১. QR স্ক্যান করুন   ২. ছবি দিন   ৩. প্রিন্ট চাপুন",
                     y, 95) + 55
    y = centered_fit(d, SERVICES_LINE_BN, y, 82, GREEN) + 60
    if prices:
        # Two lines of three so all six default prices fit the page.
        parts = [f"{bn(q)}টা {bn(p)} টাকা"
                 for q, p in sorted(prices.items())]
        for i in range(0, len(parts), 3):
            label = "দাম: " if i == 0 else ""
            y = centered_fit(d, label + "   ".join(parts[i:i + 3]),
                             y, 95, GREEN) + 45
        y += 15
    doc_shown = False
    if doc_prices:
        if isinstance(doc_prices, dict):
            bw = doc_prices.get("bw")
            colour = doc_prices.get("colour")
        else:
            bw, colour = doc_prices
        bits = []
        if bw:
            bits.append(f"সাদা-কালো পৃষ্ঠাপ্রতি {bn(bw)} টাকা")
        if colour:
            bits.append(f"রঙিন {bn(colour)} টাকা")
        if bits:
            y = centered_fit(
                d, "ডকুমেন্ট প্রিন্ট: " + ", ".join(bits),
                y, 85, GREEN) + 55
            doc_shown = True
    if ai_price:
        # Owner 2026-12-29: AI edit costs +2 taka extra.
        y = centered_fit(
            d, f"ভালো এডিট (AI) নিলে মাত্র +{bn(ai_price)} টাকা",
            y, 85, GREEN) + 55
    centered_fit(d, url, y, 64, (90, 90, 90), max_lines=2)
    centered(d, "FormPilot AI", H - 150, font(72), GREEN)

    qr_check = verify_poster_qr(qr_img, img, url)
    out = Path(out_prefix)
    out.parent.mkdir(parents=True, exist_ok=True)
    png, pdf = out.with_suffix(".png"), out.with_suffix(".pdf")
    img.save(png)
    img.save(pdf, resolution=300.0)
    status = bangla_font_status()
    return {"png": str(png), "pdf": str(pdf), "url": url,
            "shop_name": name, "prices_shown": bool(prices),
            "doc_prices_shown": doc_shown,
            "qr_modules": qr_modules, "qr_box_px": qr_box,
            "qr_px": qr_img.width,
            "qr_quiet_zone_modules": QR_QUIET_MODULES,
            "logo_found": logo_path is not None,
            "font_path": status["font_path"],
            "bangla_font": status["bangla_font"],
            "raqm_shaping": status["raqm_shaping"],
            "font_warning_bn": status["warning_bn"],
            "services_shown": SERVICES_LINE_BN,
            "qr_decode_checked": qr_check["checked"],
            "qr_decoded_url": qr_check["decoded_url"],
            "qr_decode_warning_bn": qr_check["warning_bn"]}


def main():
    cfg = shop_config.load()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--name", default=cfg["shop_name"])
    ap.add_argument("--url", default=cfg["url"])
    ap.add_argument("--out", default=str(BASE / "tests" / "qr-poster"))
    args = ap.parse_args()
    result = make_poster(
        args.name, args.url, args.out,
        prices=cfg["prices_taka"] or None,
        ai_price=shop_config.ai_price(cfg) or None,
        doc_prices={"bw": cfg.get("doc_bw_price_taka"),
                    "colour": cfg.get("doc_colour_price_taka")})
    print(result)


if __name__ == "__main__":
    main()

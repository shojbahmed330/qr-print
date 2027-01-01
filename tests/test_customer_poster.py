#!/usr/bin/env python3
"""CUSTOMER/POSTER update (UPDATE-PLAN MUST 10 + SHOULD customer
page + ID/JPG edges + NICE poster doc prices/QR decode/EN toggle).

Poster: quiet zone 4 modules, integer module pixels, QR actually
decodes (OpenCV), long name/URL fit inside the page, logo+font
found via sys._MEIPASS (frozen exe), document prices printed.
Sheet engine helpers: portrait ID card plans at full 100mm wide
(rotated), cut guides drawn outside the card, small-JPG warning
data, Bangla-numeral page-range normalization.
Customer page: HEIC + big-file Bangla messages, preview skeletons,
retry buttons, order-status poller (never /api/queue), Bangla
numerals normalized before sending, low-res warning, EN toggle.
JS logic is extracted and run in Node where practical.
Run: .venv/bin/python tests/test_customer_poster.py
"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PIL import Image  # noqa: E402
import qr_poster  # noqa: E402
import sheet_engine as se  # noqa: E402

checks = []


def check(label, cond):
    checks.append((label, bool(cond)))
    assert cond, label


tmp = Path(tempfile.mkdtemp(prefix="poster-test-"))
LONG_NAME = ("রহিম উদ্দিন ফটো স্টুডিও অ্যান্ড ডিজিটাল প্রিন্টিং "
             "সেন্টার রাজশাহী শাখা")
LONG_URL = ("https://qr-print-cloud.onrender.com/s/"
            "very-long-shop-id-123456789/?pl=abcdefghijklmnopqrstuvwxyz")
PRICES = {4: 20, 8: 40, 12: 55, 16: 70, 20: 85, 24: 100}

# ---------------------------------------------------------- QR core
qr_img, modules, box = qr_poster.make_qr_image(LONG_URL)
check("quiet zone is 4 modules", qr_poster.QR_QUIET_MODULES == 4)
check("qr size is exact integer modules",
      qr_img.size == (modules * box, modules * box))
px = qr_img.load()
quiet_px = 4 * box
check("quiet zone rows/cols are white",
      all(px[x, y] == (255, 255, 255)
          for y in list(range(quiet_px)) +
          list(range(qr_img.height - quiet_px, qr_img.height))
          for x in range(0, qr_img.width, 37)))
check("every module block is uniform (no resize blur)",
      all(len({px[x + dx, y + dy]
               for dx in (0, box - 1) for dy in (0, box - 1)}) == 1
          for y in range(0, qr_img.height, box)
          for x in range(0, qr_img.width, box)))

# ---------------------------------------------------------- poster
r = qr_poster.make_poster(LONG_NAME, LONG_URL, str(tmp / "poster"),
                          prices=PRICES, ai_price=2,
                          doc_prices={"bw": 5, "colour": 20})
check("poster png+pdf written",
      Path(r["png"]).is_file() and Path(r["pdf"]).is_file())
check("doc prices shown", r["doc_prices_shown"])
check("result reports qr geometry",
      r["qr_quiet_zone_modules"] == 4
      and r["qr_px"] == r["qr_modules"] * r["qr_box_px"])
check("logo found", r["logo_found"])
check("bangla font status reported", r["bangla_font"] in (True, False)
      and "font_warning_bn" in r)
poster = Image.open(r["png"]).convert("RGB")
check("poster is A4 300dpi", poster.size == (2480, 3508))
# No dark ink in the outer 60px columns below the header band:
# long name/URL/prices must not run off the page.
below = poster.crop((0, 760, 2480, 3350))
dark = below.convert("L").point(lambda v: 255 if v < 90 else 0)
bbox = dark.getbbox()
check("content stays inside side margins",
      bbox and bbox[0] >= 60 and bbox[2] <= 2480 - 60)

try:
    import cv2
    import numpy as np
    data, _, _ = cv2.QRCodeDetector().detectAndDecode(
        cv2.cvtColor(np.array(poster), cv2.COLOR_RGB2BGR))
    check("poster QR decodes to the exact URL", data == LONG_URL)
except ImportError:
    print("SKIP cv2 decode (not installed)")

# Short name / LAN url still fine, prices unchanged.
r2 = qr_poster.make_poster("কসমিড মার্ট", "http://192.168.1.10:8765/",
                           str(tmp / "poster2"), prices=PRICES,
                           ai_price=2)
check("short poster ok", r2["prices_shown"] and not r2["doc_prices_shown"])

# ------------------------------------------- frozen exe (_MEIPASS)
fake = tmp / "meipass"
(fake / "assets" / "fonts").mkdir(parents=True)
Image.new("RGBA", (200, 200), (255, 0, 0, 255)).save(
    fake / "assets" / "logo.png")
src_font = Path("/usr/share/fonts/truetype/noto/"
                "NotoSansBengali-Bold.ttf")
if src_font.is_file():
    shutil.copy(src_font, fake / "assets" / "fonts" /
                "HindSiliguri-Bold.ttf")
old_meipass = getattr(sys, "_MEIPASS", None)
sys._MEIPASS = str(fake)
try:
    check("logo resolved via _MEIPASS",
          qr_poster._find_resource("assets", "logo.png")
          == fake / "assets" / "logo.png")
    if src_font.is_file():
        st = qr_poster.bangla_font_status()
        check("bundled font preferred + bangla ok",
              st["font_path"].endswith("HindSiliguri-Bold.ttf")
              and st["bangla_font"])
    r3 = qr_poster.make_poster("দোকান", "http://x.example/",
                               str(tmp / "poster3"))
    p3 = Image.open(r3["png"]).convert("RGB")
    check("MEIPASS logo actually pasted (red at logo spot)",
          p3.getpixel((150, 170))[0] > 200
          and p3.getpixel((150, 170))[1] < 80)
finally:
    if old_meipass is None:
        del sys._MEIPASS
    else:
        sys._MEIPASS = old_meipass

# --------------------------------------------- ID card / JPG edges
land = se.idcard_placements([(1712, 1080), (1712, 1080)])
port = se.idcard_placements([(1080, 1712), (1080, 1712)])
check("landscape ID is 100mm wide, not rotated",
      all(p["width_mm"] == 100.0 and not p["rotate"] for p in land))
check("portrait ID is STILL 100mm wide (rotated plan)",
      all(p["width_mm"] == 100.0 and p["rotate"] for p in port))
check("portrait pair fits page height",
      port[-1]["box"][1] + port[-1]["box"][3] <= 3508 - 150)
single = se.idcard_placements([(1080, 1712)])
check("single portrait ID 100mm + centred",
      single[0]["width_mm"] == 100.0
      and abs(single[0]["box"][1] + single[0]["box"][3] / 2
              - 3508 / 2) < 2)
canvas = Image.new("RGB", (2480, 3508), "white")
se.draw_cut_guides(canvas, [p["box"] for p in land])
x, y, w, h = land[0]["box"]
check("cut guide drawn outside card box",
      any(canvas.getpixel((gx, y - 6)) == (150, 150, 150)
          for gx in range(x, x + w))
      and canvas.getpixel((x + w // 2, y + 5)) == (255, 255, 255))

check("small JPG warns", se.jpg_a4_print_warning(800, 600)["level"]
      in ("low", "very_low")
      and se.jpg_a4_print_warning(800, 600)["message_bn"])
check("tiny JPG very_low",
      se.jpg_a4_print_warning(320, 240)["level"] == "very_low")
check("big JPG ok, no warning",
      se.jpg_a4_print_warning(4000, 3000)["level"] == "ok"
      and se.jpg_a4_print_warning(4000, 3000)["message_bn"] == "")
check("small ID photo warns",
      se.idcard_print_warning(400, 250)["level"] != "ok")
check("bangla digits normalized",
      se.normalize_bangla_digits("১-৩,৫") == "1-3,5"
      and se.normalize_bangla_digits("৫–৭") == "5-7")

# --------------------------------------------------- customer page
html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
for label, needle in [
        ("HEIC message", "HEIC_MSG"), ("HEIC detect", "isHeic"),
        ("big file message", "bigFileMsg"),
        ("preview skeleton", "sheetSkeleton"),
        ("bg skeleton", "bgSkeleton"),
        ("doc skeleton", "docSkeleton"),
        ("id skeleton", "idSkeleton"),
        ("retry buttons", "offerRetry"),
        ("order status poller", "startOrderStatus"),
        ("status steps bn", "দোকানে পৌঁছেছে"),
        ("low-res warning js", "lowResWarning"),
        ("english toggle", "langToggle"),
        ("range normalized on send",
         "page_range: normalizeDigits"),
        ("range normalized for price",
         'normalizeDigits($("docRange")')]:
    check("index.html: " + label, needle in html)
check("customer page never polls shop-PIN queue endpoint",
      'fetch(apiUrl("/queue")' not in html
      and 'fetch("/api/queue' not in html)
check("AI approval flow untouched",
      "/ai-request" in html and "aiRequestId" in html)
queue_html = (ROOT / "static" / "queue.html").read_text(encoding="utf-8")
check("queue retry button", "আবার চেষ্টা করুন" in queue_html)

# Extract pure JS helpers and run them in Node.
m = re.search(r"const normalizeDigits.*?;", html, re.S | re.M)
m2 = re.search(r"function lowResWarning.*?^}", html, re.S | re.M)
m3 = re.search(r"const isHeic.*?;", html, re.S)
assert m and m2 and m3, "JS helpers not found"
harness = m.group(0) + "\n" + m2.group(0) + "\n" + m3.group(0) + """
function eq(got, want, label) {
  if (got !== want) throw new Error(label + ": " + got + " != " + want);
}
eq(normalizeDigits("১-৩,৫"), "1-3,5", "bangla range");
eq(normalizeDigits("৫–৭"), "5-7", "en dash range");
eq(normalizeDigits(""), "", "empty range");
eq(isHeic({name: "IMG_1.HEIC", type: ""}), true, "heic ext");
eq(isHeic({name: "a.jpg", type: "image/jpeg"}), false, "jpg not heic");
if (!lowResWarning(800, 600, 184.6, 138.5)) throw new Error("small jpg must warn");
eq(lowResWarning(4000, 3000, 184.6, 138.5), "", "big jpg no warn");
console.log("node helpers ok");
"""
node = shutil.which("node")
if node:
    out = subprocess.run([node, "-e", harness], capture_output=True,
                         text=True)
    check("node JS helpers pass: " + out.stderr.strip(),
          out.returncode == 0 and "node helpers ok" in out.stdout)
else:
    print("SKIP node helpers (node not installed)")

print(f"OK {len(checks)} checks")
for label, _ in checks:
    print(" -", label)

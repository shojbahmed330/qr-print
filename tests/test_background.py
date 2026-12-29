"""Background choice end-to-end: page wiring + server sheet pixels.

All 8 backgrounds (owner 2026-12-29 added soft grey / light green /
light pink / cream / lavender to white / light blue / original):
options list + Bangla labels + swatch colours, and the generated
sheet's cell-corner pixel must match the chosen colour.
"""
import base64, io, json, pathlib, subprocess, sys, time, urllib.request
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent
html = (ROOT / "static/index.html").read_text()
assert 'id="backgrounds"' in html
assert '$("backgrounds").addEventListener("change"' in html, "no bg change handler"
assert "BG_FRAME" in html and "#add8f0" in html
assert "swatch" in html, "no colour swatch on customer page"
assert "invalidatePreview" in html
print("page wiring OK")

EXPECTED = {  # id: (Bangla label, RGB or None for original)
    "white": ("সাদা", (255, 255, 255)),
    "light_blue": ("হালকা নীল", (173, 216, 240)),
    "soft_grey": ("হালকা ধূসর", (220, 224, 227)),
    "light_green": ("হালকা সবুজ", (198, 232, 205)),
    "light_pink": ("হালকা গোলাপি", (248, 214, 222)),
    "cream": ("ক্রিম", (250, 240, 214)),
    "lavender": ("হালকা বেগুনি", (221, 214, 243)),
    "original": ("আসলটাই থাকুক", None),
}

src = ROOT / "tests/bg-edge-source.jpg"
img64 = "data:image/jpeg;base64," + base64.b64encode(src.read_bytes()).decode()
proc = subprocess.Popen([sys.executable, "server.py", "--port", "8877"],
                        cwd=ROOT, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            opts = json.load(urllib.request.urlopen(
                "http://127.0.0.1:8877/api/options", timeout=2)); break
        except Exception:
            time.sleep(0.2)
    assert [b["id"] for b in opts["backgrounds"]] == list(EXPECTED), \
        opts["backgrounds"]
    for b in opts["backgrounds"]:
        label, rgb = EXPECTED[b["id"]]
        assert b["label"] == label, b
        want = None if rgb is None else "#%02x%02x%02x" % rgb
        assert b["color"] == want, (b, want)
    print("options OK:", [(b["id"], b["color"]) for b in opts["backgrounds"]])

    sheets = {}
    for bg, (label, rgb) in EXPECTED.items():
        body = json.dumps({"image": img64, "preset": "passport_shop",
                           "background": bg, "count": 4}).encode()
        req = urllib.request.Request(
            "http://127.0.0.1:8877/api/preview", data=body,
            headers={"Content-Type": "application/json"})
        d = json.load(urllib.request.urlopen(req, timeout=120))
        assert d["background_label"] == label, d
        raw = urllib.request.urlopen(
            "http://127.0.0.1:8877" + d["preview_url"], timeout=10).read()
        sheets[bg] = Image.open(io.BytesIO(raw)).convert("RGB")
        print(bg, "preview_id", d["preview_id"], sheets[bg].size)

    # Sample inside first photo cell (top-left area, away from face):
    # sheet top margin 5mm, side 3mm at 300dpi -> cell starts ~(35,59)px;
    # rotated cell 48x38mm. Corner of cell = background colour.
    def corner(im):
        return im.getpixel((60, 85))
    for bg, (label, rgb) in EXPECTED.items():
        px = corner(sheets[bg])
        print(f"cell corner {bg}: {px} expected {rgb}")
        if rgb is None:
            assert px != corner(sheets["white"])
            assert px != corner(sheets["light_blue"])
        else:  # JPEG tolerance
            assert all(abs(px[i] - rgb[i]) <= 12 for i in range(3)), \
                (bg, px, rgb)
    print("ALL PASS")
finally:
    proc.terminate()

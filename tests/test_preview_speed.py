#!/usr/bin/env python3
"""Preview speed fix (owner-approved 2026-12-29): cutout cache,
upload-once image_id, phone downscale wiring, exact bg colours,
face colour unchanged between backgrounds, full-size sheet."""
import base64
import io
import json
import pathlib
import subprocess
import sys
import time
import urllib.request

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent
html = (ROOT / "static/index.html").read_text()
assert "1600 / Math.max" in html, "no phone downscale"
assert "image_id: imageId" in html, "no upload-once id"
assert 'imageOrientation: "from-image"' in html
print("page wiring OK")

src = ROOT / "tests/bg-edge-source.jpg"
img64 = "data:image/jpeg;base64," + base64.b64encode(
    src.read_bytes()).decode()
proc = subprocess.Popen(
    [sys.executable, "server.py", "--port", "8878"], cwd=ROOT,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def preview(payload):
    req = urllib.request.Request(
        "http://127.0.0.1:8878/api/preview",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    t = time.time()
    d = json.load(urllib.request.urlopen(req, timeout=120))
    return time.time() - t, d


try:
    for _ in range(50):
        try:
            urllib.request.urlopen(
                "http://127.0.0.1:8878/api/options", timeout=2)
            break
        except Exception:
            time.sleep(0.2)
    base = {"preset": "passport_shop", "count": 4,
            "zoom": 1.0, "offset_y": 0}
    dt, d1 = preview({**base, "image": img64, "background": "white"})
    assert d1["image_id"].startswith("im-"), d1
    print(f"first white {dt:.2f}s image_id {d1['image_id']}")
    singles = {}
    for bg, rgb in (("light_blue", (173, 216, 240)),
                    ("white", (255, 255, 255)),
                    ("cream", (250, 240, 214))):
        dt, d = preview({**base, "image_id": d1["image_id"],
                         "background": bg})
        assert d["cutout_cached"] is True, (bg, d)
        raw = urllib.request.urlopen(
            "http://127.0.0.1:8878" + d["single_url"],
            timeout=10).read()
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        singles[bg] = im
        px = im.getpixel((5, 5))
        assert all(abs(px[i] - rgb[i]) <= 2 for i in range(3)), \
            (bg, px, rgb)
        assert im.size == (449, 567), im.size
        print(f"bg tap {bg} {dt:.2f}s corner {px}")
        assert dt < 2.0, f"cached bg tap too slow: {dt:.2f}s"
    # Face colour must not shift with background: centre patch.
    def centre(im):
        box = im.crop((200, 200, 250, 250))
        px = list(box.getdata())
        return tuple(sum(c[i] for c in px) / len(px)
                     for i in range(3))
    a, b = centre(singles["white"]), centre(singles["light_blue"])
    assert all(abs(a[i] - b[i]) <= 2 for i in range(3)), (a, b)
    print("face centre white vs blue:", a, b)
    # Zoom change = cache miss (new framing), still works.
    dt, d = preview({**base, "image_id": d1["image_id"],
                     "background": "white", "zoom": 1.2})
    assert d["cutout_cached"] is False, d
    print(f"zoom change {dt:.2f}s (cache miss, expected)")
    # Sheet stays full A4 300dpi.
    raw = urllib.request.urlopen(
        "http://127.0.0.1:8878" + d["preview_url"], timeout=10).read()
    assert Image.open(io.BytesIO(raw)).size == (2480, 3508)
    print("ALL PASS")
finally:
    proc.terminate()

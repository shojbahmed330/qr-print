#!/usr/bin/env python3
"""Zoom (ছবি ছোট বড়) + offset_y (মুখ ওপর নিচে) must change the
final sheet crop, and the server must accept/record them."""
import base64
import io
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw  # noqa: E402
import sheet_engine as se  # noqa: E402

BASE = Path(__file__).resolve().parent.parent
TMP = BASE / "tests" / "_zoom_tmp"
TMP.mkdir(exist_ok=True)

# Synthetic portrait: horizontal colour bands + a face-like circle,
# so crop window changes are measurable in pixels.
img = Image.new("RGB", (600, 900), (240, 240, 240))
d = ImageDraw.Draw(img)
for i, c in enumerate([(200, 30, 30), (30, 200, 30), (30, 30, 200),
                       (200, 200, 30), (30, 200, 200), (200, 30, 200)]):
    d.rectangle([0, i * 150, 600, (i + 1) * 150], fill=c)
d.ellipse([200, 180, 400, 420], fill=(240, 200, 170))
src = TMP / "src.jpg"
img.save(src, quality=95)

def sheet_bytes(name, zoom, offset):
    r = se.make_sheet(str(src), "passport_shop", 4, "original",
                      str(TMP / name), enhance=False,
                      zoom=zoom, offset_y=offset)
    assert r["zoom"] == zoom and r["offset_y"] == offset, r
    return (TMP / f"{name}.jpg").read_bytes()

base = sheet_bytes("base", 1.0, 0)
zoomed = sheet_bytes("zoomed", 1.6, 0)
wider = sheet_bytes("wider", 0.75, 0)
down = sheet_bytes("down", 1.0, 50)
up = sheet_bytes("up", 1.0, -50)
assert len({base, zoomed, wider, down, up}) == 5, "sheets must differ"
print("engine: zoom/offset change sheet crop OK")

# Server round-trip: preview with zoom/offset recorded in meta,
# invalid values rejected in Bangla.
port = 8877
proc = subprocess.Popen(
    [sys.executable, str(BASE / "server.py"), "--port", str(port),
     "--host", "127.0.0.1"], cwd=BASE,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/options",
                                   timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    buf = io.BytesIO(); img.save(buf, "JPEG")
    payload = {"image": "data:image/jpeg;base64,"
               + base64.b64encode(buf.getvalue()).decode(),
               "preset": "passport_shop", "background": "original",
               "count": 4, "zoom": 1.5, "offset_y": 30}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/preview",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
    assert resp["zoom"] == 1.5 and resp["offset_y"] == 30, resp
    meta = json.loads((BASE / "data" / "previews" / resp["preview_id"]
                       / "meta.json").read_text())
    assert meta["zoom"] == 1.5 and meta["offset_y"] == 30, meta
    print("server: preview records zoom/offset OK", resp["preview_id"])

    payload["zoom"] = 9
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/preview",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("invalid zoom accepted")
    except urllib.error.HTTPError as e:
        assert e.code == 400
    print("server: invalid zoom rejected OK")

    html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
    for needle in ('id="zoom"', 'id="offsetY"', "ছবি ছোট বড় করুন",
                   "মুখ ওপর নিচে সরান", "applyCropPreview",
                   "offset_y:"):
        assert needle in html, needle
    print("page: sliders + live preview wiring present OK")
finally:
    proc.terminate()

print("ALL ZOOM/OFFSET TESTS PASS")

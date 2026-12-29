#!/usr/bin/env python3
"""Owner 2026-12-30: background change must NOT zoom/crop the
photo. At zoom=100% the finished photo keeps the ORIGINAL
framing (cover-fit, centred); only the slider zooms."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw  # noqa: E402
import numpy as np  # noqa: E402
import sheet_engine as se  # noqa: E402

TMP = Path(__file__).parent / "_framing_tmp"
TMP.mkdir(exist_ok=True)

# Portrait on blue background, like the owner's passport photo:
# head + shoulders block at a known position.
img = Image.new("RGB", (600, 760), (40, 110, 190))
d = ImageDraw.Draw(img)
d.ellipse([210, 90, 390, 300], fill=(240, 200, 170))      # head
d.rectangle([120, 300, 480, 760], fill=(30, 50, 130))     # body
src = TMP / "src.jpg"
img.save(src, quality=95)


def person_bbox(cell, bg):
    a = np.asarray(cell.convert("RGB")).astype(int)
    mask = np.abs(a - np.array(bg)).sum(axis=2) > 60
    ys, xs = np.where(mask)
    return xs.min(), ys.min(), xs.max(), ys.max()


# Isolate framing from segmentation quality: exact blue chroma
# cutout, so any bbox difference is framing, not the segmenter.
def _chroma(im):
    a = np.asarray(im.convert("RGB")).astype(int)
    alpha = np.where(np.abs(a - [40, 110, 190]).sum(axis=2) > 60,
                     255, 0).astype("uint8")
    out = im.convert("RGBA")
    out.putalpha(Image.fromarray(alpha))
    return out


se.remove_background = _chroma
se.refine_mask = lambda cut: cut
se._cutout_cache.clear()

orig, _ = se.prepare_single_photo(str(src), "passport_shop",
                                  "original", enhance=False)
white, _ = se.prepare_single_photo(str(src), "passport_shop",
                                   "white", enhance=False)
assert orig.size == white.size, (orig.size, white.size)
bo = person_bbox(orig, (40, 110, 190))
bw = person_bbox(white, (255, 255, 255))
print("original person bbox", bo, "bg-changed bbox", bw,
      "cell", orig.size)
for a, b in zip(bo, bw):
    assert abs(int(a) - int(b)) <= 6, (bo, bw)
print("PASS background change keeps original framing/size")

# Zoom slider is the only thing that changes size.
zoomed, _ = se.prepare_single_photo(str(src), "passport_shop",
                                    "white", enhance=False, zoom=1.5)
bz = person_bbox(zoomed, (255, 255, 255))
assert (bz[2] - bz[0]) > (bw[2] - bw[0]) * 1.3, (bw, bz)
smaller, _ = se.prepare_single_photo(str(src), "passport_shop",
                                     "white", enhance=False, zoom=0.75)
bs = person_bbox(smaller, (255, 255, 255))
assert (bs[2] - bs[0]) < (bw[2] - bw[0]) * 0.85, (bw, bs)
print("PASS slider zoom in/out still works", bz, bs)
print("ALL BG FRAMING TESTS PASS")

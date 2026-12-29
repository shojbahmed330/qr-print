"""Corner/edge leftover fragments must be removed for ANY photo
(owner 2026-12-29 screenshot: small striped remnant patch in the
bottom-right corner beside the coat on light-green background),
without cutting coat/body.

Synthetic cutouts: blue-coat subject reaching the bottom edge,
plus (a) disconnected striped corner patch, (b) corner patches in
other corners, (c) patch joined by a thin bridge, (d) faint
semi-transparent corner patch, (e) a genuine large shoulder/arm
piece at the side edge, which must be KEPT.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image
import sheet_engine as se

H, W = 400, 320


def base():
    arr = np.zeros((H, W, 4), dtype=np.uint8)
    arr[:, :, :3] = (30, 110, 200)                 # old blue bg
    # head
    yy, xx = np.mgrid[0:H, 0:W]
    head = ((xx - 160) / 45.0) ** 2 + ((yy - 110) / 60.0) ** 2 < 1
    arr[head, :3] = (198, 148, 118)
    arr[head, 3] = 255
    # coat: trapezoid widening to the bottom edge, right edge x=285
    for y in range(190, H):
        half = 55 + (y - 190) * 0.30
        x0, x1 = int(160 - half), int(160 + half)
        arr[y, x0:x1, :3] = (30, 60, 160)
        arr[y, x0:x1, 3] = 255
    return arr


def striped_patch(arr, y0, y1, x0, x1, alpha=255):
    for x in range(x0, x1):
        arr[y0:y1, x, :3] = (220, 220, 220) if (x // 3) % 2 else (90, 90, 90)
    arr[y0:y1, x0:x1, 3] = alpha
    return arr


def check_coat_intact(out):
    a = out[:, :, 3]
    assert a[-1, 120:240].min() == 255, "coat bottom cut"
    assert a[300, 160] == 255 and a[110, 160] == 255, "subject cut"


def corner_patch():
    # Like the screenshot: patch below/right of coat, bottom-right.
    arr = striped_patch(base(), 378, 400, 292, 320)
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[378:400, 292:320, 3].max() == 0, "corner patch kept"
    check_coat_intact(out)
    print("bottom-right corner patch removed, coat intact")


def other_corners():
    arr = base()
    arr = striped_patch(arr, 0, 22, 0, 34)          # top-left
    arr = striped_patch(arr, 0, 18, 288, 320)       # top-right
    arr = striped_patch(arr, 382, 400, 0, 30)       # bottom-left
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[0:22, 0:34, 3].max() == 0, "top-left patch kept"
    assert out[0:18, 288:320, 3].max() == 0, "top-right patch kept"
    assert out[382:400, 0:30, 3].max() == 0, "bottom-left patch kept"
    check_coat_intact(out)
    print("all-corner patches removed")


def bridged_patch():
    arr = base()
    arr = striped_patch(arr, 372, 400, 296, 320)
    arr[386:389, 282:296, :3] = (90, 90, 90)        # thin bridge
    arr[386:389, 282:296, 3] = 255
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[372:400, 300:320, 3].max() == 0, "bridged patch kept"
    check_coat_intact(out)
    print("thin-bridge corner patch removed")


def faint_patch():
    arr = striped_patch(base(), 380, 400, 294, 320, alpha=90)
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[380:400, 294:320, 3].max() == 0, "faint patch kept"
    check_coat_intact(out)
    print("faint corner patch removed")


def real_shoulder_kept():
    # A large arm/shoulder piece at the side edge is subject, not
    # a fragment: it must survive.
    arr = base()
    arr[230:400, 288:320, :3] = (30, 60, 160)       # arm to right edge
    arr[230:400, 288:320, 3] = 255
    arr[250:262, 272:288, 3] = 255                  # joins coat
    arr[250:262, 272:288, :3] = (30, 60, 160)
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[320, 310, 3] == 255, "real shoulder/arm removed"
    check_coat_intact(out)
    print("large side shoulder/arm kept")


if __name__ == "__main__":
    corner_patch()
    other_corners()
    bridged_patch()
    faint_patch()
    real_shoulder_kept()
    print("test_bg_corner: PASS")

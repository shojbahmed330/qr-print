"""Background edge: coat/body must not be cut at the bottom/sides,
background must not enter hair/body (owner 2026-12-29)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image
import sheet_engine as se


def synthetic():
    arr = np.zeros((200, 160, 4), dtype=np.uint8)
    arr[:, :, :3] = (0, 0, 255)                    # blue background
    arr[40:180, 2:120, :3] = (200, 30, 30)         # red subject,
    arr[40:180, 2:120, 3] = 255                    # ends 20px up
    arr[80:84, 60:64, 3] = 0                       # small hole
    out = np.array(se.refine_mask(Image.fromarray(arr, "RGBA")))
    assert out[-1, 2:120, 3].mean() == 255, "bottom not anchored"
    assert tuple(out[-1, 0, :3]) == (200, 30, 30), "old bg colour kept"
    assert out[81, 61, 3] == 255, "small hole not filled"
    assert out[5, 80, 3] == 0 and out[100, 150, 3] == 0, "bg leaked"
    # Head-only subject ending mid-frame must NOT be extended.
    arr2 = np.zeros((200, 160, 4), dtype=np.uint8)
    arr2[40:100, 40:120, 3] = 255
    out2 = np.array(se.refine_mask(Image.fromarray(arr2, "RGBA")))
    assert out2[-1, 80, 3] == 0, "head-only wrongly extended"


def portrait():
    im = Image.open("tests/bg-edge-source.jpg")
    for bg in ("white", "light_blue"):
        out, _ = se.apply_background(im, bg)
        a = np.array(out)
        corner = a[5, 5].astype(int)
        expect = np.array(se.BACKGROUNDS[bg])
        assert abs(corner - expect).max() <= 2, (bg, corner)
    print("portrait corners ok")


if __name__ == "__main__":
    synthetic()
    portrait()
    print("test_bg_edge: PASS")

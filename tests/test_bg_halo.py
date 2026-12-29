"""Edge behaviour (owner 2026-12-30): NO decontamination and
no recolouring — it darkened collar/armpit areas and the owner
rejected all extra editing of the person. refine_mask must
return the subject RGB byte-identical; only the alpha ramp is
tightened/eroded ~1px and feathered, so the outermost
old-background rim is dropped instead of tinting the new
background. A faint old-colour fringe in the remaining soft
edge band is accepted by the owner over any person editing.
Synthetic soft-edge cutouts over many colour pairs plus the
real portrait source."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image
import sheet_engine as se

H, W = 240, 200


def make_cut(fg, bg_left, bg_right=None):
    """Ellipse 'head+shoulders' subject, soft alpha edge, RGB mixed
    with the old background exactly like a real matting result."""
    yy, xx = np.mgrid[0:H, 0:W]
    d = ((xx - W / 2) / 62.0) ** 2 + ((yy - H * 0.52) / 88.0) ** 2
    alpha = np.clip((1.06 - np.sqrt(d)) * 14, 0, 1)  # soft ramp
    bg = np.zeros((H, W, 3), float)
    bg[:, :W // 2] = bg_left
    bg[:, W // 2:] = bg_right if bg_right is not None else bg_left
    obs = alpha[..., None] * np.array(fg, float) + (1 - alpha[..., None]) * bg
    arr = np.dstack([obs, alpha * 255]).astype(np.uint8)
    return Image.fromarray(arr, "RGBA"), alpha


CASES = [
    # (subject, old background) — skin/hair/coat/shirt x many bgs
    ((198, 148, 118), (30, 110, 200)),    # skin on studio blue
    ((35, 28, 25), (30, 110, 200)),       # dark hair on blue
    ((30, 60, 160), (25, 100, 190)),      # blue coat on blue bg
    ((245, 245, 245), (40, 160, 70)),     # white shirt on green
    ((198, 148, 118), (40, 160, 70)),     # skin on green screen
    ((60, 55, 60), (200, 40, 40)),        # dark suit on red
    ((198, 148, 118), (120, 120, 125)),   # skin on grey wall
    ((90, 60, 40), (230, 200, 60)),       # brown hair on yellow
    ((170, 60, 90), (20, 180, 180)),      # dress on teal
    ((198, 148, 118), (240, 240, 235)),   # skin on near-white
]


def check_untouched(fg, bg, bg_right=None):
    cut, _true_alpha = make_cut(fg, bg, bg_right)
    refined = np.array(se.refine_mask(cut))
    # RGB byte-identical everywhere: no decontamination, no
    # darkening of collar/armpit, no colour-matched patching.
    assert (refined[:, :, :3] == np.array(cut)[:, :, :3]).all(), \
        (fg, bg, "RGB altered")
    a = refined[:, :, 3].astype(float) / 255.0
    # Interior stays solid, far background stays transparent,
    # and a soft edge band still exists (feather, not hard cut).
    assert a[H // 2, W // 2] > 0.98, "interior not solid"
    assert a[2, 2] == 0 and a[-3, -3] == 0, "background leaked"
    edge = (a > 0.02) & (a < 0.98)
    assert edge.sum() > 50, "edge feather lost"
    # Alpha never grows beyond the segmenter's own mask by more
    # than feathering: no extension of the silhouette.
    orig_a = np.array(cut)[:, :, 3].astype(float) / 255.0
    assert (a > 0.5).sum() <= (orig_a > 0.5).sum() + 0.01 * H * W, \
        "silhouette extended"


def synthetic():
    for fg, bg in CASES:
        check_untouched(fg, bg)
        print(f"fg{fg} bg{bg}: RGB untouched, edge feathered")
    check_untouched((198, 148, 118), (30, 110, 200),
                    bg_right=(50, 170, 80))
    print("scenic two-colour bg: RGB untouched")


def portrait():
    im = Image.open("tests/bg-edge-source.jpg")
    for bg in ("white", "light_pink", "light_green"):
        out, _ = se.apply_background(im, bg)
        a = np.array(out)
        corner = a[5, 5].astype(int)
        expect = np.array(se.BACKGROUNDS[bg])
        assert abs(corner - expect).max() <= 2, (bg, corner)
    print("real portrait corners ok")


if __name__ == "__main__":
    synthetic()
    portrait()
    print("test_bg_halo: PASS")

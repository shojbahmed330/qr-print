"""Old-background halo / colour spill must be removed for ANY photo
(owner 2026-12-29: globally accurate, not tuned to one picture;
old colour was remaining around neck/ears/hair).

Synthetic ground truth: subject colour F on old background B with a
soft alpha ramp exactly as rembg produces (observed = a*F+(1-a)*B).
After refine_mask + composite on a NEW background, edge pixels must
match a*F+(1-a)*new — i.e. no trace of B. Tested over many
subject/background colour pairs (skin, hair, blue coat on blue bg,
white shirt, dark suit x blue/green/red/grey/yellow backgrounds),
plus a scenic two-colour background, plus the real portrait source.
"""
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


def halo_error(fg, bg, new=(248, 214, 222), bg_right=None):
    cut, true_alpha = make_cut(fg, bg, bg_right)
    refined = np.array(se.refine_mask(cut)).astype(float)
    a = refined[:, :, 3:4] / 255.0
    comp = a * refined[:, :, :3] + (1 - a) * np.array(new, float)
    # Ideal composite uses the TRUE subject colour and the refined
    # alpha (alpha itself may legitimately tighten/erode ~1px).
    ideal = a * np.array(fg, float) + (1 - a) * np.array(new, float)
    edge = (a[:, :, 0] > 0.02) & (a[:, :, 0] < 0.98)
    assert edge.sum() > 100, "no edge band left"
    err = np.abs(comp - ideal)[edge]
    return err.mean(), np.percentile(err, 95)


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


def synthetic():
    worst = 0.0
    for fg, bg in CASES:
        mean, p95 = halo_error(fg, bg)
        worst = max(worst, p95)
        print(f"fg{fg} bg{bg}: halo mean {mean:.1f} p95 {p95:.1f}")
        assert mean < 6 and p95 < 18, (fg, bg, mean, p95)
    # Scenic background: different colour each side (local estimate).
    mean, p95 = halo_error((198, 148, 118), (30, 110, 200),
                           bg_right=(50, 170, 80))
    print(f"scenic two-colour bg: halo mean {mean:.1f} p95 {p95:.1f}")
    assert mean < 6 and p95 < 18, (mean, p95)
    print(f"synthetic halo: worst p95 {worst:.1f} (old code: ~40-90)")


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

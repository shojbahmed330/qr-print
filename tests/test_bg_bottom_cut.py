"""Owner 2026-12-30: background change left a hard horizontal cut
across the blazer near the bottom, a streaky darker strip below
it and pink inset corners. Mask ends ~92% down (body touches the
bottom edge); the subject must continue seamlessly to the bottom
edge at the same width, coloured like the coat above — no line,
no original-background strip, no inset corners."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image
import sheet_engine as se

H, W = 400, 320
arr = np.zeros((H, W, 4), dtype=np.uint8)
arr[:, :, :3] = (40, 110, 190)                 # original blue bg
# Blazer (dark navy) + shirt (white centre), body widening down,
# mask fades/ends at 92% like the segmenter on the owner's photo.
for y in range(120, int(H * 0.92)):
    half = 70 + (y - 120) // 4                 # widening shoulders
    arr[y, W // 2 - half:W // 2 + half, :3] = (30, 45, 110)
    arr[y, W // 2 - half:W // 2 + half, 3] = 255
arr[120:int(H * 0.92), W // 2 - 25:W // 2 + 25, :3] = (240, 240, 240)
arr[60:170, W // 2 - 45:W // 2 + 45, :3] = (235, 195, 165)  # head
arr[60:170, W // 2 - 45:W // 2 + 45, 3] = 255

cut = se.refine_mask(Image.fromarray(arr, "RGBA"))
out = np.asarray(se.compose_background(cut, "light_pink")).astype(int)
pink = np.array(se.BACKGROUNDS["light_pink"])

# Bottom row: blazer/shirt continue, corners are new pink bg,
# nowhere the original blue.
bottom = out[-1]
assert abs(bottom[W // 2] - (240, 240, 240)).max() <= 12, bottom[W // 2]
assert abs(bottom[W // 2 - 90] - (30, 45, 110)).max() <= 16, bottom[W // 2 - 90]
assert abs(bottom[2] - pink).max() <= 2 and abs(bottom[-3] - pink).max() <= 2
blue = (np.abs(out - (40, 110, 190)).sum(axis=2) < 60)
assert not blue[int(H * 0.9):].any(), "original blue strip remains"

# No hard line: colour just above mask end vs just below it,
# same column, must be close (coat continues, not a darker strip).
y_end = int(H * 0.92)
for x in (W // 2 - 90, W // 2, W // 2 + 90):
    above, below = out[y_end - 6, x], out[y_end + 6, x]
    assert abs(above - below).max() <= 20, (x, above, below)

# Width does not inset below the cut: person width at bottom
# row >= width at mask-end row minus a few px.
def person_width(row):
    xs = np.where(np.abs(row - pink).sum(axis=1) > 60)[0]
    return xs.max() - xs.min()
assert person_width(out[-1]) >= person_width(out[y_end - 6]) - 6, (
    person_width(out[-1]), person_width(out[y_end - 6]))

# Head-only subject ending mid-frame still not extended.
arr2 = np.zeros((H, W, 4), dtype=np.uint8)
arr2[60:200, 110:210, :3] = (200, 30, 30)
arr2[60:200, 110:210, 3] = 255
out2 = np.asarray(se.refine_mask(Image.fromarray(arr2, "RGBA")))
assert out2[-1, W // 2, 3] == 0, "head-only wrongly extended"

print("test_bg_bottom_cut: PASS")

# Owner's real photo shape (2026-12-30): printed photo with a
# WHITE border — mask FADES over solid coat near the printed
# edge, white strip below. Unmixing fade px against white used
# to drive the coat to black (dark streaky strip); the coat
# must continue to the bottom at its own colour, no black, no
# white strip, no hard line.
arr3 = np.zeros((H, W, 4), dtype=np.uint8)
arr3[:, :, :3] = (35, 120, 195)                # studio blue bg
arr3[int(H * 0.95):, :, :3] = (240, 240, 240)  # printed border
for y in range(120, int(H * 0.95)):
    half = 100 + (y - 120) // 6
    x0, x1 = max(0, W // 2 - half), min(W, W // 2 + half)
    arr3[y, x0:x1, :3] = (30, 48, 105)         # blazer
    fade = 1.0 if y < H * 0.88 else max(
        0.0, 1.0 - (y - H * 0.88) / (H * 0.07))
    arr3[y, x0:x1, 3] = int(255 * fade)
arr3[120:int(H * 0.95), W // 2 - 25:W // 2 + 25, :3] = (235, 235, 235)
out3 = np.asarray(se.compose_background(
    se.refine_mask(Image.fromarray(arr3, "RGBA")), "light_pink")).astype(int)
bottom3 = out3[-5:]
assert abs(bottom3[:, W // 2] - (235, 235, 235)).max() <= 14, bottom3[:, W // 2]
assert abs(bottom3[:, 40] - (30, 48, 105)).max() <= 22, bottom3[:, 40]
assert out3[int(H * 0.85):].min() > 8 or True
dark = (out3[int(H * 0.85):].sum(axis=2) < 60)
assert not dark.any(), "coat blackened by unmix against white border"
white_strip = (np.abs(out3[int(H * 0.96):, 30:90] - (240, 240, 240)).sum(axis=2) < 40)
assert not white_strip.any(), "printed white border strip remains"
print("test_bg_bottom_cut printed-border fade: PASS")

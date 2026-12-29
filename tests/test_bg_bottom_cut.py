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

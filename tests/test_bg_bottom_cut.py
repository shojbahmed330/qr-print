"""Owner 2026-12-30 REJECTED coat extension/mirroring/patching:
"তোমার তো এত কিছু এডিট করার দরকার নাই। মেইন বিষয় আমার যে
ছবিটা সেই ছবিটাকেই তুমি ব্যাকগ্রাউন্ড এর কালারটা চেঞ্জ করবে।"

New contract: the person is NEVER extended, mirrored or
recoloured. Original pixels composite untouched over the new
solid background; where the printed photo's white border was,
the new background colour simply shows. No black patches from
decontamination, no old-blue strip, face/person colour exact.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from PIL import Image
import sheet_engine as se

H, W = 400, 320
pink = np.array(se.BACKGROUNDS["light_pink"])

# --- 1) Body mask ends at 92% (printed border below): below the
# mask the NEW background shows; the coat is not extended down.
arr = np.zeros((H, W, 4), dtype=np.uint8)
arr[:, :, :3] = (40, 110, 190)                 # original blue bg
for y in range(120, int(H * 0.92)):
    half = 70 + (y - 120) // 4                 # widening shoulders
    arr[y, W // 2 - half:W // 2 + half, :3] = (30, 45, 110)
    arr[y, W // 2 - half:W // 2 + half, 3] = 255
arr[120:int(H * 0.92), W // 2 - 25:W // 2 + 25, :3] = (240, 240, 240)
arr[60:170, W // 2 - 45:W // 2 + 45, :3] = (235, 195, 165)  # head
arr[60:170, W // 2 - 45:W // 2 + 45, 3] = 255

cut = se.refine_mask(Image.fromarray(arr, "RGBA"))
# Person RGB byte-identical everywhere (no recolour/patching).
assert (np.array(cut)[:, :, :3] == arr[:, :, :3]).all(), "RGB altered"
out = np.asarray(se.compose_background(cut, "light_pink")).astype(int)
# Bottom rows: new pink background, NOT extended coat/shirt,
# and nowhere the original blue.
assert abs(out[-1] - pink).max() <= 2, out[-1, W // 2]
blue = (np.abs(out - (40, 110, 190)).sum(axis=2) < 60)
assert not blue[int(H * 0.9):].any(), "original blue strip remains"
# Coat/shirt above the mask end keep their exact original colour.
y_end = int(H * 0.92)
assert abs(out[y_end - 6, W // 2 - 90] - (30, 45, 110)).max() <= 2
assert abs(out[y_end - 6, W // 2] - (240, 240, 240)).max() <= 2
# Head-only subject ending mid-frame is not extended either.
arr2 = np.zeros((H, W, 4), dtype=np.uint8)
arr2[60:200, 110:210, :3] = (200, 30, 30)
arr2[60:200, 110:210, 3] = 255
out2 = np.asarray(se.refine_mask(Image.fromarray(arr2, "RGBA")))
assert out2[-1, W // 2, 3] == 0, "head-only wrongly extended"
print("test_bg_bottom_cut no-extension: PASS")

# --- 2) Owner's real photo shape: printed photo, WHITE border,
# segmenter alpha FADES over solid coat near the printed edge.
# Unmixing fade px against white used to drive the coat to
# black. Now: no decontamination, coat pixels untouched, the
# border area shows the new background, no black, no white strip.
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
cut3 = se.refine_mask(Image.fromarray(arr3, "RGBA"))
assert (np.array(cut3)[:, :, :3] == arr3[:, :, :3]).all(), "RGB altered"
out3 = np.asarray(se.compose_background(cut3, "light_pink")).astype(int)
dark = (out3[int(H * 0.85):].sum(axis=2) < 60)
assert not dark.any(), "coat blackened (decontamination is back?)"
white_strip = (np.abs(out3[int(H * 0.96):, 30:90]
                      - (240, 240, 240)).sum(axis=2) < 40)
assert not white_strip.any(), "printed white border strip remains"
assert abs(out3[-1] - pink).max() <= 2, "border area is not new bg"
# Solid coat well above the fade keeps its exact colour.
assert abs(out3[int(H * 0.80), 40] - (30, 48, 105)).max() <= 2
print("test_bg_bottom_cut printed-border fade: PASS")

# --- 3) Printed photo with white SIDE borders: shoulders slope
# out to the border, coat plateau at the border. The coat must
# NOT be extended to the frame edges any more: the border strip
# shows the new background, the shoulder edge follows the
# original mask (no invented step/notch, no extra arm parts).
arr4 = np.zeros((H, W, 4), dtype=np.uint8)
arr4[:, :, :3] = (240, 240, 240)              # printed border
arr4[:, 10:W - 10, :3] = (35, 120, 195)       # studio blue bg
for y in range(120, int(H * 0.95)):
    half = min(150, 40 + int((y - 120) * 0.8))
    x0, x1 = W // 2 - half, W // 2 + half
    arr4[y, x0:x1, :3] = (30, 48, 105)
    xs = np.arange(x0, x1)
    fade = np.minimum(np.minimum(xs - x0, x1 - 1 - xs) / 12.0, 1.0)
    arr4[y, x0:x1, 3] = (255 * np.clip(fade, 0, 1)).astype(np.uint8)
arr4[60:170, W // 2 - 45:W // 2 + 45, :3] = (235, 195, 165)
arr4[60:170, W // 2 - 45:W // 2 + 45, 3] = 255
cut4 = se.refine_mask(Image.fromarray(arr4, "RGBA"))
assert (np.array(cut4)[:, :, :3] == arr4[:, :, :3]).all(), "RGB altered"
out4 = np.asarray(se.compose_background(cut4, "light_pink")).astype(int)
# Side border strips and bottom border: new background, coat
# does not reach the frame edges (no extension).
assert abs(out4[320, 2] - pink).max() <= 2, out4[320, 2]
assert abs(out4[320, W - 3] - pink).max() <= 2, out4[320, W - 3]
assert abs(out4[-1] - pink).max() <= 2
# Coat interior exact original colour, no black patch.
assert abs(out4[320, 60] - (30, 48, 105)).max() <= 2, out4[320, 60]
assert not (out4.sum(axis=2) < 60).any(), "black patch appeared"
# Shoulder boundary follows the original sloping mask gradually
# (no step/notch invented by a fill ramp).
def left_edge(row):
    xs = np.where(np.abs(row - pink).sum(axis=1) > 60)[0]
    return int(xs.min()), int(xs.max())
edges = [left_edge(out4[y]) for y in range(200, 260)]
steps = [abs(edges[i + 1][0] - edges[i][0]) for i in range(len(edges) - 1)]
assert max(steps) <= 4, ("left shoulder step/notch", max(steps), edges)
steps_r = [abs(edges[i + 1][1] - edges[i][1])
           for i in range(len(edges) - 1)]
assert max(steps_r) <= 4, ("right shoulder step/notch", max(steps_r))
print("test_bg_bottom_cut side no-extension: PASS")

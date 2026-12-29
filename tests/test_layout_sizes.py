#!/usr/bin/env python3
"""Layout for every customer size x quantity (owner 2026-12-29:
38x48 arrangement broke in other formats).

Asserts: fits portrait A4 with margins, complete rows of 4 (no
orphan photo), one consistent orientation per preset, exact cell
mm, rendered cells inside page. Run: .venv/bin/python tests/test_layout_sizes.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image  # noqa: E402
import server  # noqa: E402
import sheet_engine as se  # noqa: E402

photo = Image.new("RGB", (380, 480), (180, 200, 230))
for pid in server.PRESET_LABELS:
    w, h = se.PRESETS[pid]
    orientations = set()
    for q in server.allowed_quantities(pid):
        L = se.plan_layout(w, h, q)
        orientations.add(L.rotated_photo)
        assert L.cols == 4, (pid, q, L.cols)
        assert L.cols * L.rows == q, (pid, q, L.cols, L.rows)  # no orphan
        assert {L.photo_w_mm, L.photo_h_mm} == {w, h}, (pid, q)
        assert L.margin_x_mm + L.used_w_mm <= 210 - L.margin_x_mm + 1e-9
        assert L.margin_y_mm + L.used_h_mm <= 297 - L.margin_y_mm + 1e-9
        sheet = se.render_sheet(photo, L, q)
        assert sheet.size == (se.mm_to_px(210), se.mm_to_px(297))
        for x, y, cw, ch in sheet.info["placed_cells_px"]:
            assert 0 <= x and x + cw <= sheet.width, (pid, q, x, cw)
            assert 0 <= y and y + ch <= sheet.height, (pid, q, y, ch)
        print(f"{pid} x{q}: {L.cols}x{L.rows} "
              f"{'rotated' if L.rotated_photo else 'upright'} "
              f"cell {L.photo_w_mm}x{L.photo_h_mm}mm "
              f"used {L.used_w_mm}x{L.used_h_mm}mm")
    assert len(orientations) == 1, (pid, orientations)
    print(f"{pid}: capacity {server.capacity_for(pid)}, "
          f"quantities {server.allowed_quantities(pid)}")
print("ALL PASS")

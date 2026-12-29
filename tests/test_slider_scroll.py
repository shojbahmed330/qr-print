#!/usr/bin/env python3
"""Slider scroll guard (owner 2026-12-29: scrolling the page
accidentally dragged zoom/offset sliders).

Extracts the shipped guard JS from static/index.html and runs it
in Node against a fake slider element: vertical scroll gesture
and pointercancel must restore the value; horizontal drag and
plain tap must set it; mouse is untouched. Also asserts the CSS
touch-action. This is logic-level evidence only — real phone
touch behaviour is NOT verified here.
Run: .venv/bin/python tests/test_slider_scroll.py
"""
import re
import subprocess
import sys
from pathlib import Path

html = (Path(__file__).resolve().parent.parent
        / "static" / "index.html").read_text()
assert "touch-action: pan-y" in html, "range inputs need pan-y"
m = re.search(r"function sliderGesture.*?^}\nfunction guardSlider.*?^}\n",
              html, re.S | re.M)
assert m, "guard functions not found in index.html"

harness = """
let committed = 0, previewed = 0;
function cropChanged() { committed++; }
function applyCropPreview() { previewed++; }
""" + m.group(0) + """
function fakeSlider(value) {
  const handlers = {};
  return { value, handlers,
    addEventListener(t, f) { (handlers[t] ||= []).push(f); },
    fire(t, e = {}) { (handlers[t] || []).forEach(f => f(e)); } };
}
function assertEq(got, want, label) {
  if (got !== want) throw new Error(label + ": got " + got + " want " + want);
}
// 1. Vertical scroll starting on slider: value restored, no commit.
let s = fakeSlider("100"); guardSlider(s); committed = 0;
s.fire("pointerdown", {pointerType:"touch", clientX:100, clientY:200});
s.value = "150"; s.fire("input");                    // native jump
s.fire("pointermove", {clientX:104, clientY:240});   // vertical
s.value = "160"; s.fire("input");
s.fire("pointercancel");
assertEq(s.value, "100", "vertical scroll restores");
assertEq(committed, 0, "vertical scroll does not commit");
// 2. Browser cancels early for scrolling (before move threshold).
s = fakeSlider("0"); guardSlider(s); committed = 0;
s.fire("pointerdown", {pointerType:"touch", clientX:100, clientY:200});
s.value = "-30"; s.fire("input"); s.fire("pointercancel");
assertEq(s.value, "0", "pointercancel restores");
assertEq(committed, 0, "pointercancel does not commit");
// 3. Deliberate horizontal drag: value sticks and commits.
s = fakeSlider("100"); guardSlider(s); committed = 0;
s.fire("pointerdown", {pointerType:"touch", clientX:100, clientY:200});
s.fire("pointermove", {clientX:160, clientY:206});   // horizontal
s.value = "140"; s.fire("input"); s.fire("pointerup");
assertEq(s.value, "140", "horizontal drag sets");
if (!committed) throw new Error("horizontal drag must commit");
// 4. Plain tap: value sticks and commits on release.
s = fakeSlider("100"); guardSlider(s); committed = 0;
s.fire("pointerdown", {pointerType:"touch", clientX:100, clientY:200});
s.value = "130"; s.fire("input"); s.fire("pointerup");
assertEq(s.value, "130", "tap sets");
assertEq(committed, 1, "tap commits once");
// 5. Mouse: guard does not interfere.
s = fakeSlider("100"); guardSlider(s); committed = 0;
s.fire("pointerdown", {pointerType:"mouse", clientX:100, clientY:200});
s.value = "120"; s.fire("input");
assertEq(s.value, "120", "mouse sets");
assertEq(committed, 1, "mouse commits");
console.log("slider guard: all gesture cases PASS");
"""
r = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
print(r.stdout, r.stderr, sep="")
sys.exit(r.returncode)

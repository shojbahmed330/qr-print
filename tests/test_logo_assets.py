#!/usr/bin/env python3
"""Form Pilot Ai logo (owner kit 2027-01-01) wiring, headless:
- assets/static logo.png transparent corners, same file both places
- assets/logo.ico multi-size for the EXE / installer / shortcut
- spec, installer and build script all point at that icon
- logo sits on a soft plate (#eef4ff), never pure white, in the
  desktop windows, operator panel, customer page and poster
Run: .venv/bin/python tests/test_logo_assets.py
"""
import hashlib
from pathlib import Path

from PIL import Image

BASE = Path(__file__).resolve().parent.parent
failures = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" {extra}" if extra else ""))
    if not cond:
        failures.append(name)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


for rel in ("assets/logo.png", "static/logo.png"):
    im = Image.open(BASE / rel).convert("RGBA")
    corners = [im.getpixel(x)[3] for x in
               ((0, 0), (im.width - 1, 0), (0, im.height - 1),
                (im.width - 1, im.height - 1))]
    check(f"{rel} transparent corners", corners == [0, 0, 0, 0],
          str(corners))
check("assets and static logo identical",
      digest(BASE / "assets/logo.png")
      == digest(BASE / "static/logo.png"))
check("old logo options removed",
      not list((BASE / "assets").glob("logo-option-*.png")))

ico = Image.open(BASE / "assets/logo.ico")
sizes = sorted(ico.ico.sizes())
check("ico multi-size incl 256",
      (256, 256) in sizes and (16, 16) in sizes, str(sizes))

spec = (BASE / "PhotoPrintQR.spec").read_text(encoding="utf-8")
check("spec exe icon is assets/logo.ico",
      'icon=os.path.join(base, "assets", "logo.ico")' in spec)
iss = (BASE / "installer.iss").read_text(encoding="utf-8")
check("installer setup icon is assets/logo.ico",
      "SetupIconFile=assets\\logo.ico" in iss)
check("installer shortcuts use exe icon",
      iss.count('IconFilename: "{app}\\PhotoPrintQR.exe"') == 2)
bat = (BASE / "build_windows.bat").read_text(encoding="utf-8")
check("build asserts bundled logo.ico",
      "_internal\\assets\\logo.ico" in bat)
check("build shortcut icon is exe icon", "IconLocation=" in bat
      and "PhotoPrintQR.exe,0" in bat)

for rel in ("desktop_app.py", "static/queue.html",
            "static/index.html"):
    text = (BASE / rel).read_text(encoding="utf-8")
    check(f"{rel} logo on soft plate, not pure white",
          "#eef4ff" in text)
poster = (BASE / "qr_poster.py").read_text(encoding="utf-8")
check("poster soft plate behind logo",
      "rounded_rectangle" in poster and "(238, 244, 255)" in poster)

print("FAILURES:", failures if failures else "none")
raise SystemExit(1 if failures else 0)

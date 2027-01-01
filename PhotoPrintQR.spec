# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: one double-click PhotoPrintQR.exe (Windows).

Build on the Windows PC:  build_windows.bat
(onedir, not onefile: faster start, rembg/onnxruntime DLLs behave;
the shop copies the whole dist\\PhotoPrintQR folder, shortcut to
the .exe on Desktop. Data lives in %APPDATA%\\PhotoPrintQR.)

Pkg3: this spec FAILS LOUDLY if the rembg model / static / assets
are missing — a silently model-less exe must never be built.
Version single source: VERSION in desktop_app.py.
"""
import os
import re
import sys

block_cipher = None
base = os.path.abspath(".")

with open(os.path.join(base, "desktop_app.py"), encoding="utf-8") as fh:
    _match = re.search(r'^VERSION = "([^"]+)"', fh.read(), re.M)
VERSION = _match.group(1) if _match else "0.0.0"
print(f"PhotoPrintQR spec: version {VERSION}")

for required in ("static", "assets",
                 os.path.join("assets", "logo.ico"),
                 os.path.join("assets", "logo.png"),
                 os.path.join("static", "index.html")):
    if not os.path.exists(os.path.join(base, required)):
        raise SystemExit(
            f"BUILD বন্ধ: দরকারি ফাইল নেই: {required} — "
            "package অসম্পূর্ণ, এই exe দোকানে দেওয়া যাবে না।")

datas = [(os.path.join(base, "static"), "static"),
         (os.path.join(base, "assets"), "assets")]
model = os.path.join(os.path.expanduser("~"), ".rembg", "models",
                     "u2net_human_seg", "u2net_human_seg.onnx")
if not os.path.isfile(model) or os.path.getsize(model) < 50_000_000:
    raise SystemExit(
        "BUILD বন্ধ: rembg model (u2net_human_seg.onnx, ~168MB) "
        "পাওয়া যায়নি বা অসম্পূর্ণ। build_windows.bat দিয়ে "
        "build করুন (ওটা model download করে), তারপর আবার চেষ্টা "
        "করুন। Model ছাড়া exe বানালে দোকানের PC-তে প্রথমবার "
        "internet লাগত।")
# rembg layout: <REMBG_HOME>/models/<name>/<name>.onnx
datas.append((model, os.path.join("rembg", "models",
                                  "u2net_human_seg")))

# Windows version resource from the single VERSION source.
version_file = None
if sys.platform.startswith("win"):
    parts = [int(x) for x in re.findall(r"\d+", VERSION)][:3]
    while len(parts) < 3:
        parts.append(0)
    version_file = os.path.join(base, "build", "version_info.txt")
    os.makedirs(os.path.dirname(version_file), exist_ok=True)
    with open(version_file, "w", encoding="utf-8") as fh:
        fh.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={tuple(parts + [0])},
                    prodvers={tuple(parts + [0])}),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'FormPilot AI'),
      StringStruct('FileDescription', 'FormPilot AI - QR Print'),
      StringStruct('FileVersion', '{VERSION}'),
      StringStruct('ProductName', 'FormPilot AI'),
      StringStruct('ProductVersion', '{VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""")

a = Analysis(
    ["desktop_app.py"],
    pathex=[base],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "server", "sheet_engine", "shop_config", "print_agent",
        "doc_print", "qr_poster", "ai_security", "openrouter_edit",
        "cloud_sync", "api_v1",
        # Operator-only handwriting/voice tools (Sprint 5 UI)
        "operator_tools", "docx_engine",
        "rembg", "onnxruntime", "cv2", "qrcode", "pypdf",
        "webview", "pystray",
        # Word COM worker + printer DEVMODE/status (pywin32)
        "win32print", "win32api", "win32com", "win32com.client",
        "win32timezone", "pythoncom", "pywintypes",
        # B/W grayscale rasterise (doc_print.force_grayscale_pdf)
        "fitz", "pymupdf",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="PhotoPrintQR",
    debug=False,
    strip=False,
    upx=False,          # UPX breaks some onnxruntime DLLs
    console=False,      # no black console window for the operator
    icon=os.path.join(base, "assets", "logo.ico"),  # Form Pilot Ai logo (owner kit 2027-01-01)
    version=version_file,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe, a.binaries, a.zipfiles, a.datas,
    strip=False, upx=False, name="PhotoPrintQR",
)

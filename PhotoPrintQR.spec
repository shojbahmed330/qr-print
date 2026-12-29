# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: one double-click PhotoPrintQR.exe (Windows).

Build on the Windows PC:  build_windows.bat
(onedir, not onefile: faster start, rembg/onnxruntime DLLs behave;
the shop copies the whole dist\\PhotoPrintQR folder, shortcut to
the .exe on Desktop. Data lives in %APPDATA%\\PhotoPrintQR.)
"""
import os

block_cipher = None
base = os.path.abspath(".")

# rembg human-seg model (~168MB): bundle it if present so the shop
# PC needs no first-run download. desktop_app/rembg look in
# ~/.rembg/models; build_windows.bat copies it next to the exe and
# sets U2NET_HOME via a sitecustomize-free env in the .bat is NOT
# possible for a double-clicked exe, so bundle under models/ and
# point U2NET_HOME there from desktop_app if present (see README).
datas = [(os.path.join(base, "static"), "static"),
         (os.path.join(base, "assets"), "assets")]
model = os.path.join(os.path.expanduser("~"), ".rembg", "models",
                     "u2net_human_seg", "u2net_human_seg.onnx")
if os.path.isfile(model):
    # rembg layout: <REMBG_HOME>/models/<name>/<name>.onnx
    datas.append((model, os.path.join("rembg", "models",
                                      "u2net_human_seg")))

a = Analysis(
    ["desktop_app.py"],
    pathex=[base],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "server", "sheet_engine", "shop_config", "print_agent",
        "qr_poster", "ai_security", "openrouter_edit", "cloud_sync",
        "rembg", "onnxruntime", "cv2", "qrcode",
        "webview", "pystray", "win32print", "win32api",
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
    icon=os.path.join(base, "assets", "logo.ico"),  # FormPilot AI logo
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe, a.binaries, a.zipfiles, a.datas,
    strip=False, upx=False, name="PhotoPrintQR",
)

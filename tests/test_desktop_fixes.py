#!/usr/bin/env python3
"""2026-12-30 owner Windows-test fixes, headless:
- wizard save -> settings load round-trip (name/cloud/prices persist)
- saved secrets shown as stars; saving with stars keeps the real
  secret; explicit clear_secrets deletes; new value replaces
- poster preview uses cloud URL when configured, else local
- pages wait for pywebviewready, centred layout, FormPilot AI brand
Run: .venv/bin/python tests/test_desktop_fixes.py
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
failures = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" {extra}" if extra else ""))
    if not cond:
        failures.append(name)


with tempfile.TemporaryDirectory() as tmp:
    env = dict(os.environ, PHOTO_PRINT_HOME=tmp, PPQ_BASE=str(BASE),
               HOME=tmp)
    for k in ("PHOTO_PRINT_SHOP_PIN", "OPENAI_API_KEY",
              "OPENROUTER_API_KEY", "PHOTO_PRINT_CLOUD_TOKEN",
              "AI_PROVIDER"):
        env.pop(k, None)
    code = r"""
import json, os, sys
sys.path.insert(0, os.environ["PPQ_BASE"])
import desktop_app as d

cfg = d.load_desktop_config(); cfg["mock_print"] = True
eng = d.Engine(cfg); eng.port = 18768
api = d.Api(eng)
MASK = d.SECRET_MASK
assert d._is_mask(MASK) and d._is_mask("********")
assert not d._is_mask("2468") and not d._is_mask("")

# wizard save with cloud + secrets
api._wizard_save({
    "shop_name": "Cosmid Mart", "shop_pin": "2468",
    "ai_provider": "openai", "api_key": "sk-real-key",
    "printer": "", "cloud_url": "https://qr-print-cloud.onrender.com",
    "cloud_shop_id": "shop-abc123", "cloud_token": "tok-real"})
s = api.get_settings()
assert s["shop_name"] == "Cosmid Mart", s
assert s["cloud_url"] == "https://qr-print-cloud.onrender.com"
assert s["cloud_shop_id"] == "shop-abc123"
assert s["pin_set"] and s["openai_key_set"] and s["cloud_token_set"]
assert "sk-real-key" not in json.dumps(s) and "tok-real" not in json.dumps(s)
assert "printers" in s and "printer_error" in s

# poster preview: cloud URL in QR target
prev = api.poster_preview()
assert prev["url"] == "https://qr-print-cloud.onrender.com/s/shop-abc123/", prev["url"]
assert prev["img"].startswith("data:image/jpeg;base64,")
assert prev["logo"].startswith("data:image/png;base64,")

# settings save with stars untouched + new prices: secrets kept
api.save_settings({
    "shop_name": "Cosmid Mart", "shop_pin": MASK,
    "openai_key": MASK, "openrouter_key": "", "cloud_token": MASK,
    "ai_provider": "openai", "openai_model": "", "openrouter_model": "",
    "cloud_url": "https://qr-print-cloud.onrender.com",
    "cloud_shop_id": "shop-abc123",
    "prices_taka": {"4": 25, "8": 45, "12": 60, "16": 75, "20": 90, "24": 110},
    "ai_edit_price_taka": 2, "doc_bw_price_taka": 5,
    "doc_colour_price_taka": 20, "printer": "", "port": 18768,
    "autostart": False, "minimize_to_tray": True})
sec = d.load_secrets()
assert sec["shop_pin"] == "2468" and sec["openai_key"] == "sk-real-key", sec
assert sec["cloud_token"] == "tok-real"
s = api.get_settings()
assert s["prices_taka"]["4"] == 25 and s["prices_taka"]["24"] == 110, s["prices_taka"]

# wizard re-save with masked api_key keeps key
api._wizard_save({"shop_name": "Cosmid Mart", "shop_pin": MASK,
                  "ai_provider": "openai", "api_key": MASK,
                  "cloud_url": "https://qr-print-cloud.onrender.com",
                  "cloud_shop_id": "shop-abc123", "cloud_token": MASK})
assert d.load_secrets()["openai_key"] == "sk-real-key"

# new typed value replaces; explicit clear deletes
api.save_settings({"shop_pin": "9999", "clear_secrets": ["cloud_token"],
                   "port": 18768})
sec = d.load_secrets()
assert sec["shop_pin"] == "9999" and "cloud_token" not in sec, sec
assert not api.get_settings()["cloud_token_set"]

# pages: bridge-ready wait, centred column, branding, stars, errors
for name, html in (("shell", d.SHELL_HTML), ("settings", d.SETTINGS_HTML),
                   ("wizard", d.WIZARD_HTML), ("qr", d.QR_HTML)):
    assert "pywebviewready" in html, name
    assert "FormPilot AI" in html, name
    assert "pywebview.api." not in html.replace(
        "pywebview.api[name]", ""), name  # no direct load-time calls
assert "max-width:640px;margin:0 auto" in d.WIZARD_HTML
assert "max-width:720px;margin:0 auto" in d.SETTINGS_HTML
assert "••••••••" in d.SETTINGS_HTML and "মুছে ফেলুন" in d.SETTINGS_HTML
assert "এই computer-এ printer বসানো নেই" in d.SETTINGS_HTML
assert "এই computer-এ printer বসানো নেই" in d.WIZARD_HTML
assert "poster_msg" in d.WIZARD_HTML and "poster_preview" in d.WIZARD_HTML
assert "আবার চেষ্টা" in d.SHELL_HTML
print("FIXES-OK")
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, env=env, timeout=180)
    print(r.stdout[-1500:])
    if r.returncode != 0:
        print(r.stderr[-3000:])
    check("desktop fixes round-trip/mask/poster/pages",
          r.returncode == 0 and "FIXES-OK" in r.stdout)

print("FAILURES:", failures if failures else "none")
sys.exit(1 if failures else 0)

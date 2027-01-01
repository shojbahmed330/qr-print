#!/usr/bin/env python3
"""2026-12-31 desktop/print update-plan fixes, headless:
MUST1 Sumatra in exe folder, MUST2 wizard without printer,
MUST3 cloud sync restart on save, MUST4 stale/partial queue +
log + agent status, MUST6 no plaintext PIN + Settings PIN gate,
MUST7 Word timeout/kill + B/W grayscale force, MUST8 preflight +
second-click show, MUST11 settings validation + saved printer,
MUST12 poster preview saves nothing, SHOULD printer virtual/
default, AI cap fields, config backup, downloads cleanup,
cloud settings_version backwards stopgap, OpenAI cost estimate.
No GUI, no printer, no AI call, no Word.
Run: .venv/bin/python tests/test_desktop_update.py
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
failures = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" {extra}" if extra else ""))
    if not cond:
        failures.append(name)


with tempfile.TemporaryDirectory() as tmp:
    env = dict(os.environ, PHOTO_PRINT_HOME=tmp, PPQ_BASE=str(BASE),
               HOME=tmp)
    for k in ("PHOTO_PRINT_SHOP_PIN", "OPENAI_API_KEY",
              "OPENROUTER_API_KEY", "PHOTO_PRINT_CLOUD_TOKEN",
              "AI_PROVIDER", "AI_ESTIMATED_COST_USD"):
        env.pop(k, None)
    code = r"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["PPQ_BASE"])
HOME = Path(os.environ["PHOTO_PRINT_HOME"])
import desktop_app as d
import print_agent as pa
import doc_print
import shop_config
import cloud_sync
import openrouter_edit as ore
import ai_security

# ---------- MUST1: SumatraPDF in the exe folder is found first
fake_exe_dir = HOME / "exe-folder"; fake_exe_dir.mkdir()
(fake_exe_dir / "SumatraPDF.exe").write_bytes(b"MZ fake")
orig_exe_dir = pa.exe_dir
pa.exe_dir = lambda: fake_exe_dir
found = pa.find_tool({}, "sumatra_path", ["SumatraPDF.exe"])
assert found == str(fake_exe_dir / "SumatraPDF.exe"), found
pa.exe_dir = orig_exe_dir

# ---------- SHOULD: virtual printers hidden, default marked
assert pa.is_virtual_printer("Microsoft Print to PDF")
assert pa.is_virtual_printer("Microsoft XPS Document Writer")
assert not pa.is_virtual_printer("Epson L3250 Series")
pa._all_printer_names = lambda: ["Microsoft Print to PDF",
                                 "Epson L3250", "HP LaserJet"]
pa.default_printer = lambda: "Epson L3250"
detailed = pa.list_printers_detailed()
assert pa.list_printers() == ["Epson L3250", "HP LaserJet"]
assert [p for p in detailed if p["default"]][0]["name"] == "Epson L3250"

# ---------- MUST2: wizard finishes without a printer
cfg = d.load_desktop_config(); cfg["mock_print"] = True
eng = d.Engine(cfg); eng.port = 18771
api = d.Api(eng)
assert d.wizard_needed() is True
msg = api._wizard_save({"shop_name": "Test", "shop_pin": "2468",
                        "ai_provider": "", "api_key": "",
                        "printer": "", "cloud_url": "",
                        "cloud_shop_id": "", "cloud_token": "",
                        "autostart": False})
assert not msg.startswith("ভুল"), msg
cfg = d.load_desktop_config(); cfg["setup_done"] = True
cfg["printer"] = ""
d.save_desktop_config(cfg)
assert d.wizard_needed() is False   # no printer, still done

# ---------- MUST12: poster preview saves NOTHING
before_cfg = (HOME / "desktop_config.json").read_text()
before_secrets = d.load_secrets()
prev = api.poster_preview({
    "shop_name": "Preview Shop", "shop_pin": "9999",
    "ai_provider": "openai", "api_key": "sk-half-typed",
    "printer": "Epson L3250",
    "cloud_url": "https://example.onrender.com",
    "cloud_shop_id": "shop-preview", "cloud_token": "tok-half",
    "autostart": True})
assert prev["url"] == "https://example.onrender.com/s/shop-preview/"
assert (HOME / "desktop_config.json").read_text() == before_cfg
assert d.load_secrets() == before_secrets
assert d.load_desktop_config()["cloud_url"] == ""
assert d.load_desktop_config()["autostart"] is False

# ---------- MUST11: validation rejects, nothing saved
base = {"shop_name": "Test", "port": 18771, "printer": "",
        "printer_list_ok": True, "autostart": False,
        "minimize_to_tray": True}
for bad, why in [
        ({**base, "port": 99999}, "port range"),
        ({**base, "port": 80}, "port low"),
        ({**base, "prices_taka": {"4": -5}}, "negative price"),
        ({**base, "doc_bw_price_taka": -1}, "negative doc price"),
        ({**base, "cloud_url": "http://example.com",
          "cloud_shop_id": "s1"}, "http cloud"),
        ({**base, "cloud_url": "https://example.com",
          "cloud_shop_id": ""}, "url without shop id"),
        ({**base, "ai_provider": "openai"}, "provider without key"),
        ({**base, "ai_daily_cap": -1}, "negative cap"),
        ({**base, "shop_pin": "12"}, "short pin")]:
    result = api.save_settings(bad)
    assert result.startswith("ভুল"), (why, result)
assert d.load_desktop_config()["port"] != 99999

# price 0 hides the quantity; blank keeps it
msg = api.save_settings({**base, "prices_taka": {"4": 0, "8": 45}})
assert not msg.startswith("ভুল"), msg
assert "4" not in api.get_settings()["prices_taka"]
assert api.get_settings()["prices_taka"]["8"] == 45
msg = api.save_settings({**base, "prices_taka": {"4": 20}})
assert api.get_settings()["prices_taka"]["4"] == 20

# AI cap/budget fields round-trip (guide promise)
msg = api.save_settings({**base, "ai_daily_cap": 7,
                         "ai_daily_budget_usd": 0.35})
assert not msg.startswith("ভুল"), msg
s = api.get_settings()
assert s["ai_daily_cap"] == 7 and s["ai_daily_budget_usd"] == 0.35
assert s["ai_today"]["cap"] == 7

# saved printer preserved when printer list unreadable
cfg = d.load_desktop_config(); cfg["printer"] = "Epson L3250"
d.save_desktop_config(cfg); eng.cfg = cfg
msg = api.save_settings({**base, "printer": "",
                         "printer_list_ok": False})
assert d.load_desktop_config()["printer"] == "Epson L3250", msg
assert "আগেরটাই রাখা" in msg
# explicit clear from a working list works
msg = api.save_settings({**base, "printer": "",
                         "printer_list_ok": True})
assert d.load_desktop_config()["printer"] == ""
# saved-but-missing printer stays selectable in settings
cfg = d.load_desktop_config(); cfg["printer"] = "Old Printer XYZ"
d.save_desktop_config(cfg)
s = api.get_settings()
assert "Old Printer XYZ" in s["printers"]
assert any(p.get("saved_missing") for p in s["printer_details"])

# ---------- MUST6: no plaintext PIN copies anywhere
shop = shop_config.load(); shop["shop_name"] = "Test"
shop_config.save(shop)
assert json.loads((HOME / "shop_config.json").read_text())["shop_pin"] == ""
pa.save_config({"printer": "Epson L3250", "shop_pin": "2468"})
assert "2468" not in (HOME / "print_agent.json").read_text()
# legacy plaintext PIN is migrated + scrubbed
raw = json.loads((HOME / "shop_config.json").read_text())
raw["shop_pin"] = "1357"
(HOME / "shop_config.json").write_text(json.dumps(raw))
d.save_secrets({"shop_pin": ""})
os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
d.migrate_plaintext_pins()
assert d.load_secrets()["shop_pin"] == "1357"
assert "1357" not in (HOME / "shop_config.json").read_text()
d.save_secrets({"shop_pin": "2468"})
os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"

# Settings PIN gate
api2 = d.Api(eng)
assert api2._settings_unlocked() is False
assert "ঠিক নয়" in api2.verify_settings_pin("0000")
# (correct PIN would open a window; test the unlock logic only)
api2._settings_unlocked_until = time.time() + 60
assert api2._settings_unlocked() is True
for _ in range(5):
    api2.verify_settings_pin("0000")
assert "একটু পরে" in api2.verify_settings_pin("2468") or \
       "এক মিনিট" in api2.verify_settings_pin("2468")

# ---------- MUST3: cloud sync restarts on settings save
restarts = []
orig_restart = eng.restart_cloud
eng.restart_cloud = lambda: restarts.append(1) or "cloud যুক্ত (test)"
msg = api.save_settings({
    **base, "cloud_url": "https://example.onrender.com",
    "cloud_shop_id": "shop-1", "cloud_token": "tok-1"})
assert not msg.startswith("ভুল") and restarts == [1], msg
assert "cloud" in msg
msg = api.save_settings({
    **base, "cloud_url": "https://example.onrender.com",
    "cloud_shop_id": "shop-1", "cloud_token": d.SECRET_MASK})
assert restarts == [1], msg   # unchanged cloud: no restart
eng.restart_cloud = orig_restart
# real restart object swap
class FakeSync:
    def __init__(self): self.stopped = False; self.status = "fake"
    def stop(self): self.stopped = True
fake = FakeSync(); eng.cloud_sync = fake
note = eng.restart_cloud()
assert fake.stopped and eng.cloud_sync is not fake, note
if eng.cloud_sync: eng.cloud_sync.stop()

# ---------- MUST8: preflight + second click show
checks = d.preflight_checks(18771)
names = {c["name"] for c in checks}
assert {"webview2", "vcpp", "word", "sumatra", "printer",
        "port", "secrets"} <= names, names
assert all(c["bn"] for c in checks)
import random
d.LOCK_PORT = random.randint(49000, 49999)
lock = d.acquire_single_instance(); assert lock is not None
shown = []
d.serve_show_requests(lock, lambda: shown.append(1))
assert d.ask_existing_instance_to_show() is True
time.sleep(0.3)
assert shown == [1]
lock.close()

# ---------- config backup + broken-config warning
(HOME / "desktop_config.json").write_text("{broken json")
cfg = d.load_desktop_config()
assert d.CONFIG_WARNING_BN and "নষ্ট" in d.CONFIG_WARNING_BN
assert list(HOME.glob("desktop_config.json.broken-*"))
d.save_desktop_config(cfg)
assert (HOME / "desktop_config.json.bak").is_file()

# ---------- MUST4: stale printing + partial copies + log/status
orders = {}
reports = []
def fake_http(url, payload=None, cfg=None):
    if url.endswith("/api/queue"):
        return {"orders": list(orders.values())}
    oid = url.split("/")[-2]
    reports.append((oid, payload["status"]))
    orders[oid]["status"] = payload["status"]
    return {}
pa.http_json = fake_http
pa.download = lambda url, dest, cfg=None: dest.write_bytes(
    b"%PDF-1.4 fake sheet" + b" " * 300)
printed = []
def flaky_print(cfg, pdf, mock=False, monochrome=False):
    printed.append(monochrome)
    if len(printed) == 2:
        raise RuntimeError("কাগজ আটকে গেছে")
    return "mock"
pa.print_pdf = flaky_print
old = time.strftime("%Y-%m-%d %H:%M:%S",
                    time.localtime(time.time() - 3600))
orders["ord-stale"] = {
    "order_id": "ord-stale", "status": "printing", "count": 8,
    "preset_label": "test", "copies": 3, "colour": True,
    "created_at": old, "updated_at": old}
pcfg = {"server_url": "http://127.0.0.1:9", "printer": "Epson",
        "paper": "A4"}
handled = pa.process_once(pcfg, mock=False)
assert handled == 1
# copy1 ok, copy2 failed -> NOT done, partial in ledger
assert orders["ord-stale"]["status"] == "failed", reports
ledger = json.loads((HOME / "agent_ledger.json").read_text())
assert ledger["ord-stale"]["copies_done"] == 1, ledger
assert (HOME / "print_agent.log").is_file()
assert pa.agent_status()["last_error_bn"]
# retry after backoff: only remaining 2 copies, then done
ledger["ord-stale"]["next_retry_epoch"] = 0
(HOME / "agent_ledger.json").write_text(json.dumps(ledger))
printed.clear()
pa.print_pdf = lambda cfg, pdf, mock=False, monochrome=False: \
    printed.append(monochrome) or "mock"
handled = pa.process_once(pcfg, mock=False)
assert handled == 1 and len(printed) == 2, printed
assert orders["ord-stale"]["status"] == "done"
# fresh printing order (another agent) is NOT stolen
orders["ord-fresh"] = {
    "order_id": "ord-fresh", "status": "printing", "count": 4,
    "preset_label": "t", "copies": 1,
    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
assert pa.process_once(pcfg, mock=False) == 0

# B/W order: grayscale forced / monochrome route flag
orders.clear(); printed.clear()
orders["ord-bw"] = {
    "order_id": "ord-bw", "status": "queued", "count": 1,
    "preset_label": "doc", "copies": 1, "colour": False,
    "grayscale_done": False}
orig_force_gray = doc_print.force_grayscale_pdf
doc_print.force_grayscale_pdf = lambda pdf, out: False
assert pa.process_once(pcfg, mock=False) == 1
assert printed == [True], printed   # monochrome forced on route
assert orders["ord-bw"]["status"] == "done"

# downloads auto-delete old customer files
old_file = pa.DOWNLOADS / "old-customer.pdf"
old_file.write_bytes(b"%PDF old")
os.utime(old_file, (time.time() - 3 * 86400,) * 2)
assert pa.cleanup_downloads() >= 1 and not old_file.exists()

# ---------- MUST7: grayscale really converts; Word timeout kills
doc_print.force_grayscale_pdf = orig_force_gray
from PIL import Image
colour_pdf = HOME / "colour.pdf"
Image.new("RGB", (595, 842), (220, 40, 40)).save(
    colour_pdf, "PDF", resolution=72.0)
gray_pdf = HOME / "gray.pdf"
assert doc_print.force_grayscale_pdf(colour_pdf, gray_pdf) is True
assert gray_pdf.stat().st_size > 500
# Bangla page range
assert doc_print.parse_page_range("১-২,৪", 5) == [0, 1, 3]
# hung child process is killed at timeout
try:
    doc_print._run_with_timeout(
        [sys.executable, "-c", "import time; time.sleep(30)"], 1.0)
    raise AssertionError("timeout did not raise")
except TimeoutError as exc:
    assert "Word" in str(exc)

# ---------- cloud settings_version backwards stopgap
sync = cloud_sync.CloudSync(
    "https://example.onrender.com", "shop-1", "tok",
    "http://127.0.0.1:9", HOME / "cloud_state.json")
sync.state["settings_version"] = 5
shop = shop_config.load(); shop["prices_taka"][4] = 33
shop_config.save(shop)
sync._cloud = lambda method, path, payload=None: {
    "settings_version": 0,
    "settings": {"prices_taka": {"4": 20}}}
sync.pull_settings()
assert shop_config.load()["prices_taka"][4] == 33   # not overwritten
assert sync.settings_warning_bn
sync._cloud = lambda method, path, payload=None: {
    "settings_version": 6,
    "settings": {"prices_taka": {"4": 30, "8": -5}}}
sync.pull_settings()
assert shop_config.load()["prices_taka"][4] == 30
assert shop_config.load()["prices_taka"][8] == 45   # negative ignored
sync.stop()

# ---------- OpenAI cost estimate makes budget cap trigger
os.environ["AI_PROVIDER"] = "openai"
os.environ["OPENAI_API_KEY"] = "sk-test-dummy"
assert ore.estimate_cost_usd() > 0
import io as _io, base64 as _b64
img = _io.BytesIO(); Image.new("RGB", (60, 60), "white").save(img, "JPEG")
payload = {"data": [{"b64_json": _b64.b64encode(img.getvalue()).decode()}]}
class Resp:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return json.dumps(payload).encode()
edited, info = ore.edit_image(b"fake", opener=lambda req, timeout: Resp())
assert info["cost_usd"] > 0 and info["cost_estimated"] is True, info
# cap: budget 0.01 with one estimated call recorded -> reached
audit_path = HOME / "audit.jsonl"
ai_security.audit("ai_call", path=audit_path, cost_usd=info["cost_usd"])
reason = ai_security.cap_reached(
    {"ai_daily_cap": 20, "ai_daily_budget_usd": 0.01}, audit_path)
assert reason and "বাজেট" in reason, reason
summary = ai_security.ai_today_summary(
    {"ai_daily_cap": 20, "ai_daily_budget_usd": 0.5}, audit_path)
assert summary["calls"] == 1 and summary["cost_usd"] > 0

print("UPDATE-OK")
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, env=env, timeout=300)
    print(r.stdout[-3000:])
    if r.returncode != 0:
        print(r.stderr[-4000:])
    check("desktop/print update-plan fixes",
          r.returncode == 0 and "UPDATE-OK" in r.stdout)

print("FAILURES:", failures if failures else "none")
sys.exit(1 if failures else 0)

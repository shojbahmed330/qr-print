#!/usr/bin/env python3
"""DEEP-AUDIT-PLAN desktop items, headless (mock only, no real
printer/cloud/AI): D1 autostart quote, D2 mock never persists,
D3 Api PIN gate + expiry close + dedupe, D4 PIN confirm/clear
warning/AI off env pop, D6 atomic write + corrupt secrets backup,
D7 preflight in info, D8 setup test pings + poster preview=final
args, D9 quit confirm, D10 bridge timeout + printer DOM escape,
D11 settings cache/loading, D12 printer single source, D14
validation, D15 transactional save, S8 .bak scrub/LAN toggle,
Pkg2/3/4 version/AppId/build assertions, Sprint4 desktop UI.
Real Windows/printer/cloud/AI tests remain pending (owner PC).
Run: .venv/bin/python tests/test_deep_desktop.py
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
              "AI_PROVIDER", "OPENAI_IMAGE_MODEL",
              "OPENROUTER_IMAGE_MODEL"):
        env.pop(k, None)
    code = r"""
import io, json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["PPQ_BASE"])
import desktop_app as d
import shop_config
HOME = Path(os.environ["PHOTO_PRINT_HOME"])

# ---- D1 autostart always quoted (Program Files has a space)
cmd = d.autostart_command()
assert cmd.startswith('"') and '" "' in cmd or cmd.endswith('"'), cmd
assert cmd.count('"') >= 2, cmd
old_frozen, old_exe = getattr(sys, "frozen", None), sys.executable
sys.frozen = True
sys.executable = r"C:\Program Files\FormPilotAI\PhotoPrintQR.exe"
assert d.autostart_command() == \
    r'"C:\Program Files\FormPilotAI\PhotoPrintQR.exe"'
sys.executable = old_exe
if old_frozen is None:
    del sys.frozen
else:
    sys.frozen = old_frozen

# ---- D6 atomic write helper
target = HOME / "atomic.json"
d.atomic_write_text(target, '{"a": 1}')
d.atomic_write_text(target, '{"a": 2}')
assert json.loads(target.read_text()) == {"a": 2}
assert not list(HOME.glob(".atomic.json.tmp-*"))

# ---- D2 mock never persists + red warning surface
cfg = d.load_desktop_config(); cfg["mock_print"] = True
d.save_desktop_config(cfg)
assert json.loads((HOME / "desktop_config.json")
                  .read_text())["mock_print"] is False
raw = json.loads((HOME / "desktop_config.json").read_text())
raw["mock_print"] = True
(HOME / "desktop_config.json").write_text(json.dumps(raw))
assert d.load_desktop_config()["mock_print"] is False
assert "mock" in d.MOCK_WARNING_BN
assert "mockbar" in d.SHELL_HTML and "TEST (mock)" in d.SHELL_HTML

# ---- setup: PIN via wizard save grants unlock
cfg = d.load_desktop_config(); cfg["mock_print"] = True
eng = d.Engine(cfg); eng.port = 18772
api = d.Api(eng)
msg = api._wizard_save({"shop_name": "Test", "shop_pin": "2468",
                        "shop_pin_confirm": "2468",
                        "ai_provider": "openai",
                        "api_key": "sk-test",
                        "printer": "Epson L3250",
                        "cloud_url": "", "cloud_shop_id": "",
                        "cloud_token": "", "autostart": False})
assert not msg.startswith("ভুল"), msg
assert api.get_settings()["locked"] is False
# mock survived in memory, not in file
assert eng.cfg["mock_print"] is True
assert json.loads((HOME / "desktop_config.json")
                  .read_text())["mock_print"] is False
info = api.info()
assert info["mock_print"] is True and info["version"] == d.VERSION
assert "preflight" in info and info["preflight"]      # D7
assert any("mock" in w for w in info["warnings"]) or \
    d.MOCK_WARNING_BN in info["warnings"]

# ---- D3 gate: fresh Api (locked) cannot read/save/test/finish
api2 = d.Api(eng)
assert api2.get_settings()["locked"] is True
assert api2.save_settings({"shop_name": "Hack"}).startswith("ভুল")
assert "সমস্যা" in api2.test_cloud({})
assert "সমস্যা" in api2.test_ai_key({})
assert "সমস্যা" in api2.test_print({})
assert "PIN" in api2.finish_wizard({"shop_pin": d.SECRET_MASK})
assert "ভুল" in api2.wizard_poster({"shop_pin": d.SECRET_MASK})
assert shop_config.load()["shop_name"] == "Test"
# correct typed PIN in wizard authenticates (unfinished setup)
assert api2._wizard_gate({"shop_pin": "2468"}) == ""
# expiry closes the settings window (fake window)
class FakeWin:
    destroyed = False
    def destroy(self): self.destroyed = True
fake = FakeWin()
api2._windows["settings"] = fake
api2._settings_unlocked_until = time.time() - 1
api2._expire_unlock()
assert fake.destroyed and "settings" not in api2._windows
# dedupe: existing window is shown, not recreated
shown = []
class FakeWin2:
    def show(self): shown.append("show")
    def restore(self): shown.append("restore")
api2._windows["settings"] = FakeWin2()
api2._grant_unlock()
assert api2._show_window("settings", "x", "<html>") is \
    api2._windows["settings"] and shown == ["show", "restore"]
api2._expiry_timer.cancel()

# ---- D4 PIN confirm mismatch rejected, nothing saved
msg = api.save_settings({"shop_pin": "1357",
                         "shop_pin_confirm": "9999"})
assert msg.startswith("ভুল") and "মিলছে না" in msg, msg
assert d.load_secrets()["shop_pin"] == "2468"
# AI off: provider "" pops AI_PROVIDER from env immediately
assert os.environ.get("AI_PROVIDER") == "openai"
msg = api.save_settings({"ai_provider": ""})
assert not msg.startswith("ভুল"), msg
assert "AI_PROVIDER" not in os.environ
assert 'value="">AI বন্ধ' in d.SETTINGS_HTML
msg = api.save_settings({"ai_provider": "openai"})
assert not msg.startswith("ভুল"), msg
# clear PIN warns loudly
msg = api.save_settings({"clear_secrets": ["shop_pin"]})
assert "PIN মুছে" in msg, msg
assert "shop_pin" not in d.load_secrets()
os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
msg = api.save_settings({"shop_pin": "2468",
                         "shop_pin_confirm": "2468"})
assert not msg.startswith("ভুল"), msg

# ---- D14 validation
for bad, why in [
        ({"cloud_url": "https://x.example.com/path",
          "cloud_shop_id": "s1"}, "cloud path"),
        ({"cloud_url": "https://x.example.com/?q=1",
          "cloud_shop_id": "s1"}, "cloud query"),
        ({"cloud_url": "https://x.example.com",
          "cloud_shop_id": "bad id!"}, "shop id format"),
        ({"prices_taka": {"4": 20.5}}, "fractional taka"),
        ({"doc_bw_price_taka": 2.5}, "fractional doc price"),
        ({"prices_taka": {str(q): 0 for q in (4, 8, 12, 16, 20, 24)}},
         "all-zero prices")]:
    result = api.save_settings(bad)
    assert result.startswith("ভুল"), (why, result)
assert d.validate_shop_id("shop-abc_1") == ""
assert d.validate_cloud_url("https://x.example.com") == ""

# ---- D12 printer single source: clearing stops printing
import print_agent
pa_cfg = print_agent.load_config(); pa_cfg["printer"] = "OldPrinter"
print_agent.save_config(pa_cfg)
eng.cfg["printer"] = ""
assert eng.agent_cfg()["printer"] == ""
msg = api.save_settings({"printer": "", "printer_list_ok": True})
assert not msg.startswith("ভুল"), msg
assert shop_config.load()["printer"] == ""
assert d.load_desktop_config()["printer"] == ""

# ---- D15 transactional: secrets write fails -> all rolled back
before_cfg = (HOME / "desktop_config.json").read_bytes()
before_shop = (HOME / "shop_config.json").read_bytes()
orig_save_secrets = d.save_secrets
d.save_secrets = lambda secrets: (_ for _ in ()).throw(
    RuntimeError("DPAPI fail (test)"))
try:
    msg = api.save_settings({"shop_name": "Changed",
                             "shop_pin": "7777",
                             "shop_pin_confirm": "7777"})
finally:
    d.save_secrets = orig_save_secrets
assert msg.startswith("সমস্যা") and "কিছুই না" in msg, msg
assert (HOME / "desktop_config.json").read_bytes() == before_cfg
assert (HOME / "shop_config.json").read_bytes() == before_shop
assert shop_config.load()["shop_name"] == "Test"

# ---- D6 corrupt secrets: backup + Bengali warning, not silent
(HOME / "secrets.json").write_text("{broken")
assert d.load_secrets() == {}
assert "secrets.json" in d.SECRET_WARNING_BN
assert list(HOME.glob("secrets.json.broken-*"))
# restore PIN for later gate checks
d.save_secrets({"shop_pin": "2468", "openai_key": "sk-test",
                "ai_provider": "openai"})
os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
api._grant_unlock()

# ---- S8 .bak scrub: plaintext PIN never survives in .bak
shop = shop_config.load()
raw = json.loads((HOME / "shop_config.json").read_text())
raw["shop_pin"] = "1357"
(HOME / "shop_config.json").write_text(json.dumps(raw))
shop_config.save(shop)
assert "1357" not in (HOME / "shop_config.json.bak").read_text()
assert "1357" not in (HOME / "shop_config.json").read_text()
(HOME / "print_agent.json.bak").write_text(
    json.dumps({"shop_pin": "1357", "printer": "X"}))
d.migrate_plaintext_pins()
assert "1357" not in (HOME / "print_agent.json.bak").read_text()
# LAN toggle persists + warning text exists
msg = api.save_settings({"lan_enabled": False})
assert not msg.startswith("ভুল") and "LAN" in msg, msg
assert d.load_desktop_config()["lan_enabled"] is False
assert api.get_settings()["lan_enabled"] is False
assert "plain HTTP" in d.SETTINGS_HTML
api.save_settings({"lan_enabled": True})

# ---- D8 pings with mock opener (no real cloud/AI)
class FakeResp:
    status = 200
    def read(self, n=-1):
        return json.dumps({"shop_name": "Cosmid Mart"}).encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False
seen = {}
def fake_open(req, timeout=0):
    seen["url"] = req.full_url
    seen["auth"] = req.headers.get("Authorization")
    seen["shop"] = req.headers.get("X-shop-id")
    return FakeResp()
out = d.cloud_ping("https://cloud.example.com", "shop-1",
                   "tok-1", opener=fake_open)
assert out.startswith("ঠিক") and "Cosmid Mart" in out, out
assert seen["url"].endswith("/api/agent/settings")
assert seen["auth"] == "Bearer tok-1" and seen["shop"] == "shop-1"
assert d.cloud_ping("", "", "").startswith("সমস্যা")
assert d.ai_key_ping("openai", "sk-x",
                     opener=fake_open).startswith("ঠিক")
assert seen["url"] == "https://api.openai.com/v1/models"
assert d.ai_key_ping("openrouter", "sk-x",
                     opener=fake_open).startswith("ঠিক")
assert "openrouter.ai" in seen["url"]
assert d.ai_key_ping("", "sk-x").startswith("সমস্যা")
# test print hook (mock route, ruler PDF generated)
out = api.test_print({"printer": "Epson L3250"})
assert out.startswith("ঠিক") and "mock" in out, out
assert (HOME / "test-print-38x48.pdf").is_file()
# poster preview == final args (doc prices included)
args = d.poster_args(shop_config.load())
assert args["doc_prices"]["bw"] is not None
assert "poster_args(shop)" in Path(
    os.environ["PPQ_BASE"], "desktop_app.py").read_text(
        encoding="utf-8")

# ---- D9 quit confirm
eng.agent_busy = True
assert "print চলছে" in d.quit_needs_confirm(eng)
eng.agent_busy = False
assert "busy" in d.BRIDGE_JS and "disabled" in d.BRIDGE_JS

# ---- D10 bridge timeout + printer DOM escape
assert "apiCallT" in d.BRIDGE_JS and "timeout" in d.BRIDGE_JS
assert "textContent=name" in d.BRIDGE_JS
assert "innerHTML" not in d.SETTINGS_HTML
assert "innerHTML" not in d.WIZARD_HTML

# ---- D11 settings cache + loading state
s1 = api.get_settings()
stamp = api._printer_cache[0]
s2 = api.get_settings()
assert api._printer_cache[0] == stamp and s1["printers"] == \
    s2["printers"]
assert "লোড হচ্ছে" in d.SETTINGS_HTML
assert "setEnabled(false)" in d.SETTINGS_HTML

# ---- Sprint4 UI tokens/sections/wizard steps/sticky bar
for token in ("--green:#166534", "Hind Siliguri",
              "position:sticky", "<legend>দোকান ও PIN</legend>",
              "<legend>দাম (টাকা)</legend>",
              "<legend>প্রিন্টার</legend>",
              "<legend>ক্লাউড", "পরীক্ষা করুন",
              'class="check"'):
    assert token in d.SETTINGS_HTML, token
assert d.WIZARD_HTML.count('class="step"') == 4
assert "ধাপ " in d.WIZARD_HTML and "progress_fill" in d.WIZARD_HTML
assert "প্রিন্ট:" in d.SHELL_HTML and "ডলার" in d.SHELL_HTML
assert "maximized=True" in Path(
    os.environ["PPQ_BASE"], "desktop_app.py").read_text(
        encoding="utf-8")
assert "PIN দেখান" in d.PIN_HTML

# ---- Pkg2/3/4 files
base = Path(os.environ["PPQ_BASE"])
iss = (base / "installer.iss").read_text(encoding="utf-8")
assert "AppId={{" in iss and "WebView2Installed" in iss
assert "VCRuntimeInstalled" in iss and "CurUninstallStepChanged" in iss
assert "skipifsourcedoesntexist" not in iss
assert f'#define MyAppVersion "{d.VERSION}"' in iss
bat = (base / "build_windows.bat").read_text(encoding="utf-8")
for token in ("APP_VERSION", "headless-check", "SumatraPDF.exe",
              "requirements-lock", "50_000_000", "64-bit",
              "ISCC /DMyAppVersion"):
    assert token in bat, token
spec = (base / "PhotoPrintQR.spec").read_text(encoding="utf-8")
assert "VERSION" in spec and "BUILD বন্ধ" in spec
assert "version=version_file" in spec
print("DEEP-DESKTOP-OK")
"""
    r = subprocess.run([sys.executable, "-c", code],
                       capture_output=True, text=True, env=env,
                       timeout=240)
    print(r.stdout[-2500:])
    if r.returncode != 0:
        print(r.stderr[-3500:])
    check("deep desktop audit items (mock/headless)",
          r.returncode == 0 and "DEEP-DESKTOP-OK" in r.stdout)

print("FAILURES:", failures or "none")
sys.exit(1 if failures else 0)

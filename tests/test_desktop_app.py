#!/usr/bin/env python3
"""Desktop app headless test: server+agent start, panel/customer
pages load, settings/secrets/poster logic, single-instance lock.
No GUI, no printer, no AI call. Run: .venv/bin/python tests/test_desktop_app.py
"""
import json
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
    env = dict(os.environ, PHOTO_PRINT_HOME=tmp)
    env.pop("PHOTO_PRINT_SHOP_PIN", None)
    env.pop("OPENROUTER_API_KEY", None)
    code = r"""
import json, os, sys
sys.path.insert(0, os.environ["PPQ_BASE"])
import desktop_app as d

out = d.headless_check(18766)
assert out["customer"]["status"] == 200, out
assert out["panel"]["status"] == 200 and out["panel"]["bytes"] > 1000
assert out["options"]["status"] == 200
assert out["info"]["customer_url"].endswith(":18766/")
assert out["info"]["panel_url"].endswith("/queue")
assert Path(out["poster"]["png"]).is_file()
assert Path(out["poster"]["pdf"]).is_file()

# first-run wizard needed before setup
assert d.wizard_needed() is True
# secrets round-trip, never echoed by get_settings
d.save_secrets({"shop_pin": "1357", "openrouter_key": "sk-test-dummy",
                "openai_key": "sk-openai-dummy", "ai_provider": "openai"})
assert d.load_secrets()["shop_pin"] == "1357"
status = d.apply_secrets_to_env()
assert status["shop_pin"] and status["openrouter_key"]
assert status["openai_key"] and status["ai_provider"] == True
import openrouter_edit as ore
assert ore.provider() == "openai" and ore.configured()
d.save_secrets({"shop_pin": ""})  # empty deletes
assert "shop_pin" not in d.load_secrets()
os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)

# desktop config round-trip
cfg = d.load_desktop_config(); cfg["printer"] = "TestPrinter"
d.save_desktop_config(cfg)
assert d.load_desktop_config()["printer"] == "TestPrinter"

# wizard save + poster print (mock printer route)
cfg = d.load_desktop_config(); cfg["mock_print"] = True
eng = d.Engine(cfg); eng.port = 18766
api = d.Api(eng)
msg = api.wizard_poster({"shop_name": "Test Studio", "shop_pin": "2468",
                         "ai_provider": "openai",
                         "api_key": "sk-wizard-dummy",
                         "printer": "TestPrinter"})
assert "printer" in msg, msg
assert d.load_secrets()["openai_key"] == "sk-wizard-dummy"
assert os.environ["AI_PROVIDER"] == "openai"
settings = api.get_settings()
assert settings["pin_set"] and settings["openai_key_set"]
assert "sk-wizard-dummy" not in json.dumps(settings)  # never echoed
cfg = d.load_desktop_config(); cfg["setup_done"] = True
d.save_desktop_config(cfg)
assert d.wizard_needed() is False

# single-instance lock: second acquire must fail
lock = d.acquire_single_instance(); assert lock is not None
assert d.acquire_single_instance() is None
lock.close()

# autostart entry write/remove (Linux path; Windows uses registry)
if not sys.platform.startswith("win"):
    import pathlib
    home = pathlib.Path(os.environ["HOME"])
    d.set_autostart(True)
    assert (home / ".config/autostart/PhotoPrintQR.desktop").is_file()
    d.set_autostart(False)
    assert not (home / ".config/autostart/PhotoPrintQR.desktop").exists()
print("DESKTOP-OK")
"""
    env["PPQ_BASE"] = str(BASE)
    env["HOME"] = tmp
    r = subprocess.run([sys.executable, "-c", "from pathlib import Path\n" + code],
                       capture_output=True, text=True, env=env, timeout=180)
    print(r.stdout[-2000:])
    if r.returncode != 0:
        print(r.stderr[-3000:])
    check("desktop headless (server/panel/agent/poster/secrets/lock)",
          r.returncode == 0 and "DESKTOP-OK" in r.stdout)

    # CLI headless-check entry point
    r2 = subprocess.run(
        [sys.executable, str(BASE / "desktop_app.py"),
         "--headless-check", "--port", "18767"],
        capture_output=True, text=True, env=env, timeout=180)
    ok = False
    try:
        data = json.loads(r2.stdout[r2.stdout.index("{"):])
        ok = data["panel"]["status"] == 200
    except Exception:
        print(r2.stdout[-1000:], r2.stderr[-2000:])
    check("desktop_app.py --headless-check CLI", ok)

print("FAILURES:", failures or "none")
sys.exit(1 if failures else 0)

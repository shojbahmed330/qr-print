#!/usr/bin/env python3
"""QR Photo Print — DESKTOP APP (owner 2026-12-29: no browser hassle).

One double-click app for the shop PC. It starts, inside ONE program:
  1. the customer-page server (phone QR target, shop LAN),
  2. the operator panel in the app's OWN window (PyWebView — no
     browser, no address bar, nothing to type),
  3. the print agent (queued orders -> chosen printer, 100% A4).

Close/minimize goes to the system tray (pystray, if installed) so
the shop keeps running; tray menu: Open panel / Settings / QR
poster / Quit. Settings window: shop name, shop PIN, OpenRouter
key + model, printer choice, port, autostart with Windows.
Secrets are never shown back, never logged, never in chat: on
Windows they are DPAPI-encrypted for the current user; elsewhere
a 0600 file (dev only). Env vars still win over stored secrets.

Run (dev):   .venv/bin/python desktop_app.py
Headless CI: .venv/bin/python desktop_app.py --headless-check
Windows .exe: see build_windows.bat / README "Desktop app".
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

APP_NAME = "PhotoPrintQR"
DEFAULT_PORT = 8765
LOCK_PORT = 48765  # single-instance lock (localhost only)


# ---------------------------------------------------------------- paths
def app_home() -> Path:
    """Writable data folder. Frozen .exe: %APPDATA%\\PhotoPrintQR
    (Windows) / ~/.local/share/PhotoPrintQR. Dev: this folder, so
    existing queue/config keep working. PHOTO_PRINT_HOME overrides."""
    env = os.environ.get("PHOTO_PRINT_HOME", "").strip()
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        if sys.platform.startswith("win"):
            base = Path(os.environ.get("APPDATA") or Path.home())
        else:
            base = Path.home() / ".local" / "share"
        return base / APP_NAME
    return Path(__file__).resolve().parent


HOME = app_home()
# Frozen app: use the bundled rembg model (no first-run download).
_bundled = Path(getattr(sys, "_MEIPASS", "")) / "rembg"
if _bundled.is_dir():
    os.environ.setdefault("REMBG_HOME", str(_bundled))
os.environ.setdefault("PHOTO_PRINT_HOME", str(HOME))
DESKTOP_CONFIG = HOME / "desktop_config.json"
SECRETS_PATH = HOME / "secrets.json"

DESKTOP_DEFAULTS = {
    "port": DEFAULT_PORT,
    "printer": "",
    "autostart": False,
    "minimize_to_tray": True,
    "mock_print": False,   # test only: log instead of printing
    "setup_done": False,   # first-run wizard finished
    "cloud_url": "",       # e.g. https://photo-print.onrender.com
    "cloud_shop_id": "",   # from cloud registration; empty = LAN mode
}

SECRET_ENV = {"shop_pin": "PHOTO_PRINT_SHOP_PIN",
              "openrouter_key": "OPENROUTER_API_KEY",
              "openrouter_model": "OPENROUTER_IMAGE_MODEL",
              "openai_key": "OPENAI_API_KEY",
              "openai_model": "OPENAI_IMAGE_MODEL",
              "ai_provider": "AI_PROVIDER",
              "cloud_token": "PHOTO_PRINT_CLOUD_TOKEN"}


def load_desktop_config() -> dict:
    cfg = dict(DESKTOP_DEFAULTS)
    if DESKTOP_CONFIG.is_file():
        try:
            data = json.loads(DESKTOP_CONFIG.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in data.items()
                        if k in DESKTOP_DEFAULTS})
        except Exception:
            pass
    return cfg


def save_desktop_config(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    out = {k: cfg.get(k, DESKTOP_DEFAULTS[k]) for k in DESKTOP_DEFAULTS}
    DESKTOP_CONFIG.write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------- secrets
# Windows: DPAPI (CryptProtectData, current user) — the stored blob
# is useless on another PC/user. Other OS (dev): plain JSON, 0600.
def _dpapi(data: bytes, protect: bool) -> bytes | None:
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        class Blob(ctypes.Structure):
            _fields_ = [("cbData", wt.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(data, len(data))
        src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = Blob()
        fn = (ctypes.windll.crypt32.CryptProtectData if protect
              else ctypes.windll.crypt32.CryptUnprotectData)
        if not fn(ctypes.byref(src), None, None, None, None, 0,
                  ctypes.byref(dst)):
            return None
        out = ctypes.string_at(dst.pbData, dst.cbData)
        ctypes.windll.kernel32.LocalFree(dst.pbData)
        return out
    except Exception:
        return None


def save_secrets(secrets: dict) -> None:
    """Store only non-empty values; empty string deletes that secret."""
    current = load_secrets()
    for k, v in secrets.items():
        if v:
            current[k] = v
        else:
            current.pop(k, None)
    HOME.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(current).encode("utf-8")
    enc = _dpapi(raw, protect=True)
    if enc is not None:
        payload = {"dpapi": base64.b64encode(enc).decode()}
    else:
        payload = {"plain_dev_only": current}
    SECRETS_PATH.write_text(json.dumps(payload), encoding="utf-8")
    try:
        os.chmod(SECRETS_PATH, 0o600)
    except OSError:
        pass


def load_secrets() -> dict:
    if not SECRETS_PATH.is_file():
        return {}
    try:
        payload = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        if "dpapi" in payload:
            raw = _dpapi(base64.b64decode(payload["dpapi"]), protect=False)
            return json.loads(raw.decode("utf-8")) if raw else {}
        return dict(payload.get("plain_dev_only") or {})
    except Exception:
        return {}


def apply_secrets_to_env() -> dict:
    """Stored secrets -> env for server/agent. Real env vars win.
    Returns which secrets are set (names only, never values)."""
    stored = load_secrets()
    mapping = SECRET_ENV
    status = {}
    for name, env_name in mapping.items():
        if not os.environ.get(env_name, "").strip() and stored.get(name):
            os.environ[env_name] = stored[name]
        status[name] = bool(os.environ.get(env_name, "").strip())
    return status


# ------------------------------------------------------------------ LAN
def lan_ip() -> str:
    """Shop-LAN IP customers' phones reach this PC at."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # no packet sent, just routing
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def customer_url(port: int) -> str:
    """Cloud mode: public per-shop URL (customer's own mobile
    internet, no shop WiFi). LAN fallback: PC's WiFi address."""
    cfg = load_desktop_config()
    if cfg.get("cloud_url") and cfg.get("cloud_shop_id"):
        return (cfg["cloud_url"].rstrip("/")
                + f"/s/{cfg['cloud_shop_id']}/")
    return f"http://{lan_ip()}:{port}/"


def qr_data_uri(url: str) -> str:
    import io

    import qrcode
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(
        buf.getvalue()).decode()


# ------------------------------------------------------------- autostart
def set_autostart(enabled: bool, command: str | None = None) -> str:
    """Start with Windows (HKCU Run) / Linux (.desktop). Returns
    what was done, for the settings screen to show."""
    exe = command or (sys.executable if getattr(sys, "frozen", False)
                      else f'"{sys.executable}" '
                           f'"{Path(__file__).resolve()}"')
    if sys.platform.startswith("win"):
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0, winreg.KEY_SET_VALUE)
        try:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, exe)
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        finally:
            winreg.CloseKey(key)
        return "Windows autostart " + ("on" if enabled else "off")
    autostart_dir = Path.home() / ".config" / "autostart"
    entry = autostart_dir / f"{APP_NAME}.desktop"
    if enabled:
        autostart_dir.mkdir(parents=True, exist_ok=True)
        entry.write_text(
            "[Desktop Entry]\nType=Application\n"
            f"Name={APP_NAME}\nExec={exe}\nX-GNOME-Autostart-enabled=true\n",
            encoding="utf-8")
    elif entry.is_file():
        entry.unlink()
    return "Linux autostart " + ("on" if enabled else "off")


# ------------------------------------------------------------ the engine
class Engine:
    """Server + print agent in background threads (no GUI here, so
    this is fully testable headless)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.port = int(cfg.get("port") or DEFAULT_PORT)
        self.httpd = None
        self.agent_stop = threading.Event()
        self.agent_status = "বন্ধ"
        self.cloud_sync = None
        self._threads: list[threading.Thread] = []

    def start_server(self) -> None:
        import server as srv
        srv.PREVIEWS.mkdir(parents=True, exist_ok=True)
        srv.AI_REQUESTS.mkdir(parents=True, exist_ok=True)
        srv.QUEUE.mkdir(parents=True, exist_ok=True)
        self.httpd = srv.ThreadingHTTPServer(("0.0.0.0", self.port),
                                             srv.Handler)
        t = threading.Thread(target=self.httpd.serve_forever,
                             daemon=True, name="photo-server")
        t.start()
        self._threads.append(t)
        self.wait_healthy()

    def wait_healthy(self, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/api/options",
                        timeout=2) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("Server did not start in time")

    def agent_cfg(self) -> dict:
        import print_agent
        cfg = print_agent.load_config()
        cfg["server_url"] = f"http://127.0.0.1:{self.port}"
        if self.cfg.get("printer"):
            cfg["printer"] = self.cfg["printer"]
        return cfg

    def start_agent(self) -> None:
        def loop():
            import print_agent
            while not self.agent_stop.is_set():
                cfg = self.agent_cfg()
                if not cfg.get("printer") and not self.cfg.get("mock_print"):
                    self.agent_status = "printer বাছাই করা হয়নি (Settings)"
                else:
                    try:
                        print_agent.process_once(
                            cfg, mock=bool(self.cfg.get("mock_print")))
                        self.agent_status = (
                            "mock print (test)" if self.cfg.get("mock_print")
                            else f"চলছে: {cfg.get('printer')}")
                    except Exception as exc:  # noqa: BLE001
                        self.agent_status = f"সমস্যা: {exc}"
                self.agent_stop.wait(5)
        t = threading.Thread(target=loop, daemon=True, name="print-agent")
        t.start()
        self._threads.append(t)

    def start(self) -> None:
        apply_secrets_to_env()
        self.start_server()
        self.start_agent()
        self.start_cloud()

    def start_cloud(self) -> None:
        cfg = load_desktop_config()
        token = os.environ.get("PHOTO_PRINT_CLOUD_TOKEN", "").strip()
        if cfg.get("cloud_url") and cfg.get("cloud_shop_id") and token:
            from cloud_sync import CloudSync
            self.cloud_sync = CloudSync(
                cfg["cloud_url"], cfg["cloud_shop_id"], token,
                f"http://127.0.0.1:{self.port}",
                HOME / "cloud_sync_state.json")
            self.cloud_sync.start()

    def stop(self) -> None:
        self.agent_stop.set()
        if self.cloud_sync is not None:
            self.cloud_sync.stop()
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def make_poster_files(port: int) -> dict:
    """QR poster PNG+PDF in app home, using shop config prices."""
    import qr_poster
    import shop_config
    cfg = shop_config.load()
    url = customer_url(port)
    if cfg.get("url") != url:  # keep QR target in sync with reality
        cfg["url"] = url
        shop_config.save(cfg)
    return qr_poster.make_poster(
        cfg.get("shop_name") or "", url, str(HOME / "qr-poster"),
        prices=cfg["prices_taka"] or None,
        ai_price=shop_config.ai_price(cfg) or None)


def logo_data_uri() -> str:
    """FormPilot AI logo for window headers (assets/logo.png;
    bundled into the exe via the PyInstaller spec datas)."""
    for cand in (Path(getattr(sys, "_MEIPASS", "")) / "assets" / "logo.png",
                 Path(__file__).resolve().parent / "assets" / "logo.png",
                 HOME / "assets" / "logo.png"):
        try:
            if cand.is_file():
                return ("data:image/png;base64,"
                        + base64.b64encode(cand.read_bytes()).decode())
        except OSError:
            pass
    return ""


# ------------------------------------------------------------------- GUI
# Owner 2026-12-30: saved PIN/key/token fields show stars, not blank.
SECRET_MASK = "••••••••"


def _is_mask(value) -> bool:
    """True if a secret field still holds only the display stars —
    saving that must keep the real saved secret untouched."""
    v = str(value or "").strip()
    return bool(v) and set(v) <= {"•", "*", "●"}


# pywebview injects window.pywebview.api ASYNC and fires
# 'pywebviewready'. Calling pywebview.api straight from a page-load
# <script> throws before the bridge exists — that was the blank
# panel / blank settings / empty printer list on Windows
# (2026-12-30). Every page must wait via ready() and surface
# failures visibly instead of silently staying blank.
BRIDGE_JS = """
function ready(cb){
 if(window.pywebview&&pywebview.api){cb();return;}
 let done=false;
 window.addEventListener('pywebviewready',()=>{if(!done){done=true;cb();}},{once:true});
 setTimeout(()=>{if(!done&&window.pywebview&&pywebview.api){done=true;cb();}
  else if(!done){done=true;showErr('App-এর ভেতরের যোগাযোগ তৈরি হয়নি। '+
   'নিচের আবার চেষ্টা বাটন চাপুন, না হলে app বন্ধ করে আবার খুলুন।');}},8000);}
function apiCall(name,...args){
 return new Promise((resolve,reject)=>{
  ready(()=>{try{pywebview.api[name](...args).then(resolve)
   .catch(e=>{showErr('সমস্যা হয়েছে: '+e);reject(e);});}
   catch(e){showErr('সমস্যা হয়েছে: '+e);reject(e);}});});}
"""

SHELL_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>body{margin:0;font-family:sans-serif;display:flex;flex-direction:column;height:100vh}
header{background:#166534;color:#fff;padding:8px 14px;display:flex;gap:10px;align-items:center}
header b{font-size:17px}header span{opacity:.85;font-size:13px}
header button{margin-left:auto;background:#fff;color:#166534;border:0;
border-radius:8px;padding:7px 14px;font-size:14px;cursor:pointer}
header button+button{margin-left:0}
iframe{flex:1;border:0;width:100%}
#err{display:none;margin:18px auto;max-width:560px;background:#fef2f2;
border:1px solid #fca5a5;border-radius:10px;padding:16px;color:#7f1d1d}
#err button{background:#166534;color:#fff;border:0;border-radius:8px;
padding:10px 20px;font-size:15px;cursor:pointer;margin-top:10px}</style></head><body>
<header><img id="logo" alt="" style="width:34px;height:34px;border-radius:9px;background:#fff"><b>FormPilot AI — অপারেটর প্যানেল</b><span id="addr"></span>
<button onclick="apiCall('open_qr')">QR পোস্টার</button>
<button onclick="apiCall('open_settings')">Settings</button></header>
<div id="err"><div id="errtext"></div>
<button onclick="load()">আবার চেষ্টা করুন</button></div>
<iframe id="panel"></iframe>
<script>
""" + BRIDGE_JS + """
function showErr(t){errtext.textContent=t;err.style.display='block';}
function load(){err.style.display='none';
 apiCall('info').then(i=>{
  document.getElementById('addr').textContent='Customer: '+i.customer_url;
  if(i.logo)document.getElementById('logo').src=i.logo;
  document.getElementById('panel').src=i.panel_url;});}
load();
</script></body></html>"""

SETTINGS_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>body{margin:0;font-family:sans-serif;color:#1c2a1e;background:#f4f8f5}
.wrap{max-width:720px;margin:0 auto;padding:26px 22px 40px;background:#fff;
min-height:100vh;box-sizing:border-box}
label{display:block;margin:14px 0 4px;font-weight:600}
input,select{width:100%;padding:9px;font-size:15px;border:1px solid #bbb;
border-radius:8px;box-sizing:border-box}
button{background:#166534;color:#fff;border:0;border-radius:8px;
padding:11px 22px;font-size:15px;cursor:pointer;margin-top:18px}
small{color:#555}.row{display:flex;gap:10px;align-items:center;margin-top:14px}
.row input{width:auto}
#msg{color:#7f1d1d;font-weight:600;white-space:pre-wrap}</style></head><body>
<div class="wrap">
<div style="display:flex;align-items:center;gap:12px"><img id="logo" alt="" style="width:46px;height:46px;border-radius:12px"><h2 style="margin:0">FormPilot AI — Settings</h2></div><div id="msg"></div>
<label>দোকানের নাম</label><input id="shop_name">
<label>দোকানের PIN (AI অনুমোদনের জন্য)</label>
<input id="shop_pin" type="password" placeholder="PIN বসান">
<div class="row"><input type="checkbox" id="clear_shop_pin">
<label style="margin:0">PIN মুছে ফেলুন</label></div>
<label>AI provider</label><select id="ai_provider">
<option value="openai">OpenAI (আমার OpenAI key আছে)</option>
<option value="openrouter">OpenRouter</option></select>
<label>OpenAI API key (এখানে paste করুন)</label>
<input id="openai_key" type="password" placeholder="key বসান">
<div class="row"><input type="checkbox" id="clear_openai_key">
<label style="margin:0">OpenAI key মুছে ফেলুন</label></div>
<label>OpenAI model (ফাঁকা = gpt-image-1)</label><input id="openai_model">
<label>OpenRouter key</label>
<input id="openrouter_key" type="password" placeholder="key বসান">
<div class="row"><input type="checkbox" id="clear_openrouter_key">
<label style="margin:0">OpenRouter key মুছে ফেলুন</label></div>
<label>OpenRouter model (ফাঁকা = default)</label><input id="openrouter_model">
<label>Cloud URL (customer নিজের internet-এ scan করবে; ফাঁকা = শুধু দোকানের WiFi)</label>
<input id="cloud_url" placeholder="https://...">
<label>Cloud shop ID</label><input id="cloud_shop_id">
<label>Cloud pairing token</label>
<input id="cloud_token" type="password" placeholder="token বসান">
<div class="row"><input type="checkbox" id="clear_cloud_token">
<label style="margin:0">Pairing token মুছে ফেলুন</label></div>
<small>তারকা (••••) দেখালে বোঝায় আগেরটা save আছে; ওভাবেই Save করলে
আগেরটাই থাকবে। নতুন লিখলে নতুনটা বসবে, মুছতে চাইলে উপরের
"মুছে ফেলুন"-এ টিক দিন।</small>
<label>ছবির দাম (টাকা) — ৪টা / ৮টা / ১২টা</label>
<div class="row"><input id="price_4" type="number"><input id="price_8" type="number"><input id="price_12" type="number"></div>
<label>ছবির দাম (টাকা) — ১৬টা / ২০টা / ২৪টা</label>
<div class="row"><input id="price_16" type="number"><input id="price_20" type="number"><input id="price_24" type="number"></div>
<label>AI এডিট নিলে বাড়তি টাকা</label>
<input id="ai_edit_price" type="number">
<label>ডকুমেন্ট সাদা-কালো পৃষ্ঠাপ্রতি টাকা</label>
<input id="doc_bw_price" type="number">
<label>ডকুমেন্ট রঙিন পৃষ্ঠাপ্রতি টাকা</label>
<input id="doc_colour_price" type="number">
<label>Printer</label><select id="printer"></select>
<small id="printer_note"></small>
<label>Port</label><input id="port" type="number">
<div class="row"><input type="checkbox" id="autostart">
<label style="margin:0">Computer চালু হলেই app চালু হবে</label></div>
<div class="row"><input type="checkbox" id="minimize_to_tray">
<label style="margin:0">Close চাপলে tray-তে যাবে (বন্ধ হবে না)</label></div>
<small id="secret_state"></small><br>
<button onclick="save()">Save</button>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;}
const MASK='••••••••';
function fillPrinters(s){
 const sel=document.getElementById('printer');
 if(s.printer_error){sel.innerHTML='<option value="">printer তালিকা পড়া যায়নি</option>';
  printer_note.textContent='সমস্যা: '+s.printer_error;return;}
 if(!s.printers||!s.printers.length){
  sel.innerHTML='<option value="">এই computer-এ printer বসানো নেই</option>';
  printer_note.textContent='Windows Settings > Bluetooth and devices > '+
   'Printers and scanners থেকে printer যোগ করে app আবার খুলুন।';return;}
 printer_note.textContent='';
 sel.innerHTML='<option value="">— printer বাছুন —</option>'+
  s.printers.map(p=>`<option ${p===s.printer?'selected':''}>${p}</option>`).join('');}
function load(){apiCall('get_settings').then(s=>{if(s.logo)logo.src=s.logo;
 shop_name.value=s.shop_name||'';port.value=s.port;
 autostart.checked=!!s.autostart;minimize_to_tray.checked=!!s.minimize_to_tray;
 openrouter_model.value=s.openrouter_model||'';
 openai_model.value=s.openai_model||'';
 ai_provider.value=s.ai_provider||'openai';
 cloud_url.value=s.cloud_url||'';cloud_shop_id.value=s.cloud_shop_id||'';
 shop_pin.value=s.pin_set?MASK:'';
 openai_key.value=s.openai_key_set?MASK:'';
 openrouter_key.value=s.key_set?MASK:'';
 cloud_token.value=s.cloud_token_set?MASK:'';
 doc_bw_price.value=s.doc_bw_price_taka;
 [4,8,12,16,20,24].forEach(q=>document.getElementById('price_'+q).value=(s.prices_taka||{})[q]??'');
 ai_edit_price.value=s.ai_edit_price_taka;doc_colour_price.value=s.doc_colour_price_taka;
 fillPrinters(s);
 secret_state.textContent='PIN বসানো: '+(s.pin_set?'হ্যাঁ':'না')+
  ' · OpenAI key: '+(s.openai_key_set?'হ্যাঁ':'না')+
  ' · OpenRouter key: '+(s.key_set?'হ্যাঁ':'না')+
  ' · Pairing token: '+(s.cloud_token_set?'হ্যাঁ':'না');});}
load();
function save(){const clear=[];
 [['shop_pin',clear_shop_pin],['openai_key',clear_openai_key],
  ['openrouter_key',clear_openrouter_key],['cloud_token',clear_cloud_token]]
  .forEach(([n,c])=>{if(c.checked)clear.push(n);});
 apiCall('save_settings',{
 shop_name:shop_name.value,shop_pin:shop_pin.value,
 openrouter_key:openrouter_key.value,openrouter_model:openrouter_model.value,
 ai_provider:ai_provider.value,openai_key:openai_key.value,
 openai_model:openai_model.value,cloud_url:cloud_url.value,
 cloud_shop_id:cloud_shop_id.value,cloud_token:cloud_token.value,
 clear_secrets:clear,
 prices_taka:Object.fromEntries([4,8,12,16,20,24].map(q=>[q,parseFloat(document.getElementById('price_'+q).value)])),
 ai_edit_price_taka:parseFloat(ai_edit_price.value),
 doc_bw_price_taka:parseFloat(doc_bw_price.value),
 doc_colour_price_taka:parseFloat(doc_colour_price.value),
 printer:printer.value,port:parseInt(port.value)||8765,
 autostart:autostart.checked,minimize_to_tray:minimize_to_tray.checked
}).then(r=>{msg.style.color='#166534';msg.textContent=r;
 [clear_shop_pin,clear_openai_key,clear_openrouter_key,clear_cloud_token]
  .forEach(c=>c.checked=false);load();});}
</script></body></html>"""

QR_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>body{margin:0;font-family:sans-serif;text-align:center;color:#1c2a1e;
background:#f4f8f5}.wrap{max-width:560px;margin:0 auto;padding:24px;
background:#fff;min-height:100vh;box-sizing:border-box}
img#poster{width:100%;max-width:420px;border:1px solid #ddd;border-radius:8px}
button{background:#166534;color:#fff;border:0;border-radius:8px;
padding:11px 22px;font-size:15px;cursor:pointer}
#msg{font-weight:600;color:#7f1d1d;white-space:pre-wrap}</style>
</head><body><div class="wrap"><img id="logo" alt="" style="width:52px;height:52px;border-radius:13px"><h2>FormPilot AI — Customer QR পোস্টার</h2>
<img id="poster" alt="পোস্টার"><p id="url"></p><div id="msg"></div>
<p>এই পোস্টার print করে দোকানে লাগান।</p>
<button onclick="make()">পোস্টার তৈরি করুন (PNG + PDF)</button>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;}
function refresh(){apiCall('poster_preview').then(r=>{if(r.logo)logo.src=r.logo;
 poster.src=r.img;url.textContent=r.url;});}
function make(){apiCall('make_poster').then(r=>{
 msg.style.color='#166534';msg.textContent=r;refresh();});}
refresh();
</script></body></html>"""

WIZARD_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>body{margin:0;font-family:sans-serif;color:#1c2a1e;background:#f4f8f5}
.wrap{max-width:640px;margin:0 auto;padding:26px 22px 40px;background:#fff;
min-height:100vh;box-sizing:border-box}
h2{color:#166534}label{display:block;margin:14px 0 4px;font-weight:600}
input,select{width:100%;padding:10px;font-size:15px;border:1px solid #bbb;
border-radius:8px;box-sizing:border-box}
button{background:#166534;color:#fff;border:0;border-radius:8px;
padding:12px 22px;font-size:15px;cursor:pointer;margin:16px 8px 0 0}
button.alt{background:#fff;color:#166534;border:2px solid #166534}
.step{background:#eef6f0;border-radius:10px;padding:4px 16px 16px;margin:14px 0}
img#poster{width:100%;max-width:380px;display:block;margin:8px auto;
border:1px solid #ddd;border-radius:8px;background:#fff}
#msg,#poster_msg{font-weight:600;color:#7f1d1d;white-space:pre-wrap}</style>
</head><body><div class="wrap">
<div style="display:flex;align-items:center;gap:12px"><img id="logo" alt="" style="width:52px;height:52px;border-radius:13px"><div><h2 style="margin:0">FormPilot AI</h2><small>প্রথমবার সেটআপ</small></div></div>
<p>একবারই করতে হবে। পরে Settings থেকে বদলানো যাবে।</p><div id="msg"></div>
<div class="step"><h3>১. দোকান</h3>
<label>দোকানের নাম</label><input id="shop_name" placeholder="যেমন: রহিম ফটো স্টুডিও">
<label>দোকানের PIN (AI অনুমোদনের জন্য, নিজে ঠিক করুন)</label>
<input id="shop_pin" type="password"></div>
<div class="step"><h3>২. AI edit-এর key</h3>
<label>AI provider</label><select id="ai_provider">
<option value="openai">OpenAI (আমার OpenAI key আছে)</option>
<option value="openrouter">OpenRouter</option>
<option value="">AI এখন না (পরে বসাব)</option></select>
<label>API key এখানে paste করুন</label>
<input id="api_key" type="password" placeholder="key শুধু এই computer-এই থাকবে">
<small>Key কারো কাছে পাঠাবেন না, chat-এও না। এখানে paste করলেই
এই computer-এ সুরক্ষিতভাবে save হবে। তারকা (••••) দেখালে আগের key
save আছে, ওভাবেই থাকবে।</small></div>
<div class="step"><h3>৩. Printer</h3>
<label>কোন printer-এ ছবি print হবে?</label><select id="printer"></select>
<small id="printer_note">Printer-এ A4 photo paper দিয়ে রাখুন।</small></div>
<div class="step"><h3>৪. Cloud (customer নিজের internet-এ scan করবে)</h3>
<label>Cloud URL</label><input id="cloud_url" placeholder="https://...">
<label>Cloud shop ID</label><input id="cloud_shop_id">
<label>Cloud pairing token</label><input id="cloud_token" type="password">
<small>Cloud না থাকলে ফাঁকা রাখুন — তখন customer-কে দোকানের
WiFi-তে থাকতে হবে। Cloud বসালে নিজের mobile internet-এই হবে।
Cloud URL/shop ID বদলালেই নিচের পোস্টার নিজে থেকে বদলে যাবে।</small></div>
<div class="step"><h3>৫. QR পোস্টার</h3>
<img id="poster" alt="পোস্টার preview"><p id="url" style="text-align:center"></p>
<button class="alt" onclick="poster()">পোস্টার তৈরি + print করুন</button>
<div id="poster_msg"></div>
<small>Print করা পোস্টারটা দোকানে লাগান।</small></div>
<button onclick="finish()">সেটআপ শেষ — প্যানেল খুলুন</button>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;poster_msg.textContent=t;}
const MASK='••••••••';
function data(){return{shop_name:shop_name.value,shop_pin:shop_pin.value,
 ai_provider:ai_provider.value,api_key:api_key.value,printer:printer.value,
 cloud_url:cloud_url.value,cloud_shop_id:cloud_shop_id.value,
 cloud_token:cloud_token.value};}
let previewTimer=null;
function refreshPoster(){apiCall('poster_preview',data()).then(r=>{
 poster.src=r.img;url.textContent=r.url;});}
function queuePreview(){clearTimeout(previewTimer);
 previewTimer=setTimeout(refreshPoster,700);}
['cloud_url','cloud_shop_id','shop_name'].forEach(id=>
 document.getElementById(id).addEventListener('input',queuePreview));
apiCall('get_settings').then(s=>{if(s.logo)logo.src=s.logo;
 shop_name.value=s.shop_name||'';
 cloud_url.value=s.cloud_url||'';cloud_shop_id.value=s.cloud_shop_id||'';
 if(s.pin_set)shop_pin.value=MASK;
 if(s.cloud_token_set)cloud_token.value=MASK;
 if(s.ai_provider)ai_provider.value=s.ai_provider;
 if((s.ai_provider==='openrouter'&&s.key_set)||
    (s.ai_provider!=='openrouter'&&s.openai_key_set))api_key.value=MASK;
 if(s.printer_error){printer.innerHTML=
   '<option value="">printer তালিকা পড়া যায়নি</option>';
  printer_note.textContent='সমস্যা: '+s.printer_error;}
 else if(!s.printers||!s.printers.length){
  printer.innerHTML='<option value="">এই computer-এ printer বসানো নেই</option>';
  printer_note.textContent='Windows Settings > Bluetooth and devices > '+
   'Printers and scanners থেকে printer যোগ করে app আবার খুলুন। '+
   'Printer ছাড়াও সেটআপ শেষ করা যাবে, পরে Settings থেকে বাছবেন।';}
 else printer.innerHTML='<option value="">— printer বাছুন —</option>'+
  s.printers.map(p=>`<option ${p===s.printer?'selected':''}>${p}</option>`).join('');
 refreshPoster();});
function poster(){poster_msg.style.color='#7f1d1d';poster_msg.textContent='';
 apiCall('wizard_poster',data()).then(r=>{
  poster_msg.style.color='#166534';poster_msg.textContent=r;
  refreshPoster();});}
function finish(){apiCall('finish_wizard',data()).then(r=>{
 msg.style.color='#166534';msg.textContent=r;});}
</script></body></html>"""


def wizard_needed() -> bool:
    cfg = load_desktop_config()
    status = apply_secrets_to_env()
    return not (cfg.get("setup_done") and status["shop_pin"]
                and cfg.get("printer"))


class Api:
    """JS bridge for the app windows (settings/QR)."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.window = None  # main window, set by run_gui

    def info(self) -> dict:
        url = customer_url(self.engine.port)
        return {"customer_url": url, "qr": qr_data_uri(url), "logo": logo_data_uri(),
                "panel_url": f"http://127.0.0.1:{self.engine.port}/queue",
                "agent_status": self.engine.agent_status}

    def open_settings(self):
        import webview
        webview.create_window("Settings", html=SETTINGS_HTML,
                              js_api=self, width=520, height=720)

    def open_qr(self):
        import webview
        webview.create_window("QR পোস্টার", html=QR_HTML, js_api=self,
                              width=460, height=640)

    def get_settings(self) -> dict:
        import print_agent
        import shop_config
        cfg = load_desktop_config()
        status = apply_secrets_to_env()
        # Distinguish "no printer installed" (empty list, no error)
        # from "printer list could not be read" (error shown in UI).
        printers, printer_error = [], ""
        try:
            printers = print_agent.list_printers()
        except Exception as exc:  # noqa: BLE001
            printer_error = str(exc)
        return {"logo": logo_data_uri(),
                "shop_name": shop_config.load().get("shop_name") or "",
                "port": cfg["port"], "printer": cfg.get("printer") or "",
                "printers": printers, "printer_error": printer_error,
                "autostart": cfg["autostart"],
                "minimize_to_tray": cfg["minimize_to_tray"],
                "pin_set": status["shop_pin"],
                "key_set": status["openrouter_key"],
                "openai_key_set": status["openai_key"],
                "ai_provider": os.environ.get("AI_PROVIDER", ""),
                "openai_model": os.environ.get("OPENAI_IMAGE_MODEL", ""),
                "openrouter_model": os.environ.get(
                    "OPENROUTER_IMAGE_MODEL", ""),
                "cloud_url": cfg.get("cloud_url") or "",
                "cloud_shop_id": cfg.get("cloud_shop_id") or "",
                "cloud_token_set": status["cloud_token"],
                "doc_bw_price_taka":
                    shop_config.load().get("doc_bw_price_taka", 5),
                "doc_colour_price_taka":
                    shop_config.load().get("doc_colour_price_taka", 20),
                "prices_taka": {str(k): v for k, v in
                                shop_config.load()["prices_taka"].items()},
                "ai_edit_price_taka":
                    shop_config.load().get("ai_edit_price_taka", 2)}

    def save_settings(self, data: dict) -> str:
        import shop_config
        cfg = load_desktop_config()
        cfg.update({"port": int(data.get("port") or DEFAULT_PORT),
                    "printer": data.get("printer") or "",
                    "cloud_url": (data.get("cloud_url") or "").strip(),
                    "cloud_shop_id":
                        (data.get("cloud_shop_id") or "").strip(),
                    "autostart": bool(data.get("autostart")),
                    "minimize_to_tray": bool(data.get("minimize_to_tray"))})
        if self.engine.cfg.get("mock_print"):
            cfg["mock_print"] = True  # test mode survives settings save
        save_desktop_config(cfg)
        self.engine.cfg = cfg
        shop = shop_config.load()
        shop["shop_name"] = data.get("shop_name") or ""
        prices = data.get("prices_taka") or {}
        for q in (4, 8, 12, 16, 20, 24):
            v = prices.get(str(q), prices.get(q))
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                shop["prices_taka"][q] = int(v) if v == int(v) else v
        for key in ("doc_bw_price_taka", "doc_colour_price_taka",
                    "ai_edit_price_taka"):
            if data.get(key) is not None:
                try:
                    shop[key] = float(data[key])
                except (TypeError, ValueError):
                    pass
        if cfg["printer"]:
            shop["printer"] = cfg["printer"]
        shop_config.save(shop)
        secrets = {}
        # Stars in a secret field = "already saved, unchanged":
        # never overwrite the real secret with the mask. A newly
        # typed value replaces it. Intentional clearing is only via
        # the explicit clear_secrets list (Settings "মুছে ফেলুন"
        # tick) — empty/masked fields alone never delete a secret.
        clear = set(data.get("clear_secrets") or [])
        for name in ("shop_pin", "openrouter_key", "openai_key",
                     "cloud_token"):
            if name in clear:
                secrets[name] = ""
                os.environ.pop(SECRET_ENV[name], None)
            elif data.get(name) and not _is_mask(data[name]):
                secrets[name] = data[name]
        for name in ("openrouter_model", "openai_model", "ai_provider"):
            if data.get(name) is not None:
                secrets[name] = data[name]
        if secrets:
            save_secrets(secrets)
            for name, value in secrets.items():
                if value:
                    os.environ[SECRET_ENV[name]] = value
                elif name in ("openrouter_model", "openai_model") \
                        or name in clear:
                    os.environ.pop(SECRET_ENV[name], None)
        note = set_autostart(cfg["autostart"])
        return (f"Save হয়েছে। {note}। Port বদলালে app আবার চালু করুন।")

    def make_poster(self) -> str:
        result = make_poster_files(self.engine.port)
        return f"পোস্টার তৈরি: {result['png']} আর {result['pdf']}"

    def poster_preview(self, data: dict | None = None) -> dict:
        """Actual poster image for the wizard/QR window. With wizard
        data, saves it first so the QR uses the cloud URL
        (cloud_url + /s/<shop_id>/) as soon as those fields are
        filled; otherwise the local LAN URL. Returns a small JPEG
        data URI (full A4 PNG is far too big for the bridge)."""
        if data:
            self._wizard_save(data)
        result = make_poster_files(self.engine.port)
        import io

        from PIL import Image
        img = Image.open(result["png"]).convert("RGB")
        img.thumbnail((620, 877))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        return {"img": "data:image/jpeg;base64,"
                + base64.b64encode(buf.getvalue()).decode(),
                "url": result["url"], "logo": logo_data_uri(), "png": result["png"],
                "pdf": result["pdf"]}

    # ------------------------------------------------ first-run wizard
    def _wizard_save(self, data: dict) -> None:
        payload = dict(data)
        provider = data.get("ai_provider") or ""
        # Masked stars = saved key unchanged; do not store the mask.
        if data.get("api_key") and not _is_mask(data["api_key"]) \
                and provider == "openai":
            payload["openai_key"] = data["api_key"]
        elif data.get("api_key") and not _is_mask(data["api_key"]) \
                and provider == "openrouter":
            payload["openrouter_key"] = data["api_key"]
        payload.setdefault("port", self.engine.port)
        payload.setdefault("autostart", True)
        payload.setdefault("minimize_to_tray", True)
        self.save_settings(payload)

    def wizard_poster(self, data: dict) -> str:
        self._wizard_save(data)
        result = make_poster_files(self.engine.port)
        cfg = self.engine.agent_cfg()
        if cfg.get("printer") or self.engine.cfg.get("mock_print"):
            import print_agent
            route = print_agent.print_pdf(
                cfg, Path(result["pdf"]),
                mock=bool(self.engine.cfg.get("mock_print")))
            return (f"পোস্টার তৈরি হয়ে printer-এ গেছে ({route})। "
                    f"ফাইল: {result['pdf']}")
        return (f"পোস্টার তৈরি: {result['pdf']} — printer বাছাই করা "
                "হয়নি বলে print হয়নি, ফাইলটা print করে লাগান।")

    def finish_wizard(self, data: dict) -> str:
        if not ((data.get("shop_pin") and not _is_mask(data["shop_pin"]))
                or apply_secrets_to_env()["shop_pin"]):
            return "আগে দোকানের PIN বসান (ধাপ ১)।"
        self._wizard_save(data)
        cfg = load_desktop_config()
        cfg["setup_done"] = True
        save_desktop_config(cfg)
        self.engine.cfg = cfg
        make_poster_files(self.engine.port)
        import webview
        panel = webview.create_window(
            "FormPilot AI — অপারেটর প্যানেল", html=SHELL_HTML,
            js_api=self, width=1180, height=820, min_size=(900, 600))
        _wire_window(self.engine, self, panel)
        if self.window is not None:
            self.window.destroy()
        self.window = panel
        return "সেটআপ শেষ। অপারেটর প্যানেল খুলছে।"


def run_gui(engine: Engine) -> None:
    try:
        import webview
    except ImportError:
        raise SystemExit(
            "PyWebView বসানো নেই। Windows-এ: pip install -r "
            "requirements-desktop.txt (build_windows.bat এটা করে)।")
    api = Api(engine)
    if wizard_needed():
        window = webview.create_window(
            "FormPilot AI — প্রথমবার সেটআপ", html=WIZARD_HTML,
            js_api=api, width=640, height=900)
    else:
        window = webview.create_window(
            "FormPilot AI — অপারেটর প্যানেল", html=SHELL_HTML,
            js_api=api, width=1180, height=820, min_size=(900, 600))
        _wire_window(engine, api, window)
    api.window = window
    webview.start()


def _wire_window(engine: Engine, api: Api, window) -> None:
    """Tray + close-to-tray for the operator panel window."""
    tray = _start_tray(engine, api, window)

    def on_closing():
        cfg = load_desktop_config()
        if cfg.get("minimize_to_tray") and tray is not None:
            window.hide()          # shop keeps running in tray
            return False           # cancel the close
        engine.stop()
        return True

    window.events.closing += on_closing


def _start_tray(engine: Engine, api: Api, window):
    """System tray (optional pystray). None if unavailable — then
    closing the window quits the app normally."""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    img = Image.new("RGB", (64, 64), (22, 101, 52))
    d = ImageDraw.Draw(img)
    d.rectangle([14, 10, 50, 54], fill="white")
    d.rectangle([20, 18, 44, 38], fill=(22, 101, 52))

    def show(icon=None, item=None):
        window.show()

    def quit_app(icon, item):
        icon.stop()
        engine.stop()
        window.destroy()

    icon = pystray.Icon(APP_NAME, img, "FormPilot AI (চলছে)",
                        menu=pystray.Menu(
                            pystray.MenuItem("অপারেটর প্যানেল", show,
                                             default=True),
                            pystray.MenuItem(
                                "Settings",
                                lambda i, it: api.open_settings()),
                            pystray.MenuItem(
                                "QR পোস্টার", lambda i, it: api.open_qr()),
                            pystray.MenuItem("বন্ধ করুন", quit_app)))
    threading.Thread(target=icon.run, daemon=True, name="tray").start()
    return icon


# ------------------------------------------------------------------ main
def acquire_single_instance() -> socket.socket | None:
    """Second double-click must not start a second server."""
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
        lock.listen(1)
        return lock
    except OSError:
        return None


def headless_check(port: int) -> dict:
    """Start everything except the GUI; verify panel + customer page
    + settings/poster logic. Used by tests/CI on any OS."""
    cfg = load_desktop_config()
    cfg["port"] = port
    cfg["mock_print"] = True
    engine = Engine(cfg)
    engine.start()
    try:
        out = {}
        for name, path in (("customer", "/"), ("panel", "/queue"),
                           ("options", "/api/options")):
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                body = resp.read()
                out[name] = {"status": resp.status, "bytes": len(body)}
        api = Api(engine)
        out["info"] = {k: (v[:40] + "…" if k == "qr" else v)
                       for k, v in api.info().items()}
        out["settings_keys"] = sorted(api.get_settings())
        out["poster"] = make_poster_files(port)
        out["agent_status"] = engine.agent_status
        return out
    finally:
        engine.stop()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--headless-check", action="store_true",
                    help="start server+agent, verify, exit (no window)")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--mock-print", action="store_true",
                    help="test: log prints instead of using a printer")
    args = ap.parse_args()
    HOME.mkdir(parents=True, exist_ok=True)
    if args.headless_check:
        port = args.port or 18765
        print(json.dumps(headless_check(port), ensure_ascii=False,
                         indent=2))
        return
    lock = acquire_single_instance()
    if lock is None:
        print("App আগেই চলছে (tray-তে আছে)। দ্বিতীয়বার চালু করা হলো না।")
        return
    cfg = load_desktop_config()
    if args.port:
        cfg["port"] = args.port
    if args.mock_print:
        cfg["mock_print"] = True
    engine = Engine(cfg)
    engine.start()
    print(f"Customer page: {customer_url(engine.port)}")
    print("Operator panel: app window (no browser)")
    run_gui(engine)


if __name__ == "__main__":
    main()

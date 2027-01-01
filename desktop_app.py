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
import hmac
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

APP_NAME = "PhotoPrintQR"
# Single version source: installer.iss / build_windows.bat /
# PhotoPrintQR.spec read this value; bump only here.
VERSION = "1.2.0"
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
APP_LOG = HOME / "app.log"
CONFIG_WARNING_BN = ""     # broken config / plaintext secret warning
SECRET_WARNING_BN = ""
MOCK_WARNING_BN = ""       # persisted --mock-print found / mock active


def log(message: str) -> None:
    """Console + app.log (the frozen exe has no console, so the
    log file is how a startup failure is ever found). Never log
    PINs/keys/tokens."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, flush=True)
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        if APP_LOG.is_file() and APP_LOG.stat().st_size > 2 * 1024 * 1024:
            APP_LOG.write_bytes(APP_LOG.read_bytes()[-1024 * 1024:])
        with APP_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass

def atomic_write_text(path: Path, text: str) -> None:
    """temp file in same folder + fsync + os.replace: a power cut
    mid-write can never truncate config/secrets to half a file
    (D6). The old file stays intact until the new one is whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.is_file():
                tmp.unlink()
        except OSError:
            pass
    try:  # make the rename itself durable where supported
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _backup_broken_file(path: Path) -> str:
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = path.with_name(f"{path.name}.broken-{stamp}")
        shutil.copyfile(path, dest)
        return dest.name
    except Exception:
        return ""


DESKTOP_DEFAULTS = {
    "port": DEFAULT_PORT,
    "printer": "",
    "autostart": False,
    "minimize_to_tray": True,
    "mock_print": False,   # test only: log instead of printing
    "setup_done": False,   # first-run wizard finished
    "cloud_url": "",       # e.g. https://photo-print.onrender.com
    "cloud_shop_id": "",   # from cloud registration; empty = LAN mode
    "lan_enabled": True,   # customer page on shop WiFi (S8 toggle)
    # Operator tools model choice (non-secret, saved settings).
    # "" = not chosen yet -> env/default. "custom" -> the custom
    # id field beside it. Changing it invalidates cost confirms.
    "operator_vision_model": "",
    "operator_vision_custom_model": "",
    "operator_voice_model": "",
    "operator_voice_custom_model": "",
}

SECRET_ENV = {"shop_pin": "PHOTO_PRINT_SHOP_PIN",
              "openrouter_key": "OPENROUTER_API_KEY",
              "openrouter_model": "OPENROUTER_IMAGE_MODEL",
              "openai_key": "OPENAI_API_KEY",
              "openai_model": "OPENAI_IMAGE_MODEL",
              "ai_provider": "AI_PROVIDER",
              "cloud_token": "PHOTO_PRINT_CLOUD_TOKEN"}


def load_desktop_config() -> dict:
    global CONFIG_WARNING_BN
    cfg = dict(DESKTOP_DEFAULTS)
    if DESKTOP_CONFIG.is_file():
        try:
            data = json.loads(DESKTOP_CONFIG.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items()
                            if k in DESKTOP_DEFAULTS})
        except Exception:
            # Never silently reset: keep a copy, warn in Bangla.
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                shutil.copyfile(DESKTOP_CONFIG, DESKTOP_CONFIG.with_name(
                    f"{DESKTOP_CONFIG.name}.broken-{stamp}"))
            except Exception:
                pass
            CONFIG_WARNING_BN = (
                "desktop_config.json নষ্ট ছিল, তাই default setting "
                "চলছে। নষ্ট ফাইলটার copy রাখা হয়েছে; Settings "
                "থেকে আবার বসিয়ে Save করুন।")
            log("সতর্কতা: " + CONFIG_WARNING_BN)
    # D2: mock_print is a per-run test flag (--mock-print) and is
    # NEVER honoured from the config file. A persisted true (old
    # bug: Settings save wrote it) would make orders "done" with
    # no paper. Ignore it loudly instead.
    global MOCK_WARNING_BN
    if cfg.get("mock_print"):
        MOCK_WARNING_BN = (
            "সতর্কতা: config-এ test (mock) print চালু ছিল — সেটা "
            "বন্ধ করে দেওয়া হয়েছে, এখন আসল print হবে।")
        log(MOCK_WARNING_BN)
    cfg["mock_print"] = False
    # A hand-edited/invalid port must not break the next start.
    try:
        port = int(cfg.get("port") or DEFAULT_PORT)
        cfg["port"] = port if 1024 <= port <= 65535 else DEFAULT_PORT
    except (TypeError, ValueError):
        cfg["port"] = DEFAULT_PORT
    return cfg


def save_desktop_config(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    out = {k: cfg.get(k, DESKTOP_DEFAULTS[k]) for k in DESKTOP_DEFAULTS}
    out["mock_print"] = False   # D2: test mode never persists
    try:
        if DESKTOP_CONFIG.is_file():
            shutil.copyfile(DESKTOP_CONFIG, DESKTOP_CONFIG.with_name(
                DESKTOP_CONFIG.name + ".bak"))
    except Exception:
        pass
    atomic_write_text(DESKTOP_CONFIG,
                      json.dumps(out, ensure_ascii=False, indent=2))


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


PLAIN_SECRET_WARNING_BN = (
    "সতর্কতা: এই computer-এ PIN/key সুরক্ষিতভাবে (DPAPI) save করা "
    "যায়নি, খোলা লেখায় save হয়েছে। এই computer অন্য কেউ ব্যবহার "
    "করলে key চুরি হতে পারে — Windows user account-এ password দিন।")


def save_secrets(secrets: dict) -> bool:
    """Store only non-empty values; empty string deletes that
    secret. Returns True if DPAPI-encrypted. On Windows a
    plaintext fallback sets SECRET_WARNING_BN (never silent)."""
    global SECRET_WARNING_BN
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
        SECRET_WARNING_BN = ""
    elif sys.platform.startswith("win") and current:
        # S8 fail-closed: on Windows never fall back to plaintext
        # PIN/keys. Caller (settings save) reports + rolls back.
        SECRET_WARNING_BN = PLAIN_SECRET_WARNING_BN
        log(SECRET_WARNING_BN)
        raise RuntimeError(
            "PIN/key সুরক্ষিতভাবে (DPAPI) save করা যায়নি, তাই "
            "খোলা লেখায় save করা হয়নি। Windows user account "
            "ঠিক আছে কিনা দেখে আবার চেষ্টা করুন।")
    else:
        payload = {"plain_dev_only": current}
    atomic_write_text(SECRETS_PATH, json.dumps(payload))
    try:
        os.chmod(SECRETS_PATH, 0o600)
    except OSError:
        pass
    return enc is not None


def load_secrets() -> dict:
    global SECRET_WARNING_BN
    if not SECRETS_PATH.is_file():
        return {}
    try:
        payload = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        if "dpapi" in payload:
            raw = _dpapi(base64.b64decode(payload["dpapi"]), protect=False)
            return json.loads(raw.decode("utf-8")) if raw else {}
        plain = dict(payload.get("plain_dev_only") or {})
        if plain and sys.platform.startswith("win"):
            SECRET_WARNING_BN = PLAIN_SECRET_WARNING_BN
        return plain
    except Exception:
        # D6: corrupt secrets must not silently erase PIN/keys.
        name = _backup_broken_file(SECRETS_PATH)
        SECRET_WARNING_BN = (
            "সতর্কতা: PIN/key-এর ফাইল (secrets.json) নষ্ট ছিল, "
            f"copy রাখা হয়েছে ({name or 'copy হয়নি'})। PIN ও "
            "key Settings থেকে আবার বসান।")
        log(SECRET_WARNING_BN)
        return {}


def migrate_plaintext_pins() -> str:
    """Older versions kept plaintext PIN copies in shop_config.json
    / print_agent.json. Move the PIN into protected secrets (if we
    do not already have one) and scrub the plaintext copies."""
    found = ""
    try:
        import shop_config
        raw = {}
        if shop_config.CONFIG_PATH.is_file():
            raw = json.loads(
                shop_config.CONFIG_PATH.read_text(encoding="utf-8"))
        found = str(raw.get("shop_pin") or "").strip()
        if found:
            shop_config.save(shop_config.load())   # save() scrubs PIN
    except Exception:
        pass
    try:
        import print_agent
        if print_agent.CONFIG_PATH.is_file():
            raw = json.loads(
                print_agent.CONFIG_PATH.read_text(encoding="utf-8"))
            pin = str(raw.get("shop_pin") or "").strip()
            if pin:
                found = found or pin
                print_agent.save_config(print_agent.load_config())
    except Exception:
        pass
    # S8: old .bak copies can still hold the plaintext PIN.
    for bak in (HOME / "shop_config.json.bak",
                HOME / "print_agent.json.bak"):
        try:
            if bak.is_file():
                raw_bak = json.loads(bak.read_text(encoding="utf-8"))
                if isinstance(raw_bak, dict) and str(
                        raw_bak.get("shop_pin") or "").strip():
                    raw_bak["shop_pin"] = ""
                    atomic_write_text(bak, json.dumps(
                        raw_bak, ensure_ascii=False, indent=2))
                    log(f"{bak.name} থেকে খোলা PIN মুছে দেওয়া হয়েছে।")
        except Exception:
            pass
    if found and not load_secrets().get("shop_pin") \
            and not os.environ.get("PHOTO_PRINT_SHOP_PIN"):
        try:
            save_secrets({"shop_pin": found})
        except RuntimeError as exc:
            log(str(exc))
            return str(exc)
        log("পুরোনো খোলা-লেখা PIN সুরক্ষিত জায়গায় সরানো হয়েছে।")
        return "PIN সুরক্ষিত জায়গায় সরানো হয়েছে।"
    return ""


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


# ------------------------------------------------ operator model choice
def _operator_model_choice(cfg: dict, kind: str) -> tuple[str, str]:
    """(choice, custom_id) saved for handwriting/voice."""
    if kind == "voice":
        return (str(cfg.get("operator_voice_model") or "").strip(),
                str(cfg.get("operator_voice_custom_model")
                    or "").strip())
    return (str(cfg.get("operator_vision_model") or "").strip(),
            str(cfg.get("operator_vision_custom_model")
                or "").strip())


def selected_operator_model(kind: str = "vision") -> str:
    """Effective OpenRouter model id for the operator tools.

    Saved UI choice wins; "" (never chosen) falls back to the
    OPENROUTER_*_MODEL env var, then the catalog default. Read
    fresh on every call so a UI change applies immediately (and
    the model-bound cost confirmation stops matching).
    """
    import operator_tools
    cfg = load_desktop_config()
    choice, custom = _operator_model_choice(cfg, kind)
    if choice == operator_tools.CUSTOM_MODEL:
        return operator_tools.validate_model_id(custom)
    if choice:
        return operator_tools.validate_model_id(choice)
    env_name = ("OPENROUTER_AUDIO_MODEL" if kind == "voice"
                else "OPENROUTER_VISION_MODEL")
    return (os.environ.get(env_name, "").strip()
            or operator_tools.DEFAULT_MODEL)


def operator_model_settings() -> dict:
    """Catalog + saved choice + effective model, for the UI."""
    import operator_tools
    cfg = load_desktop_config()
    out = {}
    for kind, catalog in (("vision", operator_tools.VISION_MODELS),
                          ("voice", operator_tools.VOICE_MODELS)):
        choice, custom = _operator_model_choice(cfg, kind)
        try:
            effective = selected_operator_model(kind)
        except Exception:
            effective = operator_tools.DEFAULT_MODEL
        out[kind] = {
            "models": [dict(m) for m in catalog],
            "choice": choice or effective,
            "custom_model": custom,
            "effective_model": effective,
            "effective_label": operator_tools.model_label(
                effective, catalog),
        }
    return out


def image_model_settings() -> dict:
    """Image-edit catalog + effective model, for Settings UI.

    The choice itself is saved through the existing
    ``openrouter_model`` secret/env (OPENROUTER_IMAGE_MODEL), so
    estimate/cap/background behaviour is untouched; this only
    tells the operator which model will edit the photo.
    """
    import openrouter_edit
    effective = (os.environ.get("OPENROUTER_IMAGE_MODEL", "")
                 .strip() or openrouter_edit.DEFAULT_MODEL)
    return {"models": [dict(m)
                       for m in openrouter_edit.IMAGE_MODELS],
            "effective_model": effective,
            "effective_label":
                openrouter_edit.image_model_label(effective)}


def validate_operator_models(data: dict) -> tuple[dict, str]:
    """Validate model fields from a save payload.

    Returns (config updates, Bangla error). Only fields present in
    ``data`` are returned; a custom choice needs a valid custom id,
    a catalog choice must be in the catalog (or a valid id, so a
    future model can be saved from Settings too).
    """
    import operator_tools
    updates = {}
    for kind, catalog in (("vision", operator_tools.VISION_MODELS),
                          ("voice", operator_tools.VOICE_MODELS)):
        choice_key = f"operator_{kind}_model"
        custom_key = f"operator_{kind}_custom_model"
        if choice_key not in data and custom_key not in data:
            continue
        cfg = load_desktop_config()
        old_choice, old_custom = _operator_model_choice(cfg, kind)
        choice = str(data.get(choice_key, old_choice)
                     or "").strip()
        custom = str(data.get(custom_key, old_custom)
                     or "").strip()
        label = ("হাতে লেখার" if kind == "vision"
                 else "বলে লেখার")
        try:
            if choice == operator_tools.CUSTOM_MODEL:
                custom = operator_tools.validate_model_id(custom)
            elif choice:
                choice = operator_tools.validate_model_id(choice)
            if custom:
                custom = operator_tools.validate_model_id(custom)
        except operator_tools.OperatorError as exc:
            return {}, f"{label} model: {exc}"
        updates[choice_key] = choice
        updates[custom_key] = custom
    return updates, ""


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
def autostart_command() -> str:
    """D1: ALWAYS quoted — the installer puts the exe under
    C:\\Program Files\\... (space in path); an unquoted Run
    entry simply never starts."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" "{Path(__file__).resolve()}"'


def set_autostart(enabled: bool, command: str | None = None) -> str:
    """Start with Windows (HKCU Run) / Linux (.desktop). Returns
    what was done, for the settings screen to show."""
    exe = command or autostart_command()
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
        return ("Computer চালু হলেই app চালু হবে"
                if enabled else "Autostart বন্ধ করা হয়েছে")
    autostart_dir = Path.home() / ".config" / "autostart"
    entry = autostart_dir / f"{APP_NAME}.desktop"
    if enabled:
        autostart_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            entry,
            "[Desktop Entry]\nType=Application\n"
            f"Name={APP_NAME}\nExec={exe}\nX-GNOME-Autostart-enabled=true\n")
    elif entry.is_file():
        entry.unlink()
    return ("Computer চালু হলেই app চালু হবে"
            if enabled else "Autostart বন্ধ করা হয়েছে")


def heal_autostart() -> str:
    """Folder moved / exe renamed: if autostart is on in config,
    rewrite the registry/.desktop entry with the CURRENT exe path
    so Windows still starts the app after a move."""
    try:
        cfg = load_desktop_config()
        if cfg.get("autostart"):
            note = set_autostart(True)
            log(f"Autostart যাচাই/ঠিক করা হয়েছে: {note}")
            return note
    except Exception as exc:  # noqa: BLE001
        log(f"Autostart ঠিক করা যায়নি: {exc}")
    return ""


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
        self.agent_busy = False   # a print run is in progress (D9)
        self._threads: list[threading.Thread] = []

    def start_server(self) -> None:
        import server as srv
        srv.PREVIEWS.mkdir(parents=True, exist_ok=True)
        srv.AI_REQUESTS.mkdir(parents=True, exist_ok=True)
        srv.QUEUE.mkdir(parents=True, exist_ok=True)
        # S8: LAN toggle. Off = loopback only (cloud mode); the
        # customer page + queue PIN are then unreachable from the
        # shop WiFi. On = phones on shop WiFi can open the page.
        bind = "0.0.0.0" if self.cfg.get("lan_enabled", True) \
            else "127.0.0.1"
        self.httpd = srv.ThreadingHTTPServer((bind, self.port),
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
        # D12: desktop config is the ONLY printer truth. Clearing
        # it in Settings must stop printing, not resurrect the
        # old print_agent.json printer.
        cfg["printer"] = self.cfg.get("printer") or ""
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
                        self.agent_busy = True
                        try:
                            print_agent.process_once(
                                cfg, mock=bool(self.cfg.get("mock_print")))
                        finally:
                            self.agent_busy = False
                        status = print_agent.agent_status()
                        self.agent_status = (
                            status.get("status_bn")
                            or f"চলছে: {cfg.get('printer')}")
                        if status.get("last_error_bn"):
                            self.agent_status = status["last_error_bn"]
                    except Exception as exc:  # noqa: BLE001
                        self.agent_status = f"সমস্যা: {exc}"
                        log(f"Print agent সমস্যা: {exc}")
                self.agent_stop.wait(5)
        t = threading.Thread(target=loop, daemon=True, name="print-agent")
        t.start()
        self._threads.append(t)

    def start(self) -> None:
        migrate_plaintext_pins()
        apply_secrets_to_env()
        self.start_server()
        self.start_agent()
        log(self.start_cloud())

    @property
    def cloud_status(self) -> str:
        if self.cloud_sync is not None:
            return self.cloud_sync.status
        cfg = load_desktop_config()
        if cfg.get("cloud_url") and cfg.get("cloud_shop_id"):
            return ("cloud বন্ধ: pairing token বসানো নেই "
                    "(Settings থেকে বসান)")
        return "cloud বন্ধ (শুধু দোকানের WiFi)"

    def start_cloud(self) -> str:
        cfg = load_desktop_config()
        token = os.environ.get("PHOTO_PRINT_CLOUD_TOKEN", "").strip()
        if cfg.get("cloud_url") and cfg.get("cloud_shop_id") and token:
            from cloud_sync import CloudSync
            self.cloud_sync = CloudSync(
                cfg["cloud_url"], cfg["cloud_shop_id"], token,
                f"http://127.0.0.1:{self.port}",
                HOME / "cloud_sync_state.json")
            self.cloud_sync.start()
            return f"Cloud sync চালু: {cfg['cloud_shop_id']}"
        self.cloud_sync = None
        return self.cloud_status

    def restart_cloud(self) -> str:
        """Settings saved new cloud URL/shop/token: stop the old
        sync and start a fresh one NOW, so the poster QR and the
        order connection always point at the same shop (no app
        restart needed, no silent lost orders)."""
        if self.cloud_sync is not None:
            try:
                self.cloud_sync.stop()
            except Exception:
                pass
            self.cloud_sync = None
        note = self.start_cloud()
        log(f"Cloud sync আবার চালু করা হয়েছে: {note}")
        return note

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
        **poster_args(cfg))


def poster_args(shop: dict) -> dict:
    """D8: ONE argument set for poster preview AND final poster,
    so the preview can never differ from the printed poster
    (doc prices were missing from the preview before)."""
    import shop_config
    return {"prices": shop["prices_taka"] or None,
            "ai_price": shop_config.ai_price(shop) or None,
            "doc_prices": {"bw": shop.get("doc_bw_price_taka"),
                           "colour": shop.get("doc_colour_price_taka")}}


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


# ------------------------------------------------------------- preflight
def _win_reg_value(hive, path, name):
    try:
        import winreg
        key = winreg.OpenKey(hive, path)
        try:
            return winreg.QueryValueEx(key, name)[0]
        finally:
            winreg.CloseKey(key)
    except Exception:
        return None


def _check_webview2() -> tuple[bool, str]:
    if not sys.platform.startswith("win"):
        return True, "WebView2: Windows-এর জন্য (এখানে লাগে না)"
    try:
        import winreg
        guid = r"{F3017226-FE2C-4295-8BDF-00C3A9A7E4C5}"
        for hive, root in (
                (winreg.HKEY_LOCAL_MACHINE,
                 r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"),
                (winreg.HKEY_LOCAL_MACHINE,
                 r"SOFTWARE\Microsoft\EdgeUpdate\Clients"),
                (winreg.HKEY_CURRENT_USER,
                 r"SOFTWARE\Microsoft\EdgeUpdate\Clients")):
            pv = _win_reg_value(hive, root + "\\" + guid, "pv")
            if pv and str(pv) not in ("0.0.0.0", ""):
                return True, f"WebView2 আছে ({pv})"
    except Exception:
        pass
    for root in (os.environ.get("ProgramFiles(x86)", ""),
                 os.environ.get("ProgramFiles", "")):
        if root and (Path(root) / "Microsoft" / "EdgeWebView"
                     / "Application").is_dir():
            return True, "WebView2 আছে"
    return False, ("WebView2 Runtime নেই — app-এর window খুলবে না। "
                   "Microsoft-এর site থেকে 'WebView2 Runtime' "
                   "বসিয়ে আবার চালু করুন।")


def _check_vcpp() -> tuple[bool, str]:
    if not sys.platform.startswith("win"):
        return True, "VC++ Runtime: Windows-এর জন্য (এখানে লাগে না)"
    try:
        import winreg
        for path in (r"SOFTWARE\Microsoft\VisualStudio\14.0\VC"
                     r"\Runtimes\x64",
                     r"SOFTWARE\WOW6432Node\Microsoft\VisualStudio"
                     r"\14.0\VC\Runtimes\x64"):
            if _win_reg_value(winreg.HKEY_LOCAL_MACHINE, path,
                              "Installed") == 1:
                return True, "VC++ Runtime আছে"
    except Exception:
        pass
    windir = os.environ.get("WINDIR", r"C:\Windows")
    if (Path(windir) / "System32" / "vcruntime140.dll").is_file():
        return True, "VC++ Runtime আছে"
    return False, ("VC++ Runtime নেই — app চালু নাও হতে পারে। "
                   "Microsoft-এর 'Visual C++ Redistributable "
                   "(x64)' বসিয়ে আবার চালু করুন।")


def _check_word() -> tuple[bool, str]:
    if not sys.platform.startswith("win"):
        return True, "Microsoft Word: Windows-এর জন্য (এখানে লাগে না)"
    try:
        import winreg
        if _win_reg_value(winreg.HKEY_CLASSES_ROOT,
                          r"Word.Application\CLSID", ""):
            return True, "Microsoft Word আছে"
    except Exception:
        pass
    for root in (os.environ.get("ProgramFiles", ""),
                 os.environ.get("ProgramFiles(x86)", "")):
        if root and list(Path(root).glob(
                "Microsoft Office/root/Office*/WINWORD.EXE")):
            return True, "Microsoft Word আছে"
    return False, ("Microsoft Word নেই — Word ফাইল print হবে না "
                   "(PDF/ছবি হবে)। Word বসানো বাধ্যতামূলক।")


def _check_port(port: int) -> tuple[bool, str]:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
        return True, f"Port {port} ফাঁকা আছে"
    except OSError:
        return False, (f"Port {port} অন্য কিছু ব্যবহার করছে — app "
                       "চালু হবে না। অন্য app বন্ধ করুন, বা Settings "
                       "থেকে port বদলে app আবার চালু করুন।")
    finally:
        probe.close()


def preflight_checks(port: int | None = None,
                     check_port: bool = True) -> list[dict]:
    """Startup checks shown in Bangla: WebView2, VC++, Word,
    SumatraPDF, printer, port, secret protection. critical=True
    means the app cannot really run until it is fixed."""
    cfg = load_desktop_config()
    port = int(port or cfg.get("port") or DEFAULT_PORT)
    checks = []

    def add(name, ok, bn, critical=False):
        checks.append({"name": name, "ok": bool(ok), "bn": bn,
                       "critical": critical})

    ok, bn = _check_webview2()
    add("webview2", ok, bn, critical=True)
    ok, bn = _check_vcpp()
    add("vcpp", ok, bn)
    ok, bn = _check_word()
    add("word", ok, bn)
    try:
        import print_agent
        sumatra = print_agent.find_tool(
            print_agent.load_config(), "sumatra_path",
            ["SumatraPDF.exe", "SumatraPDF", "sumatrapdf"])
        add("sumatra", bool(sumatra),
            f"SumatraPDF আছে ({sumatra})" if sumatra else
            "SumatraPDF নেই — ঠিক মাপে print নাও হতে পারে। "
            "SumatraPDF.exe ফাইলটা PhotoPrintQR.exe-র একই "
            "folder-এ রাখুন।")
        printers = print_agent.list_printers()
        saved = cfg.get("printer") or ""
        if saved and saved in printers:
            add("printer", True, f"Printer ঠিক আছে: {saved}")
        elif saved:
            add("printer", False,
                f"Save করা printer '{saved}' এখন পাওয়া যাচ্ছে না "
                "— printer চালু আছে কিনা দেখুন, বা Settings থেকে "
                "আবার বাছুন।")
        elif printers:
            add("printer", False,
                "Printer বাছাই করা হয়নি — Settings থেকে বাছুন।")
        else:
            add("printer", False,
                "এই computer-এ printer বসানো নেই — Windows "
                "Settings থেকে printer যোগ করুন।")
    except Exception as exc:  # noqa: BLE001
        add("printer", False, f"Printer যাচাই করা যায়নি: {exc}")
    if check_port:
        ok, bn = _check_port(port)
        add("port", ok, bn, critical=True)
    load_secrets()
    if SECRET_WARNING_BN:
        add("secrets", False, SECRET_WARNING_BN)
    else:
        add("secrets", True, "PIN/key সুরক্ষিতভাবে save আছে")
    for warning in (CONFIG_WARNING_BN,):
        if warning:
            add("config", False, warning)
    try:
        import shop_config
        if shop_config.CONFIG_WARNING_BN:
            add("shop_config", False, shop_config.CONFIG_WARNING_BN)
    except Exception:
        pass
    return checks


def preflight_warnings_bn(checks: list[dict]) -> list[str]:
    return [c["bn"] for c in checks if not c["ok"]]


def show_message_bn(title: str, text: str) -> None:
    """Operator-visible message even with no console/window."""
    log(f"{title}: {text}")
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)
            return
        except Exception:
            pass
    print(f"{title}\n{text}")


# ------------------------------------------------------------ validation
def validate_cloud_url(url: str) -> str:
    """'' if OK, else Bangla error. The pairing token must never
    travel over plain http (localhost dev excepted)."""
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.username or parsed.password or parsed.query \
            or parsed.fragment or parsed.path not in ("", "/"):
        return ("Cloud URL-এ শুধু ঠিকানা বসান (যেমন "
                "https://example.onrender.com) — পেছনে /path, "
                "? বা # থাকবে না।")
    if parsed.scheme == "https" and parsed.netloc:
        return ""
    if parsed.scheme == "http" and parsed.hostname in (
            "127.0.0.1", "localhost"):
        return ""
    return ("Cloud URL https:// দিয়ে শুরু হতে হবে (token নিরাপদে "
            "যাওয়ার জন্য)। ঠিক URL বসান।")


def validate_shop_id(shop_id: str) -> str:
    """'' if OK. Shop ID goes into the poster QR URL path."""
    shop_id = (shop_id or "").strip()
    if not shop_id:
        return ""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", shop_id):
        return ""
    return ("Cloud shop ID-তে শুধু ইংরেজি অক্ষর, সংখ্যা, - আর _ "
            "থাকবে (সর্বোচ্চ ৬৪ অক্ষর)।")


def _validate_number(value, label: str, minimum=0.0,
                     maximum=None) -> tuple[float | None, str]:
    if value is None or value == "":
        return None, ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, f"{label}: সংখ্যা বসান।"
    if number != number or number in (float("inf"), float("-inf")):
        return None, f"{label}: ঠিক সংখ্যা বসান।"
    if number < minimum:
        return None, f"{label}: {minimum:g}-এর কম হবে না।"
    if maximum is not None and number > maximum:
        return None, f"{label}: {maximum:g}-এর বেশি হবে না।"
    return number, ""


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
# Sprint 4 design tokens: same green/system as the customer page
# and queue (Hind Siliguri first if installed, Bengali fallbacks).
DESIGN_CSS = """
:root{--green:#166534;--green-dark:#14532d;--bg:#f4f8f5;--card:#fff;
--ink:#1c2a1e;--muted:#5b6b5e;--line:#d7e2d9;--red:#b91c1c;
--red-bg:#fef2f2;--radius:10px}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);background:var(--bg);
font-family:"Hind Siliguri","Noto Sans Bengali","Nirmala UI",sans-serif}
button{background:var(--green);color:#fff;border:0;border-radius:8px;
padding:11px 22px;font-size:15px;cursor:pointer;font-family:inherit;
min-height:44px}
button:disabled{opacity:.55;cursor:wait}
button.alt{background:#fff;color:var(--green);
border:2px solid var(--green)}
input,select{width:100%;padding:10px;font-size:15px;
border:1px solid #b9c8bc;border-radius:8px;font-family:inherit;
background:#fff;color:var(--ink)}
input:disabled,select:disabled{background:#eef2ee;color:var(--muted)}
label{display:block;margin:14px 0 4px;font-weight:600}
small{color:var(--muted)}
fieldset{border:1px solid var(--line);border-radius:var(--radius);
margin:18px 0;padding:6px 16px 16px;background:var(--card)}
legend{font-weight:700;color:var(--green-dark);padding:0 6px}
.check{display:flex;gap:10px;align-items:center;margin-top:10px;
font-weight:400;min-height:44px;cursor:pointer}
.check input{width:22px;height:22px;flex:none;cursor:pointer}
.row{display:flex;gap:10px;align-items:end}
.row>div{flex:1}
#loading{padding:14px;background:#eef6f0;color:var(--green-dark);
font-weight:600;text-align:center}
"""

BRIDGE_JS = """
function ready(cb){
 if(window.pywebview&&pywebview.api){cb();return;}
 let done=false;
 window.addEventListener('pywebviewready',()=>{if(!done){done=true;cb();}},{once:true});
 setTimeout(()=>{if(!done&&window.pywebview&&pywebview.api){done=true;cb();}
  else if(!done){done=true;showErr('App-এর ভেতরের যোগাযোগ তৈরি হয়নি। '+
   'নিচের আবার চেষ্টা বাটন চাপুন, না হলে app বন্ধ করে আবার খুলুন।');}},8000);}
// D10: a bridge call must never hang forever (blank page). Default
// 30s timeout -> visible Bangla error + rejected promise (retry).
function apiCallT(ms,name,...args){
 return new Promise((resolve,reject)=>{
  let settled=false;
  const timer=setTimeout(()=>{if(!settled){settled=true;
   showErr('সাড়া পেতে দেরি হচ্ছে ('+name+')। আবার চেষ্টা করুন, '+
    'না হলে app বন্ধ করে আবার খুলুন।');
   reject(new Error('timeout'));}},ms);
  ready(()=>{try{pywebview.api[name](...args)
   .then(r=>{if(!settled){settled=true;clearTimeout(timer);resolve(r);}})
   .catch(e=>{if(!settled){settled=true;clearTimeout(timer);
    showErr('সমস্যা হয়েছে: '+e);reject(e);}});}
   catch(e){if(!settled){settled=true;clearTimeout(timer);
    showErr('সমস্যা হয়েছে: '+e);reject(e);}}});});}
function apiCall(name,...args){return apiCallT(30000,name,...args);}
// D9: disable a button while its action runs (double-click guard).
function busy(btn,promise){if(btn)btn.disabled=true;
 return promise.finally(()=>{if(btn)btn.disabled=false;});}
// D10: printer names go through DOM textContent only.
function fillPrinterOptions(sel,printers,details,saved,emptyText){
 sel.textContent='';
 const first=document.createElement('option');
 first.value='';first.textContent=emptyText;sel.appendChild(first);
 (printers||[]).forEach(name=>{const d=(details||{})[name]||{};
  const o=document.createElement('option');o.value=name;
  o.textContent=name+(d.default?' (Windows default)':'')+
   (d.saved_missing?' (save করা, এখন পাওয়া যাচ্ছে না)':'');
  if(name===saved)o.selected=true;sel.appendChild(o);});}
"""

SHELL_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<title>FormPilot AI — অপারেটর প্যানেল</title>
<style>""" + DESIGN_CSS + """
body{display:flex;flex-direction:column;height:100vh}
/* Sprint 4: no duplicate big header here — the panel iframe has
   its own title; this bar only carries logo, address, actions. */
header{background:var(--green);color:#fff;padding:6px 14px;
display:flex;gap:10px;align-items:center}
header img{width:30px;height:30px;border-radius:8px;background:#eef4ff;object-fit:contain}
header span{opacity:.9;font-size:13px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}
header button{margin-left:auto;background:#fff;color:var(--green);
min-height:38px;padding:6px 14px;font-size:14px}
header button+button{margin-left:0}
iframe{flex:1;border:0;width:100%}
#statusbar{background:#eef6f0;color:var(--green-dark);
padding:6px 14px;font-size:13px;white-space:pre-wrap}
#mockbar{display:none;background:var(--red);color:#fff;
padding:8px 14px;font-weight:700;font-size:15px;text-align:center}
#err{display:none;margin:18px auto;max-width:560px;
background:var(--red-bg);border:1px solid #fca5a5;
border-radius:10px;padding:16px;color:#7f1d1d}
#err button{margin-top:10px}</style></head><body>
<header><img id="logo" alt=""><span id="addr"></span>
<button onclick="openTools(this)">হাতে লেখা / বলে লিখুন</button>
<button onclick="apiCall('open_qr')">QR পোস্টার</button>
<button onclick="apiCall('open_settings')">সেটিংস</button></header>
<div id="mockbar"></div>
<div id="statusbar"></div>
<div id="loading">প্যানেল লোড হচ্ছে…</div>
<div id="err"><div id="errtext"></div>
<button onclick="load()">আবার চেষ্টা করুন</button></div>
<iframe id="panel"></iframe>
<script>
""" + BRIDGE_JS + """
function showErr(t){errtext.textContent=t;err.style.display='block';
 loading.style.display='none';}
let panelLoaded=false;
panel.addEventListener('load',()=>{panelLoaded=true;
 loading.style.display='none';});
function statusText(i){const ai=i.ai_today||{};
 let s='প্রিন্ট: '+(i.agent_status||'')+' · ক্লাউড: '+
  (i.cloud_status||'')+' · AI আজ: '+(ai.calls||0)+'/'+
  (ai.cap??'')+'টা, খরচ '+(ai.cost_usd||0)+' ডলার / '+
  (ai.budget_usd??'')+' ডলার'+(i.version?' · সংস্করণ '+i.version:'');
 if(i.warnings&&i.warnings.length)s+='\\n⚠ '+i.warnings.join('\\n⚠ ');
 return s;}
function applyInfo(i,first){
 addr.textContent='ক্রেতার ঠিকানা: '+i.customer_url;
 if(i.logo)logo.src=i.logo;
 if(i.mock_print){mockbar.style.display='block';
  mockbar.textContent='সতর্কতা: TEST (mock) print চালু আছে — '+
   'কাগজে print হবে না! আসল print-এর জন্য app বন্ধ করে '+
   '--mock-print ছাড়া আবার খুলুন।';}
 else mockbar.style.display='none';
 statusbar.textContent=statusText(i);
 if(first){panelLoaded=false;loading.style.display='block';
  panel.src=i.panel_url;
  setTimeout(()=>{if(!panelLoaded)showErr(
   'প্যানেল লোড হয়নি। আবার চেষ্টা করুন, না হলে app বন্ধ করে '+
   'আবার খুলুন।');},20000);}}
function load(){err.style.display='none';
 apiCall('info').then(i=>applyInfo(i,true));}
// Operator-only tools: PIN gate lives in Api.open_operator_tools;
// a Bangla refusal (e.g. no PIN set yet) is shown, never silent.
function openTools(btn){busy(btn,
 apiCall('open_operator_tools').then(r=>{
  if(r&&r.ok===false)showErr(r.error_bn||'টুল খোলা যাচ্ছে না।');
  else err.style.display='none';}));}
load();setInterval(()=>{apiCall('info')
 .then(i=>applyInfo(i,false)).catch(()=>{});},15000);
</script></body></html>"""

SETTINGS_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>""" + DESIGN_CSS + """
.wrap{max-width:720px;margin:0 auto;padding:22px 22px 110px;
background:#fff;min-height:100vh}
.head{display:flex;align-items:center;gap:12px}
.head img{width:46px;height:46px;border-radius:12px;background:#eef4ff;object-fit:contain}
.head h2{margin:0;color:var(--green-dark)}
#savebar{position:sticky;bottom:0;background:#fff;
border-top:2px solid var(--line);padding:12px 0 4px;
display:flex;gap:14px;align-items:center}
#msg{font-weight:600;white-space:pre-wrap;flex:1}
#warnings{color:var(--red);white-space:pre-wrap;font-weight:600}
.testrow{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
#test_msg{font-weight:600;white-space:pre-wrap;margin-top:8px}
</style></head><body>
<div class="wrap">
<div class="head"><img id="logo" alt=""><h2>FormPilot AI — সেটিংস</h2></div>
<div id="loading">সেটিংস লোড হচ্ছে…</div>
<fieldset><legend>দোকান ও PIN</legend>
<label>দোকানের নাম</label><input id="shop_name">
<label>দোকানের PIN (AI অনুমোদন ও সেটিংসের জন্য)</label>
<input id="shop_pin" type="password" placeholder="PIN বসান">
<label>নতুন PIN আবার লিখুন (ভুল এড়াতে)</label>
<input id="shop_pin_confirm" type="password"
 placeholder="নতুন PIN বসালেই শুধু লাগবে">
<label class="check"><input type="checkbox" id="clear_shop_pin">
<span>PIN মুছে ফেলুন (সতর্কতা: তাহলে সেটিংস ও AI অনুমোদন
যে কেউ খুলতে পারবে)</span></label>
</fieldset>
<fieldset><legend>দাম (টাকা)</legend>
<div class="row">
<div><label>৪টা ছবি</label><input id="price_4" type="number"></div>
<div><label>৮টা ছবি</label><input id="price_8" type="number"></div>
<div><label>১২টা ছবি</label><input id="price_12" type="number"></div></div>
<div class="row">
<div><label>১৬টা ছবি</label><input id="price_16" type="number"></div>
<div><label>২০টা ছবি</label><input id="price_20" type="number"></div>
<div><label>২৪টা ছবি</label><input id="price_24" type="number"></div></div>
<small>কোনো সংখ্যার দাম 0 বসালে সেই সংখ্যাটা ক্রেতাকে দেখানো হবে না।
সবগুলো 0 করা যাবে না। দাম পুরো টাকায় বসান।</small>
<label>AI এডিট নিলে বাড়তি টাকা</label>
<input id="ai_edit_price" type="number">
<label>ডকুমেন্ট সাদা-কালো পৃষ্ঠাপ্রতি টাকা</label>
<input id="doc_bw_price" type="number">
<label>ডকুমেন্ট রঙিন পৃষ্ঠাপ্রতি টাকা</label>
<input id="doc_colour_price" type="number">
</fieldset>
<fieldset><legend>প্রিন্টার</legend>
<label>কোন প্রিন্টারে print হবে?</label><select id="printer"></select>
<small id="printer_note"></small>
<div class="testrow">
<button type="button" class="alt" id="test_print_btn"
 onclick="testPrint(this)">পরীক্ষামূলক print (৩৮×৪৮ মিমি মাপ)</button>
</div><div id="test_msg"></div>
</fieldset>
<fieldset><legend>AI এডিট</legend>
<label>AI provider</label><select id="ai_provider"
 onchange="providerFields()">
<option value="">AI বন্ধ (কোনো AI এডিট হবে না)</option>
<option value="openai">OpenAI (আমার OpenAI key আছে)</option>
<option value="openrouter">OpenRouter</option></select>
<div id="openai_fields">
<label>OpenAI API key (এখানে paste করুন)</label>
<input id="openai_key" type="password" placeholder="key বসান">
<label class="check"><input type="checkbox" id="clear_openai_key">
<span>OpenAI key মুছে ফেলুন</span></label>
<label>OpenAI model (ফাঁকা = gpt-image-1)</label>
<input id="openai_model"></div>
<div id="openrouter_fields">
<label>OpenRouter key</label>
<input id="openrouter_key" type="password" placeholder="key বসান">
<label class="check"><input type="checkbox"
 id="clear_openrouter_key">
<span>OpenRouter key মুছে ফেলুন</span></label>
<label>ছবি এডিটের model (OpenRouter)</label>
<select id="openrouter_model"
 onchange="imageModelChoice()"></select>
<input id="openrouter_model_custom"
 style="display:none;margin-top:6px"
 placeholder="নিজের model id, যেমন vendor/model">
<small id="openrouter_model_note"></small></div>
<label>AI দৈনিক সীমা — সর্বোচ্চ কয়টা AI edit (0 = AI বন্ধ)</label>
<input id="ai_daily_cap" type="number">
<label>AI দৈনিক বাজেট — সর্বোচ্চ খরচ ডলারে (0 = AI বন্ধ)</label>
<input id="ai_daily_budget" type="number">
<small id="ai_today"></small>
<div class="testrow">
<button type="button" class="alt" onclick="testAi(this)">
AI key পরীক্ষা করুন</button></div>
</fieldset>
<fieldset><legend>হাতে লেখা / বলে লিখুন — AI model</legend>
<small>OpenRouter key উপরে বসানো থাকতে হবে। Model বদলে
Save করলে পরের খরচের হিসাব নতুন model ধরেই হবে।</small>
<label>হাতে লেখা পড়ার model</label>
<select id="operator_vision_model"
 onchange="operatorModelChoice('vision')"></select>
<input id="operator_vision_custom_model"
 style="display:none;margin-top:6px"
 placeholder="নিজের model id, যেমন vendor/model">
<small id="operator_vision_note"></small>
<label>বলে লেখার (voice) model</label>
<select id="operator_voice_model"
 onchange="operatorModelChoice('voice')"></select>
<input id="operator_voice_custom_model"
 style="display:none;margin-top:6px"
 placeholder="নিজের model id, যেমন vendor/model">
<small id="operator_voice_note"></small>
</fieldset>
<fieldset><legend>ক্লাউড (ক্রেতা নিজের internet-এ scan করবে)</legend>
<label>Cloud URL (ফাঁকা = শুধু দোকানের WiFi)</label>
<input id="cloud_url" placeholder="https://...">
<label>Cloud shop ID</label><input id="cloud_shop_id">
<label>Cloud pairing token</label>
<input id="cloud_token" type="password" placeholder="token বসান">
<label class="check"><input type="checkbox" id="clear_cloud_token">
<span>Pairing token মুছে ফেলুন</span></label>
<div class="testrow">
<button type="button" class="alt" onclick="testCloud(this)">
ক্লাউড সংযোগ পরীক্ষা করুন</button></div>
</fieldset>
<fieldset><legend>উন্নত</legend>
<label>Port</label><input id="port" type="number">
<small>Port বদলালে app আবার চালু করতে হবে, আর আগের ছাপা
পোস্টারের QR পুরনো port-এ যাবে — নতুন পোস্টার ছাপতে হবে।</small>
<label class="check"><input type="checkbox" id="lan_enabled">
<span>দোকানের WiFi (LAN) থেকে ক্রেতার page খুলবে</span></label>
<small>সতর্কতা: LAN চালু থাকলে একই WiFi-র সবাই ক্রেতার page
খুলতে পারবে, আর operator PIN LAN-এ খোলা (plain HTTP) যাবে।
ক্লাউড ব্যবহার করলে LAN বন্ধ রাখাই নিরাপদ। বদলালে app আবার
চালু করতে হবে।</small>
<label class="check"><input type="checkbox" id="autostart">
<span>Computer চালু হলেই app চালু হবে</span></label>
<label class="check"><input type="checkbox" id="minimize_to_tray">
<span>Close চাপলে tray-তে যাবে (বন্ধ হবে না)</span></label>
</fieldset>
<small>তারকা (••••) দেখালে বোঝায় আগেরটা save আছে; ওভাবেই Save
করলে আগেরটাই থাকবে। নতুন লিখলে নতুনটা বসবে, মুছতে চাইলে
"মুছে ফেলুন"-এ টিক দিন।</small><br>
<small id="secret_state"></small>
<div id="warnings"></div>
<div id="savebar"><div id="msg" aria-live="polite"></div>
<button id="save_btn" onclick="save(this)">সেভ করুন</button></div>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.style.color='#b91c1c';msg.textContent=t;
 loading.style.display='none';}
const MASK='••••••••';
let printerListOk=false,loaded=false;
let operatorModels=null;
function fillOperatorModel(kind){
 const info=operatorModels&&operatorModels[kind];
 if(!info)return;
 const sel=document.getElementById('operator_'+kind+'_model');
 const custom=document.getElementById(
  'operator_'+kind+'_custom_model');
 const note=document.getElementById('operator_'+kind+'_note');
 sel.textContent='';
 (info.models||[]).forEach(m=>{
  const o=document.createElement('option');
  o.value=m.id;o.textContent=m.label+' — '+m.id;
  sel.appendChild(o);});
 const co=document.createElement('option');
 co.value='custom';
 co.textContent='নিজের model (custom id লিখুন)';
 sel.appendChild(co);
 sel.value=info.choice||info.effective_model;
 if(![...sel.options].some(o=>o.value===sel.value)){
  sel.value='custom';
  custom.value=info.choice||info.effective_model||'';
 }else custom.value=info.custom_model||'';
 custom.style.display=sel.value==='custom'?'block':'none';
 const chosen=(info.models||[]).find(m=>m.id===sel.value);
 note.textContent=(chosen?(chosen.note||'')+' · ':'')+
  'এখন চলছে: '+info.effective_label+' ('+
  info.effective_model+')';}
let imageModels=null;
function fillImageModel(saved){
 const sel=document.getElementById('openrouter_model');
 const custom=document.getElementById(
  'openrouter_model_custom');
 const note=document.getElementById(
  'openrouter_model_note');
 sel.textContent='';
 const models=(imageModels&&imageModels.models)||[];
 models.forEach(m=>{
  const o=document.createElement('option');
  o.value=m.id;o.textContent=m.label+' — '+m.id;
  sel.appendChild(o);});
 const co=document.createElement('option');
 co.value='custom';
 co.textContent='নিজের model (custom id লিখুন)';
 sel.appendChild(co);
 const effective=(imageModels&&
  imageModels.effective_model)||'';
 sel.value=saved||effective;
 if(![...sel.options].some(o=>o.value===sel.value)){
  sel.value='custom';custom.value=saved||effective||'';
 }else custom.value='';
 custom.style.display=sel.value==='custom'?'block':'none';
 const chosen=models.find(m=>m.id===sel.value);
 note.textContent=(chosen?(chosen.note||'')+' · ':'')+
  'এখন ছবি এডিট হবে: '+
  ((imageModels&&imageModels.effective_label)||effective)+
  ' ('+effective+')। অনুমোদনের অনুরোধেও এই model-এর '+
  'নাম দেখাবে।';}
function imageModelChoice(){
 const sel=document.getElementById('openrouter_model');
 const custom=document.getElementById(
  'openrouter_model_custom');
 custom.style.display=sel.value==='custom'?'block':'none';}
function operatorModelChoice(kind){
 const sel=document.getElementById('operator_'+kind+'_model');
 const custom=document.getElementById(
  'operator_'+kind+'_custom_model');
 custom.style.display=sel.value==='custom'?'block':'none';}
function providerFields(){
 openai_fields.style.display=
  ai_provider.value==='openai'?'block':'none';
 openrouter_fields.style.display=
  ai_provider.value==='openrouter'?'block':'none';}
function setEnabled(on){
 document.querySelectorAll('input,select,button')
  .forEach(el=>{el.disabled=!on;});}
function fillPrinters(s){
 const sel=document.getElementById('printer');
 printerListOk=false;
 if(s.printer_error){
  fillPrinterOptions(sel,[],{},'','printer তালিকা পড়া যায়নি');
  printer_note.textContent='সমস্যা: '+s.printer_error+
   (s.printer?' Save করা printer ('+s.printer+') আগেরটাই থাকবে।':'');
  return;}
 if(!s.printers||!s.printers.length){
  fillPrinterOptions(sel,[],{},'',
   'এই computer-এ printer বসানো নেই');
  printer_note.textContent='Windows Settings > Bluetooth and '+
   'devices > Printers and scanners থেকে printer যোগ করে app '+
   'আবার খুলুন।'+(s.printer?' Save করা printer ('+s.printer+
   ') আগেরটাই থাকবে।':'');return;}
 printerListOk=true;
 const details={};(s.printer_details||[]).forEach(p=>details[p.name]=p);
 printer_note.textContent=
  'PDF/XPS-এর মতো virtual printer তালিকায় দেখানো হয় না।';
 fillPrinterOptions(sel,s.printers,details,s.printer,
  '— printer বাছুন —');}
function load(){setEnabled(false);
 loading.style.display='block';
 apiCall('get_settings').then(s=>{
  loading.style.display='none';
  if(s.locked){showErr(s.error_bn||'আগে PIN দিয়ে সেটিংস খুলুন।');
   return;}
  if(s.logo)logo.src=s.logo;
  shop_name.value=s.shop_name||'';port.value=s.port;
  autostart.checked=!!s.autostart;
  minimize_to_tray.checked=!!s.minimize_to_tray;
  lan_enabled.checked=s.lan_enabled!==false;
  imageModels=s.image_models||null;
  fillImageModel(s.openrouter_model||'');
  operatorModels=s.operator_models||null;
  fillOperatorModel('vision');fillOperatorModel('voice');
  openai_model.value=s.openai_model||'';
  ai_provider.value=s.ai_provider||'';
  providerFields();
  cloud_url.value=s.cloud_url||'';
  cloud_shop_id.value=s.cloud_shop_id||'';
  shop_pin.value=s.pin_set?MASK:'';
  shop_pin_confirm.value='';
  openai_key.value=s.openai_key_set?MASK:'';
  openrouter_key.value=s.key_set?MASK:'';
  cloud_token.value=s.cloud_token_set?MASK:'';
  doc_bw_price.value=s.doc_bw_price_taka;
  [4,8,12,16,20,24].forEach(q=>
   document.getElementById('price_'+q).value=
    (s.prices_taka||{})[q]??'');
  ai_edit_price.value=s.ai_edit_price_taka;
  doc_colour_price.value=s.doc_colour_price_taka;
  ai_daily_cap.value=s.ai_daily_cap;
  ai_daily_budget.value=s.ai_daily_budget_usd;
  const ai=s.ai_today||{};
  ai_today.textContent='আজ AI edit: '+(ai.calls||0)+'টা, খরচ '+
   (ai.cost_usd||0)+' ডলার, বাকি '+(ai.calls_remaining??'')+
   'টা / '+(ai.budget_remaining_usd??'')+' ডলার';
  warnings.textContent=(s.warnings&&s.warnings.length)?
   '⚠ '+s.warnings.join('\\n⚠ '):'';
  fillPrinters(s);
  secret_state.textContent='PIN বসানো: '+(s.pin_set?'হ্যাঁ':'না')+
   ' · OpenAI key: '+(s.openai_key_set?'হ্যাঁ':'না')+
   ' · OpenRouter key: '+(s.key_set?'হ্যাঁ':'না')+
   ' · Pairing token: '+(s.cloud_token_set?'হ্যাঁ':'না')+
   (s.version?' · সংস্করণ '+s.version:'');
  loaded=true;setEnabled(true);
 }).catch(()=>{loading.style.display='none';setEnabled(true);});}
load();
function formData(){const clear=[];
 [['shop_pin',clear_shop_pin],['openai_key',clear_openai_key],
  ['openrouter_key',clear_openrouter_key],
  ['cloud_token',clear_cloud_token]]
  .forEach(([n,c])=>{if(c.checked)clear.push(n);});
 return{shop_name:shop_name.value,shop_pin:shop_pin.value,
 shop_pin_confirm:shop_pin_confirm.value,
 openrouter_key:openrouter_key.value,
 openrouter_model:openrouter_model.value==='custom'
  ?openrouter_model_custom.value.trim()
  :openrouter_model.value,
 operator_vision_model:operator_vision_model.value,
 operator_vision_custom_model:
  operator_vision_custom_model.value.trim(),
 operator_voice_model:operator_voice_model.value,
 operator_voice_custom_model:
  operator_voice_custom_model.value.trim(),
 ai_provider:ai_provider.value,openai_key:openai_key.value,
 openai_model:openai_model.value,cloud_url:cloud_url.value,
 cloud_shop_id:cloud_shop_id.value,cloud_token:cloud_token.value,
 clear_secrets:clear,
 prices_taka:Object.fromEntries([4,8,12,16,20,24].map(q=>
  [q,parseFloat(document.getElementById('price_'+q).value)])),
 ai_edit_price_taka:parseFloat(ai_edit_price.value),
 ai_daily_cap:parseFloat(ai_daily_cap.value),
 ai_daily_budget_usd:parseFloat(ai_daily_budget.value),
 doc_bw_price_taka:parseFloat(doc_bw_price.value),
 doc_colour_price_taka:parseFloat(doc_colour_price.value),
 printer:printer.value,printer_list_ok:printerListOk,
 port:parseInt(port.value)||8765,
 lan_enabled:lan_enabled.checked,
 autostart:autostart.checked,
 minimize_to_tray:minimize_to_tray.checked};}
function save(btn){
 if(clear_shop_pin.checked&&!confirm(
  'PIN মুছে ফেললে সেটিংস আর AI অনুমোদন যে কেউ খুলতে পারবে, '+
  'আর পরের বার setup wizard ফিরে আসতে পারে। সত্যিই মুছবেন?'))
  return;
 busy(btn,apiCall('save_settings',formData()).then(r=>{
  msg.style.color=(r.startsWith('ভুল')||r.startsWith('সমস্যা'))
   ?'#b91c1c':'#166534';msg.textContent=r;
  [clear_shop_pin,clear_openai_key,clear_openrouter_key,
   clear_cloud_token].forEach(c=>c.checked=false);
  if(!r.startsWith('ভুল')&&!r.startsWith('সমস্যা'))load();}));}
function testCloud(btn){busy(btn,
 apiCallT(45000,'test_cloud',formData()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;}));}
function testAi(btn){busy(btn,
 apiCallT(45000,'test_ai_key',formData()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;}));}
function testPrint(btn){
 if(!confirm('বাছাই করা printer-এ এক পৃষ্ঠা পরীক্ষামূলক print '+
  'যাবে (A4 কাগজ লাগবে)। চালাবেন?'))return;
 busy(btn,apiCallT(90000,'test_print',formData()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;}));}
</script></body></html>"""

QR_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>""" + DESIGN_CSS + """
.wrap{max-width:560px;margin:0 auto;padding:24px;background:#fff;
min-height:100vh;text-align:center}
img#poster{width:100%;max-width:420px;border:1px solid var(--line);
border-radius:8px}
#msg{font-weight:600;color:var(--red);white-space:pre-wrap}
</style></head><body><div class="wrap">
<img id="logo" alt="" style="width:52px;height:52px;border-radius:13px;background:#eef4ff;object-fit:contain">
<h2>FormPilot AI — ক্রেতার QR পোস্টার</h2>
<div id="loading">পোস্টার লোড হচ্ছে…</div>
<img id="poster" alt="পোস্টার"><p id="url"></p><div id="msg"></div>
<p>এই পোস্টার print করে দোকানে লাগান।</p>
<button id="make_btn" onclick="make(this)">
পোস্টার তৈরি করুন (PNG + PDF)</button>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;
 loading.style.display='none';}
function refresh(){apiCallT(60000,'poster_preview').then(r=>{
 loading.style.display='none';
 if(r.logo)logo.src=r.logo;
 poster.src=r.img;url.textContent=r.url;});}
function make(btn){busy(btn,
 apiCallT(60000,'make_poster').then(r=>{
  msg.style.color='#166534';msg.textContent=r;refresh();}));}
refresh();
</script></body></html>"""

WIZARD_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>""" + DESIGN_CSS + """
.wrap{max-width:640px;margin:0 auto;padding:24px 22px 40px;
background:#fff;min-height:100vh}
h2{color:var(--green-dark);margin:0}
.step{display:none}
.step.active{display:block}
#progress{height:8px;background:#e3eee5;border-radius:99px;
margin:14px 0 4px;overflow:hidden}
#progress_fill{height:100%;background:var(--green);width:25%;
transition:width .25s}
#step_label{font-weight:700;color:var(--green-dark)}
.nav{display:flex;gap:10px;margin-top:20px}
.nav .spacer{flex:1}
img#poster{width:100%;max-width:380px;display:block;margin:8px auto;
border:1px solid var(--line);border-radius:8px;background:#fff}
#msg,#poster_msg,#test_msg{font-weight:600;color:var(--red);
white-space:pre-wrap;margin-top:8px}
.testrow{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
</style></head><body><div class="wrap">
<div style="display:flex;align-items:center;gap:12px">
<img id="logo" alt="" style="width:52px;height:52px;border-radius:13px;background:#eef4ff;object-fit:contain">
<div><h2>FormPilot AI</h2><small>প্রথমবার সেটআপ</small></div></div>
<p>একবারই করতে হবে। পরে সেটিংস থেকে বদলানো যাবে।</p>
<div id="progress"><div id="progress_fill"></div></div>
<div id="step_label"></div><div id="msg" aria-live="polite"></div>
<div id="loading">সেটআপ লোড হচ্ছে…</div>

<section class="step" data-title="দোকান ও PIN">
<label>দোকানের নাম</label>
<input id="shop_name" placeholder="যেমন: রহিম ফটো স্টুডিও">
<label>দোকানের PIN (AI অনুমোদনের জন্য, নিজে ঠিক করুন)</label>
<input id="shop_pin" type="password">
<label>PIN আবার লিখুন (ভুল এড়াতে)</label>
<input id="shop_pin_confirm" type="password">
<small>PIN ভুলে গেলে সেটিংস খোলা যাবে না — PIN কোথাও লিখে
রাখুন। উদ্ধারের উপায় গাইডে (GUIDE-BN.md) আছে।</small>
</section>

<section class="step" data-title="প্রিন্টার">
<label>কোন প্রিন্টারে ছবি print হবে?</label>
<select id="printer"></select>
<small id="printer_note">Printer-এ A4 photo paper দিয়ে রাখুন।</small>
<div class="testrow"><button type="button" class="alt"
 onclick="testPrint(this)">পরীক্ষামূলক print (৩৮×৪৮ মিমি মাপ)</button>
</div>
<small>Printer এখন না থাকলেও সেটআপ শেষ করা যাবে; পরে সেটিংস
থেকে বাছবেন।</small>
</section>

<section class="step" data-title="AI ও ক্লাউড (ঐচ্ছিক)">
<label>AI provider</label><select id="ai_provider">
<option value="openai">OpenAI (আমার OpenAI key আছে)</option>
<option value="openrouter">OpenRouter</option>
<option value="">AI এখন না (পরে বসাব)</option></select>
<label>API key এখানে paste করুন</label>
<input id="api_key" type="password"
 placeholder="key শুধু এই computer-এই থাকবে">
<small>Key কারো কাছে পাঠাবেন না, chat-এও না। এখানে paste করলেই
এই computer-এ সুরক্ষিতভাবে save হবে। তারকা (••••) দেখালে আগের
key save আছে, ওভাবেই থাকবে।</small>
<div class="testrow"><button type="button" class="alt"
 onclick="testAi(this)">AI key পরীক্ষা করুন</button></div>
<label>Cloud URL (ক্রেতা নিজের internet-এ scan করবে)</label>
<input id="cloud_url" placeholder="https://...">
<label>Cloud shop ID</label><input id="cloud_shop_id">
<label>Cloud pairing token</label>
<input id="cloud_token" type="password">
<small>Cloud না থাকলে ফাঁকা রাখুন — তখন ক্রেতাকে দোকানের
WiFi-তে থাকতে হবে। Cloud বসালে নিজের mobile internet-এই হবে।</small>
<div class="testrow"><button type="button" class="alt"
 onclick="testCloud(this)">ক্লাউড সংযোগ পরীক্ষা করুন</button></div>
<div id="test_msg"></div>
</section>

<section class="step" data-title="QR পোস্টার ও চালু">
<img id="poster" alt="পোস্টার preview">
<p id="url" style="text-align:center"></p>
<button class="alt" onclick="poster(this)">
পোস্টার তৈরি + print করুন</button>
<div id="poster_msg"></div>
<small>Print করা পোস্টারটা দোকানে লাগান। Preview আর ছাপা
পোস্টার হুবহু একই।</small>
<label class="check"><input type="checkbox" id="autostart" checked>
<span>Computer চালু হলেই app নিজে চালু হবে</span></label>
<small>উপরে লিখলেই কিছু save হয় না — "সেটআপ শেষ" চাপলেই
save হবে।</small>
</section>

<div class="nav">
<button class="alt" id="back_btn" onclick="goStep(step-1)">পেছনে</button>
<div class="spacer"></div>
<button id="next_btn" onclick="nextStep()">পরের ধাপ</button>
<button id="finish_btn" onclick="finish(this)" style="display:none">
সেটআপ শেষ — প্যানেল খুলুন</button>
</div>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;poster_msg.textContent=t;
 loading.style.display='none';}
const MASK='••••••••';
const steps=[...document.querySelectorAll('.step')];
let step=0;
function goStep(n){step=Math.max(0,Math.min(steps.length-1,n));
 steps.forEach((el,i)=>el.classList.toggle('active',i===step));
 step_label.textContent='ধাপ '+(step+1)+'/'+steps.length+': '+
  steps[step].dataset.title;
 progress_fill.style.width=((step+1)/steps.length*100)+'%';
 back_btn.style.visibility=step===0?'hidden':'visible';
 next_btn.style.display=step===steps.length-1?'none':'block';
 finish_btn.style.display=step===steps.length-1?'block':'none';
 msg.textContent='';
 if(step===steps.length-1)refreshPoster();}
function nextStep(){
 if(step===0){
  if(!shop_name.value.trim()){msg.textContent=
   'আগে দোকানের নাম বসান।';return;}
  const pin=shop_pin.value;
  if(pin&&pin!==MASK){
   if(pin.length<4){msg.textContent=
    'PIN অন্তত ৪ অক্ষরের হতে হবে।';return;}
   if(pin!==shop_pin_confirm.value){msg.textContent=
    'দুইবার লেখা PIN মিলছে না। আবার লিখুন।';return;}}
  if(!pin){msg.textContent='আগে দোকানের PIN বসান।';return;}}
 goStep(step+1);}
function data(){return{shop_name:shop_name.value,
 shop_pin:shop_pin.value,shop_pin_confirm:shop_pin_confirm.value,
 ai_provider:ai_provider.value,api_key:api_key.value,
 printer:printer.value,cloud_url:cloud_url.value,
 cloud_shop_id:cloud_shop_id.value,cloud_token:cloud_token.value,
 autostart:autostart.checked};}
let previewTimer=null;
function refreshPoster(){
 apiCallT(60000,'poster_preview',data()).then(r=>{
  poster.src=r.img;url.textContent=r.url;}).catch(()=>{});}
function queuePreview(){clearTimeout(previewTimer);
 previewTimer=setTimeout(refreshPoster,700);}
['cloud_url','cloud_shop_id','shop_name'].forEach(id=>
 document.getElementById(id).addEventListener('input',queuePreview));
apiCall('get_settings').then(s=>{loading.style.display='none';
 if(s.locked){msg.textContent=s.error_bn||
  'আগে PIN দিয়ে খুলুন।';goStep(0);return;}
 if(s.logo)logo.src=s.logo;
 shop_name.value=s.shop_name||'';
 cloud_url.value=s.cloud_url||'';
 cloud_shop_id.value=s.cloud_shop_id||'';
 if(s.pin_set)shop_pin.value=MASK;
 if(s.cloud_token_set)cloud_token.value=MASK;
 if(s.ai_provider)ai_provider.value=s.ai_provider;
 if((s.ai_provider==='openrouter'&&s.key_set)||
    (s.ai_provider!=='openrouter'&&s.openai_key_set))
  api_key.value=MASK;
 if(s.printer_error){
  fillPrinterOptions(printer,[],{},'','printer তালিকা পড়া যায়নি');
  printer_note.textContent='সমস্যা: '+s.printer_error;}
 else if(!s.printers||!s.printers.length){
  fillPrinterOptions(printer,[],{},'',
   'এই computer-এ printer বসানো নেই');
  printer_note.textContent='Windows Settings > Bluetooth and '+
   'devices > Printers and scanners থেকে printer যোগ করে app '+
   'আবার খুলুন। Printer ছাড়াও সেটআপ শেষ করা যাবে, পরে '+
   'সেটিংস থেকে বাছবেন।';}
 else{const details={};
  (s.printer_details||[]).forEach(p=>details[p.name]=p);
  fillPrinterOptions(printer,s.printers,details,s.printer,
   '— printer বাছুন —');}
 goStep(0);}).catch(()=>{loading.style.display='none';goStep(0);});
function poster(btn){poster_msg.style.color='#b91c1c';
 poster_msg.textContent='';
 busy(btn,apiCallT(90000,'wizard_poster',data()).then(r=>{
  poster_msg.style.color=r.startsWith('ভুল')?'#b91c1c':'#166534';
  poster_msg.textContent=r;refreshPoster();}));}
function testCloud(btn){busy(btn,
 apiCallT(45000,'test_cloud',data()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;}));}
function testAi(btn){busy(btn,
 apiCallT(45000,'test_ai_key',data()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;}));}
function testPrint(btn){
 if(!confirm('বাছাই করা printer-এ এক পৃষ্ঠা পরীক্ষামূলক print '+
  'যাবে (A4 কাগজ লাগবে)। চালাবেন?'))return;
 busy(btn,apiCallT(90000,'test_print',data()).then(r=>{
  test_msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  test_msg.textContent=r;goStep(step);}));}
function finish(btn){busy(btn,
 apiCallT(60000,'finish_wizard',data()).then(r=>{
  msg.style.color=(r.startsWith('ভুল')||r.startsWith('আগে'))
   ?'#b91c1c':'#166534';msg.textContent=r;}));}
</script></body></html>"""

PIN_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<style>""" + DESIGN_CSS + """
.wrap{max-width:420px;margin:0 auto;padding:34px 22px;background:#fff;
min-height:100vh;text-align:center}
input{font-size:20px;text-align:center}
#msg{color:var(--red);font-weight:600;white-space:pre-wrap;
margin-top:10px}
.show{display:flex;gap:8px;justify-content:center;align-items:center;
margin-top:10px;min-height:44px;cursor:pointer}
.show input{width:22px;height:22px}
</style></head><body><div class="wrap">
<h2>PIN দিন</h2>
<p>সেটিংস আর অপারেটরের টুল (হাতে লেখা / বলে লিখুন) PIN দিয়ে
বন্ধ। PIN দিলে ১০ মিনিট খোলা থাকবে।</p>
<input id="pin" type="password" inputmode="numeric"
 placeholder="দোকানের PIN" autocomplete="off">
<label class="show"><input type="checkbox" id="show_pin"
 onchange="pin.type=this.checked?'text':'password'">
<span>PIN দেখান</span></label>
<div id="msg" aria-live="polite"></div>
<button id="go_btn" onclick="go(this)">খুলুন</button>
<small style="display:block;margin-top:14px">PIN ভুলে গেলে
GUIDE-BN.md-এর "PIN ভুলে গেলে" অংশ দেখুন।</small>
</div>
<script>
""" + BRIDGE_JS + """
function showErr(t){msg.textContent=t;}
function go(btn){busy(btn||go_btn,
 apiCall('verify_settings_pin',pin.value).then(r=>{
  msg.style.color=r.startsWith('ঠিক')?'#166534':'#b91c1c';
  msg.textContent=r;pin.value='';}));}
pin.addEventListener('keydown',e=>{if(e.key==='Enter')go();});
pin.focus();
</script></body></html>"""



# Sprint 5: operator-only tools window (handwriting -> editable
# Word/PDF, voice dictation). Opened ONLY behind the shop PIN (see
# Api.open_operator_tools / Api._tools_gate); every Api method the
# page calls re-checks that gate, because the same Api object is
# bound to every window. No customer/QR path reaches this page.
TOOLS_HTML = """<!doctype html><html lang="bn"><head><meta charset="utf-8">
<title>হাতে লেখা / বলে লিখুন — অপারেটরের টুল</title>
<style>""" + DESIGN_CSS + """
.wrap{max-width:1180px;margin:0 auto;padding:18px 20px 60px}
.head{display:flex;align-items:center;gap:12px}
.head img{width:44px;height:44px;border-radius:11px;background:#eef4ff;object-fit:contain}
.head h2{margin:0;color:var(--green-dark)}
.tabs{display:flex;gap:8px;margin:16px 0 4px}
.tabs button{background:#fff;color:var(--green);
border:2px solid var(--green);min-height:46px}
.tabs button.active{background:var(--green);color:#fff}
.tabpage{display:none}
.tabpage.active{display:block}
textarea{width:100%;padding:10px;font-size:15px;line-height:1.55;
border:1px solid #b9c8bc;border-radius:8px;font-family:inherit;
background:#fff;color:var(--ink);resize:vertical}
.msg{font-weight:600;white-space:pre-wrap;margin-top:10px}
.msg.bad{color:var(--red)}
.msg.good{color:var(--green)}
.warnbox{background:#fffbeb;border:1px solid #f59e0b;color:#92400e;
border-radius:10px;padding:12px 14px;font-weight:600;
white-space:pre-wrap;margin-top:12px}
.okbox{background:#eef6f0;border:1px solid var(--line);
color:var(--green-dark);border-radius:10px;padding:12px 14px;
white-space:pre-wrap;margin-top:12px;word-break:break-all}
#dropzone{border:2px dashed #9db8a4;border-radius:12px;
background:#fff;padding:22px;text-align:center;color:var(--muted);
font-weight:600;margin-top:12px}
#dropzone.over{border-color:var(--green);background:#eef6f0;
color:var(--green-dark)}
.pagerow{display:flex;gap:10px;align-items:center;background:#fff;
border:1px solid var(--line);border-radius:10px;padding:10px 12px;
margin-top:8px}
.pagerow .grow{flex:1;min-width:0}
.pagerow .fname{font-weight:600;word-break:break-all}
.pagerow .warn{color:#b45309;font-weight:600}
.pagerow .err{color:var(--red);font-weight:600}
.pagerow button{min-height:40px;padding:6px 12px;font-size:14px}
.state{font-size:13px;font-weight:700;color:var(--green-dark);
background:#eef6f0;border-radius:99px;padding:3px 10px;white-space:nowrap}
.state.error{background:var(--red-bg);color:var(--red)}
.state.running{background:#fffbeb;color:#92400e}
.btnrow{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;
align-items:center}
#review_wrap{display:grid;grid-template-columns:1fr 1fr;gap:16px;
margin-top:12px;align-items:start}
@media(max-width:900px){#review_wrap{grid-template-columns:1fr}}
#review_image_box{background:#fff;border:1px solid var(--line);
border-radius:10px;padding:10px;position:sticky;top:10px}
#review_image{width:100%;display:block;border-radius:6px}
.blockcard{background:#fff;border:1px solid var(--line);
border-radius:10px;padding:12px;margin-bottom:12px}
.blockcard.uncertain{background:#fef9c3;border:2px solid #f59e0b}
.blockcard .btype{font-weight:700;color:var(--green-dark);
margin-bottom:6px}
.blockcard.uncertain .btype{color:#92400e}
.blockcard textarea{min-height:64px}
.blockcard textarea[dir=rtl]{text-align:right;font-size:18px}
#uncertain_list .uitem{display:block;width:100%;text-align:left;
background:#fef9c3;color:#92400e;border:1px solid #f59e0b;
margin-top:8px;white-space:normal}
.progress{height:10px;background:#e3eee5;border-radius:99px;
overflow:hidden;margin-top:10px}
.progress>div{height:100%;background:var(--green);width:0;
transition:width .3s}
#vc_timer{font-size:22px;font-weight:700;color:var(--green-dark)}
.recording{color:var(--red)!important}
</style></head><body><div class="wrap">
<div class="head"><img id="logo" alt="">
<div><h2>হাতে লেখা / বলে লিখুন</h2>
<small>শুধু অপারেটরের কাজের জন্য। খরচ দেখে নিশ্চিত না করলে
AI call যাবে না।</small></div></div>
<div id="loading">টুল লোড হচ্ছে…</div>
<div class="tabs">
<button id="tab_hw_btn" class="active"
 onclick="showTab('hw')">হাতে লেখা</button>
<button id="tab_vc_btn"
 onclick="showTab('vc')">বলে লিখুন</button>
</div>
<div id="top_msg" class="msg" aria-live="polite"></div>

<fieldset><legend>AI model বাছুন (OpenRouter)</legend>
<div class="row">
<div><label>হাতে লেখা পড়ার model</label>
<select id="hw_model" onchange="modelChoiceChanged('vision')">
</select>
<input id="hw_model_custom" style="display:none;margin-top:6px"
 placeholder="নিজের model id, যেমন vendor/model">
<small id="hw_model_note"></small></div>
<div><label>বলে লেখার (voice) model</label>
<select id="vc_model" onchange="modelChoiceChanged('voice')">
</select>
<input id="vc_model_custom" style="display:none;margin-top:6px"
 placeholder="নিজের model id, যেমন vendor/model">
<small id="vc_model_note"></small></div>
</div>
<div class="btnrow">
<button class="alt" onclick="saveModels(this)">
Model সেভ করুন</button>
<small>Model বদলালে খরচ আবার দেখে নিশ্চিত করতে হবে; আগের
খরচের নিশ্চিতকরণ আর চলবে না।</small>
</div>
<div id="model_msg" class="msg" aria-live="polite"></div>
</fieldset>

<section id="tab_hw" class="tabpage active">
<fieldset><legend>কাজ</legend>
<div class="row">
<div><label>নতুন কাজের নাম (ক্রেতার নাম / বিষয়)</label>
<input id="hw_name" placeholder="যেমন: রহিমের থিসিস"></div>
<div><label>নোট (ঐচ্ছিক)</label>
<input id="hw_note" placeholder="যেমন: ৫০ পাতা, অঙ্ক আছে"></div>
</div>
<div class="btnrow">
<button onclick="createHwJob(this)">নতুন কাজ খুলুন</button>
</div>
<label>আগের কাজ খুলুন</label>
<div class="row">
<div><select id="hw_job_list"></select></div>
<button class="alt" onclick="openHwJob(this)">খুলুন</button>
</div>
<div id="hw_job_msg" class="msg" aria-live="polite"></div>
</fieldset>

<div id="hw_work" style="display:none">
<fieldset><legend>পাতার ছবি</legend>
<p id="hw_job_title" style="font-weight:700"></p>
<label>ছবি বাছুন (একসঙ্গে অনেকগুলো; একবারে ৫০ পাতা পর্যন্ত,
বেশি হলে ভাগে ভাগে যোগ করুন)</label>
<input id="hw_files" type="file" accept="image/*" multiple>
<div id="dropzone">অথবা ছবিগুলো এখানে টেনে ছাড়ুন (drag-drop)</div>
<div id="hw_upload_msg" class="msg" aria-live="polite"></div>
<div id="hw_pages"></div>
</fieldset>

<fieldset><legend>খরচ দেখে শুরু</legend>
<div class="btnrow">
<button class="alt" id="hw_estimate_btn"
 onclick="estimateHw(this)">খরচ দেখুন</button>
<button id="hw_confirm_btn" style="display:none"
 onclick="startHw(this)">খরচ নিশ্চিত করে শুরু করুন</button>
</div>
<div id="hw_estimate"></div>
<div class="progress" id="hw_progress" style="display:none">
<div id="hw_progress_fill"></div></div>
<div id="hw_run_msg" class="msg" aria-live="polite"></div>
</fieldset>

<fieldset><legend>মিলিয়ে দেখা ও ঠিক করা</legend>
<p><small>বাঁয়ে মূল পাতার ছবি, ডানে টাইপ করা লেখা। হলুদ
চিহ্নওয়ালা জায়গা মূল কাগজের সঙ্গে মিলিয়ে ঠিক না করে
প্রিন্টে পাঠাবেন না।</small></p>
<div id="uncertain_list"></div>
<div class="row">
<div><label>পাতা বাছুন</label>
<select id="review_page_sel" onchange="showReviewPage()"></select></div>
<button class="alt" onclick="stepReviewPage(-1)">আগের পাতা</button>
<button class="alt" onclick="stepReviewPage(1)">পরের পাতা</button>
</div>
<div id="review_wrap">
<div id="review_image_box">
<img id="review_image" alt="মূল পাতার ছবি">
<div id="review_image_msg" class="msg"></div>
</div>
<div id="review_blocks"></div>
</div>
<div id="review_msg" class="msg" aria-live="polite"></div>
</fieldset>

<fieldset><legend>Word / PDF ফাইল</legend>
<div id="hw_export_warn"></div>
<div class="btnrow">
<button onclick="exportHw(this,false)">Word (.docx) বানান</button>
<button onclick="exportHw(this,false)">PDF বানান</button>
<button class="alt" id="hw_export_force_btn" style="display:none"
 onclick="exportHw(this,true)">তবুও ফাইল বানান (চিহ্নসহ)</button>
</div>
<small>দুটো ফাইলই একসঙ্গে তৈরি হয়। প্রিন্টের আগে Word ফাইল
খুলে শেষবার মিলিয়ে দেখুন।</small>
<div id="hw_export_msg" class="msg" aria-live="polite"></div>
<div id="hw_export_paths"></div>
</fieldset>
</div>
</section>

<section id="tab_vc" class="tabpage">
<fieldset><legend>বলে-লেখার কাজ</legend>
<div class="row">
<div><label>নতুন কাজের নাম</label>
<input id="vc_name" placeholder="যেমন: চিঠি — রহিম"></div>
<div><label>নোট (ঐচ্ছিক)</label>
<input id="vc_note"></div>
</div>
<div class="btnrow">
<button onclick="createVcJob(this)">নতুন কাজ খুলুন</button>
</div>
<label>আগের কাজ খুলুন</label>
<div class="row">
<div><select id="vc_job_list"></select></div>
<button class="alt" onclick="openVcJob(this)">খুলুন</button>
</div>
<div id="vc_job_msg" class="msg" aria-live="polite"></div>
</fieldset>

<div id="vc_work" style="display:none">
<fieldset><legend>বলুন (microphone)</legend>
<p id="vc_job_title" style="font-weight:700"></p>
<p><small>বলতে শুরু করে থামালে একটা অংশ জমা হবে। লম্বা লেখা
টুকরো টুকরো করে বলুন; সব অংশ জোড়া লেগে এক লেখা হবে।</small></p>
<div class="btnrow">
<button id="vc_record_btn" onclick="toggleRecord(this)">
● বলতে শুরু করুন</button>
<span id="vc_timer">0:00</span>
</div>
<div id="vc_rec_msg" class="msg" aria-live="polite"></div>
<div id="vc_chunks"></div>
</fieldset>

<fieldset><legend>খরচ দেখে লেখা বানান</legend>
<div class="btnrow">
<button class="alt" id="vc_estimate_btn"
 onclick="estimateVc(this)">খরচ দেখুন</button>
<button id="vc_confirm_btn" style="display:none"
 onclick="startVc(this)">খরচ নিশ্চিত করে লেখা বানান</button>
</div>
<div id="vc_estimate"></div>
<div class="progress" id="vc_progress" style="display:none">
<div id="vc_progress_fill"></div></div>
<div id="vc_run_msg" class="msg" aria-live="polite"></div>
</fieldset>

<fieldset><legend>লেখা ঠিক করুন</legend>
<label>তৈরি লেখা (শিরোনামের লাইনের আগে # দিন, ফাঁকা লাইন
দিলে নতুন অনুচ্ছেদ)</label>
<textarea id="vc_text" rows="14"></textarea>
<div class="btnrow">
<button class="alt" onclick="saveVcText(this)">লেখা সেভ করুন</button>
</div>
<div id="vc_text_msg" class="msg" aria-live="polite"></div>
</fieldset>

<fieldset><legend>Word / PDF ফাইল</legend>
<div class="btnrow">
<button onclick="exportVc(this,false)">Word (.docx) বানান</button>
<button onclick="exportVc(this,false)">PDF বানান</button>
<button class="alt" id="vc_export_force_btn" style="display:none"
 onclick="exportVc(this,true)">তবুও ফাইল বানান (বাকি অংশ ছাড়া)</button>
</div>
<small>দুটো ফাইলই একসঙ্গে তৈরি হয়। প্রিন্টের আগে Word ফাইল
খুলে শেষবার মিলিয়ে দেখুন।</small>
<div id="vc_export_msg" class="msg" aria-live="polite"></div>
<div id="vc_export_paths"></div>
</fieldset>
</div>
</section>
</div>
<script>
""" + BRIDGE_JS + """
const $=id=>document.getElementById(id);
const NL=String.fromCharCode(10);
let hwJob=null,hwEstimate=null,hwPoll=null,hwUncertain=[],hwLastDone=-1;
let vcJob=null,vcEstimate=null,vcPoll=null;
let recorder=null,recParts=[],recStream=null,recStarted=0,
 recTimerId=null,recMime='';
function showErr(t){setMsg('top_msg',t,false);
 $('loading').style.display='none';}
function setMsg(id,t,ok){const e=$(id);if(!e)return;
 e.textContent=t||'';
 e.className='msg '+(t?(ok?'good':'bad'):'');}
function mk(tag,cls,text){const e=document.createElement(tag);
 if(cls)e.className=cls;
 if(text!==undefined)e.textContent=text;return e;}
function stateBn(s){return{pending:'অপেক্ষা',running:'চলছে',
 done:'শেষ',error:'সমস্যা',draft:'খসড়া',ready:'তৈরি',
 processing:'চলছে',partial:'আংশিক শেষ'}[s]||s||'';}
function taka(v){return '৳'+Number(v||0).toFixed(2);}
function check(r){if(!r||r.ok===false)
 throw new Error((r&&r.error_bn)||'সমস্যা হয়েছে।');return r;}
function showTab(which){
 $('tab_hw').classList.toggle('active',which==='hw');
 $('tab_vc').classList.toggle('active',which==='vc');
 $('tab_hw_btn').classList.toggle('active',which==='hw');
 $('tab_vc_btn').classList.toggle('active',which==='vc');}
async function refreshJobLists(){
 const r=check(await apiCall('op_list_jobs'));
 const fill=(sel,kind)=>{
  sel.textContent='';
  const jobs=(r.jobs||[]).filter(j=>(j.kind||'handwriting')===kind);
  if(!jobs.length){const o=mk('option','','— কোনো কাজ নেই —');
   o.value='';sel.appendChild(o);return;}
  jobs.forEach(j=>{const o=mk('option','',
   j.name+' ('+stateBn(j.status)+', '+
   (kind==='voice'?(j.chunks||0)+' অংশ':(j.pages||0)+' পাতা')+')');
   o.value=j.id;sel.appendChild(o);});};
 fill($('hw_job_list'),'handwriting');
 fill($('vc_job_list'),'voice');
 return r;}
let modelSettings=null;
function fillModelSelect(kind){
 const info=modelSettings&&modelSettings[kind];
 if(!info)return;
 const sel=$(kind==='vision'?'hw_model':'vc_model');
 const custom=$(kind==='vision'?'hw_model_custom':
  'vc_model_custom');
 const note=$(kind==='vision'?'hw_model_note':'vc_model_note');
 sel.textContent='';
 (info.models||[]).forEach(m=>{
  const o=mk('option','',m.label+' — '+m.id);
  o.value=m.id;sel.appendChild(o);});
 const co=mk('option','','নিজের model (custom id লিখুন)');
 co.value='custom';sel.appendChild(co);
 sel.value=info.choice||info.effective_model;
 if(![...sel.options].some(o=>o.value===sel.value)){
  sel.value='custom';
  custom.value=info.choice||info.effective_model||'';
 }else{
  custom.value=info.custom_model||'';
 }
 custom.style.display=sel.value==='custom'?'block':'none';
 const chosen=(info.models||[]).find(m=>m.id===sel.value);
 note.textContent=chosen?(chosen.note||'')+
  ' · এখন চলছে: '+info.effective_label+' ('+
  info.effective_model+')':
  'এখন চলছে: '+info.effective_label+' ('+
  info.effective_model+')';}
function modelChoiceChanged(kind){
 const sel=$(kind==='vision'?'hw_model':'vc_model');
 const custom=$(kind==='vision'?'hw_model_custom':
  'vc_model_custom');
 custom.style.display=sel.value==='custom'?'block':'none';
 // A new model invalidates any shown estimate/confirmation.
 clearHwEstimate();
 vcEstimate=null;$('vc_confirm_btn').style.display='none';
 $('vc_estimate').textContent='';
 setMsg('model_msg','Model বদলেছেন — “Model সেভ করুন” চাপুন, '+
  'তারপর খরচ আবার দেখে নিশ্চিত করুন।',true);}
async function saveModels(btn){
 busy(btn,(async()=>{
  const r=check(await apiCall('op_save_models',{
   operator_vision_model:$('hw_model').value,
   operator_vision_custom_model:$('hw_model_custom').value.trim(),
   operator_voice_model:$('vc_model').value,
   operator_voice_custom_model:$('vc_model_custom').value.trim()}));
  modelSettings=r.models;
  fillModelSelect('vision');fillModelSelect('voice');
  clearHwEstimate();
  vcEstimate=null;$('vc_confirm_btn').style.display='none';
  $('vc_estimate').textContent='';
  setMsg('model_msg',r.message_bn||'Model সেভ হয়েছে।',true);
 })().catch(e=>setMsg('model_msg',e.message,false)));}
function initTools(){
 apiCall('op_list_jobs').then(r=>{check(r);
  $('loading').style.display='none';
  refreshJobLists().catch(e=>showErr(e.message));
  apiCall('op_get_models').then(mr=>{check(mr);
   modelSettings=mr.models;
   fillModelSelect('vision');fillModelSelect('voice');
  }).catch(e=>setMsg('model_msg',e.message,false));
 }).catch(e=>showErr(e.message));}
initTools();

// ---- chunked upload: FileReader -> base64 -> Api in slices, so a
// big page photo / audio chunk never crosses the bridge in one go.
function readAsDataUrl(blob){return new Promise((resolve,reject)=>{
 const fr=new FileReader();
 fr.onload=()=>resolve(fr.result);
 fr.onerror=()=>reject(new Error('ফাইল পড়া যাচ্ছে না।'));
 fr.readAsDataURL(blob);});}
async function uploadBlob(jobId,filename,blob,kind,durationSec){
 const url=await readAsDataUrl(blob);
 const b64=String(url).split(',')[1]||'';
 if(!b64)throw new Error('ফাইলটি খালি।');
 const begin=check(await apiCallT(60000,'op_upload_begin',
  jobId,filename,kind));
 const SLICE=512*1024;
 for(let i=0,seq=0;i<b64.length;i+=SLICE,seq++){
  check(await apiCallT(60000,'op_upload_chunk',
   begin.upload_id,seq,b64.slice(i,i+SLICE)));}
 return check(await apiCallT(120000,'op_upload_finish',
  begin.upload_id,durationSec||0));}

// ---- handwriting job ----
async function createHwJob(btn){
 const name=$('hw_name').value.trim();
 if(!name){setMsg('hw_job_msg','আগে কাজের নাম দিন।',false);return;}
 busy(btn,(async()=>{
  const r=check(await apiCall('op_create_job',name,
   $('hw_note').value,'handwriting'));
  setHwJob(r.job,[]);
  setMsg('hw_job_msg','কাজ খোলা হয়েছে। এখন পাতার ছবি যোগ করুন।',true);
  await refreshJobLists();
 })().catch(e=>setMsg('hw_job_msg',e.message,false)));}
async function openHwJob(btn){
 const id=$('hw_job_list').value;
 if(!id){setMsg('hw_job_msg','আগে তালিকা থেকে কাজ বাছুন।',false);return;}
 busy(btn,(async()=>{
  const r=check(await apiCall('op_get_job',id));
  setHwJob(r.job,r.uncertain);
  setMsg('hw_job_msg','কাজ খোলা হয়েছে।',true);
  maybePollHw(r);
 })().catch(e=>setMsg('hw_job_msg',e.message,false)));}
function setHwJob(job,uncertain){
 hwJob=job;hwUncertain=uncertain||[];
 hwEstimate=null;$('hw_confirm_btn').style.display='none';
 $('hw_estimate').textContent='';
 $('hw_work').style.display='block';
 $('hw_job_title').textContent='কাজ: '+job.name+
  (job.note?' — '+job.note:'')+' ('+stateBn(job.status)+')';
 renderHwPages();renderReview();renderExportWarn();}
function clearHwEstimate(){
 hwEstimate=null;$('hw_confirm_btn').style.display='none';
 $('hw_estimate').textContent='';}
function renderHwPages(){
 const box=$('hw_pages');box.textContent='';
 const pages=(hwJob&&hwJob.pages)||[];
 if(!pages.length){box.appendChild(mk('p','',
  'এখনো কোনো পাতা যোগ হয়নি।'));return;}
 pages.forEach((p,i)=>{
  const row=mk('div','pagerow');
  const grow=mk('div','grow');
  grow.appendChild(mk('div','fname',
   'পাতা '+(i+1)+': '+(p.filename||'')));
  (p.warnings||[]).forEach(w=>
   grow.appendChild(mk('div','warn','⚠ '+w)));
  if(p.error)grow.appendChild(mk('div','err',p.error));
  row.appendChild(grow);
  const st=mk('span','state '+(p.state||''),stateBn(p.state));
  row.appendChild(st);
  const up=mk('button','alt','↑ উপরে');
  up.disabled=i===0;
  up.onclick=()=>movePage(i,-1);
  const down=mk('button','alt','↓ নিচে');
  down.disabled=i===pages.length-1;
  down.onclick=()=>movePage(i,1);
  const del=mk('button','alt','বাদ দিন');
  del.onclick=()=>removePage(p.id,i);
  row.append(up,down,del);
  box.appendChild(row);});}
async function movePage(i,dir){
 const ids=hwJob.pages.map(p=>p.id);
 const j=i+dir;
 [ids[i],ids[j]]=[ids[j],ids[i]];
 try{const r=check(await apiCall('op_reorder_pages',hwJob.id,ids));
  setHwJob(r.job,hwUncertain);
  setMsg('hw_upload_msg','পাতার ক্রম বদলানো হয়েছে। '+
   'খরচ আবার দেখে নিশ্চিত করুন।',true);
 }catch(e){setMsg('hw_upload_msg',e.message,false);}}
async function removePage(pageId,i){
 if(!confirm('পাতা '+(i+1)+' বাদ দেবেন?'))return;
 try{const r=check(await apiCall('op_remove_page',hwJob.id,pageId));
  setHwJob(r.job,hwUncertain);
  setMsg('hw_upload_msg','পাতা বাদ দেওয়া হয়েছে। '+
   'খরচ আবার দেখে নিশ্চিত করুন।',true);
 }catch(e){setMsg('hw_upload_msg',e.message,false);}}
async function addHwFiles(files){
 if(!hwJob){setMsg('hw_upload_msg','আগে কাজ খুলুন।',false);return;}
 const list=[...files].filter(f=>
  !f.type||f.type.indexOf('image/')===0);
 if(!list.length){setMsg('hw_upload_msg',
  'ছবির ফাইল পাওয়া যায়নি (JPG/PNG দিন)।',false);return;}
 if(list.length>50)setMsg('hw_upload_msg',
  'একবারে ৫০ পাতার বেশি দেওয়া হয়েছে; ভাগে ভাগে উঠছে…',true);
 let done=0;
 for(const f of list){
  setMsg('hw_upload_msg','ছবি উঠছে: '+(done+1)+'/'+list.length+
   ' — '+f.name,true);
  try{const r=await uploadBlob(hwJob.id,f.name,f,'page',0);
   hwJob=r.job;done++;
  }catch(e){setMsg('hw_upload_msg',f.name+': '+e.message,false);
   break;}}
 clearHwEstimate();renderHwPages();renderReview();renderExportWarn();
 if(done)setMsg('hw_upload_msg',done+'টা পাতা যোগ হয়েছে। '+
  'ঝাপসা/অন্ধকার সতর্কতা থাকলে সেই পাতা আবার তুলুন, তারপর '+
  'খরচ দেখুন।',true);
 refreshJobLists().catch(()=>{});}
$('hw_files').addEventListener('change',e=>{
 addHwFiles(e.target.files);e.target.value='';});
const dz=$('dropzone');
['dragenter','dragover'].forEach(ev=>dz.addEventListener(ev,e=>{
 e.preventDefault();dz.classList.add('over');}));
['dragleave','drop'].forEach(ev=>dz.addEventListener(ev,e=>{
 e.preventDefault();dz.classList.remove('over');}));
dz.addEventListener('drop',e=>{
 if(e.dataTransfer)addHwFiles(e.dataTransfer.files);});
async function estimateHw(btn){
 if(!hwJob)return;
 busy(btn,(async()=>{
  const r=check(await apiCall('op_estimate',hwJob.id));
  hwEstimate=r.estimate;
  const e=hwEstimate;
  const box=$('hw_estimate');box.textContent='';
  box.appendChild(mk('div','okbox',
   'মোট পাতা: '+e.pages+'টা · নতুন পড়া হবে: '+
   e.billable_pages+'টা · আগের ফল আছে (টাকা কাটবে না): '+
   ((e.cached_pages||0)+(e.done_pages||0))+'টা'+NL+
   'বাছাই করা model: '+(e.model_label||e.model)+' ('+
   e.model+')'+NL+
   'আনুমানিক খরচ: '+taka(e.est_taka)+' (পাতাপ্রতি '+
   taka(e.est_taka_per_page)+')'+NL+(e.model_note||'')+NL+
   (e.note||'')));
  $('hw_confirm_btn').style.display='inline-block';
  setMsg('hw_run_msg','খরচ ঠিক থাকলে “খরচ নিশ্চিত করে শুরু '+
   'করুন” চাপুন। তার আগে কোনো AI call যাবে না।',true);
 })().catch(e=>setMsg('hw_run_msg',e.message,false)));}
async function startHw(btn){
 if(!hwJob||!hwEstimate){
  setMsg('hw_run_msg','আগে খরচ দেখুন।',false);return;}
 busy(btn,(async()=>{
  check(await apiCall('op_start',hwJob.id,
   hwEstimate.confirmation_id));
  $('hw_confirm_btn').style.display='none';
  setMsg('hw_run_msg','কাজ চলছে… পাতা একে একে পড়া হচ্ছে।',true);
  pollHw();
 })().catch(e=>setMsg('hw_run_msg',e.message,false)));}
function maybePollHw(r){
 if(r&&r.run&&r.run.running)pollHw();}
function pollHw(){
 if(hwPoll)clearInterval(hwPoll);
 const tick=async()=>{
  try{const r=check(await apiCall('op_get_job',hwJob.id));
   const keepPage=$('review_page_sel').value;
   hwJob=r.job;hwUncertain=r.uncertain||[];
   $('hw_job_title').textContent='কাজ: '+hwJob.name+
    (hwJob.note?' — '+hwJob.note:'')+' ('+
    stateBn(hwJob.status)+')';
   renderHwPages();renderExportWarn();
   const pages=hwJob.pages||[];
   const done=pages.filter(p=>p.state==='done').length;
   // Re-render review only when a page finishes (or at the end),
   // so polling never wipes text the operator is typing.
   if(done!==hwLastDone||!(r.run&&r.run.running)){
    hwLastDone=done;renderReview(keepPage);}
   $('hw_progress').style.display='block';
   $('hw_progress_fill').style.width=
    (pages.length?Math.round(done/pages.length*100):0)+'%';
   if(r.run&&r.run.running){
    setMsg('hw_run_msg','কাজ চলছে: '+done+'/'+pages.length+
     ' পাতা শেষ।',true);return;}
   clearInterval(hwPoll);hwPoll=null;
   if(r.run&&r.run.error_bn)
    setMsg('hw_run_msg',r.run.error_bn,false);
   else if(r.run&&r.run.summary){
    const s=r.run.summary;
    setMsg('hw_run_msg','শেষ হয়েছে: '+s.done+' পাতা পড়া, '+
     s.errors+' পাতায় সমস্যা, খরচ '+taka(s.cost_taka)+'। '+
     (s.uncertain?('অস্পষ্ট চিহ্ন '+s.uncertain+
      'টা — নিচে মিলিয়ে ঠিক করুন।'):'অস্পষ্ট চিহ্ন নেই।')+
     ((s.warnings&&s.warnings.length)?NL+s.warnings.join(NL):''),
     !s.errors);}
   refreshJobLists().catch(()=>{});
  }catch(e){clearInterval(hwPoll);hwPoll=null;
   setMsg('hw_run_msg',e.message,false);}};
 tick();hwPoll=setInterval(tick,1500);}
// ---- side-by-side review ----
function blockTypeBn(t){return{heading:'শিরোনাম',
 paragraph:'অনুচ্ছেদ',list:'তালিকা',table:'টেবিল',
 math:'অঙ্ক (LaTeX)',arabic:'আরবি'}[t]||t||'লেখা';}
function blockText(b){
 if(b.type==='math')return b.latex||'';
 if(b.type==='list')return (b.items||[]).map(it=>
  typeof it==='string'?it:(it.text||'')).join(NL);
 if(b.type==='table')return (b.rows||[]).map(r=>
  (r||[]).join(' | ')).join(NL);
 return b.text||'';}
function blockFields(b,text){
 if(b.type==='math')return{latex:text};
 if(b.type==='list')return{items:text.split(NL)
  .map(s=>s.trim()).filter(s=>s)};
 if(b.type==='table')return{rows:text.split(NL)
  .filter(s=>s.trim()).map(s=>s.split('|').map(c=>c.trim()))};
 return{text:text};}
function renderReview(keepPageId){
 const sel=$('review_page_sel');
 const pages=(hwJob&&hwJob.pages)||[];
 const prev=keepPageId||sel.value;
 sel.textContent='';
 pages.forEach((p,i)=>{const o=mk('option','',
  'পাতা '+(i+1)+' ('+stateBn(p.state)+')');
  o.value=p.id;sel.appendChild(o);});
 if(prev&&pages.some(p=>p.id===prev))sel.value=prev;
 renderUncertainList();
 showReviewPage();}
function renderUncertainList(){
 const box=$('uncertain_list');box.textContent='';
 if(!hwUncertain.length)return;
 box.appendChild(mk('div','warnbox',
  '⚠ অস্পষ্ট চিহ্ন '+hwUncertain.length+'টা আছে। মূল কাগজের '+
  'সঙ্গে মিলিয়ে ঠিক না করা পর্যন্ত প্রিন্টে পাঠাবেন না। '+
  'নিচের তালিকা থেকে একে একে খুলুন:'));
 hwUncertain.forEach(u=>{
  const b=mk('button','uitem',
   'পাতা '+u.page_number+' · '+blockTypeBn(u.type)+': '+
   String(u.text||'').slice(0,90));
  b.onclick=()=>{$('review_page_sel').value=u.page_id;
   showReviewPage();
   const card=document.getElementById('block_'+u.block_id);
   if(card)card.scrollIntoView({behavior:'smooth',
    block:'center'});};
  box.appendChild(b);});}
function stepReviewPage(dir){
 const sel=$('review_page_sel');
 const i=sel.selectedIndex+dir;
 if(i>=0&&i<sel.options.length){
  sel.selectedIndex=i;showReviewPage();}}
async function showReviewPage(){
 const pages=(hwJob&&hwJob.pages)||[];
 const page=pages.find(p=>p.id===$('review_page_sel').value)
  ||pages[0];
 const blocksBox=$('review_blocks');blocksBox.textContent='';
 if(!page){$('review_image').removeAttribute('src');
  setMsg('review_image_msg','পাতা যোগ করলে এখানে ছবি দেখাবে।',true);
  return;}
 setMsg('review_image_msg','ছবি লোড হচ্ছে…',true);
 apiCallT(60000,'op_page_image',hwJob.id,page.id).then(r=>{
  check(r);$('review_image').src=r.img;
  setMsg('review_image_msg','',true);
 }).catch(e=>setMsg('review_image_msg',e.message,false));
 const blocks=page.blocks||[];
 if(!blocks.length){blocksBox.appendChild(mk('p','',
  page.state==='done'?'এই পাতায় লেখা পাওয়া যায়নি।':
  'এই পাতা এখনো পড়া হয়নি। খরচ দেখে শুরু করুন।'));return;}
 blocks.forEach(b=>{
  const card=mk('div','blockcard'+(b.uncertain?' uncertain':''));
  card.id='block_'+b.id;
  card.appendChild(mk('div','btype',blockTypeBn(b.type)+
   (b.uncertain?' · ⚠ অস্পষ্ট — মিলিয়ে দেখুন':'')+
   (typeof b.confidence==='number'?
    ' · আস্থা '+Math.round(b.confidence*100)+'%':'')));
  const ta=mk('textarea');ta.value=blockText(b);
  if(b.type==='arabic'||b.rtl)ta.setAttribute('dir','rtl');
  card.appendChild(ta);
  const row=mk('div','btnrow');
  const save=mk('button','alt','সেভ করুন');
  save.onclick=async()=>{save.disabled=true;
   try{check(await apiCall('op_update_block',hwJob.id,page.id,
     b.id,blockFields(b,ta.value)));
    Object.assign(b,blockFields(b,ta.value));
    setMsg('review_msg','সেভ হয়েছে।',true);
   }catch(e){setMsg('review_msg',e.message,false);}
   save.disabled=false;};
  row.appendChild(save);
  if(b.uncertain){
   const fix=mk('button','','মিলিয়ে ঠিক করেছি');
   fix.onclick=async()=>{fix.disabled=true;
    try{
     if(b.type==='list'||b.type==='table'){
      check(await apiCall('op_update_block',hwJob.id,page.id,
       b.id,blockFields(b,ta.value)));
      check(await apiCall('op_resolve_block',hwJob.id,page.id,
       b.id,null));
     }else{
      check(await apiCall('op_resolve_block',hwJob.id,page.id,
       b.id,ta.value));}
     const r=check(await apiCall('op_get_job',hwJob.id));
     hwJob=r.job;hwUncertain=r.uncertain||[];
     renderReview(page.id);renderExportWarn();
     setMsg('review_msg','চিহ্ন সরানো হয়েছে। বাকি অস্পষ্ট: '+
      hwUncertain.length+'টা।',true);
    }catch(e){setMsg('review_msg',e.message,false);
     fix.disabled=false;}};
   row.appendChild(fix);}
  card.appendChild(row);
  blocksBox.appendChild(card);});}
function renderExportWarn(){
 const box=$('hw_export_warn');box.textContent='';
 const pages=(hwJob&&hwJob.pages)||[];
 const unfinished=pages.filter(p=>p.state!=='done').length;
 const notes=[];
 if(hwUncertain.length)notes.push('⚠ প্রিন্ট সতর্কতা: '+
  hwUncertain.length+'টা অস্পষ্ট জায়গা এখনো ঠিক করা হয়নি। '+
  'ঠিক না করে প্রিন্ট করলে ভুল লেখা ছাপা হতে পারে।');
 if(unfinished)notes.push(unfinished+
  'টা পাতা এখনো পড়া শেষ হয়নি; সেগুলো ফাইলে যাবে না।');
 if(notes.length)box.appendChild(mk('div','warnbox',
  notes.join(NL)));
 $('hw_export_force_btn').style.display=
  notes.length?'inline-block':'none';}
function showExportResult(prefix,r){
 const ex=r.export;
 const box=$(prefix+'_export_paths');box.textContent='';
 box.appendChild(mk('div','okbox',
  'Word ফাইল: '+ex.docx_path+NL+'PDF ফাইল: '+ex.pdf_path+
  ((ex.warnings&&ex.warnings.length)?
   NL+'⚠ '+ex.warnings.join(NL+'⚠ '):'')));
 setMsg(prefix+'_export_msg',
  'ফাইল তৈরি হয়েছে। প্রিন্টের আগে Word ফাইল খুলে মিলিয়ে দেখুন।',
  true);}
async function exportHw(btn,force){
 if(!hwJob)return;
 if(force&&!confirm('অস্পষ্ট/বাকি অংশসহই ফাইল বানাবেন? '+
  'চিহ্নওয়ালা লেখা হলুদ হয়ে ফাইলে যাবে।'))return;
 busy(btn,(async()=>{
  const r=check(await apiCallT(180000,'op_export',hwJob.id,!!force));
  showExportResult('hw',r);
 })().catch(e=>setMsg('hw_export_msg',e.message,false)));}

// ---- voice dictation ----
async function createVcJob(btn){
 const name=$('vc_name').value.trim();
 if(!name){setMsg('vc_job_msg','আগে কাজের নাম দিন।',false);return;}
 busy(btn,(async()=>{
  const r=check(await apiCall('op_create_job',name,
   $('vc_note').value,'voice'));
  setVcJob(r.job);
  setMsg('vc_job_msg','কাজ খোলা হয়েছে। এখন বলতে শুরু করুন।',true);
  await refreshJobLists();
 })().catch(e=>setMsg('vc_job_msg',e.message,false)));}
async function openVcJob(btn){
 const id=$('vc_job_list').value;
 if(!id){setMsg('vc_job_msg','আগে তালিকা থেকে কাজ বাছুন।',false);return;}
 busy(btn,(async()=>{
  const r=check(await apiCall('op_get_job',id));
  setVcJob(r.job);
  setMsg('vc_job_msg','কাজ খোলা হয়েছে।',true);
  if(r.run&&r.run.running)pollVc();
 })().catch(e=>setMsg('vc_job_msg',e.message,false)));}
function setVcJob(job){
 vcJob=job;vcEstimate=null;
 $('vc_confirm_btn').style.display='none';
 $('vc_estimate').textContent='';
 $('vc_work').style.display='block';
 $('vc_job_title').textContent='কাজ: '+job.name+
  (job.note?' — '+job.note:'')+' ('+stateBn(job.status)+')';
 renderVcChunks();
 $('vc_export_force_btn').style.display=
  (job.chunks||[]).some(c=>c.state!=='done')?
  'inline-block':'none';
 $('vc_text').value=job.voice_text||'';}
function renderVcChunks(){
 const box=$('vc_chunks');box.textContent='';
 const chunks=(vcJob&&vcJob.chunks)||[];
 if(!chunks.length){box.appendChild(mk('p','',
  'এখনো কোনো অডিও অংশ জমা হয়নি।'));return;}
 chunks.forEach((c,i)=>{
  const row=mk('div','pagerow');
  const grow=mk('div','grow');
  grow.appendChild(mk('div','fname','অংশ '+(i+1)+' · '+
   Math.round(c.duration_sec||0)+' সেকেন্ড'));
  if(c.error)grow.appendChild(mk('div','err',c.error));
  if(c.transcript)grow.appendChild(mk('div','',
   String(c.transcript).slice(0,140)));
  row.appendChild(grow);
  row.appendChild(mk('span','state '+(c.state||''),
   stateBn(c.state)));
  box.appendChild(row);});}
function recExt(mime){
 mime=String(mime||'');
 if(mime.indexOf('ogg')>=0)return'ogg';
 if(mime.indexOf('mp4')>=0)return'm4a';
 if(mime.indexOf('wav')>=0)return'wav';
 if(mime.indexOf('mpeg')>=0)return'mp3';
 return'webm';}
function fmtTimer(sec){
 const m=Math.floor(sec/60),s=Math.floor(sec%60);
 return m+':'+(s<10?'0':'')+s;}
async function toggleRecord(btn){
 if(recorder&&recorder.state==='recording'){
  recorder.stop();return;}
 if(!vcJob){setMsg('vc_rec_msg','আগে কাজ খুলুন।',false);return;}
 if(!navigator.mediaDevices||!window.MediaRecorder){
  setMsg('vc_rec_msg','এই app-এ microphone record করা যাচ্ছে '+
   'না। Windows-এ microphone অনুমতি দেখুন।',false);return;}
 try{
  recStream=await navigator.mediaDevices.getUserMedia(
   {audio:true});
 }catch(e){
  setMsg('vc_rec_msg','microphone পাওয়া যাচ্ছে না। Windows '+
   'Settings-এ microphone অনুমতি চালু করে আবার চেষ্টা করুন।',
   false);return;}
 const candidates=['audio/webm;codecs=opus','audio/webm',
  'audio/ogg;codecs=opus','audio/mp4',''];
 recMime=candidates.find(m=>!m||
  (window.MediaRecorder.isTypeSupported&&
   MediaRecorder.isTypeSupported(m)))||'';
 recorder=new MediaRecorder(recStream,
  recMime?{mimeType:recMime}:{});
 recParts=[];
 recorder.ondataavailable=e=>{
  if(e.data&&e.data.size)recParts.push(e.data);};
 recorder.onstop=async()=>{
  const duration=(Date.now()-recStarted)/1000;
  clearInterval(recTimerId);recTimerId=null;
  $('vc_timer').textContent='0:00';
  $('vc_timer').classList.remove('recording');
  $('vc_record_btn').textContent='● বলতে শুরু করুন';
  if(recStream)recStream.getTracks().forEach(t=>t.stop());
  recStream=null;
  const type=recorder.mimeType||recMime||'audio/webm';
  const blob=new Blob(recParts,{type:type});
  recParts=[];
  if(!blob.size||duration<0.5){
   setMsg('vc_rec_msg','খুব ছোট বলা হয়েছে; আবার বলুন।',false);
   return;}
  setMsg('vc_rec_msg','অডিও অংশ জমা হচ্ছে…',true);
  try{
   const name='voice-'+Date.now()+'.'+recExt(type);
   const r=await uploadBlob(vcJob.id,name,blob,'audio',duration);
   vcJob=r.job;vcEstimate=null;
   $('vc_confirm_btn').style.display='none';
   $('vc_estimate').textContent='';
   renderVcChunks();
   setMsg('vc_rec_msg','অংশ জমা হয়েছে ('+
    Math.round(duration)+' সেকেন্ড)। আরও বলতে পারেন, বা খরচ '+
    'দেখে লেখা বানান।',true);
   refreshJobLists().catch(()=>{});
  }catch(e){setMsg('vc_rec_msg',e.message,false);}};
 recStarted=Date.now();
 recorder.start(1000);
 $('vc_record_btn').textContent='■ থামান (অংশ জমা হবে)';
 $('vc_timer').classList.add('recording');
 setMsg('vc_rec_msg','বলুন… থামালে অংশটি জমা হবে।',true);
 recTimerId=setInterval(()=>{
  $('vc_timer').textContent=
   fmtTimer((Date.now()-recStarted)/1000);},250);}
async function estimateVc(btn){
 if(!vcJob)return;
 busy(btn,(async()=>{
  const r=check(await apiCall('op_voice_estimate',vcJob.id));
  vcEstimate=r.estimate;
  const e=vcEstimate;
  const box=$('vc_estimate');box.textContent='';
  box.appendChild(mk('div','okbox',
   'মোট অংশ: '+e.chunks+'টা · মোট সময়: '+
   Math.round(e.total_duration_sec||0)+' সেকেন্ড · নতুন লেখা '+
   'হবে: '+e.billable_chunks+' অংশ'+NL+
   'বাছাই করা model: '+(e.model_label||e.model)+' ('+
   e.model+')'+NL+
   'আনুমানিক খরচ: '+taka(e.est_taka)+' (মিনিটে '+
   taka(e.est_taka_per_minute)+', লেখা গুছিয়ে দেওয়ার '+
   'খরচসহ)'+NL+(e.model_note||'')+NL+(e.note||'')));
  $('vc_confirm_btn').style.display='inline-block';
  setMsg('vc_run_msg','খরচ ঠিক থাকলে “খরচ নিশ্চিত করে লেখা '+
   'বানান” চাপুন। তার আগে কোনো AI call যাবে না।',true);
 })().catch(e=>setMsg('vc_run_msg',e.message,false)));}
async function startVc(btn){
 if(!vcJob||!vcEstimate){
  setMsg('vc_run_msg','আগে খরচ দেখুন।',false);return;}
 busy(btn,(async()=>{
  check(await apiCall('op_voice_transcribe',vcJob.id,
   vcEstimate.confirmation_id));
  $('vc_confirm_btn').style.display='none';
  setMsg('vc_run_msg','লেখা তৈরি হচ্ছে…',true);
  pollVc();
 })().catch(e=>setMsg('vc_run_msg',e.message,false)));}
function pollVc(){
 if(vcPoll)clearInterval(vcPoll);
 const tick=async()=>{
  try{const r=check(await apiCall('op_get_job',vcJob.id));
   vcJob=r.job;
   $('vc_job_title').textContent='কাজ: '+vcJob.name+
    (vcJob.note?' — '+vcJob.note:'')+' ('+
    stateBn(vcJob.status)+')';
   renderVcChunks();
   const chunks=vcJob.chunks||[];
   const done=chunks.filter(c=>c.state==='done').length;
   $('vc_progress').style.display='block';
   $('vc_progress_fill').style.width=
    (chunks.length?Math.round(done/chunks.length*100):0)+'%';
   if(r.run&&r.run.running){
    setMsg('vc_run_msg','লেখা তৈরি হচ্ছে: '+done+'/'+
     chunks.length+' অংশ শেষ।',true);return;}
   clearInterval(vcPoll);vcPoll=null;
   $('vc_text').value=vcJob.voice_text||'';
   const unfinished=chunks.filter(c=>c.state!=='done').length;
   $('vc_export_force_btn').style.display=
    unfinished?'inline-block':'none';
   if(r.run&&r.run.error_bn)
    setMsg('vc_run_msg',r.run.error_bn,false);
   else if(r.run&&r.run.summary){
    const s=r.run.summary;
    setMsg('vc_run_msg','শেষ হয়েছে: '+s.done+' অংশ লেখা, '+
     s.errors+' অংশে সমস্যা, খরচ '+taka(s.cost_taka)+'। '+
     'লেখা মিলিয়ে ঠিক করে সেভ করুন।'+
     ((s.warnings&&s.warnings.length)?NL+s.warnings.join(NL):''),
     !s.errors);}
   refreshJobLists().catch(()=>{});
  }catch(e){clearInterval(vcPoll);vcPoll=null;
   setMsg('vc_run_msg',e.message,false);}};
 tick();vcPoll=setInterval(tick,1500);}
async function saveVcText(btn){
 if(!vcJob)return;
 busy(btn,(async()=>{
  const r=check(await apiCall('op_voice_save_text',vcJob.id,
   $('vc_text').value));
  vcJob=r.job;$('vc_text').value=vcJob.voice_text||'';
  setMsg('vc_text_msg','লেখা সেভ হয়েছে।',true);
 })().catch(e=>setMsg('vc_text_msg',e.message,false)));}
async function exportVc(btn,force){
 if(!vcJob)return;
 if(force&&!confirm('বাকি অডিও অংশ ছাড়াই ফাইল বানাবেন?'))return;
 busy(btn,(async()=>{
  const r=check(await apiCallT(180000,'op_voice_export',
   vcJob.id,!!force));
  showExportResult('vc',r);
 })().catch(e=>setMsg('vc_export_msg',e.message,false)));}
</script></body></html>"""

def wizard_needed() -> bool:
    """First-run wizard until setup is finished AND a PIN exists.
    A printer is NOT required: the wizard itself says setup can
    finish without one (printer chosen later in Settings), so
    requiring it here made the wizard return on every start."""
    cfg = load_desktop_config()
    status = apply_secrets_to_env()
    return not (cfg.get("setup_done") and status["shop_pin"])


# ------------------------------------------------------- setup tests
def _http_get_json(url: str, headers: dict, timeout: float = 20,
                   opener=None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            body = resp.read(200_000)
            try:
                return resp.status, json.loads(body or b"{}")
            except Exception:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def cloud_ping(cloud_url: str, shop_id: str, token: str,
               opener=None) -> str:
    """D8: verify cloud URL+shop+token NOW (read-only settings
    fetch) and show the shop name the cloud has, instead of
    'sync on' merely because fields are non-empty."""
    cloud_url = (cloud_url or "").strip().rstrip("/")
    shop_id = (shop_id or "").strip()
    if not cloud_url or not shop_id:
        return "সমস্যা: আগে Cloud URL আর Cloud shop ID বসান।"
    error = validate_cloud_url(cloud_url) or validate_shop_id(shop_id)
    if error:
        return "সমস্যা: " + error
    if not (token or "").strip():
        return "সমস্যা: pairing token বসানো নেই।"
    try:
        status, data = _http_get_json(
            f"{cloud_url}/api/agent/settings",
            {"Authorization": f"Bearer {token.strip()}",
             "X-Shop-Id": shop_id}, opener=opener)
    except Exception as exc:  # noqa: BLE001
        return (f"সমস্যা: ক্লাউডে পৌঁছানো যায়নি ({exc})। "
                "internet আর Cloud URL দেখুন।")
    if status == 200:
        name = (data.get("shop_name") or data.get("name")
                or shop_id)
        return f"ঠিক আছে: ক্লাউড যুক্ত, দোকান: {name} ({shop_id})।"
    if status in (401, 403):
        return ("সমস্যা: pairing token বা shop ID মিলছে না "
                f"(cloud {status} বলেছে)। Token আবার বসান।")
    return f"সমস্যা: ক্লাউড {status} উত্তর দিয়েছে। URL দেখুন।"


def ai_key_ping(provider: str, key: str, opener=None) -> str:
    """D8: check the AI key with a free account/models call —
    no image generation, no cost, key never logged."""
    provider = (provider or "").strip().lower()
    key = (key or "").strip()
    if provider not in ("openai", "openrouter"):
        return "সমস্যা: আগে AI provider বাছুন (AI বন্ধ থাকলে key পরীক্ষা লাগে না)।"
    if not key:
        return "সমস্যা: API key বসানো নেই।"
    url = ("https://api.openai.com/v1/models"
           if provider == "openai"
           else "https://openrouter.ai/api/v1/auth/key")
    try:
        status, _data = _http_get_json(
            url, {"Authorization": f"Bearer {key}"}, opener=opener)
    except Exception as exc:  # noqa: BLE001
        return (f"সমস্যা: AI server-এ পৌঁছানো যায়নি ({exc})। "
                "internet দেখুন।")
    label = "OpenAI" if provider == "openai" else "OpenRouter"
    if status == 200:
        return f"ঠিক আছে: {label} key কাজ করছে।"
    if status in (401, 403):
        return f"সমস্যা: {label} key ঠিক নয় ({status})। Key আবার paste করুন।"
    return f"সমস্যা: {label} {status} উত্তর দিয়েছে। পরে আবার চেষ্টা করুন।"


def make_test_print_pdf(path: Path | None = None) -> Path:
    """D8: A4 test page with an exact 38x48mm box + 10mm ruler
    ticks, so the operator can measure the printed size with a
    scale and see if the printer driver is scaling."""
    from PIL import Image, ImageDraw
    dpi = 300
    mm = dpi / 25.4
    img = Image.new("RGB", (int(210 * mm), int(297 * mm)), "white")
    d = ImageDraw.Draw(img)
    x0, y0 = int(20 * mm), int(20 * mm)
    x1, y1 = x0 + int(38 * mm), y0 + int(48 * mm)
    d.rectangle([x0, y0, x1, y1], outline="black", width=4)
    d.text((x0 + 20, y0 + 20), "38 x 48 mm", fill="black")
    d.text((x0 + 20, y0 + 70),
           "Measure this box: 38mm wide, 48mm tall", fill="black")
    for i in range(0, 101, 10):          # horizontal ruler 0-100mm
        x = x0 + int(i * mm)
        d.line([x, y1 + int(10 * mm), x, y1 + int(15 * mm)],
               fill="black", width=3)
        d.text((x - 12, y1 + int(16 * mm)), str(i), fill="black")
    for i in range(0, 101, 10):          # vertical ruler 0-100mm
        y = y0 + int(i * mm)
        d.line([x1 + int(10 * mm), y, x1 + int(15 * mm), y],
               fill="black", width=3)
        d.text((x1 + int(16 * mm), y - 8), str(i), fill="black")
    path = path or (HOME / "test-print-38x48.pdf")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PDF", resolution=dpi)
    return path


def quit_needs_confirm(engine: Engine) -> str:
    """D9: '' = safe to quit now; else Bangla reason to confirm
    first (a print is running / orders are waiting)."""
    if getattr(engine, "agent_busy", False):
        return ("এখন print চলছে। এখন বন্ধ করলে মাঝপথে print "
                "থেমে যেতে পারে। সত্যিই বন্ধ করবেন?")
    try:
        queue = HOME / "queue"
        pending = [f for f in queue.glob("*.json")] \
            if queue.is_dir() else []
        if pending:
            return (f"Queue-তে {len(pending)}টা order বাকি আছে। "
                    "বন্ধ করলে সেগুলো print হবে না। "
                    "সত্যিই বন্ধ করবেন?")
    except Exception:
        pass
    return ""


class Api:
    """JS bridge for the app windows (settings/QR)."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.window = None  # main window, set by run_gui
        self._settings_unlocked_until = 0.0
        self._pin_failures = 0
        self._pin_locked_until = 0.0
        self._windows: dict[str, object] = {}   # dedupe (D3)
        self._save_lock = threading.Lock()      # double-save (D9)
        self._preflight_cache: tuple[float, list] = (0.0, [])
        self._printer_cache: tuple[float, tuple] = (0.0, (None,) * 3)
        self._expiry_timer: threading.Timer | None = None
        self._pin_next = "settings"   # where PIN success goes next
        # Operator tools (Sprint 5): lazy JobStore + worker state.
        self._op_store = None
        self._op_module = None
        self._op_transport = None     # tests inject a fake only
        self._op_lock = threading.RLock()
        self._op_runs: dict[str, dict] = {}
        self._op_uploads: dict[str, dict] = {}

    def _warnings(self) -> list[str]:
        warnings = []
        for text in (CONFIG_WARNING_BN, SECRET_WARNING_BN,
                     MOCK_WARNING_BN):
            if text and text not in warnings:
                warnings.append(text)
        try:
            import shop_config
            if shop_config.CONFIG_WARNING_BN:
                warnings.append(shop_config.CONFIG_WARNING_BN)
        except Exception:
            pass
        try:
            import print_agent
            if print_agent.CONFIG_WARNING_BN:
                warnings.append(print_agent.CONFIG_WARNING_BN)
        except Exception:
            pass
        if self.engine.cloud_sync is not None and \
                self.engine.cloud_sync.settings_warning_bn:
            warnings.append(
                self.engine.cloud_sync.settings_warning_bn)
        cfg = load_desktop_config()
        if cfg.get("lan_enabled", True) and cfg.get("cloud_url"):
            warnings.append(
                "LAN (দোকানের WiFi) চালু আছে — ক্লাউড ব্যবহার "
                "করলে সেটিংস থেকে LAN বন্ধ রাখা নিরাপদ, নাহলে "
                "একই WiFi-র সবাই ক্রেতার page খুলতে পারবে।")
        return warnings

    def _preflight_cached(self) -> list[dict]:
        """D7+D11: preflight (Sumatra/Word/printer/VC++) for the
        operator panel, cached 60s and refreshed in background so
        the 15s panel poll never blocks on printer enumeration."""
        stamp, checks = self._preflight_cache
        if time.time() - stamp < 60 and checks:
            return checks
        if checks:      # stale: refresh behind, answer now
            def refresh():
                try:
                    self._preflight_cache = (
                        time.time(),
                        preflight_checks(self.engine.port,
                                         check_port=False))
                except Exception:
                    pass
            threading.Thread(target=refresh, daemon=True).start()
            return checks
        checks = preflight_checks(self.engine.port,
                                  check_port=False)
        self._preflight_cache = (time.time(), checks)
        return checks

    def info(self) -> dict:
        url = customer_url(self.engine.port)
        ai_today = {}
        try:
            import ai_security
            import shop_config
            ai_today = ai_security.ai_today_summary(shop_config.load())
        except Exception:
            pass
        agent = {}
        try:
            import print_agent
            agent = print_agent.agent_status()
        except Exception:
            pass
        preflight = self._preflight_cached()
        return {"customer_url": url, "qr": qr_data_uri(url),
                "version": VERSION,
                "mock_print": bool(self.engine.cfg.get("mock_print")),
                "preflight": preflight,
                "logo": logo_data_uri(),
                "panel_url": f"http://127.0.0.1:{self.engine.port}/queue",
                "agent_status": self.engine.agent_status,
                "agent": agent,
                "cloud_status": self.engine.cloud_status,
                "cloud": (self.engine.cloud_sync.status_dict()
                          if self.engine.cloud_sync else None),
                "printer": load_desktop_config().get("printer") or "",
                "ai_today": ai_today,
                "warnings": self._warnings()
                + [w for w in preflight_warnings_bn(preflight)
                   if w not in self._warnings()]}

    # Settings PIN gate: prices/PIN/AI key must not be changeable
    # by anyone standing at the shop PC. Unlock lasts 10 minutes;
    # 5 wrong PINs lock the gate for a minute.
    def _settings_unlocked(self) -> bool:
        if not apply_secrets_to_env()["shop_pin"]:
            return True       # no PIN yet: allow setting one
        return time.time() < self._settings_unlocked_until

    # D3: the PIN gate lives in EVERY sensitive Api method, not
    # only in which window was opened — the same Api object is
    # bound to shell/settings/wizard windows alike.
    LOCKED_BN = ("সেটিংস PIN দিয়ে বন্ধ। আগে সেটিংস খুলে PIN "
                 "দিন (১০ মিনিট খোলা থাকে)।")

    def _gate(self) -> str:
        """'' if the caller may proceed, else Bangla lock error."""
        return "" if self._settings_unlocked() else self.LOCKED_BN

    def _grant_unlock(self, minutes: float = 10) -> None:
        self._settings_unlocked_until = time.time() + minutes * 60
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
        # D3: when the unlock expires, an open Settings window
        # closes itself — Save cannot keep working forever.
        self._expiry_timer = threading.Timer(
            minutes * 60, self._expire_unlock)
        self._expiry_timer.daemon = True
        self._expiry_timer.start()

    def _expire_unlock(self) -> None:
        if time.time() < self._settings_unlocked_until:
            return
        # Settings AND operator-tools windows close on expiry; a
        # tools job already running keeps its saved progress and
        # can be reopened after PIN (done pages are not re-paid).
        for kind in ("settings", "tools"):
            win = self._windows.pop(kind, None)
            if win is not None:
                log("PIN-এর মেয়াদ শেষ — PIN-বন্ধ window বন্ধ "
                    "করা হয়েছে।")
                try:
                    win.destroy()
                except Exception:
                    pass

    def _show_window(self, kind: str, title: str, html: str,
                     **kwargs):
        """D3 dedupe: one window per kind; re-opening shows the
        existing one instead of stacking duplicates."""
        import webview
        existing = self._windows.get(kind)
        if existing is not None:
            try:
                existing.show()
                existing.restore()
                return existing
            except Exception:
                self._windows.pop(kind, None)
        win = webview.create_window(title, html=html, js_api=self,
                                    **kwargs)
        self._windows[kind] = win
        try:
            win.events.closed += \
                lambda: self._windows.pop(kind, None)
        except Exception:
            pass
        return win

    def verify_settings_pin(self, pin: str) -> str:
        now = time.time()
        if now < self._pin_locked_until:
            return "অনেকবার ভুল PIN হয়েছে। একটু পরে আবার চেষ্টা করুন।"
        expected = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip()
        if expected and hmac.compare_digest(
                str(pin or "").strip(), expected):
            self._pin_failures = 0
            self._grant_unlock()
            log("PIN দিয়ে খোলা হয়েছে।")
            pin_win = self._windows.pop("pin", None)
            dest, self._pin_next = self._pin_next, "settings"
            if dest == "tools":
                self.open_operator_tools()
            else:
                self.open_settings()
            if pin_win is not None:
                try:
                    pin_win.destroy()
                except Exception:
                    pass
            return "ঠিক আছে, খুলছে।"
        self._pin_failures += 1
        log("Settings-এ ভুল PIN দেওয়া হয়েছে।")
        if self._pin_failures >= 5:
            self._pin_failures = 0
            self._pin_locked_until = now + 60
            return "অনেকবার ভুল PIN হয়েছে। এক মিনিট পরে চেষ্টা করুন।"
        return "PIN ঠিক নয়। আবার দিন।"

    def open_settings(self):
        if not self._settings_unlocked():
            self._pin_next = "settings"
            self._show_window("pin", "PIN দিন", PIN_HTML,
                              width=440, height=520)
            return
        # Window sized to the 720px design (was 520: cramped).
        self._show_window("settings", "সেটিংস", SETTINGS_HTML,
                          width=760, height=880, min_size=(560, 600))

    def open_qr(self):
        self._show_window("qr", "QR পোস্টার", QR_HTML,
                          width=480, height=680)

    # ---- operator-only tools (Sprint 5: handwriting / voice) ----
    # Stricter than the settings gate: _settings_unlocked() allows
    # the no-PIN first run (so a PIN can be set), but these tools
    # must NEVER open without a PIN. Every public method below
    # re-checks _tools_gate() itself (same Api object is bound to
    # shell/settings/tools windows alike).
    TOOLS_NO_PIN_BN = ("আগে দোকানের PIN বসান: সেটিংস খুলে PIN "
                       "দিয়ে সেভ করুন। PIN ছাড়া হাতে লেখা / বলে "
                       "লিখুন টুল খুলবে না।")
    TOOLS_LOCKED_BN = ("এই টুল PIN দিয়ে বন্ধ। PIN দিয়ে খুলুন "
                       "(১০ মিনিট খোলা থাকে)।")
    TOOLS_BUSY_BN = ("এই কাজটি এখন চলছে; শেষ হওয়া পর্যন্ত "
                     "অপেক্ষা করুন।")

    def _tools_gate(self) -> str:
        """'' only when a PIN exists AND the unlock is still live."""
        if not apply_secrets_to_env()["shop_pin"]:
            return self.TOOLS_NO_PIN_BN
        if time.time() >= self._settings_unlocked_until:
            return self.TOOLS_LOCKED_BN
        return ""

    def _operator_store(self):
        """Lazy JobStore(HOME/'operator-tools'), one per Api.

        Short store calls run under _op_lock; the long start /
        transcribe run in a worker thread WITHOUT that lock so
        progress polling (op_get_job, atomic job.json reads) never
        blocks. Mutating a job that is running is refused, so the
        worker's in-memory job can never overwrite an edit.
        """
        with self._op_lock:
            if self._op_store is None:
                import operator_tools
                self._op_module = operator_tools
                self._op_store = operator_tools.JobStore(
                    HOME / "operator-tools",
                    model=lambda: selected_operator_model("vision"),
                    audio_model=lambda: selected_operator_model(
                        "voice"),
                    text_model=lambda: selected_operator_model(
                        "voice"))
            return self._op_store

    def _op_fail(self, exc: Exception) -> dict:
        try:
            import operator_tools
            if isinstance(exc, operator_tools.OperatorError):
                return {"ok": False, "error_bn": str(exc)}
        except Exception:
            pass
        # Type only: never log page text / audio / key material.
        log(f"operator tools error: {type(exc).__name__}")
        return {"ok": False, "error_bn": (
            "সমস্যা হয়েছে; আবার চেষ্টা করুন। না হলে app বন্ধ করে "
            "আবার খুলুন।")}

    def _op_running(self, job_id) -> bool:
        with self._op_lock:
            run = self._op_runs.get(str(job_id)) or {}
            return bool(run.get("running"))

    def open_operator_tools(self) -> dict:
        gate = self._tools_gate()
        if gate:
            if gate == self.TOOLS_NO_PIN_BN:
                # No PIN set: Bangla message only, tools stay shut.
                return {"ok": False, "error_bn": gate}
            self._pin_next = "tools"
            self._show_window("pin", "PIN দিন", PIN_HTML,
                              width=440, height=520)
            return {"ok": True, "pin_required": True}
        self._show_window(
            "tools", "হাতে লেখা / বলে লিখুন — অপারেটরের টুল",
            TOOLS_HTML, width=1280, height=900,
            min_size=(980, 640))
        return {"ok": True}

    def op_list_jobs(self) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            with self._op_lock:
                store = self._operator_store()
                jobs = []
                for job in store.list_jobs():
                    pages = job.get("pages") or []
                    jobs.append({
                        "id": job.get("id"),
                        "name": job.get("name") or "",
                        "note": job.get("note") or "",
                        "kind": job.get("kind") or "handwriting",
                        "status": job.get("status") or "",
                        "created_at": job.get("created_at") or "",
                        "updated_at": job.get("updated_at") or "",
                        "pages": len(pages),
                        "chunks": len(job.get("chunks") or []),
                        "uncertain": sum(
                            1 for p in pages
                            for b in (p.get("blocks") or [])
                            if b.get("uncertain")),
                    })
                return {"ok": True, "jobs": jobs,
                        "daily_usage": store.daily_usage()}
        except Exception as exc:  # noqa: BLE001 - Bangla to UI
            return self._op_fail(exc)

    def op_get_models(self) -> dict:
        """Model dropdown data (catalog + saved + effective)."""
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            return {"ok": True,
                    "models": operator_model_settings()}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_save_models(self, data) -> dict:
        """Save the operator's model choice to settings.

        Persisted in desktop_config.json (non-secret). The store
        reads it fresh, so the next estimate uses the new model
        and any earlier cost confirmation no longer matches.
        """
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            updates, error = validate_operator_models(
                dict(data or {}))
            if error:
                return {"ok": False, "error_bn": error}
            if not updates:
                return {"ok": False, "error_bn": (
                    "Model বাছাই করা হয়নি।")}
            with self._op_lock:
                cfg = load_desktop_config()
                cfg.update(updates)
                save_desktop_config(cfg)
                self.engine.cfg = {**self.engine.cfg, **updates}
            return {"ok": True,
                    "models": operator_model_settings(),
                    "message_bn": (
                        "Model সেভ হয়েছে। খরচ আবার দেখে "
                        "নিশ্চিত করুন — আগের খরচের নিশ্চিতকরণ "
                        "আর চলবে না।")}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_create_job(self, name, note="", kind="handwriting") -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            with self._op_lock:
                job = self._operator_store().create_job(
                    name, note=note or "",
                    kind=kind or "handwriting")
            return {"ok": True, "job": job}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_get_job(self, job_id) -> dict:
        """Progress polling: job + worker run state + uncertain."""
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            store = self._operator_store()
            job = store.get_job(job_id)
            uncertain = (store.uncertain_blocks(job_id)
                         if (job.get("kind") or "handwriting")
                         == "handwriting" else [])
            with self._op_lock:
                run = dict(self._op_runs.get(str(job_id)) or
                           {"running": False, "summary": None,
                            "error_bn": ""})
            return {"ok": True, "job": job, "run": run,
                    "uncertain": uncertain}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    # Chunked upload: JS FileReader base64 arrives in slices so a
    # big page photo / audio chunk never crosses the bridge whole.
    def op_upload_begin(self, job_id, filename, kind) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if kind not in ("page", "audio"):
                return {"ok": False,
                        "error_bn": "আপলোডের ধরন ঠিক নেই।"}
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            store = self._operator_store()
            job = store.get_job(job_id)
            want = "handwriting" if kind == "page" else "voice"
            if (job.get("kind") or "handwriting") != want:
                return {"ok": False, "error_bn": (
                    "এই কাজে এই ধরনের ফাইল দেওয়া যাবে না।")}
            name = Path(str(filename or "")).name.strip()
            if not name:
                name = "page.jpg" if kind == "page" else "voice.webm"
            import uuid
            upload_id = uuid.uuid4().hex
            now = time.time()
            with self._op_lock:
                stale = [k for k, v in self._op_uploads.items()
                         if now - v["created"] > 1800]
                for k in stale:
                    self._op_uploads.pop(k, None)
                self._op_uploads[upload_id] = {
                    "job_id": str(job_id), "filename": name,
                    "kind": kind, "parts": [], "size": 0,
                    "created": now}
            return {"ok": True, "upload_id": upload_id}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_upload_chunk(self, upload_id, seq, data_b64) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            data = str(data_b64 or "")
            if len(data) > 1_500_000:
                return {"ok": False, "error_bn": (
                    "আপলোডের টুকরো অনেক বড়; আবার চেষ্টা করুন।")}
            with self._op_lock:
                session = self._op_uploads.get(str(upload_id))
                if session is None:
                    return {"ok": False, "error_bn": (
                        "আপলোডটি পাওয়া যাচ্ছে না; ফাইলটি আবার দিন।")}
                if int(seq) != len(session["parts"]):
                    return {"ok": False, "error_bn": (
                        "আপলোডের ক্রম মিলছে না; ফাইলটি আবার দিন।")}
                if session["size"] + len(data) > 48_000_000:
                    self._op_uploads.pop(str(upload_id), None)
                    return {"ok": False, "error_bn": (
                        "ফাইলটি অনেক বড়; ছোট করে আবার দিন।")}
                session["parts"].append(data)
                session["size"] += len(data)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_upload_finish(self, upload_id, duration_sec=0) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            with self._op_lock:
                session = self._op_uploads.pop(str(upload_id), None)
            if session is None:
                return {"ok": False, "error_bn": (
                    "আপলোডটি পাওয়া যাচ্ছে না; ফাইলটি আবার দিন।")}
            if self._op_running(session["job_id"]):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            try:
                raw = base64.b64decode(
                    "".join(session["parts"]), validate=True)
            except Exception:
                return {"ok": False, "error_bn": (
                    "ফাইলটি ঠিকভাবে আসেনি; আবার দিন।")}
            store = self._operator_store()
            with self._op_lock:
                if session["kind"] == "page":
                    added = store.add_pages(
                        session["job_id"],
                        [(session["filename"], raw)])
                    result = {"ok": True, "pages": added}
                else:
                    chunk = store.add_audio_chunk(
                        session["job_id"], session["filename"], raw,
                        duration_sec)
                    result = {"ok": True, "chunk": chunk}
                result["job"] = store.get_job(session["job_id"])
            return result
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_reorder_pages(self, job_id, ordered_page_ids) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                job = self._operator_store().reorder_pages(
                    job_id, list(ordered_page_ids or []))
            return {"ok": True, "job": job}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_remove_page(self, job_id, page_id) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                job = self._operator_store().remove_page(
                    job_id, page_id)
            return {"ok": True, "job": job}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_estimate(self, job_id) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            with self._op_lock:
                estimate = self._operator_store().estimate(job_id)
            return {"ok": True, "estimate": estimate}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def _op_start_run(self, job_id, confirmation_id, kind) -> dict:
        """Confirm-then-worker-thread; caller already gated.

        The confirmation is re-checked against a fresh estimate
        before the thread starts (store re-checks again inside
        start/transcribe), so a stale confirm makes no AI call.
        """
        if self._op_running(job_id):
            return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
        store = self._operator_store()
        with self._op_lock:
            estimate = (store.estimate(job_id) if kind == "handwriting"
                        else store.estimate_voice(job_id))
        if not confirmation_id or \
                confirmation_id != estimate["confirmation_id"]:
            return {"ok": False, "error_bn": (
                "খরচ নিশ্চিত করা হয়নি, তাই AI call যাবে না। আগে "
                "খরচ দেখে “খরচ নিশ্চিত করে শুরু করুন” চাপুন।")}
        with self._op_lock:
            self._op_runs[str(job_id)] = {
                "running": True, "kind": kind, "summary": None,
                "error_bn": "", "started_at": time.time()}
        worker = threading.Thread(
            target=self._op_run_worker,
            args=(str(job_id), kind, confirmation_id),
            daemon=True, name=f"operator-tools-{kind}")
        worker.start()
        return {"ok": True, "started": True, "job_id": str(job_id)}

    def _op_run_worker(self, job_id, kind, confirmation_id) -> None:
        summary, error_bn = None, ""
        try:
            store = self._operator_store()
            if kind == "handwriting":
                summary = store.start(
                    job_id, confirmation_id,
                    transport=self._op_transport)
            else:
                summary = store.transcribe(
                    job_id, confirmation_id,
                    transport=self._op_transport)
        except Exception as exc:  # noqa: BLE001 - Bangla to UI
            error_bn = self._op_fail(exc)["error_bn"]
        with self._op_lock:
            self._op_runs[str(job_id)] = {
                "running": False, "kind": kind, "summary": summary,
                "error_bn": error_bn, "finished_at": time.time()}
        log(f"operator tools {kind} job finished "
            f"({'error' if error_bn else 'ok'})")

    def op_start(self, job_id, confirmation_id) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            return self._op_start_run(
                job_id, confirmation_id, "handwriting")
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_page_image(self, job_id, page_id) -> dict:
        """Page photo as a data URI for side-by-side review.

        Downscaled preview (max 1600px JPEG) keeps the bridge
        light; the stored original is never touched.
        """
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            store = self._operator_store()
            job = store.get_job(job_id)
            page = next((p for p in job.get("pages") or []
                         if p.get("id") == page_id), None)
            if page is None:
                return {"ok": False, "error_bn": (
                    "ওই পাতাটি খুঁজে পাওয়া যাচ্ছে না।")}
            stored = str(page.get("stored") or "")
            if not stored or Path(stored).name != stored:
                return {"ok": False, "error_bn": (
                    "পাতার ছবি খুঁজে পাওয়া যাচ্ছে না।")}
            path = (store.root / "jobs" / str(job["id"]) / "pages"
                    / stored)
            raw = path.read_bytes()
            mime = {"JPEG": "image/jpeg", "PNG": "image/png",
                    "WEBP": "image/webp"}.get(
                        page.get("format"), "image/jpeg")
            try:
                import io
                from PIL import Image
                with Image.open(io.BytesIO(raw)) as img:
                    img = img.convert("RGB")
                    img.thumbnail((1600, 1600))
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=85)
                raw, mime = buf.getvalue(), "image/jpeg"
            except Exception:
                if len(raw) > 12 * 1024 * 1024:
                    return {"ok": False, "error_bn": (
                        "পাতার ছবিটি অনেক বড়, দেখানো যাচ্ছে না।")}
            return {"ok": True,
                    "img": f"data:{mime};base64," +
                    base64.b64encode(raw).decode("ascii")}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_update_block(self, job_id, page_id, block_id,
                        fields) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            if not isinstance(fields, dict) or not fields:
                return {"ok": False,
                        "error_bn": "বদলানোর লেখা দেওয়া হয়নি।"}
            with self._op_lock:
                block = self._operator_store().update_block(
                    job_id, page_id, block_id, **fields)
            return {"ok": True, "block": block}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_resolve_block(self, job_id, page_id, block_id,
                         text=None) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                block = self._operator_store().resolve_uncertain(
                    job_id, page_id, block_id,
                    text=None if text is None else str(text))
            return {"ok": True, "block": block}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_export(self, job_id, force=False) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                result = self._operator_store().export(
                    job_id, force=bool(force))
            return {"ok": True, "export": result}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_voice_estimate(self, job_id) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            with self._op_lock:
                estimate = self._operator_store().estimate_voice(
                    job_id)
            return {"ok": True, "estimate": estimate}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_voice_transcribe(self, job_id, confirmation_id) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            return self._op_start_run(
                job_id, confirmation_id, "voice")
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_voice_save_text(self, job_id, text) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                job = self._operator_store().update_voice_text(
                    job_id, str(text or ""))
            return {"ok": True, "job": job}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def op_voice_export(self, job_id, force=False) -> dict:
        gate = self._tools_gate()
        if gate:
            return {"ok": False, "error_bn": gate}
        try:
            if self._op_running(job_id):
                return {"ok": False, "error_bn": self.TOOLS_BUSY_BN}
            with self._op_lock:
                result = self._operator_store().export_voice(
                    job_id, force=bool(force))
            return {"ok": True, "export": result}
        except Exception as exc:  # noqa: BLE001
            return self._op_fail(exc)

    def get_settings(self) -> dict:
        gate = self._gate()          # D3
        if gate:
            return {"locked": True, "error_bn": gate,
                    "pin_set": True, "version": VERSION}
        import ai_security
        import print_agent
        import shop_config
        cfg = load_desktop_config()
        status = apply_secrets_to_env()
        shop = shop_config.load()
        # Distinguish "no printer installed" (empty list, no error)
        # from "printer list could not be read" (error shown in UI).
        # Virtual printers are hidden; the default is marked; a
        # saved printer that is not enumerated right now stays in
        # the list so Save cannot silently erase it.
        printers, printer_details, printer_error = [], [], ""
        # D11: enumerating printers can take 20s+20s on Windows
        # fallbacks; cache 30s so reopening Settings is instant
        # and the form never sits half-loaded overwriting typing
        # (the page also disables inputs until load finishes).
        stamp, cached = self._printer_cache
        if time.time() - stamp < 30 and cached[0] is not None:
            printers, printer_details, printer_error = (
                list(cached[0]), list(cached[1]), cached[2])
        else:
            try:
                printer_details = [p for p in
                                   print_agent.list_printers_detailed()
                                   if not p["virtual"]]
                printers = [p["name"] for p in printer_details]
            except Exception as exc:  # noqa: BLE001
                printer_error = str(exc)
            self._printer_cache = (time.time(), (
                list(printers), list(printer_details),
                printer_error))
        saved_printer = cfg.get("printer") or ""
        if saved_printer and saved_printer not in printers \
                and not printer_error:
            printers.append(saved_printer)
            printer_details.append(
                {"name": saved_printer, "default": False,
                 "virtual": False, "saved_missing": True})
        checks = self._preflight_cached()
        return {"locked": False, "version": VERSION,
                "lan_enabled": cfg.get("lan_enabled", True),
                "mock_print": bool(self.engine.cfg.get("mock_print")),
                "logo": logo_data_uri(),
                "shop_name": shop.get("shop_name") or "",
                "port": cfg["port"], "printer": saved_printer,
                "printers": printers,
                "printer_details": printer_details,
                "printer_error": printer_error,
                "autostart": cfg["autostart"],
                "minimize_to_tray": cfg["minimize_to_tray"],
                "pin_set": status["shop_pin"],
                "key_set": status["openrouter_key"],
                "openai_key_set": status["openai_key"],
                "ai_provider": os.environ.get("AI_PROVIDER", ""),
                "openai_model": os.environ.get("OPENAI_IMAGE_MODEL", ""),
                "openrouter_model": os.environ.get(
                    "OPENROUTER_IMAGE_MODEL", ""),
                "image_models": image_model_settings(),
                "operator_models": operator_model_settings(),
                "operator_vision_model":
                    cfg.get("operator_vision_model") or "",
                "operator_vision_custom_model":
                    cfg.get("operator_vision_custom_model") or "",
                "operator_voice_model":
                    cfg.get("operator_voice_model") or "",
                "operator_voice_custom_model":
                    cfg.get("operator_voice_custom_model") or "",
                "cloud_url": cfg.get("cloud_url") or "",
                "cloud_shop_id": cfg.get("cloud_shop_id") or "",
                "cloud_token_set": status["cloud_token"],
                "cloud_status": self.engine.cloud_status,
                "agent_status": self.engine.agent_status,
                "doc_bw_price_taka": shop.get("doc_bw_price_taka", 5),
                "doc_colour_price_taka":
                    shop.get("doc_colour_price_taka", 20),
                "prices_taka": {str(k): v for k, v in
                                shop["prices_taka"].items()},
                "ai_edit_price_taka": shop.get("ai_edit_price_taka", 2),
                "ai_daily_cap": shop.get("ai_daily_cap", 20),
                "ai_daily_budget_usd":
                    shop.get("ai_daily_budget_usd", 0.5),
                "ai_today": ai_security.ai_today_summary(shop),
                "preflight": checks,
                "warnings": self._warnings()
                + preflight_warnings_bn(checks)}

    def save_settings(self, data: dict) -> str:
        """Validate EVERYTHING first, then save transactionally.
        On any error nothing is saved and a Bangla message says
        what happened (D3 gate, D9 double-save, D15)."""
        gate = self._gate()
        if gate:
            return "ভুল: " + gate
        if not self._save_lock.acquire(blocking=False):
            return "সমস্যা: আগের save এখনো চলছে, একটু অপেক্ষা করুন।"
        try:
            return self._save_settings_locked(data)
        finally:
            self._save_lock.release()

    def _save_settings_locked(self, data: dict) -> str:
        import shop_config
        data = dict(data or {})
        cfg = load_desktop_config()
        shop = shop_config.load()
        clear = set(data.get("clear_secrets") or [])
        status = apply_secrets_to_env()
        errors: list[str] = []
        warnings: list[str] = []

        # ---- port (a bad port used to break the next start)
        port = cfg.get("port") or DEFAULT_PORT
        if data.get("port") is not None and data.get("port") != "":
            try:
                port = int(data["port"])
                if not 1024 <= port <= 65535:
                    errors.append(
                        "Port 1024 থেকে 65535-এর মধ্যে হতে হবে।")
            except (TypeError, ValueError):
                errors.append("Port-এ সংখ্যা বসান।")

        # ---- cloud URL must be https (token safety); URL and
        # shop ID go together, else the poster QR points nowhere.
        cloud_url = cfg.get("cloud_url") or ""
        cloud_shop_id = cfg.get("cloud_shop_id") or ""
        if "cloud_url" in data:
            cloud_url = str(data.get("cloud_url") or "").strip()
            error = validate_cloud_url(cloud_url)
            if error:
                errors.append(error)
            cloud_url = cloud_url.rstrip("/")
        if "cloud_shop_id" in data:
            cloud_shop_id = str(
                data.get("cloud_shop_id") or "").strip()
            error = validate_shop_id(cloud_shop_id)   # D14
            if error:
                errors.append(error)
        if bool(cloud_url) != bool(cloud_shop_id):
            errors.append(
                "Cloud URL আর Cloud shop ID দুটোই বসান, অথবা "
                "দুটোই ফাঁকা রাখুন (শুধু দোকানের WiFi)।")
        token_will_exist = (
            ("cloud_token" not in clear)
            and bool((data.get("cloud_token")
                      and not _is_mask(data["cloud_token"]))
                     or status["cloud_token"]))
        if cloud_url and cloud_shop_id and not token_will_exist:
            warnings.append(
                "Pairing token বসানো নেই বলে cloud sync চলবে না — "
                "poster-এর QR scan করলে order দোকানে আসবে না। "
                "Token বসান।")

        # ---- PIN length + confirm + clear warning (D4)
        typed_pin = data.get("shop_pin")
        if typed_pin and not _is_mask(typed_pin):
            if len(str(typed_pin).strip()) < 4:
                errors.append("PIN অন্তত ৪ অক্ষরের হতে হবে।")
            if len(str(typed_pin).strip()) > 64:
                errors.append("PIN অনেক লম্বা (সর্বোচ্চ ৬৪ অক্ষর)।")
            confirm = data.get("shop_pin_confirm")
            if confirm is not None and str(confirm).strip() \
                    != str(typed_pin).strip():
                errors.append(
                    "দুইবার লেখা PIN মিলছে না — ভুল PIN বসলে "
                    "সেটিংসে ঢোকা যাবে না। আবার লিখুন।")
        if "shop_pin" in clear and status["shop_pin"]:
            warnings.append(
                "PIN মুছে ফেলা হয়েছে — এখন সেটিংস ও AI অনুমোদন "
                "যে কেউ খুলতে পারবে, আর পরের বার setup wizard "
                "ফিরে আসবে। নতুন PIN বসানো ভালো।")

        # ---- AI provider must have its key, else AI silently
        # breaks after switching provider with stars in the field.
        provider = data.get("ai_provider")
        if provider is not None:
            provider = str(provider).strip().lower()
            if provider not in ("", "openai", "openrouter"):
                errors.append("AI provider ঠিক নয়।")
            elif provider:
                key_name = ("openai_key" if provider == "openai"
                            else "openrouter_key")
                typed = data.get(key_name)
                has_key = bool(
                    (typed and not _is_mask(typed))
                    or (status[key_name] and key_name not in clear))
                if not has_key:
                    errors.append(
                        f"{'OpenAI' if provider == 'openai' else 'OpenRouter'}"
                        " বেছে নেওয়া হয়েছে কিন্তু সেই key বসানো নেই। "
                        "Key paste করুন, অথবা AI এখন বন্ধ রাখুন।")

        # ---- prices: >= 0, 0 hides a quantity, blank = unchanged
        new_prices: dict[int, float] = {}
        prices = data.get("prices_taka") or {}
        if isinstance(prices, dict):
            for q in (4, 8, 12, 16, 20, 24):
                if str(q) not in prices and q not in prices:
                    continue
                value, error = _validate_number(
                    prices.get(str(q), prices.get(q)),
                    f"{q}টা ছবির দাম", 0, 100000)
                if error:
                    errors.append(error)
                elif value is not None and value != int(value):
                    errors.append(
                        f"{q}টা ছবির দাম পুরো টাকায় বসান "
                        "(ভগ্নাংশ টাকা হবে না)।")
                elif value is not None:
                    new_prices[q] = value
        money: dict[str, float] = {}
        for key, label in (
                ("doc_bw_price_taka", "সাদা-কালো পৃষ্ঠার দাম"),
                ("doc_colour_price_taka", "রঙিন পৃষ্ঠার দাম"),
                ("ai_edit_price_taka", "AI এডিটের বাড়তি টাকা")):
            if key in data:
                value, error = _validate_number(
                    data.get(key), label, 0, 100000)
                if error:
                    errors.append(error)
                elif value is not None and value != int(value):
                    errors.append(
                        f"{label} পুরো টাকায় বসান "
                        "(ভগ্নাংশ টাকা হবে না)।")
                elif value is not None:
                    money[key] = value
        ai_cap = ai_budget = None
        if "ai_daily_cap" in data:
            value, error = _validate_number(
                data.get("ai_daily_cap"), "AI দৈনিক সীমা", 0, 1000)
            if error:
                errors.append(error)
            elif value is not None:
                ai_cap = int(value)
        if "ai_daily_budget_usd" in data:
            value, error = _validate_number(
                data.get("ai_daily_budget_usd"),
                "AI দৈনিক বাজেট", 0, 100)
            if error:
                errors.append(error)
            elif value is not None:
                ai_budget = value
        if data.get("shop_name") is not None \
                and len(str(data["shop_name"])) > 80:
            errors.append("দোকানের নাম অনেক লম্বা (সর্বোচ্চ ৮০ অক্ষর)।")
        # D14: every photo price zero/hidden = customers see no
        # price at all; almost certainly a mistake.
        if new_prices:
            resulting = dict(shop["prices_taka"])
            for q, value in new_prices.items():
                if value == 0:
                    resulting.pop(q, None)
                else:
                    resulting[q] = value
            if not resulting:
                errors.append(
                    "সব ছবির দাম 0 করা যাবে না — অন্তত একটা "
                    "সংখ্যার দাম বসান।")
        # printer name sanity
        if data.get("printer") and (
                len(str(data["printer"])) > 200
                or any(ord(c) < 32 for c in str(data["printer"]))):
            errors.append("Printer-এর নাম ঠিক নয়।")

        model_updates, model_error = validate_operator_models(data)
        if model_error:
            errors.append(model_error)
        image_model = data.get("openrouter_model")
        if image_model is not None and str(image_model).strip():
            import operator_tools
            try:
                operator_tools.validate_model_id(
                    str(image_model).strip())
            except operator_tools.OperatorError:
                errors.append(
                    "ছবি এডিটের model-এর নাম ঠিক নেই। তালিকা "
                    "থেকে বাছুন, অথবা OpenRouter-এর model id "
                    "হুবহু লিখুন, যেমন "
                    "google/gemini-3.1-flash-image — মাঝখানে "
                    "ফাঁকা জায়গা রাখা যাবে না।")

        if errors:
            return "ভুল: " + " ".join(errors)

        # ---- printer: preserve the saved one when the list could
        # not be read / was empty (Save must not erase it); only an
        # explicit choice from a working list may clear it.
        printer = cfg.get("printer") or ""
        if "printer" in data:
            chosen = str(data.get("printer") or "").strip()
            if chosen:
                printer = chosen
            elif data.get("printer_list_ok"):
                printer = ""          # operator cleared it on purpose
            elif printer:
                warnings.append(
                    f"Printer তালিকা পড়া যায়নি বলে save করা "
                    f"printer ({printer}) আগেরটাই রাখা হয়েছে।")

        cloud_changed = (
            cloud_url != (cfg.get("cloud_url") or "")
            or cloud_shop_id != (cfg.get("cloud_shop_id") or "")
            or "cloud_token" in clear
            or bool(data.get("cloud_token")
                    and not _is_mask(data["cloud_token"])))
        lan_changed = ("lan_enabled" in data and bool(
            data["lan_enabled"]) != bool(cfg.get("lan_enabled", True)))
        cfg.update({
            "port": port, "printer": printer,
            "cloud_url": cloud_url, "cloud_shop_id": cloud_shop_id,
            "lan_enabled": bool(data["lan_enabled"])
            if "lan_enabled" in data else cfg.get("lan_enabled", True),
            "autostart": bool(data["autostart"])
            if "autostart" in data else cfg.get("autostart", False),
            "minimize_to_tray": bool(data["minimize_to_tray"])
            if "minimize_to_tray" in data
            else cfg.get("minimize_to_tray", True),
            **model_updates})
        # D2: mock stays in-memory for this run only; the file
        # always gets mock_print=false (save_desktop_config).
        mock_now = bool(self.engine.cfg.get("mock_print"))

        if data.get("shop_name") is not None:
            shop["shop_name"] = str(data.get("shop_name") or "").strip()
        for q, value in new_prices.items():
            # 0 = hide this quantity (stored as 0, load() drops it)
            shop["prices_taka"][q] = \
                int(value) if value == int(value) else value
        shop.update(money)
        if ai_cap is not None:
            shop["ai_daily_cap"] = ai_cap
        if ai_budget is not None:
            shop["ai_daily_budget_usd"] = ai_budget
        shop["printer"] = printer   # D12: single source, even empty

        secrets = {}
        # Stars in a secret field = "already saved, unchanged":
        # never overwrite the real secret with the mask. A newly
        # typed value replaces it. Intentional clearing is only via
        # the explicit clear_secrets list (Settings "মুছে ফেলুন"
        # tick) — empty/masked fields alone never delete a secret.
        for name in ("shop_pin", "openrouter_key", "openai_key",
                     "cloud_token"):
            if name in clear:
                secrets[name] = ""
            elif data.get(name) and not _is_mask(data[name]):
                secrets[name] = str(data[name]).strip()
        for name in ("openrouter_model", "openai_model", "ai_provider"):
            if data.get(name) is not None:
                secrets[name] = str(data[name]).strip()

        # D15 transactional: snapshot all three files first; if
        # any write fails, restore every file and say in Bangla
        # that nothing was saved (never half-new/half-old).
        files = (DESKTOP_CONFIG, shop_config.CONFIG_PATH,
                 SECRETS_PATH)
        snapshot = {f: (f.read_bytes() if f.is_file() else None)
                    for f in files}
        try:
            save_desktop_config(cfg)
            shop_config.save(shop)   # also scrubs plaintext PIN
            if secrets:
                save_secrets(secrets)
        except Exception as exc:  # noqa: BLE001
            for f, blob in snapshot.items():
                try:
                    if blob is None:
                        if f.is_file():
                            f.unlink()
                    else:
                        atomic_write_text(f, blob.decode("utf-8"))
                except Exception:
                    pass
            log(f"Settings save হয়নি, আগেরটা ফেরানো হয়েছে: {exc}")
            return (f"সমস্যা: save হয়নি ({exc})। কী save হয়েছে: "
                    "কিছুই না — আগের setting হুবহু ফিরিয়ে দেওয়া "
                    "হয়েছে। আবার চেষ্টা করুন।")
        cfg["mock_print"] = mock_now
        self.engine.cfg = cfg
        self._printer_cache = (0.0, (None,) * 3)
        self._preflight_cache = (0.0, [])

        for name, value in secrets.items():
            if value:
                os.environ[SECRET_ENV[name]] = value
            elif name in clear or name in (
                    "openrouter_model", "openai_model",
                    "ai_provider"):
                # D4: AI off / cleared secret must leave the env
                # NOW, not at next restart.
                os.environ.pop(SECRET_ENV[name], None)
        if secrets.get("shop_pin"):
            # Operator just set the PIN: authenticated session.
            self._grant_unlock()
        if SECRET_WARNING_BN:
            warnings.append(SECRET_WARNING_BN)

        try:
            note = set_autostart(cfg["autostart"])
        except Exception as exc:  # noqa: BLE001
            note = f"Autostart বদলানো যায়নি: {exc}"
        # Cloud settings changed: restart sync NOW so poster QR
        # and order connection match without an app restart.
        cloud_note = ""
        if cloud_changed:
            cloud_note = " " + self.engine.restart_cloud() + "।"
        port_note = ""
        if port != self.engine.port:
            port_note = (" Port বদলেছেন — app বন্ধ করে আবার চালু "
                         "করুন, আর আগের ছাপা পোস্টারের QR পুরনো "
                         "port-এ যাবে বলে নতুন পোস্টার ছাপুন।")
        if lan_changed:
            port_note += (" LAN বদলেছেন — app বন্ধ করে আবার "
                          "চালু করলে কার্যকর হবে।")
        warn_note = (" ⚠ " + " ⚠ ".join(warnings)) if warnings else ""
        log("Settings save হয়েছে।" + cloud_note + warn_note)
        return (f"Save হয়েছে। {note}।{cloud_note}{port_note}"
                f"{warn_note}")


    def make_poster(self) -> str:
        result = make_poster_files(self.engine.port)
        return f"পোস্টার তৈরি: {result['png']} আর {result['pdf']}"

    # ---- D8 setup tests (PIN-gated like settings; in the
    # first-run wizard there is no PIN yet, so they just work)
    def test_cloud(self, data: dict | None = None) -> str:
        gate = self._gate()
        if gate:
            return "সমস্যা: " + gate
        data = dict(data or {})
        cfg = load_desktop_config()
        apply_secrets_to_env()
        token = data.get("cloud_token")
        if not token or _is_mask(token):
            token = os.environ.get("PHOTO_PRINT_CLOUD_TOKEN", "")
        return cloud_ping(
            data.get("cloud_url") or cfg.get("cloud_url") or "",
            data.get("cloud_shop_id") or cfg.get("cloud_shop_id")
            or "", token)

    def test_ai_key(self, data: dict | None = None) -> str:
        gate = self._gate()
        if gate:
            return "সমস্যা: " + gate
        data = dict(data or {})
        apply_secrets_to_env()
        provider = (data.get("ai_provider")
                    or os.environ.get("AI_PROVIDER", ""))
        key = data.get("api_key")          # wizard field
        if not key or _is_mask(key):
            field = ("openai_key" if provider == "openai"
                     else "openrouter_key")
            key = data.get(field)
        if not key or _is_mask(key):
            key = os.environ.get(
                "OPENAI_API_KEY" if provider == "openai"
                else "OPENROUTER_API_KEY", "")
        return ai_key_ping(provider, key)

    def test_print(self, data: dict | None = None) -> str:
        gate = self._gate()
        if gate:
            return "সমস্যা: " + gate
        data = dict(data or {})
        printer = str(data.get("printer") or "").strip() \
            or (load_desktop_config().get("printer") or "")
        mock = bool(self.engine.cfg.get("mock_print"))
        if not printer and not mock:
            return ("সমস্যা: আগে printer বাছুন, তারপর পরীক্ষা "
                    "print দিন।")
        try:
            pdf = make_test_print_pdf()
            cfg = self.engine.agent_cfg()
            if printer:
                cfg["printer"] = printer
            import print_agent
            route = print_agent.print_pdf(cfg, pdf, mock=mock)
        except Exception as exc:  # noqa: BLE001
            return (f"সমস্যা: পরীক্ষা print হয়নি ({exc})। Printer "
                    "চালু, কাগজ আর cable/WiFi দেখুন।")
        if mock:
            return ("ঠিক আছে (TEST/mock): আসল কাগজে print হয়নি, "
                    f"route: {route}। ফাইল: {pdf}")
        return ("ঠিক আছে: পরীক্ষার পৃষ্ঠা printer-এ গেছে "
                f"({route})। বের হলে বাক্সটা মেপে দেখুন — "
                "৩৮ মিমি চওড়া আর ৪৮ মিমি লম্বা হতে হবে। "
                "মাপ না মিললে printer-এর scale 100% করুন।")

    def poster_preview(self, data: dict | None = None) -> dict:
        """Actual poster image for the wizard/QR window.

        PREVIEW ONLY — typing in the wizard must not silently save
        settings, half-typed PIN/key/token, or enable autostart
        (that was the old behaviour). With wizard data the preview
        QR/name are computed from the fields as typed, written to
        throwaway preview files; real saving happens only on
        "সেটআপ শেষ" / the explicit poster button. Returns a small
        JPEG data URI (full A4 PNG is too big for the bridge)."""
        if data:
            import qr_poster
            import shop_config
            shop = shop_config.load()
            cloud_url = str(data.get("cloud_url") or "").strip()
            cloud_shop_id = str(
                data.get("cloud_shop_id") or "").strip()
            if cloud_url and cloud_shop_id \
                    and not validate_cloud_url(cloud_url):
                url = cloud_url.rstrip("/") + f"/s/{cloud_shop_id}/"
            else:
                url = f"http://{lan_ip()}:{self.engine.port}/"
            name = str(data.get("shop_name")
                       or shop.get("shop_name") or "")
            result = qr_poster.make_poster(
                name, url, str(HOME / "poster-preview"),
                **poster_args(shop))   # preview == final (D8)
        else:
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
    def _wizard_save(self, data: dict) -> str:
        """Explicit save (finish / poster button only — never from
        preview typing). Autostart comes from the wizard checkbox,
        not silently forced on."""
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
        if "autostart" not in payload:
            payload["autostart"] = load_desktop_config().get(
                "autostart", False)
        payload.setdefault("minimize_to_tray", True)
        return self.save_settings(payload)

    def _wizard_gate(self, data: dict) -> str:
        """D3: wizard save/poster/finish are sensitive too. First
        run (no PIN) is open; once a PIN exists the operator must
        be unlocked, or type the current PIN in the wizard (setup
        was left unfinished) — masked stars never authenticate."""
        if self._settings_unlocked():
            return ""
        typed = str(data.get("shop_pin") or "").strip()
        expected = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip()
        if typed and not _is_mask(typed) and expected and \
                hmac.compare_digest(typed, expected):
            self._grant_unlock()
            return ""
        return ("আগে দোকানের PIN ঠিকমতো লিখুন — PIN বসানো আছে "
                "বলে তারকা (••••) দিয়ে সেটআপ বদলানো যাবে না।")

    def wizard_poster(self, data: dict) -> str:
        gate = self._wizard_gate(data)
        if gate:
            return "ভুল: " + gate
        saved = self._wizard_save(data)
        if saved.startswith("ভুল"):
            return saved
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
        gate = self._wizard_gate(data)
        if gate:
            return gate
        if not ((data.get("shop_pin") and not _is_mask(data["shop_pin"]))
                or apply_secrets_to_env()["shop_pin"]):
            return "আগে দোকানের PIN বসান (ধাপ ১)।"
        saved = self._wizard_save(data)
        if saved.startswith("ভুল"):
            return saved
        cfg = load_desktop_config()
        cfg["setup_done"] = True
        save_desktop_config(cfg)
        cfg["mock_print"] = bool(self.engine.cfg.get("mock_print"))
        self.engine.cfg = cfg
        # The operator is now authenticated by having just set the
        # PIN; Settings stays unlocked for this session window.
        self._grant_unlock()
        make_poster_files(self.engine.port)
        import webview
        panel = webview.create_window(
            "FormPilot AI — অপারেটর প্যানেল", html=SHELL_HTML,
            js_api=self, width=1180, height=820, min_size=(900, 600),
            maximized=True)
        _wire_window(self.engine, self, panel)
        if self.window is not None:
            self.window.destroy()
        self.window = panel
        return "সেটআপ শেষ। অপারেটর প্যানেল খুলছে।"


def run_gui(engine: Engine, lock: socket.socket | None = None) -> None:
    try:
        import webview
    except ImportError:
        raise SystemExit(
            "PyWebView বসানো নেই। Windows-এ: pip install -r "
            "requirements-desktop.txt (build_windows.bat এটা করে)।")
    api = Api(engine)
    for warning in preflight_warnings_bn(
            preflight_checks(engine.port, check_port=False)):
        log("Preflight সতর্কতা: " + warning)
    if wizard_needed():
        window = webview.create_window(
            "FormPilot AI — প্রথমবার সেটআপ", html=WIZARD_HTML,
            js_api=api, width=680, height=920, min_size=(560, 640))

        def wizard_closing():
            # D9: closing the wizard quits the whole app — say so
            # instead of vanishing silently mid-setup.
            try:
                return bool(window.create_confirmation_dialog(
                    "সেটআপ শেষ হয়নি",
                    "সেটআপ শেষ না করে বন্ধ করলে app পুরোপুরি "
                    "বন্ধ হয়ে যাবে, ক্রেতার page-ও চলবে না। "
                    "সত্যিই বন্ধ করবেন?"))
            except Exception:
                return True
        window.events.closing += wizard_closing
    else:
        window = webview.create_window(
            "FormPilot AI — অপারেটর প্যানেল", html=SHELL_HTML,
            js_api=api, width=1180, height=820, min_size=(900, 600),
            maximized=True)
        _wire_window(engine, api, window)
    api.window = window
    if lock is not None:
        def _show():
            try:
                api.window.show()
                api.window.restore()
            except Exception:
                pass
        serve_show_requests(lock, _show)
    webview.start()


def _wire_window(engine: Engine, api: Api, window) -> None:
    """Tray + close-to-tray for the operator panel window."""
    tray = _start_tray(engine, api, window)

    def on_closing():
        cfg = load_desktop_config()
        if cfg.get("minimize_to_tray") and tray is not None:
            window.hide()          # shop keeps running in tray
            return False           # cancel the close
        reason = quit_needs_confirm(engine)   # D9
        if reason:
            try:
                if not window.create_confirmation_dialog(
                        "বন্ধ করবেন?", reason):
                    return False
            except Exception:
                pass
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
    img = None
    for cand in (Path(getattr(sys, "_MEIPASS", "")) / "assets"
                 / "logo.png",
                 Path(__file__).resolve().parent / "assets"
                 / "logo.png"):
        try:
            if cand.is_file():
                img = Image.open(cand).convert("RGBA")
                img.thumbnail((64, 64))
                break
        except Exception:
            img = None
    if img is None:
        img = Image.new("RGB", (64, 64), (22, 101, 52))
        d = ImageDraw.Draw(img)
        d.rectangle([14, 10, 50, 54], fill="white")
        d.rectangle([20, 18, 44, 38], fill=(22, 101, 52))

    def show(icon=None, item=None):
        try:
            window.show()
            window.restore()
        except Exception:
            pass

    def quit_app(icon, item):
        # D9: never kill a print mid-run without asking.
        reason = quit_needs_confirm(engine)
        if reason and sys.platform.startswith("win"):
            try:
                import ctypes
                # MB_YESNO | MB_ICONWARNING; IDYES = 6
                answer = ctypes.windll.user32.MessageBoxW(
                    0, reason, "FormPilot AI বন্ধ করবেন?", 0x24)
                if answer != 6:
                    log("বন্ধ করা বাতিল (print চলছিল)।")
                    return
            except Exception:
                pass
        elif reason:
            log("সতর্কতা: " + reason)
        # Quit must really quit: stop tray+engine, destroy the
        # window, and force-exit if webview lingers.
        log("Tray থেকে app বন্ধ করা হচ্ছে।")
        try:
            icon.stop()
        except Exception:
            pass
        engine.stop()
        try:
            window.destroy()
        except Exception:
            pass
        threading.Timer(3.0, lambda: os._exit(0)).start()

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
    tray_thread = threading.Thread(target=icon.run, daemon=True,
                                   name="tray")
    tray_thread.start()
    # D9 verify: if the tray icon died at startup, closing the
    # window must quit normally — never hide into a tray that
    # does not exist with no way back.
    tray_thread.join(timeout=0.6)
    if not tray_thread.is_alive():
        log("Tray icon চালু হয়নি — close চাপলে app বন্ধ হবে।")
        return None
    return icon


# ------------------------------------------------------------------ main
def acquire_single_instance() -> socket.socket | None:
    """Second double-click must not start a second server."""
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
        lock.listen(5)
        return lock
    except OSError:
        lock.close()
        return None


def serve_show_requests(lock: socket.socket, show) -> None:
    """First instance: a second double-click connects here and the
    existing window comes to the front instead of nothing
    happening invisibly."""
    def loop():
        while True:
            try:
                conn, _ = lock.accept()
            except OSError:
                return
            try:
                data = conn.recv(64)
                if b"SHOW" in data:
                    log("দ্বিতীয়বার চালু করা হয়েছে — আগের window "
                        "সামনে আনা হচ্ছে।")
                    show()
                    conn.sendall(b"OK\n")
            except Exception:
                pass
            finally:
                conn.close()
    threading.Thread(target=loop, daemon=True,
                     name="single-instance").start()


def ask_existing_instance_to_show() -> bool:
    """Second instance: ask the first to show its window."""
    try:
        with socket.create_connection(("127.0.0.1", LOCK_PORT),
                                      timeout=3) as conn:
            conn.sendall(b"SHOW\n")
            return b"OK" in conn.recv(64)
    except OSError:
        return False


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
    # Word COM worker child process (doc_print timeout/kill):
    # must run before argparse/single-instance lock.
    if len(sys.argv) > 1 and sys.argv[1] == "--word-worker":
        import doc_print
        raise SystemExit(doc_print.word_worker_main(sys.argv[2:]))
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
        # stdout carries ONLY the JSON result (server/agent logs
        # go to stderr) so build scripts/tests can parse it.
        import contextlib
        with contextlib.redirect_stdout(sys.stderr):
            result = headless_check(port)
        result["version"] = VERSION
        text = json.dumps(result, ensure_ascii=False, indent=2,
                          default=str)
        print(text)
        # Pkg3: the frozen windowed exe has no console, so the
        # build script verifies this file instead of stdout.
        try:
            HOME.mkdir(parents=True, exist_ok=True)
            atomic_write_text(HOME / "headless-check.json", text)
        except Exception:
            pass
        return
    lock = acquire_single_instance()
    if lock is None:
        if ask_existing_instance_to_show():
            print("App আগেই চলছিল — আগের window সামনে আনা হয়েছে।")
        else:
            show_message_bn(
                "FormPilot AI",
                "App আগেই চলছে (system tray-তে, ঘড়ির পাশে "
                "সবুজ icon)। সেখানে click করুন। দ্বিতীয়বার "
                "চালু করা হলো না।")
        return
    cfg = load_desktop_config()
    if args.port:
        cfg["port"] = args.port
    if args.mock_print:
        cfg["mock_print"] = True
    # Preflight in Bangla BEFORE anything invisible can fail:
    # critical problems (port busy, no WebView2) get a message
    # box; the rest are logged and shown in the panel/Settings.
    checks = preflight_checks(cfg.get("port") or DEFAULT_PORT)
    for check in checks:
        log(f"Preflight {check['name']}: "
            f"{'ঠিক' if check['ok'] else 'সমস্যা'} — {check['bn']}")
    critical = [c for c in checks if c["critical"] and not c["ok"]]
    heal_autostart()
    if critical:
        show_message_bn(
            "FormPilot AI চালু করা যায়নি",
            "\n".join(c["bn"] for c in critical)
            + f"\n\nবিস্তারিত log: {APP_LOG}")
        return
    engine = Engine(cfg)
    try:
        engine.start()
    except Exception as exc:  # noqa: BLE001 - operator must see it
        show_message_bn(
            "FormPilot AI চালু করা যায়নি",
            f"সমস্যা: {exc}\n\nPort {engine.port} অন্য কিছু ব্যবহার "
            f"করছে কিনা দেখুন। বিস্তারিত log: {APP_LOG}")
        return
    log(f"Customer page: {customer_url(engine.port)}")
    log("Operator panel: app window (no browser)")
    try:
        run_gui(engine, lock)
    except SystemExit as exc:
        show_message_bn("FormPilot AI", str(exc))
    except Exception as exc:  # noqa: BLE001
        show_message_bn(
            "FormPilot AI-এর window খোলা যায়নি",
            f"সমস্যা: {exc}\n\nWebView2 Runtime বসানো আছে কিনা "
            f"দেখুন। বিস্তারিত log: {APP_LOG}")
        engine.stop()


if __name__ == "__main__":
    main()

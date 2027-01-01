#!/usr/bin/env python3
"""Step 4: shop-PC print agent (Windows-friendly, stdlib only).

Runs on the shop PC next to the printer. It polls the server queue,
downloads each queued order's sheet PDF, prints it at 100% scale on
A4, and reports printing -> done/failed back to the server.

First run (once):   python print_agent.py --setup
  Lists installed printers, shopkeeper picks one; choice is saved in
  print_agent.json (server URL, printer, paper). The shop PIN is
  NEVER stored in that file (plaintext) — it comes from the desktop
  app's protected secrets via env PHOTO_PRINT_SHOP_PIN.
Normal run:         python print_agent.py
One pass only:      python print_agent.py --once
Mock (no printer):  python print_agent.py --once --mock
  Downloads the PDF and records what WOULD print; for testing only.

Printing routes:
  - Windows: SumatraPDF ONLY (free, recommended): exact 100% scale
    ("noscale"), paper forced A4, simplex, colour/monochrome forced.
       SumatraPDF.exe -print-to "<printer>" -print-settings
         "noscale,paper=A4,simplex,color,ignore-pdf-print-settings"
         -silent file.pdf
     Download: https://www.sumatrapdfreader.org/download-free-pdf-viewer
     Put SumatraPDF.exe in the SAME folder as PhotoPrintQR.exe
     (the guide says this; the agent now really looks there first),
     next to print_agent.py, or set "sumatra_path" in config.
     gsprint / Windows shell "printto" are NOT used anymore: their
     scale/paper/colour are unknown, so an order must never be
     reported "done" through them (DEEP-AUDIT D5). Without Sumatra
     the order fails loudly with Bangla instructions (blocker),
     it is never silently printed at the wrong size/colour.
  - Linux/CUPS: lp with media=A4, scaling=100, sides=one-sided and
    print-color-mode forced (same exactness contract).
After Sumatra submits, the Windows spooler is checked (when
pywin32 is available): "done" only once the job has left the
spooler; a job stuck/erroring in the spooler is reported as
"check the printer" and is NOT auto-retried (duplicate risk).

Queue safety (2026-12-31 update):
  - Every step is written to print_agent.log (the exe has no
    console, so the log file is how a failure is found).
  - A per-order ledger (agent_ledger.json) records copies done,
    so a crash/power cut mid-order resumes with only the copies
    still missing — never a silent double print, never a false
    "done" for a partial print.
  - Orders stuck in "printing" (crash/power) are recovered after
    a stale threshold instead of being stuck forever.
  - Printer offline / paper out / jam is checked before printing
    (when Windows reports it) and fails loudly in Bangla.
  - B/W orders are forced grayscale (file conversion and/or
    Sumatra "monochrome"); colour is never printed at B/W price.
  - Downloaded customer files in agent_downloads/ are auto-deleted
    when old (privacy + disk).

NOT verified on a real printer yet: physical size, 3mm side margin,
borderless photo mode must be checked on the shop printer with the
owner, step by step.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
CONFIG_PATH = BASE / "print_agent.json"
DOWNLOADS = BASE / "agent_downloads"
LOG_PATH = BASE / "print_agent.log"
LEDGER_PATH = BASE / "agent_ledger.json"
STATUS_PATH = BASE / "agent_status.json"

DEFAULTS = {
    "server_url": "http://127.0.0.1:8765",
    "printer": "",
    "paper": "A4",
    "poll_seconds": 5,
    "sumatra_path": "",
    "gsprint_path": "",   # kept for old configs; route no longer used
    "spooler_wait_seconds": 120,
    # NOTE: no shop_pin here anymore — plaintext PIN copies are
    # banned; env PHOTO_PRINT_SHOP_PIN (desktop DPAPI) only.
}

CONFIG_WARNING_BN = ""
LEDGER_WARNING_BN = ""
STALE_PRINTING_SECONDS = 15 * 60   # crash/power recovery threshold
MAX_ORDER_ATTEMPTS = 3             # then leave failed for operator
DOWNLOAD_MAX_AGE_SECONDS = 48 * 3600
LOG_MAX_BYTES = 2 * 1024 * 1024
MAX_COPIES = 50                    # D13: copies cap (server cap too)
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024   # D13: download size cap
CLAIM_TTL_SECONDS = 15 * 60        # S7: cross-process print claim
_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PAGES_TEXT_RE = re.compile(r"^[0-9][0-9,\- ]*$")


class LedgerCorruptError(RuntimeError):
    """Ledger unreadable: printing stops (fail closed) instead of
    silently reprinting every copy (DEEP-AUDIT D6)."""


class PrintUncertainError(RuntimeError):
    """A copy may already have printed but completion could not be
    confirmed/recorded. Never auto-retry: operator checks the
    printer first, then uses the queue retry button (S7/D5)."""


class SumatraMissingError(RuntimeError):
    """No exact print route on Windows: blocker, never a fallback
    route reported as done (DEEP-AUDIT D5)."""


def valid_order_id(order_id) -> bool:
    """Order ids become file names + URL parts: strict whitelist,
    no path traversal (D13)."""
    return isinstance(order_id, str) and bool(
        _ORDER_ID_RE.fullmatch(order_id))


def safe_copies(order: dict) -> int:
    """Copies as int within 1..MAX_COPIES; raises Bangla error."""
    try:
        copies = int(order.get("copies") or 1)
    except (TypeError, ValueError):
        raise RuntimeError("কপির সংখ্যা ঠিক নেই।") from None
    if copies < 1 or copies > MAX_COPIES:
        raise RuntimeError(
            f"কপির সংখ্যা ১–{MAX_COPIES}-এর মধ্যে হতে হবে "
            f"(এসেছে {copies})।")
    return copies


# ------------------------------------------------------- atomic writes
def atomic_write_bytes(path: Path, data: bytes) -> None:
    """temp file in same folder + fsync + os.replace, so a power
    cut can never leave a truncated ledger/config (D6)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-"
                         f"{threading.get_ident()}")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    try:  # fsync the directory so the rename itself survives
        fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass  # Windows: directory fsync unsupported, replace is atomic


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


# ------------------------------------------------------------ env scrub
_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
    "COMSPEC", "TEMP", "TMP", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "OS",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "HOME",
    "LANG", "LC_ALL", "TZ",
)


def scrubbed_env(extra: dict | None = None) -> dict:
    """Environment for child processes (Sumatra/PowerShell/lp):
    allowlist only — AI keys, shop PIN and cloud tokens in the
    parent env must never leak into a child (DEEP-AUDIT S2)."""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST
           if k in os.environ}
    if extra:
        env.update(extra)
    return env

_lock = threading.Lock()
_active_orders: set[str] = set()
_last_cleanup = [0.0]
_status = {"status_bn": "বন্ধ", "printer": "", "last_order": "",
           "last_error_bn": "", "last_success_at": "",
           "queued": 0, "printing": 0, "stuck_recovered": 0,
           "updated_at": ""}


# ------------------------------------------------------------------ log
def log(message: str) -> None:
    """Print + append to print_agent.log. Never log the PIN/key."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, flush=True)
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.is_file() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            tail = LOG_PATH.read_bytes()[-LOG_MAX_BYTES // 2:]
            LOG_PATH.write_bytes(tail)
        with _lock:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def agent_status() -> dict:
    """Live print-agent status for the operator panel."""
    return {**_status, "log_file": str(LOG_PATH),
            "config_warning_bn": CONFIG_WARNING_BN,
            "ledger_warning_bn": LEDGER_WARNING_BN}


def _set_status(**fields) -> None:
    _status.update(fields)
    _status["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        atomic_write_text(
            STATUS_PATH,
            json.dumps(agent_status(), ensure_ascii=False, indent=2))
    except Exception:
        pass


# ---------------------------------------------------------------- config
def load_config() -> dict:
    global CONFIG_WARNING_BN
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items()
                            if k in DEFAULTS})
                if str(data.get("shop_pin") or "").strip():
                    CONFIG_WARNING_BN = (
                        "print_agent.json-এ PIN খোলা লেখা ছিল — "
                        "সেটা আর ব্যবহার হবে না। Desktop app-এর "
                        "Settings থেকে PIN বসান।")
        except Exception:
            # Broken config: keep a copy + warn, never silently
            # reset the chosen printer/server.
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                shutil.copyfile(CONFIG_PATH, CONFIG_PATH.with_name(
                    f"{CONFIG_PATH.name}.broken-{stamp}"))
            except Exception:
                pass
            CONFIG_WARNING_BN = (
                "print_agent.json নষ্ট ছিল, তাই default চলছে। "
                "নষ্ট ফাইলটার copy রাখা হয়েছে; Settings থেকে "
                "printer আবার বেছে Save করুন।")
            log("সতর্কতা: " + CONFIG_WARNING_BN)
    return cfg


def save_config(cfg: dict) -> None:
    out = {k: cfg.get(k, DEFAULTS[k]) for k in DEFAULTS}
    # shop_pin deliberately dropped: no plaintext PIN copies.
    BASE.mkdir(parents=True, exist_ok=True)
    try:
        if CONFIG_PATH.is_file():
            shutil.copyfile(CONFIG_PATH, CONFIG_PATH.with_name(
                CONFIG_PATH.name + ".bak"))
    except Exception:
        pass
    atomic_write_text(CONFIG_PATH,
                      json.dumps(out, ensure_ascii=False, indent=2))


# --------------------------------------------------------------- printers
_VIRTUAL_MARKERS = (
    "print to pdf", "xps document writer", "onenote", "fax",
    "microsoft pdf", "adobe pdf", "pdfcreator", "cutepdf",
    "dopdf", "foxit pdf", "send to onenote",
)


def is_virtual_printer(name: str) -> bool:
    """PDF/XPS/OneNote/Fax 'printers' — hidden from the picker so
    the operator cannot accidentally send shop prints to a file."""
    low = (name or "").strip().lower()
    return any(marker in low for marker in _VIRTUAL_MARKERS)


def default_printer() -> str:
    if sys.platform.startswith("win"):
        try:
            import win32print
            return win32print.GetDefaultPrinter() or ""
        except Exception:
            pass
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-Printer | Where-Object Default).Name"],
                capture_output=True, text=True, timeout=20,
                env=scrubbed_env())
            return out.stdout.strip().splitlines()[0].strip() \
                if out.stdout.strip() else ""
        except Exception:
            return ""
    try:
        out = subprocess.run(["lpstat", "-d"], capture_output=True,
                             text=True, timeout=10,
                             env=scrubbed_env())
        # "system default destination: NAME"
        return out.stdout.rsplit(":", 1)[-1].strip() \
            if ":" in out.stdout else ""
    except Exception:
        return ""


def _all_printer_names() -> list[str]:
    if sys.platform.startswith("win"):
        try:
            import win32print  # pywin32, if installed
            flags = (win32print.PRINTER_ENUM_LOCAL
                     | win32print.PRINTER_ENUM_CONNECTIONS)
            return [p[2] for p in win32print.EnumPrinters(flags)]
        except Exception:
            pass
        for cmd in (["powershell", "-NoProfile", "-Command",
                     "Get-Printer | Select-Object -ExpandProperty Name"],
                    ["wmic", "printer", "get", "name"]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True,
                                     timeout=20, env=scrubbed_env())
                names = [ln.strip() for ln in out.stdout.splitlines()
                         if ln.strip() and ln.strip().lower() != "name"]
                if names:
                    return names
            except Exception:
                continue
        return []
    try:
        out = subprocess.run(["lpstat", "-a"], capture_output=True,
                             text=True, timeout=10,
                             env=scrubbed_env())
        return [ln.split()[0] for ln in out.stdout.splitlines()
                if ln.strip()]
    except Exception:
        return []


def list_printers_detailed() -> list[dict]:
    """[{name, default, virtual}] — virtual ones flagged so the UI
    can hide them; the Windows default is marked."""
    default = default_printer()
    return [{"name": name, "default": name == default,
             "virtual": is_virtual_printer(name)}
            for name in _all_printer_names()]


def list_printers() -> list[str]:
    """Real (non-virtual) installed printer names."""
    return [p["name"] for p in list_printers_detailed()
            if not p["virtual"]]


# Windows PRINTER_STATUS_* bits that mean "will not print now"
# (values per winspool.h; D5: PAUSED 0x1 was missing, so a paused
# printer spooled the job and the order was still marked done.
# Busy/printing/warming-up/toner-low deliberately do NOT block.)
_BAD_STATUS = {
    0x00000001: "printer pause করা আছে",
    0x00000002: "printer-এ সমস্যা দেখাচ্ছে (error)",
    0x00000004: "printer মুছে ফেলা হচ্ছে",
    0x00000008: "কাগজ আটকে গেছে (paper jam)",
    0x00000010: "printer-এ কাগজ নেই",
    0x00000040: "কাগজে সমস্যা (paper problem)",
    0x00000080: "printer offline আছে",
    0x00000800: "printer-এর output tray ভরে গেছে",
    0x00001000: "printer পাওয়া যাচ্ছে না",
    0x00040000: "printer-এ কালি/toner শেষ",
    0x00100000: "printer-এ হাতে কিছু ঠিক করতে হবে",
    0x00200000: "printer-এর memory শেষ",
    0x00400000: "printer-এর ঢাকনা খোলা",
}


def printer_ready(printer: str) -> tuple[bool, str]:
    """(ready, Bangla reason). Only a clearly-bad Windows status
    blocks printing; if status cannot be read we do not invent a
    failure (the print route itself will fail loudly then)."""
    if not printer:
        return False, "Printer বাছাই করা হয়নি। Settings থেকে বাছুন।"
    if sys.platform.startswith("win"):
        try:
            import win32print
            handle = win32print.OpenPrinter(printer)
            try:
                info = win32print.GetPrinter(handle, 2)
            finally:
                win32print.ClosePrinter(handle)
            status = int(info.get("Status") or 0)
            for bit, reason in _BAD_STATUS.items():
                if status & bit:
                    return False, (f"{reason} — ঠিক করে আবার "
                                   "চেষ্টা করুন।")
            return True, ""
        except Exception:
            return True, ""   # cannot read: let the route decide
    try:
        out = subprocess.run(["lpstat", "-p", printer],
                             capture_output=True, text=True, timeout=10,
                             env=scrubbed_env())
        text = (out.stdout + out.stderr).lower()
        if "disabled" in text or "not accepting" in text:
            return False, "Printer বন্ধ আছে — চালু করে আবার চেষ্টা করুন।"
        if "paused" in text:
            return False, ("Printer pause করা আছে — চালু করে আবার "
                           "চেষ্টা করুন।")
    except Exception:
        pass
    return True, ""


def setup(cfg: dict) -> dict:
    printers = list_printers()
    default = default_printer()
    print("Installed printers:")
    if printers:
        for i, name in enumerate(printers, 1):
            mark = " (Windows default)" if name == default else ""
            print(f"  {i}. {name}{mark}")
        choice = input("Pick printer number (or type exact name): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(printers):
            cfg["printer"] = printers[int(choice) - 1]
        elif choice:
            cfg["printer"] = choice
    else:
        print("  (none found automatically)")
        cfg["printer"] = input("Type printer name exactly: ").strip()
    url = input(f"Server URL [{cfg['server_url']}]: ").strip()
    if url:
        cfg["server_url"] = url.rstrip("/")
    print("PIN এখানে save হয় না (খোলা লেখা থাকত)। Desktop app-এর "
          "Settings থেকে PIN বসান।")
    paper = input(f"Paper [{cfg['paper']}]: ").strip()
    if paper:
        cfg["paper"] = paper
    save_config(cfg)
    print(f"Saved {CONFIG_PATH}: printer={cfg['printer']!r} "
          f"server={cfg['server_url']}")
    return cfg


# ---------------------------------------------------------------- server
def shop_headers(cfg: dict | None = None) -> dict:
    # Env only: a plaintext PIN in print_agent.json is not honoured.
    pin = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip()
    return {"X-Shop-Pin": pin} if pin else {}


def http_json(url: str, payload: dict | None = None,
              cfg: dict | None = None) -> dict:
    data = None
    headers = shop_headers(cfg)
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download(url: str, dest: Path, cfg: dict | None = None,
             max_bytes: int = MAX_DOWNLOAD_BYTES) -> None:
    """Streamed download with a hard size cap (D13), written to a
    .part file and atomically renamed only when complete — a
    truncated/huge response never replaces a good file."""
    req = urllib.request.Request(url, headers=shop_headers(cfg))
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            declared = resp.headers.get("Content-Length") \
                if getattr(resp, "headers", None) else None
            if declared and str(declared).isdigit() \
                    and int(declared) > max_bytes:
                raise RuntimeError(
                    "Download করা ফাইল অনেক বড় — print বন্ধ রাখা "
                    "হয়েছে।")
            total = 0
            with part.open("wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError(
                            "Download করা ফাইল অনেক বড় — print বন্ধ "
                            "রাখা হয়েছে।")
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)


def report(cfg: dict, order_id: str, status: str) -> None:
    if not valid_order_id(order_id):
        raise RuntimeError(f"Order id ঠিক নয়: {order_id!r}")
    http_json(f"{cfg['server_url']}/api/queue/"
              f"{urllib.parse.quote(order_id, safe='')}/status",
              {"status": status}, cfg)


# ----------------------------------------------------------------- tools
def exe_dir() -> Path:
    """Folder the operator sees: next to PhotoPrintQR.exe when
    frozen (the guide tells them to put SumatraPDF.exe there)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_tool(cfg: dict, key: str, names: list[str]) -> str | None:
    configured = cfg.get(key) or ""
    if configured and Path(configured).is_file():
        return configured
    # 1. exe folder (guide), 2. app-data BASE, 3. script folder,
    # 4. bundled _MEIPASS, 5. PATH, 6. Program Files etc.
    folders = [exe_dir(), BASE, Path(__file__).resolve().parent]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        folders.append(Path(meipass))
    for folder in folders:
        for name in names:
            local = folder / name
            if local.is_file():
                return str(local)
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if sys.platform.startswith("win"):
        for root in (os.environ.get("ProgramFiles", ""),
                     os.environ.get("ProgramFiles(x86)", ""),
                     os.environ.get("LOCALAPPDATA", "")):
            if not root:
                continue
            for name in names:
                for cand in Path(root).glob(f"*/{name}"):
                    return str(cand)
                direct = Path(root) / name
                if direct.is_file():
                    return str(direct)
    return None


FALLBACK = (
    "SumatraPDF পাওয়া যায়নি, তাই মাপ/রঙ নিশ্চিত করে print করা "
    "যাচ্ছে না — ভুল মাপে ছাপা ঠেকাতে print বন্ধ রাখা হয়েছে। "
    "SumatraPDF (free: "
    "https://www.sumatrapdfreader.org/download-free-pdf-viewer) "
    "নামিয়ে SumatraPDF.exe ফাইলটা PhotoPrintQR.exe-র একই folder-এ "
    "রাখুন, তারপর app আবার চালু করুন।"
)


def find_sumatra(cfg: dict) -> str | None:
    return find_tool(cfg, "sumatra_path",
                     ["SumatraPDF.exe", "SumatraPDF", "sumatrapdf"])


def sumatra_status(cfg: dict) -> dict:
    """For the operator panel (D5 blocker): is the exact print
    route available? Desktop panel should show blocker_bn in red
    BEFORE an order arrives, not only after one fails."""
    path = find_sumatra(cfg)
    if path:
        return {"found": True, "path": path, "blocker_bn": ""}
    if sys.platform.startswith("win"):
        return {"found": False, "path": "", "blocker_bn": FALLBACK}
    return {"found": False, "path": "",
            "blocker_bn": "" if shutil.which("lp") else FALLBACK}


def print_blocker_bn(cfg: dict, mock: bool = False) -> str:
    """Bangla blocker for the panel, '' when printing can work."""
    if mock:
        return ""
    if not (cfg.get("printer") or ""):
        return "Printer বাছাই করা হয়নি। Settings থেকে printer বাছুন।"
    return sumatra_status(cfg)["blocker_bn"]


_signature_cache: dict = {}


def verify_sumatra_signature(path: str):
    """(ok, detail): ok True = Authenticode valid + expected
    signer, False = planted/tampered exe (do not run), None =
    cannot check here (non-Windows / no PowerShell). S9."""
    if not sys.platform.startswith("win"):
        return None, "not-windows"
    try:
        st = Path(path).stat()
        key = (path, st.st_size, int(st.st_mtime))
    except Exception:
        return False, "missing"
    if key in _signature_cache:
        return _signature_cache[key]
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        result = (None, "no-powershell")
        _signature_cache[key] = result
        return result
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:QRPRINT_EXE; "
        "@{Status=[string]$s.Status; "
        "Subject=[string]$s.SignerCertificate.Subject} "
        "| ConvertTo-Json -Compress")
    try:
        out = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=30,
            env=scrubbed_env({"QRPRINT_EXE": path}))
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        result = (None, "check-failed")
        _signature_cache[key] = result
        return result
    status = str(data.get("Status") or "")
    subject = str(data.get("Subject") or "").lower()
    if status == "Valid" and ("kowalczyk" in subject
                              or "sumatra" in subject):
        result = (True, subject)
    elif status == "Valid":
        result = (False, f"unexpected signer: {subject}")
    else:
        result = (False, f"signature status: {status}")
    _signature_cache[key] = result
    return result


# Windows JOB_STATUS_* bits that mean the spooler job is stuck.
_JOB_BAD_STATUS = 0x0001 | 0x0002 | 0x0020 | 0x0040 | 0x0100 | 0x0200


def _spooler_jobs(printer: str):
    """{job_id: status} from the Windows spooler, or None when it
    cannot be read (non-Windows / no pywin32)."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import win32print
        handle = win32print.OpenPrinter(printer)
        try:
            jobs = win32print.EnumJobs(handle, 0, 999, 1)
        finally:
            win32print.ClosePrinter(handle)
        return {int(j["JobId"]): int(j.get("Status") or 0)
                for j in jobs}
    except Exception:
        return None


def _spooler_wait(printer: str, before: set | None,
                  timeout: float) -> str:
    """Wait until the job Sumatra submitted leaves the spooler
    (D5: done means printed, not merely submitted). Raises
    PrintUncertainError if the job errors or is still queued
    after the wait — operator checks the printer, no auto-retry
    (the job may still print). Returns a short state string."""
    if before is None:
        return "spooler-unchecked"
    deadline = time.time() + max(1.0, timeout)
    seen_new = False
    while True:
        jobs = _spooler_jobs(printer)
        if jobs is None:
            return "spooler-unchecked"
        new = {jid: st for jid, st in jobs.items()
               if jid not in before}
        if new:
            seen_new = True
            bad = [jid for jid, st in new.items()
                   if st & _JOB_BAD_STATUS]
            if bad:
                raise PrintUncertainError(
                    "Print printer-এর queue-তে আটকে/সমস্যায় আছে। "
                    "Printer দেখুন — কাগজ বের হলে order হয়ে গেছে "
                    "ধরুন, না বের হলে queue থেকে job মুছে তারপর "
                    "আবার print করুন। নিজে থেকে আবার ছাপা হবে না "
                    "(দ্বিগুণ print ঠেকাতে)।")
        elif seen_new:
            return "spooler-done"
        elif time.time() > deadline - max(1.0, timeout) + 3:
            # Sumatra already exited and no new job appeared:
            # it printed and left the spooler before we looked.
            return "spooler-clear"
        if time.time() >= deadline:
            raise PrintUncertainError(
                "Print অনেকক্ষণ printer-এর queue-তে আছে। Printer "
                "দেখুন — কাগজ বের হলে হয়ে গেছে ধরুন, না বের হলে "
                "queue থেকে job মুছে তারপর আবার print করুন। "
                "নিজে থেকে আবার ছাপা হবে না (দ্বিগুণ print ঠেকাতে)।")
        time.sleep(0.5)


def sumatra_print_settings(monochrome: bool) -> str:
    """Exact settings: 100% scale, A4 forced (S9), simplex,
    colour/monochrome forced (D5), PDF-embedded print prefs
    ignored so they cannot flip duplex/paper back."""
    colour = "monochrome" if monochrome else "color"
    return (f"noscale,paper=A4,simplex,{colour},"
            "ignore-pdf-print-settings")


def print_pdf(cfg: dict, pdf: Path, mock: bool = False,
              monochrome: bool = False) -> str:
    """Print at 100% scale on A4, simplex, colour forced.
    Returns route used; raises on failure. monochrome=True means
    the route MUST force B/W or raise — never colour at B/W
    price; colour orders likewise force colour (a B/W-default
    printer must not silently print a colour order in B/W).
    No gsprint/shell fallback: unknown scale is never "done"."""
    printer = cfg.get("printer") or ""
    if mock:
        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        log_path = DOWNLOADS / "mock_print.log"
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"MOCK print {pdf.name} -> printer={printer!r} "
                     f"paper=A4 scale=100% simplex "
                     f"monochrome={monochrome} "
                     f"bytes={pdf.stat().st_size}\n")
        return "mock"
    if not printer:
        raise RuntimeError("Printer বাছাই করা হয়নি। "
                           "Settings থেকে printer বাছুন।")
    ready, reason = printer_ready(printer)
    if not ready:
        raise RuntimeError(reason)

    sumatra = find_sumatra(cfg)
    if sumatra:
        ok, detail = verify_sumatra_signature(sumatra)
        if ok is False:
            raise SumatraMissingError(
                "SumatraPDF.exe-র signature মিলছে না (" + detail +
                ") — নিরাপত্তার জন্য চালানো হয়নি। আসল SumatraPDF "
                "নামিয়ে app-এর folder-এ রাখুন।")
        if ok is None and sys.platform.startswith("win"):
            log(f"সতর্কতা: SumatraPDF signature যাচাই করা যায়নি "
                f"({detail})")
        before = _spooler_jobs(printer)
        before_ids = set(before) if before is not None else None
        cmd = [sumatra, "-print-to", printer,
               "-print-settings", sumatra_print_settings(monochrome),
               "-silent", str(pdf)]
        subprocess.run(cmd, check=True, timeout=180,
                       env=scrubbed_env())
        try:
            wait = float(cfg.get("spooler_wait_seconds") or 120)
        except (TypeError, ValueError):
            wait = 120.0
        state = _spooler_wait(printer, before_ids, wait)
        return ("sumatrapdf" + ("-monochrome" if monochrome else "")
                + f" ({state})")

    if sys.platform.startswith("win"):
        # D5 blocker: never gsprint/shell-printto "done".
        raise SumatraMissingError(FALLBACK)
    lp = shutil.which("lp")
    if lp:
        cmd = [lp, "-d", printer, "-o", "media=A4",
               "-o", "scaling=100", "-o", "sides=one-sided",
               "-o", "print-color-mode="
               + ("monochrome" if monochrome else "color")]
        subprocess.run([*cmd, str(pdf)], check=True, timeout=180,
                       env=scrubbed_env())
        return "cups-lp" + ("-monochrome" if monochrome else "")
    raise SumatraMissingError(FALLBACK)


# ---------------------------------------------------------------- ledger
# S7: desktop app + standalone agent must never print the same
# order. A cross-process file lock guards every ledger read/write
# and the per-order claim; writes are atomic (D6).
_ledger_rlock = threading.RLock()
_ledger_local = threading.local()


@contextlib.contextmanager
def _ledger_lock():
    with _ledger_rlock:
        depth = getattr(_ledger_local, "depth", 0)
        if depth:
            _ledger_local.depth = depth + 1
            try:
                yield
            finally:
                _ledger_local.depth = depth
            return
        BASE.mkdir(parents=True, exist_ok=True)
        fh = (BASE / "agent_ledger.lock").open("a+")
        try:
            if sys.platform.startswith("win"):
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            _ledger_local.depth = 1
            try:
                yield
            finally:
                _ledger_local.depth = 0
                try:
                    if sys.platform.startswith("win"):
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(),
                                       msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
        finally:
            fh.close()


def _read_ledger_locked() -> dict:
    """Ledger from disk. Corrupt = backup + LedgerCorruptError
    (fail closed): silently returning {} would reprint every
    copy already printed (D6). Caller holds _ledger_lock."""
    global LEDGER_WARNING_BN
    if not LEDGER_PATH.is_file():
        return {}
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("ledger is not an object")
        return {k: v for k, v in data.items()
                if isinstance(v, dict)}
    except Exception:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = LEDGER_PATH.with_name(
            f"{LEDGER_PATH.name}.corrupt-{stamp}")
        try:
            if not backup.exists():
                shutil.copyfile(LEDGER_PATH, backup)
        except Exception:
            pass
        LEDGER_WARNING_BN = (
            "Print হিসাবের ফাইল (agent_ledger.json) নষ্ট হয়েছে, "
            "তাই দ্বিগুণ print ঠেকাতে print বন্ধ রাখা হয়েছে। "
            f"নষ্ট ফাইলের copy রাখা হয়েছে: {backup.name}। "
            "Printer-এ কোন order ছাপা হয়েছে দেখে, তারপর "
            "agent_ledger.json মুছে/সরিয়ে app আবার চালু করুন।")
        log("সতর্কতা: " + LEDGER_WARNING_BN)
        _set_status(last_error_bn=LEDGER_WARNING_BN,
                    status_bn="সমস্যা: print হিসাবের ফাইল নষ্ট")
        raise LedgerCorruptError(LEDGER_WARNING_BN) from None


def _load_ledger() -> dict:
    with _ledger_lock():
        return _read_ledger_locked()


def _merge_ledger(disk: dict, incoming: dict) -> dict:
    """Merge a possibly-stale in-memory ledger with disk state so
    one process can never erase another's copies_done/claim."""
    merged = {k: dict(v) for k, v in disk.items()}
    for oid, entry in incoming.items():
        old = merged.get(oid)
        if old is None:
            merged[oid] = dict(entry)
            continue
        combined = {**old, **entry}
        # copies_done only ever moves forward.
        combined["copies_done"] = max(
            int(old.get("copies_done") or 0),
            int(entry.get("copies_done") or 0))
        if old.get("needs_operator_check") and float(
                entry.get("operator_cleared_epoch") or 0) <= float(
                old.get("needs_operator_epoch") or 0):
            combined["needs_operator_check"] = True
        # A fresh claim by another process survives our stale copy.
        claim_epoch = float(old.get("claim_epoch") or 0)
        if old.get("claim_pid") not in (None, os.getpid()) and \
                time.time() - claim_epoch < CLAIM_TTL_SECONDS:
            combined["claim_pid"] = old["claim_pid"]
            combined["claim_epoch"] = claim_epoch
        merged[oid] = combined
    return merged


def _save_ledger(ledger: dict) -> None:
    """Atomic, locked, merged ledger write. Raises on failure —
    a silently lost ledger write is a double print (S7). The
    passed dict is updated in place with the merged state."""
    with _ledger_lock():
        disk = _read_ledger_locked() \
            if LEDGER_PATH.is_file() else {}
        merged = _merge_ledger(disk, ledger)
        # Keep unfinished / operator-check entries always, plus
        # the most recent 300 finished ones.
        keep = {k: v for k, v in merged.items()
                if not v.get("finished")
                or v.get("needs_operator_check")}
        finished = sorted(
            ((k, v) for k, v in merged.items() if k not in keep),
            key=lambda kv: kv[1].get("updated_epoch", 0))
        keep.update(dict(finished[-300:]))
        atomic_write_text(
            LEDGER_PATH,
            json.dumps(keep, ensure_ascii=False, indent=2))
        ledger.clear()
        ledger.update(keep)


def claim_order(oid: str, ledger: dict) -> bool:
    """Atomically claim one order for THIS process (S7). False
    when another live process claimed it recently — the caller
    skips it instead of double-printing."""
    with _ledger_lock():
        disk = _read_ledger_locked() \
            if LEDGER_PATH.is_file() else {}
        entry = disk.get(oid, {})
        claim_pid = entry.get("claim_pid")
        claim_epoch = float(entry.get("claim_epoch") or 0)
        if claim_pid not in (None, os.getpid()) and \
                time.time() - claim_epoch < CLAIM_TTL_SECONDS:
            log(f"Order {oid}: অন্য process print করছে "
                f"(pid {claim_pid}) — এখানে বাদ দেওয়া হলো")
            return False
        merged = _merge_ledger(disk, ledger)
        mine = merged.setdefault(oid, {})
        mine["claim_pid"] = os.getpid()
        mine["claim_epoch"] = time.time()
        mine["updated_epoch"] = time.time()
        atomic_write_text(
            LEDGER_PATH,
            json.dumps(merged, ensure_ascii=False, indent=2))
        ledger.clear()
        ledger.update(merged)
        return True


def release_claim(oid: str, ledger: dict) -> None:
    try:
        with _ledger_lock():
            disk = _read_ledger_locked() \
                if LEDGER_PATH.is_file() else {}
            merged = _merge_ledger(disk, ledger)
            entry = merged.get(oid)
            if entry and entry.get("claim_pid") == os.getpid():
                entry.pop("claim_pid", None)
                entry.pop("claim_epoch", None)
            atomic_write_text(
                LEDGER_PATH,
                json.dumps(merged, ensure_ascii=False, indent=2))
            ledger.clear()
            ledger.update(merged)
    except Exception:
        pass  # claim expires by TTL; never mask the print result


def cleanup_downloads(now: float | None = None,
                      max_age: float = DOWNLOAD_MAX_AGE_SECONDS) -> int:
    """Delete old customer files from agent_downloads/ (privacy +
    disk). Keeps the mock log. Returns files deleted."""
    now = time.time() if now is None else now
    deleted = 0
    try:
        for f in DOWNLOADS.iterdir():
            if f.is_file() and f.name != "mock_print.log" \
                    and now - f.stat().st_mtime > max_age:
                f.unlink(missing_ok=True)
                deleted += 1
    except Exception:
        pass
    if deleted:
        log(f"পুরোনো customer ফাইল মুছে ফেলা হয়েছে: {deleted}টা")
    return deleted


def _order_age_seconds(order: dict, now: float) -> float:
    for key in ("updated_at", "created_at"):
        text = str(order.get(key) or "")
        try:
            stamp = time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
            return max(0.0, now - stamp)
        except Exception:
            continue
    return float("inf")   # no timestamp: treat as stale


def _print_pdf_copies(cfg, pdf, copies_total, copies_done, mock,
                      monochrome, ledger, oid) -> tuple[int, str]:
    """Print remaining copies one by one, persisting progress
    after each. Raises with copies_done updated in the ledger."""
    route = ""
    for _ in range(copies_done, copies_total):
        route = print_pdf(cfg, pdf, mock=mock, monochrome=monochrome)
        copies_done += 1
        ledger[oid]["copies_done"] = copies_done
        ledger[oid]["updated_epoch"] = time.time()
        try:
            _save_ledger(ledger)
        except Exception as exc:
            # Copy printed but progress not recorded: auto-retry
            # would duplicate it. Operator checks first (S7).
            raise PrintUncertainError(
                "এক কপি ছাপা হয়েছে কিন্তু হিসাব save হয়নি "
                f"({exc})। Printer দেখে queue থেকে আবার print "
                "করুন — নিজে থেকে আবার ছাপা হবে না।") from None
    return copies_done, route


def _print_order(cfg: dict, order: dict, mock: bool,
                 ledger: dict) -> str:
    """Print one order (remaining copies only). Returns route.
    Raises on failure; ledger always reflects copies truly done."""
    oid = order.get("order_id")
    if not valid_order_id(oid):
        raise RuntimeError(f"Order id ঠিক নয়: {oid!r}")
    copies_total = safe_copies(order)
    entry = ledger.setdefault(oid, {})
    entry.update({"copies_total": copies_total,
                  "started_epoch": entry.get("started_epoch")
                  or time.time(),
                  "updated_epoch": time.time()})
    copies_done = min(int(entry.get("copies_done") or 0), copies_total)
    entry["copies_done"] = copies_done
    _save_ledger(ledger)
    if copies_done >= copies_total:
        return entry.get("route") or "already-printed"
    colour = bool(order.get("colour", True))
    DOWNLOADS.mkdir(parents=True, exist_ok=True)

    if order.get("source_file"):
        # Word order: print through Microsoft Word itself (exact
        # format, customer's page range), one copy at a time so a
        # failure mid-way knows exactly how many copies are done.
        import doc_print
        ext = Path(str(order["source_file"])).suffix.lower()
        if ext not in (".doc", ".docx"):
            raise RuntimeError("Word ফাইলের ধরন ঠিক নয়।")
        src = DOWNLOADS / f"{oid}{ext}"
        download(f"{cfg['server_url']}/api/queue/"
                 f"{urllib.parse.quote(oid, safe='')}/source",
                 src, cfg)
        if src.stat().st_size < 200:
            raise RuntimeError("Download করা Word ফাইল খালি।")
        pages = str(order.get("pages_text") or "").strip()
        if pages and not _PAGES_TEXT_RE.fullmatch(pages):
            raise RuntimeError("পৃষ্ঠার range ঠিক নয়।")
        if mock:
            with (DOWNLOADS / "mock_print.log").open(
                    "a", encoding="utf-8") as fh:
                fh.write(f"MOCK word-print {src.name} pages={pages} "
                         f"copies={copies_total - copies_done} "
                         f"colour={colour} "
                         f"printer={cfg.get('printer')!r}\n")
            entry["copies_done"] = copies_total
            _save_ledger(ledger)
            return "mock-word"
        if not cfg.get("printer"):
            raise RuntimeError("Printer বাছাই করা হয়নি। "
                               "Settings থেকে printer বাছুন।")
        ready, reason = printer_ready(cfg["printer"])
        if not ready:
            raise RuntimeError(reason)
        route = ""
        while copies_done < copies_total:
            try:
                route = doc_print.print_word_document(
                    src, cfg["printer"], pages, 1, colour)
            except Exception as word_exc:
                if copies_done > 0:
                    # Some copies already printed via Word: only
                    # the REMAINING copies may fall back to PDF,
                    # never reprint the done ones.
                    log(f"Order {oid}: Word-এ {copies_done}/"
                        f"{copies_total} কপি হয়েছে, বাকিগুলো PDF "
                        f"থেকে হবে। কারণ: {word_exc}")
                else:
                    log(f"Order {oid}: Word print হয়নি ({word_exc}); "
                        "PDF sheet থেকে হচ্ছে। "
                        + doc_print.WORD_FALLBACK_BN)
                pdf = DOWNLOADS / f"{oid}.pdf"
                download(f"{cfg['server_url']}/api/queue/"
                         f"{urllib.parse.quote(oid, safe='')}/pdf",
                         pdf, cfg)
                mono = False
                if not colour and not order.get("grayscale_done"):
                    gray = DOWNLOADS / f"{oid}-gray.pdf"
                    if doc_print.force_grayscale_pdf(pdf, gray):
                        pdf = gray
                    else:
                        mono = True   # route must force or raise
                copies_done, route = _print_pdf_copies(
                    cfg, pdf, copies_total, copies_done, mock=False,
                    monochrome=mono, ledger=ledger, oid=oid)
                route += " (PDF fallback, Word unavailable)"
                break
            copies_done += 1
            entry["copies_done"] = copies_done
            entry["updated_epoch"] = time.time()
            try:
                _save_ledger(ledger)
            except Exception as exc:
                raise PrintUncertainError(
                    "এক কপি ছাপা হয়েছে কিন্তু হিসাব save হয়নি "
                    f"({exc})। Printer দেখে queue থেকে আবার print "
                    "করুন — নিজে থেকে আবার ছাপা হবে না।") from None
        ledger[oid]["route"] = route
        _save_ledger(ledger)
        return route

    pdf = DOWNLOADS / f"{oid}.pdf"
    download(f"{cfg['server_url']}/api/queue/"
             f"{urllib.parse.quote(oid, safe='')}/pdf", pdf, cfg)
    if pdf.stat().st_size < 200 or pdf.read_bytes()[:4] != b"%PDF":
        raise RuntimeError("Download করা PDF ঠিক নেই/খালি।")
    mono = False
    if not colour and not order.get("grayscale_done"):
        # B/W order whose sheet is still colour (cloud/server had
        # no rasteriser): force grayscale here, on the shop PC.
        import doc_print
        gray = DOWNLOADS / f"{oid}-gray.pdf"
        if doc_print.force_grayscale_pdf(pdf, gray):
            pdf = gray
            log(f"Order {oid}: সাদা-কালোর জন্য PDF grayscale করা হয়েছে")
        else:
            mono = True       # Sumatra monochrome, or loud failure
    elif not colour:
        mono = True           # belt and braces on the route too
    copies_done, route = _print_pdf_copies(
        cfg, pdf, copies_total, copies_done, mock=mock,
        monochrome=mono, ledger=ledger, oid=oid)
    ledger[oid]["route"] = route
    _save_ledger(ledger)
    return route


# ------------------------------------------------------------------ loop
def process_once(cfg: dict, mock: bool = False,
                 now: float | None = None) -> int:
    """One poll: print queued orders, recover stale 'printing'
    orders (crash/power), retry partial prints (remaining copies
    only, limited attempts with backoff). Returns orders handled.
    An order is reported done ONLY when every copy printed."""
    now = time.time() if now is None else now
    if now - _last_cleanup[0] > 3600:
        _last_cleanup[0] = now
        cleanup_downloads(now)
    try:
        import doc_print
        note = doc_print.restore_leftover_devmode()
        if note:
            log(note)
    except Exception:
        pass
    data = http_json(f"{cfg['server_url']}/api/queue", cfg=cfg)
    orders = data.get("orders", [])
    try:
        ledger = _load_ledger()
    except LedgerCorruptError:
        return 0   # warning/status already set; fail closed (D6)
    todo = []
    for order in orders:
        oid, status = order.get("order_id"), order.get("status")
        if not valid_order_id(oid) or oid in _active_orders:
            if oid:
                log(f"Order id ঠিক নয়, বাদ দেওয়া হলো: {oid!r}")
            continue
        try:
            total = safe_copies(order)
        except RuntimeError as exc:
            log(f"Order {oid}: {exc} — বাদ দেওয়া হলো")
            continue
        entry = ledger.get(oid, {})
        if status == "queued":
            if entry.get("needs_operator_check"):
                # Operator pressed "আবার প্রিন্ট করুন" after
                # checking the printer: that clears the
                # no-auto-retry flag (D13 retry button).
                entry["needs_operator_check"] = False
                entry["operator_cleared_epoch"] = now
                entry["attempts"] = 0
                entry.pop("last_error", None)
                ledger[oid] = entry
                _save_ledger(ledger)
                log(f"Order {oid}: operator আবার print চেয়েছেন")
            todo.append(order)
        elif status == "printing" and \
                _order_age_seconds(order, now) > STALE_PRINTING_SECONDS \
                and not entry.get("needs_operator_check"):
            # Crash/power mid-print: recover instead of stuck
            # forever. Ledger says which copies are already done.
            log(f"Order {oid}: 'printing'-এ আটকে ছিল "
                f"({int(entry.get('copies_done') or 0)}/"
                f"{total} কপি হয়েছিল) — বাকিটা আবার চেষ্টা হচ্ছে")
            _status["stuck_recovered"] += 1
            todo.append(order)
        elif status == "failed" and oid in ledger \
                and not entry.get("needs_operator_check") \
                and int(entry.get("copies_done") or 0) < total \
                and int(entry.get("attempts") or 0) < MAX_ORDER_ATTEMPTS \
                and now >= float(entry.get("next_retry_epoch") or 0):
            # Transient failure (offline/paper) or partial print:
            # retry remaining copies only, limited attempts.
            # (Ledger entry required so old failed orders from
            # before this update do not suddenly print.
            # needs_operator_check orders NEVER auto-retry.)
            todo.append(order)
    blocker = print_blocker_bn(cfg, mock=mock)
    _set_status(printer=cfg.get("printer") or "",
                queued=sum(1 for o in orders
                           if o.get("status") == "queued"),
                printing=sum(1 for o in orders
                             if o.get("status") == "printing"),
                print_blocker_bn=blocker,
                status_bn=("mock print (test)" if mock else
                           blocker or
                           f"চলছে: {cfg.get('printer') or 'printer নেই'}"))
    handled = 0
    for order in todo:
        oid = order["order_id"]
        if not claim_order(oid, ledger):
            continue   # another process is printing it (S7)
        _active_orders.add(oid)
        entry = ledger.setdefault(oid, {})
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry.pop("last_error", None)   # stale error cleared (D13)
        try:
            _save_ledger(ledger)
        except Exception as exc:
            log(f"Order {oid}: হিসাব save হয়নি ({exc}) — "
                "print করা হয়নি")
            _active_orders.discard(oid)
            release_claim(oid, ledger)
            continue
        log(f"Order {oid}: {order.get('count')} photos/pages, "
            f"{order.get('preset_label')}, "
            f"copies={order.get('copies') or 1}, "
            f"colour={order.get('colour', True)}")
        try:
            report(cfg, oid, "printing")
            route = _print_order(cfg, order, mock, ledger)
            report(cfg, oid, "done")
            entry = ledger.setdefault(oid, {})
            entry["finished"] = True
            entry["needs_operator_check"] = False
            entry.pop("last_error", None)
            entry["updated_epoch"] = time.time()
            _save_ledger(ledger)
            log(f"Order {oid}: done via {route}")
            _set_status(last_order=oid, last_error_bn="",
                        status_bn=("mock print (test)" if mock else
                                   f"চলছে: {cfg.get('printer')}"),
                        last_success_at=time.strftime(
                            "%Y-%m-%d %H:%M:%S"))
        except Exception as exc:  # noqa: BLE001
            entry = ledger.setdefault(oid, {})
            done_copies = int(entry.get("copies_done") or 0)
            total = safe_copies(order)
            uncertain = isinstance(exc, PrintUncertainError)
            if uncertain:
                entry["needs_operator_check"] = True
                entry["needs_operator_epoch"] = now
            partial = ""
            if 0 < done_copies < total:
                partial = (f" ({done_copies}/{total} কপি হয়েছে, "
                           + ("printer দেখে queue থেকে আবার "
                              "print করুন)"
                              if uncertain else
                              "বাকি আবার চেষ্টা হবে)"
                              if entry["attempts"] < MAX_ORDER_ATTEMPTS
                              else "বাকি কপি হাতে print করুন)"))
            message = f"Order {oid} print হয়নি: {exc}{partial}"
            log(message)
            entry["last_error"] = str(exc)
            entry["next_retry_epoch"] = (
                now + 10 * 365 * 24 * 3600 if uncertain
                else now + 60 * entry["attempts"])
            entry["updated_epoch"] = time.time()
            try:
                _save_ledger(ledger)
            except Exception:
                log(f"Order {oid}: ব্যর্থতার হিসাবও save হয়নি")
            _set_status(last_order=oid, last_error_bn=message,
                        status_bn=f"সমস্যা: {exc}")
            try:
                report(cfg, oid, "failed")
            except Exception:
                pass
        finally:
            _active_orders.discard(oid)
            release_claim(oid, ledger)
        handled += 1
    return handled

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--setup", action="store_true",
                    help="list printers, pick one, save config")
    ap.add_argument("--list-printers", action="store_true")
    ap.add_argument("--once", action="store_true", help="one poll, then exit")
    ap.add_argument("--mock", action="store_true",
                    help="test without a real printer (logs only)")
    ap.add_argument("--server", help="override server URL")
    ap.add_argument("--printer", help="override printer name")
    args = ap.parse_args()

    cfg = load_config()
    if CONFIG_WARNING_BN:
        print("সতর্কতা: " + CONFIG_WARNING_BN)
    if args.server:
        cfg["server_url"] = args.server.rstrip("/")
    if args.printer:
        cfg["printer"] = args.printer
    if args.list_printers:
        for p in list_printers_detailed():
            marks = "".join([" (default)" if p["default"] else "",
                             " (virtual)" if p["virtual"] else ""])
            print(p["name"] + marks)
        return
    if args.setup:
        setup(cfg)
        return
    if not cfg.get("printer") and not args.mock:
        print("Printer বাছাই করা হয়নি। চালান: "
              "python print_agent.py --setup")
        print(FALLBACK)
        return
    log(f"Print agent চালু: server={cfg['server_url']} "
        f"printer={cfg.get('printer')!r} mock={args.mock}")
    while True:
        try:
            process_once(cfg, mock=args.mock)
        except Exception as exc:  # noqa: BLE001 - keep polling
            log(f"Poll সমস্যা: {exc}")
            _set_status(status_bn=f"সমস্যা: {exc}",
                        last_error_bn=str(exc))
        if args.once:
            break
        time.sleep(int(cfg.get("poll_seconds") or 5))


if __name__ == "__main__":
    main()

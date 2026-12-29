#!/usr/bin/env python3
"""Step 4: shop-PC print agent (Windows-friendly, stdlib only).

Runs on the shop PC next to the printer. It polls the server queue,
downloads each queued order's sheet PDF, prints it at 100% scale on
A4, and reports printing -> done/failed back to the server.

First run (once):   python print_agent.py --setup
  Lists installed printers, shopkeeper picks one; choice is saved in
  print_agent.json next to this file (server URL, printer, paper).
Normal run:         python print_agent.py
One pass only:      python print_agent.py --once
Mock (no printer):  python print_agent.py --once --mock
  Downloads the PDF and records what WOULD print; for testing only.

Printing routes on Windows, in order of preference:
  1. SumatraPDF (free, recommended): exact 100% scale ("noscale").
       SumatraPDF.exe -print-to "<printer>" -print-settings "noscale,paper=A4" -silent file.pdf
     Download: https://www.sumatrapdfreader.org/download-free-pdf-viewer
     Put SumatraPDF.exe next to this file or set "sumatra_path" in config.
  2. gsprint (Ghostscript): gsprint -printer "<printer>" file.pdf
  3. Windows shell "printto" (needs a PDF app registered; scale is
     whatever that app defaults to -- verify size on paper!).
If none is available the agent reports the order failed and prints
clear fallback instructions instead of pretending it printed.

NOT verified on a real printer yet: physical size, 3mm side margin,
borderless photo mode must be checked on the shop printer with the
owner, step by step.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
CONFIG_PATH = BASE / "print_agent.json"
DOWNLOADS = BASE / "agent_downloads"

DEFAULTS = {
    "server_url": "http://127.0.0.1:8765",
    "printer": "",
    "paper": "A4",
    "poll_seconds": 5,
    "sumatra_path": "",
    "gsprint_path": "",
    "shop_pin": "",  # same PIN as server; env PHOTO_PRINT_SHOP_PIN wins
}


# ---------------------------------------------------------------- config
def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")


# --------------------------------------------------------------- printers
def list_printers() -> list[str]:
    """Installed printer names. Windows first, Linux fallback (dev)."""
    if sys.platform.startswith("win"):
        try:
            import win32print  # pywin32, if installed
            flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
            return [p[2] for p in win32print.EnumPrinters(flags)]
        except Exception:
            pass
        for cmd in (["powershell", "-NoProfile", "-Command",
                     "Get-Printer | Select-Object -ExpandProperty Name"],
                    ["wmic", "printer", "get", "name"]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True,
                                     timeout=20)
                names = [ln.strip() for ln in out.stdout.splitlines()
                         if ln.strip() and ln.strip().lower() != "name"]
                if names:
                    return names
            except Exception:
                continue
        return []
    # Linux/macOS dev fallback
    try:
        out = subprocess.run(["lpstat", "-a"], capture_output=True,
                             text=True, timeout=10)
        return [ln.split()[0] for ln in out.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def setup(cfg: dict) -> dict:
    printers = list_printers()
    print("Installed printers:")
    if printers:
        for i, name in enumerate(printers, 1):
            print(f"  {i}. {name}")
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
    pin = input("Shop PIN (same as server, blank if none): ").strip()
    if pin:
        cfg["shop_pin"] = pin
    paper = input(f"Paper [{cfg['paper']}]: ").strip()
    if paper:
        cfg["paper"] = paper
    save_config(cfg)
    print(f"Saved {CONFIG_PATH}: printer={cfg['printer']!r} "
          f"server={cfg['server_url']}")
    return cfg


# ---------------------------------------------------------------- server
def shop_headers(cfg: dict | None = None) -> dict:
    pin = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip() or \
        str((cfg or {}).get("shop_pin") or "").strip()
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


def download(url: str, dest: Path, cfg: dict | None = None) -> None:
    req = urllib.request.Request(url, headers=shop_headers(cfg))
    with urllib.request.urlopen(req, timeout=60) as resp:
        dest.write_bytes(resp.read())


def report(cfg: dict, order_id: str, status: str) -> None:
    http_json(f"{cfg['server_url']}/api/queue/{order_id}/status",
              {"status": status}, cfg)


# ---------------------------------------------------------------- print
def find_tool(cfg: dict, key: str, names: list[str]) -> str | None:
    configured = cfg.get(key) or ""
    if configured and Path(configured).is_file():
        return configured
    for name in names:
        found = shutil.which(name)
        if found:
            return found
        local = BASE / name
        if local.is_file():
            return str(local)
    if sys.platform.startswith("win"):
        for root in (os.environ.get("ProgramFiles", ""),
                     os.environ.get("ProgramFiles(x86)", ""),
                     os.environ.get("LOCALAPPDATA", "")):
            if not root:
                continue
            for name in names:
                for cand in Path(root).glob(f"*/{name}"):
                    return str(cand)
    return None


FALLBACK = (
    "No PDF printing route found on this PC. Install SumatraPDF "
    "(free: https://www.sumatrapdfreader.org/download-free-pdf-viewer), "
    "put SumatraPDF.exe next to print_agent.py (or set sumatra_path in "
    "print_agent.json), then run the agent again. Until then, print "
    "the downloaded PDF manually at 100% scale, A4, photo paper."
)


def print_pdf(cfg: dict, pdf: Path, mock: bool = False) -> str:
    """Print at 100% scale. Returns route used; raises on failure."""
    printer = cfg.get("printer") or ""
    if mock:
        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        log = DOWNLOADS / "mock_print.log"
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"MOCK print {pdf.name} -> printer={printer!r} "
                     f"paper={cfg.get('paper')} scale=100% "
                     f"bytes={pdf.stat().st_size}\n")
        return "mock"
    if not printer:
        raise RuntimeError("No printer chosen. Run: python print_agent.py --setup")

    sumatra = find_tool(cfg, "sumatra_path",
                        ["SumatraPDF.exe", "SumatraPDF", "sumatrapdf"])
    if sumatra:
        cmd = [sumatra, "-print-to", printer,
               "-print-settings", f"noscale,paper={cfg.get('paper', 'A4')}",
               "-silent", str(pdf)]
        subprocess.run(cmd, check=True, timeout=180)
        return "sumatrapdf"

    gsprint = find_tool(cfg, "gsprint_path", ["gsprint.exe", "gsprint"])
    if gsprint:
        subprocess.run([gsprint, "-printer", printer, str(pdf)],
                       check=True, timeout=180)
        return "gsprint"

    if sys.platform.startswith("win"):
        try:
            import win32api  # pywin32 shell printto; scale = app default
            win32api.ShellExecute(0, "printto", str(pdf),
                                  f'"{printer}"', ".", 0)
            return "windows-shell-printto (verify size on paper!)"
        except Exception:
            pass
    else:
        lp = shutil.which("lp")
        if lp:
            subprocess.run([lp, "-d", printer, "-o",
                            f"media={cfg.get('paper', 'A4')}",
                            "-o", "scaling=100", str(pdf)],
                           check=True, timeout=180)
            return "cups-lp"
    raise RuntimeError(FALLBACK)


# ---------------------------------------------------------------- loop
def process_once(cfg: dict, mock: bool = False) -> int:
    """One poll: print every queued order. Returns orders handled."""
    data = http_json(f"{cfg['server_url']}/api/queue", cfg=cfg)
    queued = [o for o in data.get("orders", []) if o.get("status") == "queued"]
    handled = 0
    for order in queued:
        oid = order["order_id"]
        print(f"Order {oid}: {order.get('count')} photos, "
              f"{order.get('preset_label')}")
        try:
            report(cfg, oid, "printing")
            DOWNLOADS.mkdir(parents=True, exist_ok=True)
            if order.get("source_file"):
                # Word order: print through Microsoft Word itself
                # (exact format, customer's page range + copies).
                import doc_print
                ext = Path(order["source_file"]).suffix
                src = DOWNLOADS / f"{oid}{ext}"
                download(f"{cfg['server_url']}/api/queue/{oid}/source",
                         src, cfg)
                if src.stat().st_size < 200:
                    raise RuntimeError("Downloaded Word file empty")
                pages = str(order.get("pages_text") or "")
                copies = max(1, int(order.get("copies") or 1))
                colour = bool(order.get("colour", True))
                if mock:
                    log = DOWNLOADS / "mock_print.log"
                    with log.open("a", encoding="utf-8") as fh:
                        fh.write(
                            f"MOCK word-print {src.name} pages={pages} "
                            f"copies={copies} colour={colour} "
                            f"printer={cfg.get('printer')!r}\n")
                    route = "mock-word"
                else:
                    if not cfg.get("printer"):
                        raise RuntimeError(
                            "No printer chosen. Run: "
                            "python print_agent.py --setup")
                    try:
                        route = doc_print.print_word_document(
                            src, cfg["printer"], pages, copies,
                            colour)
                    except Exception as word_exc:
                        # Word missing/failed: fall back to the
                        # extracted PDF sheet, loudly, never silent.
                        print(f"  Word print failed ({word_exc}); "
                              "falling back to PDF sheet. "
                              + doc_print.WORD_FALLBACK_BN)
                        pdf = DOWNLOADS / f"{oid}.pdf"
                        download(
                            f"{cfg['server_url']}/api/queue/{oid}/pdf",
                            pdf, cfg)
                        route = print_pdf(cfg, pdf, mock=False)
                        for _ in range(copies - 1):
                            route = print_pdf(cfg, pdf, mock=False)
                        route += " (PDF fallback, Word unavailable)"
                report(cfg, oid, "done")
                print(f"  done via {route}")
                handled += 1
                continue
            pdf = DOWNLOADS / f"{oid}.pdf"
            download(f"{cfg['server_url']}/api/queue/{oid}/pdf", pdf, cfg)
            if pdf.stat().st_size < 200 or \
                    not pdf.read_bytes()[:4] == b"%PDF":
                raise RuntimeError("Downloaded PDF looks empty")
            route = print_pdf(cfg, pdf, mock=mock)
            for _ in range(max(1, int(order.get("copies") or 1)) - 1):
                route = print_pdf(cfg, pdf, mock=mock)
            report(cfg, oid, "done")
            print(f"  done via {route}")
        except Exception as exc:  # noqa: BLE001
            print(f"  FAILED: {exc}")
            try:
                report(cfg, oid, "failed")
            except Exception:
                pass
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
    if args.server:
        cfg["server_url"] = args.server.rstrip("/")
    if args.printer:
        cfg["printer"] = args.printer
    if args.list_printers:
        for name in list_printers():
            print(name)
        return
    if args.setup:
        setup(cfg)
        return
    if not cfg.get("printer") and not args.mock:
        print("No printer configured yet. Run: python print_agent.py --setup")
        print(FALLBACK)
        return
    print(f"Print agent: server={cfg['server_url']} "
          f"printer={cfg.get('printer')!r} mock={args.mock}")
    while True:
        try:
            process_once(cfg, mock=args.mock)
        except Exception as exc:  # noqa: BLE001 - keep polling
            print(f"Poll error: {exc}")
        if args.once:
            break
        time.sleep(int(cfg.get("poll_seconds") or 5))


if __name__ == "__main__":
    main()

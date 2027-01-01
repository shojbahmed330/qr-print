#!/usr/bin/env python3
"""Step 5: simple per-shop config, stored locally as shop_config.json.

Shopkeeper edits one JSON file (or uses the CLI below): shop name,
public URL (QR target), prices per quantity (taka), paper/printer
settings. Default prices (owner 2026-12-29, bulk discount — more
copies slightly cheaper per photo): 4=20, 8=40, 12=55, 16=70,
20=85, 24=100 taka. A shop overrides any quantity in
shop_config.json (or --price QTY=TAKA); setting a quantity to 0
hides its price. Prices show on the customer page, the QR poster
and the daily money total.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path

# Set by load() when the file was broken / held a plaintext PIN, so
# the desktop app can warn the operator in Bangla instead of the
# config silently resetting to defaults (prices/secrets lost).
CONFIG_WARNING_BN = ""

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
CONFIG_PATH = BASE / "shop_config.json"

DEFAULT_PRICES_TAKA = {4: 20, 8: 40, 12: 55, 16: 70, 20: 85, 24: 100}

DEFAULTS = {
    "shop_name": "",            # e.g. "রহিম ফটো স্টুডিও"
    "url": "",                  # QR target, e.g. http://192.168.1.10:8765/
    "prices_taka": dict(DEFAULT_PRICES_TAKA),  # shop may override per quantity; 0 hides
    "paper": "A4 photo paper",
    "printer": "",              # chosen printer name (print agent also keeps its own)
    "quality": "photo/best",
    # AI-edit security (owner 2026-12-29): shop PIN unlocks the
    # queue screen + AI approvals. Env PHOTO_PRINT_SHOP_PIN
    # is preferred over storing it here. Empty = AI stays locked.
    "shop_pin": "",
    "ai_daily_cap": 20,          # max paid AI calls/day; 0 = off
    "ai_daily_budget_usd": 0.5,  # max recorded AI cost/day; 0 = off
    # Owner 2026-12-29: customer pays +2 taka per AI edit, on top
    # of the photo price. Shop may change it; 0 = no extra charge.
    "ai_edit_price_taka": 2,
    # Document printing per-page rates (owner 2026-12-29;
    # defaults labelled, shop may change): B/W 5, colour 20 taka.
    "doc_bw_price_taka": 5,
    "doc_colour_price_taka": 20,
}


def atomic_write_text(path: Path, text: str) -> None:
    """temp + fsync + replace (D6): power cut mid-save can never
    truncate the shop config / prices to half a file."""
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
    try:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _backup_broken(path: Path) -> None:
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copyfile(path, path.with_name(
            f"{path.name}.broken-{stamp}"))
    except Exception:
        pass


def load(path: Path = CONFIG_PATH) -> dict:
    global CONFIG_WARNING_BN
    cfg = dict(DEFAULTS)
    configured = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
                if isinstance(data.get("prices_taka"), dict):
                    configured = data["prices_taka"]
                if str(data.get("shop_pin") or "").strip():
                    CONFIG_WARNING_BN = (
                        "shop_config.json-এ PIN খোলা লেখা ছিল — "
                        "Settings থেকে PIN আবার বসান, তাহলে সেটা "
                        "সুরক্ষিতভাবে save হবে আর খোলা লেখাটা মুছে যাবে।")
        except Exception:
            # Broken config must not break the customer page, but
            # never silently reset prices: keep a copy + warn.
            _backup_broken(path)
            CONFIG_WARNING_BN = (
                "shop_config.json নষ্ট ছিল, তাই default দাম চলছে। "
                "নষ্ট ফাইলটার copy রাখা হয়েছে "
                f"({path.name}.broken-…), Settings থেকে দাম "
                "আবার বসিয়ে Save করুন।")
    # Prices: owner defaults, overridden per quantity by the shop;
    # a configured 0 hides that quantity's price.
    prices = dict(DEFAULT_PRICES_TAKA)
    for k, v in configured.items():
        try:
            q, p = int(k), float(v)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        if p > 0:
            prices[q] = int(p) if p == int(p) else p
        elif p == 0:
            prices.pop(q, None)
        # negative price in file: ignored, default stays
    cfg["prices_taka"] = prices
    # Sanitize money/cap fields: a hand-edited negative must not
    # become a negative charge or an unlimited AI budget.
    for key in ("ai_edit_price_taka", "doc_bw_price_taka",
                "doc_colour_price_taka"):
        try:
            v = float(cfg.get(key, DEFAULTS[key]))
            cfg[key] = v if v >= 0 else DEFAULTS[key]
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    try:
        cfg["ai_daily_cap"] = max(0, int(cfg.get("ai_daily_cap", 20)))
    except (TypeError, ValueError):
        cfg["ai_daily_cap"] = 20
    try:
        cfg["ai_daily_budget_usd"] = max(
            0.0, float(cfg.get("ai_daily_budget_usd", 0.5)))
    except (TypeError, ValueError):
        cfg["ai_daily_budget_usd"] = 0.5
    return cfg


def save(cfg: dict, path: Path = CONFIG_PATH) -> None:
    out = {k: cfg.get(k, DEFAULTS[k]) for k in DEFAULTS}
    # The PIN is NEVER written here in plaintext (it lives in the
    # desktop app's DPAPI secrets / env). Writing '' also scrubs a
    # plaintext PIN left by an older version on the next save.
    out["shop_pin"] = ""
    out["prices_taka"] = {str(k): v for k, v in
                          sorted((cfg.get("prices_taka") or {}).items(),
                                 key=lambda kv: int(kv[0]))}
    try:
        if path.is_file():
            bak = path.with_name(path.name + ".bak")
            # S8: the .bak must never keep an old plaintext PIN.
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                old = None
            if isinstance(old, dict) and str(
                    old.get("shop_pin") or "").strip():
                old["shop_pin"] = ""
                atomic_write_text(bak, json.dumps(
                    old, ensure_ascii=False, indent=2))
            else:
                shutil.copyfile(path, bak)
    except Exception:
        pass
    atomic_write_text(path, json.dumps(out, ensure_ascii=False,
                                       indent=2))


def price_for(count: int, cfg: dict | None = None):
    """Taka price for this quantity (owner default or shop override),
    or None if the shop hid it with 0 / quantity unknown."""
    cfg = cfg if cfg is not None else load()
    return cfg["prices_taka"].get(int(count))


def ai_price(cfg: dict | None = None):
    """Extra taka charged per AI edit (owner default 2)."""
    cfg = cfg if cfg is not None else load()
    try:
        v = float(cfg.get("ai_edit_price_taka", 2))
    except (TypeError, ValueError):
        v = 2.0
    return int(v) if v == int(v) else v


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--name", help="shop name")
    ap.add_argument("--url", help="QR target URL")
    ap.add_argument("--price", action="append", default=[],
                    metavar="QTY=TAKA", help="override a default, e.g. --price 12=50; 0 hides")
    ap.add_argument("--shop-pin", help="shop PIN for queue screen + AI approvals (env PHOTO_PRINT_SHOP_PIN preferred)")
    ap.add_argument("--ai-daily-cap", type=int, help="max paid AI calls per day (0 = AI off)")
    ap.add_argument("--ai-daily-budget", type=float, help="max AI cost USD per day (0 = AI off)")
    ap.add_argument("--ai-edit-price", type=float, help="extra taka per AI edit (owner default 2)")
    ap.add_argument("--paper")
    ap.add_argument("--printer")
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()
    cfg = load()
    if args.name is not None:
        cfg["shop_name"] = args.name
    if args.url is not None:
        cfg["url"] = args.url
    if args.shop_pin is not None:
        # Never stored plaintext anymore; tell the operator where
        # the PIN belongs instead of silently dropping it.
        print("PIN এখানে save হয় না (খোলা লেখা থাকত)। Desktop "
              "app-এর Settings থেকে PIN বসান, অথবা "
              "PHOTO_PRINT_SHOP_PIN env ব্যবহার করুন।")
    if args.ai_daily_cap is not None:
        cfg["ai_daily_cap"] = args.ai_daily_cap
    if args.ai_daily_budget is not None:
        cfg["ai_daily_budget_usd"] = args.ai_daily_budget
    if args.ai_edit_price is not None:
        cfg["ai_edit_price_taka"] = args.ai_edit_price
    if args.paper is not None:
        cfg["paper"] = args.paper
    if args.printer is not None:
        cfg["printer"] = args.printer
    for item in args.price:
        q, _, p = item.partition("=")
        cfg["prices_taka"][int(q)] = float(p)
    if not args.show:
        save(cfg)
        print(f"Saved {CONFIG_PATH}")
    shown = load()
    if shown.get("shop_pin"):
        shown["shop_pin"] = "****"  # never echo the PIN
    print(json.dumps(shown, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

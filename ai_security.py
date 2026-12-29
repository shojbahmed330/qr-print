#!/usr/bin/env python3
"""AI-edit security for QR Photo Print (owner 2026-12-29).

Threat: anyone who scans the shop QR (or finds the page on the shop
LAN) must NOT be able to spend the shop's OpenRouter money. So the
paid AI edit is LOCKED by default and only the shop can unlock it:

1. Shop approval (owner decision: NO code to generate/tell each
   time) — customer selects AI edit (+2 taka); the request appears
   on the shop queue screen with sound/badge; the operator takes
   the money and taps Approve or Reject. One approval unlocks
   exactly ONE AI request for that photo/background, then it is
   spent. Requests expire; double-tap/retry/quantity change on
   the same finished photo reuses the cached result with no new
   call; a different background/photo needs a fresh approval.
   (Request state machine lives in server.py; this module holds
   PIN, cap, audit, cache and rate limits.)
2. Shop PIN — server env PHOTO_PRINT_SHOP_PIN (preferred) or
   shop_config.json "shop_pin". Without a PIN the AI edit can
   never unlock (fail closed), and the queue screen asks for the
   PIN before showing orders / approving AI requests.
3. Daily cap — shop_config ai_daily_cap (calls/day, default 20)
   and ai_daily_budget_usd (default 0.50). When either is reached
   AI auto-locks until tomorrow; approval is refused then.
4. Audit log — data/ai_audit.jsonl: every AI request, approval,
   rejection, AI call (model + cost), cache hit, block and
   failure. PIN and API key are never written to it.

Shop-LAN grade security, not internet grade: keep the server on
the shop LAN, do not port-forward it to the internet.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
DATA = BASE / "data"
AUDIT_PATH = DATA / "ai_audit.jsonl"
CACHE_DIR = DATA / "ai_cache"
REQUEST_TTL_SECONDS = 10 * 60  # shop approval window
CACHE_TTL_SECONDS = 24 * 3600

_lock = threading.Lock()


# ---------------------------------------------------------------- PIN
def shop_pin(cfg: dict | None = None) -> str:
    """Owner PIN from env (preferred) or shop config. '' = unset."""
    pin = os.environ.get("PHOTO_PRINT_SHOP_PIN", "").strip()
    if pin:
        return pin
    if cfg is None:
        import shop_config
        cfg = shop_config.load()
    return str(cfg.get("shop_pin") or "").strip()


def pin_ok(given: str | None, cfg: dict | None = None) -> bool:
    """True only if a PIN is set AND matches (constant-time).
    No PIN set -> False: AI unlock fails closed."""
    pin = shop_pin(cfg)
    if not pin or not given:
        return False
    return hmac.compare_digest(str(given).strip(), pin)


# ------------------------------------------------------------- audit
def audit(event: str, path: Path | None = None, **fields) -> None:
    """Append one JSON line. Never pass PIN/key in fields."""
    path = path or AUDIT_PATH
    record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
              "epoch": round(time.time(), 3), "event": event, **fields}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass  # audit must never break a customer's print


def daily_ai_stats(path: Path | None = None,
                   today: str | None = None) -> dict:
    """Today's paid AI calls + recorded cost, from the audit log."""
    path = path or AUDIT_PATH
    today = today or time.strftime("%Y-%m-%d")
    calls = 0
    cost = 0.0
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("event") == "ai_call" and \
                    str(rec.get("ts", "")).startswith(today):
                calls += 1
                if rec.get("cost_usd") is not None:
                    cost += float(rec["cost_usd"])
    except Exception:
        pass
    return {"date": today, "calls": calls, "cost_usd": round(cost, 6)}


def cap_reached(cfg: dict, path: Path | None = None) -> str | None:
    """None if another AI call is allowed today, else Bangla reason.
    Cap 0 = AI switched off by the shop."""
    path = path or AUDIT_PATH
    cap = cfg.get("ai_daily_cap", 20)
    budget = cfg.get("ai_daily_budget_usd", 0.5)
    try:
        cap = int(cap)
    except (TypeError, ValueError):
        cap = 20
    try:
        budget = float(budget)
    except (TypeError, ValueError):
        budget = 0.5
    if cap <= 0 or budget <= 0:
        return "ভালো এডিট দোকান থেকে বন্ধ রাখা হয়েছে।"
    stats = daily_ai_stats(path)
    if stats["calls"] >= cap:
        return "আজকের ভালো এডিটের সীমা শেষ। সাধারণ এডিটে প্রিন্ট করুন।"
    if stats["cost_usd"] >= budget:
        return "আজকের ভালো এডিটের বাজেট শেষ। সাধারণ এডিটে প্রিন্ট করুন।"
    return None


# ------------------------------------------------------------- cache
def cache_key(single_photo_bytes: bytes) -> str:
    return hashlib.sha256(single_photo_bytes).hexdigest()


def cache_get(key: str, cache_dir: Path | None = None,
              now: float | None = None) -> tuple[bytes, dict] | None:
    """Cached AI result for this exact finished photo, if fresh.
    A hit means: no paid call, no new approval needed."""
    now = time.time() if now is None else now
    cache_dir = cache_dir or CACHE_DIR
    img = cache_dir / f"{key}.jpg"
    meta = cache_dir / f"{key}.json"
    try:
        if img.is_file() and meta.is_file() and \
                now - img.stat().st_mtime <= CACHE_TTL_SECONDS:
            info = json.loads(meta.read_text(encoding="utf-8"))
            return img.read_bytes(), info
    except Exception:
        pass
    return None


def cache_put(key: str, edited: bytes, info: dict,
              cache_dir: Path | None = None) -> None:
    cache_dir = cache_dir or CACHE_DIR
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{key}.jpg").write_bytes(edited)
        (cache_dir / f"{key}.json").write_text(
            json.dumps(info, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def purge_cache(cache_dir: Path | None = None,
                now: float | None = None) -> None:
    now = time.time() if now is None else now
    cache_dir = cache_dir or CACHE_DIR
    try:
        for f in cache_dir.iterdir():
            if now - f.stat().st_mtime > CACHE_TTL_SECONDS:
                f.unlink(missing_ok=True)
    except Exception:
        pass


# -------------------------------------------------------- rate limit
class RateLimiter:
    """Small in-memory per-key sliding-window limiter."""

    def __init__(self):
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window: float,
              now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            hits = [t for t in self._hits.get(key, [])
                    if now - t < window]
            if len(hits) >= limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True

    def record(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._hits.setdefault(key, []).append(now)

    def count(self, key: str, window: float,
              now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            hits = [t for t in self._hits.get(key, [])
                    if now - t < window]
            self._hits[key] = hits
            return len(hits)

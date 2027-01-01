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
   DEEP-AUDIT S4: every paid attempt is RESERVED in the audit log
   (atomic, fsync, cross-process lock) BEFORE the provider call
   and counts against cap+budget immediately — a crash, a failed
   call or a lost audit write can never make spend invisible.
   Reservation failure = fail closed (no call).
4. Audit log — data/ai_audit.jsonl: every AI request, approval,
   rejection, AI call (model + cost), cache hit, block and
   failure. PIN and API key are never written to it.

Shop-LAN grade security, not internet grade: keep the server on
the shop LAN, do not port-forward it to the internet.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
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
class AiBudgetBlocked(ValueError):
    """AI call refused BEFORE spending: cap/budget reached or the
    reservation could not be recorded (fail closed, S4)."""


_audit_rlock = threading.RLock()
_audit_local = threading.local()


@contextlib.contextmanager
def _audit_lock(path: Path):
    """Thread + cross-process lock around audit read/append, so
    two approvals can never both pass the cap check (S4/S7)."""
    with _audit_rlock:
        if getattr(_audit_local, "depth", 0):
            _audit_local.depth += 1
            try:
                yield
            finally:
                _audit_local.depth -= 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.with_name(path.name + ".lock").open("a+")
        try:
            if sys.platform.startswith("win"):
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            _audit_local.depth = 1
            try:
                yield
            finally:
                _audit_local.depth = 0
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


def _audit_append(path: Path, record: dict) -> None:
    """Append + fsync. Raises on failure (caller decides)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _audit_lock(path):
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def audit(event: str, path: Path | None = None, **fields) -> None:
    """Append one JSON line. Never pass PIN/key in fields.
    Best-effort for non-money events; money events go through
    reserve_ai_call(), which is strict."""
    path = path or AUDIT_PATH
    record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
              "epoch": round(time.time(), 3), "event": event, **fields}
    try:
        _audit_append(path, record)
    except Exception:
        pass  # audit must never break a customer's print


def _read_audit_records(path: Path) -> list[dict]:
    """All parseable records. Raises OSError if the file exists
    but cannot be read — callers fail closed (S4)."""
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records


def daily_ai_stats(path: Path | None = None,
                   today: str | None = None) -> dict:
    """Today's paid AI attempts + cost.

    Counting (S4): an ai_reserved record counts as one attempt
    at its estimated cost the moment it is written (before the
    provider call). A later ai_call for the same reservation —
    matched by reservation_id, or, for the existing server audit
    call that has no id, the oldest still-open reservation from
    the last 15 minutes — replaces the estimate with
    max(estimate, actual), never double-counts. Legacy ai_call
    records with no reservation count as before. Failed attempts
    still count: the provider may have charged for them."""
    path = path or AUDIT_PATH
    today = today or time.strftime("%Y-%m-%d")
    calls = 0
    cost = 0.0
    open_reservations: list[dict] = []   # {id, epoch, estimate}
    for rec in _read_audit_records(path):
        if not str(rec.get("ts", "")).startswith(today):
            continue
        event = rec.get("event")
        if event == "ai_reserved":
            calls += 1
            estimate = float(rec.get("estimated_cost_usd") or 0)
            cost += estimate
            open_reservations.append(
                {"id": rec.get("reservation_id"),
                 "epoch": float(rec.get("epoch") or 0),
                 "estimate": estimate})
        elif event == "ai_call":
            actual = rec.get("cost_usd")
            actual = float(actual) if actual is not None else None
            match = None
            rid = rec.get("reservation_id")
            for cand in open_reservations:
                if rid and cand["id"] == rid:
                    match = cand
                    break
            if match is None and not rid:
                epoch = float(rec.get("epoch") or 0)
                for cand in open_reservations:
                    if 0 <= epoch - cand["epoch"] <= 900:
                        match = cand
                        break
            if match is not None:
                open_reservations.remove(match)
                if actual is not None and actual > match["estimate"]:
                    cost += actual - match["estimate"]
            else:
                calls += 1
                if actual is not None:
                    cost += actual
    return {"date": today, "calls": calls, "cost_usd": round(cost, 6)}


def _cap_budget(cfg: dict) -> tuple[int, float]:
    try:
        cap = int(cfg.get("ai_daily_cap", 20))
    except (TypeError, ValueError):
        cap = 20
    try:
        budget = float(cfg.get("ai_daily_budget_usd", 0.5))
    except (TypeError, ValueError):
        budget = 0.5
    return cap, budget


def ai_today_summary(cfg: dict, path: Path | None = None) -> dict:
    """Panel-ready AI usage: today's calls/cost vs cap/budget and
    what remains. Cost includes reservations/estimates, so the
    budget cap and this display move on every attempt."""
    cap, budget = _cap_budget(cfg)
    try:
        stats = daily_ai_stats(path)
        audit_error = False
    except Exception:
        stats = {"date": time.strftime("%Y-%m-%d"), "calls": 0,
                 "cost_usd": 0.0}
        audit_error = True
    return {**stats, "cap": cap, "budget_usd": budget,
            "calls_remaining": max(0, cap - stats["calls"]),
            "budget_remaining_usd": round(
                max(0.0, budget - stats["cost_usd"]), 6),
            "audit_error": audit_error,
            "cap_reason_bn": cap_reached(cfg, path)}


def cap_reached(cfg: dict, path: Path | None = None) -> str | None:
    """None if another AI call is allowed today, else Bangla
    reason. Cap 0 = AI switched off. Unreadable audit log =
    blocked (fail closed, S4)."""
    cap, budget = _cap_budget(cfg)
    if cap <= 0 or budget <= 0:
        return "AI এডিট দোকান থেকে বন্ধ রাখা হয়েছে।"
    try:
        stats = daily_ai_stats(path)
    except Exception:
        return ("AI এডিটের হিসাব পড়া যাচ্ছে না, তাই নিরাপত্তার "
                "জন্য AI এডিট বন্ধ আছে। সাধারণ এডিটে প্রিন্ট করুন।")
    if stats["calls"] >= cap:
        return "আজকের AI এডিটের সীমা শেষ। সাধারণ এডিটে প্রিন্ট করুন।"
    if stats["cost_usd"] >= budget:
        return "আজকের AI এডিটের বাজেট শেষ। সাধারণ এডিটে প্রিন্ট করুন।"
    return None


def reserve_ai_call(cfg: dict | None = None,
                    path: Path | None = None,
                    estimated_cost_usd: float = 0.02,
                    model: str = "",
                    provider: str = "") -> dict:
    """Reserve one paid AI attempt BEFORE calling the provider
    (S4). Atomic under the audit lock: cap/budget check and the
    reservation record happen together, fsynced. Raises
    AiBudgetBlocked (Bangla) when the cap/budget would be
    exceeded or the record cannot be written — in both cases
    the caller must NOT make the paid call.
    Returns {reservation_id, estimated_cost_usd, calls, cost_usd}
    with post-reservation totals."""
    path = path or AUDIT_PATH
    if cfg is None:
        import shop_config
        cfg = shop_config.load()
    cap, budget = _cap_budget(cfg)
    estimate = max(0.0, float(estimated_cost_usd or 0))
    if cap <= 0 or budget <= 0:
        raise AiBudgetBlocked(
            "AI এডিট দোকান থেকে বন্ধ রাখা হয়েছে।")
    reservation_id = secrets.token_hex(8)
    with _audit_lock(path):
        try:
            stats = daily_ai_stats(path)
        except Exception:
            raise AiBudgetBlocked(
                "AI এডিটের হিসাব পড়া যাচ্ছে না, তাই নিরাপত্তার "
                "জন্য AI এডিট বন্ধ আছে। সাধারণ এডিটে প্রিন্ট "
                "করুন।") from None
        if stats["calls"] + 1 > cap:
            raise AiBudgetBlocked(
                "আজকের AI এডিটের সীমা শেষ। "
                "সাধারণ এডিটে প্রিন্ট করুন।")
        if stats["cost_usd"] + estimate > budget:
            raise AiBudgetBlocked(
                "আজকের AI এডিটের বাজেট শেষ। "
                "সাধারণ এডিটে প্রিন্ট করুন।")
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "epoch": round(time.time(), 3),
                  "event": "ai_reserved",
                  "reservation_id": reservation_id,
                  "estimated_cost_usd": estimate,
                  "model": model, "provider": provider}
        try:
            _audit_append(path, record)
        except Exception:
            raise AiBudgetBlocked(
                "AI এডিটের হিসাব save করা যাচ্ছে না, তাই "
                "নিরাপত্তার জন্য AI এডিট বন্ধ আছে। "
                "সাধারণ এডিটে প্রিন্ট করুন।") from None
    return {"reservation_id": reservation_id,
            "estimated_cost_usd": estimate,
            "calls": stats["calls"] + 1,
            "cost_usd": round(stats["cost_usd"] + estimate, 6)}


# ------------------------------------------------------------- cache
def cache_key(single_photo_bytes: bytes) -> str:
    return hashlib.sha256(single_photo_bytes).hexdigest()


_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{64}$")


def _atomic_write(path: Path, data: bytes) -> None:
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


def cache_get(key: str, cache_dir: Path | None = None,
              now: float | None = None) -> tuple[bytes, dict] | None:
    """Cached AI result for this exact finished photo, if fresh.
    A hit means: no paid call (approval is the caller's lock)."""
    if not _CACHE_KEY_RE.fullmatch(str(key or "")):
        return None   # key becomes a file name: no traversal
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
    if not _CACHE_KEY_RE.fullmatch(str(key or "")):
        return
    cache_dir = cache_dir or CACHE_DIR
    try:
        _atomic_write(cache_dir / f"{key}.jpg", edited)
        _atomic_write(cache_dir / f"{key}.json",
                      json.dumps(info, ensure_ascii=False)
                      .encode("utf-8"))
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
            if len(self._hits) > 10000:   # bound memory (S9)
                self._hits = {
                    k: [t for t in v if now - t < window]
                    for k, v in self._hits.items()}
                self._hits = {k: v for k, v in self._hits.items()
                              if v}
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

#!/usr/bin/env python3
"""Cloud relay for QR Photo Print (owner 2026-12-29).

Customer must NOT need shop WiFi: customer scans the shop QR with
their OWN mobile internet -> public cloud page -> this relay ->
shop desktop app (outbound polling, NO port forwarding) -> local
server generates preview / operator approves AI / printer prints
-> status back through the relay to the customer.

The relay is deliberately thin and stdlib-only: it stores jobs and
files briefly, it does NOT generate sheets and holds NO AI key
(the key stays on the shop PC; AI runs there after approval).
That makes cloud hosting cheap (see GUIDE-BN.md for options).

Per-shop QR URL:  https://<cloud-host>/s/<shop_id>/
Register a shop (owner only):
  curl -X POST https://<host>/api/shops/register \
       -H "X-Admin-Token: $CLOUD_ADMIN_TOKEN" \
       -d '{"shop_name":"..."}'
  -> {shop_id, pairing_token (shown ONCE), customer_url}
Desktop app Settings: cloud URL + shop_id + pairing token.
Only the token's SHA-256 hash is stored here.

Security: pairing token per shop (constant-time compare), admin
token from env (no env = registration closed), per-IP rate limits,
15MB upload cap, jobs/files expire (default 2h) and are deleted,
shop isolation (a token only ever sees its own shop's jobs),
random job ids. Shop PIN stays on the shop PC panel.

2026-12-31 audit fixes: DATA_DIR persistent-disk storage (see
api_v1 docstring for the Supabase/Postgres option), job
claim/lease + print idempotency (no double print/ledger),
print quota per shop+IP (print stays UNLOCKED — quota only,
never an approval lock; AI approval lock is untouched),
X-Forwarded-For trusted only for TRUSTED_PROXY_COUNT proxies,
preview concurrency limit + pixel cap (Render OOM guard),
AI offline/failed fast instead of a 55s pending hang.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import api_v1

BASE = Path(__file__).resolve().parent
# MUST5: point DATA_DIR (or legacy CLOUD_DATA_DIR) at a
# persistent disk mount and shops/keys/settings/ledger survive
# restarts. Unset = ./cloud_data (ephemeral on Render free).
DATA = Path(os.environ.get("DATA_DIR")
            or os.environ.get("CLOUD_DATA_DIR")
            or BASE / "cloud_data")
STATIC = BASE / "static"
JOB_TTL = int(os.environ.get("CLOUD_JOB_TTL", 2 * 3600))
MAX_BODY = 20 * 1024 * 1024
WAIT_SECONDS = 55          # customer long-poll for preview/print
AI_WAIT_SECONDS = 15       # AI request creation: fail/202 fast
AGENT_ONLINE_SECONDS = 90  # desktop poll freshness = "online"
JOB_LEASE_SECONDS = int(os.environ.get("CLOUD_JOB_LEASE_SECONDS",
                                       180))
MAX_PIXELS = int(os.environ.get("CLOUD_MAX_PIXELS", 20_000_000))
# Print quota (spam guard only — print is NOT approval-locked):
PRINT_QUOTA_IP = int(os.environ.get("PRINT_QUOTA_PER_IP", 10))
PRINT_QUOTA_SHOP = int(os.environ.get("PRINT_QUOTA_PER_SHOP", 60))
PRINT_QUOTA_WINDOW = int(os.environ.get("PRINT_QUOTA_WINDOW", 600))
# S3: quota counts printed SHEETS (pages x copies), not orders.
# Still only a spam ceiling — print is never approval-locked.
PRINT_SHEET_QUOTA_IP = int(os.environ.get(
    "PRINT_SHEET_QUOTA_PER_IP", 1000))
PRINT_SHEET_QUOTA_SHOP = int(os.environ.get(
    "PRINT_SHEET_QUOTA_PER_SHOP", 10000))
MAX_SHEETS_PER_ORDER = int(os.environ.get(
    "MAX_SHEETS_PER_ORDER", 1000))
MAX_DOC_PAGES = int(os.environ.get("MAX_DOC_PAGES", 200))
MAX_JOB_ATTEMPTS = int(os.environ.get("CLOUD_MAX_JOB_ATTEMPTS", 5))
# S10: per-customer AI pending cap (one customer cannot fill
# the operator approval queue / block everyone else).
AI_PENDING_PER_CUSTOMER = int(os.environ.get(
    "AI_PENDING_PER_CUSTOMER", 3))
AI_PENDING_PER_SHOP = int(os.environ.get("AI_PENDING_PER_SHOP", 20))
# S9: signed preview URLs (bearer link + expiry + HMAC).
_PREVIEW_SECRET = os.environ.get(
    "PREVIEW_SIGNING_SECRET") or secrets.token_hex(32)
_lock = threading.RLock()
_job_lock = threading.RLock()  # atomic job claim/result transitions
_cond = threading.Condition()
_rate: dict[str, list[tuple[float, int]]] = {}
_agent_seen: dict[str, float] = {}  # shop_id -> last desktop poll
_agent_ai: dict[str, tuple[bool, float]] = {}  # shop -> (ai?, seen)
_print_lock = threading.RLock()  # C6 atomic check-and-create
_api = None  # lazy: DATA may be set by tests after import
# OOM guard: at most N cloud previews/doc renders at once
# (Render free = 512MB); extra requests wait briefly, then 429.
_preview_sem = threading.BoundedSemaphore(
    max(1, int(os.environ.get("CLOUD_PREVIEW_CONCURRENCY", 2))))


def storage_info() -> dict:
    """Honest storage state for /health (MUST5)."""
    persistent_env = bool(os.environ.get("DATA_DIR")
                          or os.environ.get("CLOUD_DATA_DIR"))
    db_url = bool(os.environ.get("DATABASE_URL")
                  or os.environ.get("SUPABASE_URL"))
    return {
        "backend": "sqlite-file",
        "data_dir": str(DATA),
        "data_dir_env_set": persistent_env,
        "database_url_configured": db_url,
        "persistent": persistent_env,
        "note": ("DATA_DIR set: shops/keys/settings/ledger "
                 "survive restart IF that path is a persistent "
                 "disk mount." if persistent_env else
                 "DATA_DIR not set: storage is EPHEMERAL, shops "
                 "vanish on restart. Attach a persistent disk "
                 "and set DATA_DIR to its mount, or re-provision "
                 "the same shop_id via the admin API.")
        + (" DATABASE_URL/SUPABASE_URL is set but no Postgres "
           "driver is bundled; it does not move storage by "
           "itself (see api_v1 docstring)." if db_url else "")}


def trusted_proxy_count() -> int:
    """How many X-Forwarded-For hops to trust. Default 1 on
    Render (its edge appends the real client IP), else 0 —
    a directly-exposed relay must never trust client-sent XFF."""
    raw = os.environ.get("TRUSTED_PROXY_COUNT")
    if raw is not None:
        try:
            return max(0, int(raw))
        except ValueError:
            return 0
    return 1 if os.environ.get("RENDER") else 0


def agent_online(shop_id: str) -> bool:
    return time.time() - _agent_seen.get(shop_id, 0) \
        < AGENT_ONLINE_SECONDS


def log_event(event: str, **fields) -> None:
    """Structured JSON log (P2 observability). Never pass
    tokens, image data, filenames or customer IPs here."""
    try:
        print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "event": event, **fields},
                         ensure_ascii=False), flush=True)
    except Exception:
        pass


def signed_preview_url(shop_id: str, preview_id: str,
                       single: bool = False) -> str:
    exp = int(time.time()) + JOB_TTL
    name = preview_id + ("-single" if single else "")
    sig = hmac.new(_PREVIEW_SECRET.encode(),
                   f"{shop_id}/{name}/{exp}".encode(),
                   hashlib.sha256).hexdigest()[:32]
    return f"/s/{shop_id}/preview/{name}.jpg?exp={exp}&sig={sig}"


def preview_sig_ok(shop_id: str, name: str, query: str) -> bool:
    q = parse_qs(query)
    try:
        exp = int((q.get("exp") or ["0"])[0])
    except ValueError:
        return False
    if exp < time.time():
        return False
    expect = hmac.new(_PREVIEW_SECRET.encode(),
                      f"{shop_id}/{name}/{exp}".encode(),
                      hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(expect, (q.get("sig") or [""])[0])


def ai_binding(image_sha256: str, preset, background, zoom,
               offset_y) -> str:
    """C8: an AI approval is bound to this exact image +
    preset + background + framing; replay on another photo
    or framing never verifies."""
    raw = json.dumps({
        "image": image_sha256, "preset": str(preset or ""),
        "background": str(background or ""),
        "zoom": round(float(zoom or 1.0), 4),
        "offset_y": round(float(offset_y or 0.0), 4)},
        sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


_store_cache: dict[str, api_v1.Store] = {}


def store() -> api_v1.Store:
    key = str(DATA)
    if key not in _store_cache:
        _store_cache.clear()
        _store_cache[key] = api_v1.Store(DATA)
    return _store_cache[key]


def api() -> api_v1.ApiV1:
    global _api
    if _api is None or _api.store.path.parent != DATA:
        _api = api_v1.ApiV1(store(), load_shops, register_shop)
    return _api


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _shops_path() -> Path:
    return DATA / "shops.json"


class ShopStoreCorrupt(RuntimeError):
    pass


def _legacy_shops_file() -> dict:
    """Pre-C11 shops.json, migrated once into SQLite. Corrupt
    file = LOUD failure + backup, never silent {} wiping every
    shop (that was the split-brain bug)."""
    path = _shops_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("shops.json is not an object")
        return data
    except Exception as exc:
        backup = path.with_name(
            path.name + ".corrupt-"
            + time.strftime("%Y%m%d%H%M%S"))
        try:
            shutil.copyfile(path, backup)
        except OSError:
            backup = path
        log_event("shops_store_corrupt", backup=str(backup))
        raise ShopStoreCorrupt(
            f"shops.json corrupt ({exc}); backup at {backup}. "
            "Fix/restore it deliberately — shops were NOT "
            "silently wiped.") from exc


def load_shops() -> dict:
    # C11: ONE store of truth — the api_v1 SQLite DB holds the
    # registry beside keys/settings/ledger.
    shops = store().registry_shops()
    legacy = _legacy_shops_file()
    migrated = False
    for shop_id, info in legacy.items():
        if shop_id not in shops and isinstance(info, dict) \
                and info.get("token_hash"):
            store().registry_put(shop_id, info.get("shop_name", ""),
                               info["token_hash"])
            shops[shop_id] = info
            migrated = True
    if legacy and all(k in shops for k in legacy):
        try:
            os.replace(_shops_path(),
                       _shops_path().with_name(
                           "shops.json.migrated"))
        except OSError:
            pass
        log_event("shops_registry_migrated", count=len(shops))
    # Env-configured shop survives ephemeral restarts, wins.
    env_id = os.environ.get("CLOUD_SHOP_ID", "").strip()
    env_hash = os.environ.get("CLOUD_SHOP_TOKEN_HASH", "").strip()
    if env_id and env_hash:
        shops[env_id] = {
            "shop_name": os.environ.get("CLOUD_SHOP_NAME", ""),
            "token_hash": env_hash, "env_configured": True}
    return shops


def _atomic_write(path: Path, text: str) -> None:
    """Write-then-replace + fsync: a crash/restart mid-write
    never leaves a torn shops.json/job.json behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save_shops(shops: dict) -> None:
    """Compat shim: persist into the SQLite registry (C11)."""
    for shop_id, info in shops.items():
        if info.get("env_configured") or not info.get("token_hash"):
            continue
        store().registry_put(shop_id, info.get("shop_name", ""),
                           info["token_hash"])


def register_shop(name: str, shop_id: str | None = None) -> dict:
    """Register, or re-provision the SAME shop_id after an
    ephemeral restart (admin-only at the HTTP layer)."""
    shop_id = shop_id or "shop-" + secrets.token_hex(4)
    if not re.fullmatch(r"[\w-]{3,64}", shop_id):
        raise ValueError("shop_id invalid")
    env_id = os.environ.get("CLOUD_SHOP_ID", "").strip()
    if shop_id == env_id and os.environ.get(
            "CLOUD_SHOP_TOKEN_HASH", "").strip():
        # C11: env shop token lives in env; a rotated token
        # here would never work (env wins) — refuse loudly.
        raise ValueError(
            "env-configured shop: rotate CLOUD_SHOP_TOKEN_HASH "
            "in the hosting env, not via the API")
    token = secrets.token_urlsafe(32)
    with _lock:
        store().registry_put(shop_id, name, _hash(token))
    log_event("shop_registered", shop_id=shop_id)
    return {"shop_id": shop_id, "pairing_token": token,
            "customer_path": f"/s/{shop_id}/"}


def shop_ok(shop_id: str, token: str) -> bool:
    shop = load_shops().get(shop_id)
    return bool(shop and token and hmac.compare_digest(
        shop["token_hash"], _hash(token)))


def rate_ok(key: str, limit: int = 60, window: int = 600,
            cost: int = 1) -> bool:
    """Sliding-window bucket; cost>1 charges sheets (S3).
    Separate keys per action keep shared-IP (CGNAT) customers
    from blocking each other's previews with prints (P2).
    Expired buckets are pruned so the dict cannot leak (S9)."""
    now = time.time()
    cost = max(1, int(cost))
    with _lock:
        if len(_rate) > 1000:
            for k in [k for k, v in _rate.items()
                      if not v or now - v[-1][0] > 3600]:
                _rate.pop(k, None)
        hits = [(t, c) for t, c in _rate.get(key, [])
                if now - t < window]
        if sum(c for _t, c in hits) + cost > limit:
            _rate[key] = hits
            return False
        hits.append((now, cost))
        _rate[key] = hits
        return True


# ------------------------------------------------------------------ jobs
def job_dir(shop_id: str, job_id: str) -> Path:
    return DATA / "jobs" / shop_id / job_id


def create_job(shop_id: str, kind: str, payload: dict,
               status: str = "queued") -> dict:
    """status='building' for cloud-made preview/doc jobs: the
    desktop agent must never claim a half-built job (race that
    caused wrong/failed prints + lost ledger rows)."""
    job_id = kind[:2] + "-" + secrets.token_hex(10)
    folder = job_dir(shop_id, job_id)
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"job_id": job_id, "shop_id": shop_id, "kind": kind,
            "status": status, "payload": payload, "result": None,
            "error": None, "created_epoch": time.time(),
            "attempts": 0, "claim_token": None,
            "lease_expires_epoch": None,
            "idempotency_key": payload.get("idempotency_key")}
    _atomic_write(folder / "job.json",
                  json.dumps(meta, ensure_ascii=False))
    with _cond:
        _cond.notify_all()
    return meta


def load_job(shop_id: str, job_id: str) -> dict | None:
    path = job_dir(shop_id, job_id) / "job.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_job(meta: dict) -> None:
    folder = job_dir(meta["shop_id"], meta["job_id"])
    folder.mkdir(parents=True, exist_ok=True)
    _atomic_write(folder / "job.json",
                  json.dumps(meta, ensure_ascii=False))
    with _cond:
        _cond.notify_all()


def update_job(shop_id: str, job_id: str, **fields) -> dict | None:
    """Atomic read-modify-write of one job under the job lock."""
    with _job_lock:
        meta = load_job(shop_id, job_id)
        if meta is None:
            return None
        meta.update(fields)
        save_job(meta)
        return meta


def wait_job(shop_id: str, job_id: str,
             timeout: float = WAIT_SECONDS) -> dict | None:
    deadline = time.time() + timeout
    with _cond:
        while True:
            meta = load_job(shop_id, job_id)
            if meta is None or meta["status"] in ("done", "failed"):
                return meta
            left = deadline - time.time()
            if left <= 0:
                return meta
            _cond.wait(min(left, 5))


_last_cleanup = [0.0]


def cleanup_expired(now: float | None = None) -> int:
    # Throttled: scanning every job/upload on EVERY request
    # added visible latency to background taps (speed fix).
    now = now or time.time()
    if now - _last_cleanup[0] < 300:
        return 0
    _last_cleanup[0] = now
    removed = 0
    root = DATA / "jobs"
    if root.is_dir():
        for shop in root.iterdir():
            for job in shop.iterdir():
                meta = load_job(shop.name, job.name)
                if meta and now - meta["created_epoch"] > JOB_TTL:
                    shutil.rmtree(job, ignore_errors=True)
                    removed += 1
    uploads = DATA / "uploads"
    if uploads.is_dir():
        for shop in uploads.iterdir():
            for up in shop.iterdir():
                try:
                    if now - up.stat().st_mtime > JOB_TTL:
                        shutil.rmtree(up, ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
    return removed


def claim_jobs(shop_id: str) -> list[dict]:
    """Atomically claim queued (or lease-expired) jobs for the
    desktop agent, oldest first (C9 FIFO — random job ids used
    to decide order). A claimed job is invisible to other
    polls until its lease expires or heartbeat extends it;
    the claim_token MUST be echoed in result/heartbeat.
    Attempts are capped: a job that keeps crashing the desktop
    fails loudly instead of retrying (and re-printing) forever."""
    root = DATA / "jobs" / shop_id
    out = []
    now = time.time()
    with _job_lock:
        if root.is_dir():
            metas = []
            for job in root.iterdir():
                meta = load_job(shop_id, job.name)
                if meta:
                    metas.append(meta)
            metas.sort(key=lambda m: (float(
                m.get("created_epoch") or 0), m["job_id"]))
            for meta in metas:
                claimable = meta["status"] == "queued" or (
                    meta["status"] == "claimed"
                    and (meta.get("lease_expires_epoch") or 0) < now)
                if not claimable:
                    continue
                if int(meta.get("attempts") or 0) \
                        >= MAX_JOB_ATTEMPTS:
                    meta.update(
                        status="failed", claim_token=None,
                        lease_expires_epoch=None,
                        error="দোকানের কম্পিউটারে বারবার সমস্যা "
                              "হয়েছে। দোকানে বলুন।")
                    save_job(meta)
                    log_event("job_attempts_exhausted",
                              shop_id=shop_id, kind=meta["kind"])
                    continue
                meta.update(
                    status="claimed",
                    claim_token=secrets.token_hex(16),
                    lease_expires_epoch=now + JOB_LEASE_SECONDS,
                    attempts=int(meta.get("attempts") or 0) + 1)
                save_job(meta)
                out.append(meta)
    return out


# Back-compat name: agent poll now claims (see claim_jobs).
queued_jobs = claim_jobs


def find_print_job(shop_id: str, kind: str,
                   payload: dict) -> dict | None:
    """C6 idempotency. With an idempotency_key (one per print
    INTENT from the customer page): only the same key is the
    same order — a deliberate second print of the same preview
    with a fresh key prints again. Without a key (old client):
    same preview within 2 minutes is a double-tap; after that
    it is a legitimate new print, not silently swallowed."""
    root = DATA / "jobs" / shop_id
    if not root.is_dir():
        return None
    key = payload.get("idempotency_key")
    ref = payload.get("preview_id") or payload.get("doc_id")
    now = time.time()
    for job in root.iterdir():
        meta = load_job(shop_id, job.name)
        if not meta or meta["kind"] != kind:
            continue
        if meta["status"] in ("failed",):
            continue
        old = meta.get("payload") or {}
        if key:
            if meta.get("idempotency_key") == key:
                return meta
            continue
        if ref and (old.get("preview_id") == ref
                    or old.get("doc_id") == ref) \
                and now - float(meta.get("created_epoch") or 0) < 120:
            return meta
    return None


# ------------------------------------------------------- cloud preview
PRESET_LABELS = {
    "passport_shop": "পাসপোর্ট সাইজ (দোকানের মাপ ৩৮×৪৮)",
    "passport_40x50": "পাসপোর্ট সাইজ (৪০×৫০)",
    "passport_govt": "সরকারি ফর্ম (৪৫×৫৫)",
    "passport_visa": "ভিসা (৩৫×৪৫)",
}
PRESET_QUANTITIES = {
    "passport_shop": [4, 8, 12, 16, 20, 24],
    "passport_40x50": [4, 8, 12, 16, 20],
    "passport_govt": [4, 8, 12, 16],
    "passport_visa": [4, 8, 12, 16, 20, 24],
}
BACKGROUND_LABELS = {
    "white": "সাদা", "light_blue": "হালকা নীল",
    "soft_grey": "হালকা ধূসর", "light_green": "হালকা সবুজ",
    "light_pink": "হালকা গোলাপি", "cream": "ক্রিম",
    "lavender": "হালকা বেগুনি", "original": "আসলটাই থাকুক",
}
# P2: one price source — api_v1 DEFAULT_SETTINGS (shop settings
# override it); no second hardcoded price table to drift.
PRICES = {int(k): v for k, v in
          api_v1.DEFAULT_SETTINGS["prices_taka"].items()}
BACKGROUND_COLORS = {
    "white": "#ffffff", "light_blue": "#add8f0",
    "soft_grey": "#dce0e3", "light_green": "#c6e8cd",
    "light_pink": "#f8d6de", "cream": "#faf0d6",
    "lavender": "#ddd6f3", "original": None}
PRESET_MM = {"passport_shop": (38, 48), "passport_40x50": (40, 50),
             "passport_govt": (45, 55), "passport_visa": (35, 45)}


def upload_path(shop_id: str, image_id: str) -> Path | None:
    """Stored customer photo (upload-once speed fix 2026-12-29:
    the phone sends the photo once, later previews/background
    taps send only image_id). Shop-isolated, random id."""
    if not re.fullmatch(r"im-[0-9a-f]{20}", image_id or ""):
        return None
    path = DATA / "uploads" / shop_id / image_id / "source.jpg"
    return path if path.is_file() else None


def store_upload(shop_id: str, payload: dict) -> tuple[Path, str]:
    """Resolve payload image/image_id to a stored file.
    Returns (path, image_id); raises ValueError (Bangla)."""
    import base64
    import io
    existing = upload_path(shop_id, str(payload.get("image_id") or ""))
    if existing and not payload.get("image"):
        return existing, str(payload["image_id"])
    image_b64 = str(payload.get("image") or "")
    if "," in image_b64 and image_b64[:30].lower().startswith("data:"):
        image_b64 = image_b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(image_b64, validate=True)
    except Exception:
        raise ValueError("ছবি পাওয়া যায়নি। আবার ছবি দিন।")
    if len(raw) < 100 or len(raw) > 15 * 1024 * 1024:
        raise ValueError("ছবিটা অনেক বড়। ছোট ছবি দিন।")
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.verify()
        with Image.open(io.BytesIO(raw)) as im:
            # Pixel cap (OOM guard on 512MB cloud): a 100MP
            # image must not take the whole shop down.
            if im.format not in ("JPEG", "PNG", "WEBP") or \
                    max(im.size) > 8000 or min(im.size) < 50 or \
                    im.size[0] * im.size[1] > MAX_PIXELS:
                raise ValueError(
                    "ছবিটা অনেক বড়। ছোট ছবি দিন।")
    except ValueError:
        raise
    except Exception:
        raise ValueError("ঠিকমতো ছবি দিন।")
    image_id = "im-" + secrets.token_hex(10)
    folder = DATA / "uploads" / shop_id / image_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "source.jpg"
    path.write_bytes(raw)
    return path, image_id


def cloud_preview(shop_id: str, meta: dict, payload: dict) -> dict:
    """Generate the preview sheet in the cloud (crop/zoom/offset,
    background replace, enhance, A4 layout — same sheet_engine
    as desktop, selfie-segmenter cutout fits Render free).
    Background taps reuse the cached cutout + stored photo,
    so they return in well under a second (speed fix)."""
    preset = str(payload.get("preset") or "passport_shop")
    background = str(payload.get("background") or "white")
    try:
        count = int(payload.get("count") or 0)
        zoom = float(payload.get("zoom", 1.0))
        offset_y = float(payload.get("offset_y", 0.0))
    except (TypeError, ValueError):
        raise ValueError("বাছাই ঠিকমতো করুন।")
    if preset not in PRESET_LABELS:
        raise ValueError("মাপ ঠিকমতো বাছুন।")
    if background not in BACKGROUND_LABELS:
        raise ValueError("ব্যাকগ্রাউন্ড ঠিকমতো বাছুন।")
    if count not in PRESET_QUANTITIES[preset]:
        raise ValueError("সংখ্যা শুধু ৪, ৮, ১২, ১৬, ২০ বা ২৪ "
                         "হতে পারবে।")
    if not (0.7 <= zoom <= 1.8) or not (-50 <= offset_y <= 50):
        raise ValueError("ছবি ছোট-বড়/ওপর-নিচে ঠিকমতো বাছুন।")
    src, image_id = store_upload(shop_id, payload)
    payload["image_id"] = image_id
    payload.pop("image", None)  # stored job stays small
    folder = job_dir(shop_id, meta["job_id"])
    folder.mkdir(parents=True, exist_ok=True)
    import sheet_engine as se
    result = se.make_sheet(str(src), preset, count, background,
                           str(folder / "sheet"), zoom=zoom,
                           offset_y=offset_y)
    meta["cloud_preview"] = True
    price = PRICES[count]
    return {
        "preview_id": meta["job_id"],
        "image_id": image_id,
        "cutout_cached": result.get("cutout_cached"),
        "preview_url": signed_preview_url(shop_id, meta["job_id"]),
        "single_url": signed_preview_url(
            shop_id, meta["job_id"], single=True),
        "preset": preset, "preset_label": PRESET_LABELS[preset],
        "background": background,
        "background_label": BACKGROUND_LABELS[background],
        "count": count, "price_taka": price,
        "photo_price_taka": price, "ai_price_taka": 0,
        "ai_edit": False, "zoom": zoom, "offset_y": offset_y,
        "layout": result.get("layout"),
        "background_method": result.get("background_method"),
    }


def _decode_part(part, label=""):
    import base64
    name = str((part or {}).get("filename") or "")
    raw = (part or {}).get("file") or ""
    if "," in raw and raw.startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:
        raise ValueError(f"{label}ফাইলটা পড়া যাচ্ছে না। আবার দিন।") from None
    return name, blob


def _check_image_pixels(blob: bytes) -> None:
    import io
    from PIL import Image
    try:
        with Image.open(io.BytesIO(blob)) as im:
            if im.size[0] * im.size[1] > MAX_PIXELS:
                raise ValueError("ছবিটা অনেক বড়। ছোট ছবি দিন।")
    except ValueError:
        raise
    except Exception:
        raise ValueError("ঠিকমতো ছবি দিন।") from None


def cloud_doc_preview(shop_id: str, meta: dict, kind: str,
                      payload: dict) -> dict | None:
    """ID-card / JPG / PDF preview HERE in the cloud (owner bug
    2026-12-29: 'ছবি দেখা হচ্ছে…' hung forever because preview
    waited 55s for the shop PC, which was offline). Only Word
    files still need the shop PC (Microsoft Word). Returns None
    for Word so caller falls back to desktop job."""
    import doc_print
    folder = job_dir(shop_id, meta["job_id"])
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    if kind == "idcard/preview":
        if not payload.get("front"):
            raise ValueError("আইডি কার্ডের সামনের ছবি দিন।")
        paths = []
        for key, label in (("front", "সামনের "), ("back", "পেছনের ")):
            if not payload.get(key):
                paths.append(None); continue
            name, blob = _decode_part(payload[key], label)
            ext = doc_print.validate_document(name, blob)
            if ext not in doc_print.IMAGE_EXTS:
                raise ValueError(f"{label}শুধু JPG/PNG ছবি দিন।")
            _check_image_pixels(blob)
            fp = folder / f"{key}{ext}"; fp.write_bytes(blob)
            paths.append(fp); files.append(fp.name)
        doc_print.idcard_to_a4_pdf(paths[0], paths[1],
                                   folder / "document.pdf",
                                   folder / "sheet.jpg")
        result = {"doc_id": meta["job_id"], "filename": "আইডি কার্ড",
                  "pages": 1, "notice": "",
                  "preview_url": signed_preview_url(
                      shop_id, meta["job_id"]),
                  "bw_rate_taka": 5, "colour_rate_taka": 20}
        meta["cloud_doc"] = {"kind": "idcard", "files": files,
                             "filename": "আইডি কার্ড", "pages": 1}
        return result
    name, blob = _decode_part(payload)
    ext = doc_print.validate_document(name or "document.pdf", blob)
    if ext in (".doc", ".docx"):
        return None  # Word: shop PC + Microsoft Word
    if ext in doc_print.IMAGE_EXTS:
        _check_image_pixels(blob)
    src = folder / f"source{ext}"; src.write_bytes(blob)
    files.append(src.name)
    if ext in doc_print.IMAGE_EXTS:
        doc_print.image_to_a4_pdf(src, folder / "document.pdf",
                                  folder / "sheet.jpg")
        pages, preview = 1, signed_preview_url(shop_id,
                                               meta["job_id"])
    else:  # PDF: page count in cloud, print on shop PC
        shutil.copyfile(src, folder / "document.pdf")
        try:
            pages = doc_print.pdf_page_count(folder / "document.pdf")
        except Exception:
            raise ValueError("PDF ফাইলটা খোলা যাচ্ছে না। অন্য PDF দিন।") from None
        if pages > MAX_DOC_PAGES:
            raise ValueError(
                f"ফাইলে অনেক বেশি পৃষ্ঠা। সর্বোচ্চ "
                f"{MAX_DOC_PAGES} পৃষ্ঠা প্রিন্ট করা যাবে। "
                "পৃষ্ঠা ভাগ করে দিন, বা দোকানে বলুন।")
        preview = ""
    meta["cloud_doc"] = {"kind": "image" if ext in doc_print.IMAGE_EXTS
                         else "document", "files": files,
                         "filename": Path(name).name, "pages": pages,
                         "ext": ext}
    return {"doc_id": meta["job_id"], "filename": Path(name).name,
            "pages": pages, "notice": "", "preview_url": preview,
            "bw_rate_taka": 5, "colour_rate_taka": 20}



# ------------------------------------------------------------------ HTTP
CSP = ("default-src 'self'; img-src 'self' data: blob:; "
       "style-src 'self' 'unsafe-inline' "
       "https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; "
       "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "frame-ancestors 'self'; base-uri 'none'; "
       "form-action 'self'")


class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoPrintCloud/1"
    timeout = 30  # S9: slow-loris sockets cannot hang forever

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(30)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        # Structured, path without query (print-link token and
        # preview signatures must never reach the log).
        try:
            log_event("http", method=getattr(self, "command", ""),
                      path=urlparse(self.path).path)
        except Exception:
            pass

    def _privacy_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)

    def send_json(self, obj, code=200, retry_after=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type",
                         "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._privacy_headers()
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("অনুরোধ ঠিক নয়।") from None
        if length < 0:  # S9: negative = read-until-EOF DoS
            raise ValueError("অনুরোধ ঠিক নয়।")
        if length > MAX_BODY:
            raise ValueError("ছবি অনেক বড়। ছোট ছবি দিন।")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("অনুরোধ ঠিক নয়।")
        return data

    def trusted_proxies(self) -> int:
        return trusted_proxy_count()

    def ip(self) -> str:
        """Real client IP. X-Forwarded-For is client-spoofable,
        so only the last TRUSTED_PROXY_COUNT hops are believed:
        with 1 trusted proxy (Render) the rightmost entry is the
        IP that proxy saw; anything the client prepended is
        ignored, so rate limits cannot be bypassed by rotating
        a fake XFF header."""
        trusted = trusted_proxy_count()
        if trusted <= 0:
            return self.client_address[0]
        parts = [p.strip() for p in
                 self.headers.get("X-Forwarded-For", "").split(",")
                 if p.strip()]
        if len(parts) < trusted:
            return self.client_address[0]
        return parts[len(parts) - trusted]

    def shop_not_found(self):
        return self.send_json({
            "error": "দোকান পাওয়া যায়নি। দোকান থেকে নতুন QR "
                     "নিন, বা দোকানে বলুন।",
            "code": "shop_not_found",
            "reprovision_hint": "cloud restart-এ দোকান মুছে "
            "গিয়ে থাকতে পারে; admin একই shop_id দিয়ে আবার "
            "তৈরি করতে পারবেন (auto re-provision), অথবা "
            "DATA_DIR-এ persistent disk বসান।"}, 404)

    def agent_shop(self) -> str | None:
        """Desktop app auth: X-Shop-Id + Bearer pairing token."""
        shop_id = self.headers.get("X-Shop-Id", "")
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if shop_ok(shop_id, token):
            _agent_seen[shop_id] = time.time()
            ai_hdr = self.headers.get("X-Ai-Available")
            if ai_hdr is not None:
                _agent_ai[shop_id] = (ai_hdr.strip() == "1",
                                      time.time())
            return shop_id
        return None

    # -------------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            cleanup_expired()
            if path == "/":
                return self.landing_page()
            if path == "/health":
                info = storage_info()
                return self.send_json({
                    "ok": True, "service": "photo-print-cloud",
                    # P2: never leak the filesystem path publicly.
                    "storage": {"backend": info["backend"],
                                "persistent": info["persistent"],
                                "data_dir_env_set":
                                    info["data_dir_env_set"],
                                "database_url_configured":
                                    info["database_url_configured"]},
                    "trusted_proxy_count": trusted_proxy_count()})
            m = re.fullmatch(r"/s/([\w-]+)/?", path)
            if m:
                return self.customer_page(m.group(1))
            m = re.fullmatch(r"/s/([\w-]+)/api/options", path)
            if m:
                return self.customer_options(m.group(1))
            m = re.fullmatch(r"/s/([\w-]+)/api/ai-request/([\w-]+)", path)
            if m:
                return self.ai_status(m.group(1), m.group(2))
            m = re.fullmatch(r"/s/([\w-]+)/api/order/([\w-]+)", path)
            if m:
                return self.order_status(m.group(1), m.group(2))
            if path in ("/static/logo.png", "/static/logo.svg") or \
                    re.fullmatch(r"/s/[\w-]+/logo\.(png|svg)", path):
                return self.logo_file(path)
            m = re.fullmatch(r"/s/([\w-]+)/preview/([\w-]+)\.jpg", path)
            if m:
                return self.preview_file(m.group(1), m.group(2))
            if api().handle(self, "GET", path):
                return
            if path == "/api/agent/settings":
                shop_id = self.agent_shop()
                if not shop_id:
                    return self.send_json({"error": "unauthorized"}, 401)
                return self.send_json({
                    "settings": api().store.settings(shop_id),
                    "settings_version":
                        api().store.settings_version(shop_id)})
            if path == "/api/agent/jobs":
                shop_id = self.agent_shop()
                if not shop_id:
                    return self.send_json({"error": "unauthorized"}, 401)
                return self.send_json({"jobs": queued_jobs(shop_id)})
            m = re.fullmatch(r"/api/agent/jobs/([\w-]+)/file/([\w.]+)", path)
            if m:
                return self.agent_file(m.group(1), m.group(2))
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception:
            import traceback; traceback.print_exc()
            return self.send_json({"error": "সমস্যা হয়েছে"}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            cleanup_expired()
            if api().handle(self, "POST", path):
                return
            if path == "/api/agent/order-status":
                return self.agent_order_status()
            if path == "/api/shops/register":
                admin = os.environ.get("CLOUD_ADMIN_TOKEN", "")
                given = self.headers.get("X-Admin-Token", "")
                if not admin or not hmac.compare_digest(admin, given):
                    return self.send_json({"error": "unauthorized"}, 401)
                data = self.read_json()
                want_id = str(data.get("shop_id") or "").strip()
                if want_id and want_id in load_shops() \
                        and not data.get("force_rotate"):
                    return self.send_json(
                        {"error": "shop already exists",
                         "code": "shop_exists"}, 409)
                return self.send_json(
                    register_shop(str(data.get("shop_name") or ""),
                                  want_id or None), 201)
            m = re.fullmatch(
                r"/s/([\w-]+)/api/(preview|print|ai-request|doc/preview|doc/print|idcard/preview)", path)
            if m:
                return self.customer_job(m.group(1), m.group(2),
                                         self.read_json())
            m = re.fullmatch(r"/api/agent/jobs/([\w-]+)/result", path)
            if m:
                return self.agent_result(m.group(1))
            m = re.fullmatch(
                r"/api/agent/jobs/([\w-]+)/heartbeat", path)
            if m:
                return self.agent_heartbeat(m.group(1))
            m = re.fullmatch(r"/api/agent/ai-status", path)
            if m:
                return self.agent_ai_status()
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception:
            import traceback; traceback.print_exc()
            return self.send_json({"error": "সমস্যা হয়েছে"}, 500)

    def do_PUT(self):
        path = urlparse(self.path).path
        try:
            if api().handle(self, "PUT", path):
                return
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception:
            import traceback; traceback.print_exc()
            return self.send_json({"error": "সমস্যা হয়েছে"}, 500)

    do_PATCH = do_PUT

    # ----------------------------------------------------------- customer
    def landing_page(self):
        # Public landing page for the root domain. No shop list
        # or shop links here by design: each shop's customer
        # page is reachable only through that shop's QR (/s/...).
        body = (STATIC / "landing.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._privacy_headers()
        self.end_headers()
        self.wfile.write(body)

    def customer_page(self, shop_id: str):
        if shop_id not in load_shops():
            return self.shop_not_found()
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        # Point the existing customer page at this shop's cloud APIs.
        html = html.replace('fetch("/api/', f'fetch("/s/{shop_id}/api/')
        pl = (parse_qs(urlparse(self.path).query).get("pl")
              or [""])[0]
        if pl:
            state = api().store.print_link_state(shop_id, pl)
            if state != "ok":
                return self.send_json(
                    {"error": "এই প্রিন্ট link-এর মেয়াদ শেষ বা "
                              "আগেই ব্যবহার হয়েছে। দোকান থেকে "
                              "নতুন link নিন।"}, 410)
            # One-time link: tag this page's API calls with the
            # token; relay consumes it on the print order.
            inject = ("<script>const _pl=" + json.dumps(pl) + ";"
                      "const _f=window.fetch;window.fetch=(u,o)=>"
                      "_f(typeof u==='string'&&u.includes('/api/')"
                      "?u+(u.includes('?')?'&':'?')+'pl='+"
                      "encodeURIComponent(_pl):u,o);</script>")
            html = html.replace("</body>", inject + "</body>") \
                if "</body>" in html else html + inject
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._privacy_headers()
        self.end_headers()
        self.wfile.write(body)

    def logo_file(self, request_path=""):
        # logo.png is a binary asset shipped in the Windows
        # package; the GitHub/Render copy carries the same logo
        # embedded in logo.svg (text), so fall back to it.
        if request_path.endswith(".svg"):
            path, ctype = STATIC / "logo.svg", "image/svg+xml"
        else:
            path, ctype = STATIC / "logo.png", "image/png"
            if not path.is_file():
                path, ctype = STATIC / "logo.svg", "image/svg+xml"
        if not path.is_file():
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def order_status(self, shop_id: str, order_id: str):
        """C3 true status: the LEDGER (desktop printing/done/
        failed) wins. A print job being 'done' only means the
        shop PC accepted it — never tell the customer the print
        is finished before it is."""
        order = None
        try:
            order = api().store.get_order(shop_id, order_id)
        except Exception:
            order = None
        job = load_job(shop_id, order_id)
        if not order and not job:
            return self.send_json(
                {"error": "অর্ডার পাওয়া যায়নি"}, 404)
        if order:
            st = order["status"]
            if st == "pending":
                st = "queued"
            return self.send_json({
                "order_id": order_id, "status": st,
                "price_taka": order.get("price_taka")})
        st = str(job.get("status") or "queued")
        if st in ("building", "claimed", "done"):
            st = "queued"  # accepted != printed
        return self.send_json({"order_id": order_id, "status": st,
                               "price_taka": None})

    def customer_options(self, shop_id: str):
        """Options served by the relay itself: sizes/backgrounds/
        quantities render even when the shop PC is offline.
        Prices/rates come from shop settings (one source, P2);
        ai_edit_available is TRUE only when the desktop is
        online AND last reported AI configured+approvable
        (C13 — never a hard-coded True)."""
        shops = load_shops()
        if shop_id not in shops:
            return self.shop_not_found()
        online = agent_online(shop_id)
        ai_reported, ai_seen = _agent_ai.get(shop_id, (False, 0))
        ai_available = bool(online and ai_reported
                            and time.time() - ai_seen
                            < AGENT_ONLINE_SECONDS)
        settings = api().store.settings(shop_id)
        payload = {
            "presets": [
                {"id": pid, "label": PRESET_LABELS[pid],
                 "width_mm": PRESET_MM[pid][0],
                 "height_mm": PRESET_MM[pid][1],
                 "quantities": PRESET_QUANTITIES[pid]}
                for pid in PRESET_LABELS],
            "backgrounds": [
                {"id": bid, "label": BACKGROUND_LABELS[bid],
                 "color": BACKGROUND_COLORS[bid]}
                for bid in BACKGROUND_LABELS],
            "ai_edit_available": ai_available,
            "ai_unavailable_reason": (
                None if ai_available else
                "দোকানের কম্পিউটার বন্ধ আছে" if not online else
                "AI এডিট এখন চালু নেই, দোকানে বলুন"),
            "shop_online": online,
            "ai_edit_price_taka": settings["ai_edit_price_taka"],
            "doc_bw_price_taka": settings["doc_bw_price_taka"],
            "doc_colour_price_taka":
                settings["doc_colour_price_taka"],
            "max_doc_pages": MAX_DOC_PAGES,
            "shop_name": shops[shop_id].get("shop_name", ""),
            "prices_taka": settings["prices_taka"],
            "default_preset": "passport_shop",
            "default_background": "white",
        }
        return self.send_json(payload)


    def _customer_key(self, shop_id: str) -> str:
        # Hashed per-customer key (S10): never store raw IP in jobs.
        return hashlib.sha256(
            f"{shop_id}:{self.ip()}".encode()).hexdigest()[:24]

    def _validate_print_ref(self, shop_id: str, kind: str,
                            payload: dict) -> dict:
        """C7: a print must reference a real, finished preview of
        the right kind — checked BEFORE quota or the one-time
        link is consumed, so a fake/stale id burns nothing."""
        ref = str(payload.get("preview_id")
                  or payload.get("doc_id") or "")
        meta = load_job(shop_id, ref) if ref else None
        want = ("preview",) if kind == "print" else (
            "doc/preview", "idcard/preview")
        if not meta or meta["kind"] not in want \
                or meta["status"] != "done" \
                or not isinstance(meta.get("result"), dict):
            raise ValueError(
                "প্রিভিউ পাওয়া যায়নি বা তৈরি হয়নি। "
                "আবার ছবি তৈরি করে দেখুন।")
        if time.time() - float(meta.get("created_epoch") or 0) \
                > JOB_TTL:
            raise ValueError(
                "প্রিভিউর সময় শেষ। আবার ছবি তৈরি করুন।")
        result = meta["result"]
        if kind == "print":
            preset = result.get("preset") or \
                (meta.get("payload") or {}).get("preset")
            count = result.get("count")
            if preset not in PRESET_LABELS or \
                    count not in PRESET_QUANTITIES.get(preset, []):
                raise ValueError("প্রিভিউ ঠিক নয়। আবার তৈরি করুন।")
            if payload.get("count") and \
                    int(payload["count"]) != int(count):
                raise ValueError("সংখ্যা বদলেছেন। আবার প্রিভিউ দেখুন।")
        else:
            pages = int(result.get("pages") or 0)
            if pages < 1:
                raise ValueError("ফাইল ঠিক নয়। আবার দিন।")
            if pages > MAX_DOC_PAGES:
                raise ValueError(
                    f"ফাইলে অনেক বেশি পৃষ্ঠা। সর্বোচ্চ "
                    f"{MAX_DOC_PAGES} পৃষ্ঠা প্রিন্ট করা যাবে।")
        return meta

    def _ai_binding_for(self, shop_id: str, payload: dict,
                        preview_meta: dict | None) -> str | None:
        """Binding of the preview being printed (C8)."""
        src_payload = (preview_meta or {}).get("payload") or {}
        result = (preview_meta or {}).get("result") or {}
        image_id = src_payload.get("image_id")
        path = upload_path(shop_id, str(image_id or ""))
        if path is None:
            return None
        return ai_binding(
            hashlib.sha256(path.read_bytes()).hexdigest(),
            result.get("preset") or src_payload.get("preset"),
            result.get("background")
            or src_payload.get("background"),
            result.get("zoom", src_payload.get("zoom", 1.0)),
            result.get("offset_y",
                       src_payload.get("offset_y", 0.0)))

    def _print_response(self, shop_id: str, job_id: str,
                        detail: dict | None, message: str,
                        code: int = 200, duplicate: bool = False):
        """C4: EVERY print response carries order_id, true
        status, price and message (no more ৳undefined)."""
        order = None
        try:
            order = api().store.get_order(shop_id, job_id)
        except Exception:
            pass
        status = (order or {}).get("status") or "queued"
        if status == "pending":
            status = "queued"
        price = (order or {}).get("price_taka")
        if price is None and detail:
            price = detail.get("price_taka")
        body = {"order_id": job_id, "status": status,
                "price_taka": price, "message": message}
        if duplicate:
            body["duplicate"] = True
        return self.send_json(body, code)

    def customer_job(self, shop_id: str, kind: str, payload: dict):
        if shop_id not in load_shops():
            return self.shop_not_found()
        # P2 shared-IP: separate buckets per action, generous
        # preview bucket — CGNAT neighbours must not 429 each
        # other out of normal use. Retry-After on every 429.
        bucket, limit = {
            "preview": ("preview", 300),
            "doc/preview": ("preview", 300),
            "idcard/preview": ("preview", 300),
            "ai-request": ("ai", 30),
            "print": ("print-req", 60),
            "doc/print": ("print-req", 60),
        }.get(kind, ("cust", 120))
        if not rate_ok(f"{bucket}:{shop_id}:{self.ip()}",
                       limit, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে করুন।"},
                429, retry_after=60)
        pl = (parse_qs(urlparse(self.path).query).get("pl")
              or [""])[0]
        is_print = kind in ("print", "doc/print")
        preview_meta = None
        detail = None
        meta = None
        if kind == "ai-request":
            payload = {**payload,
                       "customer_key": self._customer_key(shop_id)}
            # S10 per-customer + per-shop pending cap.
            pending = []
            root = DATA / "jobs" / shop_id
            if root.is_dir():
                for job in root.iterdir():
                    m = load_job(shop_id, job.name)
                    if m and m["kind"] == "ai-request" and (
                            m["status"] in ("queued", "claimed",
                                            "building")
                            or (m.get("result") or {}).get(
                                "status") in ("pending",
                                              "running")):
                        pending.append(m)
            mine = [m for m in pending
                    if (m.get("payload") or {}).get("customer_key")
                    == payload["customer_key"]]
            if len(mine) >= AI_PENDING_PER_CUSTOMER or \
                    len(pending) >= AI_PENDING_PER_SHOP:
                log_event("ai_pending_cap", shop_id=shop_id)
                return self.send_json(
                    {"error": "আগের AI এডিটের অনুরোধ এখনো "
                              "বাকি আছে। দোকানের অনুমোদনের "
                              "অপেক্ষা করুন।"}, 429,
                    retry_after=60)
        if is_print:
            # C7 validate first: nothing is consumed on failure.
            try:
                preview_meta = self._validate_print_ref(
                    shop_id, kind, payload)
            except ValueError as exc:
                return self.send_json({"error": str(exc)}, 400)
            key = payload.get("idempotency_key")
            if key is not None and not re.fullmatch(
                    r"[\w-]{8,128}", str(key)):
                return self.send_json(
                    {"error": "অনুরোধ ঠিক নয়। আবার চেষ্টা করুন।"},
                    400)
            ai_verified = False
            ai_id = str(payload.get("ai_request_id") or "")
            if ai_id:
                ai_job = load_job(shop_id, ai_id)
                done_ai = bool(
                    ai_job and ai_job["kind"] == "ai-request"
                    and (ai_job.get("result") or {}).get("status")
                    == "done")
                if done_ai:
                    # C8: approval must be bound to THIS image/
                    # preset/background/framing.
                    expected = self._ai_binding_for(
                        shop_id, payload, preview_meta)
                    bound = (ai_job.get("ai_binding")
                             or (ai_job.get("result") or {})
                             .get("ai_binding"))
                    if bound and expected and \
                            not hmac.compare_digest(bound, expected):
                        log_event("ai_binding_mismatch",
                                  shop_id=shop_id)
                        return self.send_json(
                            {"error": "AI এডিট এই ছবির জন্য নয়। "
                                      "নতুন করে AI এডিটের "
                                      "অনুমোদন নিন।"}, 400)
                    ai_verified = bool(bound and expected)
            try:
                detail = api().order_detail(
                    shop_id, kind, payload, preview_meta,
                    ai_verified=ai_verified)
            except ValueError as exc:
                return self.send_json({"error": str(exc)}, 400)
            sheets = int(detail.get("sheets") or 1)
            if sheets > MAX_SHEETS_PER_ORDER:
                return self.send_json(
                    {"error": "একবারে এত বেশি পৃষ্ঠা প্রিন্ট করা "
                              "যাবে না। ভাগ করে প্রিন্ট করুন, "
                              "বা দোকানে বলুন।"}, 400)
            if pl and api().store.print_link_state(
                    shop_id, pl) != "ok":
                return self.send_json(
                    {"error": "এই প্রিন্ট link আগেই ব্যবহার "
                              "হয়েছে বা মেয়াদ শেষ।"}, 410)
            # C6 atomic: duplicate check + sheet/order quota +
            # one-time link + job + ledger row in ONE lock, so
            # a double-tap can never create two prints.
            with _print_lock:
                dup = find_print_job(shop_id, kind, payload)
                if dup is not None:
                    return self._duplicate_print(shop_id, dup)
                if not rate_ok(
                        f"print-ip:{shop_id}:{self.ip()}",
                        PRINT_QUOTA_IP, PRINT_QUOTA_WINDOW) \
                        or not rate_ok(
                            f"print-shop:{shop_id}",
                            PRINT_QUOTA_SHOP, PRINT_QUOTA_WINDOW) \
                        or not rate_ok(
                            f"sheets-ip:{shop_id}:{self.ip()}",
                            PRINT_SHEET_QUOTA_IP,
                            PRINT_QUOTA_WINDOW, cost=sheets) \
                        or not rate_ok(
                            f"sheets-shop:{shop_id}",
                            PRINT_SHEET_QUOTA_SHOP,
                            PRINT_QUOTA_WINDOW, cost=sheets):
                    log_event("print_quota_rejected",
                              shop_id=shop_id, sheets=sheets)
                    return self.send_json(
                        {"error": "অনেকগুলো প্রিন্ট পাঠানো হয়েছে। "
                                  "একটু পরে আবার করুন, বা "
                                  "দোকানে বলুন।"}, 429,
                        retry_after=PRINT_QUOTA_WINDOW)
                if pl and not api().store.consume_print_link(
                        shop_id, pl):
                    return self.send_json(
                        {"error": "এই প্রিন্ট link আগেই ব্যবহার "
                                  "হয়েছে বা মেয়াদ শেষ।"}, 410)
                meta = create_job(shop_id, kind, payload,
                                  status="queued")
                api().store.record_order(
                    shop_id,
                    "photo" if kind == "print" else "document",
                    meta["job_id"], detail)
                log_event("print_created", shop_id=shop_id,
                          kind=kind, sheets=sheets)
        # Upload-once: store the photo, keep only image_id in
        # the job. Desktop-bound jobs (AI/print rebuild) get
        # the image injected back below, desktop unchanged.
        if kind in ("preview", "ai-request") and \
                (payload.get("image") or payload.get("image_id")):
            try:
                _path, _iid = store_upload(shop_id, payload)
            except ValueError as exc:
                return self.send_json({"error": str(exc)}, 400)
            payload = {**payload, "image_id": _iid}
            payload.pop("image", None)
            if kind == "ai-request" or payload.get("ai_edit"):
                import base64 as _b64
                payload["image"] = ("data:image/jpeg;base64," +
                                    _b64.b64encode(
                                        _path.read_bytes()).decode())
        # Cloud-built jobs start 'building' so the desktop can
        # never claim them half-made; desktop-bound jobs queue.
        cloud_built = kind in ("doc/preview", "idcard/preview") or \
            (kind == "preview" and not payload.get("ai_edit"))
        if meta is None:
            meta = create_job(shop_id, kind, payload,
                              status="building" if cloud_built
                              else "queued")
            if kind == "ai-request":
                # C8 binding stored with the job at creation.
                binding = None
                up = upload_path(
                    shop_id, str(payload.get("image_id") or ""))
                if up is not None:
                    binding = ai_binding(
                        hashlib.sha256(
                            up.read_bytes()).hexdigest(),
                        payload.get("preset"),
                        payload.get("background"),
                        payload.get("zoom", 1.0),
                        payload.get("offset_y", 0.0))
                if binding:
                    meta = update_job(shop_id, meta["job_id"],
                                      ai_binding=binding) or meta
        if kind in ("doc/preview", "idcard/preview"):
            if not _preview_sem.acquire(timeout=15):
                update_job(shop_id, meta["job_id"], status="failed",
                           error="অনেকজন একসঙ্গে ছবি তৈরি করছেন। "
                                 "একটু পরে আবার করুন।")
                return self.send_json(
                    {"error": "অনেকজন একসঙ্গে ছবি তৈরি করছেন। "
                              "একটু পরে আবার করুন।"}, 429)
            try:
                result = cloud_doc_preview(shop_id, meta, kind, payload)
            except ValueError as exc:
                update_job(shop_id, meta["job_id"], status="failed",
                           error=str(exc))
                return self.send_json({"error": str(exc)}, 400)
            except Exception:
                import traceback; traceback.print_exc()
                err = "ছবি তৈরি করা যায়নি। আবার চেষ্টা করুন।"
                update_job(shop_id, meta["job_id"], status="failed",
                           error=err)
                return self.send_json({"error": err}, 500)
            finally:
                _preview_sem.release()
            if result is not None:
                # Snapshot the rates the customer saw into the
                # stored result; ledger uses this snapshot.
                result = api().apply_settings_to_result(
                    shop_id, kind, result)
                cloud_doc = meta.get("cloud_doc")
                meta = load_job(shop_id, meta["job_id"]) or meta
                meta.update(status="done", result=result,
                            cloud_doc=cloud_doc)
                meta["payload"] = {}  # files on disk, keep job small
                save_job(meta)
                return self.send_json(result)
            # Word file: needs shop PC. Fail fast in Bangla if
            # offline instead of hanging on 'ফাইল দেখা হচ্ছে…'.
            if not agent_online(shop_id):
                msg = ("Word ফাইল প্রিন্ট করতে দোকানের কম্পিউটার চালু "
                       "থাকতে হবে। এখন বন্ধ আছে — দোকানে বলুন, "
                       "বা PDF করে দিন।")
                update_job(shop_id, meta["job_id"], status="failed",
                           error=msg)
                return self.send_json({"error": msg}, 503)
            update_job(shop_id, meta["job_id"], status="queued")
        if kind == "doc/print":
            prev = preview_meta
            if prev and prev.get("cloud_doc"):
                payload = {**payload, "cloud_doc": prev["cloud_doc"]}
                update_job(shop_id, meta["job_id"], payload=payload)
        if kind == "preview" and not payload.get("ai_edit"):
            # Cloud preview: runs HERE like the demo; desktop is
            # only for print + AI approval. Concurrency-limited
            # so simultaneous previews cannot OOM the relay.
            if not _preview_sem.acquire(timeout=15):
                update_job(shop_id, meta["job_id"], status="failed",
                           error="অনেকজন একসঙ্গে ছবি তৈরি করছেন। "
                                 "একটু পরে আবার করুন।")
                return self.send_json(
                    {"error": "অনেকজন একসঙ্গে ছবি তৈরি করছেন। "
                              "একটু পরে আবার করুন।"}, 429)
            try:
                result = cloud_preview(shop_id, meta, payload)
            except ValueError as exc:
                update_job(shop_id, meta["job_id"], status="failed",
                           error=str(exc))
                return self.send_json({"error": str(exc)}, 400)
            except Exception:
                import traceback; traceback.print_exc()
                err = "ছবি তৈরি করা যায়নি। আবার চেষ্টা করুন।"
                update_job(shop_id, meta["job_id"], status="failed",
                           error=err)
                return self.send_json({"error": err}, 500)
            finally:
                _preview_sem.release()
            # Price snapshot: store the settings-applied result
            # (what the customer saw), not the default prices.
            result = api().apply_settings_to_result(
                shop_id, kind, result)
            meta = load_job(shop_id, meta["job_id"]) or meta
            meta.update(status="done", result=result,
                        cloud_preview=True, payload=payload)
            save_job(meta)
            return self.send_json(result)
        if kind == "print":
            # Cloud-made preview: hand the desktop the original
            # choices so it can rebuild the sheet locally (rembg
            # quality) before printing.
            prev = preview_meta
            if prev and prev.get("cloud_preview"):
                cp = dict(prev["payload"])
                if not cp.get("image") and cp.get("image_id"):
                    up = upload_path(shop_id, str(cp["image_id"]))
                    if up:
                        import base64 as _b64
                        cp["image"] = ("data:image/jpeg;base64," +
                                       _b64.b64encode(
                                           up.read_bytes()).decode())
                payload = {**payload, "cloud_preview": cp}
                update_job(shop_id, meta["job_id"], payload=payload)
        if is_print:
            if not agent_online(shop_id):
                # Queued truthfully and fast (no 55s hang): it
                # prints when the shop PC comes back; quota +
                # idempotency above bound the spam risk.
                return self._print_response(
                    shop_id, meta["job_id"], detail,
                    "প্রিন্টের জন্য পাঠানো হয়েছে। দোকানের "
                    "কম্পিউটার চালু হলেই প্রিন্ট হবে। "
                    "দোকানদার ছবি দেবেন।", 202)
        if kind == "ai-request":
            # AI approval lock intact: desktop creates the local
            # request + panel Approve. Offline = fail FAST with
            # a failed status, never a long false 'pending'.
            if not agent_online(shop_id):
                msg = ("দোকানের কম্পিউটার চালু নেই। AI এডিটের "
                       "জন্য দোকানে বলুন।")
                update_job(shop_id, meta["job_id"], status="failed",
                           error=msg,
                           result={"request_id": meta["job_id"],
                                   "status": "failed"})
                return self.send_json({"error": msg,
                                       "request_id": meta["job_id"],
                                       "status": "failed"}, 503)
            done = wait_job(shop_id, meta["job_id"],
                            timeout=AI_WAIT_SECONDS)
            if done and done["status"] == "done":
                return self.send_json(done["result"], 201)
            if done and done["status"] == "failed":
                return self.send_json({"error": done["error"],
                                       "status": "failed"}, 400)
            # Still being created: hand back the id to poll
            # ai-status instead of hanging/erroring.
            return self.send_json(
                {"request_id": meta["job_id"], "status": "pending"},
                202)
        if kind == "preview" and payload.get("ai_edit") \
                and not agent_online(shop_id):
            msg = "দোকানের কম্পিউটার চালু নেই। দোকানে বলুন।"
            update_job(shop_id, meta["job_id"], status="failed",
                       error=msg)
            return self.send_json({"error": msg}, 503)
        done = wait_job(shop_id, meta["job_id"])
        if done is None:
            return self.send_json({"error": "সময় শেষ। আবার চেষ্টা করুন।"},
                                  410)
        if done["status"] == "done":
            if is_print:
                # Job done = shop PC accepted it (queued), the
                # ledger carries the true printing status (C3).
                return self._print_response(
                    shop_id, meta["job_id"], detail,
                    "প্রিন্টের জন্য পাঠানো হয়েছে। "
                    "দোকানদার ছবি দেবেন।")
            result = api().apply_settings_to_result(
                shop_id, kind, done["result"])
            if kind in ("doc/preview", "idcard/preview") and \
                    isinstance(result, dict):
                if int(result.get("pages") or 0) > MAX_DOC_PAGES:
                    update_job(
                        shop_id, meta["job_id"], status="failed",
                        error="ফাইলে অনেক বেশি পৃষ্ঠা।")
                    return self.send_json(
                        {"error": f"ফাইলে অনেক বেশি পৃষ্ঠা। "
                                  f"সর্বোচ্চ {MAX_DOC_PAGES} "
                                  "পৃষ্ঠা প্রিন্ট করা যাবে।"}, 400)
                if result.get("preview_url"):
                    result = {**result, "preview_url":
                              signed_preview_url(
                                  shop_id, meta["job_id"])}
                    update_job(shop_id, meta["job_id"],
                               result=result)
            if kind == "preview" and isinstance(result, dict) \
                    and result.get("preview_url"):
                result = {**result,
                          "preview_url": signed_preview_url(
                              shop_id, meta["job_id"]),
                          "single_url": signed_preview_url(
                              shop_id, meta["job_id"],
                              single=True)}
                update_job(shop_id, meta["job_id"], result=result)
            return self.send_json(result)
        if done["status"] == "failed":
            if is_print:
                try:
                    api().on_order_status(
                        shop_id, meta["job_id"], "failed",
                        {"error": done["error"]})
                except Exception:
                    pass
            return self.send_json({"error": done["error"]}, 400)
        if is_print:
            return self._print_response(
                shop_id, meta["job_id"], detail,
                "প্রিন্টের জন্য পাঠানো হয়েছে। দোকানদার ছবি দেবেন।",
                202)
        return self.send_json(
            {"error": "দোকানের কম্পিউটার সাড়া দিচ্ছে না। দোকানে বলুন।"},
            503)

    def _duplicate_print(self, shop_id: str, dup: dict):
        """Idempotent print retry: same order, no second print,
        no second ledger row; true status + price (C3/C4)."""
        return self._print_response(
            shop_id, dup["job_id"], None,
            "প্রিন্টের জন্য আগেই পাঠানো হয়েছে। দোকানদার ছবি দেবেন।",
            202, duplicate=True)

    def ai_status(self, shop_id: str, cloud_ai_id: str):
        meta = load_job(shop_id, cloud_ai_id)
        if not meta or meta["kind"] != "ai-request":
            return self.send_json({"error": "অনুরোধ পাওয়া যায়নি"}, 404)
        status = (meta.get("result") or {}).get("status", "pending")
        error = meta.get("error")
        if meta["status"] == "failed":
            status = "failed"
        elif status in ("pending", "running"):
            age = time.time() - float(meta.get("created_epoch") or 0)
            if age > 10 * 60:
                # Approval window (10 min) over: say expired
                # instead of pending forever.
                status = "expired"
            elif not agent_online(shop_id) and age > 180:
                # PC went offline mid-approval: fail honestly
                # instead of a false pending.
                status = "failed"
                error = error or ("দোকানের computer বন্ধ হয়ে "
                                  "গেছে। দোকানে বলুন।")
        return self.send_json({"request_id": cloud_ai_id,
                               "status": status, "error": error})

    def preview_file(self, shop_id: str, preview_id: str):
        # S9: signed, expiring URL only — a guessed preview id
        # alone no longer opens a customer's photo.
        if not preview_sig_ok(shop_id, preview_id,
                              urlparse(self.path).query):
            return self.send_json(
                {"error": "ছবির link-এর মেয়াদ শেষ। "
                          "আবার প্রিভিউ দেখুন।"}, 403)
        if preview_id.endswith("-single"):
            path = (job_dir(shop_id, preview_id[:-7])
                    / "sheet_single.jpg")
        else:
            path = job_dir(shop_id, preview_id) / "sheet.jpg"
        if not path.is_file():
            return self.send_json({"error": "ছবি পাওয়া যায়নি"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self._privacy_headers()
        self.end_headers()
        self.wfile.write(body)

    # -------------------------------------------------------------- agent
    def agent_file(self, job_id: str, name: str):
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        path = job_dir(shop_id, job_id) / name
        if not path.is_file():
            return self.send_json({"error": "file not found"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def agent_result(self, job_id: str):
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        data = self.read_json()
        with _job_lock:
            meta = load_job(shop_id, job_id)
            if not meta:
                return self.send_json({"error": "job not found"}, 404)
            # Idempotent result: first terminal result wins; a
            # retry/duplicate never re-prints or re-ledgers.
            if meta["status"] in ("done", "failed"):
                return self.send_json({"ok": True, "duplicate": True})
            given_claim = data.get("claim_token")
            if meta.get("claim_token") and (
                    not given_claim or not hmac.compare_digest(
                        str(given_claim),
                        str(meta["claim_token"]))):
                # C9: claim token is mandatory — a stale/foreign
                # result can never complete (or double-print).
                return self.send_json(
                    {"error": "stale claim", "code": "stale_claim"},
                    409)
            if data.get("sheet_jpg_b64"):
                import base64
                (job_dir(shop_id, job_id) / "sheet.jpg").write_bytes(
                    base64.b64decode(data["sheet_jpg_b64"]))
            meta["status"] = "failed" if data.get("error") else "done"
            meta["error"] = data.get("error")
            meta["result"] = data.get("result")
            meta["claim_token"] = None
            meta["lease_expires_epoch"] = None
            save_job(meta)
            kind = meta["kind"]
        if kind in ("print", "doc/print"):
            result = data.get("result") or {}
            if data.get("error"):
                api().on_order_status(shop_id, job_id, "failed",
                                      {"error": data.get("error")})
            else:
                # Accepted into the shop queue; desktop later
                # pushes printing/done via /api/agent/order-status.
                # Ledger price snapshot is NOT overwritten here.
                api().store.update_order(
                    shop_id, job_id, "queued",
                    {"local_order_id": result.get("order_id")})
        return self.send_json({"ok": True})

    def agent_heartbeat(self, job_id: str):
        """C9 lease heartbeat: long desktop work (Word/AI) keeps
        its claim instead of expiring into a second print."""
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        data = self.read_json()
        with _job_lock:
            meta = load_job(shop_id, job_id)
            if not meta:
                return self.send_json(
                    {"error": "job not found"}, 404)
            if meta["status"] != "claimed" or \
                    not meta.get("claim_token") or \
                    not hmac.compare_digest(
                        str(data.get("claim_token") or ""),
                        str(meta["claim_token"])):
                return self.send_json(
                    {"error": "stale claim",
                     "code": "stale_claim"}, 409)
            meta["lease_expires_epoch"] = \
                time.time() + JOB_LEASE_SECONDS
            save_job(meta)
        return self.send_json({"ok": True})

    def agent_order_status(self):
        """Desktop pushes real print status (printing/done/...)."""
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        data = self.read_json()
        status = str(data.get("status") or "")
        if status not in ("printing", "done", "failed", "cancelled"):
            return self.send_json({"error": "status ঠিক নয়"}, 400)
        order = api().on_order_status(
            shop_id, str(data.get("job_id") or ""), status,
            {"local_order_id": data.get("local_order_id")})
        if order is None:
            return self.send_json({"error": "order not found"}, 404)
        return self.send_json({"ok": True, "status": status})

    def agent_ai_status(self):
        """Desktop pushes AI approval status for customer polling.
        Terminal AI statuses (done/failed/rejected/expired) are
        sticky so the customer never flips back to pending."""
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        data = self.read_json()
        status = str(data.get("status") or "pending")
        if status not in ("pending", "running", "done", "failed",
                          "rejected", "expired"):
            return self.send_json({"error": "status ঠিক নয়"}, 400)
        with _job_lock:
            meta = load_job(shop_id, str(data.get("job_id") or ""))
            if not meta:
                return self.send_json({"error": "job not found"}, 404)
            current = (meta.get("result") or {}).get("status")
            if current in ("done", "failed", "rejected", "expired") \
                    and status != current:
                return self.send_json({"ok": True, "duplicate": True})
            meta["result"] = {**(meta.get("result") or {}),
                              "request_id": meta["job_id"],
                              "status": status}
            if data.get("error"):
                meta["error"] = data["error"]
            save_job(meta)
        return self.send_json({"ok": True})

class RelayServer(ThreadingHTTPServer):
    """S9 thread cap: bounded worker threads, excess
    connections wait in the listen backlog instead of
    spawning unbounded threads (memory DoS)."""
    daemon_threads = True
    request_queue_size = 128
    _sem = threading.BoundedSemaphore(
        max(4, int(os.environ.get("CLOUD_MAX_THREADS", 64))))

    def process_request(self, request, client_address):
        self._sem.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request,
                                           client_address)
        finally:
            self._sem.release()


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    DATA.mkdir(parents=True, exist_ok=True)
    info = storage_info()
    if not info["persistent"]:
        print("WARNING: " + info["note"])
    server = RelayServer(("0.0.0.0", port), Handler)
    log_event("relay_started", port=port,
              persistent=info["persistent"])
    server.serve_forever()


if __name__ == "__main__":
    main()

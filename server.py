#!/usr/bin/env python3
"""QR Photo Print — Step 2: customer page + print queue signal.

Stdlib-only HTTP server (no Flask needed). Customer scans shop QR,
opens this page on phone, uploads/takes a photo, picks size preset,
background and quantity (ONLY multiples of 4, max 24 / page capacity),
sees the sheet preview, taps Print. Print does NOT print here: it
creates a queue order (queue/<order_id>/order.json + sheet.pdf) that
the shop-PC print agent (step 4) polls via GET /api/queue and
acknowledges via POST /api/queue/<id>/status. No fake printing.

Run:  .venv/bin/python server.py [--port 8765] [--host 0.0.0.0]
Customer page: http://<PC-IP>:8765/    Shop queue: /queue
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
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

import ai_security as aisec
import doc_print
import openrouter_edit as ore
import sheet_engine as se
import shop_config

# Desktop app sets PHOTO_PRINT_HOME to a writable app-data
# folder (frozen .exe cannot write next to itself).
BASE = Path(os.environ.get("PHOTO_PRINT_HOME")
            or Path(__file__).resolve().parent)
DATA = BASE / "data"
PREVIEWS = DATA / "previews"
AI_REQUESTS = DATA / "ai_requests"
UPLOADS = DATA / "uploads"
QUEUE = BASE / "queue"
STATIC = BASE / "static"
if not STATIC.is_dir():  # frozen desktop app: bundled static/
    STATIC = Path(__file__).resolve().parent / "static"
MAX_UPLOAD = 15 * 1024 * 1024  # 15 MB
PREVIEW_TTL = 2 * 3600  # previews (customer photos) expire in 2h
AI_REQUEST_TTL = 10 * 60   # shop must approve within 10 minutes
AI_RESULT_TTL = 30 * 60    # approved AI result usable for preview
MAX_PIXELS = 40_000_000  # decompression-bomb guard

# Customer-facing presets (owner 2026-12-29). Bangla labels.
PRESET_LABELS = {
    "passport_shop": "পাসপোর্ট সাইজ (দোকানের মাপ ৩৮×৪৮)",
    "passport_40x50": "পাসপোর্ট সাইজ (৪০×৫০)",
    "passport_govt": "সরকারি ফর্ম (৪৫×৫৫)",
    "passport_visa": "ভিসা (৩৫×৪৫)",
    # Stamp sizes removed entirely (owner 2026-12-29: stamp size
    # no longer runs, nothing stamp-related is needed).
}
BACKGROUND_LABELS = {
    "white": "সাদা",
    "light_blue": "হালকা নীল",
    "soft_grey": "হালকা ধূসর",
    "light_green": "হালকা সবুজ",
    "light_pink": "হালকা গোলাপি",
    "cream": "ক্রিম",
    "lavender": "হালকা বেগুনি",
    "original": "আসলটাই থাকুক",
}
QUANTITIES = [4, 8, 12, 16, 20, 24]  # multiples of 4 only (owner)


def capacity_for(preset: str) -> int:
    """Max copies of this preset that fit one portrait A4 page."""
    w, h = se.PRESETS[preset]
    for count in range(48, 0, -1):
        try:
            se.plan_layout(w, h, count)
            return count
        except ValueError:
            continue
    return 0


def allowed_quantities(preset: str) -> list[int]:
    cap = min(capacity_for(preset), 24)
    return [q for q in QUANTITIES if q <= cap]


def options_payload() -> dict:
    return {
        "presets": [
            {"id": pid, "label": label,
             "width_mm": se.PRESETS[pid][0],
             "height_mm": se.PRESETS[pid][1],
             "quantities": allowed_quantities(pid)}
            for pid, label in PRESET_LABELS.items()
        ],
        "backgrounds": [
            {"id": bid, "label": label,
             # Swatch colour for the customer page (None = original).
             "color": ("#%02x%02x%02x" % se.BACKGROUNDS[bid]
                       if se.BACKGROUNDS.get(bid) else None)}
            for bid, label in BACKGROUND_LABELS.items()
        ],
        # Optional AI edit: shown when owner set the key in server
        # env, but LOCKED until the shop approves the request on
        # the queue screen (owner 2026-12-29: no code each time).
        # Key/PIN never leave the server.
        "ai_edit_available": ore.configured(),
        "ai_unlock_ready": bool(ore.configured()
                                and aisec.shop_pin()
                                and not aisec.cap_reached(
                                    shop_config.load())),
        # Customer pays this extra per AI edit (owner: +2 taka).
        "ai_edit_price_taka": shop_config.ai_price(),
        # Step 5 shop config: price shown ONLY if configured.
        "shop_name": shop_config.load()["shop_name"],
        "prices_taka": {str(k): v for k, v in
                        shop_config.load()["prices_taka"].items()},
        "default_preset": "passport_shop",
        "default_background": "white",
        "doc_bw_price_taka": shop_config.load().get(
            "doc_bw_price_taka", 5),
        "doc_colour_price_taka": shop_config.load().get(
            "doc_colour_price_taka", 20),
        "max_doc_pages": MAX_DOC_PAGES,
        "shop_online": True,
        # No-PIN warning: queue/customer photos are then
        # loopback-only; LAN devices are denied (see
        # shop_authorized). Set a shop PIN to open the queue
        # screen on other LAN devices safely.
        "shop_pin_set": bool(aisec.shop_pin()),
        "queue_lan_warning": (None if aisec.shop_pin() else
                              "দোকানের PIN বসানো নেই: queue ও "
                              "customer ছবি শুধু এই computer-এই "
                              "খুলবে, LAN-এর অন্য device-এ নয়। "
                              "Settings থেকে PIN বসান।"),
    }


_lock = threading.RLock()
_ai_lock = threading.Lock()  # serialize paid AI calls (no double-spend)
_preview_limiter = aisec.RateLimiter()   # per-IP preview requests
_ai_req_limiter = aisec.RateLimiter()    # per-IP AI requests
_pin_fail_limiter = aisec.RateLimiter()   # per-IP wrong shop PINs
_print_limiter = aisec.RateLimiter()     # per-IP print orders
_last_cleanup = [0.0]
# PIN lockout (real): 5 wrong PINs in 5 min locks that IP for
# 5 min — even the correct PIN is refused until it expires.
PIN_MAX_FAILS = int(os.environ.get("PHOTO_PRINT_PIN_MAX_FAILS", 5))
PIN_LOCKOUT_SECONDS = int(os.environ.get(
    "PHOTO_PRINT_PIN_LOCKOUT_SECONDS", 300))
# Print quota (spam guard only; print stays unlocked, no
# approval lock — AI approval lock is separate and intact).
PRINT_QUOTA_IP = int(os.environ.get("PRINT_QUOTA_PER_IP", 20))
PRINT_QUOTA_WINDOW = int(os.environ.get("PRINT_QUOTA_WINDOW", 600))
# S3 sheet quota (pages x copies) + max document pages.
PRINT_SHEET_QUOTA_IP = int(os.environ.get(
    "PRINT_SHEET_QUOTA_PER_IP", 1000))
MAX_SHEETS_PER_ORDER = int(os.environ.get(
    "MAX_SHEETS_PER_ORDER", 1000))
MAX_DOC_PAGES = int(os.environ.get("MAX_DOC_PAGES", 200))
# S10 per-customer AI pending cap.
AI_PENDING_PER_CUSTOMER = int(os.environ.get(
    "AI_PENDING_PER_CUSTOMER", 3))
AI_PENDING_PER_SHOP = int(os.environ.get("AI_PENDING_PER_SHOP", 20))
_PREVIEW_SECRET = os.environ.get(
    "PREVIEW_SIGNING_SECRET") or secrets.token_hex(32)
_sheet_hits: dict[str, list[tuple[float, int]]] = {}
# Preview concurrency (OOM guard on the shop PC).
_preview_sem = threading.BoundedSemaphore(
    max(1, int(os.environ.get("PREVIEW_CONCURRENCY", 2))))


def _is_loopback(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1", "localhost")


def pin_locked(ip: str) -> bool:
    """True while ip is locked out after repeated wrong PINs.
    Loopback (panel/print-agent on this PC) is exempt so the
    operator's own typo cannot stop the printer agent; LAN
    brute-force of the 4-digit PIN is what this blocks."""
    if _is_loopback(ip):
        return False
    return _pin_fail_limiter.count(
        ip, PIN_LOCKOUT_SECONDS) >= PIN_MAX_FAILS


def _limit(limiter, ip: str, limit: int, window: float) -> bool:
    """Per-IP limit; loopback gets a much higher ceiling because
    cloud-sync forwards ALL cloud customers from 127.0.0.1 —
    a shop-wide local limit would block real customers (cloud
    relay already quotas per customer IP+shop)."""
    if _is_loopback(ip):
        limit = limit * 20
    return limiter.allow(ip, limit, window)


def new_id(prefix: str) -> str:
    # S9: 80-bit random suffix (was 24-bit: LAN-guessable).
    return (f"{prefix}-{time.strftime('%Y%m%d%H%M%S')}-"
            f"{secrets.token_hex(10)}")


def signed_preview_url(preview_id: str,
                       single: bool = False) -> str:
    exp = int(time.time()) + PREVIEW_TTL
    name = preview_id + ("-single" if single else "")
    sig = __import__("hmac").new(
        _PREVIEW_SECRET.encode(), f"{name}/{exp}".encode(),
        hashlib.sha256).hexdigest()[:32]
    return f"/preview/{name}.jpg?exp={exp}&sig={sig}"


def preview_sig_ok(name: str, query: str) -> bool:
    import hmac as _hmac
    q = parse_qs(query)
    try:
        exp = int((q.get("exp") or ["0"])[0])
    except ValueError:
        return False
    if exp < time.time():
        return False
    expect = _hmac.new(_PREVIEW_SECRET.encode(),
                       f"{name}/{exp}".encode(),
                       hashlib.sha256).hexdigest()[:32]
    return _hmac.compare_digest(expect, (q.get("sig") or [""])[0])


def sheet_quota_ok(key: str, sheets: int) -> bool:
    """S3: charge printed sheets, prune old buckets (S9)."""
    now = time.time()
    limit = PRINT_SHEET_QUOTA_IP * (20 if _is_loopback(key) else 1)
    with _lock:
        if len(_sheet_hits) > 1000:
            for k in [k for k, v in _sheet_hits.items()
                      if not v or now - v[-1][0] > 3600]:
                _sheet_hits.pop(k, None)
        hits = [(t, c) for t, c in _sheet_hits.get(key, [])
                if now - t < PRINT_QUOTA_WINDOW]
        if sum(c for _t, c in hits) + sheets > limit:
            _sheet_hits[key] = hits
            return False
        hits.append((now, sheets))
        _sheet_hits[key] = hits
        return True


def ai_binding(image_sha256: str, preset, background, zoom,
               offset_y) -> str:
    """C8 approval binding: image+preset+background+framing."""
    raw = json.dumps({
        "image": image_sha256, "preset": str(preset or ""),
        "background": str(background or ""),
        "zoom": round(float(zoom or 1.0), 4),
        "offset_y": round(float(offset_y or 0.0), 4)},
        sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def save_upload(image_b64: str, dest: Path) -> None:
    if "," in image_b64 and image_b64[:30].lower().startswith("data:"):
        image_b64 = image_b64.split(",", 1)[1]
    raw = base64.b64decode(image_b64, validate=True)
    if len(raw) > MAX_UPLOAD:
        raise ValueError("ছবিটা অনেক বড়। ছোট ছবি দিন।")
    if len(raw) < 100:
        raise ValueError("ছবি পাওয়া যায়নি। আবার চেষ্টা করুন।")
    # Must really be a JPEG/PNG/WebP photo of sane dimensions —
    # renamed files and decompression bombs are rejected.
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            fmt, (w, h) = im.format, im.size
            im.verify()
    except Exception:
        raise ValueError("এটা ঠিক ছবি নয়। JPG/PNG ছবি দিন।") from None
    if fmt not in ("JPEG", "PNG", "WEBP") or w * h > MAX_PIXELS \
            or min(w, h) < 50:
        raise ValueError("এটা ঠিক ছবি নয়। JPG/PNG ছবি দিন।")
    dest.write_bytes(raw)


def resolve_upload(data: dict) -> tuple[Path, str]:
    """Upload-once (speed fix 2026-12-29): photo stored once,
    later previews/background taps send only image_id."""
    image_id = str(data.get("image_id") or "")
    if image_id and not data.get("image"):
        if re.fullmatch(r"im-[0-9a-f]{20}", image_id):
            path = UPLOADS / image_id / "source.jpg"
            if path.is_file():
                return path, image_id
        raise ValueError("ছবি পাওয়া যায়নি। আবার ছবি দিন।")
    image_id = "im-" + secrets.token_hex(10)
    folder = UPLOADS / image_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "source.jpg"
    save_upload(data.get("image") or "", path)
    return path, image_id


def validate_choice(preset, background, count):
    if preset not in PRESET_LABELS:
        raise ValueError("মাপ ঠিকমতো বাছুন।")
    if background not in BACKGROUND_LABELS:
        raise ValueError("পেছনের রঙ ঠিকমতো বাছুন।")
    if count not in allowed_quantities(preset):
        raise ValueError(
            "সংখ্যা শুধু ৪, ৮, ১২, ১৬, ২০ বা ২৪ হতে পারবে "
            "(এক পেজে যতটা আঁটে)।")



# ------------------------------------------------- AI approval store
# Owner 2026-12-29: NO code generation each time. Customer selects
# AI edit (+2 taka) -> request appears on the shop queue screen
# (sound/badge) -> operator takes money, taps Approve/Reject.
# One approval = exactly one AI request for that photo/background.
# Statuses: pending -> running -> done | failed; pending ->
# rejected | expired. Preview NEVER calls AI itself; it only uses
# a done request whose photo/background/framing match exactly.

def _ai_req_folder(request_id: str) -> Path:
    return AI_REQUESTS / request_id


def _ai_req_load(request_id: str) -> dict | None:
    if not re.fullmatch(r"ai-[0-9a-f]{16,32}", request_id or ""):
        return None
    path = _ai_req_folder(request_id) / "meta.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _ai_req_save(meta: dict) -> None:
    folder = _ai_req_folder(meta["request_id"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8")


def _ai_req_refresh(meta: dict) -> dict:
    """Apply expiry lazily; persist if status changed."""
    now = time.time()
    status = meta.get("status")
    if status == "pending" and now > meta.get("expires_epoch", 0):
        meta["status"] = "expired"
        _ai_req_save(meta)
        aisec.audit("ai_request_expired",
                    request_id=meta["request_id"])
    elif status == "running" and \
            now - float(meta.get("approved_epoch") or now) > 300:
        # Server died mid-call: never retry automatically (the
        # paid request may already have been sent).
        meta["status"] = "failed"
        meta["error"] = "AI এডিট মাঝপথে আটকে গেছে। দোকানে বলুন।"
        _ai_req_save(meta)
        aisec.audit("ai_failed_stuck", request_id=meta["request_id"])
    return meta


def _ai_req_public(meta: dict, shop: bool = False) -> dict:
    out = {"request_id": meta["request_id"],
            "status": meta["status"],
            "preset": meta["preset"],
            "preset_label": PRESET_LABELS.get(meta["preset"], ""),
            "background": meta["background"],
            "background_label": BACKGROUND_LABELS.get(
                meta["background"], ""),
            "count": meta["count"],
            "photo_price_taka": meta.get("photo_price_taka"),
            "ai_price_taka": meta.get("ai_price_taka"),
            "created_at": meta.get("created_at"),
            "expires_at": time.strftime(
                "%H:%M:%S",
                time.localtime(meta.get("expires_epoch", 0))),
            "cached": bool(meta.get("cached")),
            "ai_binding": meta.get("ai_binding"),
            "error": meta.get("error")}
    if shop:
        # Operator must see WHICH model will edit before tapping
        # Approve (owner 2026-12-31).  Current effective model:
        # exactly what Approve would call right now.  Customer
        # payloads never carry it.
        out["ai_provider"] = ore.provider()
        out["ai_model"] = ore.model_name()
        out["ai_model_label"] = (
            ore.image_model_label(ore.model_name())
            if ore.provider() == "openrouter"
            else ore.model_name())
    return out


def list_ai_requests() -> list[dict]:
    """Pending/running requests for the shop queue screen."""
    out = []
    if AI_REQUESTS.is_dir():
        for folder in AI_REQUESTS.iterdir():
            meta = _ai_req_load(folder.name)
            if not meta:
                continue
            meta = _ai_req_refresh(meta)
            if meta["status"] in ("pending", "running"):
                out.append(_ai_req_public(meta, shop=True))
    out.sort(key=lambda r: r["created_at"] or "")
    return out


def price_breakdown(count: int, ai_used: bool) -> dict:
    photo = shop_config.price_for(count)
    ai = shop_config.ai_price() if ai_used else 0
    total = (photo + ai) if photo is not None else None
    return {"photo_price_taka": photo, "ai_price_taka": ai,
            "price_taka": total}


CSP = ("default-src 'self'; img-src 'self' data: blob:; "
       "style-src 'self' 'unsafe-inline' "
       "https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; "
       "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
       "frame-ancestors 'self'; base-uri 'none'; "
       "form-action 'self'")


class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoPrintQR/0.2"
    timeout = 30

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(30)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        # Structured log, no query/IP/customer data (P2).
        try:
            print(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "event": "http",
                "method": getattr(self, "command", ""),
                "path": urlparse(self.path).path},
                ensure_ascii=False), flush=True)
        except Exception:
            pass

    # ---------------------------------------------------------- helpers
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, content_type: str):
        if not path.is_file():
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("অনুরোধ ঠিক নয়।") from None
        if length < 0:  # S9 read-until-EOF DoS
            raise ValueError("অনুরোধ ঠিক নয়।")
        if length > MAX_UPLOAD * 2:
            raise ValueError("ফাইল অনেক বড়।")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("অনুরোধ ঠিক নয়।")
        return data

    # ---------------------------------------------------------- helpers
    def client_ip(self) -> str:
        """Direct LAN server: X-Forwarded-For is NOT trusted
        (any LAN device could spoof it to dodge limits/lockout)
        unless TRUSTED_PROXY_COUNT is explicitly configured."""
        try:
            direct = self.client_address[0]
        except Exception:
            return "?"
        try:
            trusted = max(0, int(os.environ.get(
                "TRUSTED_PROXY_COUNT", "0")))
        except ValueError:
            trusted = 0
        if trusted <= 0:
            return direct
        parts = [p.strip() for p in
                 self.headers.get("X-Forwarded-For", "").split(",")
                 if p.strip()]
        if len(parts) < trusted:
            return direct
        return parts[len(parts) - trusted]

    def shop_authorized(self) -> bool:
        """Queue screen / print agent / AI approval need the shop
        PIN. No PIN set: loopback only (panel/agent on this PC
        keep working) — queue + customer photos are DENIED to
        LAN devices instead of being open to the whole WiFi,
        and AI approval still fails closed. Wrong PINs lock
        the IP out (pin_locked), correct PIN included."""
        ip = self.client_ip()
        if not aisec.shop_pin():
            if _is_loopback(ip):
                return True
            aisec.audit("queue_denied_no_pin_lan", ip=ip)
            return False
        if pin_locked(ip):
            aisec.audit("pin_locked_out", ip=ip)
            return False
        given = self.headers.get("X-Shop-Pin", "")
        if aisec.pin_ok(given):
            return True
        _pin_fail_limiter.record(ip)
        aisec.audit("pin_rejected", ip=ip,
                    locked=pin_locked(ip))
        return False

    def require_shop(self) -> bool:
        if self.shop_authorized():
            return True
        ip = self.client_ip()
        if pin_locked(ip):
            self.send_json(
                {"error": "অনেকবার ভুল PIN দেওয়া হয়েছে। "
                          "৫ মিনিট পরে আবার চেষ্টা করুন।",
                 "pin_locked": True}, 429)
        elif not aisec.shop_pin():
            self.send_json(
                {"error": "দোকানের PIN বসানো নেই, তাই queue "
                          "শুধু দোকানের computer-এই খুলবে। "
                          "Settings থেকে PIN বসান।",
                 "pin_required": True}, 401)
        else:
            self.send_json({"error": "দোকানের PIN লাগবে।",
                            "pin_required": True}, 401)
        return False

    # -------------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send_file(STATIC / "index.html",
                                      "text/html; charset=utf-8")
            if path == "/queue":
                return self.send_file(STATIC / "queue.html",
                                      "text/html; charset=utf-8")
            if path == "/static/logo.png":
                return self.send_file(STATIC / "logo.png", "image/png")
            if path == "/static/logo.svg":
                return self.send_file(STATIC / "logo.svg",
                                      "image/svg+xml")
            m = re.fullmatch(r"/api/order/([\w-]+)", path)
            if m:  # customer order-status poll: status only, no data
                try:
                    order = json.loads((QUEUE / m.group(1) /
                                        "order.json").read_text(
                                            encoding="utf-8"))
                    return self.send_json(
                        {"order_id": m.group(1),
                         "status": order.get("status") or "queued",
                         "price_taka": order.get("price_taka")})
                except Exception:
                    return self.send_json(
                        {"error": "অর্ডার পাওয়া যায়নি"}, 404)
            if path == "/api/options":
                return self.send_json(options_payload())
            if path == "/api/queue":
                if not self.require_shop():
                    return
                orders = list_orders()
                cfg = shop_config.load()
                return self.send_json({
                    "orders": orders,
                    "summary": daily_summary(orders),
                    "ai_requests": list_ai_requests(),
                    "ai_today": {**aisec.daily_ai_stats(),
                                 "cap": cfg.get("ai_daily_cap", 20),
                                 "budget_usd": cfg.get(
                                     "ai_daily_budget_usd", 0.5),
                                 "locked": bool(
                                     aisec.cap_reached(cfg)
                                     or not aisec.shop_pin()
                                     or not ore.configured())}})
            m = re.fullmatch(r"/api/queue/([\w-]+)/pdf", path)
            if m:
                if not self.require_shop():
                    return
                return self.send_file(QUEUE / m.group(1) / "sheet.pdf",
                                      "application/pdf")
            m = re.fullmatch(r"/api/queue/([\w-]+)/source", path)
            if m:
                if not self.require_shop():
                    return
                folder = QUEUE / m.group(1)
                try:
                    order = json.loads(
                        (folder / "order.json").read_text(
                            encoding="utf-8"))
                    src_name = Path(str(order.get("source_file")
                                        or "")).name
                except Exception:
                    src_name = ""
                if not src_name:
                    return self.send_json(
                        {"error": "source ফাইল নেই"}, 404)
                ctype = ("application/vnd.openxmlformats-"
                         "officedocument.wordprocessingml.document"
                         if src_name.endswith(".docx")
                         else "application/msword")
                return self.send_file(folder / src_name, ctype)
            m = re.fullmatch(r"/api/queue/([\w-]+)/jpg", path)
            if m:
                if not self.require_shop():
                    return
                return self.send_file(QUEUE / m.group(1) / "sheet.jpg",
                                      "image/jpeg")
            m = re.fullmatch(r"/api/ai-request/(ai-[0-9a-f]+)", path)
            if m:
                meta = _ai_req_load(m.group(1))
                if not meta:
                    return self.send_json(
                        {"error": "অনুরোধ পাওয়া যায়নি।"}, 404)
                return self.send_json(
                    _ai_req_public(_ai_req_refresh(meta)))
            m = re.fullmatch(
                r"/api/shop/ai-request/(ai-[0-9a-f]+)/jpg", path)
            if m:
                if not self.require_shop():
                    return
                return self.send_file(
                    _ai_req_folder(m.group(1)) / "single_bg.jpg",
                    "image/jpeg")
            m = re.fullmatch(r"/preview/([\w-]+)\.jpg", path)
            if m:
                pid = m.group(1)
                if not preview_sig_ok(
                        pid, urlparse(self.path).query):
                    return self.send_json(
                        {"error": "ছবির link-এর মেয়াদ শেষ। "
                                  "আবার প্রিভিউ দেখুন।"}, 403)
                if pid.endswith("-single"):
                    return self.send_file(
                        PREVIEWS / pid[:-7] / "sheet_single.jpg",
                        "image/jpeg")
                return self.send_file(PREVIEWS / pid / "sheet.jpg",
                                      "image/jpeg")
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        except Exception as exc:  # noqa: BLE001
            return self.send_json({"error": str(exc)}, 500)

    # ------------------------------------------------------------- POST
    def _with_preview_slot(self, fn):
        """Concurrency limit for heavy image work (OOM guard):
        at most PREVIEW_CONCURRENCY previews render at once."""
        if not _preview_sem.acquire(timeout=20):
            return self.send_json(
                {"error": "অনেকজন একসঙ্গে ছবি তৈরি করছেন। "
                          "একটু পরে আবার করুন।"}, 429)
        try:
            return fn()
        finally:
            _preview_sem.release()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/preview":
                return self._with_preview_slot(self.handle_preview)
            if path == "/api/print":
                return self.handle_print()
            if path == "/api/doc/preview":
                return self._with_preview_slot(
                    self.handle_doc_preview)
            if path == "/api/doc/print":
                return self.handle_doc_print()
            if path == "/api/idcard/preview":
                return self._with_preview_slot(
                    self.handle_idcard_preview)
            if path == "/api/ai-request":
                return self._with_preview_slot(
                    self.handle_ai_request_create)
            m = re.fullmatch(
                r"/api/shop/ai-request/(ai-[0-9a-f]+)/(approve|reject)",
                path)
            if m:
                return self.handle_ai_decide(m.group(1), m.group(2))
            m = re.fullmatch(r"/api/queue/([\w-]+)/status", path)
            if m:
                if not self.require_shop():
                    return
                return self.handle_status(m.group(1))
            return self.send_json({"error": "পাওয়া যায়নি"}, 404)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            return self.send_json(
                {"error": f"সমস্যা হয়েছে: {exc}"}, 500)

    def handle_ai_request_create(self):
        """Customer selected AI edit: create a PENDING request for
        the shop queue screen. No AI call here — only shop Approve
        (after taking the +2 taka) runs exactly one AI request.
        S5: even a cached result needs Approve before release;
        the cache only saves the paid call, never the lock."""
        cleanup_expired()
        ip = self.client_ip()
        # Per-customer AI limit is checked below once the
        # customer_key is known (S10: cloud customers all arrive
        # via loopback and must not share one bucket).
        if not _limit(_preview_limiter, ip, 60, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে আবার করুন।"},
                429)
        data = self.read_json()
        # S10: cloud customers arrive via loopback with a hashed
        # customer_key; cap per customer, not one shared bucket.
        customer_key = str(data.get("customer_key") or "")[:64] \
            or hashlib.sha256(ip.encode()).hexdigest()[:24]
        if not _ai_req_limiter.allow(
                f"ai:{customer_key}", 10, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে আবার করুন।"},
                429)
        pending = []
        if AI_REQUESTS.is_dir():
            for folder in AI_REQUESTS.iterdir():
                m = _ai_req_load(folder.name)
                if m and _ai_req_refresh(m)["status"] in (
                        "pending", "running"):
                    pending.append(m)
        mine = [m for m in pending
                if m.get("customer_key") == customer_key]
        if len(mine) >= AI_PENDING_PER_CUSTOMER or \
                len(pending) >= AI_PENDING_PER_SHOP:
            return self.send_json(
                {"error": "আগের AI এডিটের অনুরোধ এখনো বাকি "
                          "আছে। দোকানের অনুমোদনের অপেক্ষা করুন।"},
                429)
        preset = data.get("preset", "passport_shop")
        background = data.get("background", "white")
        count = int(data.get("count") or 0)
        validate_choice(preset, background, count)
        try:
            zoom = float(data.get("zoom", 1.0))
            offset_y = float(data.get("offset_y", 0.0))
        except (TypeError, ValueError):
            raise ValueError("ছবি ছোট-বড়/ওপর-নিচে ঠিকমতো বাছুন।")
        if not (0.7 <= zoom <= 1.8) or not (-50 <= offset_y <= 50):
            raise ValueError("ছবি ছোট-বড়/ওপর-নিচে ঠিকমতো বাছুন।")
        if not ore.configured():
            raise ValueError("AI এডিট এখন চালু নেই।")
        if not aisec.shop_pin():
            # Fail closed: without a shop PIN nobody may approve.
            aisec.audit("ai_blocked_no_pin", ip=ip)
            raise ValueError(
                "AI এডিট দোকান থেকে খুলতে হয়। দোকানে বলুন।")
        blocked = aisec.cap_reached(shop_config.load())
        if blocked:
            aisec.audit("ai_blocked_cap", ip=ip)
            raise ValueError(blocked)
        request_id = "ai-" + secrets.token_hex(10)
        folder = _ai_req_folder(request_id)
        folder.mkdir(parents=True, exist_ok=True)
        src, image_id = resolve_upload(data)
        # System FIRST applies background + framing; that finished
        # single photo is what AI will clean (owner order).
        cell, prep = se.prepare_single_photo(
            str(src), preset, background, zoom=zoom, offset_y=offset_y)
        single = folder / "single_bg.jpg"
        cell.save(single, "JPEG", quality=95)
        single_bytes = single.read_bytes()
        cache_key = aisec.cache_key(single_bytes)
        colour = se.BACKGROUNDS.get(background)
        prices = price_breakdown(count, ai_used=True)
        now = time.time()
        meta = {"request_id": request_id, "status": "pending",
                "preset": preset, "background": background,
                "count": count, "zoom": zoom, "offset_y": offset_y,
                "source_sha256": hashlib.sha256(
                    src.read_bytes()).hexdigest(),
                "cache_key": cache_key,
                "background_hex": ("#%02x%02x%02x" % colour)
                if colour else None,
                "photo_mm": prep["photo_mm"], "prep": prep,
                "photo_price_taka": prices["photo_price_taka"],
                "ai_price_taka": prices["ai_price_taka"],
                "ip": ip, "customer_key": customer_key,
                "ai_binding": ai_binding(
                    hashlib.sha256(src.read_bytes()).hexdigest(),
                    preset, background, zoom, offset_y),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "created_epoch": now,
                "expires_epoch": now + AI_REQUEST_TTL,
                "cached": False, "ai_info": None, "error": None}
        with _ai_lock:
            # S5: cache hit is noted, result NOT released and
            # status stays pending until shop Approve.
            meta["cache_available"] = \
                aisec.cache_get(cache_key) is not None
            if meta["cache_available"]:
                aisec.audit("ai_cache_pending_approval", ip=ip,
                            request_id=request_id,
                            background=background)
        _ai_req_save(meta)
        aisec.audit("ai_request_created", ip=ip,
                    request_id=request_id, background=background,
                    ai_price_taka=meta["ai_price_taka"])
        self.send_json(_ai_req_public(meta), 201)

    def handle_ai_decide(self, request_id: str, action: str):
        """Shop only (PIN): Approve runs exactly ONE AI request
        for this photo/background; Reject runs none. Approving
        again (double-tap/retry) never sends a second call."""
        self.read_json()
        if not aisec.shop_pin():
            return self.send_json(
                {"error": "আগে দোকানের PIN বসান (server env "
                          "PHOTO_PRINT_SHOP_PIN)। PIN ছাড়া AI "
                          "অনুমোদন হবে না।"}, 400)
        if not self.require_shop():
            return
        meta = _ai_req_load(request_id)
        if not meta:
            return self.send_json(
                {"error": "অনুরোধ পাওয়া যায়নি।"}, 404)
        meta = _ai_req_refresh(meta)
        if action == "reject":
            with _ai_lock:
                meta = _ai_req_refresh(_ai_req_load(request_id))
                if meta["status"] == "pending":
                    meta["status"] = "rejected"
                    _ai_req_save(meta)
                    aisec.audit("ai_rejected", ip=self.client_ip(),
                                request_id=request_id)
            return self.send_json(_ai_req_public(meta, shop=True))
        # approve: serialized so parallel taps cannot double-spend
        with _ai_lock:
            meta = _ai_req_refresh(_ai_req_load(request_id))
            if meta["status"] in ("done", "running"):
                return self.send_json(_ai_req_public(meta, shop=True))
            if meta["status"] != "pending":
                return self.send_json(
                    {"error": "এই অনুরোধ আর অনুমোদন করা যাবে না।",
                     **_ai_req_public(meta, shop=True)}, 400)
            blocked = aisec.cap_reached(shop_config.load())
            if blocked:
                aisec.audit("ai_blocked_cap", ip=self.client_ip(),
                            request_id=request_id)
                return self.send_json({"error": blocked}, 400)
            if not ore.configured():
                return self.send_json(
                    {"error": "AI এডিট চালু নেই (key বসানো হয়নি)।"},
                    400)
            folder = _ai_req_folder(request_id)
            single_bytes = (folder / "single_bg.jpg").read_bytes()
            # Cache may have filled since the request was made.
            cached = aisec.cache_get(meta["cache_key"])
            meta["status"] = "running"
            meta["approved_epoch"] = time.time()
            _ai_req_save(meta)
            aisec.audit("ai_approved", ip=self.client_ip(),
                        request_id=request_id,
                        background=meta["background"])
            try:
                if cached is not None:
                    edited, cached_info = cached
                    ai_info = {**cached_info, "cached": True}
                    meta["cached"] = True
                    aisec.audit("ai_cache_hit", ip=self.client_ip(),
                                request_id=request_id)
                else:
                    edited, ai_info = ore.edit_image(
                        single_bytes,
                        background_name=BACKGROUND_LABELS[
                            meta["background"]],
                        background_hex=meta.get("background_hex")
                        or "")
                    aisec.cache_put(meta["cache_key"], edited,
                                    ai_info)
                    aisec.audit("ai_call", ip=self.client_ip(),
                                request_id=request_id,
                                background=meta["background"],
                                model=ai_info.get("model"),
                                cost_usd=ai_info.get("cost_usd"))
            except Exception as exc:
                meta["status"] = "failed"
                meta["error"] = str(exc)
                _ai_req_save(meta)
                aisec.audit("ai_failed", ip=self.client_ip(),
                            request_id=request_id,
                            background=meta["background"])
                return self.send_json(
                    {"error": str(exc), **_ai_req_public(meta, shop=True)}, 502)
            (folder / "single_ai.jpg").write_bytes(edited)
            meta["status"] = "done"
            meta["ai_info"] = ai_info
            meta["done_epoch"] = time.time()
            _ai_req_save(meta)
            return self.send_json(_ai_req_public(meta, shop=True))

    def handle_preview(self):
        cleanup_expired()
        if not _limit(_preview_limiter, self.client_ip(), 60, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে আবার করুন।"},
                429)
        data = self.read_json()
        preset = data.get("preset", "passport_shop")
        background = data.get("background", "white")
        count = int(data.get("count") or 0)
        validate_choice(preset, background, count)
        try:
            zoom = float(data.get("zoom", 1.0))
            offset_y = float(data.get("offset_y", 0.0))
        except (TypeError, ValueError):
            raise ValueError("ছবি ছোট-বড়/ওপর-নিচে ঠিকমতো বাছুন।")
        if not (0.7 <= zoom <= 1.8) or not (-50 <= offset_y <= 50):
            raise ValueError("ছবি ছোট-বড়/ওপর-নিচে ঠিকমতো বাছুন।")
        preview_id = new_id("pv")
        folder = PREVIEWS / preview_id
        folder.mkdir(parents=True, exist_ok=True)
        src, image_id = resolve_upload(data)
        # Print queue copies folder/source.jpg; keep it there.
        shutil.copyfile(src, folder / "source.jpg")
        ai_info = None
        if data.get("ai_edit"):
            # Preview never calls AI. It only uses an APPROVED,
            # done AI request for this exact photo/background/
            # framing (shop approval = exactly one AI request).
            # No approval / mismatch / expired -> blocked, and
            # zero AI calls happen here.
            req_id = str(data.get("ai_request_id") or "")
            meta_req = _ai_req_load(req_id)
            if not meta_req:
                aisec.audit("ai_blocked_no_approval",
                            ip=self.client_ip(), preview_id=preview_id)
                raise ValueError(
                    "AI এডিটের জন্য দোকানের অনুমোদন লাগবে। "
                    "দোকানে টাকা দিয়ে অনুমোদন নিন।")
            meta_req = _ai_req_refresh(meta_req)
            if meta_req["status"] == "pending":
                raise ValueError(
                    "দোকানের অনুমোদনের অপেক্ষায় আছে। "
                    "দোকানে টাকা দিয়ে অনুমোদন নিন।")
            if meta_req["status"] == "rejected":
                raise ValueError(
                    "দোকান AI এডিট অনুমোদন করেনি। "
                    "সাধারণ এডিটে প্রিন্ট করুন।")
            if meta_req["status"] != "done":
                raise ValueError(
                    "AI এডিট হয়নি। আবার চেষ্টা করুন বা "
                    "সাধারণ এডিটে প্রিন্ট করুন।")
            if time.time() - float(meta_req.get("done_epoch") or 0) \
                    > AI_RESULT_TTL:
                raise ValueError(
                    "AI এডিটের সময় শেষ। আবার অনুরোধ করুন।")
            src_hash = hashlib.sha256(src.read_bytes()).hexdigest()
            if meta_req.get("ai_binding") and \
                    meta_req["ai_binding"] != ai_binding(
                        src_hash, preset, background, zoom,
                        offset_y):
                aisec.audit("ai_blocked_binding",
                            ip=self.client_ip(),
                            preview_id=preview_id,
                            request_id=req_id)
                raise ValueError(
                    "AI এডিট এই ছবির জন্য নয়। নতুন করে "
                    "দোকানের অনুমোদন নিন।")
            if (meta_req["preset"] != preset
                    or meta_req["background"] != background
                    or abs(float(meta_req["zoom"]) - zoom) > 1e-9
                    or abs(float(meta_req["offset_y"]) - offset_y) > 1e-9
                    or meta_req["source_sha256"] != src_hash):
                aisec.audit("ai_blocked_mismatch",
                            ip=self.client_ip(), preview_id=preview_id,
                            request_id=req_id)
                raise ValueError(
                    "ছবি/পেছনের রঙ বদলেছেন। নতুন রঙে "
                    "AI এডিটের জন্য দোকানের নতুন অনুমোদন লাগবে।")
            req_folder = _ai_req_folder(req_id)
            edited = (req_folder / "single_ai.jpg").read_bytes()
            shutil.copyfile(req_folder / "single_bg.jpg",
                            folder / "single_bg.jpg")
            (folder / "single_ai.jpg").write_bytes(edited)
            ai_info = {**(meta_req.get("ai_info") or {}),
                       "order": "background_first_then_ai",
                       "background": background,
                       "background_hex": meta_req.get("background_hex"),
                       "request_id": req_id,
                       "cached": bool(meta_req.get("cached"))}
            photo_w, photo_h = meta_req["photo_mm"]
            ai_cell = se.cell_from_finished_image(
                edited, photo_w, photo_h)
            result = {**(meta_req.get("prep") or {}),
                      **se.layout_sheet_from_cell(
                          ai_cell, photo_w, photo_h, count,
                          str(folder / "sheet"))}
        else:
            result = se.make_sheet(str(src), preset, count, background,
                                   str(folder / "sheet"), zoom=zoom,
                                   offset_y=offset_y)
        meta = {"preview_id": preview_id, "preset": preset,
                "background": background, "count": count,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "created_epoch": time.time(),
                "ai_edit": ai_info, **price_breakdown(
                    count, ai_used=bool(ai_info)), "zoom": zoom,
                "offset_y": offset_y, "sheet": result}
        (folder / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8")
        self.send_json({
            "preview_id": preview_id,
            "image_id": image_id,
            "cutout_cached": result.get("cutout_cached"),
            "preview_url": signed_preview_url(preview_id),
            "single_url": signed_preview_url(preview_id, single=True),
            "preset_label": PRESET_LABELS[preset],
            "background_label": BACKGROUND_LABELS[background],
            "count": count,
            **price_breakdown(count, ai_used=bool(ai_info)),
            "ai_edit": bool(ai_info),
            "zoom": zoom, "offset_y": offset_y,
        })

    def handle_print(self):
        """Print button: enqueue order for shop-PC agent (step 4).
        This is the signal; actual printing happens on the shop PC."""
        data = self.read_json()
        preview_id = str(data.get("preview_id") or "")
        if not re.fullmatch(r"[\w-]+", preview_id):
            raise ValueError("আগে ছবি দিয়ে প্রিভিউ দেখুন।")
        folder = PREVIEWS / preview_id
        meta_path = folder / "meta.json"
        if not meta_path.is_file():
            raise ValueError("প্রিভিউ পাওয়া যায়নি। আবার ছবি দিন।")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if time.time() - float(meta.get("created_epoch") or 0) \
                > PREVIEW_TTL:
            raise ValueError("প্রিভিউর সময় শেষ। আবার ছবি তৈরি করুন।")
        # C7 validate BEFORE quota: files + choice must be real.
        validate_choice(meta["preset"], meta["background"],
                        int(meta["count"]))
        for fname in ("sheet.pdf", "sheet.jpg"):
            if not (folder / fname).is_file():
                raise ValueError(
                    "প্রিভিউ তৈরি হয়নি। আবার ছবি তৈরি করুন।")
        key = str(data.get("idempotency_key") or "")
        if key and not re.fullmatch(r"[\w-]{8,128}", key):
            raise ValueError("অনুরোধ ঠিক নয়। আবার চেষ্টা করুন।")
        prices = price_breakdown(int(meta["count"]),
                                 ai_used=bool(meta.get("ai_edit")))
        order_id = new_id("ord")
        with _lock:
            # C6 atomic check-and-create under one lock.
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            printed = meta.get("printed_keys") or {}
            dup_id = printed.get(key) if key else \
                meta.get("printed_order_id")
            if dup_id:
                return self.send_json({
                    "order_id": dup_id, "status": "queued",
                    "duplicate": True, **prices,
                    "message": "প্রিন্টের জন্য আগেই পাঠানো হয়েছে। "
                               "দোকানদার ছবি দেবেন।"})
            # Quota inside the lock, after duplicate check, so
            # a double-tap never burns quota twice. Spam ceiling
            # only — print stays unlocked.
            if not _limit(_print_limiter, self.client_ip(),
                          PRINT_QUOTA_IP, PRINT_QUOTA_WINDOW) \
                    or not sheet_quota_ok(self.client_ip(), 1):
                return self.send_json(
                    {"error": "অনেকগুলো প্রিন্ট পাঠানো হয়েছে। "
                              "একটু পরে আবার করুন, বা দোকানে বলুন।"},
                    429)
            dest = QUEUE / order_id
            dest.mkdir(parents=True, exist_ok=False)
            shutil.copyfile(folder / "sheet.pdf", dest / "sheet.pdf")
            shutil.copyfile(folder / "sheet.jpg", dest / "sheet.jpg")
            used = folder / ("single_ai.jpg" if meta.get("ai_edit")
                             else "source.jpg")
            shutil.copyfile(used, dest / "source.jpg")
            order = {
                "order_id": order_id,
                "status": "queued",  # queued -> printing -> done/failed
                "preset": meta["preset"],
                "preset_label": PRESET_LABELS[meta["preset"]],
                "background": meta["background"],
                "count": meta["count"],
                **price_breakdown(int(meta["count"]),
                                  ai_used=bool(meta.get("ai_edit"))),
                "ai_edit": meta.get("ai_edit"),
                "zoom": meta.get("zoom", 1.0),
                "offset_y": meta.get("offset_y", 0.0),
                "pdf": "sheet.pdf",
                "preview": "sheet.jpg",
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            (dest / "order.json").write_text(
                json.dumps(order, ensure_ascii=False, indent=2),
                encoding="utf-8")
            meta["printed_order_id"] = order_id
            if key:
                meta.setdefault("printed_keys", {})[key] = order_id
            meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8")
        self.send_json({"order_id": order_id, "status": "queued",
                        **prices,
                        "message": "প্রিন্টের জন্য পাঠানো হয়েছে। "
                                   "দোকানদার ছবি দেবেন।"})

    # ---------------------------------------------------- documents
    def handle_doc_preview(self):
        """PDF/DOC/DOCX upload -> page count + price (no print yet)."""
        cleanup_expired()
        if not _limit(_preview_limiter, self.client_ip(), 60, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে করুন।"}, 429)
        data = self.read_json()
        name = str(data.get("filename") or "document.pdf")
        raw = data.get("file") or ""
        if "," in raw and raw.startswith("data:"):
            raw = raw.split(",", 1)[1]
        try:
            blob = base64.b64decode(raw)
        except Exception:
            raise ValueError("ফাইলটা পড়া যাচ্ছে না।") from None
        ext = doc_print.validate_document(name, blob)
        doc_id = new_id("doc")
        folder = PREVIEWS / doc_id
        folder.mkdir(parents=True, exist_ok=True)
        src = folder / f"source{ext}"
        src.write_bytes(blob)
        pdf, route, notice = doc_print.convert_to_pdf_with_route(
            src, folder)
        if pdf != folder / "document.pdf":
            shutil.copyfile(pdf, folder / "document.pdf")
        pages = doc_print.pdf_page_count(folder / "document.pdf")
        if pages > MAX_DOC_PAGES:
            raise ValueError(
                f"ফাইলে অনেক বেশি পৃষ্ঠা। সর্বোচ্চ "
                f"{MAX_DOC_PAGES} পৃষ্ঠা প্রিন্ট করা যাবে। "
                "পৃষ্ঠা ভাগ করে দিন, বা দোকানে বলুন।")
        cfg = shop_config.load()
        meta = {"doc_id": doc_id, "filename": Path(name).name,
                "pages": pages, "ext": ext, "route": route,
                "kind": "image" if ext in doc_print.IMAGE_EXTS
                        else "document",
                "notice": notice, "created_epoch": time.time()}
        (folder / "doc_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.send_json({
            "doc_id": doc_id, "filename": meta["filename"],
            "pages": pages,
            "preview_url": (signed_preview_url(doc_id)
                            if (folder / "sheet.jpg").is_file()
                            else ""),
            "notice": notice,
            "bw_rate_taka": cfg.get("doc_bw_price_taka", 5),
            "colour_rate_taka": cfg.get("doc_colour_price_taka", 20)})


    def handle_idcard_preview(self):
        """ID card front (+optional back) -> one A4 page preview."""
        cleanup_expired()
        if not _limit(_preview_limiter, self.client_ip(), 60, 600):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে করুন।"}, 429)
        data = self.read_json()

        def decode(part, label):
            name = str((part or {}).get("filename") or "")
            raw = (part or {}).get("file") or ""
            if "," in raw and raw.startswith("data:"):
                raw = raw.split(",", 1)[1]
            try:
                blob = base64.b64decode(raw)
            except Exception:
                raise ValueError(f"{label} ছবিটা পড়া যাচ্ছে না।") from None
            ext = doc_print.validate_document(name, blob)
            if ext not in doc_print.IMAGE_EXTS:
                raise ValueError(f"{label}: শুধু JPG/PNG ছবি দিন।")
            return name, ext, blob

        if not data.get("front"):
            raise ValueError("আইডি কার্ডের সামনের ছবি দিন।")
        fname, fext, fblob = decode(data["front"], "সামনের")
        back = None
        if data.get("back"):
            back = decode(data["back"], "পেছনের")
        doc_id = new_id("doc")
        folder = PREVIEWS / doc_id
        folder.mkdir(parents=True, exist_ok=True)
        front_path = folder / f"front{fext}"
        front_path.write_bytes(fblob)
        back_path = None
        if back:
            back_path = folder / f"back{back[1]}"
            back_path.write_bytes(back[2])
        doc_print.idcard_to_a4_pdf(front_path, back_path,
                                   folder / "document.pdf",
                                   folder / "sheet.jpg")
        cfg = shop_config.load()
        meta = {"doc_id": doc_id, "filename": "আইডি কার্ড",
                "pages": 1, "ext": fext, "kind": "idcard",
                "front_file": front_path.name,
                "back_file": back_path.name if back_path else "",
                "route": "idcard-a4", "notice": "",
                "created_epoch": time.time()}
        (folder / "doc_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.send_json({
            "doc_id": doc_id, "filename": meta["filename"],
            "pages": 1, "preview_url": signed_preview_url(doc_id),
            "notice": "",
            "bw_rate_taka": cfg.get("doc_bw_price_taka", 5),
            "colour_rate_taka": cfg.get("doc_colour_price_taka", 20)})

    def handle_doc_print(self):
        """Document print order -> same queue/printer as photos."""
        data = self.read_json()
        doc_id = str(data.get("doc_id") or "")
        if not re.fullmatch(r"[\w-]+", doc_id):
            raise ValueError("আগে ফাইল দিয়ে পৃষ্ঠা দেখুন।")
        folder = PREVIEWS / doc_id
        meta_path = folder / "doc_meta.json"
        if not meta_path.is_file():
            raise ValueError("ফাইল পাওয়া যায়নি। আবার দিন।")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if time.time() - float(meta.get("created_epoch") or 0) \
                > PREVIEW_TTL:
            raise ValueError("ফাইলের সময় শেষ। আবার দিন।")
        key = str(data.get("idempotency_key") or "")
        if key and not re.fullmatch(r"[\w-]{8,128}", key):
            raise ValueError("অনুরোধ ঠিক নয়। আবার চেষ্টা করুন।")
        copies = int(data.get("copies") or 1)
        if copies < 1 or copies > 50:
            raise ValueError("কপি ১ থেকে ৫০-এর মধ্যে দিন।")
        colour = bool(data.get("colour"))
        pages = doc_print.parse_page_range(
            str(data.get("page_range") or ""), int(meta["pages"]))
        if int(meta.get("pages") or 0) > MAX_DOC_PAGES:
            raise ValueError(
                f"ফাইলে অনেক বেশি পৃষ্ঠা। সর্বোচ্চ "
                f"{MAX_DOC_PAGES} পৃষ্ঠা প্রিন্ট করা যাবে।")
        if not (folder / "document.pdf").is_file():
            raise ValueError("ফাইল তৈরি হয়নি। আবার দিন।")
        sheets = len(pages) * copies
        if sheets > MAX_SHEETS_PER_ORDER:
            raise ValueError(
                "একবারে এত বেশি পৃষ্ঠা প্রিন্ট করা যাবে না। "
                "ভাগ করে প্রিন্ট করুন, বা দোকানে বলুন।")
        cfg = shop_config.load()
        price = doc_print.doc_price(len(pages), copies, colour, cfg)
        order_id = new_id("ord")
        with _lock:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            printed = meta.get("printed_keys") or {}
            dup_id = printed.get(key) if key else \
                meta.get("printed_order_id")
            if dup_id:
                return self.send_json({
                    "order_id": dup_id, "status": "queued",
                    "duplicate": True,
                    "price_taka": meta.get("printed_price_taka",
                                           price["price_taka"]),
                    "message": "প্রিন্টের জন্য আগেই পাঠানো হয়েছে। "
                               "দোকানদার দেবেন।"})
            if not _limit(_print_limiter, self.client_ip(),
                          PRINT_QUOTA_IP, PRINT_QUOTA_WINDOW) \
                    or not sheet_quota_ok(self.client_ip(), sheets):
                return self.send_json(
                    {"error": "অনেকগুলো প্রিন্ট পাঠানো হয়েছে। "
                              "একটু পরে আবার করুন, বা দোকানে বলুন।"},
                    429)
            dest = QUEUE / order_id
            dest.mkdir(parents=True, exist_ok=False)
            selected = doc_print.extract_pages(
                folder / "document.pdf", pages, dest / "sheet.pdf")
            grayscale_done = False
            if not colour and meta.get("kind") in ("image", "idcard"):
                # regenerate the A4 page in true grayscale
                if meta.get("kind") == "idcard":
                    bp = folder / meta["back_file"] \
                        if meta.get("back_file") else None
                    doc_print.idcard_to_a4_pdf(
                        folder / meta["front_file"], bp,
                        dest / "sheet.pdf", grayscale=True)
                else:
                    doc_print.image_to_a4_pdf(
                        folder / f"source{meta.get('ext')}",
                        dest / "sheet.pdf", grayscale=True)
                grayscale_done = True
            elif not colour:
                gray = dest / "gray.pdf"
                if doc_print.to_grayscale(selected, gray):
                    shutil.move(str(gray), str(dest / "sheet.pdf"))
                    grayscale_done = True
            # Queue thumbnail: simple labelled card (no rasteriser
            # dependency); operator sees filename/pages/colour.
            from PIL import Image, ImageDraw
            thumb = Image.new("RGB", (420, 560), "white")
            d = ImageDraw.Draw(thumb)
            d.rectangle([0, 0, 420, 90], fill=(22, 101, 52))
            d.text((18, 30), "DOCUMENT", fill="white")
            d.text((18, 130), meta["filename"][:38], fill=(28, 42, 30))
            d.text((18, 180), f"{len(pages)} pages x {copies} copies",
                   fill=(28, 42, 30))
            d.text((18, 230), "Colour" if colour else "Black & white",
                   fill=(28, 42, 30))
            thumb.save(dest / "sheet.jpg", "JPEG", quality=88)
            if meta.get("kind") in ("image", "idcard") and \
                    (folder / "sheet.jpg").is_file():
                # operator sees the actual A4 page, not a card
                shutil.copyfile(folder / "sheet.jpg",
                                dest / "sheet.jpg")
            shutil.copyfile(folder / "document.pdf",
                            dest / "source.pdf")
            # Word orders print through Microsoft Word itself on
            # the shop PC (exact format + page range); keep the
            # original file in the queue for the print agent.
            # sheet.pdf stays as fallback/preview.
            doc_ext = str(meta.get("ext") or ".pdf")
            source_file = ""
            if doc_ext in (".doc", ".docx"):
                source_file = f"source{doc_ext}"
                shutil.copyfile(folder / source_file,
                                dest / source_file)
            order = {
                "order_id": order_id, "status": "queued",
                "kind": "document", "filename": meta["filename"],
                "preset": "document",
                "preset_label": ("আইডি কার্ড (এক পৃষ্ঠা)"
                                 if meta.get("kind") == "idcard"
                                 else f"ডকুমেন্ট: {meta['filename']}"),
                "background": "colour" if colour else "bw",
                "background_label": "রঙিন" if colour else "সাদা-কালো",
                "count": len(pages) * copies,
                "pages": len(pages), "copies": copies,
                "colour": colour, "grayscale_done": grayscale_done,
                "page_range": data.get("page_range") or "সব",
                "pages_text": doc_print.pages_text(pages),
                "doc_ext": doc_ext, "source_file": source_file,
                "notice": meta.get("notice") or "",
                "price_taka": price["price_taka"],
                "ai_price_taka": 0, "ai_edit": None,
                "pdf": "sheet.pdf", "preview": "sheet.jpg",
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            (dest / "order.json").write_text(
                json.dumps(order, ensure_ascii=False, indent=2),
                encoding="utf-8")
            meta["printed_order_id"] = order_id
            meta["printed_price_taka"] = price["price_taka"]
            if key:
                meta.setdefault("printed_keys", {})[key] = order_id
            meta_path.write_text(json.dumps(meta, ensure_ascii=False),
                                 encoding="utf-8")
        self.send_json({"order_id": order_id, "status": "queued",
                        **price,
                        "message": "ডকুমেন্ট প্রিন্টের জন্য পাঠানো হয়েছে। "
                                   "দোকানদার দেবেন।"})


    def handle_status(self, order_id: str):
        """Print agent (step 4) reports printing/done/failed here."""
        data = self.read_json()
        status = str(data.get("status") or "")
        if status not in ("printing", "done", "failed", "cancelled"):
            raise ValueError("status ঠিক নয়।")
        path = QUEUE / order_id / "order.json"
        if not path.is_file():
            return self.send_json({"error": "অর্ডার পাওয়া যায়নি"}, 404)
        with _lock:
            order = json.loads(path.read_text(encoding="utf-8"))
            order["status"] = status
            order["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            path.write_text(json.dumps(order, ensure_ascii=False,
                                       indent=2), encoding="utf-8")
        self.send_json(order)


def cleanup_expired(now: float | None = None) -> None:
    """Delete previews older than PREVIEW_TTL (customer photos
    must not pile up) and stale AI cache. Throttled to 5 min."""
    now = time.time() if now is None else now
    if now - _last_cleanup[0] < 300:
        return
    _last_cleanup[0] = now
    try:
        if PREVIEWS.is_dir():
            for folder in PREVIEWS.iterdir():
                try:
                    if folder.is_dir() and \
                            now - folder.stat().st_mtime > PREVIEW_TTL:
                        shutil.rmtree(folder, ignore_errors=True)
                except Exception:
                    pass
    except Exception:
        pass
    try:
        for root in (AI_REQUESTS, UPLOADS):
          if root.is_dir():
            for folder in root.iterdir():
                try:
                    if folder.is_dir() and \
                            now - folder.stat().st_mtime > PREVIEW_TTL:
                        shutil.rmtree(folder, ignore_errors=True)
                except Exception:
                    pass
    except Exception:
        pass
    aisec.purge_cache(now=now)
    # S9: rate-limit dicts must not grow forever.
    for limiter in (_preview_limiter, _ai_req_limiter,
                    _pin_fail_limiter, _print_limiter):
        hits = getattr(limiter, "_hits", None)
        if isinstance(hits, dict):
            for k in [k for k, v in hits.items()
                      if not v or now - v[-1] > 3600]:
                hits.pop(k, None)


def list_orders() -> list[dict]:
    orders = []
    if QUEUE.is_dir():
        for folder in sorted(QUEUE.iterdir(), reverse=True):
            meta = folder / "order.json"
            if meta.is_file():
                try:
                    order = json.loads(meta.read_text(encoding="utf-8"))
                    order["background_label"] = BACKGROUND_LABELS.get(
                        order.get("background"), order.get("background"))
                    orders.append(order)
                except Exception:
                    pass
    return orders


def daily_summary(orders: list[dict]) -> dict:
    """Today's totals for the shop screen (step 3). Money/prices are
    not decided yet, so only order/photo counts are totalled."""
    today = time.strftime("%Y-%m-%d")
    todays = [o for o in orders
              if str(o.get("created_at", "")).startswith(today)]
    by_status = {s: 0 for s in ("queued", "printing", "done", "failed")}
    for o in todays:
        if o.get("status") in by_status:
            by_status[o["status"]] += 1
    return {
        "date": today,
        "orders_today": len(todays),
        "photos_today": sum(int(o.get("count") or 0) for o in todays),
        "photos_done_today": sum(
            int(o.get("count") or 0) for o in todays
            if o.get("status") == "done"),
        "by_status": by_status,
        # Money total only from orders that had a configured price.
        "money_done_today_taka": sum(
            float(o["price_taka"]) for o in todays
            if o.get("status") == "done" and o.get("price_taka")),
        # Of that, how much came from the +2 taka AI edits.
        "ai_money_done_today_taka": sum(
            float(o.get("ai_price_taka") or 0) for o in todays
            if o.get("status") == "done"),
        "ai_orders_done_today": sum(
            1 for o in todays
            if o.get("status") == "done" and o.get("ai_edit")),
        "doc_orders_today": sum(
            1 for o in todays if o.get("kind") == "document"),
        "doc_pages_done_today": sum(
            int(o.get("count") or 0) for o in todays
            if o.get("kind") == "document"
            and o.get("status") == "done"),
        "doc_money_done_today_taka": sum(
            float(o.get("price_taka") or 0) for o in todays
            if o.get("kind") == "document"
            and o.get("status") == "done"),
        "photo_orders_today": sum(
            1 for o in todays if o.get("kind") != "document"),
    }


class LocalServer(ThreadingHTTPServer):
    """S9 thread cap (bounded workers)."""
    daemon_threads = True
    request_queue_size = 128
    _sem = threading.BoundedSemaphore(
        max(4, int(os.environ.get("LOCAL_MAX_THREADS", 64))))

    def process_request(self, request, client_address):
        self._sem.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    PREVIEWS.mkdir(parents=True, exist_ok=True)
    AI_REQUESTS.mkdir(parents=True, exist_ok=True)
    QUEUE.mkdir(parents=True, exist_ok=True)
    server = LocalServer((args.host, args.port), Handler)
    if not aisec.shop_pin():
        print("WARNING: দোকানের PIN বসানো নেই — queue ও customer "
              "ছবি শুধু এই computer (loopback) থেকেই খুলবে, "
              "LAN device থেকে নয়। Settings থেকে PIN বসান।")
    print(f"Customer page: http://{args.host}:{args.port}/")
    print(f"Shop queue:    http://{args.host}:{args.port}/queue")
    print("Print signal queue folder:", QUEUE)
    server.serve_forever()


if __name__ == "__main__":
    main()

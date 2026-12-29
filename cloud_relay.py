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
DATA = Path(os.environ.get("CLOUD_DATA_DIR") or BASE / "cloud_data")
STATIC = BASE / "static"
JOB_TTL = int(os.environ.get("CLOUD_JOB_TTL", 2 * 3600))
MAX_BODY = 20 * 1024 * 1024
WAIT_SECONDS = 55          # customer long-poll for preview/print
_lock = threading.Lock()
_cond = threading.Condition()
_rate: dict[str, list[float]] = {}
_agent_seen: dict[str, float] = {}  # shop_id -> last desktop poll
_api = None  # lazy: DATA may be set by tests after import


def api() -> api_v1.ApiV1:
    global _api
    if _api is None or _api.store.path.parent != DATA:
        _api = api_v1.ApiV1(api_v1.Store(DATA), load_shops,
                            register_shop)
    return _api


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _shops_path() -> Path:
    return DATA / "shops.json"


def load_shops() -> dict:
    shops = {}
    if _shops_path().is_file():
        try:
            shops = json.loads(_shops_path().read_text(encoding="utf-8"))
        except Exception:
            shops = {}
    # Render free tier disk is ephemeral: a shop registered only in
    # shops.json would vanish on restart. Env-configured shop
    # (CLOUD_SHOP_ID + CLOUD_SHOP_TOKEN_HASH, set in Render env)
    # survives restarts and always wins.
    env_id = os.environ.get("CLOUD_SHOP_ID", "").strip()
    env_hash = os.environ.get("CLOUD_SHOP_TOKEN_HASH", "").strip()
    if env_id and env_hash:
        shops[env_id] = {
            "shop_name": os.environ.get("CLOUD_SHOP_NAME", ""),
            "token_hash": env_hash, "env_configured": True}
    return shops


def save_shops(shops: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    _shops_path().write_text(json.dumps(shops, ensure_ascii=False,
                                        indent=2), encoding="utf-8")


def register_shop(name: str) -> dict:
    shop_id = "shop-" + secrets.token_hex(4)
    token = secrets.token_urlsafe(32)
    with _lock:
        shops = load_shops()
        shops[shop_id] = {"shop_name": name, "token_hash": _hash(token),
                          "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        save_shops(shops)
    return {"shop_id": shop_id, "pairing_token": token,
            "customer_path": f"/s/{shop_id}/"}


def shop_ok(shop_id: str, token: str) -> bool:
    shop = load_shops().get(shop_id)
    return bool(shop and token and hmac.compare_digest(
        shop["token_hash"], _hash(token)))


def rate_ok(ip: str, limit: int = 60, window: int = 600) -> bool:
    now = time.time()
    with _lock:
        hits = [t for t in _rate.get(ip, []) if now - t < window]
        if len(hits) >= limit:
            _rate[ip] = hits
            return False
        hits.append(now)
        _rate[ip] = hits
        return True


# ------------------------------------------------------------------ jobs
def job_dir(shop_id: str, job_id: str) -> Path:
    return DATA / "jobs" / shop_id / job_id


def create_job(shop_id: str, kind: str, payload: dict) -> dict:
    job_id = kind[:2] + "-" + secrets.token_hex(10)
    folder = job_dir(shop_id, job_id)
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"job_id": job_id, "shop_id": shop_id, "kind": kind,
            "status": "queued", "payload": payload, "result": None,
            "error": None, "created_epoch": time.time()}
    (folder / "job.json").write_text(json.dumps(meta, ensure_ascii=False),
                                     encoding="utf-8")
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
    (folder / "job.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    with _cond:
        _cond.notify_all()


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


def queued_jobs(shop_id: str) -> list[dict]:
    root = DATA / "jobs" / shop_id
    out = []
    if root.is_dir():
        for job in sorted(root.iterdir()):
            meta = load_job(shop_id, job.name)
            if meta and meta["status"] == "queued":
                out.append(meta)
    return out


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
PRICES = {4: 20, 8: 40, 12: 55, 16: 70, 20: 85, 24: 100}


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
            if im.format not in ("JPEG", "PNG", "WEBP") or \
                    max(im.size) > 8000 or min(im.size) < 50:
                raise ValueError("ঠিকমতো ছবি দিন।")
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
        "preview_url": f"/s/{shop_id}/preview/{meta['job_id']}.jpg",
        "single_url": f"/s/{shop_id}/preview/{meta['job_id']}-single.jpg",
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
            fp = folder / f"{key}{ext}"; fp.write_bytes(blob)
            paths.append(fp); files.append(fp.name)
        doc_print.idcard_to_a4_pdf(paths[0], paths[1],
                                   folder / "document.pdf",
                                   folder / "sheet.jpg")
        result = {"doc_id": meta["job_id"], "filename": "আইডি কার্ড",
                  "pages": 1, "notice": "",
                  "preview_url": f"/s/{shop_id}/preview/{meta['job_id']}.jpg",
                  "bw_rate_taka": 5, "colour_rate_taka": 20}
        meta["cloud_doc"] = {"kind": "idcard", "files": files,
                             "filename": "আইডি কার্ড", "pages": 1}
        return result
    name, blob = _decode_part(payload)
    ext = doc_print.validate_document(name or "document.pdf", blob)
    if ext in (".doc", ".docx"):
        return None  # Word: shop PC + Microsoft Word
    src = folder / f"source{ext}"; src.write_bytes(blob)
    files.append(src.name)
    if ext in doc_print.IMAGE_EXTS:
        doc_print.image_to_a4_pdf(src, folder / "document.pdf",
                                  folder / "sheet.jpg")
        pages, preview = 1, f"/s/{shop_id}/preview/{meta['job_id']}.jpg"
    else:  # PDF: page count in cloud, print on shop PC
        shutil.copyfile(src, folder / "document.pdf")
        try:
            pages = doc_print.pdf_page_count(folder / "document.pdf")
        except Exception:
            raise ValueError("PDF ফাইলটা খোলা যাচ্ছে না। অন্য PDF দিন।") from None
        preview = ""
    meta["cloud_doc"] = {"kind": "image" if ext in doc_print.IMAGE_EXTS
                         else "document", "files": files,
                         "filename": Path(name).name, "pages": pages,
                         "ext": ext}
    return {"doc_id": meta["job_id"], "filename": Path(name).name,
            "pages": pages, "notice": "", "preview_url": preview,
            "bw_rate_taka": 5, "colour_rate_taka": 20}



# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoPrintCloud/1"

    def log_message(self, fmt, *args):  # no customer data in logs
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("ছবি অনেক বড়। ছোট ছবি দিন।")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def ip(self) -> str:
        return (self.headers.get("X-Forwarded-For", "").split(",")[0]
                .strip() or self.client_address[0])

    def agent_shop(self) -> str | None:
        """Desktop app auth: X-Shop-Id + Bearer pairing token."""
        shop_id = self.headers.get("X-Shop-Id", "")
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if shop_ok(shop_id, token):
            _agent_seen[shop_id] = time.time()
            return shop_id
        return None

    # -------------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            cleanup_expired()
            if path in ("/", "/health"):
                return self.send_json({"ok": True,
                                       "service": "photo-print-cloud"})
            m = re.fullmatch(r"/s/([\w-]+)/?", path)
            if m:
                return self.customer_page(m.group(1))
            m = re.fullmatch(r"/s/([\w-]+)/api/options", path)
            if m:
                return self.customer_options(m.group(1))
            m = re.fullmatch(r"/s/([\w-]+)/api/ai-request/([\w-]+)", path)
            if m:
                return self.ai_status(m.group(1), m.group(2))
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
                return self.send_json(
                    register_shop(str(data.get("shop_name") or "")), 201)
            m = re.fullmatch(
                r"/s/([\w-]+)/api/(preview|print|ai-request|doc/preview|doc/print|idcard/preview)", path)
            if m:
                return self.customer_job(m.group(1), m.group(2),
                                         self.read_json())
            m = re.fullmatch(r"/api/agent/jobs/([\w-]+)/result", path)
            if m:
                return self.agent_result(m.group(1))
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
    def customer_page(self, shop_id: str):
        if shop_id not in load_shops():
            return self.send_json({"error": "দোকান পাওয়া যায়নি"}, 404)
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
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def customer_options(self, shop_id: str):
        """Options served by the relay itself: sizes/backgrounds/
        quantities must render even when the shop PC is offline
        (owner bug 2026-12-29: steps 2-4 empty). Prices come from
        API settings; preview/print still go to the desktop."""
        shops = load_shops()
        if shop_id not in shops:
            return self.send_json({"error": "দোকান পাওয়া যায়নি"}, 404)
        payload = {
            "presets": [
                {"id": "passport_shop",
                 "label": "পাসপোর্ট সাইজ (দোকানের মাপ ৩৮×৪৮)",
                 "width_mm": 38, "height_mm": 48,
                 "quantities": [4, 8, 12, 16, 20, 24]},
                {"id": "passport_40x50",
                 "label": "পাসপোর্ট সাইজ (৪০×৫০)",
                 "width_mm": 40, "height_mm": 50,
                 "quantities": [4, 8, 12, 16, 20]},
                {"id": "passport_govt",
                 "label": "সরকারি ফর্ম (৪৫×৫৫)",
                 "width_mm": 45, "height_mm": 55,
                 "quantities": [4, 8, 12, 16]},
                {"id": "passport_visa",
                 "label": "ভিসা (৩৫×৪৫)",
                 "width_mm": 35, "height_mm": 45,
                 "quantities": [4, 8, 12, 16, 20, 24]}],
            "backgrounds": [
                {"id": "white", "label": "সাদা", "color": "#ffffff"},
                {"id": "light_blue", "label": "হালকা নীল",
                 "color": "#add8f0"},
                {"id": "soft_grey", "label": "হালকা ধূসর",
                 "color": "#dce0e3"},
                {"id": "light_green", "label": "হালকা সবুজ",
                 "color": "#c6e8cd"},
                {"id": "light_pink", "label": "হালকা গোলাপি",
                 "color": "#f8d6de"},
                {"id": "cream", "label": "ক্রিম", "color": "#faf0d6"},
                {"id": "lavender", "label": "হালকা বেগুনি",
                 "color": "#ddd6f3"},
                {"id": "original", "label": "আসলটাই থাকুক",
                 "color": None}],
            "ai_edit_available": True,
            # Desktop polls every few seconds when running; options
            # render regardless, page warns printing needs the PC.
            "shop_online": time.time() - _agent_seen.get(shop_id, 0) < 90,
            "ai_edit_price_taka": 2,
            "shop_name": shops[shop_id].get("shop_name", ""),
            "prices_taka": {"4": 20, "8": 40, "12": 55, "16": 70,
                            "20": 85, "24": 100},
            "default_preset": "passport_shop",
            "default_background": "white",
        }
        return self.send_json(api().apply_settings_to_result(
            shop_id, "options", payload))

    def customer_job(self, shop_id: str, kind: str, payload: dict):
        if shop_id not in load_shops():
            return self.send_json({"error": "দোকান পাওয়া যায়নি"}, 404)
        if not rate_ok(self.ip()):
            return self.send_json(
                {"error": "অনেকবার চেষ্টা হয়েছে। একটু পরে করুন।"}, 429)
        pl = (parse_qs(urlparse(self.path).query).get("pl")
              or [""])[0]
        if pl and kind in ("print", "doc/print"):
            if not api().store.consume_print_link(shop_id, pl):
                return self.send_json(
                    {"error": "এই প্রিন্ট link আগেই ব্যবহার হয়েছে "
                              "বা মেয়াদ শেষ।"}, 410)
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
        meta = create_job(shop_id, kind, payload)
        if kind in ("doc/preview", "idcard/preview"):
            try:
                result = cloud_doc_preview(shop_id, meta, kind, payload)
            except ValueError as exc:
                meta.update(status="failed", error=str(exc)); save_job(meta)
                return self.send_json({"error": str(exc)}, 400)
            except Exception:
                import traceback; traceback.print_exc()
                meta.update(status="failed", error="ছবি তৈরি করা যায়নি। আবার চেষ্টা করুন।")
                save_job(meta)
                return self.send_json({"error": meta["error"]}, 500)
            if result is not None:
                meta.update(status="done", result=result)
                meta["payload"] = {}  # files on disk, keep job small
                save_job(meta)
                return self.send_json(api().apply_settings_to_result(
                    shop_id, kind, result))
            # Word file: needs shop PC. Fail fast in Bangla if
            # offline instead of hanging on 'ফাইল দেখা হচ্ছে…'.
            if time.time() - _agent_seen.get(shop_id, 0) >= 90:
                msg = ("Word ফাইল print করতে দোকানের computer চালু "
                       "থাকতে হবে। এখন বন্ধ আছে — দোকানে বলুন, "
                       "বা PDF করে দিন।")
                meta.update(status="failed", error=msg); save_job(meta)
                return self.send_json({"error": msg}, 503)
        if kind == "doc/print":
            prev = load_job(shop_id, str(payload.get("doc_id") or ""))
            if prev and prev.get("cloud_doc"):
                payload = {**payload, "cloud_doc": prev["cloud_doc"]}
                meta["payload"] = payload; save_job(meta)
        if kind == "preview" and not payload.get("ai_edit"):
            # Cloud preview (owner bug 2026-12-29: background
            # change / 'ছবি তৈরি করে দেখান' did nothing while the
            # shop PC was offline). Preview runs HERE like the
            # demo; desktop is only for print + AI approval.
            try:
                result = cloud_preview(shop_id, meta, payload)
            except ValueError as exc:
                meta.update(status="failed", error=str(exc))
                save_job(meta)
                return self.send_json({"error": str(exc)}, 400)
            meta.update(status="done", result=result)
            save_job(meta)
            return self.send_json(api().apply_settings_to_result(
                shop_id, kind, result))
        if kind == "print":
            # Cloud-made preview: hand the desktop the original
            # choices so it can rebuild the sheet locally (rembg
            # quality) before printing.
            prev = load_job(shop_id,
                            str(payload.get("preview_id") or ""))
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
                meta["payload"] = payload
                save_job(meta)
        if kind in ("print", "doc/print"):
            preview_id = str(payload.get("preview_id")
                             or payload.get("doc_id") or "")
            preview_meta = (load_job(shop_id, preview_id)
                            if preview_id else None)
            detail = api().order_detail(shop_id, kind, payload,
                                        preview_meta)
            api().store.record_order(
                shop_id, "photo" if kind == "print" else "document",
                meta["job_id"], detail)
        if kind == "ai-request":
            # Desktop creates the local request + shows it on the
            # panel; customer then polls ai-status (no long wait).
            done = wait_job(shop_id, meta["job_id"], timeout=30)
            if done and done["status"] == "done":
                return self.send_json(done["result"], 201)
            if done and done["status"] == "failed":
                return self.send_json({"error": done["error"]}, 400)
            return self.send_json(
                {"error": "দোকানের computer চালু নেই। দোকানে বলুন।"}, 503)
        done = wait_job(shop_id, meta["job_id"])
        if done is None:
            return self.send_json({"error": "সময় শেষ। আবার চেষ্টা করুন।"},
                                  410)
        if done["status"] == "done":
            return self.send_json(api().apply_settings_to_result(
                shop_id, kind, done["result"]))
        if done["status"] == "failed":
            return self.send_json({"error": done["error"]}, 400)
        return self.send_json(
            {"error": "দোকানের computer সাড়া দিচ্ছে না। দোকানে বলুন।"},
            503)

    def ai_status(self, shop_id: str, cloud_ai_id: str):
        meta = load_job(shop_id, cloud_ai_id)
        if not meta or meta["kind"] != "ai-request":
            return self.send_json({"error": "অনুরোধ পাওয়া যায়নি"}, 404)
        status = (meta.get("result") or {}).get("status", "pending")
        return self.send_json({"request_id": cloud_ai_id,
                               "status": status,
                               "error": meta.get("error")})

    def preview_file(self, shop_id: str, preview_id: str):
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
        meta = load_job(shop_id, job_id)
        if not meta:
            return self.send_json({"error": "job not found"}, 404)
        data = self.read_json()
        if data.get("sheet_jpg_b64"):
            import base64
            (job_dir(shop_id, job_id) / "sheet.jpg").write_bytes(
                base64.b64decode(data["sheet_jpg_b64"]))
        meta["status"] = "failed" if data.get("error") else "done"
        meta["error"] = data.get("error")
        meta["result"] = data.get("result")
        save_job(meta)
        if meta["kind"] in ("print", "doc/print"):
            result = data.get("result") or {}
            if data.get("error"):
                api().on_order_status(shop_id, job_id, "failed",
                                      {"error": data.get("error")})
            else:
                # Accepted into the shop queue; desktop later
                # pushes printing/done via /api/agent/order-status.
                api().store.update_order(
                    shop_id, job_id, "queued",
                    {"local_order_id": result.get("order_id"),
                     **({"price_taka": result["price_taka"]}
                        if result.get("price_taka") is not None
                        else {})})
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
        """Desktop pushes AI approval status for customer polling."""
        shop_id = self.agent_shop()
        if not shop_id:
            return self.send_json({"error": "unauthorized"}, 401)
        data = self.read_json()
        meta = load_job(shop_id, str(data.get("job_id") or ""))
        if not meta:
            return self.send_json({"error": "job not found"}, 404)
        meta["result"] = {**(meta.get("result") or {}),
                          "status": data.get("status", "pending")}
        if data.get("error"):
            meta["error"] = data["error"]
        save_job(meta)
        return self.send_json({"ok": True})


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    DATA.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Cloud relay on :{port}  data={DATA}")
    server.serve_forever()


if __name__ == "__main__":
    main()

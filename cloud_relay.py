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


def cleanup_expired(now: float | None = None) -> int:
    now = now or time.time()
    removed = 0
    root = DATA / "jobs"
    if root.is_dir():
        for shop in root.iterdir():
            for job in shop.iterdir():
                meta = load_job(shop.name, job.name)
                if meta and now - meta["created_epoch"] > JOB_TTL:
                    shutil.rmtree(job, ignore_errors=True)
                    removed += 1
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
                r"/s/([\w-]+)/api/(preview|print|ai-request|doc/preview|doc/print)", path)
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
        meta = create_job(shop_id, kind, payload)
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

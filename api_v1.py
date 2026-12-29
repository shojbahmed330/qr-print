#!/usr/bin/env python3
"""QR Print API v1 (owner 2026-12-29) — FormPilot integration.

QR Print stays a separate system; FormPilot calls this API
server-to-server. Per-shop API key (Bearer, only SHA-256 hash
stored, shown once at creation/rotation). Admin token
(CLOUD_ADMIN_TOKEN env) creates shops and rotates keys.

AI edit can NEVER be triggered through this API: there is no AI
endpoint here, and AI approval stays on the shop desktop panel.

Storage: SQLite under the relay data dir (orders ledger, keys,
settings, print links). NOTE: Render free disk is ephemeral —
the ledger survives while the instance lives, not across
restarts/redeploys. Long-term accounting needs a real database
or FormPilot-side storage of webhook/order data.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DHAKA = timezone(timedelta(hours=6))  # Asia/Dhaka, no DST
DEFAULT_SETTINGS = {
    "prices_taka": {"4": 20, "8": 40, "12": 55, "16": 70,
                    "20": 85, "24": 100},
    "doc_bw_price_taka": 5,
    "doc_colour_price_taka": 20,
    "ai_edit_price_taka": 2,
}
_lock = threading.RLock()
_rate: dict[str, list[float]] = {}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> float:
    return time.time()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, DHAKA).isoformat(
        timespec="seconds")


def _today_dhaka() -> str:
    return datetime.now(DHAKA).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ store
class Store:
    """SQLite ledger; one file in the relay data directory."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "api_v1.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS shop_api(
              shop_id TEXT PRIMARY KEY, api_key_hash TEXT,
              webhook_url TEXT, webhook_secret TEXT,
              settings_json TEXT, settings_version INTEGER DEFAULT 0,
              created_epoch REAL);
            CREATE TABLE IF NOT EXISTS orders(
              order_id TEXT PRIMARY KEY, shop_id TEXT, kind TEXT,
              status TEXT, count INTEGER DEFAULT 0,
              pages INTEGER DEFAULT 0, copies INTEGER DEFAULT 1,
              ai_used INTEGER DEFAULT 0, price_taka REAL,
              detail_json TEXT, created_epoch REAL,
              updated_epoch REAL);
            CREATE INDEX IF NOT EXISTS idx_orders_shop
              ON orders(shop_id, created_epoch);
            CREATE TABLE IF NOT EXISTS print_links(
              token_hash TEXT PRIMARY KEY, shop_id TEXT,
              expires_epoch REAL, used_epoch REAL,
              created_epoch REAL);
            """)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # ------------------------------------------------------------- shops
    def ensure_shop(self, shop_id: str) -> dict:
        with _lock, self._db() as db:
            row = db.execute("SELECT * FROM shop_api WHERE shop_id=?",
                             (shop_id,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO shop_api(shop_id, settings_json,"
                    " created_epoch) VALUES(?,?,?)",
                    (shop_id, json.dumps(DEFAULT_SETTINGS), _now()))
                row = db.execute(
                    "SELECT * FROM shop_api WHERE shop_id=?",
                    (shop_id,)).fetchone()
            return dict(row)

    def set_api_key(self, shop_id: str) -> str:
        """Create/rotate key; plaintext returned ONCE, hash stored."""
        self.ensure_shop(shop_id)
        key = "qrp_live_" + secrets.token_urlsafe(32)
        with _lock, self._db() as db:
            db.execute("UPDATE shop_api SET api_key_hash=?"
                       " WHERE shop_id=?", (_hash(key), shop_id))
        return key

    def shop_for_key(self, key: str) -> str | None:
        if not key:
            return None
        with self._db() as db:
            row = db.execute(
                "SELECT shop_id, api_key_hash FROM shop_api"
                " WHERE api_key_hash=?", (_hash(key),)).fetchone()
        if row and hmac.compare_digest(row["api_key_hash"], _hash(key)):
            return row["shop_id"]
        return None

    def settings(self, shop_id: str) -> dict:
        row = self.ensure_shop(shop_id)
        try:
            saved = json.loads(row["settings_json"] or "{}")
        except Exception:
            saved = {}
        merged = {**DEFAULT_SETTINGS, **saved}
        merged["prices_taka"] = {
            **DEFAULT_SETTINGS["prices_taka"],
            **(saved.get("prices_taka") or {})}
        return merged

    def settings_version(self, shop_id: str) -> int:
        return int(self.ensure_shop(shop_id)["settings_version"] or 0)

    def update_settings(self, shop_id: str, patch: dict) -> dict:
        current = self.settings(shop_id)
        for key in ("doc_bw_price_taka", "doc_colour_price_taka",
                    "ai_edit_price_taka"):
            if key in patch:
                current[key] = _money(patch[key], key)
        if "prices_taka" in patch:
            prices = patch["prices_taka"]
            if not isinstance(prices, dict) or not prices:
                raise ValueError("prices_taka must be an object")
            for qty, price in prices.items():
                qty_i = int(qty)
                if qty_i not in (4, 8, 12, 16, 20, 24):
                    raise ValueError(f"quantity {qty} not allowed")
                current["prices_taka"][str(qty_i)] = _money(
                    price, f"prices_taka.{qty}")
        webhook_secret = None
        with _lock, self._db() as db:
            self.ensure_shop(shop_id)
            if "webhook_url" in patch:
                url = _webhook_url(patch["webhook_url"])
                webhook_secret = ("whsec_" + secrets.token_urlsafe(24)
                                  if url else None)
                db.execute(
                    "UPDATE shop_api SET webhook_url=?,"
                    " webhook_secret=? WHERE shop_id=?",
                    (url, webhook_secret, shop_id))
            db.execute(
                "UPDATE shop_api SET settings_json=?,"
                " settings_version=settings_version+1"
                " WHERE shop_id=?",
                (json.dumps(current), shop_id))
        out = {"settings": current,
               "settings_version": self.settings_version(shop_id)}
        if webhook_secret:
            out["webhook_secret"] = webhook_secret  # shown once
        return out

    def webhook(self, shop_id: str) -> tuple[str, str] | None:
        row = self.ensure_shop(shop_id)
        if row.get("webhook_url") and row.get("webhook_secret"):
            return row["webhook_url"], row["webhook_secret"]
        return None

    # ------------------------------------------------------------ orders
    def record_order(self, shop_id: str, kind: str, job_id: str,
                     detail: dict) -> dict:
        order = {
            "order_id": job_id, "shop_id": shop_id, "kind": kind,
            "status": "pending",
            "count": int(detail.get("count") or 0),
            "pages": int(detail.get("pages") or 0),
            "copies": int(detail.get("copies") or 1),
            "ai_used": 1 if detail.get("ai_used") else 0,
            "price_taka": detail.get("price_taka"),
            "detail": detail, "created_epoch": _now(),
            "updated_epoch": _now()}
        with _lock, self._db() as db:
            db.execute(
                "INSERT OR IGNORE INTO orders VALUES"
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                (order["order_id"], shop_id, kind, "pending",
                 order["count"], order["pages"], order["copies"],
                 order["ai_used"], order["price_taka"],
                 json.dumps(detail, ensure_ascii=False),
                 order["created_epoch"], order["updated_epoch"]))
        return self.get_order(shop_id, job_id) or order

    def get_order(self, shop_id: str, order_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM orders WHERE shop_id=? AND order_id=?",
                (shop_id, order_id)).fetchone()
        return _order_public(dict(row)) if row else None

    def update_order(self, shop_id: str, order_id: str,
                     status: str, detail_patch: dict | None = None
                     ) -> dict | None:
        current = self.get_order(shop_id, order_id)
        if current is None:
            return None
        detail = {**current["detail"], **(detail_patch or {})}
        with _lock, self._db() as db:
            db.execute(
                "UPDATE orders SET status=?, detail_json=?,"
                " price_taka=COALESCE(?, price_taka),"
                " updated_epoch=? WHERE shop_id=? AND order_id=?",
                (status, json.dumps(detail, ensure_ascii=False),
                 detail.get("price_taka"), _now(), shop_id, order_id))
        return self.get_order(shop_id, order_id)

    def orders(self, shop_id: str, date: str | None = None,
               limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM orders WHERE shop_id=?"
                " ORDER BY created_epoch DESC LIMIT ?",
                (shop_id, max(limit, 500))).fetchall()
        out = [_order_public(dict(r)) for r in rows]
        if date:
            out = [o for o in out
                   if _iso(o["created_epoch"])[:10] == date]
        return out[:limit]

    def summary(self, shop_id: str, date: str | None = None) -> dict:
        date = date or _today_dhaka()
        todays = self.orders(shop_id, date=date, limit=500)
        done = [o for o in todays if o["status"] == "done"]
        by_status: dict[str, int] = {}
        for o in todays:
            by_status[o["status"]] = by_status.get(o["status"], 0) + 1
        return {
            "shop_id": shop_id, "date": date,
            "orders": len(todays), "by_status": by_status,
            "income_taka": sum(float(o["price_taka"] or 0)
                               for o in done),
            "income_queued_taka": sum(
                float(o["price_taka"] or 0) for o in todays
                if o["status"] in ("pending", "queued", "printing")),
            "photos": sum(o["count"] for o in done
                          if o["kind"] == "photo"),
            "doc_pages": sum(o["pages"] * o["copies"] for o in done
                             if o["kind"] == "document"),
            "ai_edits": sum(1 for o in done if o["ai_used"]),
            "ai_income_taka": sum(
                float(o["detail"].get("ai_price_taka") or 0)
                for o in done if o["ai_used"]),
        }

    # ------------------------------------------------------- print links
    def create_print_link(self, shop_id: str,
                          ttl_minutes: int = 30) -> dict:
        ttl = max(1, min(int(ttl_minutes), 24 * 60))
        token = secrets.token_urlsafe(24)
        expires = _now() + ttl * 60
        with _lock, self._db() as db:
            db.execute("INSERT INTO print_links VALUES(?,?,?,?,?)",
                       (_hash(token), shop_id, expires, None, _now()))
        return {"token": token, "expires_epoch": expires,
                "expires_at": _iso(expires)}

    def print_link_state(self, shop_id: str, token: str) -> str:
        """ok | used | expired | invalid (does not consume)."""
        if not token:
            return "invalid"
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM print_links WHERE token_hash=?"
                " AND shop_id=?", (_hash(token), shop_id)).fetchone()
        if row is None:
            return "invalid"
        if row["used_epoch"]:
            return "used"
        if _now() > row["expires_epoch"]:
            return "expired"
        return "ok"

    def consume_print_link(self, shop_id: str, token: str) -> bool:
        with _lock, self._db() as db:
            cur = db.execute(
                "UPDATE print_links SET used_epoch=?"
                " WHERE token_hash=? AND shop_id=?"
                " AND used_epoch IS NULL AND expires_epoch>?",
                (_now(), _hash(token), shop_id, _now()))
            return cur.rowcount == 1


def _order_public(row: dict) -> dict:
    try:
        detail = json.loads(row.pop("detail_json") or "{}")
    except Exception:
        detail = {}
    row["detail"] = detail
    row["ai_used"] = bool(row["ai_used"])
    row["created_at"] = _iso(row["created_epoch"])
    row["updated_at"] = _iso(row["updated_epoch"])
    return row


def _money(value, field: str):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number") from None
    if amount < 0 or amount > 100000:
        raise ValueError(f"{field} out of range")
    return int(amount) if amount == int(amount) else amount


def _webhook_url(value) -> str | None:
    if value in (None, ""):
        return None
    url = str(value).strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    local = host in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (local
                                         and parsed.scheme == "http"):
        raise ValueError("webhook_url must be https")
    if not host or host in ("169.254.169.254", "metadata.google.internal"):
        raise ValueError("webhook_url host not allowed")
    if len(url) > 500:
        raise ValueError("webhook_url too long")
    return url


def rate_ok(key: str, limit: int = 300, window: int = 600) -> bool:
    now = _now()
    with _lock:
        hits = [t for t in _rate.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rate[key] = hits
            return False
        hits.append(now)
        _rate[key] = hits
        return True


# ---------------------------------------------------------------- webhook
def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body,
                                hashlib.sha256).hexdigest()


def deliver_webhook(store: Store, shop_id: str, event: str,
                    order: dict) -> None:
    """Signed POST to the shop webhook; limited retries, in thread."""
    target = store.webhook(shop_id)
    if not target:
        return
    url, secret = target
    body = json.dumps({
        "event": event, "shop_id": shop_id,
        "order": {k: order.get(k) for k in (
            "order_id", "kind", "status", "count", "pages", "copies",
            "ai_used", "price_taka", "created_at", "updated_at")},
        "sent_at": _iso(_now())}, ensure_ascii=False).encode()
    delays = [0, 2, 10]
    if os.environ.get("QRPRINT_WEBHOOK_FAST"):
        delays = [0, 0, 0]

    def send() -> None:
        for delay in delays:
            if delay:
                time.sleep(delay)
            req = urllib.request.Request(
                url, data=body, method="POST", headers={
                    "Content-Type": "application/json",
                    "X-QRPrint-Event": event,
                    "X-QRPrint-Signature": sign(secret, body)})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if 200 <= resp.status < 300:
                        return
            except Exception:
                continue

    threading.Thread(target=send, daemon=True,
                     name="qrprint-webhook").start()


# ------------------------------------------------------------------- HTTP
class ApiV1:
    """Wired into cloud_relay.Handler; relay passes shop registry."""

    def __init__(self, store: Store, load_shops, register_shop):
        self.store = store
        self.load_shops = load_shops
        self.register_shop = register_shop

    # -- auth helpers --------------------------------------------------
    def _admin_ok(self, handler) -> bool:
        admin = os.environ.get("CLOUD_ADMIN_TOKEN", "")
        given = handler.headers.get("X-Admin-Token", "")
        return bool(admin) and hmac.compare_digest(admin, given)

    def _auth_shop(self, handler, shop_id: str) -> bool:
        if self._admin_ok(handler):
            return True
        auth = handler.headers.get("Authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else ""
        return self.store.shop_for_key(key) == shop_id

    def _base(self, handler) -> str:
        proto = handler.headers.get(
            "X-Forwarded-Proto", "https").split(",")[0].strip()
        host = handler.headers.get("Host", "")
        return f"{proto}://{host}" if host else ""

    # -- routing -------------------------------------------------------
    def handle(self, handler, method: str, path: str) -> bool:
        """True if this was an /api/v1 route (response sent)."""
        if not path.startswith("/api/v1/"):
            return False
        if not rate_ok("api:" + handler.ip()):
            handler.send_json({"error": "rate limited"}, 429)
            return True
        try:
            self._route(handler, method, path)
        except ValueError as exc:
            handler.send_json({"error": str(exc)}, 400)
        except Exception:
            handler.send_json({"error": "সমস্যা হয়েছে"}, 500)
        return True

    def _route(self, handler, method: str, path: str) -> None:
        query = parse_qs(urlparse(handler.path).query)
        if method == "POST" and path == "/api/v1/shops":
            if not self._admin_ok(handler):
                return handler.send_json({"error": "unauthorized"}, 401)
            data = handler.read_json()
            name = str(data.get("shop_name") or "").strip()[:120]
            if not name:
                raise ValueError("shop_name required")
            created = self.register_shop(name)
            shop_id = created["shop_id"]
            api_key = self.store.set_api_key(shop_id)
            return handler.send_json({
                "shop_id": shop_id, "shop_name": name,
                "customer_url": self._base(handler)
                + created["customer_path"],
                "pairing_token": created["pairing_token"],
                "api_key": api_key,
                "note": "pairing_token and api_key shown once; "
                        "store them server-side"}, 201)

        m = re.fullmatch(r"/api/v1/shops/([\w-]+)(?:/([\w-]+))?", path)
        if not m:
            return handler.send_json({"error": "পাওয়া যায়নি"}, 404)
        shop_id, action = m.group(1), m.group(2)
        if shop_id not in self.load_shops():
            return handler.send_json({"error": "দোকান পাওয়া যায়নি"}, 404)

        if action == "api-key" and method == "POST":
            if not self._admin_ok(handler):
                return handler.send_json({"error": "unauthorized"}, 401)
            return handler.send_json({
                "shop_id": shop_id,
                "api_key": self.store.set_api_key(shop_id),
                "note": "shown once; previous key no longer works"})

        if not self._auth_shop(handler, shop_id):
            return handler.send_json({"error": "unauthorized"}, 401)
        store = self.store

        if action is None and method == "GET":
            shop = self.load_shops()[shop_id]
            return handler.send_json({
                "shop_id": shop_id,
                "shop_name": shop.get("shop_name", ""),
                "customer_url": f"{self._base(handler)}/s/{shop_id}/",
                "settings": store.settings(shop_id),
                "settings_version": store.settings_version(shop_id),
                "webhook_configured": bool(store.webhook(shop_id))})
        if action == "orders" and method == "GET":
            date = (query.get("date") or [None])[0]
            if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                raise ValueError("date must be YYYY-MM-DD")
            limit = int((query.get("limit") or ["100"])[0])
            return handler.send_json({
                "shop_id": shop_id,
                "orders": store.orders(shop_id, date, limit)})
        if action == "summary" and method == "GET":
            date = (query.get("date") or [None])[0]
            if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                raise ValueError("date must be YYYY-MM-DD")
            return handler.send_json(store.summary(shop_id, date))
        if action == "print-link" and method == "POST":
            data = handler.read_json()
            link = store.create_print_link(
                shop_id, int(data.get("ttl_minutes") or 30))
            return handler.send_json({
                "shop_id": shop_id,
                "print_url": f"{self._base(handler)}/s/{shop_id}/"
                             f"?pl={link['token']}",
                "expires_at": link["expires_at"],
                "note": "one print order; expires unused"}, 201)
        if action == "settings" and method in ("PUT", "PATCH", "POST"):
            data = handler.read_json()
            allowed = {"prices_taka", "doc_bw_price_taka",
                       "doc_colour_price_taka", "ai_edit_price_taka",
                       "webhook_url"}
            unknown = set(data) - allowed
            if unknown:
                raise ValueError(
                    f"unknown settings: {', '.join(sorted(unknown))}")
            return handler.send_json(
                store.update_settings(shop_id, data))
        if action == "settings" and method == "GET":
            return handler.send_json({
                "settings": store.settings(shop_id),
                "settings_version": store.settings_version(shop_id)})
        return handler.send_json({"error": "পাওয়া যায়নি"}, 404)

    # -- hooks called by the relay ------------------------------------
    def apply_settings_to_result(self, shop_id: str, kind: str,
                                 result):
        """Cloud prices win on the customer page immediately."""
        if not isinstance(result, dict):
            return result
        settings = self.store.settings(shop_id)
        if kind == "options":
            result = {**result,
                      "prices_taka": settings["prices_taka"],
                      "ai_edit_price_taka":
                          settings["ai_edit_price_taka"],
                      "doc_bw_price_taka":
                          settings["doc_bw_price_taka"],
                      "doc_colour_price_taka":
                          settings["doc_colour_price_taka"]}
        elif kind == "preview" and result.get("count"):
            photo = settings["prices_taka"].get(
                str(result["count"]), result.get("price_taka"))
            ai = (settings["ai_edit_price_taka"]
                  if result.get("ai_edit") else 0)
            result = {**result, "photo_price_taka": photo,
                      "ai_price_taka": ai,
                      "price_taka": (photo or 0) + ai}
        elif kind in ("doc/preview", "idcard/preview"):
            result = {**result,
                      "bw_rate_taka": settings["doc_bw_price_taka"],
                      "colour_rate_taka":
                          settings["doc_colour_price_taka"]}
        return result

    def order_detail(self, shop_id: str, kind: str, payload: dict,
                     preview_meta: dict | None) -> dict:
        settings = self.store.settings(shop_id)
        detail: dict = {"source": "cloud"}
        result = (preview_meta or {}).get("result") or {}
        if kind == "print":
            count = int(result.get("count") or payload.get("count") or 0)
            ai_used = bool(result.get("ai_edit")
                           or payload.get("ai_request_id"))
            photo = settings["prices_taka"].get(str(count))
            ai_price = settings["ai_edit_price_taka"] if ai_used else 0
            detail.update({
                "count": count, "ai_used": ai_used,
                "preset": result.get("preset"),
                "background": result.get("background"),
                "photo_price_taka": photo,
                "ai_price_taka": ai_price,
                "price_taka": (photo + ai_price)
                if photo is not None else result.get("price_taka")})
        else:  # doc/print
            pages = int(result.get("pages") or 0)
            copies = int(payload.get("copies") or 1)
            colour = bool(payload.get("colour"))
            rate = (settings["doc_colour_price_taka"] if colour
                    else settings["doc_bw_price_taka"])
            detail.update({
                "pages": pages, "copies": copies, "colour": colour,
                "count": pages * copies,
                "filename": result.get("filename"),
                "price_taka": pages * copies * rate if pages else None})
        return detail

    def on_order_status(self, shop_id: str, order_id: str,
                        status: str, detail_patch=None) -> dict | None:
        order = self.store.update_order(shop_id, order_id, status,
                                        detail_patch)
        if order and status in ("done", "cancelled", "failed"):
            deliver_webhook(self.store, shop_id,
                            f"print.{status}", order)
        return order

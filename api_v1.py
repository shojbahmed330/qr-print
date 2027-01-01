#!/usr/bin/env python3
"""QR Print API v1 (owner 2026-12-29) — FormPilot integration.

QR Print stays a separate system; FormPilot calls this API
server-to-server. Per-shop API key (Bearer, only SHA-256 hash
stored, shown once at creation/rotation). Admin token
(CLOUD_ADMIN_TOKEN env) creates shops and rotates keys.

AI edit can NEVER be triggered through this API: there is no AI
endpoint here, and AI approval stays on the shop desktop panel.

Storage (MUST5, 2026-12-31): SQLite (WAL, synchronous=FULL)
under the relay data dir — set DATA_DIR (or CLOUD_DATA_DIR) to a
PERSISTENT disk mount (e.g. Render persistent disk /var/data)
and shops/keys/settings/ledger/print-links survive restarts.
Without a persistent DATA_DIR the disk is ephemeral (Render
free) and shops vanish on restart; the API then answers
shop_not_found with a re-provision hint and the admin can
re-create the SAME shop_id (POST /api/v1/shops with shop_id).
DATABASE_URL / SUPABASE_URL are recognised and reported in
/health, but no Postgres driver is bundled in the cloud image,
so they do NOT by themselves move storage: either attach a
persistent disk (recommended, zero code) or add a Postgres
driver + Store backend before relying on Supabase/Postgres.
Webhook secrets are stored only as SHA-256 hashes; the HMAC
signing key is that hash (receiver: key = SHA256(secret)).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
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


def log_event(event: str, **fields) -> None:
    """Structured JSON log line (no secrets/customer data)."""
    try:
        print(json.dumps({"ts": _iso(_now()), "event": event,
                          **fields}, ensure_ascii=False), flush=True)
    except Exception:
        pass


# ------------------------------------------------------------------ store
class Store:
    """SQLite ledger; one file in the relay data directory."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "api_v1.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file() and self.path.stat().st_size:
            # C11: corrupt store must fail LOUDLY with a backup,
            # never silently reset shops/keys/ledger to empty.
            try:
                probe = sqlite3.connect(self.path, timeout=10)
                try:
                    ok = probe.execute(
                        "PRAGMA integrity_check").fetchone()[0]
                finally:
                    probe.close()
            except Exception as exc:
                ok = f"error: {exc}"
            if ok != "ok":
                backup = self.path.with_name(
                    self.path.name + ".corrupt-"
                    + time.strftime("%Y%m%d%H%M%S"))
                try:
                    import shutil as _sh
                    _sh.copyfile(self.path, backup)
                except OSError:
                    backup = self.path
                log_event("store_corrupt", backup=str(backup))
                raise RuntimeError(
                    "QR Print store corrupt (integrity_check="
                    f"{ok}); backup kept at {backup}. Restore it "
                    "or move it aside deliberately — shops were "
                    "NOT silently wiped.")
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
            CREATE TABLE IF NOT EXISTS shops_registry(
              shop_id TEXT PRIMARY KEY, shop_name TEXT,
              token_hash TEXT, created_epoch REAL);
            CREATE TABLE IF NOT EXISTS webhook_outbox(
              event_id TEXT PRIMARY KEY, shop_id TEXT, event TEXT,
              order_id TEXT, url TEXT, signing_key TEXT,
              body TEXT, event_epoch REAL, status TEXT,
              attempts INTEGER DEFAULT 0,
              next_attempt_epoch REAL, created_epoch REAL,
              sent_epoch REAL, last_error TEXT,
              UNIQUE(shop_id, event, order_id));
            CREATE INDEX IF NOT EXISTS idx_outbox_due
              ON webhook_outbox(status, next_attempt_epoch);
            """)
            # Durability on a persistent disk + monotonic
            # settings_version floor (epoch milliseconds): even if
            # the DB is wiped and re-provisioned, the new
            # version is ahead of any version the desktop saw
            # before, so stale/default prices never overwrite.
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "UPDATE shop_api SET settings_version="
                "MAX(COALESCE(settings_version,0), ?)",
                (int(_now() * 1000),))
            # Hash any legacy plaintext webhook secret at rest.
            for row in db.execute(
                    "SELECT shop_id, webhook_secret FROM shop_api"
                    " WHERE webhook_secret IS NOT NULL").fetchall():
                secret = row["webhook_secret"]
                if secret and not secret.startswith("sha256:"):
                    db.execute(
                        "UPDATE shop_api SET webhook_secret=?"
                        " WHERE shop_id=?",
                        ("sha256:" + _hash(secret), row["shop_id"]))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    # ------------------------------------------------------------- shops
    def ensure_shop(self, shop_id: str) -> dict:
        with _lock, self._db() as db:
            row = db.execute("SELECT * FROM shop_api WHERE shop_id=?",
                             (shop_id,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO shop_api(shop_id, settings_json,"
                    " settings_version, created_epoch)"
                    " VALUES(?,?,?,?)",
                    (shop_id, json.dumps(DEFAULT_SETTINGS),
                     int(_now() * 1000), _now()))
                row = db.execute(
                    "SELECT * FROM shop_api WHERE shop_id=?",
                    (shop_id,)).fetchone()
            return dict(row)

    # ---------------------------------------------- shop registry
    # C11 single store of truth: registry lives in this SQLite
    # DB beside keys/settings/ledger (was shops.json split-brain).
    def registry_shops(self) -> dict:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM shops_registry").fetchall()
        return {r["shop_id"]: {"shop_name": r["shop_name"] or "",
                               "token_hash": r["token_hash"],
                               "created_epoch": r["created_epoch"]}
                for r in rows}

    def registry_put(self, shop_id: str, shop_name: str,
                     token_hash: str) -> None:
        with _lock, self._db() as db:
            db.execute(
                "INSERT INTO shops_registry VALUES(?,?,?,?)"
                " ON CONFLICT(shop_id) DO UPDATE SET"
                " shop_name=excluded.shop_name,"
                " token_hash=excluded.token_hash",
                (shop_id, shop_name, token_hash, _now()))
        self.ensure_shop(shop_id)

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
        # Whole read-modify-write under one lock: concurrent PUTs
        # can no longer lose each other's price updates.
        with _lock:
            return self._update_settings_locked(shop_id, patch)

    def _update_settings_locked(self, shop_id: str,
                                patch: dict) -> dict:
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
        webhook_unchanged = False
        with self._db() as db:
            self.ensure_shop(shop_id)
            if "webhook_url" in patch:
                url = _webhook_url(patch["webhook_url"])
                row = db.execute(
                    "SELECT webhook_url FROM shop_api"
                    " WHERE shop_id=?", (shop_id,)).fetchone()
                if url and row and row["webhook_url"] == url:
                    # C2: re-sending the SAME url (settings
                    # example does this) must NOT rotate the
                    # secret out from under the receiver.
                    webhook_unchanged = True
                else:
                    webhook_secret = (
                        "whsec_" + secrets.token_urlsafe(24)
                        if url else None)
                    db.execute(
                        "UPDATE shop_api SET webhook_url=?,"
                        " webhook_secret=? WHERE shop_id=?",
                        (url,
                         "sha256:" + _hash(webhook_secret)
                         if webhook_secret else None, shop_id))
            db.execute(
                "UPDATE shop_api SET settings_json=?,"
                " settings_version=MAX("
                "COALESCE(settings_version,0)+1, ?)"
                " WHERE shop_id=?",
                (json.dumps(current), int(_now() * 1000), shop_id))
        out = {"settings": current,
               "settings_version": self.settings_version(shop_id)}
        if webhook_secret:
            out["webhook_secret"] = webhook_secret  # shown once
            out["webhook_signature"] = (
                "X-QRPrint-Signature: sha256=HMAC-SHA256("
                "key=SHA256(webhook_secret) hex, body)")
        if webhook_unchanged:
            out["webhook_secret_unchanged"] = True
            out["webhook_note"] = (
                "webhook_url unchanged: existing webhook_secret "
                "kept. Send webhook_url only when it changes.")
        return out

    def webhook(self, shop_id: str) -> tuple[str, str] | None:
        """(url, signing_key) — signing_key is SHA256(secret)."""
        row = self.ensure_shop(shop_id)
        if row.get("webhook_url") and row.get("webhook_secret"):
            secret = row["webhook_secret"]
            key = (secret[len("sha256:"):]
                   if secret.startswith("sha256:")
                   else _hash(secret))
            return row["webhook_url"], key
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
        order, _transitioned = self.transition_order(
            shop_id, order_id, status, detail_patch)
        return order

    def transition_order(self, shop_id: str, order_id: str,
                         status: str,
                         detail_patch: dict | None = None
                         ) -> tuple[dict | None, bool]:
        """Atomic status transition. Returns (order, True) only
        for the ONE call that moves the order INTO a terminal
        status; that same DB transaction inserts the webhook
        outbox row (C10), so a crash/restart can neither lose
        the webhook nor fire it twice. Status only moves
        forward; terminal is sticky."""
        rank = {"pending": 0, "queued": 1, "printing": 2,
                "done": 3, "failed": 3, "cancelled": 3}
        with _lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM orders WHERE shop_id=? AND order_id=?",
                (shop_id, order_id)).fetchone()
            if row is None:
                return None, False
            current = _order_public(dict(row))
            if rank.get(status, 0) < rank.get(current["status"], 0) \
                    or (current["status"] in ("done", "failed",
                                              "cancelled")
                        and status != current["status"]) \
                    or status == current["status"]:
                return current, False
            patch = dict(detail_patch or {})
            if current.get("price_taka") is not None:
                patch.pop("price_taka", None)
            detail = {**current["detail"], **patch}
            db.execute(
                "UPDATE orders SET status=?, detail_json=?,"
                " price_taka=COALESCE(price_taka, ?),"
                " updated_epoch=? WHERE shop_id=? AND order_id=?"
                " AND status=?",
                (status, json.dumps(detail, ensure_ascii=False),
                 detail.get("price_taka"), _now(), shop_id,
                 order_id, current["status"]))
            row = db.execute(
                "SELECT * FROM orders WHERE shop_id=? AND order_id=?",
                (shop_id, order_id)).fetchone()
            order = _order_public(dict(row))
            transitioned = status in ("done", "failed", "cancelled")
            if transitioned:
                self._enqueue_webhook_locked(
                    db, shop_id, f"print.{status}", order)
            return order, transitioned

    def _enqueue_webhook_locked(self, db, shop_id: str, event: str,
                                order: dict) -> str | None:
        """Insert outbox row inside caller's transaction.
        UNIQUE(shop,event,order) makes re-enqueue a no-op."""
        row = db.execute(
            "SELECT webhook_url, webhook_secret FROM shop_api"
            " WHERE shop_id=?", (shop_id,)).fetchone()
        if not row or not row["webhook_url"] \
                or not row["webhook_secret"]:
            return None
        secret = row["webhook_secret"]
        key = (secret[len("sha256:"):]
               if secret.startswith("sha256:") else _hash(secret))
        event_id = "evt_" + uuid.uuid4().hex
        now = _now()
        body = json.dumps({
            "event": event, "event_id": event_id,
            "shop_id": shop_id,
            "order": {k: order.get(k) for k in (
                "order_id", "kind", "status", "count", "pages",
                "copies", "ai_used", "price_taka", "created_at",
                "updated_at")},
            "timestamp": int(now), "sent_at": _iso(now)},
            ensure_ascii=False)
        cur = db.execute(
            "INSERT OR IGNORE INTO webhook_outbox VALUES"
            "(?,?,?,?,?,?,?,?,?,0,?,?,NULL,NULL)",
            (event_id, shop_id, event, order["order_id"],
             row["webhook_url"], key, body, now, "pending",
             now, now))
        return event_id if cur.rowcount == 1 else None

    def enqueue_webhook(self, shop_id: str, event: str,
                        order: dict) -> str | None:
        with _lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._enqueue_webhook_locked(
                db, shop_id, event, order)

    def outbox_pending(self) -> int:
        with self._db() as db:
            return db.execute(
                "SELECT COUNT(*) c FROM webhook_outbox"
                " WHERE status='pending'").fetchone()["c"]

    def _day_bounds(self, date: str) -> tuple[float, float]:
        start = datetime.strptime(date, "%Y-%m-%d").replace(
            tzinfo=DHAKA).timestamp()
        return start, start + 86400

    def orders(self, shop_id: str, date: str | None = None,
               limit: int = 100, offset: int = 0) -> list[dict]:
        return self.orders_page(shop_id, date, limit,
                                offset)["orders"]

    def orders_page(self, shop_id: str, date: str | None = None,
                    limit: int = 100, offset: int = 0) -> dict:
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        where, args = "shop_id=?", [shop_id]
        if date:
            lo, hi = self._day_bounds(date)
            where += " AND created_epoch>=? AND created_epoch<?"
            args += [lo, hi]
        with self._db() as db:
            total = db.execute(
                f"SELECT COUNT(*) c FROM orders WHERE {where}",
                args).fetchone()["c"]
            rows = db.execute(
                f"SELECT * FROM orders WHERE {where}"
                " ORDER BY created_epoch DESC LIMIT ? OFFSET ?",
                [*args, limit, offset]).fetchall()
        return {"orders": [_order_public(dict(r)) for r in rows],
                "total": total, "limit": limit, "offset": offset,
                "truncated": total > offset + len(rows)}

    def summary(self, shop_id: str, date: str | None = None) -> dict:
        # Aggregated in SQL over the WHOLE day — a busy day can
        # no longer under-report income past a 500-row cut.
        date = date or _today_dhaka()
        lo, hi = self._day_bounds(date)
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM orders WHERE shop_id=?"
                " AND created_epoch>=? AND created_epoch<?",
                (shop_id, lo, hi)).fetchall()
        todays = [_order_public(dict(r)) for r in rows]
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


def _allow_local_webhook() -> bool:
    # Dev/test only: allows http://127.0.0.1 webhooks. Never set
    # this on the public cloud relay (SSRF into localhost).
    return os.environ.get("QRPRINT_ALLOW_LOCAL_WEBHOOK") == "1"


def _host_is_public(host: str) -> bool:
    """Every resolved address must be a public IP (SSRF guard:
    blocks private/loopback/link-local/reserved/metadata)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except Exception:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified or not ip.is_global):
            return False
    return True


def _webhook_url(value) -> str | None:
    if value in (None, ""):
        return None
    url = str(value).strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if len(url) > 500:
        raise ValueError("webhook_url too long")
    if not host or parsed.username or parsed.password:
        raise ValueError("webhook_url host not allowed")
    if host in ("metadata.google.internal", "metadata"):
        raise ValueError("webhook_url host not allowed")
    local = host in ("localhost", "127.0.0.1", "::1")
    if local and _allow_local_webhook():
        if parsed.scheme not in ("http", "https"):
            raise ValueError("webhook_url must be https")
        return url
    if parsed.scheme != "https":
        raise ValueError("webhook_url must be https")
    if parsed.port not in (None, 443):
        raise ValueError("webhook_url port not allowed")
    if not _host_is_public(host):
        raise ValueError(
            "webhook_url host not allowed (private/unresolvable)")
    return url


def rate_ok(key: str, limit: int = 300, window: int = 600) -> bool:
    now = _now()
    with _lock:
        if len(_rate) > 1000:  # S9: dict must not leak forever
            for k in [k for k, v in _rate.items()
                      if not v or now - v[-1] > 3600]:
                _rate.pop(k, None)
        hits = [t for t in _rate.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rate[key] = hits
            return False
        hits.append(now)
        _rate[key] = hits
        return True


# ---------------------------------------------------------------- webhook
def sign(signing_key: str, body: bytes) -> str:
    """signing_key = SHA256(webhook_secret) hex (hash at rest)."""
    return "sha256=" + hmac.new(signing_key.encode(), body,
                                hashlib.sha256).hexdigest()


def sign_with_secret(secret: str, body: bytes) -> str:
    """Receiver-side helper: verify with the shown-once secret."""
    return sign(_hash(secret), body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect could bounce into a private IP


WEBHOOK_MAX_ATTEMPTS = int(os.environ.get(
    "QRPRINT_WEBHOOK_MAX_ATTEMPTS", 8))


def drain_webhook_outbox(store: Store, force: bool = False) -> int:
    """Send due outbox rows. Each attempt re-validates the URL
    (DNS-rebinding), never follows redirects (SSRF bounce), and
    signs the stored body — event_id + timestamp are inside the
    signed body and mirrored in headers for replay checks.
    Returns how many were delivered. Safe to call repeatedly /
    after a restart: pending rows survive in SQLite."""
    now = _now()
    with store._db() as db:
        rows = db.execute(
            "SELECT * FROM webhook_outbox WHERE"
            " (status='pending' AND (? OR next_attempt_epoch<=?))"
            " OR (status='sending' AND next_attempt_epoch<?)"
            " ORDER BY created_epoch LIMIT 50",
            (1 if force else 0, now, now - 120)).fetchall()
    sent = 0
    opener = urllib.request.build_opener(_NoRedirect)
    for row in rows:
        # Atomic claim: two drainers (thread + restart/manual)
        # can never send the same event twice.
        with _lock, store._db() as db:
            cur = db.execute(
                "UPDATE webhook_outbox SET status='sending',"
                " next_attempt_epoch=? WHERE event_id=?"
                " AND (status='pending'"
                " OR (status='sending'"
                " AND next_attempt_epoch<?))",
                (_now(), row["event_id"], _now() - 120))
            if cur.rowcount != 1:
                continue
        body = row["body"].encode()
        error = None
        try:
            _webhook_url(row["url"])  # revalidate at send time
        except ValueError as exc:
            error = f"url rejected: {exc}"
        if error is None:
            req = urllib.request.Request(
                row["url"], data=body, method="POST", headers={
                    "Content-Type": "application/json",
                    "X-QRPrint-Event": row["event"],
                    "X-QRPrint-Event-Id": row["event_id"],
                    "X-QRPrint-Timestamp":
                        str(int(row["event_epoch"])),
                    "X-QRPrint-Signature":
                        sign(row["signing_key"], body)})
            try:
                with opener.open(req, timeout=10) as resp:
                    if not (200 <= resp.status < 300):
                        error = f"http {resp.status}"
            except Exception as exc:  # retry with backoff below
                error = type(exc).__name__
        attempts = int(row["attempts"] or 0) + 1
        with _lock, store._db() as db:
            if error is None:
                db.execute(
                    "UPDATE webhook_outbox SET status='sent',"
                    " attempts=?, sent_epoch=?, last_error=NULL"
                    " WHERE event_id=?",
                    (attempts, _now(), row["event_id"]))
                sent += 1
                log_event("webhook_sent", webhook_event=row["event"],
                          event_id=row["event_id"],
                          attempts=attempts)
            elif attempts >= WEBHOOK_MAX_ATTEMPTS:
                db.execute(
                    "UPDATE webhook_outbox SET status='failed',"
                    " attempts=?, last_error=? WHERE event_id=?",
                    (attempts, error, row["event_id"]))
                log_event("webhook_failed", webhook_event=row["event"],
                          event_id=row["event_id"],
                          attempts=attempts, error=error)
            else:
                backoff = min(3600, 5 * (2 ** attempts))
                if os.environ.get("QRPRINT_WEBHOOK_FAST"):
                    backoff = 0
                db.execute(
                    "UPDATE webhook_outbox SET status='pending',"
                    " attempts=?, next_attempt_epoch=?,"
                    " last_error=? WHERE event_id=?",
                    (attempts, _now() + backoff, error,
                     row["event_id"]))
    return sent


def deliver_webhook(store: Store, shop_id: str, event: str,
                    order: dict) -> None:
    """Enqueue (durable outbox) + drain in a thread. The row is
    already inserted atomically by transition_order on the
    normal path; enqueue here is an idempotent no-op then."""
    store.enqueue_webhook(shop_id, event, order)
    threading.Thread(target=drain_webhook_outbox, args=(store,),
                     daemon=True, name="qrprint-webhook").start()


_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def parse_page_range(text: str, total: int) -> list[int]:
    """'1-3,5' (Bangla digits ok) -> 0-based [0,1,2,4].
    Empty = all pages. Raises ValueError (Bangla) if invalid."""
    text = (text or "").translate(_BN_DIGITS).strip()
    if not text:
        return list(range(total))
    pages: list[int] = []
    for part in text.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b > total or a > b:
                raise ValueError(
                    f"পৃষ্ঠার range ঠিক নয়। মোট {total} পৃষ্ঠা আছে।")
            pages.extend(range(a - 1, b))
        elif part.isdigit():
            n = int(part)
            if n < 1 or n > total:
                raise ValueError(
                    f"পৃষ্ঠার range ঠিক নয়। মোট {total} পৃষ্ঠা আছে।")
            pages.append(n - 1)
        else:
            raise ValueError("পৃষ্ঠা লিখুন এভাবে: 1-3,5 (ফাঁকা = সব)")
    seen, out = set(), []
    for p in pages:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


# ------------------------------------------------------------------- HTTP
class ApiV1:
    """Wired into cloud_relay.Handler; relay passes shop registry."""

    def __init__(self, store: Store, load_shops, register_shop):
        self.store = store
        self.load_shops = load_shops
        self.register_shop = register_shop
        # C10: deliver webhooks left pending by a restart.
        try:
            if store.outbox_pending():
                threading.Thread(
                    target=drain_webhook_outbox, args=(store,),
                    daemon=True, name="qrprint-webhook").start()
        except Exception:
            pass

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
        # PUBLIC_BASE_URL wins: Host header is client-controlled
        # and must not mint customer/print links to a fake host.
        public = os.environ.get("PUBLIC_BASE_URL", "").strip()
        if public:
            parsed = urlparse(public)
            if parsed.scheme in ("https", "http") and parsed.netloc \
                    and not parsed.username:
                return f"{parsed.scheme}://{parsed.netloc}"
        # Only trust X-Forwarded-Proto behind a configured
        # trusted proxy (relay sets TRUSTED_PROXY_COUNT).
        trusted = getattr(handler, "trusted_proxies", None)
        if trusted and trusted() > 0:
            proto = handler.headers.get(
                "X-Forwarded-Proto", "https").split(",")[0].strip()
            if proto not in ("http", "https"):
                proto = "https"
        else:
            proto = "https"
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
            # Auto re-provision: after an ephemeral-disk restart
            # FormPilot re-creates the SAME shop_id (admin only)
            # instead of orphaning the customer QR/link.
            want_id = str(data.get("shop_id") or "").strip()
            if want_id:
                if not re.fullmatch(r"[\w-]{3,64}", want_id):
                    raise ValueError("shop_id invalid")
                if want_id in self.load_shops() \
                        and not data.get("force_rotate"):
                    return handler.send_json(
                        {"error": "shop already exists",
                         "code": "shop_exists"}, 409)
            try:
                created = self.register_shop(name, want_id or None)
            except TypeError:  # older relay callback signature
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
            return handler.send_json({
                "error": "দোকান পাওয়া যায়নি",
                "code": "shop_not_found",
                "reprovision_hint": "cloud restart-এ দোকান মুছে "
                "গিয়ে থাকতে পারে। Admin token দিয়ে POST "
                "/api/v1/shops-এ একই shop_id দিয়ে আবার তৈরি "
                "করুন (auto re-provision), অথবা DATA_DIR-এ "
                "persistent disk বসান।"}, 404)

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
            offset = int((query.get("offset") or ["0"])[0])
            page = store.orders_page(shop_id, date, limit, offset)
            return handler.send_json({"shop_id": shop_id, **page})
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
                     preview_meta: dict | None,
                     ai_verified: bool = False) -> dict:
        """Ledger detail with price SNAPSHOT. Photo price comes
        from the preview result (price the customer saw); current
        settings are only a fallback. AI +2 is charged only when
        verified: preview result says ai_edit, or the relay
        confirmed a done AI-approval job (ai_verified) — a bare
        ai_request_id claim from the customer charges nothing.
        Doc price honours page_range. Raises ValueError on a bad
        range/copies so the relay can reject BEFORE queueing."""
        settings = self.store.settings(shop_id)
        detail: dict = {
            "source": "cloud",
            "settings_version_snapshot":
                self.store.settings_version(shop_id),
            "rates_snapshot": {
                "prices_taka": dict(settings["prices_taka"]),
                "doc_bw_price_taka": settings["doc_bw_price_taka"],
                "doc_colour_price_taka":
                    settings["doc_colour_price_taka"],
                "ai_edit_price_taka":
                    settings["ai_edit_price_taka"]}}
        result = (preview_meta or {}).get("result") or {}
        if kind == "print":
            count = int(result.get("count") or payload.get("count") or 0)
            ai_used = bool(result.get("ai_edit") or ai_verified)
            snap_photo = result.get("photo_price_taka")
            if snap_photo is None and result.get("price_taka") \
                    is not None and not result.get("ai_edit"):
                snap_photo = result.get("price_taka")
            photo = (snap_photo if snap_photo is not None
                     else settings["prices_taka"].get(str(count)))
            snap_ai = result.get("ai_price_taka")
            ai_price = ((snap_ai if snap_ai else
                         settings["ai_edit_price_taka"])
                        if ai_used else 0)
            detail.update({
                "count": count, "ai_used": ai_used,
                "ai_claim_unverified": bool(
                    payload.get("ai_request_id") and not ai_used),
                "preset": result.get("preset"),
                "background": result.get("background"),
                "photo_price_taka": photo, "sheets": 1,
                "ai_price_taka": ai_price,
                "price_taka": (photo + ai_price)
                if photo is not None else result.get("price_taka")})
        else:  # doc/print
            total_pages = int(result.get("pages") or 0)
            try:
                copies = int(payload.get("copies") or 1)
            except (TypeError, ValueError):
                raise ValueError("কপি ঠিকমতো দিন।") from None
            if copies < 1 or copies > 50:
                raise ValueError("কপি ১ থেকে ৫০-এর মধ্যে দিন।")
            colour = bool(payload.get("colour"))
            # Rates snapshot from doc preview if present.
            snap_rate = (result.get("colour_rate_taka") if colour
                         else result.get("bw_rate_taka"))
            rate = (snap_rate if snap_rate is not None else
                    settings["doc_colour_price_taka"] if colour
                    else settings["doc_bw_price_taka"])
            selected = parse_page_range(
                str(payload.get("page_range") or ""), total_pages) \
                if total_pages else []
            pages = len(selected) if total_pages else 0
            detail.update({
                "pages": pages, "total_pages": total_pages,
                "page_range": payload.get("page_range") or "সব",
                "selected_pages": [p + 1 for p in selected],
                "copies": copies, "colour": colour,
                "count": pages * copies,
                "sheets": pages * copies,
                "rate_taka": rate,
                "filename": result.get("filename"),
                "price_taka": pages * copies * rate if pages else None})
        return detail

    def on_order_status(self, shop_id: str, order_id: str,
                        status: str, detail_patch=None) -> dict | None:
        # Atomic transition + outbox insert in one transaction;
        # deliver_webhook only drains (idempotent enqueue).
        order, transitioned = self.store.transition_order(
            shop_id, order_id, status, detail_patch)
        if order and transitioned:
            deliver_webhook(self.store, shop_id,
                            f"print.{status}", order)
        return order

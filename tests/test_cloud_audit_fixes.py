#!/usr/bin/env python3
"""Cloud/API audit-fix tests (2026-12-31): persistent store +
re-provision, job claim/lease + idempotency, print quota
(unlocked, quota only), XFF trust, PIN lockout + no-PIN LAN
deny, webhook SSRF + secret hash at rest, ledger page-range /
AI verification / price snapshot, preview pixel cap, AI
offline fast-fail, settings_version monotonic, Dockerfile /
render.yaml. Localhost only, no real key/network.
Run: .venv/bin/python tests/test_cloud_audit_fixes.py"""
import base64
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
FAIL = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        FAIL.append(name)


def http(method, url, payload=None, headers=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main():
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp + "/cloud"
    os.environ["CLOUD_ADMIN_TOKEN"] = "admin-test"
    os.environ.pop("QRPRINT_ALLOW_LOCAL_WEBHOOK", None)
    import api_v1
    import cloud_relay
    import server as srv

    # ---------- X-Forwarded-For trust ----------
    def fake_handler(xff, direct="9.9.9.9"):
        h = cloud_relay.Handler.__new__(cloud_relay.Handler)
        h.headers = {"X-Forwarded-For": xff}
        h.client_address = (direct, 1234)
        return h
    os.environ["TRUSTED_PROXY_COUNT"] = "0"
    check("xff ignored when no trusted proxy",
          fake_handler("1.2.3.4").ip() == "9.9.9.9")
    os.environ["TRUSTED_PROXY_COUNT"] = "1"
    check("xff spoofed prefix ignored (1 trusted proxy)",
          fake_handler("6.6.6.6, 1.2.3.4").ip() == "1.2.3.4")
    os.environ["TRUSTED_PROXY_COUNT"] = "2"
    check("xff two trusted proxies",
          fake_handler("6.6.6.6, 1.2.3.4, 5.5.5.5").ip() == "1.2.3.4")
    os.environ["TRUSTED_PROXY_COUNT"] = "1"

    # ---------- webhook SSRF + secret hash at rest ----------
    for bad in ("https://127.0.0.1/hook", "https://10.0.0.5/hook",
                "https://192.168.1.1/hook", "https://[::1]/hook",
                "https://169.254.169.254/latest",
                "https://metadata.google.internal/",
                "http://8.8.8.8/hook", "https://8.8.8.8:8443/hook",
                "https://user:pass@8.8.8.8/hook"):
        try:
            api_v1._webhook_url(bad)
            check(f"webhook SSRF blocked {bad}", False)
        except ValueError:
            check(f"webhook SSRF blocked {bad}", True)
    check("webhook public https allowed",
          api_v1._webhook_url("https://8.8.8.8/hook")
          == "https://8.8.8.8/hook")
    store = api_v1.Store(Path(tmp) / "store1")
    out = store.update_settings(
        "shop-x", {"webhook_url": "https://8.8.8.8/hook"})
    secret = out["webhook_secret"]
    with store._db() as db:
        row = db.execute("SELECT webhook_secret FROM shop_api"
                         " WHERE shop_id='shop-x'").fetchone()
    check("webhook secret hashed at rest",
          row["webhook_secret"].startswith("sha256:")
          and secret not in row["webhook_secret"])
    url, key = store.webhook("shop-x")
    check("webhook signing key = SHA256(secret)",
          api_v1.sign(key, b"body")
          == api_v1.sign_with_secret(secret, b"body"))

    # ---------- ledger: page-range, AI verify, snapshot ----------
    api = api_v1.ApiV1(store, lambda: {}, lambda n: {})
    store.update_settings("shop-x", {"doc_bw_price_taka": 6,
                                     "prices_taka": {"8": 99}})
    doc_meta = {"result": {"pages": 5, "filename": "a.pdf",
                           "bw_rate_taka": 5,
                           "colour_rate_taka": 20}}
    d = api.order_detail("shop-x", "doc/print",
                         {"copies": 2, "colour": False,
                          "page_range": "1-2,৪"}, doc_meta)
    check("ledger page-range + snapshot rate (3p x2 x5=30)",
          d["pages"] == 3 and d["total_pages"] == 5
          and d["price_taka"] == 30, str(d))
    try:
        api.order_detail("shop-x", "doc/print",
                         {"copies": 1, "page_range": "9-10"}, doc_meta)
        check("ledger bad page-range rejected", False)
    except ValueError:
        check("ledger bad page-range rejected", True)
    prev_meta = {"result": {"count": 8, "ai_edit": False,
                            "photo_price_taka": 45,
                            "ai_price_taka": 0, "price_taka": 45}}
    d = api.order_detail("shop-x", "print",
                         {"ai_request_id": "ai-fake"}, prev_meta)
    check("ledger unverified AI not charged, snapshot price wins",
          d["ai_used"] is False and d["price_taka"] == 45
          and d["ai_claim_unverified"] is True, str(d))
    d = api.order_detail("shop-x", "print",
                         {"ai_request_id": "ai-real"}, prev_meta,
                         ai_verified=True)
    check("ledger verified AI +2 charged",
          d["ai_used"] is True and d["price_taka"] == 47, str(d))

    # ---------- settings_version monotonic + persistence ----------
    v1 = store.settings_version("shop-x")
    store.update_settings("shop-x", {"doc_bw_price_taka": 7})
    v2 = store.settings_version("shop-x")
    check("settings_version increases", v2 > v1, f"{v1}->{v2}")
    key1 = store.set_api_key("shop-x")
    store.record_order("shop-x", "photo", "ord-1",
                       {"count": 8, "price_taka": 47})
    # simulate restart: new Store on same persistent dir
    store2 = api_v1.Store(Path(tmp) / "store1")
    check("persistent store: key/settings/ledger survive restart",
          store2.shop_for_key(key1) == "shop-x"
          and store2.settings("shop-x")["doc_bw_price_taka"] == 7
          and store2.get_order("shop-x", "ord-1")["price_taka"] == 47
          and store2.settings_version("shop-x") >= v2)
    time.sleep(0.02)
    store3 = api_v1.Store(Path(tmp) / "store-wiped")
    check("settings_version monotonic after wipe/re-provision",
          store3.settings_version("shop-x") > v2)

    # webhook exactly once on duplicate terminal status
    sent = []
    orig = api_v1.deliver_webhook
    api_v1.deliver_webhook = lambda *a: sent.append(a)
    try:
        api2 = api_v1.ApiV1(store2, lambda: {}, lambda n: {})
        api2.on_order_status("shop-x", "ord-1", "done")
        api2.on_order_status("shop-x", "ord-1", "done")
        api2.on_order_status("shop-x", "ord-1", "failed")
    finally:
        api_v1.deliver_webhook = orig
    check("terminal webhook exactly once, status sticky",
          len(sent) == 1
          and store2.get_order("shop-x", "ord-1")["status"] == "done")

    # ---------- PIN lockout + no-PIN LAN deny ----------
    import ai_security as aisec
    srv._pin_fail_limiter = aisec.RateLimiter()
    for _ in range(srv.PIN_MAX_FAILS):
        srv._pin_fail_limiter.record("192.168.1.50")
    check("pin lockout after repeated wrong PINs",
          srv.pin_locked("192.168.1.50") is True
          and srv.pin_locked("127.0.0.1") is False)
    os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
    def srv_handler(ip):
        h = srv.Handler.__new__(srv.Handler)
        h.headers = {}
        h.client_address = (ip, 1234)
        return h
    check("no PIN: LAN queue denied, loopback allowed",
          srv_handler("192.168.1.50").shop_authorized() is False
          and srv_handler("127.0.0.1").shop_authorized() is True)
    os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
    h = srv_handler("192.168.1.50")
    h.headers = {"X-Shop-Pin": "2468"}
    check("locked IP refused even with correct PIN",
          h.shop_authorized() is False)

    # ---------- preview pixel cap ----------
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (6000, 4000), (200, 180, 160)).save(buf, "JPEG")
    big = "data:image/jpeg;base64," + base64.b64encode(
        buf.getvalue()).decode()
    try:
        cloud_relay.store_upload("shop-x", {"image": big})
        check("cloud pixel cap blocks 24MP", False)
    except ValueError:
        check("cloud pixel cap blocks 24MP", True)

    # ---------- integration: relay ----------
    cloud = ThreadingHTTPServer(("127.0.0.1", 18791),
                                cloud_relay.Handler)
    threading.Thread(target=cloud.serve_forever, daemon=True).start()
    C = "http://127.0.0.1:18791"
    admin = {"X-Admin-Token": "admin-test"}
    try:
        code, health = http("GET", C + "/health")
        check("health reports storage",
              code == 200 and health["storage"]["data_dir_env_set"])
        # re-provision same shop_id
        code, shop = http("POST", C + "/api/v1/shops",
                          {"shop_name": "Audit Studio",
                           "shop_id": "shop-audit1"}, admin)
        check("create shop with chosen id (re-provision)",
              code == 201 and shop["shop_id"] == "shop-audit1",
              str(shop)[:120])
        code, _ = http("POST", C + "/api/v1/shops",
                       {"shop_name": "Again",
                        "shop_id": "shop-audit1"}, admin)
        check("duplicate shop_id 409 without force", code == 409)
        code, missing = http("GET", C + "/s/shop-gone/api/options")
        check("shop_not_found carries re-provision hint",
              code == 404 and missing.get("code") == "shop_not_found"
              and "reprovision_hint" in missing)
        sid, pair = shop["shop_id"], shop["pairing_token"]
        agent = {"Authorization": f"Bearer {pair}", "X-Shop-Id": sid}

        # claim/lease: building job invisible, queued claimed once
        building = cloud_relay.create_job(
            sid, "preview", {}, status="building")
        queued = cloud_relay.create_job(sid, "print",
                                        {"preview_id": "pv-x"})
        claimed = cloud_relay.claim_jobs(sid)
        check("claim: building hidden, queued claimed with token",
              [j["job_id"] for j in claimed] == [queued["job_id"]]
              and claimed[0]["claim_token"]
              and claimed[0]["attempts"] == 1)
        check("claim: second poll gets nothing (lease held)",
              cloud_relay.claim_jobs(sid) == [])
        cloud_relay.update_job(
            sid, queued["job_id"],
            lease_expires_epoch=time.time() - 1)
        reclaimed = cloud_relay.claim_jobs(sid)
        check("claim: lease expiry reclaims (crash recovery)",
              len(reclaimed) == 1
              and reclaimed[0]["attempts"] == 2
              and reclaimed[0]["claim_token"]
              != claimed[0]["claim_token"])
        code, _ = http(
            "POST", f"{C}/api/agent/jobs/{queued['job_id']}/result",
            {"result": {"order_id": "o1"}, "error": None,
             "claim_token": claimed[0]["claim_token"]}, agent)
        check("stale claim result rejected 409", code == 409)
        code, _ = http(
            "POST", f"{C}/api/agent/jobs/{queued['job_id']}/result",
            {"result": {"order_id": "o1"}, "error": None,
             "claim_token": reclaimed[0]["claim_token"]}, agent)
        check("current claim result accepted", code == 200)
        code, dup = http(
            "POST", f"{C}/api/agent/jobs/{queued['job_id']}/result",
            {"result": {"order_id": "o2"}, "error": None}, agent)
        check("duplicate result idempotent",
              code == 200 and dup.get("duplicate") is True)
        cloud_relay.update_job(sid, building["job_id"],
                               status="failed", error="test")

        # AI offline fast-fail (no agent poll for this shop yet:
        # use a fresh shop so _agent_seen is empty)
        code, shop2 = http("POST", C + "/api/shops/register",
                           {"shop_name": "Offline Studio"}, admin)
        sid2 = shop2["shop_id"]
        img_buf = io.BytesIO()
        Image.new("RGB", (600, 750), (180, 160, 140)).save(
            img_buf, "JPEG")
        img = "data:image/jpeg;base64," + base64.b64encode(
            img_buf.getvalue()).decode()
        t0 = time.time()
        code, ai = http("POST", f"{C}/s/{sid2}/api/ai-request",
                        {"image": img, "preset": "passport_shop",
                         "background": "white", "count": 4})
        check("AI offline fails fast (no 55s pending)",
              code == 503 and ai.get("status") == "failed"
              and time.time() - t0 < 10, str(ai))
        code, st = http(
            "GET", f"{C}/s/{sid2}/api/ai-request/{ai['request_id']}")
        check("AI status reports failed, not pending",
              code == 200 and st["status"] == "failed", str(st))

        # print unlocked + dedupe + quota (agent offline: 202)
        code, prev = http("POST", f"{C}/s/{sid2}/api/preview",
                          {"image": img, "preset": "passport_shop",
                           "background": "white", "count": 4})
        check("cloud preview ok", code == 200
              and prev.get("preview_id"), str(prev)[:120])
        code, p1 = http("POST", f"{C}/s/{sid2}/api/print",
                        {"preview_id": prev["preview_id"]})
        check("print unlocked while offline -> queued 202",
              code == 202 and p1["status"] == "queued", str(p1))
        code, p2 = http("POST", f"{C}/s/{sid2}/api/print",
                        {"preview_id": prev["preview_id"]})
        check("double print deduped (same order)",
              code == 202 and p2.get("duplicate") is True
              and p2["order_id"] == p1["order_id"], str(p2))
        orders = cloud_relay.api().store.orders(sid2)
        check("ledger exactly one row for deduped print",
              len(orders) == 1 and orders[0]["price_taka"] == 20,
              str(orders)[:160])
        # quota: 1 print/IP already used; cap at 1 -> next 429
        old_quota = cloud_relay.PRINT_QUOTA_IP
        cloud_relay.PRINT_QUOTA_IP = 1
        try:
            code, prev2 = http("POST", f"{C}/s/{sid2}/api/preview",
                               {"image": img,
                                "preset": "passport_shop",
                                "background": "light_blue",
                                "count": 4})
            code, p3 = http("POST", f"{C}/s/{sid2}/api/print",
                            {"preview_id": prev2["preview_id"]})
            check("print quota per shop+IP enforced (429)",
                  code == 429, str(p3))
        finally:
            cloud_relay.PRINT_QUOTA_IP = old_quota
    finally:
        cloud.shutdown()

    # ---------- Dockerfile / render.yaml ----------
    docker = (BASE / "Dockerfile").read_text()
    check("Dockerfile copies all cloud modules + deps",
          all(x in docker for x in
              ("api_v1.py", "sheet_engine.py", "doc_print.py",
               "requirements-cloud.txt", "DATA_DIR=/data")))
    render = (BASE / "render.yaml").read_text()
    check("render.yaml has no OPENAI_API_KEY env, has DATA_DIR",
          "- key: OPENAI_API_KEY" not in render
          and "- key: DATA_DIR" in render
          and "TRUSTED_PROXY_COUNT" in render)

    print("FAILURES:", FAIL if FAIL else "none")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

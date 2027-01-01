#!/usr/bin/env python3
"""DEEP-AUDIT cloud/customer tests: C1-C13, S3/S5/S9/S10, P2,
Sprint-4 customer UI. Localhost + temp dirs only, no real
key/network. Run: python3 tests/test_deep_cloud.py"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
FAIL = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        FAIL.append(name)


def http(method, url, payload=None, headers=None, raw=False):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json",
                 **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read()
            return resp.status, (body if raw else
                                 json.loads(body.decode())), \
                dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, (body if raw else
                              json.loads(body.decode())), \
                dict(exc.headers)
        except Exception:
            return exc.code, {}, dict(exc.headers)


def main():
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp + "/cloud"
    os.environ["CLOUD_ADMIN_TOKEN"] = "admin-test"
    os.environ["QRPRINT_ALLOW_LOCAL_WEBHOOK"] = "1"
    os.environ["QRPRINT_WEBHOOK_FAST"] = "1"
    os.environ["TRUSTED_PROXY_COUNT"] = "0"
    import api_v1
    import cloud_relay
    import cloud_sync
    import server as srv

    html = (BASE / "static/index.html").read_text(encoding="utf-8")
    api_md = (BASE / "API.md").read_text(encoding="utf-8")

    # ---------- C1/C5/C12/C13 + Sprint 4 static UI ----------
    check("C1 renderAiStep single source, both orders",
          html.count("renderAiStep()") >= 3
          and "renderAiStep();  // C1 both orders" in html)
    check("C5 generation guard discards stale preview",
          "previewGen" in html and "__stale__" in html)
    check("C12 slider translate before scale",
          "translateY(${(o - frameOffset)" in html
          and "scale(${z / frameZoom})" in html)
    check("C13 options preserve + 30s poll",
          "keepPreset" in html
          and "setInterval(fetchOptions, 30000)" in html)
    check("Sprint4 success not red",
          "#docMsg.ok,#idMsg.ok" in html
          and "#msg.err,#docMsg,#idMsg{color" not in html)
    check("Sprint4 stale preview cleared",
          'removeAttribute("src")' in html)
    check("Sprint4 step renumber + sliders hidden + chips",
          "renumberSteps" in html and 'id="sliderBox"' in html
          and "pickGrid" in html)
    check("Sprint4 sticky total+print, selected, file button",
          'id="stickyBar"' in html and "flowBtn.selected" in html
          and "ফাইল বাছুন" in html and "সামনের ছবি বাছুন" in html)
    check("Sprint4 page range text input, logo, aria-live",
          'inputmode="text"' in html and 'class="logo"' in html
          and html.count("aria-live") >= 5
          and ":focus-visible" in html)
    check("Sprint4 emoji removed + Bengali glossary",
          "✅" not in html and "⚠️" not in html
          and "পেছনের রঙ বাছুন" in html
          and "AI এডিট (ঐচ্ছিক)" in html)
    check("C3 resume after reload in client",
          "lastOrder" in html)

    # ---------- C2 webhook doc + test vector ----------
    m = re.search(r"webhook_secret: `(whsec_[^`]+)`.*?raw body: "
                  r"`([^`]+)`.*?X-QRPrint-Signature: "
                  r"`(sha256=[0-9a-f]+)`", api_md, re.S)
    ok = False
    if m:
        secret, body, sig = m.groups()
        key = hashlib.sha256(secret.encode()).hexdigest()
        expect = "sha256=" + hmac.new(
            key.encode(), body.encode(), hashlib.sha256).hexdigest()
        ok = hmac.compare_digest(expect, sig)
    check("C2 API.md signature = key=SHA256(secret), vector ok",
          ok and "NOT\nthe raw secret" in api_md
          and "ONLY when it changes" in api_md)

    # ---------- relay HTTP fixture ----------
    cloud_relay.DATA = Path(tmp) / "cloud"
    cloud_relay._store_cache.clear()
    cloud_relay._api = None
    server = cloud_relay.RelayServer(("127.0.0.1", 0),
                                     cloud_relay.Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever,
                     daemon=True).start()
    C = f"http://127.0.0.1:{port}"
    code, shop, _ = http("POST", C + "/api/v1/shops",
                         {"shop_name": "Deep Test"},
                         {"X-Admin-Token": "admin-test"})
    sid = shop["shop_id"]
    agent = {"Authorization": "Bearer " + shop["pairing_token"],
             "X-Shop-Id": sid}
    auth = {"Authorization": "Bearer " + shop["api_key"]}

    code, health, hdrs = http("GET", C + "/health")
    check("P2 health leaks no data_dir, privacy headers",
          code == 200 and '"data_dir":' not in json.dumps(health)
          and hdrs.get("Referrer-Policy") == "no-referrer"
          and "Content-Security-Policy" in hdrs, str(health))
    code, page, hdrs = http("GET", f"{C}/s/{sid}/", raw=True)
    check("P2 customer page CSP + no-referrer",
          code == 200 and b"stickyBar" in page
          and "frame-ancestors" in hdrs.get(
              "Content-Security-Policy", ""))

    # C13 ai availability truth
    code, opts, _ = http("GET", f"{C}/s/{sid}/api/options")
    check("C13 ai unavailable when desktop offline",
          opts["ai_edit_available"] is False
          and opts["shop_online"] is False, str(opts)[:160])
    http("GET", C + "/api/agent/jobs", None,
         {**agent, "X-Ai-Available": "1"})
    code, opts, _ = http("GET", f"{C}/s/{sid}/api/options")
    check("C13 ai available only when desktop reports it",
          opts["ai_edit_available"] is True
          and opts["shop_online"] is True)
    cloud_relay._agent_seen[sid] = 0  # offline for print queueing

    # C7 fake preview burns nothing (incl. one-time link)
    code, link, _ = http(
        "POST", f"{C}/api/v1/shops/{sid}/print-link",
        {"ttl_minutes": 30}, auth)
    token = link["print_url"].split("pl=")[1]
    code, bad, _ = http(
        "POST", f"{C}/s/{sid}/api/print?pl={token}",
        {"preview_id": "pr-fakefakefake",
         "idempotency_key": "pk-fake-123456"})
    check("C7 fake preview rejected before quota/link",
          code == 400, str(bad))
    check("C7 print-link not consumed by fake preview",
          cloud_relay.api().store.print_link_state(sid, token)
          == "ok")

    # real cloud preview
    img = "data:image/jpeg;base64," + base64.b64encode(
        (BASE / "tests/bg-edge-source.jpg").read_bytes()).decode()
    code, prev, _ = http("POST", f"{C}/s/{sid}/api/preview",
                         {"image": img, "preset": "passport_shop",
                          "background": "white", "count": 8})
    check("preview ok with signed url + price",
          code == 200 and prev.get("price_taka") == 40
          and "sig=" in prev.get("preview_url", ""), str(prev)[:200])
    pid = prev["preview_id"]
    code, _, _ = http("GET", C + prev["preview_url"], raw=True)
    check("S9 signed preview opens", code == 200)
    unsigned = prev["preview_url"].split("?")[0]
    code, _, _ = http("GET", C + unsigned, raw=True)
    check("S9 unsigned preview refused", code == 403)

    # C6/C4 print: same key duplicate, fresh key second print
    payload = {"preview_id": pid,
               "idempotency_key": "pk-intent-0001"}
    code, p1, _ = http("POST", f"{C}/s/{sid}/api/print", payload)
    code2, p2, _ = http("POST", f"{C}/s/{sid}/api/print", payload)
    check("C4/C6 print price+status, same key = same order",
          p1.get("price_taka") == 40
          and p1.get("status") == "queued"
          and p2.get("order_id") == p1.get("order_id")
          and p2.get("duplicate") is True
          and p2.get("price_taka") == 40, f"{p1} {p2}")
    code, p3, _ = http(
        "POST", f"{C}/s/{sid}/api/print",
        {"preview_id": pid, "idempotency_key": "pk-intent-0002"})
    check("C6 fresh key = legitimate second print",
          p3.get("order_id") not in (None, p1.get("order_id")),
          str(p3))

    # C3 true status: job accepted != printed
    store = cloud_relay.api().store
    store.update_order(sid, p1["order_id"], "printing")
    code, st, _ = http(
        "GET", f"{C}/s/{sid}/api/order/{p1['order_id']}")
    check("C3 order status is ledger truth (printing)",
          st["status"] == "printing"
          and st["price_taka"] == 40, str(st))

    # C8 AI binding mismatch rejected, match charges +2
    prev_meta = cloud_relay.load_job(sid, pid)
    up = cloud_relay.upload_path(
        sid, prev_meta["payload"]["image_id"])
    good = cloud_relay.ai_binding(
        hashlib.sha256(up.read_bytes()).hexdigest(),
        "passport_shop", "white", 1.0, 0.0)
    ai_job = cloud_relay.create_job(
        sid, "ai-request", {"preset": "passport_shop"})
    cloud_relay.update_job(
        sid, ai_job["job_id"], status="done",
        result={"request_id": ai_job["job_id"], "status": "done"},
        ai_binding="0" * 64)
    code, bad, _ = http(
        "POST", f"{C}/s/{sid}/api/print",
        {"preview_id": pid, "ai_request_id": ai_job["job_id"],
         "idempotency_key": "pk-ai-bad-0001"})
    check("C8 AI approval replay on wrong binding rejected",
          code == 400, str(bad))
    cloud_relay.update_job(sid, ai_job["job_id"], ai_binding=good)
    code, p4, _ = http(
        "POST", f"{C}/s/{sid}/api/print",
        {"preview_id": pid, "ai_request_id": ai_job["job_id"],
         "idempotency_key": "pk-ai-good-001"})
    check("C8 bound AI approval charges +2 (42)",
          p4.get("price_taka") == 42, str(p4))

    # S3 doc max pages + sheet quota + C4 doc price
    from pypdf import PdfWriter
    buf = io.BytesIO()
    w = PdfWriter()
    for _ in range(3):
        w.add_blank_page(595, 842)
    w.write(buf)
    pdf = "data:application/pdf;base64," + base64.b64encode(
        buf.getvalue()).decode()
    old_max = cloud_relay.MAX_DOC_PAGES
    cloud_relay.MAX_DOC_PAGES = 2
    code, bad, _ = http("POST", f"{C}/s/{sid}/api/doc/preview",
                        {"filename": "a.pdf", "file": pdf})
    cloud_relay.MAX_DOC_PAGES = old_max
    check("S3 document max pages enforced", code == 400, str(bad))
    code, doc, _ = http("POST", f"{C}/s/{sid}/api/doc/preview",
                        {"filename": "a.pdf", "file": pdf})
    code, dp, _ = http(
        "POST", f"{C}/s/{sid}/api/doc/print",
        {"doc_id": doc["doc_id"], "copies": 2, "colour": False,
         "idempotency_key": "pk-doc-000001"})
    check("C4 doc print response carries price (3x2x5=30)",
          dp.get("price_taka") == 30
          and dp.get("status") == "queued", str(dp))
    check("S3 sheet quota charges pages x copies",
          cloud_relay.rate_ok("t-sheets", 10, 600, cost=6)
          and not cloud_relay.rate_ok("t-sheets", 10, 600, cost=5))

    # S10 per-customer AI pending cap
    ckey = hashlib.sha256(f"{sid}:127.0.0.1".encode()).hexdigest()[:24]
    for _ in range(cloud_relay.AI_PENDING_PER_CUSTOMER):
        cloud_relay.create_job(
            sid, "ai-request", {"customer_key": ckey})
    code, bad, hdrs = http(
        "POST", f"{C}/s/{sid}/api/ai-request",
        {"image": img, "preset": "passport_shop",
         "background": "white", "count": 8})
    check("S10 per-customer AI pending cap + Retry-After",
          code == 429 and hdrs.get("Retry-After"), str(bad))

    # C9 FIFO + attempts cap + heartbeat + mandatory token
    sid2 = cloud_relay.register_shop("FIFO")["shop_id"]
    jobs = []
    for i in range(3):
        j = cloud_relay.create_job(sid2, "preview", {"n": i})
        cloud_relay.update_job(
            sid2, j["job_id"],
            created_epoch=time.time() - (30 - i * 10))
        jobs.append(j["job_id"])
    claimed = cloud_relay.claim_jobs(sid2)
    check("C9 claim FIFO by created time",
          [j["job_id"] for j in claimed] == jobs)
    token2 = cloud_relay.register_shop("FIFO2")
    agent2 = {"Authorization": "Bearer " + token2["pairing_token"],
              "X-Shop-Id": token2["shop_id"]}
    j = cloud_relay.create_job(token2["shop_id"], "preview", {})
    got = cloud_relay.claim_jobs(token2["shop_id"])[0]
    code, bad, _ = http(
        "POST", f"{C}/api/agent/jobs/{j['job_id']}/result",
        {"result": {}, "error": None}, agent2)
    check("C9 result without claim_token rejected", code == 409)
    before = cloud_relay.load_job(
        token2["shop_id"], j["job_id"])["lease_expires_epoch"]
    time.sleep(0.05)
    code, hb, _ = http(
        "POST", f"{C}/api/agent/jobs/{j['job_id']}/heartbeat",
        {"claim_token": got["claim_token"]}, agent2)
    after = cloud_relay.load_job(
        token2["shop_id"], j["job_id"])["lease_expires_epoch"]
    check("C9 heartbeat extends lease",
          code == 200 and after > before)
    code, ok, _ = http(
        "POST", f"{C}/api/agent/jobs/{j['job_id']}/result",
        {"result": {}, "error": None,
         "claim_token": got["claim_token"]}, agent2)
    check("C9 result with claim_token accepted", code == 200)
    j2 = cloud_relay.create_job(sid2, "preview", {})
    cloud_relay.update_job(
        sid2, j2["job_id"],
        attempts=cloud_relay.MAX_JOB_ATTEMPTS)
    cloud_relay.claim_jobs(sid2)
    check("C9 attempts cap fails job loudly",
          cloud_relay.load_job(sid2, j2["job_id"])["status"]
          == "failed")

    # C10/C2 webhook outbox durable + event id/timestamp
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            received.append((dict(self.headers), self.rfile.read(n)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    recv = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=recv.serve_forever, daemon=True).start()
    rport = recv.server_address[1]
    st2 = api_v1.Store(Path(tmp) / "wh")
    st2.ensure_shop("wh-shop")
    out = st2.update_settings(
        "wh-shop",
        {"webhook_url": f"http://127.0.0.1:{rport}/hook"})
    secret = out["webhook_secret"]
    out2 = st2.update_settings(
        "wh-shop",
        {"webhook_url": f"http://127.0.0.1:{rport}/hook",
         "doc_bw_price_taka": 6})
    check("C2 same webhook_url keeps secret",
          out2.get("webhook_secret_unchanged") is True
          and "webhook_secret" not in out2)
    st2.record_order("wh-shop", "photo", "ord-wh",
                     {"count": 8, "price_taka": 40})
    api2 = api_v1.ApiV1(st2, lambda: {"wh-shop": {}}, lambda n: None)
    api2.on_order_status("wh-shop", "ord-wh", "done")
    api2.on_order_status("wh-shop", "ord-wh", "done")
    # simulate restart: fresh Store over same dir drains outbox
    st3 = api_v1.Store(Path(tmp) / "wh")
    pending_before = st3.outbox_pending()
    api_v1.drain_webhook_outbox(st3, force=True)
    for _ in range(50):
        if received:
            break
        time.sleep(0.1)
    ok = False
    if received:
        headers, body = received[0]
        payload = json.loads(body.decode())
        key = hashlib.sha256(secret.encode()).hexdigest()
        expect = "sha256=" + hmac.new(
            key.encode(), body, hashlib.sha256).hexdigest()
        ok = (len(received) == 1
              and headers.get("X-Qrprint-Event-Id")
              == payload["event_id"]
              and headers.get("X-Qrprint-Timestamp")
              == str(payload["timestamp"])
              and headers.get("X-Qrprint-Signature") == expect)
    check("C10 outbox survives restart, event id+timestamp, "
          "exactly once", ok and pending_before == 1,
          f"received={len(received)} pending={pending_before}")

    # C11 single store + corrupt loud fail + env rotate refusal
    check("C11 registry in SQLite, no shops.json written",
          sid in cloud_relay.store().registry_shops()
          and not (cloud_relay.DATA / "shops.json").exists())
    (cloud_relay.DATA / "shops.json").write_text("{corrupt")
    try:
        cloud_relay.load_shops()
        corrupt_ok = False
    except cloud_relay.ShopStoreCorrupt:
        corrupt_ok = bool(list(
            cloud_relay.DATA.glob("shops.json.corrupt-*")))
    (cloud_relay.DATA / "shops.json").unlink()
    check("C11 corrupt shops.json loud fail + backup", corrupt_ok)
    os.environ["CLOUD_SHOP_ID"] = "env-shop"
    os.environ["CLOUD_SHOP_TOKEN_HASH"] = "x" * 64
    try:
        cloud_relay.register_shop("Env", "env-shop")
        env_ok = False
    except ValueError:
        env_ok = True
    os.environ.pop("CLOUD_SHOP_ID")
    os.environ.pop("CLOUD_SHOP_TOKEN_HASH")
    check("C11 env shop force-rotate refused", env_ok)

    # S9 misc: negative length, rate cleanup, URL validation
    h = cloud_relay.Handler.__new__(cloud_relay.Handler)
    h.headers = {"Content-Length": "-5"}
    try:
        h.read_json()
        neg_ok = False
    except ValueError:
        neg_ok = True
    check("S9 negative Content-Length rejected", neg_ok)
    for i in range(1100):
        cloud_relay._rate[f"old-{i}"] = [(time.time() - 7200, 1)]
    cloud_relay.rate_ok("fresh", 10, 600)
    check("S9 rate dict cleanup",
          len(cloud_relay._rate) < 1100)
    check("S9 cloud URL revalidate + redirect off",
          cloud_sync._validate_cloud_url("https://example.com")
          == "https://example.com"
          and cloud_sync._NoRedirect().redirect_request()
          is None)
    try:
        cloud_sync._validate_cloud_url("http://evil.example")
        url_ok = False
    except ValueError:
        url_ok = True
    check("S9 non-https cloud URL rejected", url_ok)
    check("S9 local preview id entropy",
          len(srv.new_id("pv").split("-")[-1]) == 20)

    # S5 cache still needs Approve (server side)
    import ai_security as aisec
    import openrouter_edit as ore
    orig = (srv.se.prepare_single_photo, ore.configured,
            aisec.shop_pin, aisec.cap_reached, aisec.cache_get)
    try:
        from PIL import Image
        srv.se.prepare_single_photo = lambda *a, **k: (
            Image.new("RGB", (100, 120), "white"),
            {"photo_mm": (38, 48)})
        ore.configured = lambda: True
        aisec.shop_pin = lambda *a, **k: "1234"
        aisec.cap_reached = lambda cfg: None
        aisec.cache_get = lambda key: (b"edited", {"model": "x"})
        srv.AI_REQUESTS = Path(tmp) / "ai_requests"
        srv.UPLOADS = Path(tmp) / "uploads"
        handler = srv.Handler.__new__(srv.Handler)
        sent = {}
        handler.read_json = lambda: {
            "image": img, "preset": "passport_shop",
            "background": "white", "count": 8,
            "zoom": 1.0, "offset_y": 0}
        handler.client_ip = lambda: "127.0.0.1"
        handler.send_json = lambda obj, status=200: sent.update(
            obj=obj, status=status)
        handler.handle_ai_request_create()
        check("S5 cached AI result stays pending until Approve",
              sent["status"] == 201
              and sent["obj"]["status"] == "pending", str(sent))
    finally:
        (srv.se.prepare_single_photo, ore.configured,
         aisec.shop_pin, aisec.cap_reached,
         aisec.cache_get) = orig

    # P2 orders pagination/total + summary no silent cut
    page = store.orders_page(sid, limit=2)
    check("P2 orders total/truncated reported",
          page["total"] >= 4 and page["truncated"] is True
          and len(page["orders"]) == 2, str(page["total"]))

    server.shutdown()
    recv.shutdown()
    print(f"\n{len(FAIL)} failures" if FAIL else "\nALL PASS")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""API v1 tests: auth, shop create, orders/summary, print-link
one-time+expiry, webhook HMAC, settings reflected in options.
Fake desktop agent answers relay jobs. Localhost only.
Run: .venv/bin/python tests/test_api_v1.py"""
import hashlib
import hmac
import json
import os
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


def http(method, url, payload=None, headers=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            try:
                return resp.status, json.loads(body.decode())
            except Exception:
                return resp.status, body.decode(errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body.decode())
        except Exception:
            return exc.code, body.decode(errors="replace")


def main():
    tmp = tempfile.mkdtemp()
    os.environ["CLOUD_DATA_DIR"] = tmp + "/cloud"
    os.environ["CLOUD_ADMIN_TOKEN"] = "admin-test"
    os.environ["QRPRINT_WEBHOOK_FAST"] = "1"
    # dev-only: allow http://127.0.0.1 webhook receiver
    os.environ["QRPRINT_ALLOW_LOCAL_WEBHOOK"] = "1"
    import cloud_relay

    cloud = ThreadingHTTPServer(("127.0.0.1", 18781),
                                cloud_relay.Handler)
    threading.Thread(target=cloud.serve_forever, daemon=True).start()
    C = "http://127.0.0.1:18781"
    admin = {"X-Admin-Token": "admin-test"}

    # webhook receiver
    received = []

    class Hook(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(
                int(self.headers.get("Content-Length") or 0))
            received.append((dict(self.headers), body))
            self.send_response(200)
            self.end_headers()

    hook = ThreadingHTTPServer(("127.0.0.1", 18782), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()

    # auth: no admin, no shop creation
    code, _ = http("POST", C + "/api/v1/shops", {"shop_name": "X"})
    check("create shop without admin rejected", code == 401)
    code, shop = http("POST", C + "/api/v1/shops",
                      {"shop_name": "Test Studio"}, admin)
    check("create shop", code == 201 and shop.get("api_key")
          and shop.get("pairing_token") and shop.get("customer_url"),
          str(code))
    sid, key, pair = shop["shop_id"], shop["api_key"], \
        shop["pairing_token"]
    auth = {"Authorization": f"Bearer {key}"}
    agent = {"Authorization": f"Bearer {pair}", "X-Shop-Id": sid}

    code, _ = http("GET", f"{C}/api/v1/shops/{sid}/orders")
    check("orders without key rejected", code == 401)
    code, _ = http("GET", f"{C}/api/v1/shops/{sid}/orders", None,
                   {"Authorization": "Bearer wrong"})
    check("orders wrong key rejected", code == 401)
    code, data = http("GET", f"{C}/api/v1/shops/{sid}/orders",
                      None, auth)
    check("orders empty shape", code == 200
          and data["orders"] == [])
    code, data = http("GET", f"{C}/api/v1/shops/{sid}/summary",
                      None, auth)
    check("summary shape", code == 200 and data["income_taka"] == 0
          and data["photos"] == 0 and data["doc_pages"] == 0
          and data["ai_edits"] == 0)

    # settings + webhook config
    code, data = http("PUT", f"{C}/api/v1/shops/{sid}/settings",
                      {"prices_taka": {"8": 45},
                       "doc_bw_price_taka": 6,
                       "webhook_url": "http://127.0.0.1:18782/hook"},
                      auth)
    check("settings update + webhook secret once",
          code == 200 and data["settings"]["prices_taka"]["8"] == 45
          and data.get("webhook_secret"))
    wh_secret = data["webhook_secret"]
    code, _ = http("PUT", f"{C}/api/v1/shops/{sid}/settings",
                   {"prices_taka": {"7": 10}}, auth)
    check("bad quantity rejected", code == 400)
    code, _ = http("PUT", f"{C}/api/v1/shops/{sid}/settings",
                   {"webhook_url": "http://evil.example/hook"}, auth)
    check("non-https webhook rejected", code == 400)

    # fake desktop agent thread
    stop = threading.Event()

    def fake_agent():
        while not stop.is_set():
            code, data = http("GET", C + "/api/agent/jobs", None, agent)
            for job in (data.get("jobs") or []) if code == 200 else []:
                kind = job["kind"]
                if kind == "options":
                    result = {"prices_taka": {"8": 40},
                              "ai_edit_price_taka": 2}
                elif kind == "preview":
                    result = {"preview_id": "x", "count": 8,
                              "preset": "passport_shop",
                              "background": "white", "ai_edit": True,
                              "price_taka": 42}
                elif kind == "print":
                    result = {"order_id": "ord-local-1",
                              "status": "queued"}
                elif kind == "doc/preview":
                    result = {"doc_id": "y", "pages": 3,
                              "filename": "a.pdf",
                              "bw_rate_taka": 5,
                              "colour_rate_taka": 20}
                elif kind == "ai-request":
                    result = {"request_id": job["job_id"],
                              "status": "done"}
                elif kind == "doc/print":
                    result = {"order_id": "ord-local-2",
                              "status": "queued", "price_taka": 36}
                else:
                    result = {}
                http("POST",
                     f"{C}/api/agent/jobs/{job['job_id']}/result",
                     {"result": result, "error": None, "claim_token": job.get("claim_token")}, agent)
            time.sleep(0.1)

    threading.Thread(target=fake_agent, daemon=True).start()

    # settings reflected in customer options (cloud price wins)
    code, opts = http("GET", f"{C}/s/{sid}/api/options")
    check("options shows API-set price 45",
          code == 200 and opts["prices_taka"]["8"] == 45
          and opts["doc_bw_price_taka"] == 6, str(opts)[:120])

    # print-link: create, page carries token, one print only
    code, link = http("POST", f"{C}/api/v1/shops/{sid}/print-link",
                      {"ttl_minutes": 30}, auth)
    check("print-link created", code == 201
          and "?pl=" in link["print_url"])
    token = link["print_url"].split("pl=")[1]
    code, page = http("GET", link["print_url"].replace(
        "https://127.0.0.1:18781", C).replace(
        "http://127.0.0.1:18781", C))
    check("print-link page opens with token script",
          code == 200 and token in page)
    import base64
    img = "data:image/jpeg;base64," + base64.b64encode(
        (BASE / "tests" / "bg-edge-source.jpg").read_bytes()).decode()
    code, prev = http("POST", f"{C}/s/{sid}/api/preview?pl={token}",
                      {"image": img, "preset": "passport_shop",
                       "background": "light_blue", "count": 8})
    check("preview via print-link (cloud-made, bg applied)",
          code == 200 and prev.get("preview_url")
          and prev.get("price_taka") == 45, str(prev)[:200])
    # preview job id is the relay job; find via orders later — use
    # agent-visible job: preview result preview_id replaced? relay
    # keeps result as-is in fake agent; print needs preview_id of
    # the relay preview job. Fetch from store of jobs on disk:
    jobs_root = Path(tmp) / "cloud" / "jobs" / sid
    preview_job = [d.name for d in jobs_root.iterdir()
                   if d.name.startswith("pr-")][0]
    code, ai = http("POST", f"{C}/s/{sid}/api/ai-request",
                    {"image": img, "preset": "passport_shop",
                     "background": "light_blue", "count": 8})
    check("ai-request done via agent (verified AI)",
          code == 201 and ai.get("status") == "done", str(ai))
    code, printed = http(
        "POST", f"{C}/s/{sid}/api/print?pl={token}",
        {"preview_id": preview_job,
         "ai_request_id": ai["request_id"]})
    check("print via print-link", code == 200
          and printed.get("status") == "queued", str(printed))
    code, _ = http("POST", f"{C}/s/{sid}/api/print?pl={token}",
                   {"preview_id": preview_job})
    check("print-link second use rejected", code == 410)
    code, _ = http("GET", f"{C}/s/{sid}/?pl={token}")
    check("used print-link page rejected", code == 410)

    # expired link
    code, link2 = http("POST", f"{C}/api/v1/shops/{sid}/print-link",
                       {"ttl_minutes": 1}, auth)
    token2 = link2["print_url"].split("pl=")[1]
    store = cloud_relay.api().store
    with store._db() as db:
        db.execute("UPDATE print_links SET expires_epoch=?"
                   " WHERE token_hash=?",
                   (time.time() - 1,
                    hashlib.sha256(token2.encode()).hexdigest()))
    code, _ = http("GET", f"{C}/s/{sid}/?pl={token2}")
    check("expired print-link rejected", code == 410)

    # order recorded with API price (45 + 2 AI = 47), then done
    code, data = http("GET", f"{C}/api/v1/shops/{sid}/orders",
                      None, auth)
    orders = data["orders"]
    check("order ledger has photo order priced 47",
          len(orders) == 1 and orders[0]["kind"] == "photo"
          and orders[0]["count"] == 8 and orders[0]["ai_used"]
          and orders[0]["price_taka"] == 47
          and orders[0]["status"] == "queued", str(orders)[:200])
    job_id = orders[0]["order_id"]
    code, _ = http("POST", C + "/api/agent/order-status",
                   {"job_id": job_id, "status": "done",
                    "local_order_id": "ord-local-1"}, agent)
    check("agent order-status done", code == 200)
    for _ in range(50):
        if received:
            break
        time.sleep(0.1)
    check("webhook delivered", len(received) == 1)
    if received:
        headers, body = received[0]
        # signing key is SHA256(secret); secret hashed at rest
        expect = "sha256=" + hmac.new(
            hashlib.sha256(wh_secret.encode()).hexdigest().encode(),
            body, hashlib.sha256).hexdigest()
        payload = json.loads(body.decode())
        check("webhook signature + event",
              headers.get("X-Qrprint-Signature") == expect
              and payload["event"] == "print.done"
              and payload["order"]["price_taka"] == 47)
    code, summ = http("GET", f"{C}/api/v1/shops/{sid}/summary",
                      None, auth)
    check("summary after done", summ["income_taka"] == 47
          and summ["photos"] == 8 and summ["ai_edits"] == 1
          and summ["ai_income_taka"] == 2, str(summ))

    # doc order: 3 pages x 2 copies BW @6 = 36 (real PDF,
    # cloud doc preview counts pages in the relay)
    import io as _io
    from pypdf import PdfWriter as _W
    _w = _W()
    for _ in range(3):
        _w.add_blank_page(595, 842)
    _buf = _io.BytesIO(); _w.write(_buf)
    _pdf = "data:application/pdf;base64," + base64.b64encode(
        _buf.getvalue()).decode()
    code, docprev = http("POST", f"{C}/s/{sid}/api/doc/preview",
                         {"filename": "a.pdf", "file": _pdf})
    check("doc preview rate from settings",
          code == 200 and docprev["bw_rate_taka"] == 6)
    doc_job = [d.name for d in jobs_root.iterdir()
               if d.name.startswith("do-")][0]
    code, docprinted = http("POST", f"{C}/s/{sid}/api/doc/print",
                            {"doc_id": doc_job, "copies": 2,
                             "colour": False})
    check("doc print queued", code == 200)
    code, data = http("GET", f"{C}/api/v1/shops/{sid}/orders",
                      None, auth)
    doc_orders = [o for o in data["orders"]
                  if o["kind"] == "document"]
    check("doc order priced 36 (3x2x6)",
          len(doc_orders) == 1
          and doc_orders[0]["price_taka"] == 36
          and doc_orders[0]["pages"] == 3, str(doc_orders)[:200])

    # key rotation kills old key
    code, rotated = http("POST", f"{C}/api/v1/shops/{sid}/api-key",
                         {}, admin)
    check("key rotation", code == 200 and rotated["api_key"] != key)
    code, _ = http("GET", f"{C}/api/v1/shops/{sid}/orders",
                   None, auth)
    check("old key dead after rotation", code == 401)
    code, _ = http("GET", f"{C}/api/v1/shops/{sid}/orders", None,
                   {"Authorization":
                    f"Bearer {rotated['api_key']}"})
    check("new key works", code == 200)

    # AI cannot be triggered via API: no such route
    code, _ = http("POST", f"{C}/api/v1/shops/{sid}/ai-request",
                   {}, {"Authorization":
                        f"Bearer {rotated['api_key']}"})
    check("no AI endpoint in API", code == 404)

    stop.set()
    print("FAILURES:", FAIL if FAIL else "none")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

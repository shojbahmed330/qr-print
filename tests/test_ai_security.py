#!/usr/bin/env python3
"""AI approval security mock test — NO real key, NO network.

Owner 2026-12-29: NO code generation each time. Customer selects
AI edit (+2 taka), request appears on shop queue screen, operator
approves/rejects. One approval = exactly one AI request.
Run: .venv/bin/python tests/test_ai_security.py
"""
import base64
import copy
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["OPENROUTER_API_KEY"] = "test-key-not-real"
os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
import ai_security as aisec  # noqa: E402
import openrouter_edit as ore  # noqa: E402
import server  # noqa: E402
import sheet_engine as se  # noqa: E402
import shop_config  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

CALLS = {"ai": 0, "remove_bg": 0}
SEEN = {}


def fake_remove(img):
    CALLS["remove_bg"] += 1
    cut = img.convert("RGBA")
    a = Image.new("L", cut.size, 0)
    d = ImageDraw.Draw(a)
    w, h = cut.size
    d.ellipse([w * .25, h * .1, w * .75, h * .95], fill=255)
    cut.putalpha(a)
    return cut


def fake_ai(image_bytes, background_name="", background_hex=""):
    CALLS["ai"] += 1
    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    SEEN.update(hex=background_hex, corner=im.getpixel((2, 2)),
                size=im.size)
    out = Image.new("RGB", (300, 300), (173, 216, 240))
    b = io.BytesIO()
    out.save(b, "JPEG")
    return b.getvalue(), {"model": "mock", "cost_usd": 0.007}


def photo_b64(color=(200, 30, 30), size=(600, 800)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(
        buf.getvalue()).decode()


def main():
    td = tempfile.mkdtemp()
    server.PREVIEWS = Path(td) / "previews"
    server.AI_REQUESTS = Path(td) / "ai_requests"
    server.QUEUE = Path(td) / "queue"
    aisec.AUDIT_PATH = Path(td) / "ai_audit.jsonl"
    aisec.CACHE_DIR = Path(td) / "ai_cache"
    server._preview_limiter = aisec.RateLimiter()
    server._ai_req_limiter = aisec.RateLimiter()
    server._pin_fail_limiter = aisec.RateLimiter()
    server._last_cleanup[0] = time.time()
    cfg = shop_config.load(Path(td) / "none.json")
    shop_config.load = lambda path=None: copy.deepcopy(cfg)
    se.remove_background = fake_remove
    ore.edit_image = fake_ai

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def req(method, path, body=None, pin=None):
        r = urllib.request.Request(
            base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"X-Shop-Pin": pin} if pin else {})})
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    payload = {"image": photo_b64(), "preset": "passport_shop",
               "background": "light_blue", "count": 4,
               "zoom": 1.0, "offset_y": 0}
    try:
        # options: AI +2 taka shown
        st, opts = req("GET", "/api/options")
        assert opts["ai_edit_available"] and opts["ai_unlock_ready"]
        assert opts["ai_edit_price_taka"] == 2, opts

        # preview with AI but NO approval request: blocked, 0 calls
        st, d = req("POST", "/api/preview",
                    {**payload, "ai_edit": True})
        assert st == 400 and CALLS["ai"] == 0, (st, d)

        # create request: pending, still 0 calls; queue needs PIN
        st, d = req("POST", "/api/ai-request", payload)
        assert st == 201 and d["status"] == "pending", (st, d)
        assert d["ai_price_taka"] == 2 and CALLS["ai"] == 0
        req1 = d["request_id"]
        st, _ = req("GET", "/api/queue")
        assert st == 401
        st, q = req("GET", "/api/queue", pin="2468")
        assert [r["request_id"] for r in q["ai_requests"]] == [req1], q
        # preview while pending: blocked, 0 calls
        st, d = req("POST", "/api/preview",
                    {**payload, "ai_edit": True,
                     "ai_request_id": req1})
        assert st == 400 and CALLS["ai"] == 0
        # approve with wrong PIN: blocked, 0 calls
        st, _ = req("POST", f"/api/shop/ai-request/{req1}/approve",
                    {}, pin="9999")
        assert st == 401 and CALLS["ai"] == 0
        # reject: no call, preview blocked
        st, d = req("POST", f"/api/shop/ai-request/{req1}/reject",
                    {}, pin="2468")
        assert d["status"] == "rejected" and CALLS["ai"] == 0
        st, d = req("POST", "/api/preview",
                    {**payload, "ai_edit": True,
                     "ai_request_id": req1})
        assert st == 400 and CALLS["ai"] == 0

        # new request + approve: exactly ONE call, AI got the
        # background-changed exact-size photo (light-blue corner)
        st, d = req("POST", "/api/ai-request", payload)
        req2 = d["request_id"]
        st, d = req("POST", f"/api/shop/ai-request/{req2}/approve",
                    {}, pin="2468")
        assert d["status"] == "done" and CALLS["ai"] == 1, (d, CALLS)
        r, g, b = SEEN["corner"]
        assert abs(r - 173) < 12 and abs(g - 216) < 12 and abs(b - 240) < 12
        assert SEEN["size"] == (se.mm_to_px(38), se.mm_to_px(48))
        assert SEEN["hex"] == "#add8f0"
        # approve again (double-tap): no second call
        st, d = req("POST", f"/api/shop/ai-request/{req2}/approve",
                    {}, pin="2468")
        assert d["status"] == "done" and CALLS["ai"] == 1

        # preview, quantity changed 4->8: same approval, price 40+2
        st, d = req("POST", "/api/preview",
                    {**payload, "count": 8, "ai_edit": True,
                     "ai_request_id": req2})
        assert st == 200, d
        assert (d["photo_price_taka"], d["ai_price_taka"],
                d["price_taka"]) == (40, 2, 42), d
        pv = d["preview_id"]
        # print: order carries breakdown; double-tap = one order
        st, o1 = req("POST", "/api/print", {"preview_id": pv})
        st, o2 = req("POST", "/api/print", {"preview_id": pv})
        assert o1["order_id"] == o2["order_id"] and o2["duplicate"]
        order = json.loads((server.QUEUE / o1["order_id"]
                            / "order.json").read_text())
        assert order["price_taka"] == 42
        assert order["ai_price_taka"] == 2
        st, _ = req("POST",
                    f"/api/queue/{o1['order_id']}/status",
                    {"status": "done"}, pin="2468")
        st, q = req("GET", "/api/queue", pin="2468")
        assert q["summary"]["money_done_today_taka"] == 42, q["summary"]
        assert q["summary"]["ai_money_done_today_taka"] == 2
        assert q["summary"]["ai_orders_done_today"] == 1

        # same photo/background again: cache still needs Approve (S5), no new call
        st, d = req("POST", "/api/ai-request", payload)
        assert d["status"] == "pending", d  # S5: cache never bypasses Approve
        assert CALLS["ai"] == 1
        st, d = req("POST", f"/api/shop/ai-request/{d['request_id']}/approve", {}, pin="2468")
        assert d["status"] == "done" and CALLS["ai"] == 1, d

        # background change: old approval must not reuse
        white = {**payload, "background": "white"}
        st, d = req("POST", "/api/preview",
                    {**white, "ai_edit": True,
                     "ai_request_id": req2})
        assert st == 400 and CALLS["ai"] == 1, (st, d)
        st, d = req("POST", "/api/ai-request", white)
        req3 = d["request_id"]
        assert d["status"] == "pending"
        st, d = req("POST", f"/api/shop/ai-request/{req3}/approve",
                    {}, pin="2468")
        assert d["status"] == "done" and CALLS["ai"] == 2

        # daily cap (2 calls done): new request blocked, no call
        cfg["ai_daily_cap"] = 2
        st, d = req("POST", "/api/ai-request",
                    {**payload, "zoom": 1.1})
        assert st == 400 and CALLS["ai"] == 2, (st, d)
        # budget cap likewise
        cfg["ai_daily_cap"] = 20
        cfg["ai_daily_budget_usd"] = 0.01  # spent 0.014 already
        st, d = req("POST", "/api/ai-request",
                    {**payload, "zoom": 1.1})
        assert st == 400 and CALLS["ai"] == 2
        cfg["ai_daily_budget_usd"] = 0.5

        # expiry: pending request past TTL cannot be approved
        st, d = req("POST", "/api/ai-request",
                    {**payload, "zoom": 1.1})
        req4 = d["request_id"]
        meta_path = server.AI_REQUESTS / req4 / "meta.json"
        meta = json.loads(meta_path.read_text())
        meta["expires_epoch"] = time.time() - 1
        meta_path.write_text(json.dumps(meta))
        st, d = req("GET", f"/api/ai-request/{req4}")
        assert d["status"] == "expired", d
        st, d = req("POST", f"/api/shop/ai-request/{req4}/approve",
                    {}, pin="2468")
        assert st == 400 and CALLS["ai"] == 2

        # upload abuse: not-an-image and decompression bomb
        bad = {**payload, "image": "data:image/jpeg;base64,"
               + base64.b64encode(b"not an image" * 50).decode()}
        st, d = req("POST", "/api/ai-request", bad)
        assert st == 400, (st, d)
        bomb = {**payload,
                "image": photo_b64(size=(7000, 7000))}
        st, d = req("POST", "/api/ai-request", bomb)
        assert st == 400, (st, d)

        # no PIN set: AI fails closed
        os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
        st, d = req("POST", "/api/ai-request",
                    {**payload, "zoom": 1.2})
        assert st == 400 and CALLS["ai"] == 2, (st, d)
        os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"

        # free flow unaffected, no AI charge
        st, d = req("POST", "/api/preview", payload)
        assert st == 200 and d["price_taka"] == 20, d
        assert d["ai_price_taka"] == 0
        # expired preview cannot print
        pv_meta = server.PREVIEWS / d["preview_id"] / "meta.json"
        m = json.loads(pv_meta.read_text())
        m["created_epoch"] = time.time() - 3 * 3600
        pv_meta.write_text(json.dumps(m))
        st, d = req("POST", "/api/print",
                    {"preview_id": d["preview_id"]})
        assert st == 400, (st, d)

        # rate limit: 10 AI requests / 10 min / IP
        server._ai_req_limiter = aisec.RateLimiter()
        codes = [req("POST", "/api/ai-request", bad)[0]
                 for _ in range(11)]
        assert codes[-1] == 429, codes

        # audit: events present, secrets absent
        audit = aisec.AUDIT_PATH.read_text()
        assert audit.count('"ai_call"') == 2, audit
        assert '"ai_rejected"' in audit and '"ai_approved"' in audit
        assert "2468" not in audit and "test-key" not in audit
    finally:
        httpd.shutdown()
    print("ALL AI APPROVAL SECURITY TESTS PASS "
          f"(ai calls={CALLS['ai']}, no real key/network)")


if __name__ == "__main__":
    main()

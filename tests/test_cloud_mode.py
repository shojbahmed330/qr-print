#!/usr/bin/env python3
"""Cloud mode integration (mock, no network beyond localhost):
customer -> cloud relay -> desktop sync -> local server -> print
queue; AI request -> local panel list; wrong token rejected;
shop isolation. Run: .venv/bin/python tests/test_cloud_mode.py"""
import base64
import io
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))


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
                return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body.decode())
        except Exception:
            return exc.code, body


def main():
    tmp = tempfile.mkdtemp()
    os.environ["PHOTO_PRINT_HOME"] = tmp + "/local"
    os.environ["CLOUD_DATA_DIR"] = tmp + "/cloud"
    os.environ["CLOUD_ADMIN_TOKEN"] = "admin-test"
    os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
    os.environ["OPENAI_API_KEY"] = "sk-test-not-real"
    os.environ["AI_PROVIDER"] = "openai"
    Path(tmp + "/local").mkdir(parents=True)

    import cloud_relay
    import server as srv
    from cloud_sync import CloudSync

    cloud = cloud_relay.ThreadingHTTPServer(("127.0.0.1", 18771),
                                            cloud_relay.Handler)
    local = srv.ThreadingHTTPServer(("127.0.0.1", 18772), srv.Handler)
    for s in (cloud, local):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    C, L = "http://127.0.0.1:18771", "http://127.0.0.1:18772"
    try:
        # register shop (admin only)
        code, _ = http("POST", C + "/api/shops/register",
                       {"shop_name": "Test"})
        assert code == 401, code
        code, shop = http("POST", C + "/api/shops/register",
                          {"shop_name": "Test Studio"},
                          {"X-Admin-Token": "admin-test"})
        assert code == 201, shop
        shop_id, token = shop["shop_id"], shop["pairing_token"]

        # customer page loads; API base derives /s/<shop>/ prefix
        # in-page and default options render without the desktop
        code, page = http("GET", f"{C}/s/{shop_id}/")
        assert code == 200 and b"API_BASE" in page \
            and "DEFAULT_OPTIONS".encode() in page
        # options served by relay itself (no desktop needed yet)
        code, opts = http("GET", f"{C}/s/{shop_id}/api/options")
        assert code == 200 and len(opts["presets"]) == 4 \
            and len(opts["backgrounds"]) == 8 \
            and opts["shop_online"] is False, opts

        sync = CloudSync(C, shop_id, token, L,
                         Path(tmp + "/sync_state.json"),
                         poll_seconds=0.2)
        sync.start()

        # wrong token cannot pull jobs
        bad = CloudSync(C, shop_id, "wrong", L, Path(tmp + "/bad.json"))
        try:
            bad.poll_once()
            raise AssertionError("wrong token accepted")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # customer preview via cloud (own internet simulation)
        from PIL import Image
        img = Image.new("RGB", (600, 750), (180, 160, 140))
        buf = io.BytesIO(); img.save(buf, "JPEG")
        data_uri = "data:image/jpeg;base64," + base64.b64encode(
            buf.getvalue()).decode()
        code, prev = http("POST", f"{C}/s/{shop_id}/api/preview", {
            "image": data_uri, "preset": "passport_shop",
            "background": "white", "count": 4, "zoom": 1.0,
            "offset_y": 0})
        assert code == 200, prev
        assert prev["preview_url"].startswith(f"/s/{shop_id}/preview/")
        code, sheet = http("GET", C + prev["preview_url"])
        assert code == 200 and len(sheet) > 1000

        # print via cloud -> local queue order exists
        code, order = http("POST", f"{C}/s/{shop_id}/api/print",
                           {"preview_id": prev["preview_id"]})
        assert code == 200 and order["status"] == "queued", order
        code, queue = http("GET", L + "/api/queue",
                           headers={"X-Shop-Pin": "2468"})
        assert code == 200 and len(queue["orders"]) == 1, queue

        # AI request via cloud -> appears on local panel, pending
        code, ai = http("POST", f"{C}/s/{shop_id}/api/ai-request", {
            "image": data_uri, "preset": "passport_shop",
            "background": "light_blue", "count": 4, "zoom": 1.0,
            "offset_y": 0})
        assert code == 201 and ai["status"] == "pending", ai
        code, queue = http("GET", L + "/api/queue",
                           headers={"X-Shop-Pin": "2468"})
        assert len(queue["ai_requests"]) == 1, queue["ai_requests"]
        code, status = http(
            "GET", f"{C}/s/{shop_id}/api/ai-request/{ai['request_id']}")
        assert code == 200 and status["status"] == "pending", status

        # unknown shop isolated
        code, _ = http("GET", C + "/s/shop-nope/")
        assert code == 404
        sync.stop()
        print("PASS cloud mode: register, customer page, preview+sheet, "
              "print->local queue, AI request->panel, auth, isolation")
    finally:
        cloud.shutdown(); local.shutdown()


if __name__ == "__main__":
    main()

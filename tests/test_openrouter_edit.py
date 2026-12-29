#!/usr/bin/env python3
"""Mock test for optional OpenRouter edit — NO real key, NO network.
Run: .venv/bin/python tests/test_openrouter_edit.py
Real test needs owner's OPENROUTER_API_KEY in server env."""
import base64
import io
import json
import os
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.pop("OPENROUTER_API_KEY", None)
import openrouter_edit as ore  # noqa: E402

FAKE_JPEG = b"\xff\xd8\xff" + b"x" * 500


class FakeResp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def main():
    # 1. Not configured -> Bangla error, no crash
    assert ore.configured() is False
    try:
        ore.edit_image(FAKE_JPEG)
        raise AssertionError("should have raised")
    except ValueError as e:
        assert "চালু নেই" in str(e)

    # 2. Mock success: request shape + response parsing + cost
    os.environ["OPENROUTER_API_KEY"] = "test-key-not-real"
    os.environ["OPENROUTER_IMAGE_MODEL"] = "recraft/recraft-v4.1-flash"
    seen = {}

    def fake_open(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.headers.get("Authorization")
        seen["body"] = json.loads(req.data.decode())
        return FakeResp({
            "data": [{"b64_json": base64.b64encode(FAKE_JPEG).decode()}],
            "usage": {"cost": 0.007},
        })

    edited, info = ore.edit_image(FAKE_JPEG, opener=fake_open)
    assert edited == FAKE_JPEG
    assert info == {"model": "recraft/recraft-v4.1-flash",
                    "provider": "openrouter",
                    "cost_usd": 0.007}
    assert seen["url"] == "https://openrouter.ai/api/v1/images"
    assert seen["auth"] == "Bearer test-key-not-real"
    body = seen["body"]
    assert body["model"] == "recraft/recraft-v4.1-flash"
    assert "same face" in body["prompt"] and "do NOT" in body["prompt"]
    ref = body["input_references"][0]
    assert ref["type"] == "image_url"
    assert ref["image_url"]["url"].startswith("data:image/jpeg;base64,")

    # 3. HTTP error -> Bangla message, key not leaked
    def fake_401(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO())

    try:
        ore.edit_image(FAKE_JPEG, opener=fake_401)
        raise AssertionError("should have raised")
    except ValueError as e:
        assert "401" in str(e) and "test-key" not in str(e)

    # 4. Empty response -> Bangla error
    try:
        ore.parse_response({"data": []})
        raise AssertionError("should have raised")
    except ValueError:
        pass

    # 5. Server options toggle follows env
    import server
    assert server.options_payload()["ai_edit_available"] is True
    os.environ.pop("OPENROUTER_API_KEY")
    assert server.options_payload()["ai_edit_available"] is False

    # 6. NEW ORDER (owner 2026-12-29): system applies selected
    # background FIRST, that photo goes to AI, no second bg removal.
    # Prompt carries the selected colour name + hex.
    pr = ore.build_prompt("হালকা নীল", "#add8f0")
    assert "#add8f0" in pr and "EXACTLY that solid colour" in pr
    assert "leftover spots" in pr and "same face" in pr
    assert "same expression" in pr and "same hair" in pr
    assert "same clothes" in pr and "same pose" in pr

    import tempfile
    from PIL import Image
    import sheet_engine as se
    calls = {"remove_bg": 0}
    real_remove = se.remove_background

    def fake_remove(img):
        calls["remove_bg"] += 1
        cut = img.convert("RGBA")
        a = Image.new("L", cut.size, 0)
        from PIL import ImageDraw
        d = ImageDraw.Draw(a)
        w, h = cut.size
        d.ellipse([w * .25, h * .1, w * .75, h * .95], fill=255)
        cut.putalpha(a)
        return cut
    se.remove_background = fake_remove

    src_img = Image.new("RGB", (600, 800), (200, 30, 30))
    buf = io.BytesIO(); src_img.save(buf, "JPEG")
    seen_ai = {}

    def fake_ai(image_bytes, background_name="", background_hex=""):
        seen_ai["name"] = background_name
        seen_ai["hex"] = background_hex
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        seen_ai["corner"] = im.getpixel((2, 2))
        seen_ai["size"] = im.size
        out = Image.new("RGB", (300, 300), (173, 216, 240))
        b = io.BytesIO(); out.save(b, "JPEG")
        return b.getvalue(), {"model": "mock", "cost_usd": 0.007}
    real_edit = ore.edit_image
    ore.edit_image = fake_ai
    os.environ["OPENROUTER_API_KEY"] = "test-key-not-real"
    try:
        with tempfile.TemporaryDirectory() as td:
            server.PREVIEWS = Path(td) / "previews"
            server.AI_REQUESTS = Path(td) / "ai_requests"
            server.QUEUE = Path(td) / "queue"
            # AI is locked: shop approval required (no code).
            import ai_security as aisec
            aisec.AUDIT_PATH = Path(td) / "ai_audit.jsonl"
            aisec.CACHE_DIR = Path(td) / "ai_cache"
            os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
            img_b64 = ("data:image/jpeg;base64,"
                       + base64.b64encode(buf.getvalue()).decode())
            payload = {
                "image": img_b64,
                "preset": "passport_shop", "background": "light_blue",
                "count": 4, "zoom": 1.0, "offset_y": 0}
            def mk_handler(pl, pin=None):
                h = server.Handler.__new__(server.Handler)
                h.read_json = lambda: pl
                h.client_address = ("127.0.0.1", 1234)
                h.headers = {"X-Shop-Pin": pin} if pin else {}
                sent = {}
                h.send_json = lambda obj, status=200: sent.update(
                    obj, _status=status)
                return h, sent
            # 1) Customer request: pending, ZERO AI calls yet.
            h, sent = mk_handler(payload)
            h.handle_ai_request_create()
            assert sent["status"] == "pending", sent
            assert sent["ai_price_taka"] == 2, sent
            req_id = sent["request_id"]
            assert "corner" not in seen_ai  # AI not called
            # Preview without approval: blocked, still zero calls.
            h, sent2 = mk_handler({**payload, "ai_edit": True,
                                   "ai_request_id": req_id})
            try:
                h.handle_preview()
                raise AssertionError("preview should be blocked")
            except ValueError as e:
                assert "অনুমোদন" in str(e)
            assert "corner" not in seen_ai
            # 2) Shop approves (PIN): exactly one AI call.
            h, sent3 = mk_handler({}, pin="2468")
            h.handle_ai_decide(req_id, "approve")
            assert sent3["status"] == "done", sent3
            # Approve again: idempotent, no second call.
            seen_ai.clear()
            h, sent3b = mk_handler({}, pin="2468")
            h.handle_ai_decide(req_id, "approve")
            assert sent3b["status"] == "done"
            assert "corner" not in seen_ai, "second AI call!"
            # 3) Preview with approved request: sheet + price +2.
            h, sent = mk_handler({**payload, "ai_edit": True,
                                  "ai_request_id": req_id})
            h.handle_preview()
            assert sent["ai_edit"] is True
            assert sent["photo_price_taka"] == 20, sent
            assert sent["ai_price_taka"] == 2, sent
            assert sent["price_taka"] == 22, sent
            folder = server.PREVIEWS / sent["preview_id"]
            meta = json.loads((folder / "meta.json").read_text())
            assert meta["ai_edit"]["order"] == \
                "background_first_then_ai"
            assert meta["ai_edit"]["background"] == "light_blue"
            assert meta["ai_edit"]["background_hex"] == "#add8f0"
            assert (folder / "single_bg.jpg").is_file()
            assert (folder / "single_ai.jpg").is_file()
            assert (folder / "sheet.jpg").is_file()
            assert (folder / "sheet.pdf").is_file()
            # restore seen_ai for assertions below via audit
            audit = aisec.AUDIT_PATH.read_text()
            assert audit.count('"ai_call"') == 1, audit
    finally:
        se.remove_background = real_remove
        ore.edit_image = real_edit
        os.environ.pop("OPENROUTER_API_KEY", None)
        os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
    # (AI-input assertions live in test_ai_security.py; here the
    # audit proved exactly one call for the approved request.)
    # Background removal ran exactly once (before AI), never after.
    assert calls["remove_bg"] == 1, calls

    print("ALL MOCK TESTS PASS (no real key, no network)")


if __name__ == "__main__":
    main()

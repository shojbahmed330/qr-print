#!/usr/bin/env python3
"""Mock test: OpenAI provider option — NO real key, NO network.
Run: .venv/bin/python tests/test_openai_provider.py"""
import base64
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "AI_PROVIDER"):
    os.environ.pop(k, None)
import openrouter_edit as ore  # noqa: E402

FAKE = b"\xff\xd8\xff" + b"x" * 500
OUT = b"\xff\xd8\xff" + b"y" * 600


class FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def main():
    # only OpenAI key set -> provider auto = openai
    os.environ["OPENAI_API_KEY"] = "sk-test-not-real"
    assert ore.provider() == "openai", ore.provider()
    assert ore.configured() is True
    assert ore.model_name() == "gpt-image-1"

    seen = {}

    def fake_open(req, timeout=None):
        seen["url"] = req.full_url
        seen["ctype"] = req.headers.get("Content-type", "")
        seen["auth"] = req.headers.get("Authorization", "")
        seen["body"] = req.data
        return FakeResp({"data": [{"b64_json":
                                    base64.b64encode(OUT).decode()}]})

    edited, info = ore.edit_image(
        FAKE, opener=fake_open, background_name="হালকা নীল",
        background_hex="#add8f0")
    assert edited == OUT
    assert info["provider"] == "openai" and info["model"] == "gpt-image-1"
    assert seen["url"] == "https://api.openai.com/v1/images/edits"
    assert seen["ctype"].startswith("multipart/form-data; boundary=")
    assert seen["auth"] == "Bearer sk-test-not-real"
    body = seen["body"]
    assert b'name="model"' in body and b"gpt-image-1" in body
    assert b'name="image"; filename="photo.jpg"' in body
    assert b"#add8f0" in body and FAKE in body
    assert b"sk-test-not-real" not in body  # key only in header

    # explicit provider wins over auto
    os.environ["OPENROUTER_API_KEY"] = "or-test"
    os.environ["AI_PROVIDER"] = "openai"
    assert ore.provider() == "openai"
    os.environ["AI_PROVIDER"] = "openrouter"
    assert ore.provider() == "openrouter"
    assert ore.model_name() == ore.DEFAULT_MODEL

    # no key for chosen provider -> not configured, Bangla error
    os.environ.pop("OPENROUTER_API_KEY")
    assert ore.configured() is False
    try:
        ore.edit_image(FAKE, opener=fake_open)
        raise AssertionError("should raise")
    except ValueError as e:
        assert "চালু নেই" in str(e)
    print("PASS openai provider (mock): auto/explicit, multipart edits, "
          "key header-only, fail-closed")


if __name__ == "__main__":
    main()

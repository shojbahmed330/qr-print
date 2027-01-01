#!/usr/bin/env python3
"""Image-edit model selector tests (fake env, NO paid call).

Covers: catalog/default unchanged, Settings dropdown + custom id,
saved choice drives openrouter_edit.model_name(), estimate/cap
estimate unchanged per catalog model, Approve payload (shop only)
names the model that will edit, queue card renders it.
Run: .venv/bin/python tests/test_image_model_selector.py
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import desktop_app as d
import openrouter_edit as ore
import server


class CatalogTests(unittest.TestCase):
    def test_default_unchanged_and_first(self):
        self.assertEqual(ore.DEFAULT_MODEL, "openai/gpt-image-2")
        self.assertEqual(ore.IMAGE_MODELS[0]["id"],
                         ore.DEFAULT_MODEL)
        ids = [m["id"] for m in ore.IMAGE_MODELS]
        self.assertEqual(len(ids), len(set(ids)))
        for needle in ("google/gemini-3.1-flash-image",
                       "google/gemini-3.1-flash-lite-image",
                       "google/gemini-3-pro-image"):
            self.assertIn(needle, ids)

    def test_label_and_custom(self):
        self.assertIn("Gemini", ore.image_model_label(
            "google/gemini-3.1-flash-image"))
        self.assertIn("vendor/x",
                      ore.image_model_label("vendor/x"))

    def test_estimate_unchanged_for_catalog(self):
        # Cap estimate must not move when operator picks another
        # catalog model (task: estimate/cap unchanged).
        for m in ore.IMAGE_MODELS:
            env = {"AI_PROVIDER": "openrouter",
                   "OPENROUTER_IMAGE_MODEL": m["id"]}
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(ore.model_name(), m["id"])
                self.assertEqual(ore.estimate_cost_usd(), 0.02,
                                 m["id"])

    def test_request_shape_default_and_gemini(self):
        env = {"AI_PROVIDER": "openrouter",
               "OPENROUTER_IMAGE_MODEL": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            req = ore.build_request(b"x" * 200)
            self.assertEqual(req["model"], ore.DEFAULT_MODEL)
            self.assertEqual(req["output_format"], "jpeg")
        env["OPENROUTER_IMAGE_MODEL"] = \
            "google/gemini-3.1-flash-image"
        with mock.patch.dict(os.environ, env, clear=False):
            req = ore.build_request(b"x" * 200)
            self.assertEqual(req["model"],
                             "google/gemini-3.1-flash-image")
            # Gemini rejects unsupported params: none sent.
            self.assertNotIn("output_format", req)
            self.assertIn("input_references", req)


class SettingsUiTests(unittest.TestCase):
    def test_dropdown_custom_and_note_in_settings(self):
        html = d.SETTINGS_HTML
        for needle in ('<select id="openrouter_model"',
                       'id="openrouter_model_custom"',
                       'id="openrouter_model_note"',
                       "ছবি এডিটের model (OpenRouter)",
                       "fillImageModel", "imageModelChoice",
                       "নিজের model (custom id লিখুন)"):
            self.assertIn(needle, html, needle)

    def test_image_model_settings_effective(self):
        env = {"OPENROUTER_IMAGE_MODEL":
               "google/gemini-3.1-flash-image"}
        with mock.patch.dict(os.environ, env, clear=False):
            info = d.image_model_settings()
        self.assertEqual(info["effective_model"],
                         "google/gemini-3.1-flash-image")
        self.assertIn("Gemini", info["effective_label"])
        self.assertEqual(
            [m["id"] for m in info["models"]],
            [m["id"] for m in ore.IMAGE_MODELS])
        with mock.patch.dict(os.environ,
                             {"OPENROUTER_IMAGE_MODEL": ""},
                             clear=False):
            self.assertEqual(
                d.image_model_settings()["effective_model"],
                ore.DEFAULT_MODEL)


class ApprovePayloadTests(unittest.TestCase):
    META = {"request_id": "ai-0123456789abcdef",
            "status": "pending", "preset": "passport_shop",
            "background": "white", "count": 4,
            "photo_price_taka": 20, "ai_price_taka": 2,
            "created_at": "2026-12-31 05:00:00",
            "expires_epoch": 0, "cached": False,
            "ai_binding": "x", "error": None}

    def test_shop_payload_names_model_customer_does_not(self):
        env = {"AI_PROVIDER": "openrouter",
               "OPENROUTER_IMAGE_MODEL":
               "google/gemini-3.1-flash-image"}
        with mock.patch.dict(os.environ, env, clear=False):
            shop = server._ai_req_public(dict(self.META),
                                         shop=True)
            customer = server._ai_req_public(dict(self.META))
        self.assertEqual(shop["ai_model"],
                         "google/gemini-3.1-flash-image")
        self.assertIn("Gemini", shop["ai_model_label"])
        self.assertEqual(shop["ai_provider"], "openrouter")
        self.assertNotIn("ai_model", customer)

    def test_queue_card_renders_model(self):
        html = (BASE / "static" / "queue.html").read_text(
            encoding="utf-8")
        self.assertIn("ছবি এডিট হবে এই model দিয়ে", html)
        self.assertIn("req.ai_model_label", html)
        self.assertNotIn(".innerHTML", html)


class SaveRoundTripTests(unittest.TestCase):
    def test_saved_choice_effective_and_invalid_refused(self):
        code = r"""
import os, sys
sys.path.insert(0, os.environ["PPQ_BASE"])
import desktop_app as d
import openrouter_edit as ore
cfg = d.load_desktop_config(); cfg["mock_print"] = True
eng = d.Engine(cfg); eng.port = 18769
api = d.Api(eng)
api._wizard_save({"shop_name": "Test", "shop_pin": "2468",
                  "ai_provider": "openrouter",
                  "api_key": "sk-or-fake",
                  "cloud_url": "", "cloud_shop_id": ""})
r = api.save_settings({
    "ai_provider": "openrouter",
    "openrouter_model": "google/gemini-3.1-flash-image",
    "port": 18769})
assert r.startswith("Save"), r
s = api.get_settings()
assert s["openrouter_model"] == \
    "google/gemini-3.1-flash-image", s["openrouter_model"]
assert s["image_models"]["effective_model"] == \
    "google/gemini-3.1-flash-image", s["image_models"]
assert ore.model_name() == "google/gemini-3.1-flash-image"
# custom id saves too
r = api.save_settings({
    "ai_provider": "openrouter",
    "openrouter_model": "vendor/my-image-model",
    "port": 18769})
assert r.startswith("Save"), r
assert ore.model_name() == "vendor/my-image-model"
# invalid id refused, previous choice kept
r = api.save_settings({
    "ai_provider": "openrouter",
    "openrouter_model": "bad model with spaces",
    "port": 18769})
assert r.startswith("ভুল"), r
assert ore.model_name() == "vendor/my-image-model"
print("IMAGE-MODEL-SAVE-OK")
"""
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PHOTO_PRINT_HOME=tmp,
                       PPQ_BASE=str(BASE), HOME=tmp)
            for k in ("PHOTO_PRINT_SHOP_PIN", "OPENAI_API_KEY",
                      "OPENROUTER_API_KEY", "OPENROUTER_IMAGE_MODEL",
                      "AI_PROVIDER"):
                env.pop(k, None)
            r = subprocess.run(
                [sys.executable, "-c", code], capture_output=True,
                text=True, env=env, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("IMAGE-MODEL-SAVE-OK", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

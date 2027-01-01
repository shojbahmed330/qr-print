#!/usr/bin/env python3
"""Sprint 5 operator-tools UI tests (fake transport, NO real call).

Static checks on SHELL_HTML/TOOLS_HTML + Api PIN-gate behaviour +
full handwriting/voice flow through Api with a fake OpenRouter
transport. Run: .venv/bin/python tests/test_operator_ui.py
(also collectable by pytest if installed)
"""
import ast
import base64
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import desktop_app as d


def png_bytes(size=(800, 1000)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 235)).save(buf, "PNG")
    return buf.getvalue()


class FakeTransport:
    """Vision / voice / cleanup replies by payload shape. No network."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, headers, payload):
        self.calls.append(payload)
        content = payload["messages"][0]["content"]
        if isinstance(content, str):          # voice cleanup pass
            body = {"blocks": [{"type": "paragraph",
                                "text": "আমি বাংলায় বলছি।"}]}
            return self._reply(json.dumps(body, ensure_ascii=False))
        kinds = [part.get("type") for part in content]
        if "input_audio" in kinds:
            return self._reply("আমি বাংলায় বলছি।")
        prompt = content[0].get("text") or ""
        if "enlarged crop" in prompt:         # second pass: still unsure
            blocks = [{"type": "paragraph", "text": "অস্পষ্ট লাইন",
                       "confidence": 0.6, "uncertain": True,
                       "bbox": [0, 0, 1000, 1000]}]
        else:
            blocks = [
                {"type": "heading", "level": 1, "text": "প্রথম অধ্যায়",
                 "confidence": 0.97, "bbox": [50, 40, 950, 120]},
                {"type": "paragraph", "text": "অস্পষ্ট লাইন",
                 "confidence": 0.5, "uncertain": True,
                 "bbox": [50, 140, 950, 300]},
            ]
        return self._reply(json.dumps({"blocks": blocks},
                                      ensure_ascii=False))

    @staticmethod
    def _reply(text):
        return {"choices": [{"message": {"content": text}}],
                "usage": {"cost": 0.01}}


class StaticUiTests(unittest.TestCase):
    def test_shell_button_opens_tools(self):
        self.assertIn("হাতে লেখা / বলে লিখুন", d.SHELL_HTML)
        self.assertIn("open_operator_tools", d.SHELL_HTML)

    def test_tools_tabs_and_sections(self):
        html = d.TOOLS_HTML
        for needle in ("tab_hw", "tab_vc", "হাতে লেখা", "বলে লিখুন",
                       "hw_name", "hw_note", "vc_name", "vc_note",
                       "hw_files", "multiple", "dropzone", "hw_pages",
                       "hw_estimate", "hw_confirm_btn",
                       "খরচ নিশ্চিত করে শুরু করুন",
                       "vc_estimate", "vc_confirm_btn",
                       "খরচ নিশ্চিত করে লেখা বানান"):
            self.assertIn(needle, html, needle)

    def test_upload_dragdrop_and_chunked_bridge(self):
        html = d.TOOLS_HTML
        for needle in ("FileReader", "readAsDataURL", "dragover",
                       "drop", "op_upload_begin", "op_upload_chunk",
                       "op_upload_finish", "SLICE"):
            self.assertIn(needle, html, needle)

    def test_side_by_side_review_ids(self):
        html = d.TOOLS_HTML
        for needle in ('id="review_wrap"', 'id="review_image"',
                       'id="review_blocks"', 'id="uncertain_list"',
                       "op_page_image", "op_update_block",
                       "op_resolve_block", "uncertain"):
            self.assertIn(needle, html, needle)
        # image left / blocks right in one grid
        self.assertIn("grid-template-columns:1fr 1fr", html)

    def test_export_buttons_and_print_gate_warning(self):
        html = d.TOOLS_HTML
        self.assertGreaterEqual(html.count("Word (.docx) বানান"), 2)
        self.assertGreaterEqual(html.count("PDF বানান"), 2)
        self.assertIn("প্রিন্ট সতর্কতা", html)
        self.assertIn("hw_export_force_btn", html)
        self.assertIn("op_export", html)
        self.assertIn("op_voice_export", html)

    def test_voice_recorder(self):
        html = d.TOOLS_HTML
        for needle in ("MediaRecorder", "getUserMedia", "audio/webm",
                       "vc_record_btn", "vc_timer", "vc_chunks",
                       "vc_text", "op_voice_save_text",
                       "ondataavailable", "onstop"):
            self.assertIn(needle, html, needle)

    def test_no_ocr_word_in_ui(self):
        for html in (d.TOOLS_HTML, d.SHELL_HTML):
            cleaned = html.replace("OCR নয়", "")
            self.assertNotIn("OCR", cleaned)

    def test_every_tools_api_method_checks_pin_gate(self):
        src = (BASE / "desktop_app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        api_cls = next(n for n in ast.walk(tree)
                       if isinstance(n, ast.ClassDef) and n.name == "Api")
        checked = []
        for fn in api_cls.body:
            if isinstance(fn, ast.FunctionDef) and (
                    fn.name.startswith("op_")
                    or fn.name == "open_operator_tools"):
                segment = ast.get_source_segment(src, fn)
                self.assertIn("_tools_gate()", segment, fn.name)
                checked.append(fn.name)
        self.assertGreaterEqual(len(checked), 15)

    def test_js_calls_exist_on_api(self):
        names = set(re.findall(r"apiCall(?:T\(\d+,)?\('([a-z_]+)'",
                               d.TOOLS_HTML + d.SHELL_HTML))
        self.assertTrue(names)
        for name in names:
            self.assertTrue(hasattr(d.Api, name), name)

    def test_spec_hiddenimports(self):
        spec = (BASE / "PhotoPrintQR.spec").read_text(encoding="utf-8")
        self.assertIn('"operator_tools"', spec)
        self.assertIn('"docx_engine"', spec)

    def test_js_syntax_if_node_available(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        for html in (d.SHELL_HTML, d.TOOLS_HTML):
            js = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", delete=False,
                    encoding="utf-8") as fh:
                fh.write(js)
                path = fh.name
            try:
                proc = subprocess.run([node, "--check", path],
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                os.unlink(path)


class ApiGateAndFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self._patches = [
            mock.patch.object(d, "HOME", home),
            mock.patch.object(d, "SECRETS_PATH", home / "secrets.json"),
            mock.patch.object(d, "DESKTOP_CONFIG",
                              home / "desktop_config.json"),
            mock.patch.object(d, "APP_LOG", home / "app.log"),
            mock.patch.dict(os.environ),
        ]
        for patcher in self._patches:
            patcher.start()
        os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
        os.environ.pop("OPENROUTER_API_KEY", None)
        engine = SimpleNamespace(cfg={}, port=0, cloud_sync=None,
                                 agent_status="", cloud_status="")
        self.api = d.Api(engine)
        self.shown = []
        self.api._show_window = (
            lambda kind, title, html, **kw: self.shown.append(kind))

    def tearDown(self):
        timer = getattr(self.api, "_expiry_timer", None)
        if timer is not None:
            timer.cancel()
        for patcher in reversed(self._patches):
            patcher.stop()
        self.tmp.cleanup()

    def unlock_with_pin(self):
        os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
        result = self.api.open_operator_tools()
        self.assertTrue(result["ok"] and result["pin_required"])
        self.assertEqual(self.shown, ["pin"])
        self.assertEqual(self.api._pin_next, "tools")
        self.assertIn("ঠিক নয়",
                      self.api.verify_settings_pin("0000"))
        self.assertNotIn("tools", self.shown)
        self.assertIn("ঠিক আছে",
                      self.api.verify_settings_pin("2468"))
        self.assertEqual(self.shown, ["pin", "tools"])
        self.assertEqual(self.api._pin_next, "settings")

    def upload(self, job_id, filename, raw, kind, duration=0):
        begin = self.api.op_upload_begin(job_id, filename, kind)
        self.assertTrue(begin["ok"], begin)
        b64 = base64.b64encode(raw).decode("ascii")
        for seq, i in enumerate(range(0, len(b64), 100)):
            chunk = self.api.op_upload_chunk(
                begin["upload_id"], seq, b64[i:i + 100])
            self.assertTrue(chunk["ok"], chunk)
        return self.api.op_upload_finish(begin["upload_id"], duration)

    def wait_run(self, job_id):
        deadline = time.time() + 15
        while time.time() < deadline:
            result = self.api.op_get_job(job_id)
            self.assertTrue(result["ok"], result)
            if not result["run"]["running"]:
                return result
            time.sleep(0.05)
        self.fail("worker thread did not finish")

    def test_no_pin_tools_never_open(self):
        result = self.api.open_operator_tools()
        self.assertFalse(result["ok"])
        self.assertIn("PIN বসান", result["error_bn"])
        self.assertEqual(self.shown, [])
        # every op_* method refuses without a PIN, whatever the args
        for name in dir(self.api):
            if not name.startswith("op_"):
                continue
            fn = getattr(self.api, name)
            params = [p for p in inspect.signature(fn).parameters
                      .values()
                      if p.default is inspect.Parameter.empty]
            out = fn(*(["x"] * len(params)))
            self.assertFalse(out["ok"], name)
            self.assertIn("PIN বসান", out["error_bn"], name)

    def test_pin_locked_then_unlock_opens_tools(self):
        os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
        locked = self.api.op_list_jobs()
        self.assertFalse(locked["ok"])
        self.assertIn("PIN", locked["error_bn"])
        self.unlock_with_pin()
        listed = self.api.op_list_jobs()
        self.assertTrue(listed["ok"], listed)
        # default store lives under HOME/operator-tools
        self.assertTrue(
            (Path(self.tmp.name) / "operator-tools").is_dir())

    def test_handwriting_flow_fake_transport(self):
        self.unlock_with_pin()
        transport = FakeTransport()
        self.api._op_transport = transport
        created = self.api.op_create_job("রহিমের থিসিস", "অঙ্ক আছে",
                                         "handwriting")
        self.assertTrue(created["ok"], created)
        job_id = created["job"]["id"]
        up1 = self.upload(job_id, "page1.png", png_bytes(), "page")
        self.assertTrue(up1["ok"], up1)
        self.assertEqual(len(up1["job"]["pages"]), 1)
        up2 = self.upload(job_id, "page2.png", png_bytes(), "page")
        ids = [p["id"] for p in up2["job"]["pages"]]
        reordered = self.api.op_reorder_pages(job_id, ids[::-1])
        self.assertTrue(reordered["ok"], reordered)
        removed = self.api.op_remove_page(job_id, ids[0])
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(len(removed["job"]["pages"]), 1)

        estimate = self.api.op_estimate(job_id)
        self.assertTrue(estimate["ok"], estimate)
        est = estimate["estimate"]
        self.assertEqual(est["pages"], 1)
        self.assertGreater(est["est_taka"], 0)
        # wrong confirmation: no thread, no AI call
        refused = self.api.op_start(job_id, "wrong-confirmation")
        self.assertFalse(refused["ok"])
        self.assertEqual(transport.calls, [])
        started = self.api.op_start(job_id, est["confirmation_id"])
        self.assertTrue(started["ok"] and started["started"], started)
        done = self.wait_run(job_id)
        self.assertEqual(done["run"]["summary"]["done"], 1)
        self.assertEqual(len(done["uncertain"]), 1)
        self.assertGreaterEqual(len(transport.calls), 2)  # +2nd pass

        page = done["job"]["pages"][0]
        image = self.api.op_page_image(job_id, page["id"])
        self.assertTrue(image["ok"], image)
        self.assertTrue(image["img"].startswith(
            "data:image/jpeg;base64,"))
        # print gate: export refuses while uncertain unresolved
        blocked = self.api.op_export(job_id, False)
        self.assertFalse(blocked["ok"])
        self.assertIn("অস্পষ্ট", blocked["error_bn"])
        uncertain = done["uncertain"][0]
        updated = self.api.op_update_block(
            job_id, page["id"], uncertain["block_id"],
            {"text": "ঠিক করা লাইন"})
        self.assertTrue(updated["ok"], updated)
        resolved = self.api.op_resolve_block(
            job_id, page["id"], uncertain["block_id"], "ঠিক করা লাইন")
        self.assertTrue(resolved["ok"], resolved)
        exported = self.api.op_export(job_id, False)
        self.assertTrue(exported["ok"], exported)
        self.assertTrue(Path(exported["export"]["docx_path"]).is_file())
        self.assertTrue(Path(exported["export"]["pdf_path"]).is_file())
        self.assertIn("warnings", exported["export"])

    def test_voice_flow_fake_transport(self):
        self.unlock_with_pin()
        transport = FakeTransport()
        self.api._op_transport = transport
        created = self.api.op_create_job("চিঠি", "", "voice")
        self.assertTrue(created["ok"], created)
        job_id = created["job"]["id"]
        up = self.upload(job_id, "voice-1.webm", b"fake-webm-audio",
                         "audio", duration=30)
        self.assertTrue(up["ok"], up)
        self.assertEqual(len(up["job"]["chunks"]), 1)
        estimate = self.api.op_voice_estimate(job_id)
        self.assertTrue(estimate["ok"], estimate)
        est = estimate["estimate"]
        self.assertEqual(est["chunks"], 1)
        self.assertGreater(est["est_taka"], 0)
        refused = self.api.op_voice_transcribe(job_id, "nope")
        self.assertFalse(refused["ok"])
        self.assertEqual(transport.calls, [])
        started = self.api.op_voice_transcribe(
            job_id, est["confirmation_id"])
        self.assertTrue(started["ok"] and started["started"], started)
        done = self.wait_run(job_id)
        self.assertIn("বলছি", done["job"]["voice_text"])
        saved = self.api.op_voice_save_text(
            job_id, "# শিরোনাম\n\nআমি বাংলায় বলছি।")
        self.assertTrue(saved["ok"], saved)
        exported = self.api.op_voice_export(job_id, False)
        self.assertTrue(exported["ok"], exported)
        self.assertTrue(Path(exported["export"]["docx_path"]).is_file())
        self.assertTrue(Path(exported["export"]["pdf_path"]).is_file())

    def test_relock_and_expiry_closes_tools(self):
        self.unlock_with_pin()
        fake_win = SimpleNamespace(
            destroyed=False,
            destroy=lambda: setattr(fake_win, "destroyed", True))
        self.api._windows["tools"] = fake_win
        self.api._settings_unlocked_until = time.time() - 1
        locked = self.api.op_list_jobs()
        self.assertFalse(locked["ok"])
        self.api._expire_unlock()
        self.assertTrue(fake_win.destroyed)
        self.assertNotIn("tools", self.api._windows)
        again = self.api.open_operator_tools()
        self.assertTrue(again["ok"] and again["pin_required"])




class ModelChoiceTests(ApiGateAndFlowTests):
    """Model dropdown: saved in settings, used + shown in estimate."""

    def test_static_model_dropdowns(self):
        for needle in ('id="hw_model"', 'id="vc_model"',
                       'id="hw_model_custom"',
                       'id="vc_model_custom"', "op_get_models",
                       "op_save_models", "Model সেভ করুন",
                       "বাছাই করা model"):
            self.assertIn(needle, d.TOOLS_HTML, needle)
        for needle in ('id="operator_vision_model"',
                       'id="operator_voice_model"',
                       'id="operator_vision_custom_model"',
                       'id="operator_voice_custom_model"'):
            self.assertIn(needle, d.SETTINGS_HTML, needle)

    def test_save_models_persists_and_estimate_uses_it(self):
        self.unlock_with_pin()
        models = self.api.op_get_models()
        self.assertTrue(models["ok"], models)
        vision_ids = [m["id"] for m in
                      models["models"]["vision"]["models"]]
        self.assertEqual(vision_ids, [
            "google/gemini-2.5-flash",
            "qwen/qwen3-vl-235b-a22b-instruct",
            "google/gemini-3-flash-preview",
            "deepseek/deepseek-v4-flash-vision-exp"])
        self.assertEqual(
            models["models"]["vision"]["effective_model"],
            "google/gemini-2.5-flash")

        created = self.api.op_create_job("থিসিস", "", "handwriting")
        job_id = created["job"]["id"]
        self.upload(job_id, "page1.png", png_bytes(), "page")
        est1 = self.api.op_estimate(job_id)["estimate"]
        self.assertEqual(est1["model"], "google/gemini-2.5-flash")
        self.assertEqual(est1["est_taka_per_page"], 3.00)

        saved = self.api.op_save_models({
            "operator_vision_model":
                "qwen/qwen3-vl-235b-a22b-instruct",
            "operator_vision_custom_model": "",
            "operator_voice_model":
                "google/gemini-3-flash-preview",
            "operator_voice_custom_model": ""})
        self.assertTrue(saved["ok"], saved)
        # persisted in settings file + visible via get_settings
        cfg = json.loads((Path(self.tmp.name)
                          / "desktop_config.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(cfg["operator_vision_model"],
                         "qwen/qwen3-vl-235b-a22b-instruct")
        settings = self.api.get_settings()
        self.assertEqual(
            settings["operator_models"]["vision"]
            ["effective_model"],
            "qwen/qwen3-vl-235b-a22b-instruct")
        self.assertEqual(
            settings["operator_models"]["voice"]
            ["effective_model"],
            "google/gemini-3-flash-preview")

        est2 = self.api.op_estimate(job_id)["estimate"]
        self.assertEqual(est2["model"],
                         "qwen/qwen3-vl-235b-a22b-instruct")
        self.assertEqual(est2["model_label"], "Qwen3 VL 235B")
        self.assertEqual(est2["est_taka_per_page"], 1.20)
        # old confirmation no longer matches the new model
        self.assertNotEqual(est1["confirmation_id"],
                            est2["confirmation_id"])
        refused = self.api.op_start(job_id,
                                    est1["confirmation_id"])
        self.assertFalse(refused["ok"])

        # fake transport receives the SELECTED model, no real call
        transport = FakeTransport()
        self.api._op_transport = transport
        started = self.api.op_start(job_id,
                                    est2["confirmation_id"])
        self.assertTrue(started["ok"], started)
        self.wait_run(job_id)
        self.assertTrue(transport.calls)
        self.assertTrue(all(
            c["model"] == "qwen/qwen3-vl-235b-a22b-instruct"
            for c in transport.calls))

    def test_custom_model_and_invalid_refused(self):
        self.unlock_with_pin()
        bad = self.api.op_save_models({
            "operator_vision_model": "custom",
            "operator_vision_custom_model": "not a model!"})
        self.assertFalse(bad["ok"])
        self.assertIn("Model", bad["error_bn"])
        # nothing saved on refusal
        self.assertEqual(d.selected_operator_model("vision"),
                         "google/gemini-2.5-flash")
        ok = self.api.op_save_models({
            "operator_vision_model": "custom",
            "operator_vision_custom_model": "vendor/my-vision-1"})
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(d.selected_operator_model("vision"),
                         "vendor/my-vision-1")
        # voice untouched by a vision-only save
        self.assertEqual(d.selected_operator_model("voice"),
                         "google/gemini-2.5-flash")

    def test_voice_estimate_shows_selected_model(self):
        self.unlock_with_pin()
        saved = self.api.op_save_models({
            "operator_voice_model":
                "google/gemini-3-flash-preview",
            "operator_voice_custom_model": ""})
        self.assertTrue(saved["ok"], saved)
        created = self.api.op_create_job("চিঠি", "", "voice")
        job_id = created["job"]["id"]
        self.upload(job_id, "voice-1.webm", b"fake-webm-audio",
                    "audio", duration=60)
        est = self.api.op_voice_estimate(job_id)["estimate"]
        self.assertEqual(est["model"],
                         "google/gemini-3-flash-preview")
        self.assertEqual(est["model_label"], "Gemini 3 Flash")
        self.assertEqual(est["est_taka_per_minute"], 2.00)
        transport = FakeTransport()
        self.api._op_transport = transport
        started = self.api.op_voice_transcribe(
            job_id, est["confirmation_id"])
        self.assertTrue(started["ok"], started)
        self.wait_run(job_id)
        self.assertTrue(all(
            c["model"] == "google/gemini-3-flash-preview"
            for c in transport.calls))

    def test_settings_save_roundtrips_models(self):
        self.unlock_with_pin()
        msg = self.api.save_settings({
            "operator_vision_model":
                "deepseek/deepseek-v4-flash-vision-exp",
            "operator_vision_custom_model": "",
            "operator_voice_model": "custom",
            "operator_voice_custom_model": "vendor/audio-1"})
        self.assertIn("Save হয়েছে", msg)
        settings = self.api.get_settings()
        self.assertEqual(settings["operator_vision_model"],
                         "deepseek/deepseek-v4-flash-vision-exp")
        self.assertEqual(
            settings["operator_models"]["voice"]
            ["effective_model"], "vendor/audio-1")
        bad = self.api.save_settings({
            "operator_vision_model": "custom",
            "operator_vision_custom_model": ""})
        self.assertTrue(bad.startswith("ভুল"), bad)
        # refused save changed nothing
        self.assertEqual(d.selected_operator_model("vision"),
                         "deepseek/deepseek-v4-flash-vision-exp")

if __name__ == "__main__":
    unittest.main(verbosity=2)

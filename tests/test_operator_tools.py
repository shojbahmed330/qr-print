#!/usr/bin/env python3
"""Sprint 2+4 operator_tools tests (fake transport, NO real paid call).

Run: python3 tests/test_operator_tools.py
     (also collectable by pytest if installed)
"""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np
from PIL import Image, ImageFilter

import operator_tools
from operator_tools import JobStore, OperatorError


def noise_png(seed=1, size=(800, 1000)):
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (size[1], size[0]), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, "L").convert("RGB").save(buf, "PNG")
    return buf.getvalue()


def solid_png(value, size=(800, 1000)):
    buf = io.BytesIO()
    Image.new("RGB", size, (value, value, value)).save(buf, "PNG")
    return buf.getvalue()


def blurred_png(size=(800, 1000)):
    arr = np.indices((size[1], size[0])).sum(axis=0) // 8 % 2 * 255
    img = Image.fromarray(arr.astype(np.uint8), "L").convert("RGB")
    buf = io.BytesIO()
    img.filter(ImageFilter.GaussianBlur(6)).save(buf, "PNG")
    return buf.getvalue()


def response(blocks, cost=0.01):
    body = {"choices": [{"message": {"content": json.dumps(
        {"blocks": blocks}, ensure_ascii=False)}}]}
    if cost is not None:
        body["usage"] = {"cost": cost}
    return body


GOOD_BLOCKS = [
    {"type": "heading", "level": 1, "text": "প্রথম অধ্যায়",
     "confidence": 0.97, "bbox": [50, 40, 950, 120]},
    {"type": "paragraph", "text": "বাংলা লেখা بِسْمِ ٱللَّهِ $x^2+1$",
     "confidence": 0.93, "bbox": [50, 140, 950, 300]},
    {"type": "math", "latex": r"2^{4^{6}} = \frac{\sqrt{x}}{2}",
     "confidence": 0.95, "bbox": [300, 320, 700, 420]},
]


class FakeTransport:
    """Records calls; replies from a queue or a handler. Never network."""

    def __init__(self, replies=None, handler=None):
        self.replies = list(replies or [])
        self.handler = handler
        self.calls = []

    def __call__(self, url, headers, payload):
        self.calls.append((url, dict(headers),
                           json.loads(json.dumps(payload))))
        if self.handler is not None:
            return self.handler(len(self.calls), payload)
        if not self.replies:
            raise AssertionError("unexpected extra Vision call")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class OperatorToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # No real key/model may leak in from the environment.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("OPENROUTER", "OPERATOR_"))}
        self.env_patch = mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.store = JobStore(self.root)

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def make_job(self, images, name="রহিমের থিসিস"):
        job = self.store.create_job(name, note="৫০ পাতা")
        self.store.add_pages(
            job["id"],
            [(f"page{i + 1}.png", data) for i, data in enumerate(images)])
        return job["id"]

    # -- confirmation gate ------------------------------------------------
    def test_confirm_gate_no_call_without_matching_confirmation(self):
        job_id = self.make_job([noise_png(1)])
        fake = FakeTransport([response(GOOD_BLOCKS)])
        for bad in (None, "", "wrong-confirmation"):
            with self.assertRaises(OperatorError):
                self.store.start(job_id, bad, transport=fake)
        self.assertEqual(fake.calls, [])          # zero paid calls
        est = self.store.estimate(job_id)
        self.assertEqual(est["pages"], 1)
        self.assertEqual(est["billable_pages"], 1)
        self.assertGreater(est["est_taka"], 0)
        self.assertEqual(fake.calls, [])          # estimate never calls
        # Adding a page after the estimate invalidates the confirmation.
        self.store.add_pages(job_id, [("page2.png", noise_png(2))])
        with self.assertRaises(OperatorError):
            self.store.start(job_id, est["confirmation_id"], transport=fake)
        self.assertEqual(fake.calls, [])
        # Fresh estimate -> matching confirmation -> works.
        est2 = self.store.estimate(job_id)
        fake.replies = [response(GOOD_BLOCKS), response(GOOD_BLOCKS)]
        summary = self.store.start(
            job_id, est2["confirmation_id"], transport=fake)
        self.assertEqual(summary["done"], 2)
        self.assertEqual(len(fake.calls), 2)
        url, headers, payload = fake.calls[0]
        self.assertEqual(
            url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(payload["model"],
                         "google/gemini-2.5-flash")
        content = payload["messages"][0]["content"]
        self.assertTrue(content[1]["image_url"]["url"].startswith(
            "data:image/png;base64,"))
        self.assertIn("confidence", content[0]["text"])
        self.assertIn("bbox", content[0]["text"])
        self.assertNotIn("Authorization", headers)   # no key in tests

    def test_model_env_changes_confirmation_and_payload(self):
        job_id = self.make_job([noise_png(3)])
        est = self.store.estimate(job_id)
        with mock.patch.dict(os.environ,
                             {"OPENROUTER_VISION_MODEL": "openai/gpt-5.4-nano"}):
            store2 = JobStore(self.root)
            fake = FakeTransport([response(GOOD_BLOCKS)])
            with self.assertRaises(OperatorError):   # old confirmation dead
                store2.start(job_id, est["confirmation_id"], transport=fake)
            self.assertEqual(fake.calls, [])
            est2 = store2.estimate(job_id)
            store2.start(job_id, est2["confirmation_id"], transport=fake)
            self.assertEqual(fake.calls[0][2]["model"], "openai/gpt-5.4-nano")

    def test_no_key_no_default_transport_call(self):
        job_id = self.make_job([noise_png(4)])
        est = self.store.estimate(job_id)
        with self.assertRaises(OperatorError) as ctx:
            self.store.start(job_id, est["confirmation_id"])  # transport=None
        self.assertIn("key", str(ctx.exception))
        page = self.store.get_job(job_id)["pages"][0]
        self.assertEqual(page["state"], "pending")

    def test_key_never_persisted(self):
        job_id = self.make_job([noise_png(5)])
        est = self.store.estimate(job_id)
        fake = FakeTransport([response(GOOD_BLOCKS)])
        with mock.patch.dict(os.environ,
                             {"OPENROUTER_API_KEY": "sk-test-SECRET"}):
            self.store.start(job_id, est["confirmation_id"], transport=fake)
        self.assertEqual(fake.calls[0][1]["Authorization"],
                         "Bearer sk-test-SECRET")
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".docx"):
                self.assertNotIn(b"sk-test-SECRET", path.read_bytes(),
                                 str(path))

    # -- cache --------------------------------------------------------------
    def test_cache_second_job_same_image_no_call(self):
        img = noise_png(6)
        job1 = self.make_job([img])
        fake = FakeTransport([response(GOOD_BLOCKS)])
        self.store.start(job1, self.store.estimate(job1)["confirmation_id"],
                         transport=fake)
        self.assertEqual(len(fake.calls), 1)
        job2 = self.make_job([img], name="আবার একই পাতা")
        est = self.store.estimate(job2)
        self.assertEqual(est["billable_pages"], 0)
        self.assertEqual(est["cached_pages"], 1)
        self.assertEqual(est["est_taka"], 0)
        summary = self.store.start(job2, est["confirmation_id"],
                                   transport=fake)
        self.assertEqual(len(fake.calls), 1)      # still no second call
        self.assertEqual(summary["cached"], 1)
        page = self.store.get_job(job2)["pages"][0]
        self.assertEqual(page["state"], "done")
        self.assertEqual(page["blocks"][0]["text"], "প্রথম অধ্যায়")
        self.assertEqual(self.store.daily_usage()["calls"], 1)

    # -- resume after restart ----------------------------------------------
    def test_resume_running_to_pending_done_not_recalled(self):
        job_id = self.make_job([noise_png(7), noise_png(8)])
        est = self.store.estimate(job_id)
        crash = FakeTransport([response(GOOD_BLOCKS),
                               KeyboardInterrupt()])   # power cut mid-call
        with self.assertRaises(KeyboardInterrupt):
            self.store.start(job_id, est["confirmation_id"], transport=crash)
        states = [p["state"] for p in self.store.get_job(job_id)["pages"]]
        self.assertEqual(states, ["done", "running"])
        store2 = JobStore(self.root)               # restart
        states = [p["state"] for p in store2.get_job(job_id)["pages"]]
        self.assertEqual(states, ["done", "pending"])
        fake = FakeTransport([response(GOOD_BLOCKS)])
        summary = store2.start(job_id, est["confirmation_id"],
                               transport=fake)
        self.assertEqual(len(fake.calls), 1)       # only the pending page
        self.assertEqual(summary["done"], 1)
        states = [p["state"] for p in store2.get_job(job_id)["pages"]]
        self.assertEqual(states, ["done", "done"])

    def test_page_error_then_retry(self):
        job_id = self.make_job([noise_png(9)])
        est = self.store.estimate(job_id)
        bad = FakeTransport([{"error": {"message": "nope"}}])
        summary = self.store.start(job_id, est["confirmation_id"],
                                   transport=bad)
        self.assertEqual(summary["errors"], 1)
        page = self.store.get_job(job_id)["pages"][0]
        self.assertEqual(page["state"], "error")
        self.assertTrue(page["error"])             # Bangla message stored
        fake = FakeTransport([response(GOOD_BLOCKS)])
        self.store.start(job_id, est["confirmation_id"], transport=fake)
        self.assertEqual(
            self.store.get_job(job_id)["pages"][0]["state"], "done")

    # -- daily cap / budget ---------------------------------------------------
    def test_daily_budget_fails_closed_before_call(self):
        store = JobStore(self.root, est_taka_per_page=1.20,
                         daily_budget_taka=2.00)
        job = store.create_job("বাজেট পরীক্ষা")
        store.add_pages(job["id"], [("a.png", noise_png(10)),
                                    ("b.png", noise_png(11))])
        est = store.estimate(job["id"])
        fake = FakeTransport([response(GOOD_BLOCKS, cost=0.01),
                              response(GOOD_BLOCKS, cost=0.01)])
        with self.assertRaises(OperatorError) as ctx:
            store.start(job["id"], est["confirmation_id"], transport=fake)
        self.assertIn("বাজেট", str(ctx.exception))
        self.assertEqual(len(fake.calls), 1)       # 2nd call never made
        pages = store.get_job(job["id"])["pages"]
        self.assertEqual([p["state"] for p in pages], ["done", "pending"])
        usage = store.daily_usage()
        self.assertEqual(usage["calls"], 1)
        self.assertAlmostEqual(usage["spent_taka"], 1.20)  # 0.01 USD * 120

    def test_daily_call_cap_and_estimate_ledger(self):
        store = JobStore(self.root, daily_cap_calls=1)
        job = store.create_job("ক্যাপ পরীক্ষা")
        store.add_pages(job["id"], [("a.png", noise_png(12)),
                                    ("b.png", noise_png(13))])
        est = store.estimate(job["id"])
        # No usage.cost returned -> estimate recorded in the ledger.
        fake = FakeTransport([response(GOOD_BLOCKS, cost=None),
                              response(GOOD_BLOCKS, cost=None)])
        with self.assertRaises(OperatorError):
            store.start(job["id"], est["confirmation_id"], transport=fake)
        self.assertEqual(len(fake.calls), 1)
        ledger = json.loads(
            (self.root / "operator_vision_ledger.json").read_text("utf-8"))
        self.assertEqual(len(ledger["entries"]), 1)
        entry = ledger["entries"][0]
        self.assertTrue(entry["estimated"])
        self.assertAlmostEqual(entry["cost_taka"],
                               store.est_taka_per_page)
        self.assertNotIn("প্রথম অধ্যায়", json.dumps(ledger,
                                                     ensure_ascii=False))

    # -- second pass / uncertain ---------------------------------------------
    def test_second_pass_crop_fixes_low_confidence(self):
        low = [{"type": "paragraph", "text": "অস্পষ্ট লেখা",
                "confidence": 0.40, "bbox": [100, 100, 900, 300],
                "uncertain": True}]
        fixed = [{"type": "paragraph", "text": "ঠিক লেখা এখানে",
                  "confidence": 0.96, "bbox": [0, 0, 1000, 1000]}]
        job_id = self.make_job([noise_png(14)])
        fake = FakeTransport([response(low), response(fixed)])
        summary = self.store.start(
            job_id, self.store.estimate(job_id)["confirmation_id"],
            transport=fake)
        self.assertEqual(len(fake.calls), 2)       # first + crop re-read
        first_img = fake.calls[0][2]["messages"][0]["content"][1]
        crop_img = fake.calls[1][2]["messages"][0]["content"][1]
        self.assertNotEqual(first_img["image_url"]["url"],
                            crop_img["image_url"]["url"])
        self.assertIn("crop", fake.calls[1][2]["messages"][0]
                      ["content"][0]["text"])
        self.assertEqual(summary["uncertain"], 0)
        block = self.store.get_job(job_id)["pages"][0]["blocks"][0]
        self.assertEqual(block["text"], "ঠিক লেখা এখানে")
        self.assertTrue(block["second_pass"])
        self.assertFalse(block["uncertain"])
        self.assertEqual(block["bbox"], [100, 100, 900, 300])

    def test_uncertain_blocks_export_gate_and_resolve(self):
        low = [{"type": "paragraph", "text": "[অস্পষ্ট] শব্দ",
                "confidence": 0.30, "bbox": [100, 100, 900, 300]}]
        still_low = [{"type": "paragraph", "text": "[অস্পষ্ট] শব্দ",
                      "confidence": 0.35, "bbox": [0, 0, 1000, 1000],
                      "uncertain": True}]
        job_id = self.make_job([noise_png(15)])
        fake = FakeTransport([response(low), response(still_low)])
        self.store.start(
            job_id, self.store.estimate(job_id)["confirmation_id"],
            transport=fake)
        uncertain = self.store.uncertain_blocks(job_id)
        self.assertEqual(len(uncertain), 1)
        self.assertEqual(uncertain[0]["page_number"], 1)
        with self.assertRaises(OperatorError) as ctx:
            self.store.export(job_id)
        self.assertIn("অস্পষ্ট", str(ctx.exception))
        forced = self.store.export(job_id, force=True)
        self.assertEqual(forced["uncertain"], 1)
        self.assertTrue(Path(forced["docx_path"]).exists())
        # Operator fixes it against the original page, then export is clean.
        self.store.resolve_uncertain(
            job_id, uncertain[0]["page_id"], uncertain[0]["block_id"],
            text="ঠিক করা শব্দ")
        self.assertEqual(self.store.uncertain_blocks(job_id), [])
        out = self.store.export(job_id)
        self.assertEqual(out["uncertain"], 0)

    def test_update_block(self):
        job_id = self.make_job([noise_png(16)])
        fake = FakeTransport([response(GOOD_BLOCKS)])
        self.store.start(
            job_id, self.store.estimate(job_id)["confirmation_id"],
            transport=fake)
        page = self.store.get_job(job_id)["pages"][0]
        block = self.store.update_block(
            job_id, page["id"], page["blocks"][0]["id"],
            text="সংশোধিত শিরোনাম")
        self.assertEqual(block["text"], "সংশোধিত শিরোনাম")
        with self.assertRaises(OperatorError):
            self.store.update_block(job_id, page["id"],
                                    page["blocks"][0]["id"], bogus=1)

    # -- export ----------------------------------------------------------------
    def test_export_docx_pdf(self):
        job_id = self.make_job([noise_png(17), noise_png(18)])
        fake = FakeTransport([response(GOOD_BLOCKS),
                              response(GOOD_BLOCKS)])
        with self.assertRaises(OperatorError):     # unfinished pages
            self.store.export(job_id)
        self.store.start(
            job_id, self.store.estimate(job_id)["confirmation_id"],
            transport=fake)
        out = self.store.export(job_id)
        docx, pdf = Path(out["docx_path"]), Path(out["pdf_path"])
        self.assertTrue(docx.exists() and docx.stat().st_size > 0)
        self.assertTrue(pdf.exists() and pdf.stat().st_size > 0)
        self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
        self.assertIn(out["pdf_method"],
                      ("word-com", "pymupdf-fallback",
                       "stdlib-fallback-no-pymupdf"))
        with zipfile.ZipFile(docx) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("প্রথম অধ্যায়", document)
        self.assertIn("m:oMath", document)         # real OMML equation

    # -- upload quality / limits / order --------------------------------------
    def test_quality_warnings_bangla(self):
        job = self.store.create_job("মান পরীক্ষা")
        added = self.store.add_pages(job["id"], [
            ("dark.png", solid_png(10)),
            ("blur.png", blurred_png()),
            ("good.png", noise_png(19)),
        ])
        self.assertTrue(any("অন্ধকার" in w for w in added[0]["warnings"]))
        self.assertTrue(any("১ নম্বর" in w for w in added[0]["warnings"]))
        self.assertTrue(any("ঝাপসা" in w for w in added[1]["warnings"]))
        self.assertEqual(added[2]["warnings"], [])

    def test_batch_limit_50(self):
        job = self.store.create_job("ব্যাচ পরীক্ষা")
        tiny = solid_png(200, size=(64, 64))
        with self.assertRaises(OperatorError) as ctx:
            self.store.add_pages(
                job["id"], [(f"p{i}.png", tiny) for i in range(51)])
        self.assertIn("50", str(ctx.exception))
        self.assertEqual(self.store.get_job(job["id"])["pages"], [])
        added = self.store.add_pages(
            job["id"], [(f"p{i}.png", tiny) for i in range(50)])
        self.assertEqual(len(added), 50)
        # More pages may follow in another batch (plan: ভাগে ভাগে).
        self.store.add_pages(job["id"], [("extra.png", tiny)])
        self.assertEqual(len(self.store.get_job(job["id"])["pages"]), 51)

    def test_reorder_and_remove(self):
        job_id = self.make_job([noise_png(20), noise_png(21),
                                noise_png(22)])
        pages = self.store.get_job(job_id)["pages"]
        ids = [p["id"] for p in pages]
        job = self.store.reorder_pages(job_id, [ids[2], ids[0], ids[1]])
        self.assertEqual([p["id"] for p in job["pages"]],
                         [ids[2], ids[0], ids[1]])
        with self.assertRaises(OperatorError):
            self.store.reorder_pages(job_id, [ids[0], ids[1]])
        job = self.store.remove_page(job_id, ids[0])
        self.assertEqual([p["id"] for p in job["pages"]], [ids[2], ids[1]])
        with self.assertRaises(OperatorError):
            self.store.remove_page(job_id, "no-such-page")

    def test_invalid_inputs_bangla(self):
        with self.assertRaises(OperatorError):
            self.store.create_job("  ")
        job = self.store.create_job("ভুল পরীক্ষা")
        with self.assertRaises(OperatorError):
            self.store.estimate(job["id"])         # no pages yet
        with self.assertRaises(OperatorError):
            self.store.add_pages(job["id"], [("x.png", b"not an image")])
        with self.assertRaises(OperatorError):
            self.store.get_job("no-such-job")

    # -- retention --------------------------------------------------------------
    def test_purge_old_keeps_ledger(self):
        past = datetime.now(timezone.utc) - timedelta(days=90)
        old_store = JobStore(self.root, now_fn=lambda: past)
        old_job = old_store.create_job("পুরোনো কাজ")
        old_store.add_pages(old_job["id"], [("a.png", noise_png(23))])
        fake = FakeTransport([response(GOOD_BLOCKS)])
        old_store.start(
            old_job["id"],
            old_store.estimate(old_job["id"])["confirmation_id"],
            transport=fake)
        new_job = self.store.create_job("নতুন কাজ")
        result = self.store.purge_old(30)
        self.assertEqual(result["purged"], [old_job["id"]])
        self.assertFalse((self.root / "jobs" / old_job["id"]).exists())
        self.assertTrue((self.root / "jobs" / new_job["id"]).exists())
        self.assertTrue(
            (self.root / "operator_vision_ledger.json").exists())
        self.assertEqual(self.store.purge_old(30)["count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

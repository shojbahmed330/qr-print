#!/usr/bin/env python3
"""Sprint 3 voice dictation tests (fake transport, NO real paid call).

Run: python3 tests/test_voice_dictation.py
     (also collectable by pytest if installed)
"""
import base64
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from operator_tools import JobStore, OperatorError


def audio_reply(text, cost=0.001):
    body = {"choices": [{"message": {"content": text}}]}
    if cost is not None:
        body["usage"] = {"cost": cost}
    return body


def cleanup_reply(blocks, cost=0.0005):
    return audio_reply(json.dumps({"blocks": blocks},
                                  ensure_ascii=False), cost=cost)


RAW = "আমার নাম রহিম আমি ঢাকায় থাকি প্রতিদিন সকালে হাঁটি"
CLEAN_BLOCKS = [
    {"type": "heading", "level": 1, "text": "আমার নাম রহিম"},
    {"type": "paragraph",
     "text": "আমি ঢাকায় থাকি। প্রতিদিন সকালে হাঁটি।"},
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
            raise AssertionError("unexpected extra OpenRouter call")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def audio_calls(self):
        return [c for c in self.calls
                if isinstance(c[2]["messages"][0]["content"], list)]

    def cleanup_calls(self):
        return [c for c in self.calls
                if isinstance(c[2]["messages"][0]["content"], str)]


class VoiceDictationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("OPENROUTER", "OPERATOR_"))}
        self.env_patch = mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.store = JobStore(self.root)

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def make_voice_job(self, chunks=(("a.wav", b"fake-wav-1", 60),),
                       name="রহিমের বলা লেখা", store=None):
        store = store or self.store
        job = store.create_voice_job(name)
        for filename, data, duration in chunks:
            store.add_audio_chunk(job["id"], filename, data, duration)
        return job["id"]

    def transcribe_ok(self, job_id, store=None, raw=RAW,
                      blocks=CLEAN_BLOCKS):
        store = store or self.store
        fake = FakeTransport([audio_reply(raw), cleanup_reply(blocks)])
        summary = store.transcribe(
            job_id, store.estimate_voice(job_id)["confirmation_id"],
            transport=fake)
        return summary, fake

    # -- job / chunk basics -------------------------------------------------
    def test_voice_job_kind_and_chunk_persisted(self):
        job = self.store.create_voice_session("বলে লিখুন পরীক্ষা")
        self.assertEqual(job["kind"], "voice")
        self.assertEqual(job["status"], "draft")
        chunk = self.store.add_audio_chunk(
            job["id"], "rec.MP3", b"fake-mp3", 12.5)
        self.assertEqual(chunk["format"], "mp3")
        self.assertEqual(chunk["state"], "pending")
        stored = (self.root / "jobs" / job["id"] / "audio"
                  / chunk["stored"])
        self.assertEqual(stored.read_bytes(), b"fake-mp3")
        reloaded = JobStore(self.root).get_job(job["id"])
        self.assertEqual(reloaded["chunks"][0]["sha256"],
                         chunk["sha256"])
        self.assertEqual(reloaded["status"], "ready")
        # Voice and handwriting jobs do not mix.
        with self.assertRaises(OperatorError):
            self.store.add_pages(job["id"], [("p.png", b"x")])
        hand = self.store.create_job("হাতে লেখা")
        self.assertEqual(hand["kind"], "handwriting")
        with self.assertRaises(OperatorError):
            self.store.add_audio_chunk(hand["id"], "a.wav", b"x", 5)
        with self.assertRaises(OperatorError):
            self.store.estimate_voice(hand["id"])

    def test_invalid_chunk_inputs_bangla(self):
        job_id = self.make_voice_job(chunks=())
        for filename, data, duration in (
                ("a.flac", b"x", 5), ("a.wav", b"", 5),
                ("a.wav", b"x", 0), ("a.wav", b"x", -3),
                ("a.wav", b"x", "abc"), ("noext", b"x", 5)):
            with self.assertRaises(OperatorError):
                self.store.add_audio_chunk(job_id, filename, data,
                                           duration)
        self.assertEqual(self.store.get_job(job_id)["chunks"], [])
        with self.assertRaises(OperatorError):
            self.store.estimate_voice(job_id)      # no audio yet
        with self.assertRaises(OperatorError):
            self.store.transcribe(job_id, "whatever",
                                  transport=FakeTransport())

    def test_all_audio_formats(self):
        chunks = [(f"a{i}.{ext}", f"fake-{ext}".encode(), 10)
                  for i, ext in enumerate(
                      ("wav", "mp3", "webm", "m4a", "ogg"))]
        job_id = self.make_voice_job(chunks)
        words = "এক দুই তিন চার পাঁচ"

        def handler(_n, payload):
            if isinstance(payload["messages"][0]["content"], list):
                return audio_reply(words.split()[
                    len([c for c in fake.calls
                         if isinstance(
                             c[2]["messages"][0]["content"],
                             list)]) - 1])
            return cleanup_reply(
                [{"type": "paragraph", "text": words + "।"}])

        fake = FakeTransport(handler=handler)
        summary = self.store.transcribe(
            job_id,
            self.store.estimate_voice(job_id)["confirmation_id"],
            transport=fake)
        self.assertEqual(summary["done"], 5)
        formats = [c[2]["messages"][0]["content"][1]
                   ["input_audio"]["format"] for c in fake.audio_calls()]
        self.assertEqual(formats, ["wav", "mp3", "webm", "m4a", "ogg"])

    # -- confirmation gate ----------------------------------------------------
    def test_confirm_gate_no_call_without_matching_confirmation(self):
        job_id = self.make_voice_job()
        fake = FakeTransport([audio_reply(RAW),
                              cleanup_reply(CLEAN_BLOCKS)])
        for bad in (None, "", "wrong-confirmation"):
            with self.assertRaises(OperatorError):
                self.store.transcribe(job_id, bad, transport=fake)
        self.assertEqual(fake.calls, [])           # zero paid calls
        est = self.store.estimate_voice(job_id)
        self.assertEqual(est["kind"], "voice")
        self.assertEqual(est["billable_chunks"], 1)
        self.assertEqual(est["billable_duration_sec"], 60)
        self.assertGreater(est["est_taka"], 0)
        self.assertEqual(est["model"], "google/gemini-2.5-flash")
        self.assertEqual(est["text_model"],
                         "google/gemini-2.5-flash")
        self.assertEqual(fake.calls, [])           # estimate never calls
        # Adding a chunk after the estimate kills the confirmation.
        self.store.add_audio_chunk(job_id, "b.wav", b"fake-wav-2", 30)
        with self.assertRaises(OperatorError):
            self.store.transcribe(job_id, est["confirmation_id"],
                                  transport=fake)
        self.assertEqual(fake.calls, [])
        # Fresh estimate -> matching confirmation -> works.
        est2 = self.store.estimate_voice(job_id)
        fake.replies = [audio_reply(RAW), audio_reply("আরও কথা"),
                        cleanup_reply(CLEAN_BLOCKS)]
        summary = self.store.transcribe(
            job_id, est2["confirmation_id"], transport=fake)
        self.assertEqual(summary["done"], 2)
        url, headers, payload = fake.calls[0]
        self.assertEqual(
            url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(payload["model"],
                         "google/gemini-2.5-flash")
        content = payload["messages"][0]["content"]
        self.assertIn("হুবহু", content[0]["text"])   # Bangla verbatim ask
        self.assertEqual(content[1]["type"], "input_audio")
        self.assertEqual(content[1]["input_audio"]["format"], "wav")
        self.assertEqual(
            base64.b64decode(content[1]["input_audio"]["data"]),
            b"fake-wav-1")
        self.assertNotIn("Authorization", headers)   # no key in tests
        # Cleanup call: text model, punctuation/headings only.
        cleanup_payload = fake.cleanup_calls()[0][2]
        self.assertEqual(cleanup_payload["model"],
                         "google/gemini-2.5-flash")
        prompt = cleanup_payload["messages"][0]["content"]
        self.assertIn("অর্থ বদলাবেন না", prompt)
        self.assertIn(RAW, prompt)

    def test_model_env_changes_confirmation_and_payload(self):
        job_id = self.make_voice_job()
        est = self.store.estimate_voice(job_id)
        with mock.patch.dict(os.environ, {
                "OPENROUTER_AUDIO_MODEL": "openai/gpt-audio-mini",
                "OPENROUTER_TEXT_MODEL": "openai/gpt-5.4-nano"}):
            store2 = JobStore(self.root)
            fake = FakeTransport([audio_reply(RAW),
                                  cleanup_reply(CLEAN_BLOCKS)])
            with self.assertRaises(OperatorError):  # old confirmation dead
                store2.transcribe(job_id, est["confirmation_id"],
                                  transport=fake)
            self.assertEqual(fake.calls, [])
            est2 = store2.estimate_voice(job_id)
            self.assertEqual(est2["model"], "openai/gpt-audio-mini")
            store2.transcribe(job_id, est2["confirmation_id"],
                              transport=fake)
            self.assertEqual(fake.audio_calls()[0][2]["model"],
                             "openai/gpt-audio-mini")
            self.assertEqual(fake.cleanup_calls()[0][2]["model"],
                             "openai/gpt-5.4-nano")

    def test_no_key_no_default_transport_call(self):
        job_id = self.make_voice_job()
        est = self.store.estimate_voice(job_id)
        with self.assertRaises(OperatorError) as ctx:
            self.store.transcribe(job_id, est["confirmation_id"])
        self.assertIn("key", str(ctx.exception))
        chunk = self.store.get_job(job_id)["chunks"][0]
        self.assertEqual(chunk["state"], "pending")

    def test_key_never_persisted(self):
        job_id = self.make_voice_job()
        fake = FakeTransport([audio_reply(RAW),
                              cleanup_reply(CLEAN_BLOCKS)])
        with mock.patch.dict(os.environ,
                             {"OPENROUTER_API_KEY": "sk-test-SECRET"}):
            self.store.transcribe(
                job_id,
                self.store.estimate_voice(job_id)["confirmation_id"],
                transport=fake)
        for _url, headers, _payload in fake.calls:
            self.assertEqual(headers["Authorization"],
                             "Bearer sk-test-SECRET")
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".docx"):
                self.assertNotIn(b"sk-test-SECRET", path.read_bytes(),
                                 str(path))
        ledger = json.loads(
            (self.root / "operator_vision_ledger.json").read_text("utf-8"))
        self.assertNotIn("রহিম", json.dumps(ledger, ensure_ascii=False))

    # -- cleanup blocks / fallback ---------------------------------------------
    def test_cleanup_blocks_and_text(self):
        job_id = self.make_voice_job()
        summary, fake = self.transcribe_ok(job_id)
        self.assertEqual(summary["cleanup_state"], "done")
        self.assertEqual(summary["blocks"], CLEAN_BLOCKS)
        self.assertEqual(summary["raw_text"], RAW)
        self.assertTrue(summary["text"].startswith("# আমার নাম রহিম"))
        self.assertIn("ঢাকায় থাকি।", summary["text"])
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["warnings"], [])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["voice_blocks"], CLEAN_BLOCKS)
        # Ledger: same file, kind=voice, both stages, actual costs.
        ledger = json.loads(
            (self.root / "operator_vision_ledger.json").read_text("utf-8"))
        self.assertEqual([e["kind"] for e in ledger["entries"]],
                         ["voice", "voice"])
        self.assertEqual([e["stage"] for e in ledger["entries"]],
                         ["transcribe", "cleanup"])
        self.assertAlmostEqual(self.store.daily_usage()["spent_taka"],
                               0.0015 * 120)
        # Re-transcribe is a no-op: no calls, same blocks.
        fake2 = FakeTransport()
        again = self.store.transcribe(
            job_id,
            self.store.estimate_voice(job_id)["confirmation_id"],
            transport=fake2)
        self.assertEqual(fake2.calls, [])
        self.assertEqual(again["blocks"], CLEAN_BLOCKS)
        self.assertEqual(self.store.estimate_voice(job_id)["est_taka"], 0)

    def test_cleanup_failure_falls_back_to_raw_blocks(self):
        for bad_cleanup in (
                {"error": {"message": "nope"}},
                audio_reply("JSON নয় এমন উত্তর"),
                cleanup_reply([{"type": "paragraph",
                                "text": "সম্পূর্ণ অন্য লেখা"}])):
            with self.subTest(bad=bad_cleanup):
                store = JobStore(self.root / str(abs(hash(
                    json.dumps(bad_cleanup, ensure_ascii=False,
                               sort_keys=True)))))
                job_id = self.make_voice_job(store=store)
                fake = FakeTransport([audio_reply(RAW), bad_cleanup])
                summary = store.transcribe(
                    job_id,
                    store.estimate_voice(job_id)["confirmation_id"],
                    transport=fake)
                self.assertEqual(summary["cleanup_state"], "fallback")
                self.assertEqual(summary["blocks"],
                                 [{"type": "paragraph", "text": RAW}])
                self.assertEqual(summary["text"], RAW)
                self.assertTrue(any("হুবহু" in w
                                    for w in summary["warnings"]))
                out = store.export_voice(job_id)   # still exportable
                self.assertTrue(Path(out["docx_path"]).exists())
                self.assertTrue(any("গুছিয়ে" in w
                                    for w in out["warnings"]))

    def test_chunk_error_then_retry(self):
        job_id = self.make_voice_job()
        est = self.store.estimate_voice(job_id)
        bad = FakeTransport([{"error": {"message": "nope"}}])
        summary = self.store.transcribe(
            job_id, est["confirmation_id"], transport=bad)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(len(bad.calls), 1)        # no cleanup on partial
        chunk = self.store.get_job(job_id)["chunks"][0]
        self.assertEqual(chunk["state"], "error")
        self.assertTrue(chunk["error"])            # Bangla message stored
        fake = FakeTransport([audio_reply(RAW),
                              cleanup_reply(CLEAN_BLOCKS)])
        summary = self.store.transcribe(
            job_id, est["confirmation_id"], transport=fake)
        self.assertEqual(summary["cleanup_state"], "done")
        self.assertEqual(
            self.store.get_job(job_id)["chunks"][0]["state"], "done")

    # -- cache / resume ---------------------------------------------------------
    def test_cache_second_job_same_audio_no_call(self):
        job1 = self.make_voice_job()
        _summary, fake = self.transcribe_ok(job1)
        self.assertEqual(len(fake.calls), 2)
        job2 = self.make_voice_job(name="আবার একই অডিও")
        est = self.store.estimate_voice(job2)
        self.assertEqual(est["billable_chunks"], 0)
        self.assertEqual(est["cached_chunks"], 1)
        self.assertEqual(est["est_taka"], 0)       # cleanup cached too
        fake2 = FakeTransport()
        summary = self.store.transcribe(
            job2, est["confirmation_id"], transport=fake2)
        self.assertEqual(fake2.calls, [])          # zero paid calls
        self.assertEqual(summary["cached"], 1)
        self.assertEqual(summary["blocks"], CLEAN_BLOCKS)
        self.assertEqual(self.store.daily_usage()["calls"], 2)

    def test_resume_running_to_pending_done_not_recalled(self):
        job_id = self.make_voice_job(
            (("a.wav", b"fake-wav-1", 60), ("b.wav", b"fake-wav-2", 60)))
        est = self.store.estimate_voice(job_id)
        crash = FakeTransport([audio_reply("প্রথম অংশের কথা"),
                               KeyboardInterrupt()])  # power cut mid-call
        with self.assertRaises(KeyboardInterrupt):
            self.store.transcribe(job_id, est["confirmation_id"],
                                  transport=crash)
        states = [c["state"]
                  for c in self.store.get_job(job_id)["chunks"]]
        self.assertEqual(states, ["done", "running"])
        store2 = JobStore(self.root)               # restart
        states = [c["state"] for c in store2.get_job(job_id)["chunks"]]
        self.assertEqual(states, ["done", "pending"])
        fake = FakeTransport([
            audio_reply("দ্বিতীয় অংশের কথা"),
            cleanup_reply([{"type": "paragraph",
                            "text": "প্রথম অংশের কথা। দ্বিতীয় অংশের কথা।"}])])
        summary = store2.transcribe(job_id, est["confirmation_id"],
                                    transport=fake)
        self.assertEqual(len(fake.audio_calls()), 1)  # only pending chunk
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["cleanup_state"], "done")
        states = [c["state"] for c in store2.get_job(job_id)["chunks"]]
        self.assertEqual(states, ["done", "done"])

    # -- daily cap / budget (same ledger) ---------------------------------------
    def test_daily_call_cap_fails_closed_before_call(self):
        store = JobStore(self.root, daily_cap_calls=1)
        job_id = self.make_voice_job(
            (("a.wav", b"fake-wav-1", 60), ("b.wav", b"fake-wav-2", 60)),
            store=store)
        fake = FakeTransport([audio_reply(RAW), audio_reply(RAW)])
        with self.assertRaises(OperatorError) as ctx:
            store.transcribe(
                job_id,
                store.estimate_voice(job_id)["confirmation_id"],
                transport=fake)
        self.assertIn("সীমা", str(ctx.exception))
        self.assertEqual(len(fake.calls), 1)       # 2nd call never made
        states = [c["state"] for c in store.get_job(job_id)["chunks"]]
        self.assertEqual(states, ["done", "pending"])
        ledger = json.loads(
            (self.root / "operator_vision_ledger.json").read_text("utf-8"))
        self.assertEqual(len(ledger["entries"]), 1)
        self.assertEqual(ledger["entries"][0]["kind"], "voice")

    def test_daily_budget_and_cleanup_cap_fallback(self):
        # Budget covers the chunk estimate but not cleanup: dictation
        # still lands as raw blocks, no call beyond the budget.
        store = JobStore(self.root, est_taka_per_minute=0.60,
                         cleanup_est_taka=0.20, daily_budget_taka=0.70)
        job_id = self.make_voice_job(store=store)
        fake = FakeTransport([audio_reply(RAW, cost=None),
                              cleanup_reply(CLEAN_BLOCKS)])
        summary = store.transcribe(
            job_id, store.estimate_voice(job_id)["confirmation_id"],
            transport=fake)
        self.assertEqual(len(fake.calls), 1)       # cleanup never sent
        self.assertEqual(summary["cleanup_state"], "fallback")
        self.assertEqual(summary["blocks"],
                         [{"type": "paragraph", "text": RAW}])
        self.assertTrue(any("বাজেট" in w for w in summary["warnings"]))
        # Estimate was recorded (no usage.cost returned).
        ledger = json.loads(
            (self.root / "operator_vision_ledger.json").read_text("utf-8"))
        self.assertTrue(ledger["entries"][0]["estimated"])
        self.assertAlmostEqual(ledger["entries"][0]["cost_taka"], 0.60)

    def test_zero_budget_no_calls(self):
        store = JobStore(self.root, daily_budget_taka=0)
        job_id = self.make_voice_job(store=store)
        fake = FakeTransport([audio_reply(RAW)])
        with self.assertRaises(OperatorError):
            store.transcribe(
                job_id,
                store.estimate_voice(job_id)["confirmation_id"],
                transport=fake)
        self.assertEqual(fake.calls, [])

    # -- edit / export ------------------------------------------------------------
    def test_update_voice_text_and_export(self):
        job_id = self.make_voice_job()
        with self.assertRaises(OperatorError):     # unfinished chunk
            self.store.export_voice(job_id)
        self.transcribe_ok(job_id)
        job = self.store.update_voice_text(
            job_id, "# সংশোধিত শিরোনাম\n\nপ্রথম অনুচ্ছেদ।\n\n"
                    "## ছোট শিরোনাম\n\nদ্বিতীয় অনুচ্ছেদ।")
        self.assertTrue(job["edited_by_operator"])
        self.assertEqual(job["voice_blocks"], [
            {"type": "heading", "level": 1, "text": "সংশোধিত শিরোনাম"},
            {"type": "paragraph", "text": "প্রথম অনুচ্ছেদ।"},
            {"type": "heading", "level": 2, "text": "ছোট শিরোনাম"},
            {"type": "paragraph", "text": "দ্বিতীয় অনুচ্ছেদ।"},
        ])
        with self.assertRaises(OperatorError):
            self.store.update_voice_text(job_id, "   ")
        # Edit survives a re-transcribe (no cleanup overwrite, no call).
        fake = FakeTransport()
        summary = self.store.transcribe(
            job_id,
            self.store.estimate_voice(job_id)["confirmation_id"],
            transport=fake)
        self.assertEqual(fake.calls, [])
        self.assertIn("সংশোধিত শিরোনাম", summary["text"])
        out = self.store.export_voice(job_id)
        docx, pdf = Path(out["docx_path"]), Path(out["pdf_path"])
        self.assertTrue(docx.exists() and docx.stat().st_size > 0)
        self.assertTrue(pdf.exists() and pdf.stat().st_size > 0)
        self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
        self.assertIn(out["pdf_method"],
                      ("word-com", "pymupdf-fallback",
                       "stdlib-fallback-no-pymupdf"))
        with zipfile.ZipFile(docx) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("সংশোধিত শিরোনাম", document)
        self.assertIn("দ্বিতীয় অনুচ্ছেদ", document)


if __name__ == "__main__":
    unittest.main(verbosity=2)

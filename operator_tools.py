#!/usr/bin/env python3
"""Sprint 2+3+4 core: operator jobs (desktop operator panel only).

Handwriting jobs (``kind="handwriting"``) and voice-dictation jobs
(``kind="voice"``) share this store, the confirmation gate, the cache
and the daily cap/budget ledger.  Voice: the operator adds recorded
audio chunks, sees an estimated cost, confirms, and only then are
chunks sent -- sequentially -- to OpenRouter (chat/completions,
``input_audio`` base64) for a verbatim Bangla transcript, followed by
one cleanup pass (punctuation/paragraphs/headings only, never a
meaning change) that returns heading/paragraph blocks.  If cleanup
fails for any reason the raw transcript blocks are kept, so dictation
is never lost.  Chunk transcripts and cleanup results are cached by
hash and persisted per chunk, so a restart resumes without re-paying
for finished chunks.  Export is .docx + .pdf via docx_engine.

Pipeline: operator creates a job, uploads page photos in batches of at
most 50, sees an estimated AI cost, confirms, and only then are pages
sent -- sequentially, one at a time -- to a paid Vision LLM on
OpenRouter (chat/completions, image_url data URI).  OCR is NEVER used
(owner's instruction 2026-12-31): the first read and the second read of
low-confidence regions both go through the same Vision LLM.

Safety / money rules baked in here:

* No confirmation, no call.  ``estimate()`` returns a confirmation id
  bound to the ordered page hashes + model; ``start()`` recomputes it
  and refuses (Bangla message, zero transport calls) on any mismatch,
  so adding/removing/reordering a page after the estimate, or changing
  the model, invalidates the old confirmation.
* Page states (pending/running/done/error) are persisted after every
  transition.  On restart a page left "running" (power cut mid-call)
  goes back to "pending"; "done" pages are never re-called.
* Cache by sha256(image)+model: the same page image in another job is
  served from cache with no API call and no charge.
* Separate daily ledger (``operator_vision_ledger.json`` -- not the
  AI-edit ledger): daily call cap + daily taka budget, checked BEFORE
  every call (fail closed).  Actual ``usage.cost`` is recorded when
  OpenRouter returns it, otherwise the per-call estimate.  The ledger
  holds only date/job/page/model/cost -- never page text, never the key.
* The API key comes from the OPENROUTER_API_KEY environment variable
  only, is sent only in the Authorization header, and is never logged
  or written to disk.  Model from OPENROUTER_VISION_MODEL (default
  ``google/gemini-2.5-flash`` -- stronger affordable paid vision (owner asked a step above Flash-Lite); final pick is
  the Sprint 0 sample test, hence env-configurable).
* Blocks with confidence < 0.75 get a second pass: the bbox region is
  cropped (padded, upscaled) and re-read by the same Vision LLM.  Still
  unsure -> marked uncertain; export refuses while uncertain blocks are
  unresolved unless the operator forces it (they stay highlighted in
  the .docx via docx_engine).
* Retention: ``purge_old(days)`` deletes old job folders (images +
  results); the cost ledger is kept.

Transport is injectable for tests: ``transport(url, headers, payload)``
must return the parsed JSON response dict.  The default transport uses
urllib against OpenRouter; tests pass a fake, so no real paid call is
ever made from the test suite.

All operator-facing error messages are in Bangla.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import math
import os
import re
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import docx_engine

__all__ = ["JobStore", "OperatorError", "MAX_BATCH_PAGES",
           "CONFIDENCE_THRESHOLD", "DEFAULT_MODEL",
           "AUDIO_FORMATS", "MAX_AUDIO_BYTES",
           "VISION_MODELS", "VOICE_MODELS", "CUSTOM_MODEL",
           "validate_model_id", "model_info", "model_label"]

MAX_BATCH_PAGES = 50            # per upload batch (plan: ৫০ পাতা একবারে)
CONFIDENCE_THRESHOLD = 0.75     # below this -> second pass / uncertain
DEFAULT_MODEL = "google/gemini-2.5-flash"
CUSTOM_MODEL = "custom"

# Operator-selectable OpenRouter models (desktop dropdown).  The
# per-page / per-minute figures are UPPER estimates for the confirm
# screen only (token prices checked 2026-12-31; Sprint 0 sample test
# pins the real per-page cost).  Custom ids fall back to the default
# estimate.  Voice: only models that accept audio input are listed;
# Qwen3 VL / DeepSeek Vision take images, not audio, so they are
# handwriting-only choices.
VISION_MODELS = [
    {"id": "google/gemini-2.5-flash",
     "label": "Gemini 2.5 Flash (default)",
     "est_taka_per_page": 3.00,
     "note": "বাংলা হাতে লেখায় এগিয়ে থাকার কথা; $0.30/$2.50 প্রতি 1M token"},
    {"id": "qwen/qwen3-vl-235b-a22b-instruct",
     "label": "Qwen3 VL 235B",
     "est_taka_per_page": 1.20,
     "note": "বড় vision model, দাম কম; $0.20/$0.88 প্রতি 1M token"},
    {"id": "google/gemini-3-flash-preview",
     "label": "Gemini 3 Flash",
     "est_taka_per_page": 4.00,
     "note": "এক ধাপ ভালো, খরচ বেশি; $0.50/$3.00 প্রতি 1M token"},
    {"id": "deepseek/deepseek-v4-flash-vision-exp",
     "label": "DeepSeek V4 Flash Vision",
     "est_taka_per_page": 1.00,
     "note": "experimental, ছবি ছোট করে পড়ে — ছোট লেখায় ঝুঁকি"},
]
VOICE_MODELS = [
    {"id": "google/gemini-2.5-flash",
     "label": "Gemini 2.5 Flash (default)",
     "est_taka_per_minute": 1.50,
     "note": "বাংলা voice-এর default"},
    {"id": "google/gemini-3-flash-preview",
     "label": "Gemini 3 Flash",
     "est_taka_per_minute": 2.00,
     "note": "এক ধাপ ভালো, খরচ বেশি"},
]
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/"
                          r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$")


def validate_model_id(model_id) -> str:
    """Clean OpenRouter model id or Bangla OperatorError.

    Ids look like ``vendor/model``; spaces/quotes/control characters
    are refused so a typo can never smuggle anything into a payload.
    """
    mid = str(model_id or "").strip()
    if not _MODEL_ID_RE.fullmatch(mid):
        raise OperatorError(
            "Model-এর নাম ঠিক নেই। OpenRouter-এর model id হুবহু "
            "লিখুন, যেমন google/gemini-2.5-flash — মাঝখানে ফাঁকা "
            "জায়গা রাখা যাবে না।")
    return mid


def model_info(model_id, catalog=VISION_MODELS):
    """Catalog entry for ``model_id`` or None (custom model)."""
    for entry in catalog:
        if entry["id"] == model_id:
            return dict(entry)
    return None


def model_label(model_id, catalog=VISION_MODELS) -> str:
    info = model_info(model_id, catalog)
    return info["label"] if info else f"নিজের model ({model_id})"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_PAGE_BYTES = 25 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
AUDIO_FORMATS = {"wav", "mp3", "webm", "m4a", "ogg"}   # input_audio format

_BLOCK_TYPES = {"heading", "paragraph", "list", "table", "math", "arabic"}
_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}

_PROMPT = """You are reading one photographed page of handwriting for a print shop.
The page may mix Bangla, Arabic (right-to-left) and mathematics.
Read EVERYTHING on the page faithfully, in reading order. Never invent
text you cannot see: if a word or symbol is truly unreadable, write
[অস্পষ্ট] in its place and set "uncertain": true for that block.
Arabic must keep its correct right-to-left order, also inside Bangla
sentences. Mathematics must be LaTeX: fractions \\frac{a}{b}, powers
including nested powers like 2^{4^{6}}, roots \\sqrt{x}, sums, integrals,
matrices. Inline math inside text goes between $...$; a standalone
equation is its own "math" block with a "latex" field.

Reply with ONLY a JSON object, no markdown fences, exactly this shape:
{"blocks": [
  {"type": "heading|paragraph|list|table|math|arabic",
   "text": "the text (heading/paragraph/arabic)",
   "level": 1,
   "latex": "LaTeX only, for type math",
   "items": ["..."], "ordered": false,
   "rows": [["cell", "cell"]], "header": true,
   "rtl": false,
   "confidence": 0.0,
   "bbox": [x0, y0, x1, y1],
   "uncertain": false}
]}
"confidence" is your honest 0..1 confidence for that block.
"bbox" is the block's region on the page, coordinates 0..1000
(x0,y0 top-left, x1,y1 bottom-right). Include bbox for every block."""

_SECOND_PASS_PROMPT = """This image is an enlarged crop of one region of a handwritten page
(Bangla / Arabic right-to-left / mathematics). Re-read ONLY this crop
very carefully. Nearby text for context: {context}
Never invent: if still unreadable, write [অস্পষ্ট] and set
"uncertain": true. Mathematics must be LaTeX (\\frac, nested powers
2^{{4^{{6}}}}, \\sqrt, matrices); inline math between $...$.
Reply with ONLY a JSON object, no markdown fences:
{{"blocks": [{{"type": "heading|paragraph|list|table|math|arabic",
  "text": "...", "latex": "...", "items": ["..."],
  "rows": [["..."]], "rtl": false,
  "confidence": 0.0, "bbox": [0, 0, 1000, 1000], "uncertain": false}}]}}"""

_VOICE_PROMPT = """এই অডিওতে যা বলা হয়েছে, হুবহু সেই কথাগুলোই বাংলায় লিখুন।
কিছু যোগ করবেন না, বাদ দেবেন না, সারসংক্ষেপ বা অনুবাদ করবেন না, নিজের
মতো করে বাক্য সাজাবেন না। আরবি কথা থাকলে আরবিতেই রাখুন, অঙ্কের কথা
যেভাবে বলা হয়েছে সেভাবেই লিখুন। কোনো শব্দ সত্যিই বোঝা না গেলে সেখানে
[অস্পষ্ট] লিখুন, অনুমান করে শব্দ বসাবেন না।
শুধু হুবহু লেখাটাই দিন; কোনো ভূমিকা, ব্যাখ্যা বা মন্তব্য দেবেন না।"""

_CLEANUP_PROMPT = """নিচের লেখাটি মুখে বলা কথা থেকে হুবহু তোলা। আপনি শুধু
গুছিয়ে দেবেন: দাঁড়ি-কমা ও যতিচিহ্ন বসানো, অনুচ্ছেদ ভাগ করা, আর যেখানে
স্পষ্ট শিরোনাম আছে সেখানে শিরোনাম করা — এর বাইরে কিছু নয়।
অর্থ বদলাবেন না: কোনো শব্দ যোগ, বাদ বা বদল করবেন না, বাক্য নতুন করে
সাজাবেন না, সারসংক্ষেপ করবেন না। [অস্পষ্ট] থাকলে হুবহু রেখে দিন।
শুধু একটি JSON object দিন, markdown fence নয়, ঠিক এই আকারে:
{"blocks": [
  {"type": "heading", "level": 1, "text": "শিরোনাম"},
  {"type": "paragraph", "text": "অনুচ্ছেদের লেখা"}
]}

লেখা:
{text}"""


class OperatorError(Exception):
    """Operator-facing error; message is always in Bangla."""


def _env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        raise OperatorError(
            f"সেটিংসে ভুল আছে: {name}-এর মান সংখ্যা হতে হবে।")


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        raise OperatorError(
            f"সেটিংসে ভুল আছে: {name}-এর মান পূর্ণসংখ্যা হতে হবে।")


def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise OperatorError("কাজটি খুঁজে পাওয়া যাচ্ছে না।")
    except (ValueError, UnicodeDecodeError):
        raise OperatorError("কাজের তথ্য নষ্ট হয়ে গেছে, পড়া যাচ্ছে না।")


class JobStore:
    """Filesystem-backed store for operator handwriting + voice jobs.

    Layout under ``root``::

        jobs/<job_id>/job.json        metadata, pages/chunks, blocks
        jobs/<job_id>/pages/<page_id>.jpg|png|webp   (handwriting)
        jobs/<job_id>/audio/<chunk_id>.wav|mp3|webm|m4a|ogg  (voice)
        jobs/<job_id>/export/<name>.docx / .pdf
        cache/<sha256(image+model)>.json   Vision results, no re-charge
        cache/voice-<sha256>.json          transcripts, no re-charge
        cache/voice-cleanup-<sha256>.json  cleanup blocks, no re-charge
        operator_vision_ledger.json   shared daily cap/budget ledger

    Config (constructor param wins, else env, else default):
    ``model`` (OPENROUTER_VISION_MODEL), ``est_taka_per_page``
    (OPERATOR_VISION_EST_TAKA_PER_PAGE, default 3.00 -- upper estimate for
    Gemini 2.5 Flash ($0.30/$2.50 per 1M vs Flash-Lite $0.10/$0.40); Sprint 0 will pin the real number),
    ``audio_model`` (OPENROUTER_AUDIO_MODEL, default
    ``google/gemini-2.5-flash``), ``text_model``
    (OPENROUTER_TEXT_MODEL, same default; voice cleanup pass),
    ``est_taka_per_minute`` (OPERATOR_VOICE_EST_TAKA_PER_MINUTE,
    default 1.50), ``cleanup_est_taka``
    (OPERATOR_VOICE_CLEANUP_EST_TAKA, default 0.50),
    ``usd_bdt_rate`` (USD_BDT_RATE, default 120),
    ``daily_cap_calls`` (OPERATOR_DAILY_CAP_CALLS, default 500),
    ``daily_budget_taka`` (OPERATOR_DAILY_BUDGET_TAKA, default 1000).
    A cap/budget of 0 means no calls at all (fail closed).  Voice and
    handwriting share the one daily ledger; voice entries carry
    ``kind="voice"`` (plus a ``stage`` of transcribe/cleanup).
    """

    def __init__(self, root, *, model=None, est_taka_per_page=None,
                 audio_model=None, text_model=None,
                 est_taka_per_minute=None, cleanup_est_taka=None,
                 usd_bdt_rate=None, daily_cap_calls=None,
                 daily_budget_taka=None, now_fn=None):
        self.root = Path(root)
        self.jobs_dir = self.root / "jobs"
        self.cache_dir = self.root / "cache"
        self.ledger_path = self.root / "operator_vision_ledger.json"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Overrides may be plain ids or zero-arg callables (the
        # desktop passes callables reading the saved settings, so
        # changing the model in the UI takes effect at once and
        # invalidates any earlier cost confirmation).
        self._model_override = model
        self._audio_model_override = audio_model
        self._text_model_override = text_model
        self._est_page_override = (
            float(est_taka_per_page) if est_taka_per_page is not None
            else None)
        self._est_minute_override = (
            float(est_taka_per_minute)
            if est_taka_per_minute is not None else None)
        self._cleanup_est_override = (
            float(cleanup_est_taka)
            if cleanup_est_taka is not None else None)
        self.usd_bdt_rate = (
            float(usd_bdt_rate) if usd_bdt_rate is not None
            else _env_float("USD_BDT_RATE", 120.0))
        self.daily_cap_calls = (
            int(daily_cap_calls) if daily_cap_calls is not None
            else _env_int("OPERATOR_DAILY_CAP_CALLS", 500))
        self.daily_budget_taka = (
            float(daily_budget_taka) if daily_budget_taka is not None
            else _env_float("OPERATOR_DAILY_BUDGET_TAKA", 1000.0))
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())
        self._lock = threading.Lock()
        self._running_jobs = set()
        self._resume_interrupted()

    # -- config ---------------------------------------------------------
    @staticmethod
    def _resolve(override, env_name) -> str:
        value = override() if callable(override) else override
        value = str(value or "").strip()
        if value:
            return validate_model_id(value)
        return (os.environ.get(env_name, "").strip()
                or DEFAULT_MODEL)

    @property
    def model(self) -> str:
        return self._resolve(self._model_override,
                             "OPENROUTER_VISION_MODEL")

    @property
    def audio_model(self) -> str:
        return self._resolve(self._audio_model_override,
                             "OPENROUTER_AUDIO_MODEL")

    @property
    def text_model(self) -> str:
        return self._resolve(self._text_model_override,
                             "OPENROUTER_TEXT_MODEL")

    # Estimates follow the SELECTED model (catalog upper estimate)
    # unless an explicit constructor/env figure was given.
    @property
    def est_taka_per_page(self) -> float:
        if self._est_page_override is not None:
            return self._est_page_override
        if os.environ.get("OPERATOR_VISION_EST_TAKA_PER_PAGE",
                          "").strip():
            return _env_float("OPERATOR_VISION_EST_TAKA_PER_PAGE",
                              3.00)
        info = model_info(self.model)
        return float(info["est_taka_per_page"]) if info else 3.00

    @est_taka_per_page.setter
    def est_taka_per_page(self, value):
        self._est_page_override = float(value)

    @property
    def est_taka_per_minute(self) -> float:
        if self._est_minute_override is not None:
            return self._est_minute_override
        if os.environ.get("OPERATOR_VOICE_EST_TAKA_PER_MINUTE",
                          "").strip():
            return _env_float("OPERATOR_VOICE_EST_TAKA_PER_MINUTE",
                              1.50)
        info = model_info(self.audio_model, VOICE_MODELS)
        return (float(info["est_taka_per_minute"]) if info
                else 1.50)

    @est_taka_per_minute.setter
    def est_taka_per_minute(self, value):
        self._est_minute_override = float(value)

    @property
    def cleanup_est_taka(self) -> float:
        if self._cleanup_est_override is not None:
            return self._cleanup_est_override
        return _env_float("OPERATOR_VOICE_CLEANUP_EST_TAKA", 0.50)

    @cleanup_est_taka.setter
    def cleanup_est_taka(self, value):
        self._cleanup_est_override = float(value)

    def _now(self) -> datetime:
        return self._now_fn()

    def _now_iso(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # -- persistence ----------------------------------------------------
    def _job_dir(self, job_id) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(job_id or "")):
            raise OperatorError("কাজের নম্বর ঠিক নেই।")
        return self.jobs_dir / str(job_id)

    def _load_job(self, job_id) -> dict:
        return _read_json(self._job_dir(job_id) / "job.json")

    def _save_job(self, job: dict) -> None:
        job["updated_at"] = self._now_iso()
        job["status"] = self._derive_status(job)
        with self._lock:
            _atomic_write_json(self._job_dir(job["id"]) / "job.json", job)

    @staticmethod
    def _derive_status(job: dict) -> str:
        if job.get("kind") == "voice":
            chunks = job.get("chunks") or []
            if not chunks:
                return "draft"
            states = [c.get("state") for c in chunks]
        else:
            pages = job.get("pages") or []
            if not pages:
                return "draft"
            states = [p.get("state") for p in pages]
        if "running" in states:
            return "processing"
        if all(s == "done" for s in states):
            return "done"
        if "error" in states and "pending" not in states:
            return "partial"
        if "done" in states or "error" in states:
            return "processing"
        return "ready"

    def _resume_interrupted(self) -> None:
        """Restart recovery: running -> pending; done stays done."""
        for job_json in sorted(self.jobs_dir.glob("*/job.json")):
            try:
                job = _read_json(job_json)
            except OperatorError:
                continue
            changed = False
            for page in job.get("pages") or []:
                if page.get("state") == "running":
                    page["state"] = "pending"
                    page["error"] = None
                    changed = True
            for chunk in job.get("chunks") or []:
                if chunk.get("state") == "running":
                    chunk["state"] = "pending"
                    chunk["error"] = None
                    changed = True
            cleanup = job.get("cleanup") or {}
            if cleanup.get("state") == "running":
                cleanup["state"] = "pending"
                job["cleanup"] = cleanup
                changed = True
            if changed:
                self._save_job(job)

    # -- jobs -----------------------------------------------------------
    def create_job(self, name, note="", kind="handwriting") -> dict:
        name = str(name or "").strip()
        if not name:
            raise OperatorError("কাজের নাম দিন (যেমন ক্রেতার নাম বা বিষয়)।")
        if kind not in ("handwriting", "voice"):
            raise OperatorError("কাজের ধরন ঠিক নেই।")
        job = {
            "id": uuid.uuid4().hex[:16],
            "name": name,
            "note": str(note or ""),
            "kind": kind,
            "created_at": self._now_iso(),
            "updated_at": self._now_iso(),
            "status": "draft",
            "pages": [],
        }
        if kind == "voice":
            job.update({
                "chunks": [],
                "raw_text": "",
                "voice_text": "",
                "voice_blocks": [],
                "cleanup": {"state": "pending", "raw_sha256": None,
                            "model": None, "error": None},
                "edited_by_operator": False,
            })
            (self._job_dir(job["id"]) / "audio").mkdir(parents=True,
                                                       exist_ok=True)
        else:
            (self._job_dir(job["id"]) / "pages").mkdir(parents=True,
                                                       exist_ok=True)
        self._save_job(job)
        return copy.deepcopy(job)

    def create_voice_job(self, name, note="") -> dict:
        """New voice-dictation job/session (``kind="voice"``)."""
        return self.create_job(name, note=note, kind="voice")

    # Same thing; the panel may call a dictation sitting a session.
    create_voice_session = create_voice_job

    @staticmethod
    def _require_kind(job: dict, kind: str) -> None:
        # Jobs saved before voice existed have no kind: handwriting.
        if (job.get("kind") or "handwriting") != kind:
            if kind == "voice":
                raise OperatorError(
                    "এটি বলে-লেখার কাজ নয়; বলে লিখতে নতুন ভয়েস কাজ খুলুন।")
            raise OperatorError(
                "এটি বলে-লেখার কাজ; এখানে পাতার ছবি দেওয়া যাবে না।")

    def get_job(self, job_id) -> dict:
        return copy.deepcopy(self._load_job(job_id))

    def list_jobs(self) -> list:
        jobs = []
        for job_json in sorted(self.jobs_dir.glob("*/job.json")):
            try:
                jobs.append(_read_json(job_json))
            except OperatorError:
                continue
        jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
        return copy.deepcopy(jobs)

    # -- pages ----------------------------------------------------------
    def add_pages(self, job_id, files) -> list:
        """Add one batch of (filename, bytes); at most 50 per batch.

        Returns the added page dicts (with Bangla quality warnings).
        The whole batch is validated before anything is written.
        """
        files = list(files or [])
        if not files:
            raise OperatorError("কোনো ছবি দেওয়া হয়নি।")
        if len(files) > MAX_BATCH_PAGES:
            raise OperatorError(
                f"একবারে সর্বোচ্চ {MAX_BATCH_PAGES} পাতা দেওয়া যাবে; "
                "বেশি হলে ভাগে ভাগে যোগ করুন।")
        job = self._load_job(job_id)
        self._require_kind(job, "handwriting")
        prepared = []
        for item in files:
            try:
                filename, data = item
            except (TypeError, ValueError):
                raise OperatorError("ছবির তথ্য ঠিকভাবে দেওয়া হয়নি।")
            prepared.append(self._prepare_page(filename, data))
        pages_dir = self._job_dir(job_id) / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        added = []
        for page, data in prepared:
            (pages_dir / page["stored"]).write_bytes(data)
            job["pages"].append(page)
            added.append(page)
        # Warnings name the page number the operator sees.
        for idx, page in enumerate(job["pages"], 1):
            bangla_no = str(idx).translate(
                str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
            page["warnings"] = [
                w.replace("{n}", bangla_no) for w in page["warnings"]]
        self._save_job(job)
        return copy.deepcopy(added)

    def _prepare_page(self, filename, data):
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise OperatorError(
                f"“{filename}” ফাইলটি খালি বা পড়া যাচ্ছে না।")
        if len(data) > MAX_PAGE_BYTES:
            raise OperatorError(
                f"“{filename}” ছবিটি অনেক বড়; ছোট করে আবার দিন।")
        from PIL import Image
        try:
            with Image.open(io.BytesIO(bytes(data))) as img:
                img.load()
                fmt = img.format
                width, height = img.size
                warnings = _quality_warnings(img)
                if fmt not in _MIME:      # e.g. BMP/TIFF -> store as PNG
                    buf = io.BytesIO()
                    img.convert("RGB").save(buf, "PNG")
                    data, fmt = buf.getvalue(), "PNG"
        except OperatorError:
            raise
        except Exception:
            raise OperatorError(
                f"“{filename}” ছবি হিসেবে পড়া যাচ্ছে না; "
                "JPG/PNG ছবি দিন।")
        page_id = uuid.uuid4().hex[:12]
        page = {
            "id": page_id,
            "filename": str(filename or ""),
            "stored": page_id + _EXT[fmt],
            "format": fmt,
            "sha256": hashlib.sha256(bytes(data)).hexdigest(),
            "width": width,
            "height": height,
            "state": "pending",
            "warnings": warnings,
            "blocks": [],
            "error": None,
            "attempts": 0,
            "cached": False,
            "cost_taka": 0.0,
            "created_at": self._now_iso(),
        }
        return page, bytes(data)

    def reorder_pages(self, job_id, ordered_page_ids) -> dict:
        job = self._load_job(job_id)
        by_id = {p["id"]: p for p in job["pages"]}
        ordered = [str(i) for i in (ordered_page_ids or [])]
        if sorted(ordered) != sorted(by_id) or len(ordered) != len(by_id):
            raise OperatorError(
                "পাতার ক্রম ঠিক নেই; সব পাতা একবার করে থাকতে হবে।")
        job["pages"] = [by_id[i] for i in ordered]
        self._save_job(job)
        return copy.deepcopy(job)

    def remove_page(self, job_id, page_id) -> dict:
        job = self._load_job(job_id)
        keep = [p for p in job["pages"] if p["id"] != page_id]
        if len(keep) == len(job["pages"]):
            raise OperatorError("ওই পাতাটি খুঁজে পাওয়া যাচ্ছে না।")
        removed = [p for p in job["pages"] if p["id"] == page_id][0]
        job["pages"] = keep
        self._save_job(job)
        try:
            (self._job_dir(job_id) / "pages" / removed["stored"]).unlink()
        except OSError:
            pass
        return copy.deepcopy(job)

    # -- estimate / confirmation gate -----------------------------------
    def _confirmation_id(self, job: dict) -> str:
        payload = json.dumps(
            [job["id"], self.model,
             [p["sha256"] for p in job["pages"]]],
            ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _cache_path(self, image_sha256: str) -> Path:
        key = hashlib.sha256(
            f"{image_sha256}:{self.model}".encode("utf-8")).hexdigest()
        return self.cache_dir / f"{key}.json"

    def _cache_get(self, image_sha256: str):
        path = self._cache_path(image_sha256)
        if not path.exists():
            return None
        try:
            data = _read_json(path)
        except OperatorError:
            return None
        blocks = data.get("blocks")
        return copy.deepcopy(blocks) if isinstance(blocks, list) else None

    def _cache_put(self, image_sha256: str, blocks: list) -> None:
        with self._lock:
            _atomic_write_json(self._cache_path(image_sha256), {
                "model": self.model,
                "image_sha256": image_sha256,
                "created_at": self._now_iso(),
                "blocks": blocks,
            })

    def estimate(self, job_id) -> dict:
        """Cost preview + confirmation id.  Makes NO API call."""
        job = self._load_job(job_id)
        self._require_kind(job, "handwriting")
        if not job["pages"]:
            raise OperatorError("আগে পাতার ছবি যোগ করুন, তারপর খরচ দেখুন।")
        billable = cached = done = 0
        for page in job["pages"]:
            if page["state"] == "done":
                done += 1
            elif self._cache_get(page["sha256"]) is not None:
                cached += 1
            else:
                billable += 1
        return {
            "job_id": job["id"],
            "pages": len(job["pages"]),
            "billable_pages": billable,
            "cached_pages": cached,
            "done_pages": done,
            "est_taka": round(billable * self.est_taka_per_page, 2),
            "est_taka_per_page": self.est_taka_per_page,
            "model": self.model,
            "model_label": model_label(self.model),
            "model_note": (model_info(self.model) or {}).get(
                "note", "নিজের দেওয়া model; খরচের হিসাব default "
                        "ধরে দেখানো"),
            "confirmation_id": self._confirmation_id(job),
            "note": ("আনুমানিক খরচ; অস্পষ্ট জায়গায় দ্বিতীয় পাঠ লাগলে "
                     "সামান্য বেশি হতে পারে। শেষ হওয়া/ক্যাশের পাতায় "
                     "টাকা কাটবে না।"),
        }

    # -- ledger (daily cap / budget, separate from AI-edit) -------------
    def _ledger(self) -> dict:
        if not self.ledger_path.exists():
            return {"entries": []}
        data = _read_json(self.ledger_path)
        if not isinstance(data.get("entries"), list):
            data["entries"] = []
        return data

    def _today_usage(self, ledger=None):
        ledger = ledger if ledger is not None else self._ledger()
        today = self._now().date().isoformat()
        entries = [e for e in ledger["entries"] if e.get("date") == today]
        return len(entries), round(sum(e.get("cost_taka") or 0
                                       for e in entries), 4)

    def daily_usage(self) -> dict:
        calls, spent = self._today_usage()
        return {
            "date": self._now().date().isoformat(),
            "calls": calls,
            "spent_taka": spent,
            "daily_cap_calls": self.daily_cap_calls,
            "daily_budget_taka": self.daily_budget_taka,
        }

    def _check_cap_before_call(self, est_taka=None,
                               what="নতুন পাতা পড়া") -> None:
        """Fail closed BEFORE a paid call when cap/budget would break."""
        if est_taka is None:
            est_taka = self.est_taka_per_page
        calls, spent = self._today_usage()
        if calls + 1 > self.daily_cap_calls:
            raise OperatorError(
                "আজকের AI ব্যবহারের সীমা (কল সংখ্যা) শেষ; "
                f"আজ আর {what} যাবে না। কাল আবার চেষ্টা করুন।")
        if spent + float(est_taka) > self.daily_budget_taka:
            raise OperatorError(
                "আজকের AI বাজেট শেষ; "
                f"আজ আর {what} যাবে না। "
                "কাল আবার চেষ্টা করুন, অথবা সেটিংসে বাজেট বাড়ান।")

    def _record_cost(self, job_id, page_id, kind, usage, *,
                     model=None, est_taka=None, stage=None) -> float:
        """Record actual usage.cost (USD) if returned, else estimate.

        Same ledger for handwriting (kind first/second) and voice
        (kind="voice", stage transcribe/cleanup).  Only date/job/
        page-or-chunk/model/cost are stored -- never text, never key.
        """
        cost_usd = None
        if isinstance(usage, dict):
            raw = usage.get("cost")
            if isinstance(raw, (int, float)) and raw >= 0:
                cost_usd = float(raw)
        if cost_usd is not None:
            cost_taka = round(cost_usd * self.usd_bdt_rate, 4)
            estimated = False
        else:
            cost_taka = round(
                self.est_taka_per_page if est_taka is None
                else float(est_taka), 4)
            estimated = True
        entry = {
            "date": self._now().date().isoformat(),
            "at": self._now_iso(),
            "job_id": job_id,
            "page_id": page_id,
            "kind": kind,               # "first"|"second"|"voice"
            "model": model or self.model,
            "cost_taka": cost_taka,
            "cost_usd": cost_usd,
            "estimated": estimated,
        }
        if kind == "voice":
            entry["chunk_id"] = page_id
            entry["stage"] = stage      # "transcribe" | "cleanup"
        with self._lock:
            ledger = self._ledger()
            ledger["entries"].append(entry)
            _atomic_write_json(self.ledger_path, ledger)
        return cost_taka

    # -- OpenRouter client (OpenRouter only, never OCR) ------------------
    def _post_openrouter(self, payload, transport, what="পাতা পড়া"):
        """One OpenRouter chat/completions POST; returns response dict.

        The key is read from the environment at call time, put only in
        the Authorization header, and never logged or persisted.  With
        an injected transport (tests) no key is required and no real
        call happens.
        """
        key = os.environ.get("OPENROUTER_API_KEY", "").strip()
        if transport is None and not key:
            raise OperatorError(
                "OpenRouter API key দেওয়া নেই; সেটিংসে key বসিয়ে "
                f"আবার চেষ্টা করুন। key ছাড়া {what} যাবে না।")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        send = transport or _default_transport
        try:
            response = send(OPENROUTER_URL, headers, payload)
        except OperatorError:
            raise
        except Exception:
            # Never echo the exception text: it could carry headers/key.
            raise OperatorError(
                "AI সার্ভারে যোগাযোগ করা যাচ্ছে না; ইন্টারনেট দেখে "
                "আবার চেষ্টা করুন।")
        if not isinstance(response, dict):
            raise OperatorError("AI থেকে ঠিকমতো উত্তর আসেনি; আবার চেষ্টা করুন।")
        if response.get("error"):
            raise OperatorError(
                f"AI সার্ভার {what}র কাজটি করতে রাজি হয়নি; "
                "balance/model দেখে আবার চেষ্টা করুন।")
        return response

    def _vision_call(self, image_bytes, mime, prompt, transport):
        """One vision call.  Returns (blocks, usage)."""
        data_uri = (f"data:{mime};base64,"
                    + base64.b64encode(image_bytes).decode("ascii"))
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": data_uri}},
                ],
            }],
        }
        response = self._post_openrouter(payload, transport,
                                         what="এই পাতা পড়া")
        content = _response_content(response)
        blocks = _parse_blocks(content)
        return blocks, response.get("usage")

    # -- processing queue -------------------------------------------------
    def start(self, job_id, confirmation_id, transport=None) -> dict:
        """Process pending/error pages sequentially after confirmation.

        Refuses (no call at all) unless ``confirmation_id`` matches the
        current page hashes + model.  Done pages are skipped, cached
        pages cost nothing, cap/budget are checked before every call.
        A cap/budget refusal raises OperatorError with work so far saved;
        a per-page AI failure marks that page "error" and the queue
        moves on to the next page.
        """
        job = self._load_job(job_id)
        self._require_kind(job, "handwriting")
        if not job["pages"]:
            raise OperatorError("আগে পাতার ছবি যোগ করুন।")
        if not confirmation_id or confirmation_id != self._confirmation_id(job):
            raise OperatorError(
                "খরচ নিশ্চিত করা হয়নি, তাই AI call যাবে না। "
                "আগে খরচ দেখে “শুরু করুন” নিশ্চিত করুন; পাতা বদলে "
                "থাকলে নতুন করে খরচ দেখুন।")
        if job_id in self._running_jobs:
            raise OperatorError("এই কাজটি ইতিমধ্যে চলছে; শেষ হওয়া পর্যন্ত অপেক্ষা করুন।")
        if transport is None \
                and not os.environ.get("OPENROUTER_API_KEY", "").strip() \
                and any(p["state"] != "done"
                        and self._cache_get(p["sha256"]) is None
                        for p in job["pages"]):
            raise OperatorError(
                "OpenRouter API key দেওয়া নেই; সেটিংসে key বসিয়ে "
                "আবার চেষ্টা করুন। key ছাড়া পাতা পড়া যাবে না।")
        self._running_jobs.add(job_id)
        summary = {"job_id": job_id, "done": 0, "errors": 0, "cached": 0,
                   "calls": 0, "cost_taka": 0.0, "warnings": []}
        try:
            for page in list(job["pages"]):
                if page["state"] == "done":
                    continue
                self._process_page(job, page, transport, summary)
            self._save_job(job)
        finally:
            self._running_jobs.discard(job_id)
        summary["cost_taka"] = round(summary["cost_taka"], 4)
        summary["status"] = self._derive_status(job)
        summary["uncertain"] = len(self.uncertain_blocks(job_id))
        return summary

    def _process_page(self, job, page, transport, summary) -> None:
        cached_blocks = self._cache_get(page["sha256"])
        if cached_blocks is not None:
            page["blocks"] = _assign_block_ids(page["id"], cached_blocks)
            page["state"] = "done"
            page["error"] = None
            page["cached"] = True
            summary["cached"] += 1
            summary["done"] += 1
            self._save_job(job)
            return
        page["state"] = "running"
        page["error"] = None
        page["attempts"] = int(page.get("attempts") or 0) + 1
        self._save_job(job)          # persisted before the paid call
        image_path = self._job_dir(job["id"]) / "pages" / page["stored"]
        try:
            image_bytes = image_path.read_bytes()
        except OSError:
            page["state"] = "error"
            page["error"] = "পাতার ছবি খুঁজে পাওয়া যাচ্ছে না।"
            summary["errors"] += 1
            self._save_job(job)
            return
        mime = _MIME.get(page.get("format"), "image/jpeg")
        try:
            self._check_cap_before_call()
            blocks, usage = self._vision_call(
                image_bytes, mime, _PROMPT, transport)
            summary["calls"] += 1
            cost = self._record_cost(job["id"], page["id"], "first", usage)
            page["cost_taka"] = round((page.get("cost_taka") or 0) + cost, 4)
            summary["cost_taka"] += cost
            blocks = self._second_pass(
                job, page, image_bytes, blocks, transport, summary)
        except OperatorError as exc:
            if _is_cap_error(str(exc)):
                page["state"] = "pending"   # not the page's fault
                self._save_job(job)
                raise
            page["state"] = "error"
            page["error"] = str(exc)
            summary["errors"] += 1
            self._save_job(job)
            return
        page["blocks"] = _assign_block_ids(page["id"], blocks)
        page["state"] = "done"
        page["cached"] = False
        summary["done"] += 1
        self._cache_put(page["sha256"], blocks)
        self._save_job(job)

    def _second_pass(self, job, page, image_bytes, blocks, transport,
                     summary) -> list:
        """Re-read low-confidence blocks from a bbox crop (same LLM)."""
        cap_hit = False
        for idx, block in enumerate(blocks):
            if block["confidence"] >= CONFIDENCE_THRESHOLD \
                    and not block.get("uncertain"):
                continue
            if cap_hit:
                # Daily cap/budget reached: keep the first read, mark
                # uncertain for the operator, make no further paid call.
                block["uncertain"] = True
                continue
            if not block.get("bbox"):
                block["uncertain"] = True
                continue
            crop = _crop_bbox(image_bytes, block["bbox"])
            if crop is None:
                block["uncertain"] = True
                continue
            context = _neighbour_context(blocks, idx)
            prompt = _SECOND_PASS_PROMPT.format(context=context or "—")
            try:
                self._check_cap_before_call()
                new_blocks, usage = self._vision_call(
                    crop, "image/png", prompt, transport)
            except OperatorError as exc:
                if _is_cap_error(str(exc)):
                    cap_hit = True
                    summary["warnings"].append(str(exc))
                    block["uncertain"] = True
                    continue
                block["uncertain"] = True
                block["second_pass_error"] = str(exc)
                continue
            summary["calls"] += 1
            cost = self._record_cost(job["id"], page["id"], "second", usage)
            page["cost_taka"] = round((page.get("cost_taka") or 0) + cost, 4)
            summary["cost_taka"] += cost
            if new_blocks:
                best = max(new_blocks, key=lambda b: b["confidence"])
                keep_bbox = block["bbox"]
                merged = dict(block)
                for field in ("type", "text", "latex", "items", "rows",
                              "level", "ordered", "header", "rtl"):
                    if best.get(field) not in (None, "", [], {}):
                        merged[field] = best[field]
                merged["confidence"] = best["confidence"]
                merged["bbox"] = keep_bbox
                merged["second_pass"] = True
                merged["uncertain"] = bool(
                    best.get("uncertain")
                    or best["confidence"] < CONFIDENCE_THRESHOLD
                    or "[অস্পষ্ট]" in str(merged.get("text") or ""))
                blocks[idx] = merged
            else:
                block["uncertain"] = True
        for block in blocks:
            if block["confidence"] < CONFIDENCE_THRESHOLD:
                block["uncertain"] = True
        return blocks

    # -- review / edit ----------------------------------------------------
    def uncertain_blocks(self, job_id) -> list:
        job = self._load_job(job_id)
        out = []
        for page_no, page in enumerate(job["pages"], 1):
            for block in page.get("blocks") or []:
                if block.get("uncertain"):
                    out.append({
                        "page_id": page["id"],
                        "page_number": page_no,
                        "block_id": block.get("id"),
                        "type": block.get("type"),
                        "text": block.get("text") or block.get("latex") or "",
                        "confidence": block.get("confidence"),
                        "bbox": block.get("bbox"),
                    })
        return out

    def _find_block(self, job, page_id, block_id):
        for page in job["pages"]:
            if page["id"] != page_id:
                continue
            for block in page.get("blocks") or []:
                if block.get("id") == block_id:
                    return page, block
            raise OperatorError("ওই লেখার অংশটি খুঁজে পাওয়া যাচ্ছে না।")
        raise OperatorError("ওই পাতাটি খুঁজে পাওয়া যাচ্ছে না।")

    def update_block(self, job_id, page_id, block_id, **fields) -> dict:
        allowed = {"text", "latex", "items", "rows", "level",
                   "ordered", "header", "rtl"}
        unknown = set(fields) - allowed
        if unknown:
            raise OperatorError("এই তথ্য বদলানো যাবে না।")
        job = self._load_job(job_id)
        _page, block = self._find_block(job, page_id, block_id)
        for key, value in fields.items():
            block[key] = value
        block["edited_by_operator"] = True
        self._save_job(job)
        return copy.deepcopy(block)

    def resolve_uncertain(self, job_id, page_id, block_id, text=None) -> dict:
        job = self._load_job(job_id)
        _page, block = self._find_block(job, page_id, block_id)
        if text is not None:
            if block.get("type") == "math":
                block["latex"] = text
            else:
                block["text"] = text
        block["uncertain"] = False
        block["resolved_by_operator"] = True
        self._save_job(job)
        return copy.deepcopy(block)

    # -- export -------------------------------------------------------------
    def export(self, job_id, force=False) -> dict:
        """Build .docx + .pdf via docx_engine.

        Refuses while pages are unfinished or uncertain blocks are
        unresolved, unless ``force=True`` (uncertain text then stays
        yellow-highlighted in the document, never silent).
        """
        job = self._load_job(job_id)
        self._require_kind(job, "handwriting")
        if not job["pages"]:
            raise OperatorError("আগে পাতার ছবি যোগ করুন।")
        unfinished = [i for i, p in enumerate(job["pages"], 1)
                      if p["state"] != "done"]
        uncertain = self.uncertain_blocks(job_id)
        if unfinished and not force:
            raise OperatorError(
                f"{len(unfinished)}টি পাতা এখনো পড়া শেষ হয়নি "
                f"(পাতা: {', '.join(map(str, unfinished))}); "
                "শেষ করে তারপর ফাইল বানান।")
        if uncertain and not force:
            raise OperatorError(
                f"{len(uncertain)}টি জায়গা অস্পষ্ট চিহ্নিত আছে; "
                "মূল কাগজের সঙ্গে মিলিয়ে ঠিক না করে প্রিন্ট/ফাইল "
                "বানানো যাবে না।")
        blocks = []
        for page in job["pages"]:
            for block in page.get("blocks") or []:
                blocks.append(_export_block(block))
        export_dir = self._job_dir(job_id) / "export"
        export_dir.mkdir(parents=True, exist_ok=True)
        stem = _safe_stem(job["name"]) or job["id"]
        docx_path = export_dir / f"{stem}.docx"
        pdf_path = export_dir / f"{stem}.pdf"
        docx_engine.build_docx(blocks, docx_path, title=job["name"])
        method = docx_engine.build_pdf(
            docx_path, pdf_path, blocks=blocks, title=job["name"])
        warnings = []
        if method != "word-com":
            warnings.append(
                "PDF Microsoft Word দিয়ে হয়নি, তাই PDF-এর চেহারা "
                "Word ফাইলের সঙ্গে হুবহু নাও মিলতে পারে; প্রিন্টের "
                "আগে Word ফাইলটি খুলে দেখে নিন।")
        if uncertain:
            warnings.append(
                f"{len(uncertain)}টি অস্পষ্ট জায়গা হলুদ চিহ্নসহ "
                "ফাইলে গেছে; প্রিন্টের আগে অবশ্যই মিলিয়ে দেখুন।")
        if unfinished:
            warnings.append(
                f"{len(unfinished)}টি পাতা পড়া শেষ হয়নি; "
                "সেগুলো ফাইলে নেই।")
        return {
            "job_id": job_id,
            "docx_path": str(docx_path),
            "pdf_path": str(pdf_path),
            "pdf_method": method,
            "blocks": len(blocks),
            "uncertain": len(uncertain),
            "warnings": warnings,
        }

    # -- voice dictation (Sprint 3, operator only) ------------------------
    def add_audio_chunk(self, job_id, filename, data, duration_sec) -> dict:
        """Persist one recorded audio chunk on a voice job.

        ``filename`` extension decides the OpenRouter ``input_audio``
        format (wav/mp3/webm/m4a/ogg); ``duration_sec`` is the
        recorder's measured length and drives the cost estimate.
        Adding a chunk after an estimate invalidates that estimate's
        confirmation (it is bound to the ordered chunk hashes).
        """
        job = self._load_job(job_id)
        self._require_kind(job, "voice")
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise OperatorError(
                f"“{filename}” অডিও ফাইলটি খালি বা পড়া যাচ্ছে না।")
        if len(data) > MAX_AUDIO_BYTES:
            raise OperatorError(
                f"“{filename}” অডিওটি অনেক বড়; ছোট টুকরো করে আবার দিন।")
        ext = Path(str(filename or "")).suffix.lower().lstrip(".")
        if ext not in AUDIO_FORMATS:
            raise OperatorError(
                "এই অডিও ফরম্যাট চলবে না; WAV/MP3/WebM/M4A/OGG অডিও দিন।")
        try:
            duration = float(duration_sec)
        except (TypeError, ValueError):
            raise OperatorError("অডিওর দৈর্ঘ্য (সেকেন্ড) ঠিকভাবে দিন।")
        if not math.isfinite(duration) or duration <= 0:
            raise OperatorError("অডিওর দৈর্ঘ্য (সেকেন্ড) ঠিকভাবে দিন।")
        chunk_id = uuid.uuid4().hex[:12]
        chunk = {
            "id": chunk_id,
            "index": len(job.get("chunks") or []),
            "filename": str(filename or ""),
            "stored": f"{chunk_id}.{ext}",
            "format": ext,
            "sha256": hashlib.sha256(bytes(data)).hexdigest(),
            "duration_sec": round(duration, 3),
            "size_bytes": len(data),
            "state": "pending",
            "transcript": "",
            "error": None,
            "attempts": 0,
            "cached": False,
            "cost_taka": 0.0,
            "created_at": self._now_iso(),
        }
        audio_dir = self._job_dir(job_id) / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        (audio_dir / chunk["stored"]).write_bytes(bytes(data))
        job.setdefault("chunks", []).append(chunk)
        self._save_job(job)
        return copy.deepcopy(chunk)

    def _voice_confirmation_id(self, job: dict) -> str:
        payload = json.dumps(
            [job["id"], "voice", self.audio_model, self.text_model,
             [c["sha256"] for c in job.get("chunks") or []]],
            ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _voice_cache_path(self, audio_sha256: str) -> Path:
        key = hashlib.sha256(
            f"voice:{audio_sha256}:{self.audio_model}"
            .encode("utf-8")).hexdigest()
        return self.cache_dir / f"voice-{key}.json"

    def _voice_cache_get(self, audio_sha256: str):
        path = self._voice_cache_path(audio_sha256)
        if not path.exists():
            return None
        try:
            data = _read_json(path)
        except OperatorError:
            return None
        transcript = data.get("transcript")
        return transcript if isinstance(transcript, str) \
            and transcript.strip() else None

    def _voice_cache_put(self, audio_sha256: str, transcript: str) -> None:
        with self._lock:
            _atomic_write_json(self._voice_cache_path(audio_sha256), {
                "kind": "voice",
                "model": self.audio_model,
                "audio_sha256": audio_sha256,
                "created_at": self._now_iso(),
                "transcript": transcript,
            })

    def _cleanup_cache_path(self, raw_sha256: str) -> Path:
        key = hashlib.sha256(
            f"voice-cleanup:{raw_sha256}:{self.text_model}"
            .encode("utf-8")).hexdigest()
        return self.cache_dir / f"voice-cleanup-{key}.json"

    def _cleanup_cache_get(self, raw_sha256: str):
        path = self._cleanup_cache_path(raw_sha256)
        if not path.exists():
            return None
        try:
            data = _read_json(path)
        except OperatorError:
            return None
        blocks = data.get("blocks")
        return copy.deepcopy(blocks) if isinstance(blocks, list) \
            and blocks else None

    def _cleanup_cache_put(self, raw_sha256: str, blocks: list) -> None:
        with self._lock:
            _atomic_write_json(self._cleanup_cache_path(raw_sha256), {
                "kind": "voice-cleanup",
                "model": self.text_model,
                "raw_sha256": raw_sha256,
                "created_at": self._now_iso(),
                "blocks": blocks,
            })

    def _chunk_est_taka(self, chunk: dict) -> float:
        return round(float(chunk.get("duration_sec") or 0) / 60.0
                     * self.est_taka_per_minute, 4)

    @staticmethod
    def _raw_sha256(raw_text: str) -> str:
        return hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

    @staticmethod
    def _join_transcripts(transcripts) -> str:
        return "\n\n".join(t.strip() for t in transcripts if t.strip())

    def _refresh_voice_text(self, job: dict) -> None:
        """Recompute raw_text; keep cleaned/edited blocks while the
        raw transcript they belong to is unchanged, else fall back to
        raw paragraph blocks until the next cleanup pass."""
        raw = self._join_transcripts(
            c.get("transcript") or "" for c in job.get("chunks") or []
            if c.get("state") == "done")
        job["raw_text"] = raw
        cleanup = job.setdefault("cleanup", {"state": "pending",
                                             "raw_sha256": None,
                                             "model": None,
                                             "error": None})
        if cleanup.get("state") in ("done", "edited") \
                and cleanup.get("raw_sha256") == self._raw_sha256(raw) \
                and job.get("voice_blocks"):
            return
        if cleanup.get("state") in ("done", "edited"):
            cleanup.update({"state": "pending", "raw_sha256": None,
                            "model": None, "error": None})
            job["edited_by_operator"] = False
        blocks = _raw_voice_blocks(job)
        job["voice_blocks"] = blocks
        job["voice_text"] = _blocks_to_text(blocks)

    def _cleanup_needed(self, job: dict) -> bool:
        """True when a cleanup pass still has to run for the current
        (complete) raw transcript."""
        chunks = job.get("chunks") or []
        if not chunks or any(c.get("state") != "done" for c in chunks):
            return False
        raw = job.get("raw_text") or ""
        if not raw.strip():
            return False
        cleanup = job.get("cleanup") or {}
        return not (cleanup.get("state") in ("done", "edited")
                    and cleanup.get("raw_sha256")
                    == self._raw_sha256(raw))

    def estimate_voice(self, job_id) -> dict:
        """Voice cost preview + confirmation id.  Makes NO API call.

        The confirmation is bound to the ordered chunk hashes and
        both models, so adding a chunk (or changing a model) after
        the estimate invalidates it.
        """
        job = self._load_job(job_id)
        self._require_kind(job, "voice")
        chunks = job.get("chunks") or []
        if not chunks:
            raise OperatorError("আগে অডিও যোগ করুন, তারপর খরচ দেখুন।")
        billable = cached = done = 0
        billable_sec = total_sec = 0.0
        predicted = []
        predictable = True
        for chunk in chunks:
            total_sec += float(chunk.get("duration_sec") or 0)
            if chunk.get("state") == "done":
                done += 1
                predicted.append(chunk.get("transcript") or "")
            else:
                hit = self._voice_cache_get(chunk["sha256"])
                if hit is not None:
                    cached += 1
                    predicted.append(hit)
                else:
                    billable += 1
                    billable_sec += float(chunk.get("duration_sec") or 0)
                    predictable = False
        # Cleanup is one more paid call unless it already ran (or is
        # cached) for exactly the transcript this job will end with.
        cleanup_est = round(self.cleanup_est_taka, 4)
        cleanup_cached = False
        if predictable:
            raw = self._join_transcripts(predicted)
            cleanup = job.get("cleanup") or {}
            if cleanup.get("state") in ("done", "edited") \
                    and cleanup.get("raw_sha256") \
                    == self._raw_sha256(raw) and done == len(chunks):
                cleanup_est = 0.0
            elif self._cleanup_cache_get(self._raw_sha256(raw)) \
                    is not None:
                cleanup_est = 0.0
                cleanup_cached = True
        est_taka = round(billable_sec / 60.0 * self.est_taka_per_minute
                         + cleanup_est, 2)
        return {
            "job_id": job["id"],
            "kind": "voice",
            "chunks": len(chunks),
            "billable_chunks": billable,
            "cached_chunks": cached,
            "done_chunks": done,
            "total_duration_sec": round(total_sec, 3),
            "billable_duration_sec": round(billable_sec, 3),
            "est_taka": est_taka,
            "est_taka_per_minute": self.est_taka_per_minute,
            "cleanup_est_taka": cleanup_est,
            "cleanup_cached": cleanup_cached,
            "model": self.audio_model,
            "model_label": model_label(self.audio_model,
                                       VOICE_MODELS),
            "model_note": (model_info(self.audio_model,
                                      VOICE_MODELS) or {}).get(
                "note", "নিজের দেওয়া model; খরচের হিসাব default "
                        "ধরে দেখানো"),
            "text_model": self.text_model,
            "confirmation_id": self._voice_confirmation_id(job),
            "note": ("আনুমানিক খরচ; শেষ হওয়া/ক্যাশের অডিওতে টাকা "
                     "কাটবে না। লেখা গুছিয়ে দেওয়ার খরচও এর মধ্যে ধরা।"),
        }

    def _voice_will_call(self, job: dict) -> bool:
        """True when transcribe would make at least one paid call."""
        predicted = []
        for chunk in job.get("chunks") or []:
            if chunk.get("state") == "done":
                predicted.append(chunk.get("transcript") or "")
            else:
                hit = self._voice_cache_get(chunk["sha256"])
                if hit is None:
                    return True
                predicted.append(hit)
        raw = self._join_transcripts(predicted)
        cleanup = job.get("cleanup") or {}
        if cleanup.get("state") in ("done", "edited") \
                and cleanup.get("raw_sha256") == self._raw_sha256(raw) \
                and all(c.get("state") == "done"
                        for c in job.get("chunks") or []):
            return False
        return self._cleanup_cache_get(self._raw_sha256(raw)) is None

    def transcribe(self, job_id, confirmation_id, transport=None) -> dict:
        """Transcribe pending/error chunks after confirmation, then
        run the cleanup pass.

        Refuses (no call at all) unless ``confirmation_id`` matches
        the current chunk hashes + models.  Done chunks are skipped,
        cached chunks cost nothing, cap/budget (same ledger,
        kind="voice") are checked before every call.  A cap/budget
        refusal on a chunk raises OperatorError with work so far
        saved; a per-chunk AI failure marks that chunk "error" and
        the queue moves on.  Cleanup failure never loses dictation:
        raw paragraph blocks are kept with a Bangla warning.
        """
        job = self._load_job(job_id)
        self._require_kind(job, "voice")
        chunks = job.get("chunks") or []
        if not chunks:
            raise OperatorError("আগে অডিও যোগ করুন।")
        if not confirmation_id \
                or confirmation_id != self._voice_confirmation_id(job):
            raise OperatorError(
                "খরচ নিশ্চিত করা হয়নি, তাই AI call যাবে না। "
                "আগে খরচ দেখে “শুরু করুন” নিশ্চিত করুন; অডিও বদলে "
                "থাকলে নতুন করে খরচ দেখুন।")
        if job_id in self._running_jobs:
            raise OperatorError(
                "এই কাজটি ইতিমধ্যে চলছে; শেষ হওয়া পর্যন্ত অপেক্ষা করুন।")
        if transport is None \
                and not os.environ.get("OPENROUTER_API_KEY", "").strip() \
                and self._voice_will_call(job):
            raise OperatorError(
                "OpenRouter API key দেওয়া নেই; সেটিংসে key বসিয়ে "
                "আবার চেষ্টা করুন। key ছাড়া অডিও লেখা যাবে না।")
        self._running_jobs.add(job_id)
        summary = {"job_id": job_id, "kind": "voice", "done": 0,
                   "errors": 0, "cached": 0, "calls": 0,
                   "cost_taka": 0.0, "warnings": []}
        try:
            for chunk in list(job["chunks"]):
                if chunk.get("state") == "done":
                    continue
                self._process_chunk(job, chunk, transport, summary)
            self._refresh_voice_text(job)
            self._save_job(job)
            if all(c.get("state") == "done" for c in job["chunks"]):
                if self._cleanup_needed(job):
                    self._cleanup_voice(job, transport, summary)
            else:
                summary["warnings"].append(
                    "কিছু অডিও লেখা হয়নি; আবার চেষ্টা করলে শুধু "
                    "বাকিগুলোই যাবে, শেষ হওয়াগুলোতে টাকা কাটবে না।")
        finally:
            self._running_jobs.discard(job_id)
        summary["cost_taka"] = round(summary["cost_taka"], 4)
        summary["status"] = self._derive_status(job)
        summary["raw_text"] = job.get("raw_text") or ""
        summary["text"] = job.get("voice_text") or ""
        summary["blocks"] = copy.deepcopy(job.get("voice_blocks") or [])
        summary["cleanup_state"] = (job.get("cleanup") or {}).get("state")
        return summary

    def _process_chunk(self, job, chunk, transport, summary) -> None:
        cached = self._voice_cache_get(chunk["sha256"])
        if cached is not None:
            chunk["transcript"] = cached
            chunk["state"] = "done"
            chunk["error"] = None
            chunk["cached"] = True
            summary["cached"] += 1
            summary["done"] += 1
            self._refresh_voice_text(job)
            self._save_job(job)
            return
        chunk["state"] = "running"
        chunk["error"] = None
        chunk["attempts"] = int(chunk.get("attempts") or 0) + 1
        self._save_job(job)          # persisted before the paid call
        audio_path = self._job_dir(job["id"]) / "audio" / chunk["stored"]
        try:
            audio_bytes = audio_path.read_bytes()
        except OSError:
            chunk["state"] = "error"
            chunk["error"] = "অডিও ফাইলটি খুঁজে পাওয়া যাচ্ছে না।"
            summary["errors"] += 1
            self._save_job(job)
            return
        est = self._chunk_est_taka(chunk)
        try:
            self._check_cap_before_call(est, what="নতুন অডিও লেখা")
            payload = {
                "model": self.audio_model,
                "temperature": 0,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _VOICE_PROMPT},
                        {"type": "input_audio",
                         "input_audio": {
                             "data": base64.b64encode(audio_bytes)
                             .decode("ascii"),
                             "format": chunk["format"],
                         }},
                    ],
                }],
            }
            response = self._post_openrouter(payload, transport,
                                             what="অডিও লেখা")
            summary["calls"] += 1
            cost = self._record_cost(
                job["id"], chunk["id"], "voice", response.get("usage"),
                model=self.audio_model, est_taka=est, stage="transcribe")
            chunk["cost_taka"] = round(
                (chunk.get("cost_taka") or 0) + cost, 4)
            summary["cost_taka"] += cost
            transcript = _response_content(response).strip()
            if not transcript:
                raise OperatorError(
                    "AI থেকে লেখা আসেনি; আবার চেষ্টা করুন।")
        except OperatorError as exc:
            if _is_cap_error(str(exc)):
                chunk["state"] = "pending"   # not the chunk's fault
                self._save_job(job)
                raise
            chunk["state"] = "error"
            chunk["error"] = str(exc)
            summary["errors"] += 1
            self._save_job(job)
            return
        chunk["transcript"] = transcript
        chunk["state"] = "done"
        chunk["cached"] = False
        summary["done"] += 1
        self._voice_cache_put(chunk["sha256"], transcript)
        self._refresh_voice_text(job)
        self._save_job(job)

    def _cleanup_voice(self, job, transport, summary) -> None:
        """One text-model pass: punctuation/paragraphs/headings only.

        Any failure (cap, server, bad JSON, words dropped/added)
        keeps the raw paragraph blocks and warns in Bangla.
        """
        raw = job.get("raw_text") or ""
        raw_sha = self._raw_sha256(raw)
        cached_blocks = self._cleanup_cache_get(raw_sha)
        if cached_blocks is not None:
            job["voice_blocks"] = cached_blocks
            job["voice_text"] = _blocks_to_text(cached_blocks)
            job["cleanup"] = {"state": "done", "raw_sha256": raw_sha,
                              "model": self.text_model, "error": None,
                              "cached": True}
            self._save_job(job)
            return
        job["voice_blocks"] = _raw_voice_blocks(job)
        job["voice_text"] = _blocks_to_text(job["voice_blocks"])
        job["cleanup"] = {"state": "running", "raw_sha256": raw_sha,
                          "model": self.text_model, "error": None}
        self._save_job(job)          # raw blocks safe before the call
        try:
            self._check_cap_before_call(self.cleanup_est_taka,
                                        what="লেখা গুছিয়ে দেওয়া")
            payload = {
                "model": self.text_model,
                "temperature": 0,
                "messages": [{
                    "role": "user",
                    # Prompt holds a JSON example: no str.format.
                    "content": _CLEANUP_PROMPT.replace("{text}", raw),
                }],
            }
            response = self._post_openrouter(payload, transport,
                                             what="লেখা গুছিয়ে দেওয়া")
            summary["calls"] += 1
            cost = self._record_cost(
                job["id"], None, "voice", response.get("usage"),
                model=self.text_model, est_taka=self.cleanup_est_taka,
                stage="cleanup")
            summary["cost_taka"] += cost
            blocks = _parse_cleanup_blocks(_response_content(response))
            if not _cleanup_preserves_words(raw, blocks):
                raise OperatorError(
                    "গুছিয়ে দেওয়া লেখায় শব্দ বদলে গেছে বলে মনে হচ্ছে।")
        except OperatorError as exc:
            job["cleanup"] = {"state": "fallback",
                              "raw_sha256": raw_sha,
                              "model": self.text_model,
                              "error": str(exc)}
            summary["warnings"].append(
                "লেখা গুছিয়ে দেওয়া যায়নি, হুবহু লেখাটাই রাখা হয়েছে: "
                + str(exc))
            self._save_job(job)
            return
        job["voice_blocks"] = blocks
        job["voice_text"] = _blocks_to_text(blocks)
        job["cleanup"] = {"state": "done", "raw_sha256": raw_sha,
                          "model": self.text_model, "error": None}
        self._cleanup_cache_put(raw_sha, blocks)
        self._save_job(job)

    def update_voice_text(self, job_id, text) -> dict:
        """Operator edit of the dictated text.

        Accepts plain text (``#``/``##``/``###`` lines are headings,
        blank lines split paragraphs) or a list of heading/paragraph
        blocks.  The edit is kept as-is; a later cleanup pass only
        replaces it if new audio changes the raw transcript.
        """
        job = self._load_job(job_id)
        self._require_kind(job, "voice")
        if isinstance(text, (list, tuple)):
            blocks = _validate_voice_blocks(text)
        else:
            blocks = _parse_voice_text(str(text or ""))
        if not blocks:
            raise OperatorError("লেখা খালি রাখা যাবে না।")
        self._refresh_voice_text(job)
        job["voice_blocks"] = blocks
        job["voice_text"] = _blocks_to_text(blocks)
        job["edited_by_operator"] = True
        job["cleanup"] = {"state": "edited",
                          "raw_sha256": self._raw_sha256(
                              job.get("raw_text") or ""),
                          "model": None, "error": None}
        self._save_job(job)
        return copy.deepcopy(job)

    def export_voice(self, job_id, force=False) -> dict:
        """Build .docx + .pdf from the voice blocks via docx_engine.

        Refuses while chunks are unfinished unless ``force=True``
        (the finished part is exported, with a Bangla warning).
        """
        job = self._load_job(job_id)
        self._require_kind(job, "voice")
        chunks = job.get("chunks") or []
        if not chunks:
            raise OperatorError("আগে অডিও যোগ করুন।")
        unfinished = [i for i, c in enumerate(chunks, 1)
                      if c.get("state") != "done"]
        if unfinished and not force:
            raise OperatorError(
                f"{len(unfinished)}টি অডিও এখনো লেখা শেষ হয়নি "
                f"(অডিও: {', '.join(map(str, unfinished))}); "
                "শেষ করে তারপর ফাইল বানান।")
        self._refresh_voice_text(job)
        blocks = [_export_block(b)
                  for b in job.get("voice_blocks") or []]
        if not blocks:
            raise OperatorError(
                "ফাইল বানানোর মতো লেখা নেই; আগে অডিও লিখিয়ে নিন।")
        export_dir = self._job_dir(job_id) / "export"
        export_dir.mkdir(parents=True, exist_ok=True)
        stem = _safe_stem(job["name"]) or job["id"]
        docx_path = export_dir / f"{stem}.docx"
        pdf_path = export_dir / f"{stem}.pdf"
        docx_engine.build_docx(blocks, docx_path, title=job["name"])
        method = docx_engine.build_pdf(
            docx_path, pdf_path, blocks=blocks, title=job["name"])
        warnings = []
        if method != "word-com":
            warnings.append(
                "PDF Microsoft Word দিয়ে হয়নি, তাই PDF-এর চেহারা "
                "Word ফাইলের সঙ্গে হুবহু নাও মিলতে পারে; প্রিন্টের "
                "আগে Word ফাইলটি খুলে দেখে নিন।")
        if unfinished:
            warnings.append(
                f"{len(unfinished)}টি অডিও লেখা শেষ হয়নি; "
                "সেগুলো ফাইলে নেই।")
        if (job.get("cleanup") or {}).get("state") == "fallback":
            warnings.append(
                "লেখা গুছিয়ে দেওয়া হয়নি, হুবহু লেখা ফাইলে গেছে; "
                "প্রিন্টের আগে দাঁড়ি-কমা মিলিয়ে দেখুন।")
        return {
            "job_id": job_id,
            "kind": "voice",
            "docx_path": str(docx_path),
            "pdf_path": str(pdf_path),
            "pdf_method": method,
            "blocks": len(blocks),
            "warnings": warnings,
        }

    # -- retention ----------------------------------------------------------
    def purge_old(self, days) -> dict:
        """Delete jobs created more than ``days`` ago (ledger kept)."""
        try:
            days = float(days)
        except (TypeError, ValueError):
            raise OperatorError("কত দিনের পুরোনো কাজ মুছবেন, সংখ্যায় দিন।")
        if days < 0:
            raise OperatorError("দিনের সংখ্যা ঋণাত্মক হতে পারে না।")
        cutoff = self._now() - timedelta(days=days)
        purged = []
        for job in self.list_jobs():
            created = _parse_dt(job.get("created_at"))
            if created is not None and created < cutoff:
                _rmtree(self._job_dir(job["id"]))
                purged.append(job["id"])
        return {"purged": purged, "count": len(purged)}


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _is_cap_error(message: str) -> bool:
    return "আজকের AI" in message


def _parse_dt(value):
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def _safe_stem(name: str) -> str:
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name)).strip()
    return re.sub(r"\s+", " ", stem)[:80].strip()


def _assign_block_ids(page_id: str, blocks: list) -> list:
    out = []
    for idx, block in enumerate(blocks):
        block = copy.deepcopy(block)
        block["id"] = f"{page_id}-b{idx}"
        out.append(block)
    return out


def _export_block(block: dict) -> dict:
    kind = block.get("type") or "paragraph"
    out = {"type": kind, "uncertain": bool(block.get("uncertain"))}
    if block.get("rtl") is not None:
        out["rtl"] = bool(block["rtl"])
    if kind == "heading":
        out["text"] = block.get("text") or ""
        out["level"] = block.get("level") or 1
    elif kind == "math":
        out["latex"] = block.get("latex") or block.get("text") or ""
    elif kind == "list":
        out["items"] = block.get("items") or []
        out["ordered"] = bool(block.get("ordered"))
    elif kind == "table":
        out["rows"] = block.get("rows") or []
        out["header"] = bool(block.get("header", True))
    else:                       # paragraph / arabic
        out["text"] = block.get("text") or ""
    return out


def _raw_voice_blocks(job: dict) -> list:
    """Verbatim transcript as paragraph blocks, one per chunk."""
    blocks = []
    for chunk in job.get("chunks") or []:
        if chunk.get("state") == "done":
            text = str(chunk.get("transcript") or "").strip()
            if text:
                blocks.append({"type": "paragraph", "text": text})
    return blocks


def _blocks_to_text(blocks) -> str:
    parts = []
    for block in blocks or []:
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if block.get("type") == "heading":
            level = max(1, min(3, int(block.get("level") or 1)))
            parts.append("#" * level + " " + text)
        else:
            parts.append(text)
    return "\n\n".join(parts)


def _parse_voice_text(text: str) -> list:
    """Operator-edited text -> heading/paragraph blocks.

    ``#``/``##``/``###`` lines are headings; blank lines split
    paragraphs; wrapped lines join with a space.
    """
    blocks = []
    paragraph = []

    def flush():
        if paragraph:
            blocks.append({"type": "paragraph",
                           "text": " ".join(paragraph).strip()})
            paragraph.clear()

    for line in str(text).splitlines():
        stripped = line.strip()
        heading = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if heading:
            flush()
            blocks.append({"type": "heading",
                           "level": len(heading.group(1)),
                           "text": heading.group(2).strip()})
        elif not stripped:
            flush()
        else:
            paragraph.append(stripped)
    flush()
    return [b for b in blocks if b["text"]]


def _validate_voice_blocks(raw_blocks) -> list:
    blocks = []
    for raw in raw_blocks or []:
        if not isinstance(raw, dict):
            raise OperatorError("লেখার অংশ ঠিকভাবে দেওয়া হয়নি।")
        kind = str(raw.get("type") or "paragraph").strip().lower()
        if kind not in ("heading", "paragraph"):
            raise OperatorError(
                "বলে-লেখায় শুধু শিরোনাম আর অনুচ্ছেদ রাখা যাবে।")
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        block = {"type": kind, "text": text}
        if kind == "heading":
            try:
                block["level"] = max(1, min(3, int(raw.get("level") or 1)))
            except (TypeError, ValueError):
                block["level"] = 1
        blocks.append(block)
    return blocks


def _parse_cleanup_blocks(content: str) -> list:
    """Cleanup reply -> heading/paragraph blocks only."""
    blocks = _parse_blocks(content)
    cleaned = []
    for block in blocks:
        if block["type"] not in ("heading", "paragraph"):
            raise OperatorError(
                "গুছিয়ে দেওয়া লেখার আকার ঠিক আসেনি।")
        out = {"type": block["type"],
               "text": str(block.get("text") or "").strip()}
        if block["type"] == "heading":
            out["level"] = block.get("level") or 1
        if out["text"]:
            cleaned.append(out)
    if not cleaned:
        raise OperatorError("গুছিয়ে দেওয়া লেখা আসেনি।")
    return cleaned


def _word_tokens(text: str) -> list:
    tokens = []
    for token in str(text).split():
        token = token.strip("।,;:!?()[]{}\"'“”‘’—–-…#*")
        if token:
            tokens.append(token)
    return tokens


def _cleanup_preserves_words(raw_text: str, blocks) -> bool:
    """Guard against a cleanup pass changing meaning: nearly all raw
    words must survive, and few new words may appear.  Punctuation,
    paragraph and heading changes do not affect the word multiset."""
    from collections import Counter
    raw_words = Counter(_word_tokens(raw_text))
    if not raw_words:
        return False
    cleaned_words = Counter()
    for block in blocks:
        cleaned_words.update(_word_tokens(block.get("text") or ""))
    kept = sum((raw_words & cleaned_words).values())
    total_raw = sum(raw_words.values())
    total_cleaned = sum(cleaned_words.values())
    return kept >= 0.7 * total_raw \
        and 0.7 * total_raw <= total_cleaned <= 1.3 * total_raw


def _neighbour_context(blocks, idx) -> str:
    parts = []
    for j in (idx - 1, idx + 1):
        if 0 <= j < len(blocks):
            text = blocks[j].get("text") or blocks[j].get("latex") or ""
            if text:
                parts.append(str(text)[:200])
    return " … ".join(parts)


def _quality_warnings(img) -> list:
    """Bangla blur/dark/small warnings via PIL+numpy.  No OCR, ever.

    ``{n}`` is replaced with the operator-visible page number by
    add_pages once the page's position is known.
    """
    import numpy as np
    gray = img.convert("L")
    width, height = gray.size
    small = gray.copy()
    small.thumbnail((800, 800))
    arr = np.asarray(small, dtype=np.float64)
    warnings = []
    mean = float(arr.mean()) if arr.size else 0.0
    if mean < 60:
        warnings.append(
            "{n} নম্বর পাতার ছবি অন্ধকার; আলোতে আবার ছবি তুলুন।")
    elif mean > 248:
        warnings.append(
            "{n} নম্বর পাতার ছবি প্রায় ফাঁকা/বেশি উজ্জ্বল; "
            "লেখা দেখা যাচ্ছে কিনা দেখুন।")
    if arr.shape[0] > 2 and arr.shape[1] > 2:
        lap = (-4.0 * arr[1:-1, 1:-1] + arr[:-2, 1:-1] + arr[2:, 1:-1]
               + arr[1:-1, :-2] + arr[1:-1, 2:])
        if float(lap.var()) < 100.0:
            warnings.append(
                "{n} নম্বর পাতার ছবি ঝাপসা; স্থির ধরে আবার ছবি তুলুন।")
    if width < 600 or height < 600:
        warnings.append(
            "{n} নম্বর পাতার ছবি ছোট; কাছে থেকে বড় ছবি তুললে "
            "লেখা ভালো পড়া যাবে।")
    return warnings


def _crop_bbox(image_bytes: bytes, bbox):
    """Crop a 0..1000 bbox with padding, upscale small crops -> PNG."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = img.convert("RGB")
            width, height = img.size
            x0, y0, x1, y1 = bbox
            pad_x, pad_y = 0.04 * width, 0.04 * height
            left = max(0, int(x0 / 1000 * width - pad_x))
            upper = max(0, int(y0 / 1000 * height - pad_y))
            right = min(width, int(x1 / 1000 * width + pad_x))
            lower = min(height, int(y1 / 1000 * height + pad_y))
            if right - left < 8 or lower - upper < 8:
                return None
            crop = img.crop((left, upper, right, lower))
            if crop.width < 1000:
                scale = min(3.0, 1000 / max(1, crop.width))
                crop = crop.resize(
                    (int(crop.width * scale), int(crop.height * scale)),
                    Image.LANCZOS)
            buf = io.BytesIO()
            crop.save(buf, "PNG")
            return buf.getvalue()
    except Exception:
        return None


def _response_content(response: dict) -> str:
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise OperatorError("AI থেকে ঠিকমতো উত্তর আসেনি; আবার চেষ্টা করুন।")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):       # parts-style content
        content = "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise OperatorError("AI থেকে লেখা আসেনি; আবার চেষ্টা করুন।")
    return content


def _parse_blocks(content: str) -> list:
    """Extract + validate the JSON blocks from a Vision LLM reply."""
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise OperatorError("AI-এর উত্তর বোঝা যাচ্ছে না; আবার চেষ্টা করুন।")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        raise OperatorError("AI-এর উত্তর বোঝা যাচ্ছে না; আবার চেষ্টা করুন।")
    raw_blocks = data.get("blocks") if isinstance(data, dict) else None
    if not isinstance(raw_blocks, list):
        raise OperatorError("AI-এর উত্তরে লেখার অংশ পাওয়া যায়নি।")
    blocks = []
    for raw in raw_blocks:
        block = _validate_block(raw)
        if block is not None:
            blocks.append(block)
    if not blocks:
        raise OperatorError("পাতায় পড়ার মতো লেখা পাওয়া যায়নি।")
    return blocks


def _validate_block(raw):
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "paragraph").strip().lower()
    if kind not in _BLOCK_TYPES:
        kind = "paragraph"
    block = {"type": kind}
    text = raw.get("text")
    block["text"] = str(text) if text is not None else ""
    if kind == "heading":
        try:
            block["level"] = max(1, min(3, int(raw.get("level") or 1)))
        except (TypeError, ValueError):
            block["level"] = 1
    if kind == "math":
        block["latex"] = str(raw.get("latex") or block["text"] or "")
        if not block["latex"].strip():
            return None
    if kind == "list":
        items = raw.get("items") or []
        block["items"] = [
            ({"text": str(i.get("text") or ""),
              "level": int(i.get("level") or 0)}
             if isinstance(i, dict) else str(i))
            for i in items if str(i.get("text") if isinstance(i, dict)
                                   else i).strip()]
        block["ordered"] = bool(raw.get("ordered"))
        if not block["items"]:
            return None
    if kind == "table":
        rows = raw.get("rows") or []
        block["rows"] = [
            [str(c.get("text") if isinstance(c, dict) else c) for c in row]
            for row in rows if isinstance(row, list) and row]
        block["header"] = bool(raw.get("header", True))
        if not block["rows"]:
            return None
    if kind in ("paragraph", "arabic", "heading") \
            and not block["text"].strip():
        return None
    if raw.get("rtl") is not None:
        block["rtl"] = bool(raw["rtl"])
    elif kind == "arabic":
        block["rtl"] = True
    try:
        confidence = float(raw.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.5        # missing confidence = do not trust it
    block["confidence"] = max(0.0, min(1.0, confidence))
    block["bbox"] = _validate_bbox(raw.get("bbox"))
    block["uncertain"] = bool(
        raw.get("uncertain")
        or "[অস্পষ্ট]" in block["text"]
        or block["confidence"] < CONFIDENCE_THRESHOLD)
    return block


def _validate_bbox(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    x0, x1 = sorted((max(0.0, min(1000.0, x0)),
                     max(0.0, min(1000.0, x1))))
    y0, y1 = sorted((max(0.0, min(1000.0, y0)),
                     max(0.0, min(1000.0, y1))))
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return [x0, y0, x1, y1]


def _default_transport(url, headers, payload):
    """Real OpenRouter POST via urllib.  Never logs headers/key."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise OperatorError(
                "OpenRouter key কাজ করছে না; key ঠিক আছে কিনা দেখুন।")
        if exc.code == 402:
            raise OperatorError(
                "OpenRouter balance শেষ; balance ভরলে আবার চলবে।")
        raise OperatorError(
            "AI সার্ভার উত্তর দিচ্ছে না; কিছুক্ষণ পর আবার চেষ্টা করুন।")
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise OperatorError(
            "AI সার্ভারে যোগাযোগ করা যাচ্ছে না; ইন্টারনেট দেখে "
            "আবার চেষ্টা করুন।")

#!/usr/bin/env python3
"""DEEP-AUDIT-PLAN print/AI/security items (S1,S2,D5,D6,D13,S4,
S6,S7,S9,P2 layout margin, poster QR decode-back + services,
queue UI). Mock/unit only: no printer, no Word, no network,
no real AI key. Real Windows/printer/Word/AI checks remain
pending on the shop PC (see plan Sprint 5).
Run: .venv/bin/python tests/test_deep_print_security.py
"""
import base64
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PIL import Image, ImageDraw  # noqa: E402
import ai_security as aisec  # noqa: E402
import doc_print  # noqa: E402
import openrouter_edit as ore  # noqa: E402
import print_agent as pa  # noqa: E402
import qr_poster  # noqa: E402
import sheet_engine as se  # noqa: E402

checks = []


def check(label, cond):
    checks.append(label)
    assert cond, label
    print(" -", label)


tmp = Path(tempfile.mkdtemp(prefix="deep-print-"))

# ---------------------------------------------------------- S1 queue
html = (ROOT / "static" / "queue.html").read_text(encoding="utf-8")
check("S1 no innerHTML rendering", ".innerHTML" not in html)
check("S1 no inline onclick", "onclick=" not in html)
check("S1 no native prompt/alert", "prompt(" not in html
      and "alert(" not in html)
check("S1 textContent rendering", "textContent" in html)
check("S1 CSP present", "Content-Security-Policy" in html
      and "object-src 'none'" in html)
script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
digest = base64.b64encode(
    hashlib.sha256(script.encode()).digest()).decode()
check("S1 CSP script hash matches exact script",
      f"script-src 'sha256-{digest}'" in html)
malicious = '<img src=x onerror="fetch(1)">.docx'
check("S1 malicious filename cannot become markup "
      "(label assigned via setText/textContent)",
      "setText(p.label, o.preset_label" in html
      and malicious not in html)
check("queue render-diff keyed nodes", "syncList" in html
      and "orderNodes" in html and "aiNodes" in html)
check("queue 4 stat cards", html.count('["') >= 4
      and "আজকের অর্ডার" in html
      and "AI এডিট + ডকুমেন্ট থেকে টাকা" in html
      and "আজকের মোট ছবি" not in html)
check("queue PIN modal Bengali show/hide",
      'id="pinOverlay"' in html and "দেখান" in html
      and "লুকান" in html and "দোকানের PIN দিন" in html)
check("queue aria-live", 'aria-live="polite"' in html)
check("queue retry button + Bengali copy",
      "আবার প্রিন্ট করুন" in html and "আবার চেষ্টা করুন" in html
      and "অনুমোদন দিন" in html and "পেছনের রঙ" in html
      and "Customer" not in html and "Approve" not in html)
check("queue stale error only when failed",
      'o.status === "failed" ? (o.error' in html)

# ------------------------------------------------- print_agent setup
home = tmp / "home"
home.mkdir()
pa.BASE = home
pa.LEDGER_PATH = home / "agent_ledger.json"
pa.STATUS_PATH = home / "agent_status.json"
pa.LOG_PATH = home / "print_agent.log"
pa.DOWNLOADS = home / "agent_downloads"
pa.CONFIG_PATH = home / "print_agent.json"

# D5 paused bit + corrected status mapping
check("D5 paused bit blocks", 0x1 in pa._BAD_STATUS
      and "pause" in pa._BAD_STATUS[0x1])
check("D5 paper jam/out bits correct",
      "jam" in pa._BAD_STATUS[0x8] and "কাগজ নেই" in pa._BAD_STATUS[0x10])
check("D5 busy/printing do not block",
      0x200 not in pa._BAD_STATUS and 0x400 not in pa._BAD_STATUS)
check("D5/S9 sumatra settings colour+simplex+A4",
      pa.sumatra_print_settings(False)
      == "noscale,paper=A4,simplex,color,ignore-pdf-print-settings")
check("D5 sumatra settings monochrome",
      ",monochrome," in pa.sumatra_print_settings(True))

pdf = tmp / "sheet.pdf"
pdf.write_bytes(b"%PDF-1.4 fake")
cfg = {"printer": "ShopPrinter", "paper": "Letter",
       "server_url": "http://127.0.0.1:9", "sumatra_path": "",
       "spooler_wait_seconds": 5}
real_ready = pa.printer_ready
pa.printer_ready = lambda printer: (True, "")
seen_cmd = {}


class FakeRun:
    returncode = 0
    stdout = ""
    stderr = ""


def fake_run(cmd, **kw):
    seen_cmd["cmd"] = cmd
    seen_cmd["env"] = kw.get("env")
    return FakeRun()


real_run = pa.subprocess.run
real_find = pa.find_sumatra
real_verify = pa.verify_sumatra_signature
os.environ["OPENROUTER_API_KEY"] = "must-not-leak"
os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
try:
    pa.find_sumatra = lambda c: "/fake/SumatraPDF.exe"
    pa.verify_sumatra_signature = lambda p: (True, "kowalczyk")
    pa.subprocess.run = fake_run
    route = pa.print_pdf(cfg, pdf, monochrome=False)
    check("D5 colour order forces color+simplex+A4 via Sumatra",
          route.startswith("sumatrapdf")
          and "paper=A4,simplex,color" in seen_cmd["cmd"][4])
    check("S2 child env scrubbed (no AI key/PIN)",
          "OPENROUTER_API_KEY" not in seen_cmd["env"]
          and "PHOTO_PRINT_SHOP_PIN" not in seen_cmd["env"])
    # S9 planted exe refused
    pa.verify_sumatra_signature = lambda p: (False, "NotSigned")
    try:
        pa.print_pdf(cfg, pdf)
        check("S9 unsigned Sumatra refused", False)
    except pa.SumatraMissingError as exc:
        check("S9 unsigned Sumatra refused", "signature" in str(exc))
    # D5 no Sumatra on Windows = blocker, never gsprint/shell done
    pa.find_sumatra = lambda c: None
    real_platform = pa.sys.platform
    pa.sys.platform = "win32"
    try:
        check("D5 panel blocker text without Sumatra",
              "SumatraPDF" in pa.print_blocker_bn(cfg))
        try:
            pa.print_pdf(cfg, pdf)
            check("D5 no fallback done without Sumatra", False)
        except pa.SumatraMissingError:
            check("D5 no fallback done without Sumatra", True)
    finally:
        pa.sys.platform = real_platform
finally:
    pa.subprocess.run = real_run
    pa.find_sumatra = real_find
    pa.verify_sumatra_signature = real_verify
    pa.printer_ready = real_ready
    os.environ.pop("OPENROUTER_API_KEY", None)
    os.environ.pop("PHOTO_PRINT_SHOP_PIN", None)
check("D5 gsprint/shell routes removed",
      "gsprint" not in pa.print_pdf.__code__.co_names
      and "ShellExecute" not in Path(
          ROOT / "print_agent.py").read_text(encoding="utf-8"))

# D13 sanitize / copies cap / download cap
check("D13 order id whitelist",
      pa.valid_order_id("ord-2026_abc")
      and not pa.valid_order_id("../etc/passwd")
      and not pa.valid_order_id("a/b")
      and not pa.valid_order_id(""))
check("D13 copies cap", pa.safe_copies({"copies": 50}) == 50)
try:
    pa.safe_copies({"copies": 51})
    check("D13 copies >50 rejected", False)
except RuntimeError:
    check("D13 copies >50 rejected", True)


class FakeResp:
    def __init__(self, data):
        self._data = data
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n=-1):
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


real_urlopen = pa.urllib.request.urlopen
try:
    pa.urllib.request.urlopen = lambda req, timeout=0: FakeResp(
        b"x" * 5000)
    try:
        pa.download("http://x/f", tmp / "big.bin", max_bytes=1000)
        check("D13 download cap enforced", False)
    except RuntimeError:
        check("D13 download cap enforced",
              not (tmp / "big.bin").exists())
    pa.urllib.request.urlopen = lambda req, timeout=0: FakeResp(b"ok")
    pa.download("http://x/f", tmp / "small.bin", max_bytes=1000)
    check("D13 small download ok",
          (tmp / "small.bin").read_bytes() == b"ok")
finally:
    pa.urllib.request.urlopen = real_urlopen

# D6 atomic ledger + corrupt backup fail-closed
ledger = {"ord-1": {"copies_done": 1, "updated_epoch": 1}}
pa._save_ledger(ledger)
check("D6 ledger written", json.loads(
    pa.LEDGER_PATH.read_text())["ord-1"]["copies_done"] == 1)
check("D6 no temp file left",
      not list(home.glob(".agent_ledger.json.tmp-*")))
pa.LEDGER_PATH.write_text("{corrupt", encoding="utf-8")
try:
    pa._load_ledger()
    check("D6 corrupt ledger fail-closed", False)
except pa.LedgerCorruptError:
    backups = list(home.glob("agent_ledger.json.corrupt-*"))
    check("D6 corrupt ledger backup + Bangla warning",
          len(backups) == 1 and "নষ্ট" in pa.LEDGER_WARNING_BN)
pa.LEDGER_PATH.unlink()

# S7 claim: another live process blocks, merge keeps copies_done
pa._save_ledger({"ord-2": {"copies_done": 2, "updated_epoch": 5,
                           "claim_pid": os.getpid() + 99999,
                           "claim_epoch": __import__("time").time()}})
mine = {"ord-2": {"copies_done": 0, "updated_epoch": 1}}
check("S7 fresh claim by other process blocks",
      pa.claim_order("ord-2", mine) is False)
pa._save_ledger(mine)
disk = json.loads(pa.LEDGER_PATH.read_text())
check("S7 stale save cannot erase copies_done/claim",
      disk["ord-2"]["copies_done"] == 2
      and disk["ord-2"]["claim_pid"] == os.getpid() + 99999)
pa.LEDGER_PATH.unlink()
ledger = {}
check("S7 own claim succeeds", pa.claim_order("ord-3", ledger))
pa.release_claim("ord-3", ledger)
check("S7 claim released",
      "claim_pid" not in json.loads(
          pa.LEDGER_PATH.read_text())["ord-3"])

# ---------------------------------------------------------- S2 Word
def make_docx(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


base_docx = {"word/document.xml": "<w:document/>"}
check("S2 plain docx ok",
      doc_print.validate_document("a.docx", make_docx(base_docx))
      == ".docx")
hyperlink_rels = (
    '<?xml version="1.0"?><Relationships '
    'xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships"><Relationship Id="r1" Type="http://schemas.'
    'openxmlformats.org/officeDocument/2006/relationships/'
    'hyperlink" Target="https://example.com" '
    'TargetMode="External"/></Relationships>')
check("S2 plain hyperlink allowed", doc_print.validate_document(
    "cv.docx", make_docx({**base_docx,
                          "word/_rels/document.xml.rels":
                          hyperlink_rels})) == ".docx")
template_rels = hyperlink_rels.replace(
    "hyperlink", "attachedTemplate").replace(
    "https://example.com", "file:///evil/template.dotm")
for label, entries in (
    ("external template rel rejected",
     {**base_docx, "word/_rels/document.xml.rels": template_rels}),
    ("attachedTemplate in settings rejected",
     {**base_docx, "word/settings.xml":
      "<w:settings><w:attachedTemplate/></w:settings>"}),
    ("OLE embedding rejected",
     {**base_docx, "word/embeddings/oleObject1.bin": b"x"}),
    ("ActiveX rejected",
     {**base_docx, "word/activeX/activeX1.xml": "<x/>"}),
    ("macro rejected",
     {**base_docx, "word/vbaProject.bin": b"x"}),
    ("zip path traversal rejected",
     {**base_docx, "../evil.xml": "x"}),
):
    try:
        doc_print.validate_document("evil.docx", make_docx(entries))
        check("S2 " + label, False)
    except ValueError:
        check("S2 " + label, True)
# zip bomb ratio
bomb = make_docx({**base_docx,
                  "word/big.xml": b"A" * (3 * 1024 * 1024)})
try:
    doc_print.validate_document("bomb.docx", bomb)
    check("S2 zip-bomb ratio rejected", False)
except ValueError:
    check("S2 zip-bomb ratio rejected", True)
# entry count
many = make_docx({**base_docx, **{
    f"word/f{i}.xml": "x" for i in range(doc_print.MAX_ZIP_ENTRIES)}})
try:
    doc_print.validate_document("many.docx", many)
    check("S2 zip entry cap rejected", False)
except ValueError:
    check("S2 zip entry cap rejected", True)
os.environ["OPENAI_API_KEY"] = "must-not-leak"
env = doc_print.scrubbed_env({"QRPRINT_DOC": "x.docx"})
check("S2 Word env scrubbed",
      "OPENAI_API_KEY" not in env and env["QRPRINT_DOC"] == "x.docx")
os.environ.pop("OPENAI_API_KEY", None)
check("S2 link/field update off (COM + PowerShell)",
      "UpdateLinksAtOpen" in Path(
          ROOT / "doc_print.py").read_text(encoding="utf-8")
      and "UpdateFieldsAtPrint" in doc_print._PS_WORD
      and "AutomationSecurity = 3" in doc_print._PS_WORD)

# ------------------------------------------------- S4 AI reservation
audit_path = tmp / "ai_audit.jsonl"
cfg_ai = {"ai_daily_cap": 2, "ai_daily_budget_usd": 0.5}
r1 = aisec.reserve_ai_call(cfg_ai, audit_path, 0.02, "m", "openrouter")
check("S4 reservation counts attempt immediately",
      aisec.daily_ai_stats(audit_path)["calls"] == 1
      and aisec.daily_ai_stats(audit_path)["cost_usd"] == 0.02)
# server's later ai_call (no reservation id) must not double-count
aisec.audit("ai_call", path=audit_path, cost_usd=0.007, model="m")
stats = aisec.daily_ai_stats(audit_path)
check("S4 server ai_call matched, no double count",
      stats["calls"] == 1 and stats["cost_usd"] == 0.02)
aisec.reserve_ai_call(cfg_ai, audit_path, 0.02, "m", "openrouter")
try:
    aisec.reserve_ai_call(cfg_ai, audit_path, 0.02, "m", "openrouter")
    check("S4 cap blocks third attempt", False)
except aisec.AiBudgetBlocked:
    check("S4 cap blocks third attempt", True)
check("S4 cap_reached after reservations",
      aisec.cap_reached(cfg_ai, audit_path) is not None)
# budget: estimate that would exceed budget is refused pre-call
try:
    aisec.reserve_ai_call({"ai_daily_cap": 20,
                           "ai_daily_budget_usd": 0.03},
                          tmp / "a2.jsonl", 0.05)
    check("S4 budget reservation refused", False)
except aisec.AiBudgetBlocked:
    check("S4 budget reservation refused", True)
# fail closed: audit path is a directory
blocker_dir = tmp / "audit-dir"
blocker_dir.mkdir()
try:
    aisec.reserve_ai_call(cfg_ai, blocker_dir, 0.02)
    check("S4 unwritable audit fail-closed", False)
except aisec.AiBudgetBlocked:
    check("S4 unwritable audit fail-closed", True)
# cache key traversal
check("S7 cache key traversal refused",
      aisec.cache_get("../../etc/passwd", tmp) is None)
aisec.cache_put("a" * 64, b"img", {"model": "m"}, tmp / "cache")
check("S7 cache atomic put/get",
      aisec.cache_get("a" * 64, tmp / "cache")[0] == b"img")

# ------------------------------------------------- S6 AI validation
def photo_bytes(bg=(173, 216, 240), face=(90, 70, 60), size=(449, 567)):
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    d.ellipse([size[0] * .3, size[1] * .18,
               size[0] * .7, size[1] * .55], fill=face)
    d.rectangle([size[0] * .2, size[1] * .6,
                 size[0] * .8, size[1]], fill=(40, 40, 90))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


original = photo_bytes()
good = photo_bytes()
v = ore.validate_ai_output(original, good, "#add8f0")
check("S6 identical output passes", v["ok"], )
v = ore.validate_ai_output(original, photo_bytes(bg=(255, 0, 0)),
                           "#add8f0")
check("S6 background colour change rejected",
      not v["ok"] and "background-colour-changed" in v["reasons"])
v = ore.validate_ai_output(original,
                           photo_bytes(size=(567, 449)), "#add8f0")
check("S6 aspect/framing change rejected",
      not v["ok"] and "aspect-changed" in v["reasons"])
v = ore.validate_ai_output(original, b"not an image", "#add8f0")
check("S6 undecodable output rejected",
      not v["ok"] and "edited-undecodable" in v["reasons"])
# face moved/lost via detector seam
real_detect = se.detect_face
try:
    calls = {"n": 0}

    def fake_detect(img):
        calls["n"] += 1
        return (150, 100, 150, 180) if calls["n"] % 2 == 1 else None

    se.detect_face = fake_detect
    v = ore.validate_ai_output(original, good, "#add8f0")
    check("S6 face lost rejected",
          not v["ok"] and "face-lost" in v["reasons"])
finally:
    se.detect_face = real_detect

# edit_image: rejected output raises, reservation still counted,
# customer-facing message says no AI charge
os.environ["AI_PROVIDER"] = "openrouter"
os.environ["OPENROUTER_API_KEY"] = "test-key"
os.environ["OPENROUTER_IMAGE_MODEL"] = "openai/gpt-image-2"


class Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_for(img_bytes):
    payload = {"data": [{"b64_json":
                         base64.b64encode(img_bytes).decode()}],
               "usage": {"cost": 0.007}}
    return lambda req, timeout=None: Resp(payload)


audit2 = tmp / "ai2.jsonl"
try:
    ore.edit_image(original, opener=opener_for(
        photo_bytes(bg=(255, 0, 0))), background_hex="#add8f0",
        reserve=True, cfg=cfg_ai, audit_path=audit2)
    check("S6 edit_image rejects bad output", False)
except ore.AiOutputRejected as exc:
    check("S6 edit_image rejects bad output, no AI charge",
          "টাকা লাগবে না" in str(exc))
check("S4 rejected attempt still counted in budget",
      aisec.daily_ai_stats(audit2)["calls"] == 1)
edited, info = ore.edit_image(
    original, opener=opener_for(good), background_hex="#add8f0",
    reserve=True, cfg=cfg_ai, audit_path=audit2)
check("S6 good output returned with validation+reservation",
      edited == good and info["validation"]["ok"]
      and info["reservation_id"])
for k in ("AI_PROVIDER", "OPENROUTER_API_KEY",
          "OPENROUTER_IMAGE_MODEL"):
    os.environ.pop(k, None)

# ------------------------------------------------- P2 safe margin
default_layout = se.plan_layout(38, 48, 4)
check("P2 default layout unchanged (3mm side margin)",
      default_layout.margin_x_mm == 3.0
      and default_layout.cols == 4)
safe_layout = se.plan_layout(38, 48, 4, safe_margin_mm=6)
check("P2 safe margin honoured all sides",
      safe_layout.margin_x_mm >= 6 and safe_layout.margin_y_mm >= 6
      and safe_layout.margin_x_mm + safe_layout.used_w_mm <= 210 - 6
      and safe_layout.photo_w_mm in (38, 48))
try:
    se.plan_layout(38, 48, 4, safe_margin_mm=99)
    check("P2 absurd safe margin rejected", False)
except ValueError:
    check("P2 absurd safe margin rejected", True)

# ------------------------------------------------- poster
poster = qr_poster.make_poster(
    "কসমিড মার্ট", "http://192.168.1.10:8765/",
    str(tmp / "poster"), prices={4: 20, 8: 40}, ai_price=2,
    doc_prices={"bw": 5, "colour": 20})
check("poster services list shown",
      "ID কার্ড" in poster["services_shown"]
      and "Word" in poster["services_shown"])
check("poster QR decode-back checked + exact URL",
      poster["qr_decode_checked"]
      and poster["qr_decoded_url"] == "http://192.168.1.10:8765/")
try:
    qr_img, _m, _b = qr_poster.make_qr_image("http://example.com/")
    qr_poster.verify_poster_qr(qr_img, qr_img, "http://other.example/")
    check("poster QR mismatch refused", False)
except ValueError:
    check("poster QR mismatch refused", True)

print(f"\nPASS deep print/AI/security: {len(checks)} checks")

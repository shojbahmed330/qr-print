#!/usr/bin/env python3
"""Document printing (owner 2026-12-29): PDF / DOC / DOCX / JPG / PNG
+ ID card (front, optional back, one A4 page).

Customer uploads from own internet (cloud or LAN), chooses copies,
black-white/colour and page range; system counts pages, shows
price (per-page rates in shop config), order goes to the desktop
app/printer like photo orders.

Security: extension + magic-byte check, 20MB cap, DOCX with macros
(vbaProject), ActiveX, embedded OLE objects, external
template/linked-image/subdocument relationships rejected outright
(plain hyperlinks allowed); zip entry/count/ratio limits against
zip bombs. Word/PowerShell/LibreOffice/Ghostscript children get a
scrubbed allowlist environment — AI keys, shop PIN and cloud
tokens never leak into a process opening a customer file.
Link/field auto-update is switched OFF in Word before opening. Owner decision 2026-12-29: Word
documents print through Microsoft Word itself (COM automation,
macros force-disabled, no dialogs, close without saving) so the
format is exactly as authored; shop PCs are REQUIRED to have
Microsoft Word installed. LibreOffice headless (isolated profile,
timeout) is only a fallback when Word is missing, with a clear
Bangla notice; PDF works regardless. Files expire with preview.

Honest limits: Word layout depends on fonts on the shop PC.
Bangla Unicode fonts render fine if installed; old Bijoy/
SutonnyMJ documents may shift/break unless that font is installed
on the shop PC — operator should glance at page 1 in the queue.
Black-white: the PDF itself is forced to grayscale (Ghostscript,
PyMuPDF or pdftoppm rasterise) and/or the print route is told
monochrome; a B/W order is never silently printed in colour.
Word runs in a child process with a hard timeout: a hung Word
(password/repair/activation dialog) is killed — only the WINWORD
process this job started, never the operator's own Word — so one
bad document cannot block the whole queue forever.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import sys
import tempfile
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

MAX_DOC_BYTES = 20 * 1024 * 1024
ALLOWED = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
MAX_IMAGE_PIXELS = 60_000_000
# Zip-bomb limits for DOCX (a real document is far below these).
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024
MAX_ZIP_ENTRY_BYTES = 100 * 1024 * 1024
MAX_ZIP_RATIO = 200          # uncompressed/compressed per entry

_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
    "COMSPEC", "TEMP", "TMP", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "OS",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "HOME",
    "LANG", "LC_ALL", "TZ",
)


def scrubbed_env(extra: dict | None = None) -> dict:
    """Allowlist environment for child processes opening customer
    files (S2): secrets in the parent env (AI key, shop PIN,
    cloud token) must never reach Word/PowerShell/LibreOffice."""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST
           if k in os.environ}
    if extra:
        env.update(extra)
    return env


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# Relationship types that make Word fetch/execute something
# outside the document. Plain hyperlinks are NOT in this list:
# a CV with links must still print.
_EXTERNAL_REL_TYPES = (
    "attachedtemplate", "oleobject", "package", "subdocument",
    "control", "activexcontrol", "image", "chart", "video",
    "audio", "externalLink".lower(),
)


def _validate_docx(data: bytes) -> None:
    """Deep DOCX check (S2): zip limits, macros/ActiveX/OLE
    embeddings, external template/linked content relationships."""
    import io
    import xml.etree.ElementTree as ET
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except Exception:
        raise ValueError("DOCX ফাইলটা খোলা যাচ্ছে না।") from None
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ValueError("Word ফাইলটা অস্বাভাবিক বড়/জটিল। "
                         "PDF করে আবার দিন।")
    total_uncompressed = 0
    names = []
    for info in infos:
        name = info.filename.replace("\\", "/")
        names.append(name)
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError("Word ফাইলটা ঠিক নয়। PDF করে দিন।")
        if info.flag_bits & 0x1:
            raise ValueError("Password-ওয়ালা Word ফাইল নেওয়া হয় না। "
                             "Password তুলে বা PDF করে দিন।")
        total_uncompressed += info.file_size
        if info.file_size > MAX_ZIP_ENTRY_BYTES or \
                total_uncompressed > MAX_ZIP_UNCOMPRESSED:
            raise ValueError("Word ফাইলটা অস্বাভাবিক বড়। "
                             "PDF করে আবার দিন।")
        if info.file_size > 1024 * 1024 and info.compress_size > 0 \
                and info.file_size / info.compress_size \
                > MAX_ZIP_RATIO:
            raise ValueError("Word ফাইলটা অস্বাভাবিক (zip bomb "
                             "মনে হচ্ছে)। PDF করে আবার দিন।")
    lower = [n.lower() for n in names]
    if not any(n.startswith("word/") for n in lower):
        raise ValueError("এটা Word ফাইল মনে হচ্ছে না।")
    if any("vbaproject" in n or "/macros/" in n
           or n.endswith("vbadata.xml") for n in lower):
        raise ValueError("Macro-ওয়ালা Word ফাইল নেওয়া হয় না। "
                         "Macro ছাড়া save করে আবার দিন।")
    if any("/activex/" in n or n.startswith("word/activex")
           or "/embeddings/" in n or "oleobject" in n
           for n in lower):
        raise ValueError("ভেতরে embedded object/ActiveX-ওয়ালা "
                         "Word ফাইল নেওয়া হয় না। PDF করে দিন।")
    # External relationships + attached template: Word would
    # fetch these from the network/disk on open (S2).
    for info, name in zip(infos, lower):
        if not (name.endswith(".rels")
                or name == "word/settings.xml"):
            continue
        if info.file_size > 2 * 1024 * 1024:
            raise ValueError("Word ফাইলটা ঠিক নয়। PDF করে দিন।")
        try:
            raw = zf.read(info.filename)
        except Exception:
            raise ValueError("DOCX ফাইলটা খোলা যাচ্ছে না।") from None
        if name == "word/settings.xml":
            if b"attachedTemplate" in raw:
                raise ValueError(
                    "বাইরের template-যুক্ত Word ফাইল নেওয়া হয় না। "
                    "PDF করে আবার দিন।")
            continue
        try:
            root = ET.fromstring(raw)
        except Exception:
            raise ValueError("Word ফাইলটা ঠিক নয়। "
                             "PDF করে দিন।") from None
        for rel in root:
            rel_type = str(rel.get("Type") or "").lower()
            target_mode = str(rel.get("TargetMode") or "").lower()
            target = str(rel.get("Target") or "")
            kind = rel_type.rsplit("/", 1)[-1]
            if target_mode == "external" and (
                    kind in _EXTERNAL_REL_TYPES
                    or kind != "hyperlink"):
                raise ValueError(
                    "বাইরের ফাইল/link-যুক্ত Word ফাইল নেওয়া হয় "
                    "না। PDF করে আবার দিন।")
            if kind == "attachedtemplate":
                raise ValueError(
                    "বাইরের template-যুক্ত Word ফাইল নেওয়া হয় না। "
                    "PDF করে আবার দিন।")
            if target.lower().startswith(
                    ("file:", "\\", "ms-msdt:", "search-ms:")):
                raise ValueError(
                    "বাইরের ফাইল/link-যুক্ত Word ফাইল নেওয়া হয় "
                    "না। PDF করে আবার দিন।")


def _validate_doc(data: bytes) -> None:
    """Legacy .doc (OLE container): reject macro project and
    embedded OLE package streams by their stream names. A full
    OLE parse is out of scope; Word still opens it with macros
    force-disabled and link/field update off."""
    def utf16(text: str) -> bytes:
        return text.encode("utf-16-le")
    if utf16("_VBA_PROJECT") in data or b"_VBA_PROJECT" in data:
        raise ValueError("Macro-ওয়ালা Word ফাইল নেওয়া হয় না। "
                         "Macro ছাড়া save করে আবার দিন।")
    if utf16("Ole10Native") in data or utf16("Package") in data \
            and utf16("Ole") in data:
        raise ValueError("ভেতরে embedded object-ওয়ালা Word ফাইল "
                         "নেওয়া হয় না। PDF করে দিন।")


def validate_document(name: str, data: bytes) -> str:
    ext = Path(name or "").suffix.lower()
    if ext not in ALLOWED:
        raise ValueError("শুধু PDF, Word, JPG বা PNG ফাইল দেওয়া যাবে।")
    if not data or len(data) > MAX_DOC_BYTES:
        raise ValueError("ফাইল অনেক বড় (সর্বোচ্চ ২০ MB)।")
    if ext == ".pdf" and not data.startswith(b"%PDF"):
        raise ValueError("এটা আসল PDF ফাইল মনে হচ্ছে না।")
    if ext == ".docx":
        if not data.startswith(b"PK"):
            raise ValueError("এটা আসল DOCX ফাইল মনে হচ্ছে না।")
        _validate_docx(data)
    if ext == ".doc":
        if not data.startswith(b"\xd0\xcf\x11\xe0"):
            raise ValueError("এটা আসল DOC ফাইল মনে হচ্ছে না।")
        _validate_doc(data)
    if ext in IMAGE_EXTS:
        magic_ok = (data.startswith(b"\xff\xd8\xff") if ext != ".png"
                    else data.startswith(b"\x89PNG\r\n\x1a\n"))
        if not magic_ok:
            raise ValueError("এটা আসল JPG/PNG ছবি মনে হচ্ছে না।")
        import io
        from PIL import Image
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.verify()
            with Image.open(io.BytesIO(data)) as im:
                w, h = im.size
                fmt = im.format
        except Exception:
            raise ValueError("ছবিটা খোলা যাচ্ছে না। অন্য ছবি দিন।") from None
        if fmt not in ("JPEG", "PNG") or w < 50 or h < 50 \
                or w * h > MAX_IMAGE_PIXELS:
            raise ValueError("ছবিটা ঠিক নয় বা অনেক বড়।")
    return ext

A4_W, A4_H = 2480, 3508          # A4 at 300 dpi
A4_MARGIN = 150                  # ~12.7mm white margin


def _load_rgb(path: Path):
    """Image -> RGB on white (alpha flattened), EXIF orientation."""
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(path))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.split()[3])
        return bg
    return im.convert("RGB")


def _a4_canvas():
    from PIL import Image
    return Image.new("RGB", (A4_W, A4_H), "white")


def _paste_fit(canvas, im, box):
    """Paste im fitted inside box (x,y,w,h): aspect kept, no crop."""
    from PIL import Image
    x, y, bw, bh = box
    scale = min(bw / im.width, bh / im.height)
    nw, nh = max(1, round(im.width * scale)), max(1, round(im.height * scale))
    resized = im.resize((nw, nh), Image.LANCZOS)
    canvas.paste(resized, (x + (bw - nw) // 2, y + (bh - nh) // 2))
    return nw, nh


def _finish_a4(canvas, out_pdf: Path, preview_jpg: Path | None,
               grayscale: bool):
    if grayscale:
        canvas = canvas.convert("L").convert("RGB")
    if preview_jpg is not None:
        prev = canvas.copy()
        prev.thumbnail((620, 877))
        prev.save(preview_jpg, "JPEG", quality=88)
    canvas.save(out_pdf, "PDF", resolution=300.0)
    return out_pdf


def image_to_a4_pdf(src: Path, out_pdf: Path,
                    preview_jpg: Path | None = None,
                    grayscale: bool = False) -> Path:
    """JPG/PNG document: full A4 page, aspect kept, no crop,
    white margins (photocopy style)."""
    canvas = _a4_canvas()
    _paste_fit(canvas, _load_rgb(src),
               (A4_MARGIN, A4_MARGIN,
                A4_W - 2 * A4_MARGIN, A4_H - 2 * A4_MARGIN))
    return _finish_a4(canvas, out_pdf, preview_jpg, grayscale)


def idcard_to_a4_pdf(front: Path, back: Path | None, out_pdf: Path,
                     preview_jpg: Path | None = None,
                     grayscale: bool = False) -> Path:
    """ID card photocopy style (owner 2026-12-29): front above
    back on ONE A4 page, enlarged readable, the pair centred
    horizontally AND vertically in the middle of the page
    (not full page, not stuck to the top), no crop.
    Front only -> centred in the middle too."""
    canvas = _a4_canvas()
    images = [_load_rgb(front)]
    if back is not None:
        images.append(_load_rgb(back))
    # sheet_engine plan: portrait sides rotate so the printed card
    # is the full 100mm wide; pair centred; cut guides outside.
    import sheet_engine
    plan = sheet_engine.idcard_placements(
        [(im.width, im.height) for im in images],
        page_px=(A4_W, A4_H), margin_px=A4_MARGIN)
    for im, place in zip(images, plan):
        if place.get("rotate"):
            im = im.rotate(-90, expand=True)
        _paste_fit(canvas, im, tuple(place["box"]))
    sheet_engine.draw_cut_guides(canvas, [tuple(p["box"]) for p in plan])
    return _finish_a4(canvas, out_pdf, preview_jpg, grayscale)

def pdf_page_count(pdf: Path) -> int:
    from pypdf import PdfReader
    return len(PdfReader(str(pdf)).pages)


_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def parse_page_range(text: str, total: int) -> list[int]:
    """'1-3,5' -> [0,1,2,4] (0-based). Empty = all pages.
    Bangla digits (১-৩) and en-dash are accepted too."""
    text = (text or "").strip().translate(_BN_DIGITS)
    text = text.replace("–", "-").replace("—", "-")
    if not text:
        return list(range(total))
    pages: list[int] = []
    for part in text.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b > total or a > b:
                raise ValueError(
                    f"পৃষ্ঠার range ঠিক নয়। মোট {total} পৃষ্ঠা আছে।")
            pages.extend(range(a - 1, b))
        elif part.isdigit():
            n = int(part)
            if n < 1 or n > total:
                raise ValueError(
                    f"পৃষ্ঠার range ঠিক নয়। মোট {total} পৃষ্ঠা আছে।")
            pages.append(n - 1)
        else:
            raise ValueError("পৃষ্ঠা লিখুন এভাবে: 1-3,5 (ফাঁকা = সব)")
    seen, out = set(), []
    for p in pages:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def extract_pages(pdf: Path, pages: list[int], out: Path) -> Path:
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(str(pdf))
    writer = PdfWriter()
    for i in pages:
        writer.add_page(reader.pages[i])
    with open(out, "wb") as fh:
        writer.write(fh)
    return out


def pages_text(pages: list[int]) -> str:
    """[1,2,4] (0-based) -> '2-3,5' for Word PrintOut Pages=."""
    nums = [p + 1 for p in pages]
    parts, start, prev = [], None, None
    for n in nums + [None]:
        if start is None:
            start = prev = n
        elif n is not None and n == prev + 1:
            prev = n
        else:
            parts.append(str(start) if start == prev
                         else f"{start}-{prev}")
            start = prev = n
    return ",".join(parts)


WORD_MISSING_BN = ("দোকানের computer-এ Microsoft Word নেই। "
                   "এই software চালাতে Microsoft Word বসানো "
                   "বাধ্যতামূলক। Word বসিয়ে আবার চেষ্টা করুন, "
                   "বা customer-কে PDF করে দিতে বলুন।")
WORD_FALLBACK_BN = ("Microsoft Word পাওয়া যায়নি বলে LibreOffice "
                    "দিয়ে করা হয়েছে — format একটু সরে যেতে পারে। "
                    "ঠিক format-এর জন্য দোকানের computer-এ "
                    "Microsoft Word বসান (বাধ্যতামূলক)।")


WORD_TIMEOUT_SECONDS = 180
WORD_TIMEOUT_BN = ("Microsoft Word আটকে গিয়েছিল (অনেকক্ষণ সাড়া দেয়নি), "
                   "তাই বন্ধ করে দেওয়া হয়েছে। ফাইলটা Word-এ খুলে "
                   "দেখুন password/সমস্যা আছে কিনা, বা PDF করে দিন।")


def _winword_pids() -> set[int]:
    """PIDs of running WINWORD.EXE (Windows only; empty elsewhere).
    Used to kill ONLY the Word this job started on timeout — the
    operator's own open Word documents must never be killed."""
    if not sys.platform.startswith("win"):
        return set()
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq WINWORD.EXE",
             "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
            env=scrubbed_env())
        pids = set()
        for line in out.stdout.splitlines():
            parts = [p.strip().strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                pids.add(int(parts[1]))
        return pids
    except Exception:
        return set()


def _kill_pid(pid: int) -> None:
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15, env=scrubbed_env())
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _kill_new_winword(before: set[int]) -> list[int]:
    killed = []
    for pid in _winword_pids() - before:
        _kill_pid(pid)
        killed.append(pid)
    return killed


def _run_with_timeout(cmd, timeout: float, env=None):
    """Run a child process; on timeout kill its whole tree plus any
    WINWORD it spawned, then raise a Bangla timeout error."""
    before = _winword_pids()
    proc = subprocess.Popen(cmd, env=env if env is not None
                            else scrubbed_env(),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_pid(proc.pid)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        _kill_new_winword(before)
        raise TimeoutError(WORD_TIMEOUT_BN) from None
    if proc.returncode != 0:
        tail = (err or out or "").strip()[-500:]
        raise RuntimeError(tail or f"exit {proc.returncode}")
    return out


def word_worker_main(argv: list[str]) -> int:
    """Child-process entry: desktop_app --word-worker <action> <src>
    <out_pdf> <printer> <pages> <copies>. Runs Word COM here so the
    parent can time out and kill us if Word hangs on a dialog."""
    action, src, out_pdf, printer, pages, copies = (
        list(argv) + ["", "", "", "", "", "1"])[:6]
    _word_via_win32com(action, Path(src),
                       Path(out_pdf) if out_pdf else None,
                       printer, pages, int(copies or 1))
    return 0


def _word_via_win32com(action, src: Path, out_pdf: Path | None,
                       printer: str, pages: str, copies: int):
    """Run Word COM via pywin32. Raises on any failure."""
    import win32com.client  # pywin32 (desktop requirement)
    word = win32com.client.DispatchEx("Word.Application")
    try:
        word.Visible = False
        word.DisplayAlerts = 0            # wdAlertsNone: no dialogs
        word.AutomationSecurity = 3       # force-disable macros
        # S2: never fetch/update external links or fields on
        # open/print — a customer file must not reach the network
        # or the shop PC's files by itself.
        for opt in ("UpdateLinksAtOpen", "UpdateFieldsAtPrint",
                    "UpdateFieldsWithTrackChanges",
                    "ConfirmConversions", "SaveNormalPrompt"):
            try:
                setattr(word.Options, opt, False)
            except Exception:
                pass
        doc = word.Documents.Open(
            str(src), ConfirmConversions=False, ReadOnly=True,
            AddToRecentFiles=False, Visible=False)
        try:
            if action == "export_pdf":
                doc.ExportAsFixedFormat(str(out_pdf), 17)  # wdExportPDF
            else:
                if printer:
                    word.ActivePrinter = printer
                doc.PrintOut(Background=False, Range=4,  # wdPrintRangeOfPages
                             Pages=pages, Copies=max(1, copies),
                             Collate=True)
        finally:
            doc.Close(SaveChanges=False)
    finally:
        word.Quit()


_PS_WORD = r"""
$ErrorActionPreference = 'Stop'
$word = New-Object -ComObject Word.Application
try {
  $word.Visible = $false
  $word.DisplayAlerts = 0
  $word.AutomationSecurity = 3
  foreach ($opt in @('UpdateLinksAtOpen','UpdateFieldsAtPrint',
      'UpdateFieldsWithTrackChanges','ConfirmConversions',
      'SaveNormalPrompt')) {
    try { $word.Options.$opt = $false } catch {}
  }
  $doc = $word.Documents.Open($env:QRPRINT_DOC, $false, $true,
                              $false, '', '', $false, '', '',
                              0, 0, $false)
  try {
    if ($env:QRPRINT_ACTION -eq 'export_pdf') {
      $doc.ExportAsFixedFormat($env:QRPRINT_PDF, 17)
    } else {
      if ($env:QRPRINT_PRINTER) { $word.ActivePrinter = $env:QRPRINT_PRINTER }
      $doc.PrintOut($false, $false, 4, '', '', '',
                    0, [int]$env:QRPRINT_COPIES, $env:QRPRINT_PAGES,
                    0, $true, $true)
    }
  } finally { $doc.Close($false) }
} finally { $word.Quit() }
"""


def _word_via_powershell(action, src: Path, out_pdf: Path | None,
                         printer: str, pages: str, copies: int,
                         timeout: float = WORD_TIMEOUT_SECONDS):
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise RuntimeError("PowerShell not found")
    env = scrubbed_env({"QRPRINT_DOC": str(src),
               "QRPRINT_ACTION": action,
               "QRPRINT_PDF": str(out_pdf or ""),
               "QRPRINT_PRINTER": printer or "",
               "QRPRINT_PAGES": pages or "",
               "QRPRINT_COPIES": str(max(1, copies))})
    with tempfile.NamedTemporaryFile(
            "w", suffix=".ps1", delete=False,
            encoding="utf-8") as fh:
        fh.write(_PS_WORD)
        script = fh.name
    try:
        _run_with_timeout([ps, "-NoProfile", "-NonInteractive",
                           "-ExecutionPolicy", "Bypass",
                           "-File", script], timeout, env=env)
    finally:
        Path(script).unlink(missing_ok=True)


def _word_worker_cmd(action, src, out_pdf, printer, pages, copies):
    """Command that runs Word COM in a killable child process.
    Frozen exe: re-invoke ourselves with --word-worker (handled in
    desktop_app.main before the single-instance lock). Dev: a fresh
    python importing this module. Never run COM in-process: a hung
    Word dialog would block the print queue forever."""
    args = [action, str(src), str(out_pdf or ""), printer or "",
            pages or "", str(max(1, copies))]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--word-worker", *args]
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "import doc_print; "
            "raise SystemExit(doc_print.word_worker_main(sys.argv[2:]))")
    return [sys.executable, "-c", code,
            str(Path(__file__).resolve().parent), *args]


def _run_word(action, src: Path, out_pdf: Path | None = None,
              printer: str = "", pages: str = "",
              copies: int = 1,
              timeout: float = WORD_TIMEOUT_SECONDS) -> str:
    """Word COM in a child process with a hard timeout (hung Word
    is killed, only the WINWORD this job started). pywin32 worker
    first, PowerShell COM fallback. A timeout is NOT retried via
    the second route — the document itself is the problem.
    Returns route; raises RuntimeError if Word unavailable."""
    if not sys.platform.startswith("win"):
        raise RuntimeError("Microsoft Word COM is Windows-only")
    errors = []
    try:
        _run_with_timeout(
            _word_worker_cmd(action, src, out_pdf, printer, pages,
                             copies), timeout)
        return "word-win32com"
    except TimeoutError:
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"word-win32com: {exc}")
    try:
        _word_via_powershell(action, src, out_pdf, printer, pages,
                             copies, timeout=timeout)
        return "word-powershell-com"
    except TimeoutError:
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"word-powershell-com: {exc}")
    raise RuntimeError("; ".join(errors))


def _devmode_recovery_path() -> Path:
    base = Path(os.environ.get("PHOTO_PRINT_HOME")
                or Path(__file__).resolve().parent)
    return base / "printer_devmode_recovery.json"


def _apply_devmode_colour(printer: str, value: int) -> bool:
    import win32print
    handle = win32print.OpenPrinter(printer)
    try:
        info = win32print.GetPrinter(handle, 2)
        if info["pDevMode"] is None:
            return False
        info["pDevMode"].Color = value
        win32print.SetPrinter(handle, 2, info, 0)
        # verify it actually took (some drivers ignore it)
        check = win32print.GetPrinter(handle, 2)
        return bool(check["pDevMode"]
                    and check["pDevMode"].Color == value)
    finally:
        win32print.ClosePrinter(handle)


def _read_devmode_colour(printer: str) -> int | None:
    import win32print
    handle = win32print.OpenPrinter(printer)
    try:
        info = win32print.GetPrinter(handle, 2)
        return info["pDevMode"].Color if info["pDevMode"] else None
    finally:
        win32print.ClosePrinter(handle)


def restore_leftover_devmode() -> str:
    """If a previous run died while the printer DEVMODE was flipped
    to B/W (or colour), put the operator's original setting back.
    Called at app/agent start. Returns a Bangla note or ''."""
    path = _devmode_recovery_path()
    if not path.is_file() or not sys.platform.startswith("win"):
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        printer, original = data["printer"], int(data["original"])
        _apply_devmode_colour(printer, original)
        path.unlink(missing_ok=True)
        return (f"আগেরবার printer '{printer}'-এর রঙের setting "
                "ফিরিয়ে দেওয়া হয়েছে।")
    except Exception:
        return ""


def _set_printer_colour(printer: str, colour: bool):
    """B/W (or colour) via printer DEVMODE (pywin32) for ONE Word
    job. Word PrintOut has no colour option, so this is the only
    route. The original value is written to a recovery file BEFORE
    changing it and restored in finally + atexit; if the app dies
    mid-job, restore_leftover_devmode() fixes it next start, so
    the change never leaks into the operator's other prints.
    Returns a restore callable, or None if it could not be set
    AND verified."""
    restore_leftover_devmode()
    try:
        original = _read_devmode_colour(printer)
        if original is None:
            return None
        wanted = 2 if colour else 1  # DMCOLOR_COLOR/MONOCHROME
        if original == wanted:
            return lambda: None      # already right; nothing to undo
        path = _devmode_recovery_path()
        _atomic_write_text(path, json.dumps(
            {"printer": printer, "original": original,
             "ts": time.strftime("%Y-%m-%d %H:%M:%S")}))
        if not _apply_devmode_colour(printer, wanted):
            path.unlink(missing_ok=True)
            return None
    except Exception:
        return None

    done = {"restored": False}

    def restore():
        if done["restored"]:
            return
        done["restored"] = True
        try:
            _apply_devmode_colour(printer, original)
            _devmode_recovery_path().unlink(missing_ok=True)
        except Exception:
            pass  # recovery file stays; next start restores it
    atexit.register(restore)
    return restore


def print_word_document(src: Path, printer: str, pages: str,
                        copies: int, colour: bool,
                        timeout: float = WORD_TIMEOUT_SECONDS) -> str:
    """Print DOC/DOCX through Microsoft Word itself (exact format,
    selected pages, copies). Colour/B/W is forced via printer
    DEVMODE and restored after; if it cannot be forced, raise
    instead of printing colour at the B/W price (or B/W at the
    colour price)."""
    # Defense in depth: re-validate here, not only at upload —
    # this file is about to be opened by Word on the shop PC.
    if src.suffix.lower() in (".doc", ".docx"):
        validate_document(src.name, src.read_bytes())
    restore = _set_printer_colour(printer, colour) if printer else None
    if printer and restore is None:
        raise RuntimeError(
            "Printer-এর রঙের setting বদলানো যায়নি, তাই "
            + ("রঙিন" if colour else "সাদা-কালো")
            + " print নিশ্চিত করা যাচ্ছে না। Printer-এর setting "
              "দেখে আবার চেষ্টা করুন।")
    try:
        return _run_word("print", src, printer=printer,
                         pages=pages, copies=copies, timeout=timeout)
    finally:
        if restore:
            restore()



def convert_to_pdf(src: Path, work_dir: Path,
                   timeout: int = 120) -> Path:
    return convert_to_pdf_with_route(src, work_dir, timeout)[0]


def convert_to_pdf_with_route(src: Path, work_dir: Path,
                              timeout: int = 120):
    """DOC/DOCX -> PDF for page count/preview. Microsoft Word
    itself first (exact format); LibreOffice only as fallback
    with Bangla notice. Returns (pdf, route, notice_bn)."""
    if src.suffix.lower() in (".doc", ".docx"):
        validate_document(src.name, src.read_bytes())
    if src.suffix.lower() == ".pdf":
        return src, "pdf", ""
    if src.suffix.lower() in IMAGE_EXTS:
        pdf = work_dir / "document.pdf"
        image_to_a4_pdf(src, pdf, work_dir / "sheet.jpg")
        return pdf, "image-a4", ""
    pdf = work_dir / (src.stem + ".pdf")
    if sys.platform.startswith("win"):
        try:
            route = _run_word("export_pdf", src, out_pdf=pdf,
                              timeout=max(30, timeout))
            if pdf.is_file() and pdf.stat().st_size >= 500:
                return pdf, route, ""
        except Exception:
            pass  # fall through to LibreOffice fallback
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ValueError(WORD_MISSING_BN)
    profile = work_dir / "lo-profile"
    env = scrubbed_env({"HOME": str(work_dir)})
    try:
        subprocess.run(
            [soffice, f"-env:UserInstallation=file://{profile}",
             "--headless", "--norestore", "--convert-to", "pdf",
             "--outdir", str(work_dir), str(src)],
            check=True, timeout=timeout, env=env,
            capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        raise ValueError("Word ফাইল তৈরি হতে অনেক সময় লাগছে। "
                         "ছোট ফাইল দিন বা PDF করে দিন।") from None
    except subprocess.CalledProcessError:
        raise ValueError("Word ফাইলটা তৈরি করা যায়নি। "
                         "PDF করে আবার দিন।") from None
    if not pdf.is_file() or pdf.stat().st_size < 500:
        raise ValueError("Word ফাইলটা তৈরি করা যায়নি। PDF করে দিন।")
    notice = WORD_FALLBACK_BN if sys.platform.startswith("win") else ""
    return pdf, "libreoffice-fallback", notice


def _gray_via_ghostscript(pdf: Path, out: Path) -> bool:
    gs = (shutil.which("gs") or shutil.which("gswin64c")
          or shutil.which("gswin32c"))
    if not gs:
        return False
    try:
        subprocess.run(
            [gs, "-dSAFER", "-dNOPAUSE", "-sDEVICE=pdfwrite",
             "-sColorConversionStrategy=Gray",
             "-dProcessColorModel=/DeviceGray", "-dNOPAUSE", "-dBATCH",
             f"-sOutputFile={out}", str(pdf)],
            check=True, timeout=120, capture_output=True,
            env=scrubbed_env())
        return out.is_file() and out.stat().st_size > 500
    except Exception:
        return False


def _gray_via_raster(pdf: Path, out: Path, dpi: int = 300) -> bool:
    """Rasterise each page to grayscale and rebuild the PDF at the
    same physical size. PyMuPDF (bundled in the desktop exe) or
    pdftoppm (poppler) renders; PIL writes. Text becomes image —
    acceptable for a B/W print, and it truly cannot print colour."""
    images = []
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(str(pdf))
        if len(doc) > 200:
            return False
        from PIL import Image
        import io
        for page in doc:
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
            images.append(Image.open(io.BytesIO(
                pix.tobytes("png"))).convert("L"))
    except ImportError:
        pdftoppm = shutil.which("pdftoppm")
        if not pdftoppm:
            return False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(
                    [pdftoppm, "-gray", "-r", str(dpi), "-png",
                     str(pdf), str(Path(tmp) / "page")],
                    check=True, timeout=180, capture_output=True,
                     env=scrubbed_env())
                from PIL import Image
                for f in sorted(Path(tmp).glob("page*.png")):
                    with Image.open(f) as im:
                        images.append(im.convert("L").copy())
        except Exception:
            return False
    except Exception:
        return False
    if not images or len(images) > 200:
        return False
    try:
        images[0].save(out, "PDF", resolution=float(dpi),
                       save_all=True, append_images=images[1:])
        return out.is_file() and out.stat().st_size > 500
    except Exception:
        return False


def force_grayscale_pdf(pdf: Path, out: Path) -> bool:
    """True only if `out` is a real grayscale PDF (Ghostscript
    vector conversion first, rasterise second). False means the
    caller must force monochrome at the print route or refuse —
    never print colour at the B/W price."""
    return (_gray_via_ghostscript(pdf, out)
            or _gray_via_raster(pdf, out))


def to_grayscale(pdf: Path, out: Path) -> bool:
    """Back-compat name (server doc orders): now truly forces
    grayscale, not Ghostscript-only."""
    return force_grayscale_pdf(pdf, out)


def doc_price(pages: int, copies: int, colour: bool, cfg: dict) -> dict:
    rate = float(cfg.get("doc_colour_price_taka", 20) if colour
                 else cfg.get("doc_bw_price_taka", 5))
    total = rate * pages * copies
    return {"pages": pages, "copies": copies, "colour": colour,
            "rate_taka": int(rate) if rate == int(rate) else rate,
            "price_taka": int(total) if total == int(total) else total}

#!/usr/bin/env python3
"""Document printing (owner 2026-12-29): PDF / DOC / DOCX / JPG / PNG
+ ID card (front, optional back, one A4 page).

Customer uploads from own internet (cloud or LAN), chooses copies,
black-white/colour and page range; system counts pages, shows
price (per-page rates in shop config), order goes to the desktop
app/printer like photo orders.

Security: extension + magic-byte check, 20MB cap, DOCX with macros
(vbaProject) rejected outright. Owner decision 2026-12-29: Word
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
Black-white: converted to grayscale with Ghostscript when
available; otherwise the order is flagged B/W for the printer
driver/operator (price still B/W rate).
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import shutil
import subprocess
import zipfile
from pathlib import Path

MAX_DOC_BYTES = 20 * 1024 * 1024
ALLOWED = {".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
MAX_IMAGE_PIXELS = 60_000_000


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
        import io
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except Exception:
            raise ValueError("DOCX ফাইলটা খোলা যাচ্ছে না।") from None
        if any("vbaProject" in n or n.endswith(".bin")
               and "macro" in n.lower() for n in names):
            raise ValueError("Macro-ওয়ালা Word ফাইল নেওয়া হয় না। "
                             "Macro ছাড়া save করে আবার দিন।")
        if not any(n.startswith("word/") for n in names):
            raise ValueError("এটা Word ফাইল মনে হচ্ছে না।")
    if ext == ".doc" and not data.startswith(b"\xd0\xcf\x11\xe0"):
        raise ValueError("এটা আসল DOC ফাইল মনে হচ্ছে না।")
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
    card_w = round(100 / 25.4 * 300)   # 100mm wide (NID 85.6x54mm,
    # slightly larger, never smaller; height ~63mm)
    gap = 180
    images = [_load_rgb(front)]
    if back is not None:
        images.append(_load_rgb(back))
    max_h = (A4_H - 2 * A4_MARGIN - gap * (len(images) - 1)) // len(images)
    heights = []
    for im in images:
        h = round(card_w * im.height / im.width)
        heights.append(min(h, max_h))
    total = sum(heights) + gap * (len(images) - 1)
    y = (A4_H - total) // 2            # pair centred vertically
    for im, h in zip(images, heights):
        _paste_fit(canvas, im, ((A4_W - card_w) // 2, y, card_w, h))
        y += h + gap
    return _finish_a4(canvas, out_pdf, preview_jpg, grayscale)

def pdf_page_count(pdf: Path) -> int:
    from pypdf import PdfReader
    return len(PdfReader(str(pdf)).pages)


def parse_page_range(text: str, total: int) -> list[int]:
    """'1-3,5' -> [0,1,2,4] (0-based). Empty = all pages."""
    text = (text or "").strip()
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


def _word_via_win32com(action, src: Path, out_pdf: Path | None,
                       printer: str, pages: str, copies: int):
    """Run Word COM via pywin32. Raises on any failure."""
    import win32com.client  # pywin32 (desktop requirement)
    word = win32com.client.DispatchEx("Word.Application")
    try:
        word.Visible = False
        word.DisplayAlerts = 0            # wdAlertsNone: no dialogs
        word.AutomationSecurity = 3       # force-disable macros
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
                         printer: str, pages: str, copies: int):
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise RuntimeError("PowerShell not found")
    env = dict(os.environ, QRPRINT_DOC=str(src),
               QRPRINT_ACTION=action,
               QRPRINT_PDF=str(out_pdf or ""),
               QRPRINT_PRINTER=printer or "",
               QRPRINT_PAGES=pages or "",
               QRPRINT_COPIES=str(max(1, copies)))
    with tempfile.NamedTemporaryFile(
            "w", suffix=".ps1", delete=False,
            encoding="utf-8") as fh:
        fh.write(_PS_WORD)
        script = fh.name
    try:
        subprocess.run([ps, "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass",
                        "-File", script],
                       check=True, timeout=300, env=env,
                       capture_output=True, text=True)
    finally:
        Path(script).unlink(missing_ok=True)


def _run_word(action, src: Path, out_pdf: Path | None = None,
              printer: str = "", pages: str = "",
              copies: int = 1) -> str:
    """Word COM: pywin32 first, PowerShell COM fallback.
    Returns route; raises RuntimeError if Word unavailable."""
    if not sys.platform.startswith("win"):
        raise RuntimeError("Microsoft Word COM is Windows-only")
    errors = []
    for name, fn in (("word-win32com", _word_via_win32com),
                     ("word-powershell-com", _word_via_powershell)):
        try:
            fn(action, src, out_pdf, printer, pages, copies)
            return name
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
    raise RuntimeError("; ".join(errors))


def _set_printer_colour(printer: str, colour: bool):
    """Best-effort B/W via printer DEVMODE (pywin32). Returns a
    restore callable or None. Word PrintOut has no colour option,
    so this is the only route; without pywin32 B/W is not forced."""
    try:
        import win32print
        handle = win32print.OpenPrinter(printer)
        info = win32print.GetPrinter(handle, 2)
        devmode = info["pDevMode"]
        original = devmode.Color
        devmode.Color = 2 if colour else 1  # DMCOLOR_COLOR/MONOCHROME
        info["pDevMode"] = devmode
        win32print.SetPrinter(handle, 2, info, 0)
        win32print.ClosePrinter(handle)
    except Exception:
        return None

    def restore():
        try:
            import win32print
            handle = win32print.OpenPrinter(printer)
            info = win32print.GetPrinter(handle, 2)
            info["pDevMode"].Color = original
            win32print.SetPrinter(handle, 2, info, 0)
            win32print.ClosePrinter(handle)
        except Exception:
            pass
    return restore


def print_word_document(src: Path, printer: str, pages: str,
                        copies: int, colour: bool) -> str:
    """Print DOC/DOCX through Microsoft Word itself (exact format,
    selected pages, copies). B/W forced via printer DEVMODE when
    pywin32 is available; otherwise route name flags the limit."""
    restore = _set_printer_colour(printer, colour) if printer else None
    try:
        route = _run_word("print", src, printer=printer,
                          pages=pages, copies=copies)
    finally:
        if restore:
            restore()
    if not colour and not restore:
        route += " (B/W not forced: pywin32/printer setting "
        route += "unavailable — check printer colour setting)"
    return route



def convert_to_pdf(src: Path, work_dir: Path,
                   timeout: int = 120) -> Path:
    return convert_to_pdf_with_route(src, work_dir, timeout)[0]


def convert_to_pdf_with_route(src: Path, work_dir: Path,
                              timeout: int = 120):
    """DOC/DOCX -> PDF for page count/preview. Microsoft Word
    itself first (exact format); LibreOffice only as fallback
    with Bangla notice. Returns (pdf, route, notice_bn)."""
    if src.suffix.lower() == ".pdf":
        return src, "pdf", ""
    if src.suffix.lower() in IMAGE_EXTS:
        pdf = work_dir / "document.pdf"
        image_to_a4_pdf(src, pdf, work_dir / "sheet.jpg")
        return pdf, "image-a4", ""
    pdf = work_dir / (src.stem + ".pdf")
    if sys.platform.startswith("win"):
        try:
            route = _run_word("export_pdf", src, out_pdf=pdf)
            if pdf.is_file() and pdf.stat().st_size >= 500:
                return pdf, route, ""
        except Exception:
            pass  # fall through to LibreOffice fallback
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ValueError(WORD_MISSING_BN)
    profile = work_dir / "lo-profile"
    env = dict(os.environ, HOME=str(work_dir))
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


def to_grayscale(pdf: Path, out: Path) -> bool:
    """True if Ghostscript converted it; False = flag-only B/W."""
    gs = shutil.which("gs") or shutil.which("gswin64c")
    if not gs:
        return False
    try:
        subprocess.run(
            [gs, "-sDEVICE=pdfwrite", "-sColorConversionStrategy=Gray",
             "-dProcessColorModel=/DeviceGray", "-dNOPAUSE", "-dBATCH",
             f"-sOutputFile={out}", str(pdf)],
            check=True, timeout=120, capture_output=True)
        return out.is_file() and out.stat().st_size > 500
    except Exception:
        return False


def doc_price(pages: int, copies: int, colour: bool, cfg: dict) -> dict:
    rate = float(cfg.get("doc_colour_price_taka", 20) if colour
                 else cfg.get("doc_bw_price_taka", 5))
    total = rate * pages * copies
    return {"pages": pages, "copies": copies, "colour": colour,
            "rate_taka": int(rate) if rate == int(rate) else rate,
            "price_taka": int(total) if total == int(total) else total}

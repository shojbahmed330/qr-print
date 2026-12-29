#!/usr/bin/env python3
"""Document printing (owner 2026-12-29): PDF / DOC / DOCX.

Customer uploads from own internet (cloud or LAN), chooses copies,
black-white/colour and page range; system counts pages, shows
price (per-page rates in shop config), order goes to the desktop
app/printer like photo orders.

Security: extension + magic-byte check, 20MB cap, DOCX with macros
(vbaProject) rejected outright, conversion only via LibreOffice
headless with an isolated profile and timeout — macros/active
content are never executed by us; if LibreOffice is missing the
customer gets a clear Bangla error (PDF still works without it).
Files live in the preview folder and expire with it (2h).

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
import shutil
import subprocess
import zipfile
from pathlib import Path

MAX_DOC_BYTES = 20 * 1024 * 1024
ALLOWED = {".pdf", ".doc", ".docx"}


def validate_document(name: str, data: bytes) -> str:
    ext = Path(name or "").suffix.lower()
    if ext not in ALLOWED:
        raise ValueError("শুধু PDF, DOC বা DOCX ফাইল দেওয়া যাবে।")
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
    return ext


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


def convert_to_pdf(src: Path, work_dir: Path,
                   timeout: int = 120) -> Path:
    """DOC/DOCX -> PDF via LibreOffice headless (isolated profile,
    no macro execution). PDF passes through unchanged."""
    if src.suffix.lower() == ".pdf":
        return src
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ValueError(
            "দোকানের computer-এ LibreOffice নেই বলে Word ফাইল "
            "print করা যাচ্ছে না। PDF করে দিন, বা দোকানে বলুন।")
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
    pdf = work_dir / (src.stem + ".pdf")
    if not pdf.is_file() or pdf.stat().st_size < 500:
        raise ValueError("Word ফাইলটা তৈরি করা যায়নি। PDF করে দিন।")
    return pdf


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

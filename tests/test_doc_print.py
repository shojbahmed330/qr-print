#!/usr/bin/env python3
"""Document print test: sample PDF + DOCX (LibreOffice convert),
page count/range/price, queue order, copies via mock printer,
macro DOCX rejected. Run: .venv/bin/python tests/test_doc_print.py"""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))


def http(method, url, payload=None, headers=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def make_pdf(pages: int) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=595, height=842)
    buf = io.BytesIO(); w.write(buf)
    return buf.getvalue()


def main():
    tmp = tempfile.mkdtemp()
    os.environ["PHOTO_PRINT_HOME"] = tmp
    os.environ["PHOTO_PRINT_SHOP_PIN"] = "2468"
    import doc_print
    import print_agent
    import server as srv

    # unit: validation + range + price
    assert doc_print.validate_document("a.pdf", make_pdf(1)) == ".pdf"
    assert doc_print.parse_page_range("1-2,4", 5) == [0, 1, 3]
    assert doc_print.parse_page_range("", 3) == [0, 1, 2]
    # Word path: 10-page file, print pages 5-7 only
    assert doc_print.pages_text(
        doc_print.parse_page_range("5-7", 10)) == "5-7"
    assert doc_print.pages_text(
        doc_print.parse_page_range("1-3,5", 10)) == "1-3,5"
    assert doc_print.pages_text(
        doc_print.parse_page_range("", 3)) == "1-3"
    price = doc_print.doc_price(3, 2, False,
                                {"doc_bw_price_taka": 5,
                                 "doc_colour_price_taka": 20})
    assert price["price_taka"] == 30, price
    macro = io.BytesIO()
    with zipfile.ZipFile(macro, "w") as z:
        z.writestr("word/document.xml", "<x/>")
        z.writestr("word/vbaProject.bin", b"macro")
    try:
        doc_print.validate_document("evil.docx", macro.getvalue())
        raise AssertionError("macro docx accepted")
    except ValueError as e:
        assert "Macro" in str(e)

    httpd = srv.ThreadingHTTPServer(("127.0.0.1", 18773), srv.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    L = "http://127.0.0.1:18773"
    try:
        # PDF: 5 pages, print range 2-3 x2 copies B/W = 2*2*5=20
        code, prev = http("POST", L + "/api/doc/preview", {
            "filename": "report.pdf",
            "file": "data:application/pdf;base64," +
                    base64.b64encode(make_pdf(5)).decode()})
        assert code == 200 and prev["pages"] == 5, prev
        assert prev["bw_rate_taka"] == 5 and prev["colour_rate_taka"] == 20
        code, order = http("POST", L + "/api/doc/print", {
            "doc_id": prev["doc_id"], "copies": 2, "colour": False,
            "page_range": "2-3"})
        assert code == 200 and order["price_taka"] == 20, order

        # DOCX via LibreOffice: make one, upload, print colour
        src = Path(tmp) / "letter.txt"
        src.write_text("Hello document print test.\nSecond line.\n")
        subprocess.run(["soffice", "--headless", "--convert-to", "docx",
                        "--outdir", tmp, str(src)],
                       check=True, capture_output=True, timeout=120)
        docx = Path(tmp) / "letter.docx"
        assert docx.is_file()
        code, prev2 = http("POST", L + "/api/doc/preview", {
            "filename": "letter.docx",
            "file": base64.b64encode(docx.read_bytes()).decode()})
        assert code == 200 and prev2["pages"] >= 1, prev2
        code, order2 = http("POST", L + "/api/doc/print", {
            "doc_id": prev2["doc_id"], "copies": 1, "colour": True,
            "page_range": ""})
        assert code == 200 and order2["price_taka"] == \
            20 * prev2["pages"], order2

        # queue shows both, mock printer prints copies
        code, queue = http("GET", L + "/api/queue",
                           headers={"X-Shop-Pin": "2468"})
        assert code == 200 and len(queue["orders"]) == 2, queue
        assert all(o["kind"] == "document" for o in queue["orders"])
        cfg = print_agent.load_config()
        cfg["server_url"] = L
        handled = print_agent.process_once(cfg, mock=True)
        assert handled == 2, handled
        log = (Path(tmp) / "agent_downloads" / "mock_print.log") \
            .read_text()
        assert log.count("MOCK print") == 2, log  # PDF x2 copies
        # Word order goes through Word path with page range+copies
        assert "MOCK word-print" in log and "pages=1" in log, log
        word_order = [o for o in queue["orders"]
                      if o.get("source_file")][0]
        assert word_order["pages_text"] == "1", word_order
        print("PASS doc print: PDF range/copies/price, DOCX convert, "
              "macro rejected, queue + mock printer copies")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()

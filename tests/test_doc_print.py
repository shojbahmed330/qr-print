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

        # JPG document: full A4 page, 1 page, B/W x2 copies = 10
        from PIL import Image as PILImage
        def img_bytes(fmt, colour, size=(856, 540)):
            b = io.BytesIO()
            PILImage.new("RGB", size, colour).save(b, fmt)
            return b.getvalue()
        assert doc_print.validate_document(
            "scan.jpg", img_bytes("JPEG", (200, 30, 30))) == ".jpg"
        assert doc_print.validate_document(
            "scan.png", img_bytes("PNG", (30, 30, 200))) == ".png"
        try:
            doc_print.validate_document("fake.jpg", b"not an image")
            raise AssertionError("fake jpg accepted")
        except ValueError:
            pass
        code, prev3 = http("POST", L + "/api/doc/preview", {
            "filename": "scan.jpg",
            "file": base64.b64encode(
                img_bytes("JPEG", (200, 30, 30))).decode()})
        assert code == 200 and prev3["pages"] == 1 \
            and prev3["preview_url"], prev3
        code, order3 = http("POST", L + "/api/doc/print", {
            "doc_id": prev3["doc_id"], "copies": 2, "colour": False,
            "page_range": ""})
        assert code == 200 and order3["price_taka"] == 10, order3

        # ID card front+back: one A4 page, colour x1 = 20;
        # front only also works, B/W = 5
        code, idprev = http("POST", L + "/api/idcard/preview", {
            "front": {"filename": "front.jpg", "file":
                      base64.b64encode(img_bytes(
                          "JPEG", (220, 40, 40))).decode()},
            "back": {"filename": "back.png", "file":
                     base64.b64encode(img_bytes(
                         "PNG", (40, 40, 220))).decode()}})
        assert code == 200 and idprev["pages"] == 1 \
            and idprev["preview_url"], idprev
        code, idorder = http("POST", L + "/api/doc/print", {
            "doc_id": idprev["doc_id"], "copies": 1, "colour": True,
            "page_range": ""})
        assert code == 200 and idorder["price_taka"] == 20, idorder
        code, idprev2 = http("POST", L + "/api/idcard/preview", {
            "front": {"filename": "front.jpg", "file":
                      base64.b64encode(img_bytes(
                          "JPEG", (220, 40, 40))).decode()},
            "back": None})
        assert code == 200 and idprev2["pages"] == 1, idprev2
        code, idorder2 = http("POST", L + "/api/doc/print", {
            "doc_id": idprev2["doc_id"], "copies": 1, "colour": False,
            "page_range": ""})
        assert code == 200 and idorder2["price_taka"] == 5, idorder2

        # ID layout unit: 100mm wide cards, pair centred vertically
        d = Path(tmp) / "idunit"; d.mkdir()
        (d / "f.jpg").write_bytes(img_bytes("JPEG", (220, 40, 40)))
        (d / "b.jpg").write_bytes(img_bytes("JPEG", (40, 40, 220)))
        doc_print.idcard_to_a4_pdf(d / "f.jpg", d / "b.jpg",
                                   d / "out.pdf", d / "prev.jpg")
        prev_im = PILImage.open(d / "prev.jpg").convert("RGB")
        # preview is 620 wide; card 100mm/210mm of page -> ~295px,
        # centred: left edge near (620-295)//2=162, right near 457
        row = prev_im.height // 2 - 90
        xs = [x for x in range(prev_im.width)
              if prev_im.getpixel((x, row))[0] > 150 and prev_im.getpixel((x, row))[2] < 120]
        assert xs and 140 < xs[0] < 185 and 435 < xs[-1] < 480, xs[:3]
        # vertically centred pair: top white band roughly = bottom
        col = prev_im.width // 2
        ys = [y for y in range(prev_im.height)
              if sum(prev_im.getpixel((col, y))) < 700]
        assert ys and abs(ys[0] - (prev_im.height - 1 - ys[-1])) < 25, \
            (ys[0], prev_im.height - 1 - ys[-1])

        # queue shows all, mock printer prints copies
        code, queue = http("GET", L + "/api/queue",
                           headers={"X-Shop-Pin": "2468"})
        assert code == 200 and len(queue["orders"]) == 5, queue
        assert all(o["kind"] == "document" for o in queue["orders"])
        cfg = print_agent.load_config()
        cfg["server_url"] = L
        handled = print_agent.process_once(cfg, mock=True)
        assert handled == 5, handled
        log = (Path(tmp) / "agent_downloads" / "mock_print.log") \
            .read_text()
        assert log.count("MOCK print") >= 4, log
        # Word order goes through Word path with page range+copies
        assert "MOCK word-print" in log and "pages=1" in log, log
        word_order = [o for o in queue["orders"]
                      if o.get("source_file")][0]
        assert word_order["pages_text"] == "1", word_order
        print("PASS doc print: PDF range/copies/price, DOCX convert, "
              "JPG/PNG A4, ID card front+back centred 100mm, "
              "macro rejected, queue + mock printer copies")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()

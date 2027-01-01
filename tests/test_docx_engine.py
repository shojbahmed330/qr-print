#!/usr/bin/env python3
"""Sprint 1 docx_engine tests: blocks -> .docx (stdlib OOXML + OMML) + PDF.

Run: .venv/bin/python tests/test_docx_engine.py
     (also collectable by pytest if installed)
"""
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import docx_engine

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"

TITLE = "হাতে লেখা থেকে টাইপ — নমুনা"
BLOCKS = [
    {"type": "heading", "level": 1, "text": "প্রথম অধ্যায়: ভগ্নাংশ ও পাওয়ার"},
    {"type": "paragraph",
     "text": "বাংলা বাক্যের মাঝে আরবি শব্দ بِسْمِ ٱللَّهِ এবং অঙ্ক $x^2 + 1$ একসঙ্গে।"},
    {"type": "heading", "level": 2, "text": "পাওয়ারের উপর পাওয়ার"},
    {"type": "math", "latex": r"2^{4^{6}}"},
    {"type": "math",
     "latex": r"\frac{\sqrt{x+1}}{2} + \sqrt[3]{y} + x_i^2"},
    {"type": "math",
     "latex": r"\sum_{i=1}^{n} i^2 + \int_0^1 x^2 \, dx + \alpha\beta\pi"
              r" \infty \leq \text{যোগফল}"},
    {"type": "math",
     "latex": r"A = \begin{pmatrix} a & b \\ c & d \end{pmatrix}"
              r" + \begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}"},
    {"type": "arabic", "text": "بِسْمِ ٱللَّهِ ٱلرَّحْمَٰنِ ٱلرَّحِيمِ"},
    {"type": "list", "items": ["প্রথম দফা", {"text": "উপ-দফা", "level": 1},
                               "দ্বিতীয় দফা"]},
    {"type": "list", "ordered": True, "items": ["ধাপ এক", "ধাপ দুই"]},
    {"type": "table",
     "rows": [["নাম", "নম্বর", "মন্তব্য"],
              ["রহিম", "৯৫", "ভালো"],
              ["করিম", "৮৮", "$\\frac{1}{2}$ অংশ"]]},
    {"type": "paragraph", "text": "এই লাইনটা অস্পষ্ট ছিল।", "uncertain": True},
]


def _part(zf, name):
    return zf.read(name).decode("utf-8")


class DocxEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.docx = Path(cls.tmp.name) / "sample.docx"
        docx_engine.build_docx(BLOCKS, cls.docx, title=TITLE)
        with zipfile.ZipFile(cls.docx) as zf:
            cls.names = zf.namelist()
            cls.parts = {n: _part(zf, n) for n in cls.names}
        cls.doc = ET.fromstring(cls.parts["word/document.xml"])
        cls.footer = ET.fromstring(cls.parts["word/footer1.xml"])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_package_parts_and_wellformed_xml(self):
        for name in ("[Content_Types].xml", "_rels/.rels",
                     "word/document.xml", "word/styles.xml",
                     "word/numbering.xml", "word/footer1.xml",
                     "word/fontTable.xml", "word/settings.xml",
                     "docProps/core.xml"):
            self.assertIn(name, self.names)
            ET.fromstring(self.parts[name])  # raises if malformed

    def test_title_and_headings(self):
        text = "".join(t.text or "" for t in self.doc.iter(f"{W}t"))
        self.assertIn(TITLE, text)
        styles = [el.get(f"{W}val") for el in self.doc.iter(f"{W}pStyle")]
        self.assertIn("Title", styles)
        self.assertIn("Heading1", styles)
        self.assertIn("Heading2", styles)

    def test_omml_math_structures(self):
        xml = self.parts["word/document.xml"]
        for tag in ("<m:oMath", "<m:oMathPara", "<m:f>", "<m:rad>",
                    "<m:sSup>", "<m:sSubSup>", "<m:nary>", "<m:m>",
                    "<m:mr>"):
            self.assertIn(tag, xml, tag)
        # display equations are centred oMathPara blocks
        self.assertGreaterEqual(xml.count("<m:oMathPara>"), 4)
        # sum/integral carry their characters and limits
        self.assertIn('<m:chr m:val="∑"/>', xml)
        self.assertIn('<m:chr m:val="∫"/>', xml)
        self.assertIn('<m:limLoc m:val="undOvr"/>', xml)
        # greek / symbols / text became real math runs
        for ch in ("α", "β", "π", "∞", "≤", "যোগফল"):
            self.assertIn(ch, xml)
        # matrix delimiters
        self.assertIn('<m:begChr m:val="("/>', xml)
        self.assertIn('<m:begChr m:val="["/>', xml)

    def test_nested_superscript(self):
        # 2^{4^{6}}: an m:sSup whose m:sup itself contains an m:sSup
        found = False
        for ssup in self.doc.iter(f"{M}sSup"):
            sup = ssup.find(f"{M}sup")
            if sup is not None and sup.find(f".//{M}sSup") is not None:
                found = True
        self.assertTrue(found, "no nested m:sSup for 2^{4^{6}}")

    def test_inline_math_in_paragraph_and_table(self):
        # $x^2+1$ in the Bangla paragraph, $\frac{1}{2}$ in a table cell
        omaths = list(self.doc.iter(f"{M}oMath"))
        self.assertGreaterEqual(len(omaths), 6)
        self.assertIn("<m:f>", self.parts["word/document.xml"])

    def test_bangla_arabic_rtl_and_fonts(self):
        xml = self.parts["word/document.xml"]
        self.assertIn("<w:bidi/>", xml)          # RTL paragraph
        self.assertIn("<w:rtl/>", xml)           # RTL run
        self.assertIn("Hind Siliguri", xml)      # Bangla runs
        self.assertIn("Amiri", xml)              # Arabic runs
        self.assertIn("Cambria Math", xml)       # math runs
        font_table = self.parts["word/fontTable.xml"]
        for font in ("Hind Siliguri", "Noto Sans Bengali", "Amiri",
                     "Noto Naskh Arabic", "Cambria Math"):
            self.assertIn(font, font_table)
        self.assertIn("Cambria Math", self.parts["word/settings.xml"])
        # the Arabic block's paragraph is bidi; jc must NOT be "right"
        # (OOXML jc is logical: jc=right + bidi renders left-aligned --
        # verified against LibreOffice; bidi alone right-aligns)
        for para in self.doc.iter(f"{W}p"):
            text = "".join(t.text or "" for t in para.iter(f"{W}t"))
            if "ٱلرَّحْمَٰنِ" in text:
                ppr = para.find(f"{W}pPr")
                self.assertIsNotNone(ppr.find(f"{W}bidi"))
                jc = ppr.find(f"{W}jc")
                self.assertTrue(jc is None or jc.get(f"{W}val") != "right")
                break
        else:
            self.fail("arabic paragraph not found")

    def test_table_and_lists(self):
        xml = self.parts["word/document.xml"]
        self.assertIn("<w:tbl>", xml)
        self.assertIn("<w:tblHeader/>", xml)     # repeating header row
        self.assertIn("রহিম", xml)
        numbering = self.parts["word/numbering.xml"]
        self.assertIn('<w:numFmt w:val="bullet"/>', numbering)
        self.assertIn('<w:numFmt w:val="decimal"/>', numbering)
        num_ids = [el.get(f"{W}val") for el in self.doc.iter(f"{W}numId")]
        self.assertIn("1", num_ids)              # bullet list
        self.assertIn("2", num_ids)              # ordered list

    def test_footer_title_and_page_field(self):
        xml = self.parts["word/footer1.xml"]
        self.assertIn(TITLE, xml)
        instr = "".join(t.text or "" for t in self.footer.iter(f"{W}instrText"))
        self.assertIn("PAGE", instr)
        self.assertIn("NUMPAGES", instr)

    def test_uncertain_highlighted(self):
        self.assertIn('<w:highlight w:val="yellow"/>',
                      self.parts["word/document.xml"])

    def test_latex_subset_units(self):
        cases = {
            r"\frac{a}{b}": "<m:f>",
            r"\sqrt{x}": "<m:rad>",
            r"\sqrt[3]{x}": "<m:deg>",
            r"x^2": "<m:sSup>",
            r"x_i": "<m:sSub>",
            r"x_i^2": "<m:sSubSup>",
            r"\sum_{i=1}^n i": "<m:nary>",
            r"\int_0^1 x": "<m:nary>",
            r"\lim_{x \to 0} f(x)": "<m:limLow>",
            r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}": "<m:m>",
            r"\left( \frac{a}{b} \right)": "<m:d>",
            r"\hat{x}": "<m:acc>",
            r"\overline{AB}": "<m:bar>",
            r"\binom{n}{k}": 'm:val="noBar"',
            r"\mathbb{R}": "ℝ",
            r"\sin x + \log y": "sin",
        }
        for latex, needle in cases.items():
            omml = docx_engine.latex_to_omml(latex)
            self.assertIn(needle, omml, latex)
            ET.fromstring(
                '<m:oMath xmlns:m="http://schemas.openxmlformats.org/'
                'officeDocument/2006/math" '
                'xmlns:w="http://schemas.openxmlformats.org/'
                f'wordprocessingml/2006/main">{omml}</m:oMath>')

    def test_unknown_block_type_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                docx_engine.build_docx([{"type": "video", "text": "x"}],
                                       Path(tmp) / "x.docx")

    def test_empty_blocks_still_valid_docx(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = docx_engine.build_docx([], Path(tmp) / "empty.docx",
                                         title="খালি")
            with zipfile.ZipFile(out) as zf:
                ET.fromstring(zf.read("word/document.xml"))

    def test_pdf(self):
        pdf = Path(self.tmp.name) / "sample.pdf"
        method = docx_engine.build_pdf(self.docx, pdf, BLOCKS, TITLE)
        print(f"\n[evidence] build_pdf method = {method}")
        self.assertIn(method, ("word-com", "pymupdf-fallback",
                               "stdlib-fallback-no-pymupdf"))
        data = pdf.read_bytes()
        print(f"[evidence] pdf bytes = {len(data)}, header = {data[:5]!r}")
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertGreater(len(data), 500)

    def test_pdf_multipage_and_blocks_none(self):
        # Regression: PyMuPDF invalidates earlier Page objects when a new
        # page is inserted; a long document must still produce a PDF.
        blocks = [{"type": "paragraph",
                   "text": f"অনুচ্ছেদ {i}: " + "বাংলা লেখা এখানে। " * 30}
                  for i in range(12)]
        with tempfile.TemporaryDirectory() as tmp:
            docx = docx_engine.build_docx(blocks, Path(tmp) / "long.docx",
                                          title="লম্বা নথি")
            pdf = Path(tmp) / "long.pdf"
            method = docx_engine.build_pdf(docx, pdf, None, "লম্বা নথি")
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF"))
            try:
                import fitz
            except ImportError:
                return
            with fitz.open(pdf) as doc:
                print(f"\n[evidence] multipage method={method} "
                      f"pages={len(doc)}")
                self.assertGreater(len(doc), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)

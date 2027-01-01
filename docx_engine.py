#!/usr/bin/env python3
"""Sprint 1 document engine: structured blocks -> editable .docx (+ PDF).

No OCR, no API, no python-docx: the .docx is built with the standard
library only (zipfile + hand-written OOXML), so it runs anywhere the
desktop app runs.

Input blocks (list of dicts)::

    {"type": "heading",   "text": "...", "level": 1}          # level 1-3
    {"type": "paragraph", "text": "... $x^2$ ..."}            # $..$ = inline math
    {"type": "list",      "items": ["...", {"text": "...", "level": 1}],
                          "ordered": False}
    {"type": "table",     "rows": [["a", "b"], ["1", "2"]], "header": True}
    {"type": "math",      "latex": r"\\frac{\\sqrt{x}}{2}"}    # display equation
    {"type": "arabic",    "text": "..."}                      # RTL paragraph

Any block may carry ``"rtl": True`` (force right-to-left paragraph) and
``"uncertain": True`` (yellow highlight, so the operator must check it
against the original page before printing -- it must never print silently).

Fonts: Bangla = Hind Siliguri (Noto Sans Bengali declared as the named
alternative in the font table), Arabic = Amiri (Noto Naskh Arabic
alternative), math = Cambria Math.  Arabic runs get ``w:rtl`` and RTL
paragraphs get ``w:bidi``; mixed Bangla/Arabic text is split into
per-script runs so word order survives.

LaTeX subset -> real OMML (Word-editable equations, not pictures/text):
fractions (\\frac/\\dfrac/\\tfrac/\\binom), roots (\\sqrt, \\sqrt[n]),
nested super/subscripts (2^{4^{6}}, x_i^2), \\sum/\\prod/\\int/\\oint
with limits, matrices (pmatrix/bmatrix/Bmatrix/vmatrix/Vmatrix/matrix/
array/cases), aligned/equation/gather rows, \\left..\\right delimiters,
accents (\\hat \\bar \\vec \\dot \\tilde \\overline \\underline), Greek
letters, common symbols, function names (\\sin \\log \\lim ...),
\\text/\\mathrm/\\mathbf/\\mathit/\\mathbb/\\mathcal.  An unknown command
is rendered as its name in upright text so nothing is silently dropped.

PDF: Microsoft Word via COM on Windows when available (PDF then matches
the .docx exactly); otherwise a PyMuPDF text-layout fallback; if PyMuPDF
is not installed either, a minimal stdlib PDF writer.  ``build_pdf``
returns which method was used -- "word-com", "pymupdf-fallback" or
"stdlib-fallback-no-pymupdf" -- so a degraded PDF is never silent.  The
fallbacks render math as its LaTeX source text, and PyMuPDF does no
Indic/Arabic complex-text shaping (Bangla conjuncts break up), so only
Word COM gives a faithful PDF; the caller should warn the operator
whenever the returned method is not "word-com".
"""
from __future__ import annotations

import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

__all__ = ["build_docx", "build_pdf", "latex_to_omml"]

FONT_BANGLA = "Hind Siliguri"
FONT_BANGLA_ALT = "Noto Sans Bengali"
FONT_ARABIC = "Amiri"
FONT_ARABIC_ALT = "Noto Naskh Arabic"
FONT_MATH = "Cambria Math"

_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


def _esc(text) -> str:
    return _xml_escape(str(text), {'"': "&quot;"})


# --------------------------------------------------------------------------
# Script detection / text runs
# --------------------------------------------------------------------------

def _char_script(ch: str) -> str:
    o = ord(ch)
    if 0x0980 <= o <= 0x09FF:
        return "bengali"
    if (0x0600 <= o <= 0x06FF or 0x0750 <= o <= 0x077F
            or 0x08A0 <= o <= 0x08FF or 0xFB50 <= o <= 0xFDFF
            or 0xFE70 <= o <= 0xFEFF):
        return "arabic"
    return "other"


def _is_rtl_text(text: str) -> bool:
    """True when Arabic letters dominate the text."""
    arabic = sum(1 for c in text if _char_script(c) == "arabic")
    if not arabic:
        return False
    other = sum(1 for c in text
                if _char_script(c) == "bengali" or c.isalpha() and ord(c) < 0x590)
    return arabic >= other


def _script_runs(text: str):
    """Split text into (script, chunk) runs; neutrals join the previous run."""
    runs = []
    for ch in text:
        script = _char_script(ch)
        if script == "other" and not ch.isalnum() and runs:
            script = runs[-1][0]
        if runs and runs[-1][0] == script:
            runs[-1][1] += ch
        else:
            runs.append([script, ch])
    return [(s, t) for s, t in runs if t]


def _rpr(font, size_hp, bold=False, italic=False, rtl=False,
         highlight=False, color=None, lang=None):
    parts = [f'<w:rFonts w:ascii="{_esc(font)}" w:hAnsi="{_esc(font)}" '
             f'w:eastAsia="{_esc(font)}" w:cs="{_esc(font)}"/>']
    if bold:
        parts.append("<w:b/><w:bCs/>")
    if italic:
        parts.append("<w:i/><w:iCs/>")
    if color:
        parts.append(f'<w:color w:val="{color}"/>')
    if size_hp:
        parts.append(f'<w:sz w:val="{size_hp}"/><w:szCs w:val="{size_hp}"/>')
    if highlight:
        parts.append('<w:highlight w:val="yellow"/>')
    if rtl:
        parts.append("<w:rtl/>")
    if lang:
        parts.append(f'<w:lang {lang}/>')
    return "<w:rPr>" + "".join(parts) + "</w:rPr>"


def _text_runs(text, size_hp=24, bold=False, italic=False, uncertain=False):
    out = []
    for script, chunk in _script_runs(str(text)):
        if script == "arabic":
            rpr = _rpr(FONT_ARABIC, size_hp, bold, italic, rtl=True,
                       highlight=uncertain, lang='w:bidi="ar-SA"')
        elif script == "bengali":
            rpr = _rpr(FONT_BANGLA, size_hp, bold, italic,
                       highlight=uncertain, lang='w:val="bn-BD"')
        else:
            rpr = _rpr(FONT_BANGLA, size_hp, bold, italic,
                       highlight=uncertain)
        out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_esc(chunk)}</w:t></w:r>')
    return "".join(out)


_INLINE_MATH = re.compile(r"\$\$(.+?)\$\$|\$(.+?)\$", re.DOTALL)


def _inline_content(text, size_hp=24, bold=False, italic=False, uncertain=False):
    """Text with $...$ segments turned into inline OMML equations."""
    text = str(text)
    out, pos = [], 0
    for m in _INLINE_MATH.finditer(text):
        if m.start() > pos:
            out.append(_text_runs(text[pos:m.start()], size_hp, bold, italic,
                                  uncertain))
        latex = m.group(1) if m.group(1) is not None else m.group(2)
        out.append(f"<m:oMath>{latex_to_omml(latex, uncertain)}</m:oMath>")
        pos = m.end()
    if pos < len(text):
        out.append(_text_runs(text[pos:], size_hp, bold, italic, uncertain))
    return "".join(out)


def _paragraph(content_xml, style=None, align=None, bidi=False, size_hp=24,
               spacing_after=120, keep_next=False, num_id=None, ilvl=0,
               indent_left=None):
    # w:pPr children must follow the OOXML schema sequence.
    ppr = []
    if style:
        ppr.append(f'<w:pStyle w:val="{style}"/>')
    if keep_next:
        ppr.append("<w:keepNext/>")
    if num_id is not None:
        ppr.append(f"<w:numPr><w:ilvl w:val=\"{ilvl}\"/>"
                   f"<w:numId w:val=\"{num_id}\"/></w:numPr>")
    if bidi:
        ppr.append("<w:bidi/>")
    ppr.append(f'<w:spacing w:after="{spacing_after}" w:line="360" '
               f'w:lineRule="auto"/>')
    if indent_left is not None:
        ppr.append(f'<w:ind w:left="{indent_left}"/>')
    if align:
        ppr.append(f'<w:jc w:val="{align}"/>')
    return f"<w:p><w:pPr>{''.join(ppr)}</w:pPr>{content_xml}</w:p>"


# --------------------------------------------------------------------------
# LaTeX subset -> OMML
# --------------------------------------------------------------------------

_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε",
    "varepsilon": "ε", "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ",
    "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ",
    "upsilon": "υ", "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ",
    "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ", "Phi": "Φ",
    "Psi": "Ψ", "Omega": "Ω",
}

_SYMBOLS = {
    "infty": "∞", "pm": "±", "mp": "∓", "times": "×", "div": "÷",
    "cdot": "·", "cdots": "⋯", "ldots": "…", "dots": "…", "leq": "≤",
    "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠",
    "approx": "≈", "equiv": "≡", "cong": "≅", "simeq": "≃", "sim": "∼",
    "propto": "∝", "partial": "∂", "nabla": "∇", "in": "∈", "notin": "∉",
    "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "supseteq": "⊇",
    "cup": "∪", "cap": "∩", "emptyset": "∅", "forall": "∀", "exists": "∃",
    "nexists": "∄", "rightarrow": "→", "to": "→", "leftarrow": "←",
    "gets": "←", "leftrightarrow": "↔", "Rightarrow": "⇒",
    "Leftarrow": "⇐", "Leftrightarrow": "⇔", "implies": "⇒", "iff": "⇔",
    "mapsto": "↦", "uparrow": "↑", "downarrow": "↓", "prime": "′",
    "circ": "∘", "degree": "°", "angle": "∠", "perp": "⊥",
    "parallel": "∥", "oplus": "⊕", "otimes": "⊗", "odot": "⊙",
    "wedge": "∧", "land": "∧", "vee": "∨", "lor": "∨", "neg": "¬",
    "therefore": "∴", "because": "∵", "hbar": "ℏ", "ell": "ℓ",
    "Re": "ℜ", "Im": "ℑ", "aleph": "ℵ", "wp": "℘", "sum": "∑",
    "prod": "∏", "int": "∫", "oint": "∮", "bigcup": "⋃", "bigcap": "⋂",
    "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋",
    "lceil": "⌈", "rceil": "⌉", "mid": "∣", "nmid": "∤", "star": "⋆",
    "ast": "∗", "dagger": "†", "bullet": "•", "checkmark": "✓",
}

_FUNCTIONS = {
    "sin", "cos", "tan", "sec", "csc", "cot", "sinh", "cosh", "tanh",
    "arcsin", "arccos", "arctan", "log", "ln", "exp", "min", "max",
    "sup", "inf", "det", "gcd", "lcm", "deg", "dim", "ker", "arg",
}

_NARY = {  # command -> (char, default limit location)
    "sum": ("∑", "undOvr"), "prod": ("∏", "undOvr"),
    "bigcup": ("⋃", "undOvr"), "bigcap": ("⋂", "undOvr"),
    "int": ("∫", "subSup"), "oint": ("∮", "subSup"),
    "iint": ("∬", "subSup"), "iiint": ("∭", "subSup"),
}

_ACCENTS = {"hat": "̂", "check": "̌", "breve": "̆", "acute": "́",
            "grave": "̀", "tilde": "̃", "dot": "̇", "ddot": "̈",
            "bar": "̅", "vec": "⃗"}

_MATRIX_DELIMS = {
    "matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"), "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"),
    "cases": ("{", ""), "array": ("", ""),
}

_BLACKBOARD = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ",
               "P": "ℙ", "H": "ℍ"}


class _Nary:
    def __init__(self, char, lim_loc):
        self.char, self.lim_loc = char, lim_loc


class _Lim:
    pass


class _LatexParser:
    def __init__(self, src, uncertain=False):
        self.s = str(src)
        self.i = 0
        self.uncertain = uncertain

    # -- low level ------------------------------------------------------
    def _eof(self):
        return self.i >= len(self.s)

    def _peek(self):
        return self.s[self.i] if self.i < len(self.s) else ""

    def _skip_ws(self):
        while self.i < len(self.s) and self.s[self.i] in " \t\n\r":
            self.i += 1

    def _peek_cmd(self):
        """Command name at cursor (without backslash), or None."""
        if self._peek() != "\\":
            return None
        m = re.match(r"\\([A-Za-z]+|.)", self.s[self.i:], re.DOTALL)
        return m.group(1) if m else None

    def _read_cmd(self):
        m = re.match(r"\\([A-Za-z]+|.)", self.s[self.i:], re.DOTALL)
        self.i += m.end()
        return m.group(1)

    def _at_stop(self, stops):
        if self._eof():
            return True
        ch = self._peek()
        if ch in stops:                       # '}', ']', '&'
            return True
        cmd = self._peek_cmd()
        if cmd == "\\" and "row" in stops:    # row separator \\
            return True
        if cmd in ("end", "right") and cmd in stops:
            return True
        return False

    # -- OMML builders --------------------------------------------------
    def _run(self, text, sty=None):
        rpr = f"<m:rPr><m:sty m:val=\"{sty}\"/></m:rPr>" if sty else ""
        wrpr = ('<w:rPr><w:rFonts w:ascii="Cambria Math" '
                'w:hAnsi="Cambria Math" w:cs="Cambria Math"/>'
                + ('<w:highlight w:val="yellow"/>' if self.uncertain else "")
                + "</w:rPr>")
        return (f"<m:r>{rpr}{wrpr}"
                f'<m:t xml:space="preserve">{_esc(text)}</m:t></m:r>')

    @staticmethod
    def _wrap(tag, inner):
        return f"<m:{tag}>{inner}</m:{tag}>"

    def _scripts(self, base, sup, sub):
        if sup is not None and sub is not None:
            return ("<m:sSubSup>" + self._wrap("e", base)
                    + self._wrap("sub", sub) + self._wrap("sup", sup)
                    + "</m:sSubSup>")
        if sup is not None:
            return ("<m:sSup>" + self._wrap("e", base)
                    + self._wrap("sup", sup) + "</m:sSup>")
        if sub is not None:
            return ("<m:sSub>" + self._wrap("e", base)
                    + self._wrap("sub", sub) + "</m:sSub>")
        return base

    def _delim(self, beg, end, inner):
        pr = ""
        if beg:
            pr += f'<m:begChr m:val="{_esc(beg)}"/>'
        if end:
            pr += f'<m:endChr m:val="{_esc(end)}"/>'
        pr += '<m:grow m:val="1"/>'
        return (f"<m:d><m:dPr>{pr}</m:dPr>"
                + self._wrap("e", inner) + "</m:d>")

    # -- grammar --------------------------------------------------------
    def parse(self):
        return "".join(self._expr(set()))

    def _expr(self, stops):
        nodes = []
        while True:
            self._skip_ws()
            if self._at_stop(stops):
                return nodes
            nodes.append(self._scripted_atom(stops))

    def _scripted_atom(self, stops):
        atom = self._atom(stops)
        sup = sub = None
        if isinstance(atom, _Nary):
            return self._finish_nary(atom, stops)
        if isinstance(atom, _Lim):
            self._skip_ws()
            if self._peek() == "_":
                self.i += 1
                lim = self._arg(stops)
                return ("<m:limLow>" + self._wrap("e", self._run("lim", "p"))
                        + self._wrap("lim", lim) + "</m:limLow>")
            return self._run("lim", "p")
        while True:
            self._skip_ws()
            ch = self._peek()
            if ch == "^":
                self.i += 1
                sup = self._arg(stops)
            elif ch == "_":
                self.i += 1
                sub = self._arg(stops)
            elif ch == "'":
                primes = ""
                while self._peek() == "'":
                    primes += "′"
                    self.i += 1
                sup = (sup or "") + self._run(primes, "p")
            else:
                break
        return self._scripts(atom, sup, sub)

    def _finish_nary(self, nary, stops):
        self._skip_ws()
        cmd = self._peek_cmd()
        if cmd in ("limits", "nolimits"):
            self._read_cmd()
            nary.lim_loc = "undOvr" if cmd == "limits" else "subSup"
        sup = sub = None
        while True:
            self._skip_ws()
            if self._peek() == "^":
                self.i += 1
                sup = self._arg(stops)
            elif self._peek() == "_":
                self.i += 1
                sub = self._arg(stops)
            else:
                break
        body = ""
        self._skip_ws()
        if not self._at_stop(stops):
            body = self._scripted_atom(stops)
        pr = (f'<m:chr m:val="{_esc(nary.char)}"/>'
              f'<m:limLoc m:val="{nary.lim_loc}"/>')
        if sub is None:
            pr += '<m:subHide m:val="1"/>'
        if sup is None:
            pr += '<m:supHide m:val="1"/>'
        return (f"<m:nary><m:naryPr>{pr}</m:naryPr>"
                + self._wrap("sub", sub or "")
                + self._wrap("sup", sup or "")
                + self._wrap("e", body) + "</m:nary>")

    def _arg(self, stops):
        """One TeX argument: {group}, \\command atom, or single character."""
        self._skip_ws()
        if self._eof():
            return ""
        if self._peek() == "{":
            self.i += 1
            inner = "".join(self._expr(stops | {"}"}))
            if self._peek() == "}":
                self.i += 1
            return inner
        atom = self._atom(stops)
        if isinstance(atom, _Nary):
            return self._finish_nary(atom, stops)
        if isinstance(atom, _Lim):
            return self._run("lim", "p")
        return atom

    def _raw_group(self):
        """Raw text of a {..} group (for \\text, \\begin{env}, ...)."""
        self._skip_ws()
        if self._peek() != "{":
            return ""
        self.i += 1
        depth, start = 1, self.i
        while self.i < len(self.s):
            ch = self.s[self.i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    raw = self.s[start:self.i]
                    self.i += 1
                    return raw
            self.i += 1
        return self.s[start:]

    def _atom(self, stops):
        self._skip_ws()
        ch = self._peek()
        if ch == "{":
            return self._arg(stops)
        if ch == "\\":
            return self._command(stops)
        self.i += 1
        if ch.isalpha():
            return self._run(ch)               # math italic variable
        return self._run(ch, "p")              # digits / operators upright

    def _command(self, stops):
        name = self._read_cmd()

        if name in _NARY:
            char, lim_loc = _NARY[name]
            return _Nary(char, lim_loc)
        if name == "lim":
            return _Lim()
        if name in ("frac", "dfrac", "tfrac"):
            num, den = self._arg(stops), self._arg(stops)
            return ('<m:f><m:fPr><m:type m:val="bar"/></m:fPr>'
                    + self._wrap("num", num) + self._wrap("den", den)
                    + "</m:f>")
        if name == "binom":
            num, den = self._arg(stops), self._arg(stops)
            inner = ('<m:f><m:fPr><m:type m:val="noBar"/></m:fPr>'
                     + self._wrap("num", num) + self._wrap("den", den)
                     + "</m:f>")
            return self._delim("(", ")", inner)
        if name == "sqrt":
            deg = None
            self._skip_ws()
            if self._peek() == "[":
                self.i += 1
                deg = "".join(self._expr(stops | {"]"}))
                if self._peek() == "]":
                    self.i += 1
            body = self._arg(stops)
            pr = "" if deg is not None else '<m:radPr><m:degHide m:val="1"/></m:radPr>'
            return ("<m:rad>" + pr + self._wrap("deg", deg or "")
                    + self._wrap("e", body) + "</m:rad>")
        if name == "begin":
            return self._environment(stops)
        if name == "left":
            beg = self._delim_char()
            inner = "".join(self._expr(stops | {"right"}))
            end = ""
            if self._peek_cmd() == "right":
                self._read_cmd()
                end = self._delim_char()
            return self._delim(beg, end, inner)
        if name in _ACCENTS:
            body = self._arg(stops)
            return (f'<m:acc><m:accPr><m:chr m:val="{_esc(_ACCENTS[name])}"/>'
                    "</m:accPr>" + self._wrap("e", body) + "</m:acc>")
        if name in ("overline", "underline"):
            pos = "top" if name == "overline" else "bot"
            body = self._arg(stops)
            return (f'<m:bar><m:barPr><m:pos m:val="{pos}"/></m:barPr>'
                    + self._wrap("e", body) + "</m:bar>")
        if name in ("text", "textbf", "textit", "mathrm", "operatorname"):
            sty = {"textbf": "b", "textit": "i"}.get(name, "p")
            return self._run(self._raw_group(), sty)
        if name in ("mathbf", "mathit", "mathbb", "mathcal", "mathfrak"):
            raw = self._raw_group()
            if name == "mathbb":
                raw = "".join(_BLACKBOARD.get(c, c) for c in raw)
                return self._run(raw, "p")
            sty = {"mathbf": "b", "mathit": "i"}.get(name, "p")
            return self._run(raw, sty)
        if name in _GREEK:
            return self._run(_GREEK[name])
        if name in _SYMBOLS:
            return self._run(_SYMBOLS[name], "p")
        if name in _FUNCTIONS:
            return self._run(name, "p")
        if name in (",", ";", ":", " "):
            return self._run(" ", "p")
        if name in ("quad", "qquad"):
            return self._run("   " if name == "quad" else "      ", "p")
        if name in ("displaystyle", "textstyle", "limits", "nolimits"):
            return ""
        if name in ("%", "$", "&", "#", "_", "{", "}"):
            return self._run(name, "p")
        if name == "\\":
            return self._run(" ", "p")
        # Unknown command: keep it visible (name + braced argument content)
        # rather than silently dropping part of the equation.
        out = self._run(name, "p")
        self._skip_ws()
        if self._peek() == "{":
            out += self._arg(stops)
        return out

    def _delim_char(self):
        self._skip_ws()
        if self._peek() == "\\":
            cmd = self._read_cmd()
            return {"{": "{", "}": "}", "|": "‖", "langle": "⟨",
                    "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋",
                    "lceil": "⌈", "rceil": "⌉"}.get(cmd, "")
        ch = self._peek()
        self.i += 1
        return "" if ch == "." else ch

    def _environment(self, stops):
        env = self._raw_group().strip().rstrip("*")
        if env == "array":
            self._raw_group()                  # column spec {ccc}
        rows = []
        while True:
            cells = []
            while True:
                cells.append("".join(
                    self._expr(stops | {"&", "row", "end"})))
                self._skip_ws()
                if self._peek() == "&":
                    self.i += 1
                    continue
                break
            rows.append(cells)
            self._skip_ws()
            if self._peek_cmd() == "\\":
                self._read_cmd()
                # optional spacing argument \\[4pt]
                self._skip_ws()
                if self._peek() == "[":
                    while not self._eof() and self._peek() != "]":
                        self.i += 1
                    if self._peek() == "]":
                        self.i += 1
                continue
            break
        if self._peek_cmd() == "end":
            self._read_cmd()
            self._raw_group()
        if env in _MATRIX_DELIMS:
            beg, end = _MATRIX_DELIMS[env]
            matrix = ('<m:m><m:mPr><m:baseJc m:val="center"/>'
                      '<m:plcHide m:val="1"/></m:mPr>'
                      + "".join("<m:mr>" + "".join(
                          self._wrap("e", cell) for cell in row) + "</m:mr>"
                          for row in rows)
                      + "</m:m>")
            if beg or end:
                return self._delim(beg, end, matrix)
            return matrix
        # aligned / equation / gather / anything else: stacked rows.
        return ("<m:eqArr>" + "".join(
            self._wrap("e", "".join(cells)) for cells in rows) + "</m:eqArr>")


def latex_to_omml(latex, uncertain=False) -> str:
    """Convert the supported LaTeX subset to OMML (content of m:oMath)."""
    return _LatexParser(latex, uncertain).parse()


# --------------------------------------------------------------------------
# Block -> document.xml body
# --------------------------------------------------------------------------

def _block_bidi(block, text):
    if block.get("rtl") is not None:
        return bool(block["rtl"])
    return _is_rtl_text(text)


def _heading_xml(block):
    level = max(1, min(3, int(block.get("level") or 1)))
    text = str(block.get("text") or "")
    size = {1: 32, 2: 28, 3: 26}[level]
    bidi = _block_bidi(block, text)
    content = _inline_content(text, size, bold=True,
                              uncertain=bool(block.get("uncertain")))
    return _paragraph(content, style=f"Heading{level}", bidi=bidi,
                      size_hp=size, spacing_after=120, keep_next=True)


def _paragraph_xml(block):
    text = str(block.get("text") or "")
    bidi = _block_bidi(block, text)
    content = _inline_content(text, 24, uncertain=bool(block.get("uncertain")))
    return _paragraph(content, bidi=bidi)


def _arabic_xml(block):
    text = str(block.get("text") or "")
    # 14pt: Arabic script reads small at Latin body size.
    content = _inline_content(text, 28, uncertain=bool(block.get("uncertain")))
    return _paragraph(content, bidi=True, size_hp=28)


def _list_xml(block):
    num_id = 2 if block.get("ordered") else 1
    out = []
    for item in block.get("items") or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "")
            ilvl = max(0, min(2, int(item.get("level") or 0)))
            uncertain = bool(item.get("uncertain") or block.get("uncertain"))
        else:
            text, ilvl = str(item), 0
            uncertain = bool(block.get("uncertain"))
        bidi = _block_bidi(block, text)
        content = _inline_content(text, 24, uncertain=uncertain)
        out.append(_paragraph(content, style="ListParagraph", bidi=bidi,
                              spacing_after=60, num_id=num_id, ilvl=ilvl))
    return "".join(out)


def _table_xml(block):
    rows = block.get("rows") or []
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    col_w = 9360 // max(1, ncols)
    header = bool(block.get("header", True))
    uncertain_all = bool(block.get("uncertain"))
    out = ["<w:tbl><w:tblPr>"
           '<w:tblW w:w="0" w:type="auto"/><w:jc w:val="center"/>'
           "<w:tblBorders>"
           + "".join(f'<w:{edge} w:val="single" w:sz="6" w:space="0" '
                     f'w:color="808080"/>'
                     for edge in ("top", "left", "bottom", "right",
                                  "insideH", "insideV"))
           + "</w:tblBorders>"
           '<w:tblLayout w:type="autofit"/>'
           "<w:tblCellMar>"
           '<w:top w:w="60" w:type="dxa"/><w:bottom w:w="60" w:type="dxa"/>'
           '<w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/>'
           "</w:tblCellMar></w:tblPr><w:tblGrid>"
           + "".join(f'<w:gridCol w:w="{col_w}"/>' for _ in range(ncols))
           + "</w:tblGrid>"]
    for r_idx, row in enumerate(rows):
        is_header = header and r_idx == 0
        out.append("<w:tr>")
        if is_header:
            out.append("<w:trPr><w:tblHeader/></w:trPr>")
        for c_idx in range(ncols):
            cell = row[c_idx] if c_idx < len(row) else ""
            if isinstance(cell, dict):
                text = str(cell.get("text") or "")
                bold = bool(cell.get("bold") or is_header)
                uncertain = bool(cell.get("uncertain") or uncertain_all)
            else:
                text, bold, uncertain = str(cell), is_header, uncertain_all
            bidi = _is_rtl_text(text)
            tcpr = f'<w:tcPr><w:tcW w:w="{col_w}" w:type="dxa"/>'
            if is_header:
                tcpr += '<w:shd w:val="clear" w:color="auto" w:fill="D9E2F3"/>'
            tcpr += '<w:vAlign w:val="center"/></w:tcPr>'
            content = _inline_content(text, 24, bold=bold,
                                      uncertain=uncertain)
            para = _paragraph(content, bidi=bidi, spacing_after=0)
            out.append(f"<w:tc>{tcpr}{para}</w:tc>")
        out.append("</w:tr>")
    out.append("</w:tbl>")
    # Word wants a paragraph after a table before the section properties.
    out.append(_paragraph("", spacing_after=60))
    return "".join(out)


def _math_xml(block):
    latex = block.get("latex")
    if latex is None:
        latex = block.get("text") or ""
    omml = latex_to_omml(str(latex), bool(block.get("uncertain")))
    content = ('<m:oMathPara><m:oMathParaPr><m:jc m:val="center"/>'
               f"</m:oMathParaPr><m:oMath>{omml}</m:oMath></m:oMathPara>")
    return _paragraph(content, align="center", spacing_after=160)


_BLOCK_BUILDERS = {
    "heading": _heading_xml,
    "paragraph": _paragraph_xml,
    "list": _list_xml,
    "table": _table_xml,
    "math": _math_xml,
    "arabic": _arabic_xml,
}


def _document_xml(blocks, title):
    body = []
    if title:
        bidi = _is_rtl_text(title)
        body.append(_paragraph(_text_runs(title, 36, bold=True),
                               style="Title", bidi=bidi, size_hp=36,
                               spacing_after=240,
                               align=None if bidi else "center"))
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError(f"block must be a dict, got {type(block).__name__}")
        builder = _BLOCK_BUILDERS.get(block.get("type"))
        if builder is None:
            raise ValueError(
                f"unknown block type {block.get('type')!r}; expected one of "
                + ", ".join(sorted(_BLOCK_BUILDERS)))
        body.append(builder(block))
    if not body:
        body.append(_paragraph(""))
    sect = ('<w:sectPr><w:footerReference w:type="default" r:id="rIdFooter"/>'
            '<w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" '
            'w:left="1134" w:header="567" w:footer="567" w:gutter="0"/>'
            '<w:cols w:space="708"/>'
            '<w:docGrid w:linePitch="360"/></w:sectPr>')
    return (_XML_DECL
            + f'<w:document xmlns:w="{_NS_W}" xmlns:r="{_NS_R}" '
              f'xmlns:m="{_NS_M}"><w:body>'
            + "".join(body) + sect + "</w:body></w:document>")


def _styles_xml():
    def style(sid, name, ppr="", rpr="", based="Normal", qformat=True):
        return (f'<w:style w:type="paragraph" w:styleId="{sid}">'
                f'<w:name w:val="{name}"/>'
                + (f'<w:basedOn w:val="{based}"/>' if based else "")
                + '<w:next w:val="Normal"/><w:uiPriority w:val="1"/>'
                + ("<w:qFormat/>" if qformat else "")
                + (f"<w:pPr>{ppr}</w:pPr>" if ppr else "")
                + (f"<w:rPr>{rpr}</w:rPr>" if rpr else "")
                + "</w:style>")

    def fonts(size, bold=False):
        return _rpr(FONT_BANGLA, size, bold=bold)[len("<w:rPr>"):-len("</w:rPr>")]

    return (_XML_DECL
            + f'<w:styles xmlns:w="{_NS_W}" xmlns:r="{_NS_R}">'
            + "<w:docDefaults><w:rPrDefault><w:rPr>"
            + fonts(24)
            + '<w:lang w:val="bn-BD" w:bidi="ar-SA"/>'
            + "</w:rPr></w:rPrDefault>"
            + '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="360" '
              'w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
            + style("Normal", "Normal", based=None)
            + style("Title", "Title",
                    ppr='<w:spacing w:after="240"/><w:jc w:val="center"/>',
                    rpr=fonts(36, bold=True))
            + style("Heading1", "heading 1",
                    ppr='<w:keepNext/><w:spacing w:before="360" w:after="120"/>'
                        '<w:outlineLvl w:val="0"/>',
                    rpr=fonts(32, bold=True))
            + style("Heading2", "heading 2",
                    ppr='<w:keepNext/><w:spacing w:before="300" w:after="120"/>'
                        '<w:outlineLvl w:val="1"/>',
                    rpr=fonts(28, bold=True))
            + style("Heading3", "heading 3",
                    ppr='<w:keepNext/><w:spacing w:before="240" w:after="120"/>'
                        '<w:outlineLvl w:val="2"/>',
                    rpr=fonts(26, bold=True))
            + style("ListParagraph", "List Paragraph",
                    ppr='<w:ind w:left="720"/>', qformat=False)
            + "</w:styles>")


def _numbering_xml():
    def levels(fmt, texts):
        out = []
        for ilvl, text in enumerate(texts):
            left = 720 + 360 * ilvl
            out.append(
                f'<w:lvl w:ilvl="{ilvl}"><w:start w:val="1"/>'
                f'<w:numFmt w:val="{fmt}"/>'
                f'<w:lvlText w:val="{_esc(text)}"/>'
                '<w:lvlJc w:val="left"/>'
                f'<w:pPr><w:ind w:left="{left}" w:hanging="360"/></w:pPr>'
                f"<w:rPr>{_rpr(FONT_BANGLA, 24)[7:-8]}</w:rPr></w:lvl>")
        return "".join(out)

    return (_XML_DECL
            + f'<w:numbering xmlns:w="{_NS_W}" xmlns:r="{_NS_R}">'
            + '<w:abstractNum w:abstractNumId="0">'
              '<w:multiLevelType w:val="multilevel"/>'
            + levels("bullet", ["•", "◦", "▪"])
            + "</w:abstractNum>"
            + '<w:abstractNum w:abstractNumId="1">'
              '<w:multiLevelType w:val="multilevel"/>'
            + levels("decimal", ["%1.", "%2.", "%3."])
            + "</w:abstractNum>"
            + '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            + '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
            + "</w:numbering>")


def _footer_xml(title):
    def field(instr, placeholder):
        rpr = _rpr(FONT_BANGLA, 20, color="666666")
        return (f'<w:r>{rpr}<w:fldChar w:fldCharType="begin"/></w:r>'
                f'<w:r>{rpr}<w:instrText xml:space="preserve"> {instr} '
                "</w:instrText></w:r>"
                f'<w:r>{rpr}<w:fldChar w:fldCharType="separate"/></w:r>'
                f'<w:r>{rpr}<w:t>{placeholder}</w:t></w:r>'
                f'<w:r>{rpr}<w:fldChar w:fldCharType="end"/></w:r>')

    title_runs = _text_runs(title or "", 20)
    # Recolour the title runs grey to match the page number.
    title_runs = title_runs.replace(
        '<w:sz w:val="20"/>', '<w:color w:val="666666"/><w:sz w:val="20"/>')
    rpr = _rpr(FONT_BANGLA, 20, color="666666")
    return (_XML_DECL
            + f'<w:ftr xmlns:w="{_NS_W}" xmlns:r="{_NS_R}">'
            + "<w:p><w:pPr>"
              '<w:pBdr><w:top w:val="single" w:sz="4" w:space="6" '
              'w:color="B0B0B0"/></w:pBdr>'
              '<w:tabs><w:tab w:val="right" w:pos="9638"/></w:tabs>'
              '<w:spacing w:after="0"/></w:pPr>'
            + title_runs
            + f"<w:r>{rpr}<w:tab/></w:r>"
            + field("PAGE", "1")
            + f'<w:r>{rpr}<w:t xml:space="preserve"> / </w:t></w:r>'
            + field("NUMPAGES", "1")
            + "</w:p></w:ftr>")


def _font_table_xml():
    entries = []
    for name, family, charset in (
            (FONT_BANGLA, "swiss", "00"), (FONT_BANGLA_ALT, "swiss", "00"),
            (FONT_ARABIC, "roman", "B2"), (FONT_ARABIC_ALT, "roman", "B2"),
            (FONT_MATH, "roman", "00")):
        entries.append(
            f'<w:font w:name="{_esc(name)}">'
            f'<w:charset w:val="{charset}"/><w:family w:val="{family}"/>'
            '<w:pitch w:val="variable"/></w:font>')
    return (_XML_DECL
            + f'<w:fonts xmlns:w="{_NS_W}" xmlns:r="{_NS_R}">'
            + "".join(entries) + "</w:fonts>")


def _settings_xml():
    return (_XML_DECL
            + f'<w:settings xmlns:w="{_NS_W}" xmlns:r="{_NS_R}" '
              f'xmlns:m="{_NS_M}">'
            + '<w:zoom w:percent="100"/><w:defaultTabStop w:val="720"/>'
            + '<w:themeFontLang w:val="bn-BD" w:bidi="ar-SA"/>'
            + "<m:mathPr>"
              f'<m:mathFont m:val="{FONT_MATH}"/>'
              '<m:brkBin m:val="before"/><m:brkBinSub m:val="--"/>'
              '<m:smallFrac m:val="0"/><m:dispDef/>'
              '<m:lMargin m:val="0"/><m:rMargin m:val="0"/>'
              '<m:defJc m:val="centerGroup"/><m:wrapIndent m:val="1440"/>'
              '<m:intLim m:val="subSup"/><m:naryLim m:val="undOvr"/>'
              "</m:mathPr></w:settings>")


def _core_props_xml(title):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (_XML_DECL
            + '<cp:coreProperties '
              'xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
              'metadata/core-properties" '
              'xmlns:dc="http://purl.org/dc/elements/1.1/" '
              'xmlns:dcterms="http://purl.org/dc/terms/" '
              'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            + f"<dc:title>{_esc(title or '')}</dc:title>"
            + "<dc:creator>QR Print</dc:creator>"
            + f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
            + f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
            + "</cp:coreProperties>")


_CONTENT_TYPES = (_XML_DECL
    + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
      'content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
      'package.relationships+xml"/>'
      '<Default Extension="xml" ContentType="application/xml"/>'
      '<Override PartName="/word/document.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
      '<Override PartName="/word/styles.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
      '<Override PartName="/word/numbering.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
      '<Override PartName="/word/footer1.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
      '<Override PartName="/word/fontTable.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.fontTable+xml"/>'
      '<Override PartName="/word/settings.xml" ContentType="application/vnd.'
      'openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
      '<Override PartName="/docProps/core.xml" ContentType="application/vnd.'
      'openxmlformats-package.core-properties+xml"/>'
      "</Types>")

_ROOT_RELS = (_XML_DECL
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
      'relationships">'
      f'<Relationship Id="rId1" Type="{_REL}/officeDocument" '
      'Target="word/document.xml"/>'
      '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/'
      'package/2006/relationships/metadata/core-properties" '
      'Target="docProps/core.xml"/></Relationships>')

_DOC_RELS = (_XML_DECL
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
      'relationships">'
      f'<Relationship Id="rIdStyles" Type="{_REL}/styles" Target="styles.xml"/>'
      f'<Relationship Id="rIdNumbering" Type="{_REL}/numbering" '
      'Target="numbering.xml"/>'
      f'<Relationship Id="rIdFooter" Type="{_REL}/footer" Target="footer1.xml"/>'
      f'<Relationship Id="rIdFontTable" Type="{_REL}/fontTable" '
      'Target="fontTable.xml"/>'
      f'<Relationship Id="rIdSettings" Type="{_REL}/settings" '
      'Target="settings.xml"/></Relationships>')


def build_docx(blocks, path, title=None) -> Path:
    """Build an editable .docx from structured blocks. Returns the path."""
    blocks = list(blocks or [])
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    parts = {
        "[Content_Types].xml": _CONTENT_TYPES,
        "_rels/.rels": _ROOT_RELS,
        "word/_rels/document.xml.rels": _DOC_RELS,
        "word/document.xml": _document_xml(blocks, title),
        "word/styles.xml": _styles_xml(),
        "word/numbering.xml": _numbering_xml(),
        "word/footer1.xml": _footer_xml(title),
        "word/fontTable.xml": _font_table_xml(),
        "word/settings.xml": _settings_xml(),
        "docProps/core.xml": _core_props_xml(title),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, xml in parts.items():
            zf.writestr(name, xml.encode("utf-8"))
    return path


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def build_pdf(docx_path, path, blocks=None, title=None) -> str:
    """Convert/render to PDF. Returns the method used (never silent):

    "word-com" (Windows + Microsoft Word: PDF matches the .docx exactly),
    "pymupdf-fallback" (text layout from blocks; math as LaTeX source),
    "stdlib-fallback-no-pymupdf" (minimal writer; Latin text only).
    """
    docx_path, path = Path(docx_path), Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _pdf_via_word_com(docx_path, path):
        return "word-com"
    if blocks is None:
        blocks = _blocks_from_docx(docx_path)
    try:
        import fitz  # PyMuPDF, declared in requirements-desktop.txt
    except ImportError:
        _pdf_stdlib(blocks, path, title)
        return "stdlib-fallback-no-pymupdf"
    _pdf_pymupdf(fitz, blocks, path, title)
    return "pymupdf-fallback"


def _pdf_via_word_com(docx_path, pdf_path) -> bool:
    if sys.platform != "win32" or not docx_path.exists():
        return False
    word = None
    try:
        import win32com.client  # pywin32, Windows shop PC only
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        doc = word.Documents.Open(os.path.abspath(docx_path))
        try:
            doc.ExportAsFixedFormat(os.path.abspath(pdf_path), 17)  # wdExportFormatPDF
        finally:
            doc.Close(False)
        return pdf_path.exists() and pdf_path.stat().st_size > 0
    except Exception:
        return False
    finally:
        if word is not None:
            try:
                word.Quit()
            except Exception:
                pass


def _blocks_from_docx(docx_path):
    """Plain-paragraph blocks from a .docx when the caller has no blocks."""
    import xml.etree.ElementTree as ET
    try:
        with zipfile.ZipFile(docx_path) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
    except Exception:
        return []
    blocks = []
    for para in root.iter(f"{{{_NS_W}}}p"):
        text = "".join(t.text or "" for t in para.iter(f"{{{_NS_W}}}t"))
        if text.strip():
            blocks.append({"type": "paragraph", "text": text})
    return blocks


def _plain_text(block):
    """One-line plain rendering of a block for the fallback PDFs."""
    kind = block.get("type")
    if kind == "math":
        return str(block.get("latex") or block.get("text") or "")
    if kind == "list":
        return "\n".join(
            str(i.get("text") if isinstance(i, dict) else i)
            for i in block.get("items") or [])
    if kind == "table":
        return "\n".join(
            " | ".join(str(c.get("text") if isinstance(c, dict) else c)
                       for c in row)
            for row in block.get("rows") or [])
    return _INLINE_MATH.sub(
        lambda m: m.group(1) or m.group(2) or "", str(block.get("text") or ""))


_FONT_DIRS = [Path.home() / ".local/share/fonts", Path("/usr/share/fonts"),
              Path("C:/Windows/Fonts"), Path("/Library/Fonts")]
_font_file_cache = {}


def _find_font_file(*needles):
    key = needles
    if key in _font_file_cache:
        return _font_file_cache[key]
    found = None
    for needle in needles:            # needle order = priority order
        for root in _FONT_DIRS:
            if not root.is_dir():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for fname in files:
                    low = fname.lower().replace(" ", "").replace("_", "-")
                    if low.endswith((".ttf", ".otf")) and needle in low:
                        found = str(Path(dirpath) / fname)
                        break
                if found:
                    break
            if found:
                break
        if found:
            break
    _font_file_cache[key] = found
    return found


def _pdf_pymupdf(fitz, blocks, path, title):
    page_w, page_h, margin = 595.28, 841.89, 64.0   # A4
    width = page_w - 2 * margin

    def load(*needles):
        font_file = _find_font_file(*needles)
        return fitz.Font(fontfile=font_file) if font_file else fitz.Font("helv")

    bangla = load("hindsiliguri-regular", "hindsiliguri",
                  "notosansbengali-regular", "notosansbengali")
    bangla_bold = load("hindsiliguri-bold", "notosansbengali-bold")
    arabic = load("amiri-regular", "amiri", "notonaskharabic-regular",
                  "notonaskharabic")
    math_font = load("cambriamath", "cambria.ttf", "cambria",
                     "dejavusans.ttf", "dejavusans")

    doc = fitz.open()
    writers = []   # one TextWriter per page; Page objects are reloaded by
    # index at the end because PyMuPDF invalidates earlier Page objects
    # when a new page is inserted.

    def new_page():
        page = doc.new_page(width=page_w, height=page_h)
        writer = fitz.TextWriter(page.rect)
        writers.append(writer)
        return writer, margin

    writer, y = new_page()

    def ensure(height):
        nonlocal writer, y
        if y + height > page_h - margin:
            writer, y = new_page()

    def wrap(text, font, size, max_w):
        lines, line = [], ""
        for word in str(text).split():
            trial = f"{line} {word}".strip()
            if line and font.text_length(trial, size) > max_w:
                lines.append(line)
                line = word
            else:
                line = trial
            while font.text_length(line, size) > max_w and len(line) > 1:
                cut = max(1, int(len(line) * max_w
                                 / font.text_length(line, size)))
                lines.append(line[:cut])
                line = line[cut:]
        if line:
            lines.append(line)
        return lines or [""]

    def draw(text, font, size, align="left", indent=0, space_after=6,
             rtl=False):
        nonlocal y
        for line in wrap(text, font, size, width - indent):
            ensure(size * 1.5)
            # Per-script segments so Arabic words in a Bangla line use the
            # Arabic font instead of tofu boxes (and vice versa).
            segments = [(arabic if script == "arabic" else font, chunk,
                         script == "arabic")
                        for script, chunk in _script_runs(line)]
            if rtl:
                segments.reverse()
            line_w = sum(f.text_length(chunk, size)
                         for f, chunk, _ in segments)
            if align == "center":
                x = margin + (width - line_w) / 2
            elif align == "right":
                x = margin + width - line_w
            else:
                x = margin + indent
            for seg_font, chunk, seg_rtl in segments:
                writer.append((x, y + size), chunk, font=seg_font,
                              fontsize=size, right_to_left=seg_rtl)
                x += seg_font.text_length(chunk, size)
            y += size * 1.5
        y += space_after

    if title:
        draw(title, bangla_bold, 18, align="center", space_after=14,
             rtl=_is_rtl_text(title))
    for block in blocks:
        kind = block.get("type")
        marker = "  [uncertain]" if block.get("uncertain") else ""
        if kind == "heading":
            level = max(1, min(3, int(block.get("level") or 1)))
            draw(_plain_text(block) + marker, bangla_bold,
                 {1: 16, 2: 14, 3: 12.5}[level], space_after=6,
                 rtl=_is_rtl_text(_plain_text(block)),
                 align="right" if _is_rtl_text(_plain_text(block)) else "left")
        elif kind == "arabic":
            draw(_plain_text(block) + marker, arabic, 14, align="right",
                 rtl=True, space_after=8)
        elif kind == "math":
            draw(_plain_text(block) + marker, math_font, 12,
                 align="center", space_after=10)
        elif kind == "list":
            for idx, item in enumerate(block.get("items") or [], 1):
                if isinstance(item, dict):
                    text, ilvl = str(item.get("text") or ""), int(item.get("level") or 0)
                else:
                    text, ilvl = str(item), 0
                bullet = f"{idx}. " if block.get("ordered") else "• "
                font = arabic if _is_rtl_text(text) else bangla
                draw(bullet + _INLINE_MATH.sub(
                    lambda m: m.group(1) or m.group(2) or "", text),
                    font, 12, indent=18 + 18 * ilvl, space_after=2,
                    rtl=_is_rtl_text(text))
            y += 6
        elif kind == "table":
            rows = block.get("rows") or []
            if rows:
                ncols = max(len(r) for r in rows)
                col_w = width / ncols
                for r_idx, row in enumerate(rows):
                    cell_lines, cell_fonts = [], []
                    for c_idx in range(ncols):
                        cell = row[c_idx] if c_idx < len(row) else ""
                        text = _INLINE_MATH.sub(
                            lambda m: m.group(1) or m.group(2) or "",
                            str(cell.get("text") if isinstance(cell, dict)
                                else cell))
                        if _is_rtl_text(text):
                            font = arabic
                        elif r_idx == 0 and block.get("header", True):
                            font = bangla_bold
                        else:
                            font = bangla
                        cell_fonts.append(font)
                        cell_lines.append(wrap(text, font, 11, col_w - 10))
                    row_h = max(len(cl) for cl in cell_lines) * 15 + 6
                    ensure(row_h)
                    page = doc.load_page(len(writers) - 1)
                    for c_idx, lines in enumerate(cell_lines):
                        x0 = margin + c_idx * col_w
                        page.draw_rect(fitz.Rect(x0, y, x0 + col_w, y + row_h),
                                       color=(0.5, 0.5, 0.5), width=0.6)
                        for li, line in enumerate(lines):
                            writer.append((x0 + 5, y + 14 + li * 15), line,
                                          font=cell_fonts[c_idx], fontsize=11)
                    y += row_h
                y += 10
        else:  # paragraph and anything else with text
            text = _plain_text(block) + marker
            rtl = _is_rtl_text(text)
            draw(text, arabic if rtl else bangla, 12,
                 align="right" if rtl else "left", rtl=rtl, space_after=8)

    total = len(writers)
    for idx, page_writer in enumerate(writers, 1):
        page = doc.load_page(idx - 1)
        footer = fitz.TextWriter(page.rect)
        left = str(title or "")
        if left:
            footer.append((margin, page_h - 40), left, font=bangla,
                          fontsize=9)
        label = f"{idx} / {total}"
        footer.append((margin + width - bangla.text_length(label, 9),
                       page_h - 40), label, font=bangla, fontsize=9)
        page_writer.write_text(page)
        footer.write_text(page)
    doc.set_metadata({"title": title or "", "creator": "QR Print"})
    try:
        doc.subset_fonts()
    except Exception:
        pass
    doc.save(path, garbage=4, deflate=True)
    doc.close()


def _pdf_stdlib(blocks, path, title):
    """Emergency PDF writer (no PyMuPDF): Latin text only, clearly labelled
    by build_pdf's return value.  Bangla/Arabic cannot render here."""
    import textwrap
    lines = []
    if title:
        lines += [title, ""]
    for block in blocks:
        for raw in _plain_text(block).split("\n"):
            lines += textwrap.wrap(raw, 92) or [""]
        lines.append("")
    per_page = 46
    chunks = [lines[i:i + per_page] for i in range(0, len(lines), per_page)] or [[]]

    def enc(text):
        safe = str(text).encode("latin-1", "replace").decode("latin-1")
        return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects = []

    def add(body):
        objects.append(body if isinstance(body, bytes)
                       else body.encode("latin-1"))
        return len(objects)

    font_id = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    for idx, chunk in enumerate(chunks, 1):
        stream = ["BT /F1 11 Tf 64 778 Td 15 TL"]
        for line in chunk:
            stream.append(f"({enc(line)}) Tj T*")
        footer = f"{title or ''}   {idx} / {len(chunks)}".strip()
        stream.append(f"ET BT /F1 9 Tf 64 40 Td ({enc(footer)}) Tj ET")
        data = "\n".join(stream).encode("latin-1")
        content_id = add(b"<< /Length " + str(len(data)).encode()
                         + b" >>\nstream\n" + data + b"\nendstream")
        page_ids.append(add(
            f"<< /Type /Page /Parent {{pages}} /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"))
    pages_id = add("<< /Type /Pages /Kids ["
                   + " ".join(f"{p} 0 R" for p in page_ids)
                   + f"] /Count {len(page_ids)} >>")
    objects = [o.replace(b"{pages}", f"{pages_id} 0 R".encode())
               for o in objects]
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    Path(path).write_bytes(bytes(out))

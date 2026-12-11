"""Tailor the candidate's own resume PDF in place.

The original page is kept exactly as it is: fonts, spacing, sections, coursework and links. Only the text
of a bullet (or the summary) that was reworded is covered with white and redrawn in the same place, the
same size and the same number of lines, with the original bold phrases kept bold. A rewrite that doesn't
fit the lines the original used is dropped, so the page never gains whitespace or overflows.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..models import norm_text

# drawn with the PDF standard Times fonts: metric-compatible with Times New Roman
_SERIF = re.compile(r"times|serif|georgia|garamond|cambria|book", re.I)


def _metrics(bold: bool, serif: bool) -> dict:
    from pdfminer.fontmetrics import FONT_METRICS
    name = ("Times-Bold" if bold else "Times-Roman") if serif else ("Helvetica-Bold" if bold else "Helvetica")
    return FONT_METRICS[name][1]


def text_width(s: str, size: float, bold: bool, serif: bool = True) -> float:
    m = _metrics(bold, serif)
    return sum(m.get(c, 500) for c in s) * size / 1000


@dataclass
class Line:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    baseline: float  # PDF user space (from the bottom of the page)
    size: float
    bold: bool  # whole line bold
    bold_runs: list[str] = field(default_factory=list)
    linked: bool = False


@dataclass
class Block:
    kind: str  # "bullet" | "para"
    section: str
    lines: list[Line]
    dash_x: Optional[float] = None

    @property
    def text(self) -> str:
        t = " ".join(ln.text for ln in self.lines)
        if self.kind == "bullet":
            t = re.sub(r"^\s*[-•▪◦]\s*", "", t)
        return re.sub(r"\s+", " ", t).strip()

    @property
    def bold_phrases(self) -> list[str]:
        out = []
        for ln in self.lines:
            out += [b.strip(" ,.;") for b in ln.bold_runs if len(b.strip(" ,.;")) > 1]
        return out


@dataclass
class Layout:
    path: Path
    page_width: float
    page_height: float
    blocks: list[Block]
    right_edge: float
    serif: bool


def _lines(page) -> list[Line]:
    chars = sorted(page.chars, key=lambda c: (round(c["top"]), c["x0"]))
    rows: list[list[dict]] = []
    for c in chars:
        for r in rows:
            if abs(r[0]["top"] - c["top"]) < 2.5 or abs(r[0]["bottom"] - c["bottom"]) < 2.5:
                r.append(c)
                break
        else:
            rows.append([c])
    links = [(h["x0"], h["top"], h["x1"], h["bottom"]) for h in page.hyperlinks]
    out = []
    for r in rows:
        r.sort(key=lambda c: c["x0"])
        text, runs, cur, cur_b = "", [], "", None
        prev = None
        for c in r:
            if prev is not None and c["text"] != " " and not text.endswith(" ") and c["x0"] - prev["x1"] > 0.25 * c["size"]:
                text += " "
                cur += " "
            b = "bold" in c["fontname"].lower()
            if c["text"].strip() and cur_b is not None and b != cur_b:
                if cur_b:
                    runs.append(cur)
                cur = ""
            if c["text"].strip():
                cur_b = b
            cur += c["text"]
            text += c["text"]
            prev = c
        if cur_b:
            runs.append(cur)
        vis = [c for c in r if c["text"].strip()]
        if not vis:
            continue
        sizes = [round(c["size"], 1) for c in vis]
        size = max(set(sizes), key=sizes.count)
        base = max(set(round(c["matrix"][5], 1) for c in vis), key=[round(c["matrix"][5], 1) for c in vis].count)
        top, bottom = min(c["top"] for c in vis), max(c["bottom"] for c in vis)
        linked = any(lx0 <= vis[0]["x0"] + 1 and lx1 >= vis[0]["x0"] and lt <= bottom and lb >= top
                     for lx0, lt, lx1, lb in links) or any(
            c.get("non_stroking_color") not in (None, (0,), (0.0,), (0, 0, 0), (0.0, 0.0, 0.0), [0], [0, 0, 0])
            and isinstance(c.get("non_stroking_color"), (tuple, list)) and len(c["non_stroking_color"]) == 3
            for c in vis)
        out.append(Line(text=re.sub(r"[​‌‍﻿]", "", text).strip(), x0=vis[0]["x0"],
                        x1=max(c["x1"] for c in vis), top=top, bottom=bottom, baseline=base, size=size,
                        bold=all("bold" in c["fontname"].lower() for c in vis), bold_runs=runs, linked=linked))
    return sorted(out, key=lambda ln: ln.top)


def parse(path: Path) -> Optional[Layout]:
    """Read a one-page resume into headings, paragraphs and bullet blocks. None if it isn't one we can edit."""
    try:
        import pdfplumber
    except ImportError:
        return None
    try:
        with pdfplumber.open(str(path)) as pdf:
            if len(pdf.pages) != 1:
                return None
            page = pdf.pages[0]
            lines = _lines(page)
            serif = sum(bool(_SERIF.search(c["fontname"])) for c in page.chars) > len(page.chars) / 2
            w, h = page.width, page.height
    except Exception:
        return None
    if not lines:
        return None
    body = max(set(ln.size for ln in lines), key=[ln.size for ln in lines].count)
    blocks: list[Block] = []
    section = ""
    cur: Optional[Block] = None
    for ln in lines:
        is_heading = ln.bold and ln.size > body + 0.8
        dash = re.match(r"^[-•▪◦]\s", ln.text)
        if is_heading:
            section = ln.text.lower()
            cur = None
            continue
        if dash:
            cur = Block("bullet", section, [ln], dash_x=ln.x0)
            blocks.append(cur)
            continue
        if ln.bold or ln.linked:  # job / school / project title lines: never edited
            cur = None
            continue
        if cur is not None and cur.kind == "bullet" and ln.x0 > cur.dash_x + 2:
            cur.lines.append(ln)
            continue
        if cur is not None and cur.kind == "para" and abs(ln.x0 - cur.lines[0].x0) < 2:
            cur.lines.append(ln)
            continue
        cur = Block("para", section, [ln])
        blocks.append(cur)
    right = max(ln.x1 for b in blocks for ln in b.lines) if blocks else w - 54
    return Layout(Path(path), w, h, blocks, right, serif)


def _size(b: Block) -> float:
    sizes = [ln.size for ln in b.lines]
    return max(set(sizes), key=sizes.count)


def _text_x(b: Block) -> float:
    """Where the words of a bullet start (after the dash): the indent of its continuation lines if any."""
    if b.kind == "para":
        return b.lines[0].x0
    if len(b.lines) > 1:
        return b.lines[1].x0
    return b.dash_x + 18


def _spans(text: str, bold: list[str]) -> list[tuple[str, bool]]:
    """Split text into (piece, bold) using the original block's bold phrases found verbatim."""
    marks = [False] * len(text)
    for ph in sorted(set(bold), key=len, reverse=True):
        for m in re.finditer(re.escape(ph), text):
            end = m.end()
            while end < len(text) and text[end].isalnum():  # finish a word the PDF split mid-way
                end += 1
            for i in range(m.start(), end):
                marks[i] = True
    out: list[tuple[str, bool]] = []
    for ch, b in zip(text, marks):
        if out and out[-1][1] == b:
            out[-1] = (out[-1][0] + ch, b)
        else:
            out.append((ch, b))
    return out


def wrap(text: str, bold: list[str], size: float, widths: list[float], serif: bool) -> Optional[list[list[tuple[str, bool]]]]:
    """Wrap into exactly len(widths) lines (or fewer); None if it needs more."""
    words = []
    for piece, b in _spans(text, bold):
        for tok in re.split(r"(\s+)", piece):
            if tok:
                words.append((tok, b))
    lines: list[list[tuple[str, bool]]] = [[]]
    width = 0.0
    # group tokens into words (no break inside a word that changes boldness mid-way)
    groups: list[list[tuple[str, bool]]] = []
    for tok, b in words:
        if tok.isspace():
            groups.append([(" ", b)])
        elif groups and not groups[-1][0][0].isspace():
            groups[-1].append((tok, b))
        else:
            groups.append([(tok, b)])
    for g in groups:
        if g[0][0].isspace():
            if lines[-1]:
                lines[-1].append(g[0])
                width += text_width(" ", size, g[0][1], serif)
            continue
        gw = sum(text_width(t, size, b, serif) for t, b in g)
        line_w = widths[min(len(lines) - 1, len(widths) - 1)]
        if lines[-1] and width + gw > line_w:
            while lines[-1] and lines[-1][-1][0].isspace():
                lines[-1].pop()
            lines.append([])
            width = 0.0
            if len(lines) > len(widths):
                return None
        lines[-1].extend(g)
        width += gw
    return lines


def _esc(s: str) -> str:
    s = s.replace("–", "-").replace("—", "-").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


@dataclass
class Edit:
    block: Block
    text: str  # new text (without the dash)


def plan(layout: Layout, new_text: str, original: str) -> Optional[Edit]:
    """Find the block holding `original` and check `new_text` fits in exactly its lines."""
    target = norm_text(original)
    best, score = None, 0.0
    for b in layout.blocks:
        r = difflib.SequenceMatcher(None, norm_text(b.text), target).ratio()
        if r > score:
            best, score = b, r
    if best is None or score < 0.85:
        return None
    if norm_text(new_text) == norm_text(best.text):
        return None
    tx = _text_x(best)
    widths = [layout.right_edge + 1.5 - tx] * len(best.lines)
    got = wrap(new_text, best.bold_phrases, _size(best), widths, layout.serif)
    if got is None or len(got) != len(best.lines):
        return None  # would add or remove a line: keep the original wording
    return Edit(best, new_text)


def _mul(a: list[float], b: list[float]) -> list[float]:
    return [a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5]]


def strip_text(operations: list, page_height: float, regions: list[tuple[float, float, float, float]]) -> tuple[list, int]:
    """Drop the text-showing operators whose glyphs start inside any region (x0, top, x1, bottom; top-down
    page coordinates), so a parser reading the edited PDF sees only the new wording, never both."""
    ctm = [1.0, 0, 0, 1.0, 0, 0]
    stack: list[list[float]] = []
    tm = tlm = [1.0, 0, 0, 1.0, 0, 0]
    leading = 0.0
    out, removed = [], 0
    for operands, op in operations:
        if op == b"q":
            stack.append(ctm[:])
        elif op == b"Q":
            ctm = stack.pop() if stack else [1.0, 0, 0, 1.0, 0, 0]
        elif op == b"cm":
            ctm = _mul([float(v) for v in operands], ctm)
        elif op == b"BT":
            tm = tlm = [1.0, 0, 0, 1.0, 0, 0]
        elif op == b"Tm":
            tm = tlm = [float(v) for v in operands]
        elif op in (b"Td", b"TD"):
            tx, ty = float(operands[0]), float(operands[1])
            if op == b"TD":
                leading = -ty
            tlm = _mul([1, 0, 0, 1, tx, ty], tlm)
            tm = tlm
        elif op == b"TL":
            leading = float(operands[0])
        elif op == b"T*":
            tlm = _mul([1, 0, 0, 1, 0, -leading], tlm)
            tm = tlm
        elif op in (b"Tj", b"TJ", b"'", b'"'):
            m = _mul(tm, ctm)
            x, y = m[4], page_height - m[5]
            if any(x0 <= x <= x1 and t <= y <= b for x0, t, x1, b in regions):
                removed += 1
                continue
        out.append((operands, op))
    return out, removed


def apply(layout: Layout, edits: list[Edit], out: Path) -> Path:
    """Write a copy of the original PDF with each edited block whited out and redrawn in place."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    ops: list[str] = []
    regions: list[tuple[float, float, float, float]] = []
    f_reg, f_bold = ("/JAR", "/JAB")
    for e in edits:
        b = e.block
        size = _size(b)
        tx = _text_x(b)
        widths = [layout.right_edge + 1.5 - tx] * len(b.lines)
        lines = wrap(e.text, b.bold_phrases, size, widths, layout.serif)
        top = min(ln.top for ln in b.lines) - 1.0
        bottom = max(ln.bottom for ln in b.lines) + 1.5
        y = layout.page_height - bottom
        x0 = tx - 1.0
        regions.append((x0, top - 1, layout.page_width, bottom + 1))
        ops.append(f"q 1 1 1 rg {x0:.2f} {y:.2f} {layout.right_edge + 4 - x0:.2f} {bottom - top:.2f} re f Q")
        for ln, pieces in zip(b.lines, lines):
            x = tx
            for t, bold in pieces:
                if not t:
                    continue
                ops.append(f"BT 0 0 0 rg {f_bold if bold else f_reg} {size} Tf {x:.2f} {ln.baseline:.2f} Td ({_esc(t)}) Tj ET")
                x += text_width(t, size, bold, layout.serif)
    reader = PdfReader(str(layout.path))
    writer = PdfWriter()
    writer.append(reader)
    page = writer.pages[0]
    serif = layout.serif
    fonts = {
        f_reg: DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Times-Roman" if serif else "/Helvetica"),
                                 NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}),
        f_bold: DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                  NameObject("/BaseFont"): NameObject("/Times-Bold" if serif else "/Helvetica-Bold"),
                                  NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}),
    }
    res = page.setdefault(NameObject("/Resources"), DictionaryObject())
    res = res.get_object()
    font_dict = res.get("/Font")
    if font_dict is None:
        font_dict = DictionaryObject()
        res[NameObject("/Font")] = font_dict
    font_dict = font_dict.get_object()
    for k, v in fonts.items():
        font_dict[NameObject(k)] = writer._add_object(v)
    from pypdf.generic import ContentStream
    cs = ContentStream(page.get_contents(), writer)
    cs.operations, removed = strip_text(cs.operations, layout.page_height, regions)
    if regions and not removed:
        raise ValueError("could not remove the original wording from the PDF")
    body = cs.get_data()
    # wrap the original content in q/Q so its graphics state can't leak into the overlay
    new = DecodedStreamObject()
    new.set_data(b"q\n" + body + b"\nQ\n" + "\n".join(ops).encode("latin-1", "replace"))
    page[NameObject("/Contents")] = writer._add_object(new)
    # keep the original document's properties (title, author, the program that made it); add nothing of ours
    meta = {k: v for k, v in (reader.metadata or {}).items() if isinstance(k, str)}
    if meta:
        writer.add_metadata(meta)
    try:
        info = writer._info.get_object()
        for k in list(info.keys()):
            if k not in meta:
                del info[k]
    except Exception:
        pass
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as fh:
        writer.write(fh)
    return out

"""Small dependency-free PDF writer: plain text documents and a one-page resume layout.

Uses the standard Helvetica fonts (no embedding needed); text is Latin-1.
"""
from __future__ import annotations

import textwrap
from pathlib import Path

# Helvetica AFM widths (1/1000 em) for printable ASCII 32..126
_HELV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556, 556,
         556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667,
         556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556,
         556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722,
         500, 500, 500, 334, 260, 334, 584]
_HELV_B = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556, 556,
           556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722,
           611, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556, 333, 556,
           611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611, 611, 611, 389, 556, 333, 611, 556, 778,
           556, 556, 500, 389, 280, 389, 584]


def text_width(s: str, size: float, bold: bool = False) -> float:
    tbl = _HELV_B if bold else _HELV
    return sum(tbl[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in s) * size / 1000


def _esc(s: str) -> str:
    s = s.replace("–", "-").replace("—", "-").replace("’", "'").replace("‘", "'")
    s = s.replace("“", '"').replace("”", '"').replace("•", "-")
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def wrap(s: str, size: float, width: float, bold: bool = False) -> list[str]:
    words, lines, cur = s.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if text_width(t, size, bold) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


class Doc:
    """Minimal page canvas: text runs, horizontal rules, automatic page breaks."""

    def __init__(self, margin: float = 50, top: float = 750):
        self.pages: list[list[str]] = [[]]
        self.margin, self.top = margin, top
        self.y = top
        self.width = 612 - 2 * margin

    def _need(self, h: float) -> None:
        if self.y - h < 45:
            self.pages.append([])
            self.y = self.top

    def text(self, s: str, size: float = 10, bold: bool = False, x: float | None = None, align: str = "left") -> None:
        x0 = self.margin if x is None else x
        if align == "center":
            x0 = (612 - text_width(s, size, bold)) / 2
        elif align == "right":
            x0 = 612 - self.margin - text_width(s, size, bold)
        self.pages[-1].append(f"BT /{'F2' if bold else 'F1'} {size} Tf {x0:.1f} {self.y:.1f} Td ({_esc(s)}) Tj ET")

    def line(self, s: str, size: float = 10, bold: bool = False, gap: float = 1.25, align: str = "left",
             right: str = "") -> None:
        self._need(size * gap)
        self.y -= size * gap
        self.text(s, size, bold, align=align)
        if right:
            self.text(right, size, False, align="right")

    def para(self, s: str, size: float = 9.5, indent: float = 0, bullet: str = "", gap: float = 1.22) -> None:
        avail = self.width - indent - (8 if bullet else 0)
        for i, ln in enumerate(wrap(s, size, avail)):
            self._need(size * gap)
            self.y -= size * gap
            if bullet and i == 0:
                self.text(bullet, size, x=self.margin + indent)
            self.text(ln, size, x=self.margin + indent + (8 if bullet else 0))

    def rule(self, space: float = 3) -> None:
        self.y -= space
        self.pages[-1].append(f"0.5 w {self.margin} {self.y:.1f} m {612 - self.margin} {self.y:.1f} l S")
        self.y -= 2

    def space(self, h: float) -> None:
        self.y -= h

    def save(self, path: Path) -> Path:
        objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
        n = len(self.pages)
        kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
        objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
        f1, f2 = 3 + 2 * n, 4 + 2 * n
        for i, ops in enumerate(self.pages):
            stream = "\n".join(ops).encode("latin-1", "replace")
            objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                        f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> >> >>".encode())
            objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for i, o in enumerate(objs, start=1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        for off in offsets:
            out += f"{off:010d} 00000 n \n".encode()
        out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(out))
        return path


def text_to_pdf(text: str, path: Path, font_size: int = 11) -> Path:
    d = Doc(margin=72, top=730)
    for para in text.replace("\r", "").split("\n"):
        if not para.strip():
            d.space(font_size * 0.8)
            continue
        d.para(para, size=font_size, gap=1.35)
    return d.save(path)


def upload_copy(path: Path, first: str, last: str) -> Path:
    """A copy of `path` under the plain name an employer sees, e.g. Jane_Doe_Resume.pdf: no ids, dates,
    company names or tool names. Each call gets its own folder, so parallel applications never collide."""
    import re
    import shutil
    import tempfile
    low = path.name.lower()
    kind = "Cover_Letter" if "cover" in low else ("Transcript" if "transcript" in low else "Resume")
    who = "_".join(x for x in (re.sub(r"[^A-Za-z-]", "", first or ""), re.sub(r"[^A-Za-z-]", "", last or "")) if x)
    name = f"{who}_{kind}{path.suffix.lower() or '.pdf'}" if who else f"{kind}{path.suffix.lower() or '.pdf'}"
    from ..config import data_dir
    root = data_dir() / "uploads"
    root.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=root))
    out = d / name
    shutil.copyfile(path, out)
    return out

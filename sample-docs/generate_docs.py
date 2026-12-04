"""Generate the Kestrel Bank RAG corpus (PDF / DOCX / TXT) from the markdown sources in src/.

    python sample-docs/generate_docs.py          # regenerate all documents + FACTS.md

Requirements: reportlab, python-docx, pypdf (dev-only; the services never import this script).

Source format (src/*.md) - a deliberately small markdown subset:
    ---                         front matter: title, code, version, effective, output
    # / ## / ###                document title / section / sub-section
    paragraphs, "- " bullets, "1. " numbered items, "> " callout, **bold**
    | a | b |  pipe tables (second row is the |---| separator)
    <!-- pagebreak -->          hard page break (PDF and DOCX); TXT output has no pages

Page numbers are deterministic: every planned page must fit on one physical page, otherwise the
generator fails. FACTS.md is written from src/facts.json after each fact's text has been located in
the generated file (pypdf for PDF, explicit page breaks for DOCX, section headings for TXT).
"""
from __future__ import annotations

import io
import json
import re
import sys
import textwrap
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
PAGEBREAK = "<!-- pagebreak -->"
BRAND = "Kestrel Bank"
DISCLAIMER = "Fictional document created for a software demonstration. Not a real bank."
FIXED_TIMESTAMP = __import__("datetime").datetime(2026, 1, 1)


# ----------------------------------------------------------------------------------- parsing
@dataclass
class Block:
    kind: str                 # h2 | h3 | p | ul | ol | table | note
    content: object
    page: int = 1
    section: str = ""


@dataclass
class Document:
    meta: dict
    blocks: list[Block] = field(default_factory=list)

    @property
    def pages(self) -> int:
        return max((b.page for b in self.blocks), default=1)

    @property
    def output(self) -> str:
        return self.meta["output"]


def parse(path: Path) -> Document:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        raise SystemExit(f"{path.name}: missing front matter")
    meta = dict(line.split(":", 1) for line in m.group(1).splitlines() if line.strip())
    meta = {k.strip(): v.strip() for k, v in meta.items()}
    doc = Document(meta)
    lines = text[m.end():].splitlines()

    page, section, i = 1, "", 0
    para: list[str] = []

    def add(kind, content):
        doc.blocks.append(Block(kind, content, page, section))

    def flush():
        if para:
            add("p", " ".join(s.strip() for s in para))
            para.clear()

    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.strip()
        if stripped == PAGEBREAK:
            flush()
            page += 1
        elif not stripped:
            flush()
        elif stripped.startswith("# "):
            flush()  # document title comes from front matter
        elif stripped.startswith("## "):
            flush()
            section = stripped[3:].strip()
            add("h2", section)
        elif stripped.startswith("### "):
            flush()
            add("h3", stripped[4:].strip())
        elif stripped.startswith("> "):
            flush()
            add("note", stripped[2:].strip())
        elif stripped.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            add("table", rows)
            continue
        elif re.match(r"^- ", stripped) or re.match(r"^\d+\. ", stripped):
            flush()
            kind = "ul" if stripped.startswith("- ") else "ol"
            items = []
            while i < len(lines):
                s = lines[i].strip()
                if kind == "ul" and s.startswith("- "):
                    items.append(s[2:].strip())
                elif kind == "ol" and re.match(r"^\d+\. ", s):
                    items.append(re.sub(r"^\d+\.\s+", "", s))
                elif s and not s.startswith(("-", "|", "#", ">", "<!--")) and items and not re.match(r"^\d+\. ", s):
                    items[-1] += " " + s  # continuation line
                else:
                    break
                i += 1
            add(kind, items)
            continue
        else:
            para.append(stripped)
        i += 1
    flush()
    return doc


def plain(text: str) -> str:
    return text.replace("**", "")


# ----------------------------------------------------------------------------------- PDF
def render_pdf(doc: Document, out: Path) -> None:
    from reportlab import rl_config
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (KeepTogether, ListFlowable, ListItem, PageBreak, Paragraph,
                                    SimpleDocTemplate, Spacer, Table, TableStyle)

    rl_config.invariant = 1  # reproducible bytes: fixed creation date and document ID
    teal = colors.HexColor("#0B4F6C")
    base = ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=12.6, spaceAfter=4, alignment=TA_LEFT)
    styles = {
        "title": ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=17, leading=21,
                                textColor=teal, spaceAfter=4),
        "meta": ParagraphStyle("meta", parent=base, fontSize=8.5, textColor=colors.HexColor("#555555"), spaceAfter=8),
        "h2": ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=12.5, leading=16,
                             textColor=teal, spaceBefore=8, spaceAfter=4),
        "h3": ParagraphStyle("h3", parent=base, fontName="Helvetica-Bold", fontSize=10.5, leading=14,
                             spaceBefore=5, spaceAfter=3),
        "note": ParagraphStyle("note", parent=base, fontName="Helvetica-Oblique", backColor=colors.HexColor("#EEF5F8"),
                               borderPadding=4, spaceBefore=3, spaceAfter=7),
        "cell": ParagraphStyle("cell", parent=base, fontSize=8.6, leading=10.8, spaceAfter=0),
        "head": ParagraphStyle("head", parent=base, fontName="Helvetica-Bold", fontSize=8.6, leading=10.8,
                               spaceAfter=0, textColor=colors.white),
    }

    def rich(text: str) -> str:
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)

    width = A4[0] - 40 * mm
    story = [Paragraph(rich(doc.meta["title"]), styles["title"]),
             Paragraph(rich(f"{BRAND} | Document {doc.meta['code']} | Version {doc.meta['version']} | "
                            f"Effective {doc.meta['effective']}"), styles["meta"])]
    current = 1
    for b in doc.blocks:
        if b.page != current:
            story.append(PageBreak())
            current = b.page
        if b.kind in ("h2", "h3", "p", "note"):
            story.append(Paragraph(rich(b.content), base if b.kind == "p" else styles[b.kind]))
        elif b.kind in ("ul", "ol"):
            items = [ListItem(Paragraph(rich(t), base), leftIndent=12) for t in b.content]
            story.append(ListFlowable(items, bulletType="bullet" if b.kind == "ul" else "1",
                                      start="-" if b.kind == "ul" else None, leftIndent=14,
                                      bulletFontSize=9.5))
            story.append(Spacer(1, 3))
        elif b.kind == "table":
            ncols = len(b.content[0])
            data = [[Paragraph(rich(c), styles["head" if r == 0 else "cell"]) for c in row]
                    for r, row in enumerate(b.content)]
            first = width * (0.34 if ncols > 2 else 0.5)
            col_widths = [first] + [(width - first) / (ncols - 1)] * (ncols - 1)
            t = Table(data, colWidths=col_widths, repeatRows=1)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), teal),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9DB4C0")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F8FA")]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]))
            story.append(KeepTogether([t, Spacer(1, 6)]))

    title = doc.meta["title"]

    class NumberedCanvas(rl_canvas.Canvas):
        """Draws header/footer with 'Page X of Y' once the total page count is known."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved = []

        def showPage(self):
            self._saved.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved)
            for state in self._saved:
                self.__dict__.update(state)
                self.setFont("Helvetica", 7.5)
                self.setFillColor(colors.HexColor("#555555"))
                self.drawString(20 * mm, A4[1] - 12 * mm, f"{BRAND} | {title}")
                self.drawRightString(A4[0] - 20 * mm, A4[1] - 12 * mm, DISCLAIMER)
                self.drawString(20 * mm, 10 * mm, f"{doc.meta['code']} v{doc.meta['version']}")
                self.drawRightString(A4[0] - 20 * mm, 10 * mm, f"Page {self._pageNumber} of {total}")
                super().showPage()
            super().save()

    out.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(out), pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm,
                      bottomMargin=16 * mm, title=title, author=BRAND,
                      subject=DISCLAIMER).build(story, canvasmaker=NumberedCanvas)


# ----------------------------------------------------------------------------------- DOCX
def render_docx(doc: Document, out: Path) -> None:
    import docx
    from docx.enum.text import WD_BREAK
    from docx.shared import Pt, RGBColor

    d = docx.Document()
    d.core_properties.title = doc.meta["title"]
    d.core_properties.author = BRAND
    d.core_properties.comments = DISCLAIMER
    # Fixed timestamps so regenerating unchanged sources gives identical bytes (stable sha256/etag diffing).
    d.core_properties.created = d.core_properties.modified = FIXED_TIMESTAMP
    d.core_properties.last_printed = FIXED_TIMESTAMP
    d.core_properties.revision = 1
    normal = d.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)
    section = d.sections[0]
    section.header.paragraphs[0].text = f"{BRAND} | {doc.meta['title']} | {DISCLAIMER}"
    section.footer.paragraphs[0].text = f"{doc.meta['code']} v{doc.meta['version']} | Effective {doc.meta['effective']}"

    def add_rich(paragraph, text: str, bold_all: bool = False):
        for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
            if part:
                run = paragraph.add_run(part)
                run.bold = bold_all or bool(i % 2)

    d.add_heading(doc.meta["title"], level=0)
    p = d.add_paragraph()
    add_rich(p, f"{BRAND} | Document {doc.meta['code']} | Version {doc.meta['version']} | "
                f"Effective {doc.meta['effective']}")
    p.runs[0].font.color.rgb = RGBColor(0x55, 0x55, 0x55)

    current = 1
    for b in doc.blocks:
        if b.page != current:
            d.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
            current = b.page
        if b.kind == "h2":
            d.add_heading(b.content, level=1)
        elif b.kind == "h3":
            d.add_heading(b.content, level=2)
        elif b.kind == "p":
            add_rich(d.add_paragraph(), b.content)
        elif b.kind == "note":
            para = d.add_paragraph(style="Intense Quote")
            add_rich(para, b.content)
        elif b.kind == "ul":
            for item in b.content:
                add_rich(d.add_paragraph(style="List Bullet"), item)
        elif b.kind == "ol":
            # Explicit numbers: Word's "List Number" style would continue numbering across lists.
            for n, item in enumerate(b.content, 1):
                para = d.add_paragraph()
                para.paragraph_format.left_indent = Pt(18)
                para.paragraph_format.first_line_indent = Pt(-14)
                add_rich(para, f"{n}. {item}")
        elif b.kind == "table":
            rows = b.content
            table = d.add_table(rows=len(rows), cols=len(rows[0]))
            table.style = "Table Grid"
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    cell = table.cell(r, c)
                    cell.text = ""
                    add_rich(cell.paragraphs[0], value, bold_all=(r == 0))
            d.add_paragraph()
    out.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    d.save(buf)
    # Rewrite the zip with fixed entry timestamps so identical sources give identical bytes.
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            info = zipfile.ZipInfo(item.filename, date_time=FIXED_TIMESTAMP.timetuple()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(info, src.read(item.filename))


# ----------------------------------------------------------------------------------- TXT
def render_txt(doc: Document, out: Path) -> None:
    lines: list[str] = []
    wrap = lambda s, ind="": textwrap.fill(plain(s), 100, initial_indent=ind,  # noqa: E731
                                           subsequent_indent=" " * len(ind))
    title = f"{BRAND.upper()} - {doc.meta['title'].upper()}"
    lines += [title, "=" * len(title),
              f"Document {doc.meta['code']} | Version {doc.meta['version']} | Effective {doc.meta['effective']}",
              DISCLAIMER, ""]
    for b in doc.blocks:
        if b.kind == "h2":
            lines += ["", plain(b.content).upper(), "-" * len(b.content), ""]
        elif b.kind == "h3":
            lines += [plain(b.content), ""]
        elif b.kind == "p":
            lines += [wrap(b.content), ""]
        elif b.kind == "note":
            lines += [wrap(b.content, "NOTE: "), ""]
        elif b.kind == "ul":
            lines += [wrap(t, "  - ") for t in b.content] + [""]
        elif b.kind == "ol":
            lines += [wrap(t, f"  {n}. ") for n, t in enumerate(b.content, 1)] + [""]
        elif b.kind == "table":
            rows = [[plain(c) for c in row] for row in b.content]
            widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
            if sum(widths) + 3 * len(widths) <= 100:  # narrow table: aligned columns
                fmt = lambda r: "  " + " | ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip()  # noqa: E731
                lines += [fmt(rows[0]), "  " + "-+-".join("-" * w for w in widths)] + [fmt(r) for r in rows[1:]]
            else:  # wide table: one labelled record per row, so every value keeps its column name
                for row in rows[1:]:
                    lines.append(wrap(row[0], "  * "))
                    lines += [wrap(f"{head}: {value}", "      ") for head, value in zip(rows[0][1:], row[1:])]
            lines.append("")
    lines += ["", f"--- End of document {doc.meta['code']} ---"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")


# ----------------------------------------------------------------------------------- verification
def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "")).strip().lower()


def locate_pdf(out: Path, expected_pages: int, doc: Document) -> list[str]:
    from pypdf import PdfReader

    pages = [norm(p.extract_text() or "") for p in PdfReader(str(out)).pages]
    if len(pages) != expected_pages:
        raise SystemExit(f"{out.name}: expected {expected_pages} pages, got {len(pages)} - content overflowed a page")
    for b in doc.blocks:  # every section heading must be on its planned page
        if b.kind == "h2" and norm(b.content) not in pages[b.page - 1]:
            raise SystemExit(f"{out.name}: heading '{b.content}' not found on page {b.page}")
    return pages


def locate_docx(out: Path, expected_pages: int) -> list[str]:
    """Split the generated DOCX into pages at explicit page breaks (w:br w:type="page")."""
    import docx
    from docx.oxml.ns import qn

    pages = [""]
    for element in docx.Document(str(out)).element.body.iterchildren():
        if element.tag not in (qn("w:p"), qn("w:tbl")):
            continue
        if element.tag == qn("w:tbl"):  # one row per line, cells separated by spaces
            text = " ".join(" ".join("".join(t.text or "" for t in cell.iter(qn("w:t")))
                                     for cell in row.iter(qn("w:tc"))) for row in element.iter(qn("w:tr")))
        else:
            text = "".join(t.text or "" for t in element.iter(qn("w:t")))
        pages[-1] += " " + norm(text)
        if any(br.get(qn("w:type")) == "page" for br in element.iter(qn("w:br"))):
            pages.append("")
    if len(pages) != expected_pages:
        raise SystemExit(f"{out.name}: expected {expected_pages} pages, found {len(pages)}")
    return pages


def locate_txt(out: Path) -> str:
    """Whole TXT file, normalised; table separators removed so row text reads like the source."""
    text = out.read_text(encoding="utf-8")
    text = re.sub(r"^\s*-[-+]*\s*$", " ", text, flags=re.M).replace(" | ", " ")
    return norm(text)


def find_section(doc: Document, needle: str) -> str:
    for b in doc.blocks:
        content = b.content if isinstance(b.content, str) else " ".join(
            " ".join(r) if isinstance(r, list) else r for r in b.content)
        if norm(needle) in norm(content):
            return b.section
    raise SystemExit(f"{doc.output}: fact text not found in source: {needle!r}")


def build_facts(docs: dict[str, Document], located: dict[str, list[str] | str]) -> str:
    facts = json.loads((SRC / "facts.json").read_text(encoding="utf-8"))
    out = ["# FACTS - ground truth for evaluation", "",
           "Generated by `generate_docs.py` - do not edit by hand (edit `src/facts.json` and regenerate).",
           "Every fact's text was located in the generated file: PDF pages via pypdf text extraction,",
           "DOCX pages by explicit page breaks (`w:br w:type=\"page\"`), TXT files have no pages (cite the section).",
           "", "Facts in `demo/` documents must NOT be answerable before the demo document is uploaded.", ""]
    unanswerable = facts.pop("_unanswerable", [])
    for output, items in facts.items():
        doc = docs[output]
        pages = located[output]
        kind = Path(output).suffix.lstrip(".").upper()
        paged = not isinstance(pages, str)
        extent = f"{doc.pages} pages" if paged else "unpaginated - cite the section"
        out += [f"## {output}", "", f"{doc.meta['title']} ({kind}, {extent})", "",
                "| # | Question | Expected answer | Page | Section |", "|---|---|---|---|---|"]
        for n, fact in enumerate(items, 1):
            needle = norm(fact["evidence"])
            section = find_section(doc, fact["evidence"])
            if isinstance(pages, str):  # TXT: unpaginated, but the text must still be present
                if needle not in pages:
                    raise SystemExit(f"{output}: evidence not found in generated file: {fact['evidence']!r}")
                page = "-"
            else:
                hits = [i + 1 for i, text in enumerate(pages) if needle in text]
                if not hits:
                    raise SystemExit(f"{output}: evidence not found in generated file: {fact['evidence']!r}")
                page = str(hits[0]) if len(hits) == 1 else ", ".join(map(str, hits))
            out.append(f"| {n} | {fact['question']} | {fact['answer']} | {page} | {section} |")
        out.append("")
    if unanswerable:
        out += ["## Not answerable from the core corpus", "",
                "Expected assistant status: `not_found` (no grounded answer, no invented numbers).", "",
                "| # | Question | Why |", "|---|---|---|"]
        out += [f"| {n} | {q['question']} | {q['why']} |" for n, q in enumerate(unanswerable, 1)]
        out.append("")
    return "\n".join(out)


def main() -> int:
    docs: dict[str, Document] = {}
    located: dict[str, list[str] | str] = {}
    for src in sorted(SRC.glob("*.md")):
        doc = parse(src)
        target = ROOT / doc.output
        suffix = target.suffix.lower()
        if suffix == ".pdf":
            render_pdf(doc, target)
            located[doc.output] = locate_pdf(target, doc.pages, doc)
        elif suffix == ".docx":
            render_docx(doc, target)
            located[doc.output] = locate_docx(target, doc.pages)
        elif suffix == ".txt":
            render_txt(doc, target)
            located[doc.output] = locate_txt(target)
        else:
            raise SystemExit(f"{src.name}: unsupported output {doc.output}")
        docs[doc.output] = doc
        pages = f"{doc.pages} pages" if suffix != ".txt" else "unpaginated"
        print(f"generated {doc.output:45s} {pages:12s} {target.stat().st_size:>8,d} bytes  <- src/{src.name}")
    (ROOT / "FACTS.md").write_text(build_facts(docs, located), encoding="utf-8", newline="\n")
    print("wrote FACTS.md (all fact locations verified)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

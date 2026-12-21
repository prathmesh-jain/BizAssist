"""Text extraction and chunking for uploaded documents, built to keep tables readable.

Financial documents are mostly tables. Three things used to lose their numbers:
- DOCX tables were skipped: only paragraphs were read.
- PDF text came out one table cell per line, so a row's values lost their columns.
- A table split across chunks left later chunks as bare rows ("August | 19.4 | 39.7 ...") with no
  year, section or column names, so they were hard to find and easy to misread.

Now PDF pages are read in layout mode with column gaps turned into " | ", DOCX paragraphs and tables
are read in document order, and every chunk starts with the document name and its section, and
repeats the table's header row when a table carries on from the previous chunk. Each chunk also
records its section and the PDF page(s) it came from, for citations.
"""
from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

from langchain_text_splitters import RecursiveCharacterTextSplitter

logger = logging.getLogger(__name__)

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Three or more spaces in layout-mode text separate table columns; prose has single spaces.
_COLUMN_GAP = re.compile(r" {3,}")
# extract_text() starts each PDF page with this marker line; chunk_document() turns it into page numbers.
_PAGE_MARK = "<<<bizassist-page:"


# ---------- extraction ----------

def extract_text(file_bytes: bytes, file_type: str) -> str:
    if file_type == PDF:
        return _pdf_text(file_bytes)
    if file_type == DOCX:
        return _docx_text(file_bytes)
    return file_bytes.decode("utf-8", errors="replace")


def _pdf_text(file_bytes: bytes) -> str:
    import pypdf

    lines: list[str] = []
    for number, page in enumerate(pypdf.PdfReader(io.BytesIO(file_bytes)).pages, start=1):
        lines.append(f"{_PAGE_MARK}{number}>>>")
        try:
            text = page.extract_text(extraction_mode="layout") or ""
        except Exception:  # unusual PDFs: plain extraction still gets the words
            logger.warning("documents.pdf_layout_failed; using plain extraction for a page", exc_info=True)
            text = page.extract_text() or ""
        lines.extend(_COLUMN_GAP.sub(" | ", line.replace("\x0c", "").strip()) for line in text.splitlines())
        lines.append("")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _docx_text(file_bytes: bytes) -> str:
    """Paragraphs and tables in document order. Headings are marked '# ', table rows read 'a | b | c'."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(file_bytes))
    out: list[str] = []
    for element in doc.element.body.iterchildren():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(element, doc)
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            if style.startswith(("Heading", "Title")):
                out.extend(["", "# " + text])
            else:
                out.append(text)
        elif tag == "tbl":
            out.append("")
            for row in Table(element, doc).rows:
                cells, previous = [], None
                for cell in row.cells:
                    if cell._tc is previous:  # a merged cell is returned once per column it spans
                        continue
                    previous = cell._tc
                    cells.append(" ".join(cell.text.split()))
                if any(cells):
                    out.append(" | ".join(cells))
            out.append("")
    return "\n".join(out).strip()


# ---------- chunking ----------

def _is_row(line: str) -> bool:
    return " | " in line


def _is_heading(line: str, after_blank: bool) -> bool:
    if line.startswith("# "):
        return True
    # A short line on its own that doesn't end like a sentence: a title, heading or table caption.
    return after_blank and 3 <= len(line) <= 80 and not _is_row(line) and not re.search(r"[.,;:]$", line)


@dataclass
class DocChunk:
    text: str
    section: str
    page_start: int | None = None  # PDF pages; None for formats without pages
    page_end: int | None = None


def chunk_text(text: str, filename: str, *, size: int, overlap: int = 0) -> list[str]:
    return [c.text for c in chunk_document(text, filename, size=size, overlap=overlap)]


def chunk_document(text: str, filename: str, *, size: int, overlap: int = 0) -> list[DocChunk]:
    """Split into chunks of about `size` characters that each say where they come from.

    Every chunk starts with "[filename — section]". A table that continues from the previous chunk
    repeats its header row, so its numbers keep their column names. Each chunk records its section
    and the pages its content lines came from.
    """
    chunks: list[DocChunk] = []
    section = ""
    page: int | None = None
    header: str | None = None  # header row of the table being read
    body: list[str] = []
    body_len = 0
    pages: list[int] = []  # pages of this chunk's content lines
    carried_header: str | None = None  # header row repeated at the top of this chunk
    chunk_section: str | None = None  # section of the chunk's first content line

    def flush() -> None:
        nonlocal body, body_len, carried_header, chunk_section, pages
        if any(line.strip() for line in body):
            where = chunk_section if chunk_section is not None else section
            opening = [f"[{filename} — {where}]" if where else f"[{filename}]"]
            if carried_header:
                opening.append(carried_header)
            chunks.append(DocChunk(
                text="\n".join(opening + body).strip(),
                section=where,
                page_start=min(pages) if pages else page,
                page_end=max(pages) if pages else page,
            ))
        body, body_len, pages = [], 0, []
        carried_header, chunk_section = header, None

    def add(line: str, *, content: bool = True) -> None:
        nonlocal body_len, chunk_section
        if body_len + len(line) > size and body_len:
            flush()
        if content and chunk_section is None:
            chunk_section = section
        if content and page is not None:
            pages.append(page)
        body.append(line)
        body_len += len(line) + 1

    after_blank = True
    for raw in text.splitlines():
        if raw.startswith(_PAGE_MARK):
            page = int(raw[len(_PAGE_MARK):].rstrip(">"))
            after_blank = True  # a new page starts fresh: its first short line can be a heading
            continue
        line = raw.strip()
        if not line:
            if header is None:  # layout extraction leaves blank lines between table rows
                body.append("")
            after_blank = True
            continue
        if header is not None and not _is_row(line):
            header = None  # the table has ended
            body.append("")
        if _is_heading(line, after_blank) and header is None:
            if body_len > size * 0.5:
                flush()
            section = line.removeprefix("# ").strip()
            add(section, content=False)
        elif _is_row(line) and header is None:
            if body_len + len(line) > size and body_len:
                flush()
            header = line
            add(line)
        elif len(line) > size:
            for piece in RecursiveCharacterTextSplitter(chunk_size=size, chunk_overlap=overlap).split_text(line):
                add(piece)
        else:
            add(line)
        after_blank = False
    flush()
    return chunks


def page_label(page_start: int | None, page_end: int | None) -> str:
    if not page_start:
        return ""
    if page_end and page_end != page_start:
        return f"pp. {page_start}–{page_end}"
    return f"p. {page_start}"

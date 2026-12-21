"""Uploaded documents keep their tables: rows stay whole, Word tables are read, and every chunk
says which document, section and columns its numbers belong to."""
import io

import pytest

from app.services.document_chunking import DOCX, chunk_text, extract_text

pytestmark = pytest.mark.no_db


def _docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Marketing Budget FY 2026-27", 1)
    doc.add_paragraph("Amounts in Rs thousand.")
    rows = [("Channel", "H1", "H2"), ("Digital ads", "380", "520"), ("Total", "2,680", "2,220")]
    table = doc.add_table(rows=3, cols=3)
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            table.cell(i, j).text = value
    doc.add_paragraph("Spends above Rs 200 thousand need CFO sign-off.")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_word_tables_are_read_in_order():
    text = extract_text(_docx(), DOCX)
    assert text.index("Amounts in Rs thousand.") < text.index("Digital ads | 380 | 520") < text.index("CFO sign-off")
    assert "# Marketing Budget FY 2026-27" in text


def test_every_chunk_names_its_document_and_section():
    text = "Annual Report\n\nFY 2024-25: Monthly Sales\n\nMonth | North | South\nApril | 10.0 | 20.0\n"
    (chunk,) = chunk_text(text, "report.pdf", size=1200)
    assert chunk.startswith("[report.pdf — FY 2024-25: Monthly Sales]")
    assert "April | 10.0 | 20.0" in chunk


def test_a_split_table_repeats_its_header_row():
    rows = "\n\n".join(f"INV-{i} | 2025-05-{i % 28 + 1:02d} | {i * 100}.00 | {i * 18}.00" for i in range(200))
    text = f"Invoice Register 2025\n\nInvoice | Date | Taxable value | GST\n\n{rows}\n\nEnd of register."
    chunks = chunk_text(text, "register.pdf", size=600)
    assert len(chunks) > 5
    for chunk in chunks[1:-1]:
        label, header = chunk.splitlines()[:2]
        assert label == "[register.pdf — Invoice Register 2025]"
        assert header == "Invoice | Date | Taxable value | GST"
    assert all(len(c) < 800 for c in chunks)
    joined = "\n".join(chunks)
    assert all(f"INV-{i} |" in joined for i in range(200))
    assert "End of register." in chunks[-1] and "Invoice | Date" not in chunks[-1].split("End of register.")[1]


def test_long_prose_is_split_without_losing_text():
    para = "Revenue grew because export demand improved. " * 100
    chunks = chunk_text(para, "notes.txt", size=500)
    assert len(chunks) > 5 and all(c.startswith("[notes.txt]") for c in chunks)
    assert all(len(c) < 600 for c in chunks)


def test_pdf_chunks_record_their_pages():
    from app.services.document_chunking import _PAGE_MARK, chunk_document, page_label

    def page(n):
        return f"{_PAGE_MARK}{n}>>>"

    rows = "\n".join(f"Row {i} | {i}.5" for i in range(40))
    text = f"{page(1)}\nSummary\n\nRevenue grew.\n{page(2)}\nLedger\n\nItem | Amount\n{rows}\n{page(3)}\nNotes\n\nAll good."
    chunks = chunk_document(text, "r.pdf", size=300)
    assert (chunks[0].page_start, chunks[0].section) == (1, "Summary")
    assert all("bizassist-page" not in c.text for c in chunks)
    ledger = [c for c in chunks if c.section == "Ledger"]
    assert ledger and all(c.page_start == c.page_end == 2 for c in ledger)
    assert chunks[-1].page_start == 3 and chunks[-1].section == "Notes"
    assert page_label(2, 2) == "p. 2" and page_label(2, 3) == "pp. 2–3" and page_label(None, None) == ""

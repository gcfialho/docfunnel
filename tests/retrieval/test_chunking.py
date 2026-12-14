"""Layout-aware chunking: page bounds, spans, sections, tables, stable ids."""

from __future__ import annotations

import pytest

from docfunnel.parse import parse_text
from docfunnel.parse.model import Block, Page, ParsedDocument
from docfunnel.retrieval.chunking import chunk_document, is_heading, is_table_row

CONTRACT_P1 = """\
SERVICES AGREEMENT
This Services Agreement (the Agreement) is made on 01/02/2024 (the Effective Date)
between Acme Ltd, 1 Main St (Provider), and Contoso Ltd (Client).
1. Term
This Agreement commences on the Effective Date and shall remain in force for 12 months
unless terminated earlier in accordance with its terms.
2. Fees and Payment
Client shall pay Provider a monthly fee of $1,000.00, invoiced in arrears and payable by
bank transfer."""

CONTRACT_P2 = """\
Invoices are payable within thirty days of receipt.
3. Governing Law
This Agreement shall be governed by the laws of England and Wales."""

INVOICE = "\n".join(
    [
        "INVOICE",
        "Acme Ltd",
        "Invoice No: INV-2024-00001",
        "Description Qty Unit Price Amount",
        *(f"Widget #A{n:03d} {n % 9 + 1} 2.50 {2.5 * (n % 9 + 1):.2f}" for n in range(60)),
        "Subtotal $100.00",
        "Total due (USD) $108.00",
    ]
)


def _spans_hold(document: ParsedDocument, max_tokens: int = 200) -> None:
    for chunk in chunk_document(document, max_tokens):
        page = document.pages[chunk.page - 1]
        assert page.text[chunk.char_span[0] : chunk.char_span[1]] == chunk.text


def test_row_and_heading_rules() -> None:
    assert is_table_row("Widget #A001 3 2.50 7.50")
    assert is_table_row("Wartungsvertrag #D526 12 1.200,00 14.400,00")
    assert not is_table_row("MwSt 19% 4.180,00 €")
    assert not is_table_row("Invoice No: INV-2024-00001")
    assert is_heading("3. Fees and Payment")
    assert is_heading("Schedule A - Services")
    assert is_heading("SERVICES AGREEMENT")
    assert not is_heading("SCAN 1234")
    assert is_heading("Terms and conditions", "Payment is due within 30 days " * 3)
    assert not is_heading("Acme Ltd", "1 Main St, Springfield")


def test_contract_chunks_follow_sections_across_pages() -> None:
    document = parse_text([CONTRACT_P1, CONTRACT_P2], doc_id="c")
    chunks = chunk_document(document)
    assert [c.section for c in chunks] == [
        "SERVICES AGREEMENT",
        "1. Term",
        "2. Fees and Payment",
        "2. Fees and Payment",  # continues on page 2 under the same heading
        "3. Governing Law",
    ]
    assert [c.page for c in chunks] == [1, 1, 1, 2, 2]
    assert chunks[0].id == "c:p1:b0-2"
    assert chunks[3].id == "c:p2:b0-0"
    assert [c.index for c in chunks] == list(range(5))
    assert all(c.kind == "text" for c in chunks)
    _spans_hold(document)
    assert "section: 2. Fees and Payment" in chunks[3].label()
    assert chunks[3].search_text().startswith("2. Fees and Payment\n")


def test_long_table_is_cut_between_rows_and_keeps_its_header() -> None:
    document = parse_text(INVOICE, doc_id="i")
    chunks = chunk_document(document, max_tokens=120)
    tables = [c for c in chunks if c.kind == "table"]
    assert len(tables) >= 3
    assert all(c.table_header == "Description Qty Unit Price Amount" for c in tables)
    assert tables[0].text.startswith("Description Qty")
    assert not tables[1].text.startswith("Description")
    assert all(c.tokens <= 120 for c in tables)
    sizes = [c.tokens for c in tables]
    assert max(sizes) - min(sizes) < 40  # balanced, no sliver at the end
    # the header block and the totals are not mixed into the table chunks
    assert chunks[0].kind == "text"
    assert "INV-2024-00001" in chunks[0].text
    assert chunks[-1].kind == "text"
    assert "Total due" in chunks[-1].text
    _spans_hold(document, 120)


def test_ids_are_stable_and_budget_changes_the_cut() -> None:
    document = parse_text(INVOICE, doc_id="i")
    first = [c.id for c in chunk_document(document, 120)]
    assert first == [c.id for c in chunk_document(document, 120)]
    assert len(chunk_document(document, 400)) < len(first)
    with pytest.raises(ValueError, match="at least"):
        chunk_document(document, 4)


def test_text_layer_runs_of_one_row_stay_in_one_chunk() -> None:
    def block(n: int, text: str, x0: float, y0: float, start: int) -> Block:
        return Block(
            id=f"d:p1:b{n}",
            page=1,
            text=text,
            bbox=(x0, y0, x0 + 6 * len(text), y0 + 9),
            char_span=(start, start + len(text)),
            source="text_layer",
        )

    lines = ["Description Qty Unit Amount", "Widget #A001", "3 2.50 7.50", "Gadget #B002"]
    lines.append("1 4.00 4.00")
    text = "\n".join(lines)
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    blocks = [
        block(0, lines[0], 50, 100, starts[0]),
        block(1, lines[1], 50, 112, starts[1]),
        block(2, lines[2], 300, 112.2, starts[2]),
        block(3, lines[3], 50, 124, starts[3]),
        block(4, lines[4], 300, 124.2, starts[4]),
    ]
    page = Page(number=1, width=600, height=800, text=text, route="text_layer", source="text_layer")
    page.blocks = blocks
    document = ParsedDocument(doc_id="d", source_path="d.pdf", parser="t", pages=[page])
    (chunk,) = chunk_document(document)
    assert chunk.kind == "table"
    assert chunk.id == "d:p1:b0-4"
    assert chunk.text == text
    assert chunk.block_ids == [b.id for b in blocks]


def test_empty_and_errored_pages_give_no_chunks() -> None:
    document = parse_text(["", "Only line on page two"], doc_id="e")
    chunks = chunk_document(document)
    assert [c.page for c in chunks] == [2]

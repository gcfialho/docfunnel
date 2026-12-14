"""Ask mode: citation checks, prompt round trip, the fake provider's ask mode, the service."""

from __future__ import annotations

import json

import pytest

from docfunnel.ask import AskDocument, AskOptions, Evidence, ask, bank_questions, locate_quote
from docfunnel.ask.citations import normalize_with_map, verify_citations
from docfunnel.ask.prompts import (
    Excerpt,
    ask_output_schema,
    ask_system_prompt,
    ask_user_prompt,
    parse_ask_prompt,
)
from docfunnel.ask.questions import QUESTION_BANK, bank_question
from docfunnel.config import Settings, build_extractor
from docfunnel.extract.extractor import Extractor
from docfunnel.parse import parse_text
from docfunnel.providers.base import CompletionRequest, Message
from docfunnel.providers.fake import FakeProvider
from docfunnel.providers.fake_ask import answer_question

from helpers import MakeExtractor, ScriptedProvider

CONTRACT = [
    "SERVICES AGREEMENT\n"
    "This Services Agreement (the Agreement) is made on 01/02/2024 (the Effective Date)\n"
    "between Acme Ltd, 1 Main St, Leeds (Provider), and Contoso Ltd (Client).\n"
    "1. Term\n"
    "This Agreement commences on the Effective Date and shall remain in force for 12 months\n"
    "unless terminated earlier in accordance with its terms.",
    "2. Fees and Payment\n"
    "Client shall pay Provider a monthly fee of £1,250.00, invoiced in arrears and payable by\n"
    "bank transfer. Invoices are payable within thirty days of receipt.\n"
    "3. Termination\n"
    "Either party may terminate this Agreement for convenience by giving 60 days' written\n"
    "notice to the other party.\n"
    "4. Limitation of Liability\n"
    "The total liability of either party under this Agreement shall not exceed £15,000.00 in\n"
    "aggregate.\n"
    "5. Governing Law\n"
    "This Agreement shall be governed by and construed in accordance with the laws of England\n"
    "and Wales. The parties submit to the exclusive jurisdiction of the courts.",
]

INVOICE = (
    "TAX INVOICE\nNorthwind Office Supply Ltd\n14 High Street, Oxford OX1 4AA\n"
    "VAT Reg No: GB 123 4567 89\nInvoice number: INV-2024-00042\nInvoice date: 03 Feb 2024\n"
    "Invoice to: Tailspin Toys Ltd\nItem Qty Unit Line total\n"
    "Toner Cartridge #A123 2 39.90 79.80\nOn-site visit #B456 1 180.00 180.00\n"
    "Net £259.80\nVAT 20% £51.96\nAmount due (GBP) £311.76\nPayment: BACS transfer"
)


@pytest.fixture
def contract() -> AskDocument:
    return AskDocument(parse_text(CONTRACT, doc_id="c"))


@pytest.fixture
def extractor() -> Extractor:
    return build_extractor(Settings(provider="fake", model="fake-pro"))


# ---- citations -------------------------------------------------------------------------


def test_locate_quote_exact_normalized_fuzzy_and_missing() -> None:
    text = "giving 30 days'\nwritten notice to the other party"
    assert locate_quote("30 days'", text) == ("exact", 100.0, (7, 15))
    kind, _, span = locate_quote(f"30 Days{chr(0x2019)}  Written notice", text)
    assert kind == "normalized"
    assert span is not None
    assert text[span[0] : span[1]] == "30 days'\nwritten notice"
    kind, score, span = locate_quote("written notise to the other party", text)
    assert kind == "fuzzy"
    assert score >= 90
    assert span is not None
    assert locate_quote("notice period of ninety days", text)[0] == "none"
    assert locate_quote("noti", text)[0] == "exact"
    assert locate_quote("NOTISE", text)[0] == "none"  # too short for fuzzy matching


def test_normalize_with_map_points_back_to_the_source() -> None:
    norm, origin = normalize_with_map(f"  Straße{chr(0xA0)}{chr(0x2013)} X")
    assert norm == "strasse - x"
    assert [origin[i] for i in (0, 4, 5, 6, 8, 10)] == [2, 6, 6, 7, 9, 11]  # ß -> "ss"


def test_verify_citations(contract: AskDocument) -> None:
    shown = contract.chunks[:2]
    checks = verify_citations(
        [
            Evidence(chunk_id=shown[1].id, quote="in force for 12 months"),
            Evidence(chunk_id=shown[1].id, quote="in force for 24 months"),  # fuzzy, wrong number
            Evidence(chunk_id=contract.chunks[-1].id, quote="laws of England"),
            Evidence(chunk_id="c:p9:b0-0", quote="anything"),
            Evidence(chunk_id=shown[0].id, quote="  "),
        ],
        shown,
        contract.chunks,
    )
    assert [c.valid for c in checks] == [True, False, False, False, False]
    assert [c.problem for c in checks] == [
        None,
        "quote_not_found",
        "not_in_context",
        "unknown_chunk",
        "empty_quote",
    ]
    page = contract.document.pages[0]
    span = checks[0].char_span
    assert span is not None
    assert checks[0].page == 1
    assert page.text[span[0] : span[1]] == "in force for 12 months"


# ---- prompts and question bank -----------------------------------------------------------


def test_prompt_round_trip_and_schema(contract: AskDocument) -> None:
    prompt = ask_user_prompt("  What is the term?  ", contract.chunks)
    parsed = parse_ask_prompt(prompt)
    assert parsed is not None
    question, excerpts = parsed
    assert question == "What is the term?"
    assert [e.chunk_id for e in excerpts] == [c.id for c in contract.chunks]
    assert [e.text for e in excerpts] == [c.text for c in contract.chunks]
    assert excerpts[1].page == 1
    assert parse_ask_prompt("Extract the data.\n<document>\nx\n</document>") is None
    schema = ask_output_schema()
    assert schema["required"] == ["answer", "evidence"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["evidence"]["items"]["required"] == ["chunk_id", "quote"]
    assert '"evidence"' in ask_system_prompt()


def test_question_bank() -> None:
    assert set(QUESTION_BANK) == {"invoice", "contract"}
    assert {q.id for q in bank_questions("contract")} >= {"provider", "term", "governing_law"}
    assert bank_question("invoice", "total").answer_type == "money"
    with pytest.raises(ValueError, match="no question bank"):
        bank_questions("letter")
    with pytest.raises(KeyError):
        bank_question("invoice", "nope")


# ---- the fake provider's ask mode ---------------------------------------------------------


@pytest.mark.parametrize(
    ("question_id", "expected"),
    [
        ("provider", "Acme Ltd"),
        ("client", "Contoso Ltd"),
        ("effective_date", "01/02/2024"),
        ("term", "12 months"),
        ("monthly_fee", "£1,250.00"),
        ("payment_terms", "thirty days"),
        ("notice_period", "60 days"),
        ("liability_cap", "£15,000.00"),
        ("governing_law", "England and Wales"),
    ],
)
def test_fake_answers_contract_bank_questions(
    contract: AskDocument, extractor: Extractor, question_id: str, expected: str
) -> None:
    question = bank_question("contract", question_id)
    result = ask(contract, question.question, extractor, AskOptions(context="full"))
    assert result.answer == expected
    assert result.citations_valid
    assert not result.needs_review


@pytest.mark.parametrize(
    ("question_id", "expected"),
    [
        ("invoice_number", "INV-2024-00042"),
        ("invoice_date", "03 Feb 2024"),
        ("vendor", "Northwind Office Supply Ltd"),
        ("vendor_tax_id", "GB 123 4567 89"),
        ("customer", "Tailspin Toys Ltd"),
        ("subtotal", "£259.80"),
        ("tax", "£51.96"),
        ("total", "£311.76"),
        ("payment_method", "BACS transfer"),
        ("payment_due_days", None),
    ],
)
def test_fake_answers_invoice_bank_questions(
    extractor: Extractor, question_id: str, expected: str | None
) -> None:
    document = parse_text(INVOICE, doc_id="i")
    question = bank_question("invoice", question_id)
    result = ask(document, question.question, extractor, AskOptions(context="full"))
    assert result.answer == expected
    assert result.citations_valid


def test_fake_item_and_overlap_answers(contract: AskDocument) -> None:
    item = parse_ask_prompt(
        ask_user_prompt(
            "What is the line total for item On-site visit #B456?",
            AskDocument(parse_text(INVOICE, doc_id="i")).chunks,
        )
    )
    assert item is not None
    found = answer_question(*item)
    assert found is not None
    assert found.answer == "180.00"
    assert found.quote == "On-site visit #B456 1 180.00 180.00"
    # text-layer rows can put the amounts on the next line
    found = answer_question(
        "What is the line total for item Toner #A1?",
        [Excerpt("s:p1:b0-1", 1, "Toner #A1\n2 39.90 79.80")],
    )
    assert found is not None
    assert found.answer == "79.80"
    free = parse_ask_prompt(ask_user_prompt("Which courts have jurisdiction?", contract.chunks))
    assert free is not None
    found = answer_question(*free)
    assert found is not None
    assert "exclusive jurisdiction" in found.answer
    assert answer_question("Is there a penalty clause?", free[1]) is None


def test_fake_ask_faults_are_keyed_on_the_question(contract: AskDocument) -> None:
    provider = FakeProvider()
    questions = [f"Which law governs the agreement? (variant {i})" for i in range(60)]
    outputs = []
    for question in questions:
        request = CompletionRequest(
            model="fake-mini",
            messages=(
                Message("system", ask_system_prompt()),
                Message("user", ask_user_prompt(question, contract.chunks)),
            ),
        )
        outputs.append(provider.complete(request).text)
        assert provider.complete(request).text == outputs[-1]  # deterministic
    malformed = [o for o in outputs if o.startswith("Answer:")]
    assert 0 < len(malformed) < 20
    parsed = [json.loads(o.strip("`").removeprefix("json")) for o in outputs if o not in malformed]
    bad = [p for p in parsed if p["evidence"][0]["quote"].startswith("The answer is")]
    wrong_chunk = [p for p in parsed if p["evidence"][0]["chunk_id"] != contract.chunks[-1].id]
    assert bad or wrong_chunk
    assert len(bad) + len(wrong_chunk) < 15


# ---- the service ------------------------------------------------------------------------


def test_full_retrieve_and_auto(contract: AskDocument, extractor: Extractor) -> None:
    question = bank_question("contract", "notice_period")
    full = ask(contract, question.question, extractor, AskOptions(context="full"))
    retrieved = ask(
        contract,
        question.question,
        extractor,
        AskOptions(context="retrieve", top_k=2),
        retrieval_query=question.retrieval_query,
    )
    assert full.answer == retrieved.answer == "60 days"
    assert full.context.chunk_ids == [c.id for c in contract.chunks]
    assert len(retrieved.context.chunk_ids) <= 2
    assert retrieved.context.context_tokens < full.context.context_tokens
    assert retrieved.context.query == question.retrieval_query
    assert retrieved.context.retriever == "bm25"
    assert full.usage.input_tokens > retrieved.usage.input_tokens
    assert full.calls[0].purpose == "ask"
    small = ask(contract, question.question, extractor, AskOptions(context="auto"))
    assert small.context.strategy == "full"
    large = ask(
        contract, question.question, extractor, AskOptions(context="auto", auto_full_max_tokens=10)
    )
    assert large.context.strategy == "retrieve"


def test_review_reasons(contract: AskDocument, make_extractor: MakeExtractor) -> None:
    chunk = contract.chunks[1]
    script = [
        json.dumps({"answer": "12 months", "evidence": []}),
        json.dumps(
            {"answer": "12 months", "evidence": [{"chunk_id": chunk.id, "quote": "24 months"}]}
        ),
        json.dumps({"answer": None, "evidence": []}),
        "not json",
    ]
    scripted, _ = make_extractor((ScriptedProvider(script), "test-model"), max_attempts=1)
    options = AskOptions(context="full")
    no_evidence = ask(contract, "term?", scripted, options)
    assert no_evidence.review_reasons == ["no_evidence"]
    assert not no_evidence.citations_valid
    invalid = ask(contract, "term?", scripted, options)
    assert invalid.review_reasons == [f"invalid_citation:quote_not_found:{chunk.id}"]
    not_found = ask(contract, "term?", scripted, options)
    assert not not_found.found
    assert not_found.citations_valid
    assert not not_found.needs_review
    failed = ask(contract, "term?", scripted, options)
    assert failed.review_reasons == ["no_valid_output"]
    assert failed.usage.calls == 1


def test_bad_input(contract: AskDocument, extractor: Extractor) -> None:
    with pytest.raises(ValueError, match="empty"):
        ask(contract, "   ", extractor)
    with pytest.raises(ValueError, match="no text"):
        ask(parse_text("", doc_id="e"), "anything?", extractor)
    with pytest.raises(ValueError, match="context"):
        AskOptions(context="everything")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="top_k"):
        AskOptions(top_k=0)


def test_retrieval_with_no_hits_sends_the_whole_document(
    contract: AskDocument, extractor: Extractor
) -> None:
    result = ask(contract, "Wer zahlt?", extractor, AskOptions(context="retrieve"))
    assert result.context.strategy == "retrieve"
    assert result.context.fallback == "no_hits"
    assert result.context.chunk_ids == [c.id for c in contract.chunks]

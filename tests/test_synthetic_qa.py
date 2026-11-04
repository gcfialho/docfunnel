"""Question/answer ground truth derived from the synthetic PDF manifest."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

pytest.importorskip("reportlab")

from docfunnel.synthetic_pdf import DocTruth, generate_truths
from docfunnel.synthetic_qa import (
    QA_NAME,
    generate_qa,
    load_qa,
    qa_pairs,
    qa_sha256,
    write_qa,
)


@pytest.fixture(scope="module")
def truths() -> list[DocTruth]:
    return generate_truths(n=12, seed=11)


def test_gold_evidence_points_at_the_quote(truths: list[DocTruth]) -> None:
    by_id = {t.id: t for t in truths}
    pairs = generate_qa(truths)
    assert pairs
    for pair in pairs:
        if not pair.answerable:
            assert pair.page is None
            assert pair.quote is None
            continue
        assert pair.page is not None
        assert pair.char_span is not None
        assert pair.quote is not None
        text = by_id[pair.doc_id].pages[pair.page - 1].text
        assert text[pair.char_span[0] : pair.char_span[1]] == pair.quote
        assert pair.answer is not None
        if pair.question_id != "notice_period":
            assert pair.answer in " ".join(pair.quote.split())


def test_question_mix(truths: list[DocTruth]) -> None:
    pairs = generate_qa(truths)
    kinds = Counter(p.kind for p in pairs)
    assert kinds["negative"] == len(truths)
    invoices = [t for t in truths if t.doc_type == "invoice"]
    assert kinds["item"] == 2 * len(invoices)
    assert len({p.id for p in pairs}) == len(pairs)
    for pair in pairs:
        if pair.kind == "negative":
            assert pair.answer is None
            assert pair.question_id == (
                "governing_law" if pair.doc_type == "invoice" else "invoice_number"
            )
    contract = next(t for t in truths if t.doc_type == "contract")
    by_question = {p.question_id: p for p in qa_pairs(contract)}
    assert by_question["payment_terms"].value == 30
    assert by_question["notice_period"].answer == f"{contract.label['notice_days']} days"
    assert by_question["term"].value == contract.label["term_months"]


def test_round_trip_and_fallback_to_manifest(tmp_path: Path, truths: list[DocTruth]) -> None:
    import json

    pairs = generate_qa(truths)
    assert qa_sha256(pairs) == qa_sha256(generate_qa(truths))  # deterministic
    with (tmp_path / "manifest.jsonl").open("w", encoding="utf-8") as handle:
        for truth in truths:
            handle.write(json.dumps(truth.to_json(), ensure_ascii=False) + "\n")
    assert load_qa(tmp_path) == pairs  # derived from the manifest when qa.jsonl is missing
    write_qa(pairs[:3], tmp_path / QA_NAME)
    assert load_qa(tmp_path) == pairs[:3]

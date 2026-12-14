"""Question/answer pairs with gold evidence for the synthetic PDF set.

Every pair is derived from a document's ground truth (:class:`DocTruth`, the
``manifest.jsonl`` written by :mod:`docfunnel.datasets.pdfs`), so it needs neither
rendering nor parsing, and it is correct by construction:

* the **bank questions** of the document type (:mod:`docfunnel.ask.questions`), each
  with the answer as printed, a typed value for normalized matching, and the gold
  page, quote and character span of the evidence in that page's reference text;
* two **item questions** per invoice ("What is the line total for item X #A123?"),
  whose answer sits on one row somewhere in the line-item table: a needle-in-a-haystack
  test for retrieval;
* **unanswerable questions**: one question from the *other* document type's bank (an
  invoice has no governing law), plus "payment due within N days" on invoices whose
  terms do not say it. The right answer is "not found"; anything else is a
  hallucination.

The pairs are written to ``qa.jsonl`` next to ``manifest.jsonl``. ``manifest.jsonl``
itself is unchanged, so the parse-stage baseline stays valid.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path

from pydantic import BaseModel

from docfunnel.ask.questions import AnswerType, BankQuestion, bank_question, bank_questions
from docfunnel.datasets.pdfs import DocTruth, FieldTruth, load_manifest

QA_NAME = "qa.jsonl"
ITEMS_PER_INVOICE = 2

# bank question id -> manifest field name
_FIELD_OF: dict[str, dict[str, str]] = {
    "invoice": {
        "invoice_number": "document_number",
        "invoice_date": "date",
        "vendor": "vendor_name",
        "vendor_tax_id": "vendor_tax_id",
        "customer": "customer_name",
        "subtotal": "subtotal",
        "tax": "tax",
        "total": "total",
        "payment_method": "payment_method",
    },
    "contract": {
        "provider": "party_a",
        "client": "party_b",
        "effective_date": "effective_date",
        "term": "term_months",
        "monthly_fee": "monthly_fee",
        "notice_period": "notice_days",
        "liability_cap": "liability_cap",
        "governing_law": "governing_law",
    },
}
_NEGATIVE = {"invoice": ("contract", "governing_law"), "contract": ("invoice", "invoice_number")}
_NUMBER_WORDS = {"seven": 7, "fourteen": 14, "thirty": 30, "sixty": 60, "ninety": 90}


class QAPair(BaseModel):
    id: str
    doc_id: str
    doc_type: str
    locale: str
    kind: str  # bank | item | negative
    question_id: str
    question: str
    retrieval_query: str
    answer_type: AnswerType
    answer: str | None  # as printed; None = not in the document
    value: str | int | None  # typed gold value (amount, ISO date, integer, text)
    page: int | None = None
    quote: str | None = None
    char_span: tuple[int, int] | None = None

    @property
    def answerable(self) -> bool:
        return self.answer is not None


def _pair(
    truth: DocTruth,
    question: BankQuestion,
    kind: str,
    answer: str | None,
    value: str | int | None,
    evidence: tuple[int, str, tuple[int, int]] | None,
) -> QAPair:
    page, quote, span = evidence if evidence else (None, None, None)
    return QAPair(
        id=f"{truth.id}:{question.id}",
        doc_id=truth.id,
        doc_type=truth.doc_type,
        locale=truth.locale,
        kind=kind,
        question_id=question.id,
        question=question.question,
        retrieval_query=question.retrieval_query,
        answer_type=question.answer_type,
        answer=answer,
        value=value,
        page=page,
        quote=quote,
        char_span=span,
    )


def _from_field(truth: DocTruth, question: BankQuestion, fld: FieldTruth) -> QAPair:
    answer: str = fld.quote
    value: str | int = fld.value
    if question.id == "notice_period":  # quote "30 days' written notice"
        answer = f"{fld.value} days"
    elif question.answer_type == "text":
        value = fld.quote
    # The exact page slice: a value that wraps has a line break where the quote has a space.
    quote = truth.pages[fld.page - 1].text[fld.char_span[0] : fld.char_span[1]]
    return _pair(truth, question, "bank", answer, value, (fld.page, quote, fld.char_span))


def _search(truth: DocTruth, pattern: str) -> tuple[re.Match[str], int] | None:
    for page in truth.pages:
        match = re.search(pattern, page.text)
        if match:
            return match, page.number
    return None


def _from_text(truth: DocTruth, question: BankQuestion, pattern: str) -> QAPair:
    """A bank question answered by a sentence of the body text (or not at all)."""
    found = _search(truth, pattern)
    if found is None:
        return _pair(truth, question, "bank", None, None, None)
    match, page = found
    count = match["n"]
    value = int(count) if count.isdigit() else _NUMBER_WORDS[count]
    span = (match.start(), match.end())
    return _pair(truth, question, "bank", f"{count} days", value, (page, match.group(0), span))


def _items(truth: DocTruth) -> list[QAPair]:
    items = truth.label.get("line_items", [])
    counts = Counter(item["description"] for item in items)
    unique = [item for item in items if counts[item["description"]] == 1]
    rng = random.Random(f"{truth.id}:items")
    pairs = []
    for item in rng.sample(unique, k=min(ITEMS_PER_INVOICE, len(unique))):
        description = item["description"]
        found = _search(truth, rf"(?m)^{re.escape(description)} [^\n]*$")
        if found is None:  # pragma: no cover - every item row is printed
            continue
        match, page = found
        printed_total = match.group(0).split()[-1]
        question = BankQuestion(
            id=f"item:{description.rsplit('#', 1)[-1]}",
            question=f"What is the line total for item {description}?",
            answer_type="money",
            retrieval_query=f"line total for item {description}",
        )
        evidence = (page, match.group(0), (match.start(), match.end()))
        value = f"{float(item['total']):.2f}"
        pairs.append(_pair(truth, question, "item", printed_total, value, evidence))
    return pairs


def qa_pairs(truth: DocTruth) -> list[QAPair]:
    """All question/answer pairs for one document (deterministic)."""
    fields = {f.name: f for f in truth.fields}
    pairs: list[QAPair] = []
    for question in bank_questions(truth.doc_type):
        name = _FIELD_OF[truth.doc_type].get(question.id)
        if name is not None:
            pairs.append(_from_field(truth, question, fields[name]))
        elif question.id == "payment_due_days":
            pairs.append(
                _from_text(truth, question, r"Payment\s+is\s+due\s+within\s+(?P<n>\d+)\s+days")
            )
        elif question.id == "payment_terms":
            pairs.append(
                _from_text(truth, question, r"payable\s+within\s+(?P<n>\w+)\s+days\s+of\s+receipt")
            )
        else:  # pragma: no cover - a new bank question needs a gold rule
            raise KeyError(f"no gold answer rule for {truth.doc_type}:{question.id}")
    if truth.doc_type == "invoice":
        pairs.extend(_items(truth))
    other_type, other_id = _NEGATIVE[truth.doc_type]
    negative = bank_question(other_type, other_id)
    pairs.append(_pair(truth, negative, "negative", None, None, None))
    return pairs


def generate_qa(truths: Iterable[DocTruth]) -> list[QAPair]:
    return [pair for truth in truths for pair in qa_pairs(truth)]


def qa_jsonl(pairs: Sequence[QAPair]) -> str:
    return "".join(json.dumps(p.model_dump(mode="json"), ensure_ascii=False) + "\n" for p in pairs)


def qa_sha256(pairs: Sequence[QAPair]) -> str:
    return hashlib.sha256(qa_jsonl(pairs).encode()).hexdigest()


def write_qa(pairs: Sequence[QAPair], path: Path) -> None:
    path.write_text(qa_jsonl(pairs), encoding="utf-8")


def load_qa(directory: Path) -> list[QAPair]:
    """``qa.jsonl`` from a generated set; derived from ``manifest.jsonl`` if it is missing."""
    path = directory / QA_NAME
    if not path.is_file():
        return generate_qa(load_manifest(directory))
    with path.open(encoding="utf-8") as handle:
        return [QAPair.model_validate_json(line) for line in handle if line.strip()]

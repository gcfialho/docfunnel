"""Fixed questions per document type, each with the query used to retrieve its evidence.

A question asked by a person ("What is the total amount due?") and the words printed on
a German invoice ("Gesamtbetrag (EUR)") may share no term at all, which defeats BM25.
Each bank question therefore carries a ``retrieval_query`` with the labels this
pipeline knows for that field in the supported locales (US, UK, DE, BR). The question
the model sees is unchanged; only the search uses the expanded query. The ask eval
reports retrieval recall with both, so the effect of the expansion is measured.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

AnswerType = Literal["text", "money", "date", "integer"]


@dataclass(frozen=True)
class BankQuestion:
    id: str
    question: str
    answer_type: AnswerType
    retrieval_query: str


QUESTION_BANK: dict[str, tuple[BankQuestion, ...]] = {
    "invoice": (
        BankQuestion(
            "invoice_number",
            "What is the invoice number?",
            "text",
            "invoice number no invoice no rechnung nr nota",
        ),
        BankQuestion(
            "invoice_date",
            "What is the invoice date?",
            "date",
            "invoice date rechnungsdatum data de emissao",
        ),
        BankQuestion(
            "vendor",
            "Which company issued the invoice?",
            "text",
            "invoice issued by vendor supplier tax id ein vat reg ust-idnr cnpj",
        ),
        BankQuestion(
            "vendor_tax_id",
            "What is the vendor's tax ID?",
            "text",
            "tax id ein vat reg no ust-idnr cnpj",
        ),
        BankQuestion(
            "customer",
            "Who is the invoice addressed to?",
            "text",
            "bill to invoice to customer kunde tomador",
        ),
        BankQuestion(
            "subtotal",
            "What is the subtotal before tax?",
            "money",
            "subtotal net zwischensumme before tax",
        ),
        BankQuestion(
            "tax",
            "What is the tax amount?",
            "money",
            "tax amount sales tax vat mwst iss",
        ),
        BankQuestion(
            "total",
            "What is the total amount due?",
            "money",
            "total due amount due gesamtbetrag valor total",
        ),
        BankQuestion(
            "payment_method",
            "How was the invoice paid?",
            "text",
            "paid by payment method zahlung pagamento",
        ),
        BankQuestion(
            "payment_due_days",
            "Within how many days is payment due?",
            "integer",
            "payment is due within days of the invoice date terms",
        ),
    ),
    "contract": (
        BankQuestion(
            "provider",
            "Who is the Provider under the agreement?",
            "text",
            "agreement made between provider and client",
        ),
        BankQuestion(
            "client",
            "Who is the Client under the agreement?",
            "text",
            "agreement made between provider and client",
        ),
        BankQuestion(
            "effective_date",
            "What is the effective date of the agreement?",
            "date",
            "agreement made on effective date",
        ),
        BankQuestion(
            "term",
            "How long is the term of the agreement?",
            "integer",
            "term remain in force months",
        ),
        BankQuestion(
            "monthly_fee",
            "What is the monthly fee?",
            "money",
            "fees and payment monthly fee",
        ),
        BankQuestion(
            "payment_terms",
            "Within how many days must invoices be paid?",
            "integer",
            "invoices payable within days of receipt",
        ),
        BankQuestion(
            "notice_period",
            "How much notice is required to terminate the agreement for convenience?",
            "integer",
            "termination terminate for convenience written notice days",
        ),
        BankQuestion(
            "liability_cap",
            "What is the cap on total liability?",
            "money",
            "limitation of liability total liability shall not exceed aggregate",
        ),
        BankQuestion(
            "governing_law",
            "Which law governs the agreement?",
            "text",
            "governing law governed construed laws of",
        ),
    ),
}

DOC_TYPES = tuple(QUESTION_BANK)


def bank_questions(doc_type: str) -> tuple[BankQuestion, ...]:
    try:
        return QUESTION_BANK[doc_type]
    except KeyError:
        raise ValueError(
            f"no question bank for {doc_type!r}; available: {', '.join(DOC_TYPES)}"
        ) from None


def bank_question(doc_type: str, question_id: str) -> BankQuestion:
    for question in bank_questions(doc_type):
        if question.id == question_id:
            return question
    raise KeyError(f"{doc_type}:{question_id}")

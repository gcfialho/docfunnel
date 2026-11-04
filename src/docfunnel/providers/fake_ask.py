"""Ask mode for the offline ``fake`` provider: a rule-based reader of the excerpts it is sent.

**This is a harness test, not a model.** It recognises the questions in the bundled
question bank (and item questions) with keyword rules and answers them with regular
expressions written for the synthetic templates, reading **only the excerpts in the
prompt**, in the order given. It quotes the exact text its rule matched and cites the
excerpt it came from. Questions it does not recognise get the excerpt line that shares
the most words with the question, if it shares at least two.

That makes it useful for one thing: measuring what the pipeline around the model does.
If retrieval drops the chunk with the answer, the fake cannot answer, exactly like a
model that follows the "use only the excerpts" rule. The difference between ``full`` and
``retrieve`` accuracy with this provider is therefore a retrieval effect; a real model
also degrades with long or noisy context, which this provider does not simulate.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from docfunnel.ask.prompts import Excerpt
from docfunnel.retrieval.search import tokenize

_AMOUNT = r"(?:R\$\s?|US\$|[$£€]\s?)?\d{1,3}(?:[.,]\d{3})*[.,]\d{2}(?:\s?€)?"
_TITLES = r"(?:TAX INVOICE|INVOICE|RECHNUNG|NOTA FISCAL DE SERVIÇO)"


@dataclass(frozen=True)
class FoundAnswer:
    answer: str
    chunk_id: str
    quote: str


@dataclass(frozen=True)
class _Rule:
    """``pattern`` is searched in each excerpt; ``answer`` builds the answer from the match."""

    pattern: re.Pattern[str]
    answer: Callable[[re.Match[str]], str]


def _group(name: str = "value", suffix: str = "") -> Callable[[re.Match[str]], str]:
    def build(match: re.Match[str]) -> str:
        return " ".join(match[name].split()) + suffix

    return build


def _rule(pattern: str, answer: Callable[[re.Match[str]], str] | None = None) -> _Rule:
    return _Rule(re.compile(pattern, re.MULTILINE | re.IGNORECASE), answer or _group())


def _label_line(labels: str, value: str = r".+?") -> _Rule:
    return _rule(rf"^(?:{labels})\s*(?P<value>{value})\s*$")


def _amount_line(labels: str) -> _Rule:
    return _rule(rf"^(?:{labels})\b[^\n]*?(?P<value>{_AMOUNT})\s*$")


# Question intent (matched on the question) -> rule (matched on the excerpts); ``None``
# means an item question (:func:`_item_answer`). The first matching intent is used.
_INTENTS: tuple[tuple[re.Pattern[str], _Rule | None], ...] = tuple(
    (re.compile(q, re.IGNORECASE), r)
    for q, r in (
        (r"\bprovider\b", _rule(r"between\s+(?P<value>[^,]+?),\s[^()]*?\(Provider\)")),
        (r"\bclient\b", _rule(r"\(Provider\),\s+and\s+(?P<value>.+?)\s+\(Client\)")),
        (r"effective date", _rule(r"made on\s+(?P<value>.+?)\s+\(the\s+Effective\s+Date\)")),
        (r"\bterm\b", _rule(r"in\s+force\s+for\s+(?P<value>\d+\s+months)")),
        (r"monthly fee", _rule(rf"monthly\s+fee\s+of\s+(?P<value>{_AMOUNT})")),
        (r"invoices\b.*\bpaid", _rule(r"payable\s+within\s+(?P<value>\w+\s+days)")),
        (
            r"\bnotice\b",
            _rule(r"giving\s+(?P<value>\d+)\s+days'\s+written\s+notice", _group(suffix=" days")),
        ),
        (r"liabilit", _rule(rf"shall\s+not\s+exceed\s+(?P<value>{_AMOUNT})")),
        (r"\blaw\b|\bgovern", _rule(r"laws\s+of\s+(?P<value>[^.]+?)\.(?:\s|$)")),
        (r"\bline total\b|\bitem\b", None),
        (
            r"invoice (?:number|no)",
            _label_line(r"Invoice No:|Invoice number:|Rechnung Nr\.|Nota nº"),
        ),
        (
            r"invoice date",
            _label_line(r"Invoice Date:|Invoice date:|Rechnungsdatum:|Data de emissão:"),
        ),
        (r"tax id|vat reg|\bein\b|cnpj", _label_line(r"EIN:|VAT Reg No:|USt-IdNr\.:|CNPJ:")),
        (r"issued|vendor|supplier|seller", _rule(rf"^{_TITLES}\s*\n(?P<value>.+)$")),
        (
            r"addressed|bill(?:ed)? to|customer",
            _label_line(r"Bill to:|Invoice to:|Kunde:|Tomador:"),
        ),
        (r"subtotal|before tax", _amount_line(r"Subtotal|Net|Zwischensumme")),
        (r"\btax\b", _amount_line(r"Sales Tax|VAT|MwSt|ISS|Tax")),
        (r"\btotal\b|amount due", _amount_line(r"Total due|Amount due|Gesamtbetrag|Valor total")),
        (r"\bpaid\b|payment method", _label_line(r"Paid by:|Payment:|Zahlung:|Pagamento:")),
        (
            r"payment\b.*\bdue",
            _rule(r"Payment\s+is\s+due\s+within\s+(?P<value>\d+)\s+days", _group(suffix=" days")),
        ),
    )
)

_ITEM = re.compile(r"\bitem\s+['\"]?(?P<item>.+?#\w+)", re.IGNORECASE)


def _item_answer(question: str, excerpts: Sequence[Excerpt]) -> FoundAnswer | None:
    """Line total of an invoice item named in the question (its row may wrap in two lines)."""
    named = _ITEM.search(question)
    if named is None:
        return None
    item = named["item"].strip()
    pattern = re.compile(
        rf"{re.escape(item)}(?:[ \t]+|\s*\n)[^\n]*?(?P<value>{_AMOUNT})[ \t]*$", re.MULTILINE
    )
    for excerpt in excerpts:
        match = pattern.search(excerpt.text)
        if match:
            return FoundAnswer(match["value"], excerpt.chunk_id, match.group(0))
    return None


def _overlap_answer(question: str, excerpts: Sequence[Excerpt]) -> FoundAnswer | None:
    """Fallback for unknown questions: the line sharing the most terms (at least two)."""
    terms = set(tokenize(question))
    best: tuple[int, str, str] | None = None
    for excerpt in excerpts:
        for line in excerpt.text.splitlines():
            shared = len(terms & set(tokenize(line)))
            if shared >= 2 and (best is None or shared > best[0]):
                best = (shared, line.strip(), excerpt.chunk_id)
    if best is None:
        return None
    return FoundAnswer(best[1], best[2], best[1])


def answer_question(question: str, excerpts: Sequence[Excerpt]) -> FoundAnswer | None:
    """The first rule hit in excerpt order, or ``None`` (the excerpts lack the answer)."""
    for intent, rule in _INTENTS:
        if not intent.search(question):
            continue
        if rule is None:
            return _item_answer(question, excerpts)
        for excerpt in excerpts:
            match = rule.pattern.search(excerpt.text)
            if match:
                return FoundAnswer(rule.answer(match), excerpt.chunk_id, match.group(0).strip())
        return None
    return _overlap_answer(question, excerpts)

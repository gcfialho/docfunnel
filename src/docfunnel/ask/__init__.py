"""Ask mode: questions over one document, with retrieved context and verified citations."""

from docfunnel.ask.citations import locate_quote, verify_citations
from docfunnel.ask.questions import QUESTION_BANK, BankQuestion, bank_questions
from docfunnel.ask.schema import (
    AskAnswer,
    AskResult,
    CitationCheck,
    ContextInfo,
    ContextStrategy,
    Evidence,
)
from docfunnel.ask.service import CONTEXT_STRATEGIES, AskDocument, AskOptions, ask

__all__ = [
    "CONTEXT_STRATEGIES",
    "QUESTION_BANK",
    "AskAnswer",
    "AskDocument",
    "AskOptions",
    "AskResult",
    "BankQuestion",
    "CitationCheck",
    "ContextInfo",
    "ContextStrategy",
    "Evidence",
    "ask",
    "bank_questions",
    "locate_quote",
    "verify_citations",
]

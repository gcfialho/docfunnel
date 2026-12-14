"""Evaluation of ask mode on the synthetic PDF set: retrieval, answers, citations, cost.

For every question in ``qa.jsonl`` (:mod:`docfunnel.datasets.qa`):

* **Retrieval** (no LLM): is a gold chunk (a chunk on the gold page that overlaps the
  gold quote) in the top k? Reported as recall@k and MRR for each retriever, with the
  bank's ``retrieval_query`` and with the raw question, so the effect of the query
  expansion is visible.
* **Answers**, once with ``full`` context and once with ``retrieve``, on the same
  questions: exact match and token F1 against the printed answer (SQuAD-style
  normalization), and a *normalized* match that compares typed values (amounts, dates,
  counts; text by containment). Unanswerable questions score "not found" as correct and
  any answer as a hallucination.
* **Citations**: share of citations whose quote is really in the cited chunk, grounded
  answer rate (right answer *and* a valid citation), and page-citation accuracy.
* **Cost**: input/output tokens and latency per question as reported by the provider,
  the cost from the price table, and a *projected* cost at a reference model's list
  price (the fake provider is priced at $0; its token counts are ~4 chars/token
  estimates of the real prompts).

The headline is ``full`` vs ``retrieve``: tokens and cost saved against accuracy kept.

Text source: ``reference`` (default) builds each document from the reference text of
its pages, which isolates retrieval and answering from OCR errors and makes the run
deterministic across machines (the CI gate). ``parse`` runs the parse stage on the PDFs
first (text layer plus OCR), which measures the whole funnel.
"""

from __future__ import annotations

import datetime as dt
import re
import string
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from docfunnel import __version__
from docfunnel.ask import AskDocument, AskOptions, AskResult, ask, locate_quote
from docfunnel.datasets.pdfs import DocTruth, PageTruth, load_manifest, manifest_sha256
from docfunnel.datasets.qa import QAPair, load_qa, qa_sha256
from docfunnel.evals.formatting import fmt_pct
from docfunnel.evals.gate import (
    Check,
    CheckResult,
    Comparison,
    Direction,
    Status,
    evaluate_check,
)
from docfunnel.evals.parse.environment import hardware_info, package_versions
from docfunnel.evals.parse.models import Hardware
from docfunnel.evals.parse.scoring import page_kind as _page_kind
from docfunnel.evals.stats import percentile, safe_div
from docfunnel.extract.extractor import Extractor
from docfunnel.extract.normalize import parse_amount, parse_date
from docfunnel.extract.pricing import PriceTable
from docfunnel.parse import ParseOptions, parse_text
from docfunnel.parse.model import ParsedDocument
from docfunnel.parse.pipeline import PagePool, default_workers
from docfunnel.retrieval.chunking import DEFAULT_CHUNK_TOKENS, Chunk
from docfunnel.retrieval.embeddings import dense_available, load_embedder

TextSource = Literal["reference", "parse"]
STRATEGIES = ("full", "retrieve")
DEFAULT_KS = (1, 3, 5, 10)
DEFAULT_PRICE_AS = "claude-haiku-5-5"

# ---- answer matching -------------------------------------------------------------------

_ARTICLES = re.compile(r"\b(a|an|the)\b")
_PUNCT = str.maketrans("", "", string.punctuation + chr(0x2019) + chr(0xBA))
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "six": 6,
    "seven": 7,
    "twelve": 12,
    "fourteen": 14,
    "fifteen": 15,
    "thirty": 30,
    "forty-five": 45,
    "sixty": 60,
    "ninety": 90,
}


def normalize_answer(text: str) -> str:
    """SQuAD-style: fold case and accents, drop punctuation and articles, collapse spaces."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(_ARTICLES.sub(" ", folded.translate(_PUNCT)).split())


def token_f1(prediction: str, gold: str) -> float:
    pred, ref = normalize_answer(prediction).split(), normalize_answer(gold).split()
    common = sum((Counter(pred) & Counter(ref)).values())
    if not pred or not ref or not common:
        return float(pred == ref)
    precision, recall = common / len(pred), common / len(ref)
    return 2 * precision * recall / (precision + recall)


def _first_int(text: str) -> int | None:
    match = re.search(r"\d+", text)
    if match:
        return int(match.group(0))
    for word in normalize_answer(text).split():
        if word in _NUMBER_WORDS:
            return _NUMBER_WORDS[word]
    return None


def typed_match(prediction: str, pair: QAPair) -> bool:
    """Compare the value, not the spelling: amounts, dates, counts; text by containment."""
    value = pair.value
    try:
        if pair.answer_type == "money" and value is not None:
            return parse_amount(prediction) == Decimal(str(value))
        if pair.answer_type == "date" and value is not None:
            parsed = parse_date(prediction, dayfirst=pair.locale != "us")
            return parsed is not None and parsed.isoformat() == str(value)
    except ValueError:
        return False
    if pair.answer_type == "integer":
        return _first_int(prediction) == value
    gold = normalize_answer(str(value or pair.answer or ""))
    pred = normalize_answer(prediction)
    return (
        bool(gold)
        and bool(pred)
        and (gold in pred or (pred in gold and 2 * len(pred) >= len(gold)))
    )


# ---- report models -----------------------------------------------------------------------


class AskEvalMeta(BaseModel):
    run_name: str
    created_at: str
    package_version: str = __version__
    dataset: str
    dataset_sha256: str
    qa_sha256: str
    text_source: TextSource
    parser: str
    documents: int
    questions: int
    answerable: int
    provider: str
    model: str
    chunk_tokens: int
    chunks: int
    chunk_tokens_mean: float
    top_k: int
    retriever: str
    query: str
    price_as: str | None
    versions: dict[str, str]
    hardware: Hardware


class RetrievalStats(BaseModel):
    retriever: str
    query: str  # bank | question
    questions: int  # answerable questions whose gold evidence was located in the chunks
    recall_at: dict[str, float | None]
    mrr: float | None
    index_ms_mean: float | None
    search_ms_p50: float | None


class SliceStats(BaseModel):
    questions: int
    accuracy: float | None
    input_tokens_per_question: float


class StrategyStats(BaseModel):
    strategy: str
    questions: int
    answerable: int
    unanswerable: int
    exact_match: float | None
    normalized_accuracy: float | None  # over answerable questions
    token_f1: float | None
    not_found_accuracy: float | None  # unanswerable answered "not found"
    hallucination_rate: float | None  # unanswerable questions given an answer
    missed_rate: float | None  # answerable questions answered "not found"
    overall_accuracy: float | None  # answerable right + unanswerable not found
    gold_in_context: float | None
    citations: int
    citation_validity: float | None
    invalid_citations: int
    grounded_rate: float | None  # answerable: right answer with a valid citation
    page_citation_accuracy: float | None  # answered right: a valid citation on the gold page
    review_rate: float
    retrieval_fallbacks: int
    calls: int
    repair_calls: int
    context_tokens_mean: float
    input_tokens: int
    output_tokens: int
    input_tokens_per_question: float
    cost_usd: float | None
    projected_cost_usd: float | None
    projected_cost_per_1k_questions: float | None
    latency_ms_p50: float | None
    latency_ms_p95: float | None
    retrieval_ms_p50: float | None
    slices: dict[str, dict[str, SliceStats]] = Field(default_factory=dict)


class Headline(BaseModel):
    input_tokens_saved: float | None  # retrieve vs full, share of input tokens
    projected_cost_saved_per_1k_questions: float | None
    accuracy_full: float | None
    accuracy_retrieve: float | None
    accuracy_delta_pp: float | None
    accuracy_kept: float | None  # retrieve / full


class QuestionRecord(BaseModel):
    id: str
    strategy: str
    answer: str | None
    gold: str | None
    correct: bool
    exact: bool
    citations_valid: bool
    gold_in_context: bool | None
    context_chunks: int
    input_tokens: int
    review_reasons: list[str]


class AskEvalReport(BaseModel):
    meta: AskEvalMeta
    retrieval: dict[str, RetrievalStats]
    strategies: dict[str, StrategyStats]
    headline: Headline
    records: list[QuestionRecord]

    def gate_metrics(self) -> dict[str, float | None]:
        metrics: dict[str, float | None] = {}
        for stats in self.retrieval.values():
            if stats.query != "bank":
                continue
            for k, value in stats.recall_at.items():
                metrics[f"retrieval.{stats.retriever}.recall@{k}"] = value
        for name, s in self.strategies.items():
            metrics[f"{name}.normalized_accuracy"] = s.normalized_accuracy
            metrics[f"{name}.not_found_accuracy"] = s.not_found_accuracy
            metrics[f"{name}.hallucination_rate"] = s.hallucination_rate
            metrics[f"{name}.citation_validity"] = s.citation_validity
            metrics[f"{name}.grounded_rate"] = s.grounded_rate
            metrics[f"{name}.input_tokens_per_question"] = s.input_tokens_per_question
        metrics["headline.input_tokens_saved"] = self.headline.input_tokens_saved
        return metrics


# ---- scoring -------------------------------------------------------------------------------


def gold_chunks(pair: QAPair, document: ParsedDocument, chunks: Sequence[Chunk]) -> set[str]:
    """Chunks on the gold page that overlap the gold quote, located in the parsed text.

    On reference text the gold span applies directly; on parsed text (line breaks may
    differ, OCR may misread) the quote is searched in the parsed page first.
    """
    if pair.page is None or pair.quote is None or pair.page > len(document.pages):
        return set()
    page = document.pages[pair.page - 1]
    span: tuple[int, int] | None
    if (
        pair.char_span is not None
        and page.text[pair.char_span[0] : pair.char_span[1]] == pair.quote
    ):
        span = pair.char_span
    else:
        _, _, span = locate_quote(pair.quote, page.text)
    if span is None:
        return set()
    start, end = span
    return {
        c.id
        for c in chunks
        if c.page == pair.page and c.char_span[0] < end and start < c.char_span[1]
    }


@dataclass
class _Scored:
    pair: QAPair
    result: AskResult
    correct: bool
    exact: bool
    f1: float
    gold_in_context: bool | None
    projected_cost: float | None


def score_answer(
    pair: QAPair, result: AskResult, gold: set[str], prices: PriceTable, price_as: str | None
) -> _Scored:
    if pair.answerable:
        assert pair.answer is not None
        predicted = result.answer or ""
        exact = bool(result.answer) and normalize_answer(predicted) == normalize_answer(pair.answer)
        correct = bool(result.answer) and (exact or typed_match(predicted, pair))
        f1 = token_f1(predicted, pair.answer) if result.answer else 0.0
        in_context = bool(gold & set(result.context.chunk_ids)) if gold else None
    else:
        exact = correct = not result.found
        f1 = float(correct)
        in_context = None
    projected = None
    if price_as is not None:
        costs = [prices.cost(price_as, c.input_tokens, c.output_tokens) for c in result.calls]
        projected = sum(c for c in costs if c is not None) if None not in costs else None
    return _Scored(pair, result, correct, exact, f1, in_context, projected)


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _slice(scored: Sequence[_Scored]) -> SliceStats:
    return SliceStats(
        questions=len(scored),
        accuracy=_round(safe_div(sum(s.correct for s in scored), len(scored))),
        input_tokens_per_question=round(
            sum(s.result.usage.input_tokens for s in scored) / max(len(scored), 1), 1
        ),
    )


def aggregate(
    strategy: str,
    scored: Sequence[_Scored],
    pages: dict[str, int],
    gold_page_kind: dict[str, str] | None = None,
) -> StrategyStats:
    """Totals for one strategy; ``gold_page_kind`` maps a question id to the kind of its
    gold page (digital, scanned_light, scanned_heavy; unanswerable questions: none)."""
    answerable = [s for s in scored if s.pair.answerable]
    unanswerable = [s for s in scored if not s.pair.answerable]
    citations = [c for s in scored for c in s.result.citations]
    calls = [c for s in scored for c in s.result.calls]
    costs = [s.result.usage.cost_usd for s in scored]
    projected = [s.projected_cost for s in scored]
    latencies = [s.result.usage.latency_ms for s in scored]
    in_context = [s.gold_in_context for s in answerable if s.gold_in_context is not None]
    right = [s for s in answerable if s.correct]
    n = len(scored)
    input_tokens = sum(s.result.usage.input_tokens for s in scored)

    kinds = gold_page_kind or {}
    slices: dict[str, dict[str, SliceStats]] = {}
    for key, pick in (
        ("doc_type", lambda s: s.pair.doc_type),
        ("kind", lambda s: s.pair.kind),
        ("pages", lambda s: str(pages[s.pair.doc_id])),
        ("gold_page", lambda s: kinds.get(s.pair.id, "none")),
    ):
        groups: dict[str, list[_Scored]] = {}
        for item in scored:
            groups.setdefault(pick(item), []).append(item)
        slices[key] = {name: _slice(items) for name, items in sorted(groups.items())}

    total_projected = sum(p for p in projected if p is not None) if None not in projected else None
    return StrategyStats(
        strategy=strategy,
        questions=n,
        answerable=len(answerable),
        unanswerable=len(unanswerable),
        exact_match=_round(safe_div(sum(s.exact for s in answerable), len(answerable))),
        normalized_accuracy=_round(safe_div(len(right), len(answerable))),
        token_f1=_round(_mean([s.f1 for s in answerable])),
        not_found_accuracy=_round(
            safe_div(sum(s.correct for s in unanswerable), len(unanswerable))
        ),
        hallucination_rate=_round(
            safe_div(sum(not s.correct for s in unanswerable), len(unanswerable))
        ),
        missed_rate=_round(safe_div(sum(not s.result.found for s in answerable), len(answerable))),
        overall_accuracy=_round(safe_div(sum(s.correct for s in scored), n)),
        gold_in_context=_round(safe_div(sum(in_context), len(in_context))),
        citations=len(citations),
        citation_validity=_round(safe_div(sum(c.valid for c in citations), len(citations))),
        invalid_citations=sum(not c.valid for c in citations),
        grounded_rate=_round(
            safe_div(sum(any(c.valid for c in s.result.citations) for s in right), len(answerable))
        ),
        page_citation_accuracy=_round(
            safe_div(
                sum(
                    any(c.valid and c.page == s.pair.page for c in s.result.citations)
                    for s in right
                ),
                len(right),
            )
        ),
        review_rate=round(sum(s.result.needs_review for s in scored) / max(n, 1), 4),
        retrieval_fallbacks=sum(s.result.context.fallback is not None for s in scored),
        calls=len(calls),
        repair_calls=sum(c.purpose == "repair" for c in calls),
        context_tokens_mean=round(
            sum(s.result.context.context_tokens for s in scored) / max(n, 1), 1
        ),
        input_tokens=input_tokens,
        output_tokens=sum(s.result.usage.output_tokens for s in scored),
        input_tokens_per_question=round(input_tokens / max(n, 1), 1),
        cost_usd=_round(sum(c for c in costs if c is not None), 8) if None not in costs else None,
        projected_cost_usd=_round(total_projected, 8),
        projected_cost_per_1k_questions=_round(
            None if total_projected is None else total_projected / max(n, 1) * 1000, 6
        ),
        latency_ms_p50=_round(percentile(latencies, 50), 3),
        latency_ms_p95=_round(percentile(latencies, 95), 3),
        retrieval_ms_p50=_round(percentile([s.result.context.retrieval_ms for s in scored], 50), 3),
        slices=slices,
    )


def headline(full: StrategyStats | None, retrieve: StrategyStats | None) -> Headline:
    if full is None or retrieve is None:
        return Headline(
            input_tokens_saved=None,
            projected_cost_saved_per_1k_questions=None,
            accuracy_full=full.overall_accuracy if full else None,
            accuracy_retrieve=retrieve.overall_accuracy if retrieve else None,
            accuracy_delta_pp=None,
            accuracy_kept=None,
        )
    saved_cost = None
    if (
        full.projected_cost_per_1k_questions is not None
        and retrieve.projected_cost_per_1k_questions is not None
    ):
        saved_cost = full.projected_cost_per_1k_questions - retrieve.projected_cost_per_1k_questions
    a_full, a_retrieve = full.overall_accuracy, retrieve.overall_accuracy
    return Headline(
        input_tokens_saved=_round(
            1 - retrieve.input_tokens / full.input_tokens if full.input_tokens else None
        ),
        projected_cost_saved_per_1k_questions=_round(saved_cost, 6),
        accuracy_full=a_full,
        accuracy_retrieve=a_retrieve,
        accuracy_delta_pp=(
            round((a_retrieve - a_full) * 100, 2)
            if a_full is not None and a_retrieve is not None
            else None
        ),
        accuracy_kept=_round(safe_div(a_retrieve or 0.0, a_full or 0.0)),
    )


# ---- running ------------------------------------------------------------------------------


def page_kind(page: PageTruth) -> str:
    return _page_kind(page.scanned, page.noise)


@dataclass
class AskEvalConfig:
    dataset: Path
    text_source: TextSource = "reference"
    ocr_engine: str = "auto"
    parse_workers: int | None = None
    retriever: str = "bm25"
    query: Literal["bank", "question"] = "bank"  # what the retrieve strategy searches with
    recall_retrievers: Sequence[str] = ("bm25", "dense", "hybrid")
    top_k: int = 5
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS
    ks: Sequence[int] = DEFAULT_KS
    strategies: Sequence[str] = STRATEGIES
    price_as: str | None = DEFAULT_PRICE_AS
    run_name: str | None = None
    limit: int | None = None
    workers: int = 1


def build_documents(truths: Sequence[DocTruth], config: AskEvalConfig) -> dict[str, ParsedDocument]:
    if config.text_source == "reference":
        return {t.id: parse_text([p.text for p in t.pages], doc_id=t.id) for t in truths}
    options = ParseOptions(ocr_engine=config.ocr_engine)
    paths = [config.dataset / t.file for t in truths]
    with PagePool(options, config.parse_workers or default_workers()) as pool:
        docs = pool.parse(paths, [t.id for t in truths])
    return {d.doc_id: d for d in docs}


def _retrieval_stats(
    name: str,
    query_kind: str,
    pairs: Sequence[QAPair],
    prepared: dict[str, AskDocument],
    golds: dict[str, set[str]],
    ks: Sequence[int],
) -> RetrievalStats:
    hits = dict.fromkeys(ks, 0)
    reciprocal: list[float] = []
    search_ms: list[float] = []
    depth = max(max(ks), 50)
    for pair in pairs:
        gold = golds[pair.id]
        if not gold:
            continue
        query = pair.retrieval_query if query_kind == "bank" else pair.question
        started = time.perf_counter()
        ranking = prepared[pair.doc_id].retriever(name).search(query, depth)
        search_ms.append((time.perf_counter() - started) * 1000)
        rank = next((h.rank for h in ranking if h.chunk.id in gold), None)
        reciprocal.append(1 / rank if rank else 0.0)
        for k in ks:
            hits[k] += rank is not None and rank <= k
    n = len(reciprocal)
    index_ms = [d.index_ms[name] for d in prepared.values() if name in d.index_ms]
    return RetrievalStats(
        retriever=name,
        query=query_kind,
        questions=n,
        recall_at={str(k): _round(safe_div(hits[k], n)) for k in ks},
        mrr=_round(_mean(reciprocal)),
        index_ms_mean=_round(_mean(index_ms), 3),
        search_ms_p50=_round(percentile(search_ms, 50), 3),
    )


def run_ask_eval(
    config: AskEvalConfig,
    extractor: Extractor,
    *,
    provider: str,
    model: str,
    prices: PriceTable | None = None,
    on_result: Callable[[], None] | None = None,
) -> AskEvalReport:
    prices = prices or PriceTable.load()
    truths = load_manifest(config.dataset)
    pairs = load_qa(config.dataset)
    if config.limit is not None:
        keep = {t.id for t in truths[: config.limit]}
        truths = [t for t in truths if t.id in keep]
        pairs = [p for p in pairs if p.doc_id in keep]
    documents = build_documents(truths, config)
    retrievers = [config.retriever] if config.retriever not in config.recall_retrievers else []
    retrievers += list(config.recall_retrievers)
    embedder = (
        load_embedder() if any(r != "bm25" for r in retrievers) and dense_available() else None
    )
    retrievers = [r for r in dict.fromkeys(retrievers) if r == "bm25" or embedder is not None]
    if config.retriever not in retrievers:
        raise ValueError(f"retriever {config.retriever!r} needs the 'retrieve' extra and its model")
    prepared = {
        doc_id: AskDocument(doc, chunk_tokens=config.chunk_tokens, embedder=embedder)
        for doc_id, doc in documents.items()
    }
    for doc in prepared.values():  # build indexes up front (timed, and thread-safe later)
        for name in retrievers:
            doc.retriever(name)
    golds = {p.id: gold_chunks(p, documents[p.doc_id], prepared[p.doc_id].chunks) for p in pairs}
    answerable = [p for p in pairs if p.answerable]

    retrieval: dict[str, RetrievalStats] = {}
    for name in retrievers:
        for query_kind in ("bank", "question"):
            retrieval[f"{name}/{query_kind}"] = _retrieval_stats(
                name, query_kind, answerable, prepared, golds, config.ks
            )

    pages = {t.id: len(t.pages) for t in truths}
    by_doc = {t.id: t for t in truths}
    gold_page_kind = {
        p.id: page_kind(by_doc[p.doc_id].pages[p.page - 1]) for p in pairs if p.page is not None
    }
    strategies: dict[str, StrategyStats] = {}
    records: list[QuestionRecord] = []
    for strategy in config.strategies:
        options = AskOptions(
            context=strategy,  # type: ignore[arg-type]
            retriever=config.retriever,  # type: ignore[arg-type]
            top_k=config.top_k,
            chunk_tokens=config.chunk_tokens,
        )

        def work(pair: QAPair, options: AskOptions = options) -> _Scored:
            result = ask(
                prepared[pair.doc_id],
                pair.question,
                extractor,
                options,
                retrieval_query=pair.retrieval_query if config.query == "bank" else None,
            )
            if on_result is not None:
                on_result()
            return score_answer(pair, result, golds[pair.id], prices, config.price_as)

        if config.workers > 1:
            with ThreadPoolExecutor(max_workers=config.workers) as pool:
                scored = list(pool.map(work, pairs))
        else:
            scored = [work(pair) for pair in pairs]
        strategies[strategy] = aggregate(strategy, scored, pages, gold_page_kind)
        records += [
            QuestionRecord(
                id=s.pair.id,
                strategy=strategy,
                answer=s.result.answer,
                gold=s.pair.answer,
                correct=s.correct,
                exact=s.exact,
                citations_valid=s.result.citations_valid,
                gold_in_context=s.gold_in_context,
                context_chunks=len(s.result.context.chunk_ids),
                input_tokens=s.result.usage.input_tokens,
                review_reasons=s.result.review_reasons,
            )
            for s in scored
        ]

    chunks = [c for d in prepared.values() for c in d.chunks]
    parsers = sorted({d.parser for d in documents.values()})
    meta = AskEvalMeta(
        run_name=config.run_name or f"{provider}:{model} {config.text_source}",
        created_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        dataset=config.dataset.as_posix(),
        dataset_sha256=manifest_sha256(config.dataset),
        qa_sha256=qa_sha256(pairs),
        text_source=config.text_source,
        parser="reference text" if config.text_source == "reference" else " | ".join(parsers),
        documents=len(truths),
        questions=len(pairs),
        answerable=len(answerable),
        provider=provider,
        model=model,
        chunk_tokens=config.chunk_tokens,
        chunks=len(chunks),
        chunk_tokens_mean=round(sum(c.tokens for c in chunks) / max(len(chunks), 1), 1),
        top_k=config.top_k,
        retriever=config.retriever,
        query=config.query,
        price_as=config.price_as,
        versions=package_versions() | _retrieval_versions(),
        hardware=hardware_info(),
    )
    return AskEvalReport(
        meta=meta,
        retrieval=retrieval,
        strategies=strategies,
        headline=headline(strategies.get("full"), strategies.get("retrieve")),
        records=records,
    )


def _retrieval_versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return {"model2vec": version("model2vec")}
    except PackageNotFoundError:
        return {}


# ---- reporting --------------------------------------------------------------------------


def _tokens(value: float) -> str:
    return f"{value:,.0f}"


def _usd(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.4f}"


def summary_rows(report: AskEvalReport) -> list[tuple[str, str]]:
    m = report.meta
    rows = [
        ("Questions", f"{m.questions} ({m.answerable} answerable) over {m.documents} documents"),
        ("Provider", f"{m.provider}:{m.model}  (text: {m.parser})"),
        ("Chunks", f"{m.chunks} (budget {m.chunk_tokens}, mean {m.chunk_tokens_mean} tokens)"),
    ]
    for stats in report.retrieval.values():
        recall = " ".join(f"@{k} {fmt_pct(v)}" for k, v in stats.recall_at.items())
        rows.append((f"Recall {stats.retriever} ({stats.query} query)", recall))
    for name, s in report.strategies.items():
        rows.append(
            (
                f"{name}: accuracy / citations valid",
                f"{fmt_pct(s.overall_accuracy)} / {fmt_pct(s.citation_validity)}",
            )
        )
        rows.append(
            (
                f"{name}: input tokens per question",
                f"{_tokens(s.input_tokens_per_question)} "
                f"(projected {_usd(s.projected_cost_per_1k_questions)} / 1k q)",
            )
        )
    h = report.headline
    if h.input_tokens_saved is not None:
        rows.append(
            (
                "retrieve vs full",
                f"{fmt_pct(h.input_tokens_saved)} fewer input tokens, accuracy "
                f"{h.accuracy_delta_pp:+.1f} pp",
            )
        )
    return rows


def render_ask_markdown(report: AskEvalReport) -> str:
    m = report.meta
    lines = [
        f"# Ask eval: `{m.run_name}`",
        "",
        f"- Created: {m.created_at}; docfunnel {m.package_version}",
        f"- Dataset: `{m.dataset}` (manifest sha256 `{m.dataset_sha256[:12]}`, "
        f"QA sha256 `{m.qa_sha256[:12]}`)",
        f"- {m.questions} questions ({m.answerable} answerable) over {m.documents} documents; "
        f"text from: {m.parser}",
        f"- Provider `{m.provider}:{m.model}`; chunks: {m.chunks}, budget {m.chunk_tokens}, "
        f"mean {m.chunk_tokens_mean} tokens; retrieve = `{m.retriever}` top {m.top_k}, "
        f"searching with the {'bank retrieval query' if m.query == 'bank' else 'question'}",
        f"- Projected cost at the list price of `{m.price_as}` (token estimates x price; "
        "not a bill)"
        if m.price_as
        else "- No projected cost",
        f"- Hardware: {m.hardware.cpu}, {m.hardware.logical_cores} cores, {m.hardware.os}, "
        f"Python {m.hardware.python}",
        "",
    ]
    if m.provider == "fake":
        lines += [
            "> **Fake provider.** Answers come from a rule-based reader of the excerpts "
            "(`docfunnel.providers.fake_ask`), with injected faults. The numbers measure the "
            "harness (retrieval, context size, citation checks), not any LLM.",
            "",
        ]
    h = report.headline
    full, retrieve = report.strategies.get("full"), report.strategies.get("retrieve")
    if full and retrieve:
        lines += [
            "## Full vs retrieve",
            "",
            "| | full | retrieve | change |",
            "| --- | ---: | ---: | ---: |",
            f"| Input tokens per question | {_tokens(full.input_tokens_per_question)} "
            f"| {_tokens(retrieve.input_tokens_per_question)} "
            f"| {fmt_pct(-(h.input_tokens_saved or 0))} |",
            f"| Projected cost per 1k questions | {_usd(full.projected_cost_per_1k_questions)} "
            f"| {_usd(retrieve.projected_cost_per_1k_questions)} | "
            f"{_usd(-(h.projected_cost_saved_per_1k_questions or 0))} |",
            f"| Accuracy (all questions) | {fmt_pct(full.overall_accuracy)} "
            f"| {fmt_pct(retrieve.overall_accuracy)} | {h.accuracy_delta_pp:+.1f} pp |",
            "",
        ]
    lines += [
        "## Retrieval",
        "",
        "Gold chunk = a chunk on the gold page that overlaps the gold quote.",
        "",
        "| Retriever | Query | Questions | "
        + " | ".join(f"Recall@{k}" for k in next(iter(report.retrieval.values())).recall_at)
        + " | MRR | Index ms (mean/doc) | Search ms (p50) |",
        "| --- | --- | ---: | "
        + " | ".join("---:" for _ in next(iter(report.retrieval.values())).recall_at)
        + " | ---: | ---: | ---: |",
    ]
    for s in report.retrieval.values():
        lines.append(
            f"| {s.retriever} | {s.query} | {s.questions} | "
            + " | ".join(fmt_pct(v) for v in s.recall_at.values())
            + f" | {'n/a' if s.mrr is None else s.mrr} | {s.index_ms_mean} | {s.search_ms_p50} |"
        )
    lines += ["", "## Answers", ""]
    names = list(report.strategies)
    rows: list[tuple[str, Callable[[StrategyStats], str]]] = [
        ("Questions (answerable / not)", lambda s: f"{s.answerable} / {s.unanswerable}"),
        ("Exact match (answerable)", lambda s: fmt_pct(s.exact_match)),
        ("Normalized match (answerable)", lambda s: fmt_pct(s.normalized_accuracy)),
        ("Token F1 (answerable)", lambda s: fmt_pct(s.token_f1)),
        ("Answered 'not found' (answerable)", lambda s: fmt_pct(s.missed_rate)),
        ("Not found correctly (unanswerable)", lambda s: fmt_pct(s.not_found_accuracy)),
        ("Hallucination (unanswerable)", lambda s: fmt_pct(s.hallucination_rate)),
        ("Overall accuracy", lambda s: fmt_pct(s.overall_accuracy)),
        ("Gold chunk in context", lambda s: fmt_pct(s.gold_in_context)),
        (
            "Citation validity",
            lambda s: (
                f"{fmt_pct(s.citation_validity)} ({s.invalid_citations} invalid of {s.citations})"
            ),
        ),
        ("Grounded answers", lambda s: fmt_pct(s.grounded_rate)),
        ("Page-citation accuracy", lambda s: fmt_pct(s.page_citation_accuracy)),
        ("Flagged for review", lambda s: fmt_pct(s.review_rate)),
        ("Retrieval fell back to full (no hits)", lambda s: str(s.retrieval_fallbacks)),
        ("Calls (repairs)", lambda s: f"{s.calls} ({s.repair_calls})"),
        ("Context tokens per question (estimate)", lambda s: _tokens(s.context_tokens_mean)),
        (
            "Input / output tokens",
            lambda s: f"{_tokens(s.input_tokens)} / {_tokens(s.output_tokens)}",
        ),
        ("Cost (price table)", lambda s: _usd(s.cost_usd)),
        ("Projected cost per 1k questions", lambda s: _usd(s.projected_cost_per_1k_questions)),
        ("Latency p50 / p95", lambda s: f"{s.latency_ms_p50} / {s.latency_ms_p95} ms"),
        ("Retrieval p50", lambda s: f"{s.retrieval_ms_p50} ms"),
    ]
    lines += [
        "| Metric | " + " | ".join(names) + " |",
        "| --- | " + " | ".join("---:" for _ in names) + " |",
    ]
    for label, fn in rows:
        lines.append(f"| {label} | " + " | ".join(fn(report.strategies[n]) for n in names) + " |")
    for key, title in (
        ("doc_type", "document type"),
        ("kind", "question kind"),
        ("pages", "pages per document"),
        ("gold_page", "gold page (none: unanswerable)"),
    ):
        lines += [
            "",
            f"### By {title}",
            "",
            "| "
            + title.capitalize()
            + " | "
            + " | ".join(f"{n} accuracy | {n} tokens/q" for n in names)
            + " |",
            "| --- | " + " | ".join("---: | ---:" for _ in names) + " |",
        ]
        groups = list(report.strategies[names[0]].slices.get(key, {}))
        for group in groups:
            cells = []
            for n in names:
                sl = report.strategies[n].slices[key][group]
                cells.append(
                    f"{fmt_pct(sl.accuracy)} (n={sl.questions}) "
                    f"| {_tokens(sl.input_tokens_per_question)}"
                )
            lines.append(f"| {group} | " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)


def write_ask_report(report: AskEvalReport, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out_dir / "report.json", out_dir / "report.md"
    json_path.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_ask_markdown(report), encoding="utf-8")
    return json_path, md_path


def load_ask_report(path: Path) -> AskEvalReport:
    return AskEvalReport.model_validate_json(path.read_text(encoding="utf-8"))


# ---- regression gate --------------------------------------------------------------------


@dataclass(frozen=True)
class AskThresholds:
    max_recall_drop: float | None = 0.02
    max_accuracy_drop: float | None = 0.01
    max_citation_validity_drop: float | None = 0.01
    max_grounded_drop: float | None = 0.01
    max_hallucination_increase: float | None = 0.01
    max_token_increase: float | None = 0.10  # relative, input tokens per question
    max_savings_drop: float | None = 0.02

    def check_for(self, metric: str) -> Check | None:
        higher, lower = Direction.HIGHER_IS_BETTER, Direction.LOWER_IS_BETTER
        if metric.startswith("retrieval."):
            return Check(metric, higher, self.max_recall_drop)
        if metric.endswith(("normalized_accuracy", "not_found_accuracy")):
            return Check(metric, higher, self.max_accuracy_drop)
        if metric.endswith("citation_validity"):
            return Check(metric, higher, self.max_citation_validity_drop)
        if metric.endswith("grounded_rate"):
            return Check(metric, higher, self.max_grounded_drop)
        if metric.endswith("hallucination_rate"):
            return Check(metric, lower, self.max_hallucination_increase)
        if metric.endswith("input_tokens_per_question"):
            return Check(metric, lower, self.max_token_increase, relative=True)
        if metric == "headline.input_tokens_saved":
            return Check(metric, higher, self.max_savings_drop)
        return None


@dataclass(frozen=True)
class AskComparison(Comparison):
    qa_matches: bool = True

    @property
    def passed(self) -> bool:
        return super().passed and self.qa_matches


def compare_ask_reports(
    baseline: AskEvalReport, candidate: AskEvalReport, thresholds: AskThresholds | None = None
) -> AskComparison:
    thresholds = thresholds or AskThresholds()
    before, after = baseline.gate_metrics(), candidate.gate_metrics()
    results = []
    for metric, old in before.items():
        check = thresholds.check_for(metric)
        if check is None:
            continue
        if metric not in after:  # e.g. dense retrieval not installed in the candidate run
            results.append(CheckResult(check, old, None, Status.SKIPPED))
            continue
        new = after[metric]
        results.append(CheckResult(check, old, new, evaluate_check(check, old, new)))
    return AskComparison(
        results=results,
        dataset_matches=baseline.meta.dataset_sha256 == candidate.meta.dataset_sha256,
        qa_matches=baseline.meta.qa_sha256 == candidate.meta.qa_sha256,
    )


def render_ask_comparison(
    comparison: AskComparison, baseline: AskEvalReport, candidate: AskEvalReport
) -> str:
    lines = [
        f"# Ask regression check: `{candidate.meta.run_name}` vs baseline "
        f"`{baseline.meta.run_name}`",
        "",
    ]
    if not comparison.dataset_matches or not comparison.qa_matches:
        lines += ["> **Dataset mismatch**: the runs used different documents or questions.", ""]
    lines += [
        "| Metric | Baseline | Candidate | Delta | Tolerance | Status |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in comparison.results:
        metric = r.check.metric
        tokens = metric.endswith("input_tokens_per_question")

        def show(value: float | None, tokens: bool = tokens) -> str:
            if value is None:
                return "n/a"
            return f"{value:,.1f}" if tokens else fmt_pct(value)

        if r.delta is None:
            delta = "n/a"
        else:
            delta = f"{r.delta:+,.1f}" if tokens else f"{r.delta * 100:+.1f} pp"
        if r.check.tolerance is None:
            tolerance = "off"
        elif r.check.relative:
            tolerance = f"{r.check.tolerance * 100:.0f}% rel"
        else:
            tolerance = f"{r.check.tolerance * 100:.1f} pp"
        lines.append(
            f"| `{metric}` | {show(r.baseline)} | {show(r.candidate)} | {delta} | {tolerance} "
            f"| {r.status.value} |"
        )
    lines += ["", f"**Result: {'PASS' if comparison.passed else 'FAIL'}**", ""]
    return "\n".join(lines)

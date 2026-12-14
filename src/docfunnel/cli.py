"""``docfunnel`` command line: parse, extract, ask, evaluate, generate datasets, serve.

Commands are grouped in the help output the same way the package is laid out:
pipeline stages first, then their evaluations and regression gates, then the
dataset generators and the servers.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from docfunnel.ask.schema import AskResult
from docfunnel.config import Settings, build_extractor, parse_target
from docfunnel.datasets.pdfs import DEFAULT_PDF_DIR, MANIFEST_NAME
from docfunnel.evals.extract.compare import Thresholds, compare_reports, render_comparison
from docfunnel.evals.extract.dataset import DEFAULT_DATASET, file_sha256, load_dataset
from docfunnel.evals.extract.report import load_report, summary_rows, write_report
from docfunnel.evals.extract.runner import run_eval
from docfunnel.evals.parse.compare import ParseThresholds
from docfunnel.extract.extractor import ModelTarget
from docfunnel.library import extract_document
from docfunnel.loaders import UnsupportedDocumentError
from docfunnel.providers.base import ProviderNotConfiguredError
from docfunnel.providers.replay import RecordingProvider
from docfunnel.retrieval.chunking import DEFAULT_CHUNK_TOKENS

app = typer.Typer(
    help=(
        "CPU-first document pipeline: parse PDFs and scans page by page (OCR only where "
        "needed), extract validated JSON or answer questions with an LLM, and evaluate "
        "every stage."
    ),
    no_args_is_help=True,
    add_completion=False,
)

PIPELINE = "Pipeline"
EVALUATE = "Evaluate & gate"
DATASETS = "Datasets"
SERVE = "Serve"

ProviderOpt = Annotated[
    str | None,
    typer.Option(
        "--provider",
        "-p",
        help="fake | openai | anthropic | gemini | ollama | replay [env: DOCFUNNEL_PROVIDER]",
    ),
]
ModelOpt = Annotated[
    str | None, typer.Option("--model", "-m", help="Model name [env: DOCFUNNEL_MODEL]")
]
FallbackOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--fallback",
        "-f",
        help="Fallback target 'provider:model' (repeatable) [env: DOCFUNNEL_FALLBACK]",
    ),
]
CassetteOpt = Annotated[
    Path | None,
    typer.Option(
        "--cassette", help="Cassette file for the replay provider [env: DOCFUNNEL_CASSETTE]"
    ),
]


def _settings(
    provider: str | None, model: str | None, fallback: list[str] | None, cassette: Path | None
) -> Settings:
    settings = Settings.from_env()
    if provider and provider != settings.provider:
        # Switching provider resets the model to that provider's default.
        settings = replace(settings, provider=provider, model=None)
    settings = settings.with_overrides(model=model, cassette=cassette)
    if fallback is not None:
        settings = settings.with_overrides(fallbacks=tuple(parse_target(f) for f in fallback))
    return settings


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _print_summary(rows: list[tuple[str, str]], written: tuple[Path, Path]) -> None:
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        typer.echo(f"{name:<{width}}  {value}")
    typer.echo(f"\nWrote {written[0]} and {written[1]}")


def _emit_markdown(markdown: str, out: Path | None) -> None:
    typer.echo(markdown)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")


@app.callback()
def _main(
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Log retries, fallbacks and progress")
    ] = False,
) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


OcrEngineOpt = Annotated[
    str, typer.Option("--ocr-engine", help="auto | none | rapidocr | tesseract")
]


@app.command(rich_help_panel=PIPELINE)
def parse(
    source: Annotated[str, typer.Argument(help="File path or http(s) URL (pdf/image/txt)")],
    ocr_engine: OcrEngineOpt = "auto",
    dpi: Annotated[int, typer.Option(help="Render resolution for OCR")] = 200,
    force_ocr: Annotated[
        bool, typer.Option(help="OCR every page, ignoring the text layer")
    ] = False,
    output: Annotated[
        str, typer.Option("--format", help="summary | text | json | markdown")
    ] = "summary",
) -> None:
    """Parse one document into pages and blocks (no LLM call)."""
    from docfunnel.library import parse_document
    from docfunnel.parse import ParseOptions, to_markdown
    from docfunnel.parse.ocr import OcrUnavailableError

    if output not in {"summary", "text", "json", "markdown"}:
        raise _fail("--format must be summary, text, json or markdown")
    try:
        options = ParseOptions(ocr_engine=ocr_engine, dpi=dpi, force_ocr=force_ocr)
        fetch = Settings.from_env().fetch_policy(confine_to_input_dir=False)
        document = parse_document(source, options=options, fetch=fetch)
    except (OSError, UnsupportedDocumentError, OcrUnavailableError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    if output == "json":
        typer.echo(document.model_dump_json(indent=2))
        return
    if output == "text":
        typer.echo(document.text)
        return
    if output == "markdown":
        typer.echo(to_markdown(document), nl=False)
        return
    typer.echo(f"{document.doc_id}: {len(document.pages)} page(s), parser {document.parser}")
    for page in document.pages:
        total = page.timings_ms.get("total", 0.0)
        line = (
            f"  p{page.number}: {page.route:<26} source={page.source:<10} "
            f"blocks={len(page.blocks):<4} chars={len(page.text):<6} {total:8.1f} ms"
        )
        typer.echo(line + (f"  error: {page.error}" if page.error else ""))


@app.command(rich_help_panel=PIPELINE)
def extract(
    source: Annotated[
        str, typer.Argument(help="File path, http(s) URL (txt/pdf/image) or '-' for stdin")
    ],
    provider: ProviderOpt = None,
    model: ModelOpt = None,
    fallback: FallbackOpt = None,
    cassette: CassetteOpt = None,
    route: Annotated[
        str | None,
        typer.Option(
            help="What the model is sent: text | hybrid | hybrid-ocr | native "
            "[env: DOCFUNNEL_ROUTE; default: text]"
        ),
    ] = None,
    include_calls: Annotated[bool, typer.Option(help="Include per-call accounting")] = True,
    fail_on_review: Annotated[
        bool, typer.Option(help="Exit with code 3 when the result needs human review")
    ] = False,
) -> None:
    """Extract one document and print the result as JSON."""
    try:
        settings = _settings(provider, model, fallback, cassette)
        extractor = build_extractor(settings)
        if source == "-":
            result = extract_document(text=sys.stdin.read(), extractor=extractor)
        else:
            fetch = settings.fetch_policy(confine_to_input_dir=False)
            result = extract_document(
                source, extractor=extractor, fetch=fetch, route=route or settings.route
            )
    except (OSError, UnsupportedDocumentError, ProviderNotConfiguredError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    exclude = None if include_calls else {"calls"}
    typer.echo(result.model_dump_json(indent=2, exclude=exclude))
    if fail_on_review and result.needs_review:
        raise typer.Exit(3)


@app.command("eval-parse", rich_help_panel=EVALUATE)
def eval_parse(
    data: Annotated[Path, typer.Option(help="Directory from generate-pdfs")] = DEFAULT_PDF_DIR,
    out: Annotated[Path, typer.Option(help="Output directory for report.json/report.md")] = Path(
        "reports/parse-latest"
    ),
    ocr_engine: Annotated[
        list[str] | None,
        typer.Option("--ocr-engine", help="auto | none | rapidocr | tesseract (repeatable)"),
    ] = None,
    workers: Annotated[int | None, typer.Option(help="Worker processes (default: CPUs)")] = None,
    ocr_threads: Annotated[int, typer.Option(help="ONNX Runtime threads per worker")] = 1,
    dpi: Annotated[int, typer.Option(help="Render resolution for OCR")] = 200,
    run_name: Annotated[str | None, typer.Option(help="Name shown in reports")] = None,
) -> None:
    """Evaluate the parse stage: OCR routing, CER/WER, field recall and throughput."""
    from docfunnel.evals.parse import (
        ParseEvalConfig,
        run_parse_eval,
        summary_rows,
        write_parse_report,
    )

    if not (data / MANIFEST_NAME).is_file():
        raise _fail(f"{data}/{MANIFEST_NAME} not found; run 'docfunnel generate-pdfs' first")
    config = ParseEvalConfig(
        dataset=data,
        engines=ocr_engine or ["auto"],
        workers=workers,
        ocr_threads=ocr_threads,
        dpi=dpi,
        run_name=run_name,
    )
    try:
        report = run_parse_eval(config)
    except (ImportError, ValueError, RuntimeError) as exc:
        raise _fail(str(exc)) from exc
    _print_summary(summary_rows(report), write_parse_report(report, out))


@app.command("compare-parse", rich_help_panel=EVALUATE)
def compare_parse(
    baseline: Annotated[Path, typer.Argument(help="Baseline parse report.json")],
    candidate: Annotated[Path, typer.Argument(help="Candidate parse report.json")],
    max_routing_drop: float | None = ParseThresholds.max_routing_drop,
    max_digital_cer_increase: float | None = ParseThresholds.max_digital_cer_increase,
    max_scanned_cer_increase: float | None = ParseThresholds.max_scanned_cer_increase,
    max_field_recall_drop: float | None = ParseThresholds.max_field_recall_drop,
    min_speedup_vs_pypdf: Annotated[
        float | None, typer.Option(help="pypdfium2 vs pypdf in the candidate run; 0 disables")
    ] = ParseThresholds.min_speedup_vs_pypdf,
    out: Annotated[Path | None, typer.Option(help="Also write the comparison as Markdown")] = None,
) -> None:
    """Compare two parse eval runs; exit 1 on a quality regression."""
    from docfunnel.evals.parse import (
        compare_parse_reports,
        load_parse_report,
        render_parse_comparison,
    )

    try:
        base, cand = load_parse_report(baseline), load_parse_report(candidate)
    except (OSError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    thresholds = ParseThresholds(
        max_routing_drop=max_routing_drop,
        max_digital_cer_increase=max_digital_cer_increase,
        max_scanned_cer_increase=max_scanned_cer_increase,
        max_field_recall_drop=max_field_recall_drop,
        min_speedup_vs_pypdf=min_speedup_vs_pypdf or None,
    )
    comparison = compare_parse_reports(base, cand, thresholds)
    markdown = render_parse_comparison(comparison, base, cand)
    _emit_markdown(markdown, out)
    if not comparison.passed:
        raise typer.Exit(1)


@app.command("eval", rich_help_panel=EVALUATE)
def eval_command(
    dataset: Annotated[Path, typer.Option(help="Labelled JSONL dataset")] = DEFAULT_DATASET,
    out: Annotated[Path, typer.Option(help="Output directory for report.json/report.md")] = Path(
        "reports/latest"
    ),
    provider: ProviderOpt = None,
    model: ModelOpt = None,
    fallback: FallbackOpt = None,
    cassette: CassetteOpt = None,
    record: Annotated[
        Path | None,
        typer.Option(help="Record every response of the primary model to this cassette"),
    ] = None,
    limit: Annotated[int | None, typer.Option(help="Only evaluate the first N documents")] = None,
    workers: Annotated[int, typer.Option(help="Concurrent documents")] = 1,
    run_name: Annotated[str | None, typer.Option(help="Name shown in reports")] = None,
) -> None:
    """Run extraction over a labelled dataset and write JSON + Markdown reports."""
    try:
        settings = _settings(provider, model, fallback, cassette)
        extractor = build_extractor(settings)
        documents = load_dataset(dataset, limit=limit)
    except (OSError, ProviderNotConfiguredError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    if record is not None:
        primary = extractor.targets[0]
        extractor.targets[0] = ModelTarget(
            RecordingProvider(primary.provider, record), primary.model
        )

    done = 0
    interactive = sys.stderr.isatty()

    def progress(*_: object) -> None:
        nonlocal done
        done += 1
        if interactive:
            typer.echo(f"\r  {done}/{len(documents)} documents", nl=False, err=True)

    provider_name, model_name = settings.primary
    report = run_eval(
        extractor,
        documents,
        run_name=run_name or f"{provider_name}:{model_name}",
        dataset=dataset.as_posix(),
        dataset_sha256=file_sha256(dataset),
        workers=workers,
        on_result=progress,
    )
    if interactive:
        typer.echo("", err=True)
    _print_summary(summary_rows(report), write_report(report, out))


@app.command(rich_help_panel=EVALUATE)
def compare(
    baseline: Annotated[Path, typer.Argument(help="Baseline report.json")],
    candidate: Annotated[Path, typer.Argument(help="Candidate report.json")],
    max_accuracy_drop: float | None = Thresholds.max_accuracy_drop,
    max_exact_match_drop: float | None = Thresholds.max_exact_match_drop,
    max_schema_compliance_drop: float | None = Thresholds.max_schema_compliance_drop,
    max_hallucination_increase: float | None = Thresholds.max_hallucination_increase,
    max_review_recall_drop: float | None = Thresholds.max_review_recall_drop,
    max_cost_increase: Annotated[
        float | None, typer.Option(help="Relative, e.g. 0.2 = +20%")
    ] = Thresholds.max_cost_increase,
    max_p95_latency_increase: Annotated[
        float | None, typer.Option(help="Relative; disabled unless set (wall-clock is noisy in CI)")
    ] = None,
    out: Annotated[Path | None, typer.Option(help="Also write the comparison as Markdown")] = None,
) -> None:
    """Compare two eval runs; exit 1 if the candidate regresses beyond thresholds."""
    try:
        base, cand = load_report(baseline), load_report(candidate)
    except (OSError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    thresholds = Thresholds(
        max_accuracy_drop=max_accuracy_drop,
        max_exact_match_drop=max_exact_match_drop,
        max_schema_compliance_drop=max_schema_compliance_drop,
        max_hallucination_increase=max_hallucination_increase,
        max_review_recall_drop=max_review_recall_drop,
        max_cost_increase=max_cost_increase,
        max_p95_latency_increase=max_p95_latency_increase,
    )
    comparison = compare_reports(base, cand, thresholds)
    markdown = render_comparison(comparison, base, cand)
    _emit_markdown(markdown, out)
    if not comparison.passed:
        raise typer.Exit(1)


def _render_ask_text(result: AskResult) -> str:
    context = result.context
    if context.strategy == "retrieve":
        saved = (
            1 - context.context_tokens / context.document_tokens if context.document_tokens else 0
        )
        how = (
            f"retrieve ({context.retriever}, top {context.top_k}): {len(context.chunk_ids)} of "
            f"{context.document_chunks} chunks, ~{context.context_tokens:,} of "
            f"~{context.document_tokens:,} tokens ({saved:.0%} less)"
        )
        if context.fallback == "no_hits":
            how += "; nothing matched, so the whole document was sent"
    else:
        how = f"full: {context.document_chunks} chunks, ~{context.document_tokens:,} tokens"
    lines = [f"Q: {result.question}", f"A: {result.answer if result.found else '(not found)'}"]
    for c in result.citations:
        where = f"p{c.page} {c.char_span}" if c.valid else str(c.problem)
        mark = c.match if c.valid else "INVALID"
        lines.append(f"   [{mark}] {c.chunk_id} {where}: {c.quote!r}")
    if result.needs_review:
        lines.append(f"   review: {', '.join(result.review_reasons)}")
    usage = result.usage
    cost = "unknown" if usage.cost_usd is None else f"${usage.cost_usd:.6f}"
    lines.append(
        f"   context {how}; {usage.calls} call(s), {usage.input_tokens:,} in / "
        f"{usage.output_tokens:,} out tokens, {cost}, {usage.latency_ms:.0f} ms"
    )
    return "\n".join(lines)


@app.command("ask", rich_help_panel=PIPELINE)
def ask_command(
    source: Annotated[str, typer.Argument(help="File path or http(s) URL (pdf/image/txt)")],
    question: Annotated[str | None, typer.Argument(help="The question (omit with --bank)")] = None,
    bank: Annotated[
        str | None,
        typer.Option(help="Ask every question of a document type's bank: invoice | contract"),
    ] = None,
    context: Annotated[str, typer.Option(help="full | retrieve | auto")] = "retrieve",
    retriever: Annotated[str, typer.Option(help="bm25 | dense | hybrid")] = "bm25",
    top_k: Annotated[int, typer.Option(help="Chunks sent with --context retrieve")] = 5,
    chunk_tokens: Annotated[
        int, typer.Option(help="Chunk size budget (estimated tokens)")
    ] = DEFAULT_CHUNK_TOKENS,
    ocr_engine: OcrEngineOpt = "auto",
    provider: ProviderOpt = None,
    model: ModelOpt = None,
    fallback: FallbackOpt = None,
    cassette: CassetteOpt = None,
    output: Annotated[str, typer.Option("--format", help="text | json")] = "text",
    include_calls: Annotated[bool, typer.Option(help="Include per-call accounting (json)")] = False,
    fail_on_review: Annotated[
        bool, typer.Option(help="Exit with code 3 when an answer needs human review")
    ] = False,
) -> None:
    """Ask a document a question; the answer cites chunks, and every quote is verified."""
    from docfunnel.ask import AskDocument, AskOptions, ask, bank_questions
    from docfunnel.library import parse_document
    from docfunnel.parse import ParseOptions
    from docfunnel.parse.ocr import OcrUnavailableError
    from docfunnel.retrieval.embeddings import MissingEmbeddingDependencyError

    if (question is None) == (bank is None):
        raise _fail("give a question or --bank, not both")
    if output not in {"text", "json"}:
        raise _fail("--format must be text or json")
    try:
        options = AskOptions(
            context=context,  # type: ignore[arg-type]
            retriever=retriever,  # type: ignore[arg-type]
            top_k=top_k,
            chunk_tokens=chunk_tokens,
        )
        questions = (
            [(q.question, q.retrieval_query) for q in bank_questions(bank)]
            if bank is not None
            else [(question or "", None)]
        )
        settings = _settings(provider, model, fallback, cassette)
        parsed = parse_document(
            source,
            options=ParseOptions(ocr_engine=ocr_engine),
            fetch=settings.fetch_policy(confine_to_input_dir=False),
        )
        document = AskDocument(parsed, chunk_tokens=chunk_tokens)
        extractor = build_extractor(settings)
        results = [
            ask(document, text, extractor, options, retrieval_query=query)
            for text, query in questions
        ]
    except (
        OSError,
        UnsupportedDocumentError,
        OcrUnavailableError,
        MissingEmbeddingDependencyError,
        ProviderNotConfiguredError,
        ValueError,
    ) as exc:
        raise _fail(str(exc)) from exc
    if output == "json":
        exclude = None if include_calls else {"calls"}
        dumped = [r.model_dump(mode="json", exclude=exclude) for r in results]
        typer.echo(json.dumps(dumped if bank else dumped[0], indent=2, ensure_ascii=False))
    else:
        typer.echo("\n\n".join(_render_ask_text(r) for r in results))
    if fail_on_review and any(r.needs_review for r in results):
        raise typer.Exit(3)


@app.command("generate-dataset", rich_help_panel=DATASETS)
def generate_dataset(
    out: Annotated[Path, typer.Option(help="Output JSONL path")] = DEFAULT_DATASET,
    n: Annotated[int, typer.Option(help="Number of documents")] = 60,
    seed: Annotated[int, typer.Option(help="Random seed")] = 7,
) -> None:
    """Regenerate the labelled receipt dataset (seeded, so the output is identical)."""
    from docfunnel.datasets.receipts import write_dataset

    count = write_dataset(out, n=n, seed=seed)
    typer.echo(f"Wrote {count} documents to {out}")


@app.command("generate-pdfs", rich_help_panel=DATASETS)
def generate_pdfs(
    out: Annotated[
        Path, typer.Option(help="Output directory (PDFs + manifest.jsonl)")
    ] = DEFAULT_PDF_DIR,
    n: Annotated[int, typer.Option(help="Number of documents")] = 50,
    seed: Annotated[int, typer.Option(help="Random seed")] = 11,
) -> None:
    """Generate multi-page invoice/contract PDFs (digital, scanned, mixed) with ground truth
    (manifest.jsonl) and question/answer pairs with gold evidence (qa.jsonl)."""
    from docfunnel.datasets.pdfs import write_pdf_dataset

    try:
        truths = write_pdf_dataset(out, n=n, seed=seed)
    except ImportError as exc:  # pragma: no cover - only without the extra
        raise _fail(
            "generate-pdfs requires the 'synthetic' extra: uv sync --extra synthetic"
        ) from exc
    pages = sum(len(t.pages) for t in truths)
    scanned = sum(p.scanned for t in truths for p in t.pages)
    typer.echo(f"Wrote {len(truths)} documents ({pages} pages, {scanned} scanned) to {out}")
    from docfunnel.datasets.qa import load_qa

    pairs = load_qa(out)
    answerable = sum(p.answerable for p in pairs)
    typer.echo(f"Wrote {len(pairs)} questions ({answerable} answerable) to {out / 'qa.jsonl'}")


@app.command("generate-e2e", rich_help_panel=DATASETS)
def generate_e2e(
    data: Annotated[Path, typer.Option(help="Directory from generate-pdfs")] = DEFAULT_PDF_DIR,
    out: Annotated[Path, typer.Option(help="Output directory (PDFs + e2e.jsonl)")] = Path(
        "data/synthetic/e2e"
    ),
    large: Annotated[int, typer.Option(help="Invoices with contracts annexed (8+ pages)")] = 10,
    seed: Annotated[int, typer.Option(help="Random seed")] = 5,
) -> None:
    """Build the end-to-end PDF set: the generated invoices plus large ones with annexes."""
    from docfunnel.evals.e2e import build_e2e_set

    if not (data / MANIFEST_NAME).is_file():
        raise _fail(f"{data}/{MANIFEST_NAME} not found; run 'docfunnel generate-pdfs' first")
    docs = build_e2e_set(data, out, n_large=large, seed=seed)
    pages = sum(d.pages for d in docs)
    sizes = {s: sum(d.size == s for d in docs) for s in ("small", "large")}
    typer.echo(
        f"Wrote {len(docs)} invoices ({sizes['small']} small, {sizes['large']} large; "
        f"{pages} pages) to {out}"
    )


@app.command("eval-e2e", rich_help_panel=EVALUATE)
def eval_e2e(
    target: Annotated[
        list[str], typer.Option("--target", "-t", help="provider:model to test (repeatable)")
    ],
    data: Annotated[Path, typer.Option(help="Directory from generate-e2e")] = Path(
        "data/synthetic/e2e"
    ),
    out: Annotated[Path, typer.Option(help="Output directory for report.json/report.md")] = Path(
        "reports/e2e-latest"
    ),
    route: Annotated[
        list[str] | None,
        typer.Option("--route", help="text | native | hybrid | hybrid-ocr (repeatable)"),
    ] = None,
    budget_usd: Annotated[
        float, typer.Option(help="Spending cap per provider; later calls are skipped")
    ] = 4.0,
    limit: Annotated[int | None, typer.Option(help="Only the first N documents")] = None,
    sample: Annotated[
        int | None, typer.Option(help="A seeded random sample of N documents (seed 0)")
    ] = None,
    where: Annotated[
        list[str] | None,
        typer.Option(help="Only documents with this tag, e.g. scan=has_scanned_pages, size=large"),
    ] = None,
    workers: Annotated[int, typer.Option(help="Concurrent documents per model")] = 4,
    compact_output: Annotated[
        bool, typer.Option(help="One-letter line-item keys in the model's answer")
    ] = False,
    run_name: Annotated[str | None, typer.Option(help="Name shown in reports")] = None,
) -> None:
    """Run each route (parsed text, the PDF, page images) against real models, under a cap.

    Targets accept variant options for ablations, e.g.
    ``gemini:gemini-3.8-flash+thinking_level=medium`` or
    ``anthropic:claude-haiku-5-5+effort=medium``.
    """
    from docfunnel.evals.e2e import DEFAULT_ROUTES, ROUTES, E2EConfig, run_e2e, write_e2e_report

    routes = tuple(route or DEFAULT_ROUTES)
    if unknown := set(routes) - set(ROUTES):
        raise _fail(f"unknown route(s) {sorted(unknown)}; use {', '.join(ROUTES)}")
    config = E2EConfig(
        dataset=data,
        targets=[parse_target(t) for t in target],
        routes=routes,
        default_budget_usd=budget_usd,
        limit=limit,
        where=dict(w.split("=", 1) for w in where or []),
        compact_output=compact_output,
        sample=sample,
        workers=workers,
        run_name=run_name,
    )
    interactive = sys.stderr.isatty()
    done = 0

    def progress(*_: object) -> None:
        nonlocal done
        done += 1
        if interactive:
            typer.echo(f"\r  {done} calls", nl=False, err=True)

    try:
        report = run_e2e(config, on_row=progress)
    except (OSError, ValueError, ProviderNotConfiguredError) as exc:
        raise _fail(str(exc)) from exc
    if interactive:
        typer.echo("", err=True)
    json_path, md_path = write_e2e_report(report, out)
    spent = ", ".join(f"{p} ${v:.4f}" for p, v in report.meta.spent_usd.items())
    typer.echo(f"Spent: {spent or '$0'}; skipped calls: {report.meta.skipped_calls}")
    typer.echo(f"Wrote {json_path} and {md_path}")


@app.command("e2e-summary", rich_help_panel=EVALUATE)
def e2e_summary(
    runs: Annotated[
        Path, typer.Argument(help="Directory of runs, one report.json per folder")
    ] = Path("reports/e2e"),
    chart: Annotated[Path, typer.Option(help="Where to write the accuracy-vs-cost SVG")] = Path(
        "docs/img/e2e-accuracy-vs-cost.svg"
    ),
) -> None:
    """Index committed end-to-end runs (README.md) and chart exact match against cost."""
    from docfunnel.evals.e2e.summary import write_summary

    try:
        index, svg = write_summary(runs, chart)
    except (OSError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"Wrote {index} and {svg}")


@app.command("eval-ask", rich_help_panel=EVALUATE)
def eval_ask(
    data: Annotated[Path, typer.Option(help="Directory from generate-pdfs")] = Path(
        "data/synthetic/pdf"
    ),
    out: Annotated[Path, typer.Option(help="Output directory for report.json/report.md")] = Path(
        "reports/ask-latest"
    ),
    text_source: Annotated[
        str,
        typer.Option(help="reference (page reference text) | parse (parse stage on the PDFs)"),
    ] = "reference",
    ocr_engine: Annotated[
        str, typer.Option("--ocr-engine", help="With --text-source parse")
    ] = "auto",
    parse_workers: Annotated[
        int | None, typer.Option(help="Parse worker processes (default: CPUs)")
    ] = None,
    retriever: Annotated[str, typer.Option(help="Retriever for the retrieve strategy")] = "bm25",
    query: Annotated[
        str, typer.Option(help="Search with the bank's retrieval query or the raw question")
    ] = "bank",
    top_k: Annotated[int, typer.Option(help="Chunks sent with retrieve")] = 5,
    chunk_tokens: Annotated[int, typer.Option(help="Chunk size budget")] = DEFAULT_CHUNK_TOKENS,
    strategy: Annotated[
        list[str] | None, typer.Option("--strategy", help="full | retrieve (repeatable)")
    ] = None,
    price_as: Annotated[
        str | None,
        typer.Option(help="Also price the tokens at this model's list price ('' disables)"),
    ] = "claude-haiku-5-5",
    provider: ProviderOpt = None,
    model: ModelOpt = None,
    fallback: FallbackOpt = None,
    cassette: CassetteOpt = None,
    record: Annotated[
        Path | None, typer.Option(help="Record every response of the primary model")
    ] = None,
    limit: Annotated[int | None, typer.Option(help="Only the first N documents")] = None,
    workers: Annotated[int, typer.Option(help="Concurrent questions")] = 1,
    run_name: Annotated[str | None, typer.Option(help="Name shown in reports")] = None,
) -> None:
    """Evaluate ask mode: retrieval recall@k, answers, citations, tokens; full vs retrieve."""
    from docfunnel.evals.ask.runner import (
        AskEvalConfig,
        run_ask_eval,
        summary_rows,
        write_ask_report,
    )

    if not (data / "manifest.jsonl").is_file():
        raise _fail(f"{data}/manifest.jsonl not found; run 'docfunnel generate-pdfs' first")
    if text_source not in {"reference", "parse"}:
        raise _fail("--text-source must be reference or parse")
    if query not in {"bank", "question"}:
        raise _fail("--query must be bank or question")
    strategies = strategy or ["full", "retrieve"]
    if not set(strategies) <= {"full", "retrieve"}:
        raise _fail("--strategy must be full or retrieve")
    try:
        settings = _settings(provider, model, fallback, cassette)
        extractor = build_extractor(settings)
    except (ProviderNotConfiguredError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    if record is not None:
        primary = extractor.targets[0]
        extractor.targets[0] = ModelTarget(
            RecordingProvider(primary.provider, record), primary.model
        )
    config = AskEvalConfig(
        dataset=data,
        text_source=text_source,  # type: ignore[arg-type]
        ocr_engine=ocr_engine,
        parse_workers=parse_workers,
        retriever=retriever,
        query=query,  # type: ignore[arg-type]
        top_k=top_k,
        chunk_tokens=chunk_tokens,
        strategies=strategies,
        price_as=price_as or None,
        run_name=run_name,
        limit=limit,
        workers=workers,
    )
    provider_name, model_name = settings.primary
    try:
        report = run_ask_eval(config, extractor, provider=provider_name, model=model_name)
    except (ImportError, ValueError, RuntimeError) as exc:
        raise _fail(str(exc)) from exc
    _print_summary(summary_rows(report), write_ask_report(report, out))


@app.command("compare-ask", rich_help_panel=EVALUATE)
def compare_ask(
    baseline: Annotated[Path, typer.Argument(help="Baseline ask report.json")],
    candidate: Annotated[Path, typer.Argument(help="Candidate ask report.json")],
    max_recall_drop: float = 0.02,
    max_accuracy_drop: float = 0.01,
    max_citation_validity_drop: float = 0.01,
    max_grounded_drop: float = 0.01,
    max_hallucination_increase: float = 0.01,
    max_token_increase: Annotated[
        float, typer.Option(help="Relative, input tokens per question")
    ] = 0.10,
    max_savings_drop: float = 0.02,
    out: Annotated[Path | None, typer.Option(help="Also write the comparison as Markdown")] = None,
) -> None:
    """Compare two ask eval runs; exit 1 on a regression (or different questions)."""
    from docfunnel.evals.ask.runner import (
        AskThresholds,
        compare_ask_reports,
        load_ask_report,
        render_ask_comparison,
    )

    try:
        base, cand = load_ask_report(baseline), load_ask_report(candidate)
    except (OSError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    thresholds = AskThresholds(
        max_recall_drop=max_recall_drop,
        max_accuracy_drop=max_accuracy_drop,
        max_citation_validity_drop=max_citation_validity_drop,
        max_grounded_drop=max_grounded_drop,
        max_hallucination_increase=max_hallucination_increase,
        max_token_increase=max_token_increase,
        max_savings_drop=max_savings_drop,
    )
    comparison = compare_ask_reports(base, cand, thresholds)
    _emit_markdown(render_ask_comparison(comparison, base, cand), out)
    if not comparison.passed:
        raise typer.Exit(1)


@app.command(rich_help_panel=SERVE)
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
) -> None:
    """Run the HTTP API (FastAPI, OpenAPI docs at /docs)."""
    import uvicorn

    uvicorn.run("docfunnel.api:app", host=host, port=port)


@app.command("mcp", rich_help_panel=SERVE)
def mcp_command() -> None:
    """Run the MCP server over stdio (requires the 'mcp' extra)."""
    from docfunnel.mcp_server import build_server

    try:
        server = build_server()
    except RuntimeError as exc:
        raise _fail(str(exc)) from exc
    server.run()


if __name__ == "__main__":  # pragma: no cover
    app()

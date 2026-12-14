"""Ask eval: answer matching, the full run on a small set, report round trip, gate, CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

pytest.importorskip("reportlab")

from docfunnel.cli import app
from docfunnel.config import Settings, build_extractor
from docfunnel.datasets.pdfs import generate_truths
from docfunnel.datasets.qa import QA_NAME, QAPair, generate_qa, write_qa
from docfunnel.evals.ask.runner import (
    AskEvalConfig,
    AskEvalReport,
    AskThresholds,
    compare_ask_reports,
    load_ask_report,
    normalize_answer,
    render_ask_comparison,
    render_ask_markdown,
    run_ask_eval,
    token_f1,
    typed_match,
    write_ask_report,
)

runner = CliRunner()


def _pair(answer_type: str, value: object, locale: str = "us", answer: str = "x") -> QAPair:
    return QAPair.model_validate(
        {
            "id": "d:q",
            "doc_id": "d",
            "doc_type": "invoice",
            "locale": locale,
            "kind": "bank",
            "question_id": "q",
            "question": "q?",
            "retrieval_query": "q",
            "answer_type": answer_type,
            "answer": answer,
            "value": value,
        }
    )


@pytest.fixture(scope="module")
def dataset(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Manifest + QA for 6 documents (no PDFs: the reference text source needs none)."""
    directory = tmp_path_factory.mktemp("askset")
    truths = generate_truths(n=6, seed=11)
    with (directory / "manifest.jsonl").open("w", encoding="utf-8") as handle:
        for truth in truths:
            handle.write(json.dumps(truth.to_json(), ensure_ascii=False) + "\n")
    write_qa(generate_qa(truths), directory / QA_NAME)
    return directory


@pytest.fixture(scope="module")
def report(dataset: Path) -> AskEvalReport:
    extractor = build_extractor(Settings(provider="fake", model="fake-mini"))
    config = AskEvalConfig(dataset=dataset, recall_retrievers=("bm25",), run_name="test")
    return run_ask_eval(config, extractor, provider="fake", model="fake-mini")


def test_answer_matching() -> None:
    assert normalize_answer("The  Státe of Texas.") == "state of texas"
    assert token_f1("State of Texas", "the State of New York") == pytest.approx(4 / 7)
    assert token_f1("", "") == 1.0
    assert typed_match("R$ 1.234,50", _pair("money", "1234.50", "br"))
    assert typed_match("1,234.50 USD", _pair("money", "1234.50"))
    assert not typed_match("1,234.60", _pair("money", "1234.50"))
    assert not typed_match("see page 2", _pair("money", "1234.50"))
    assert typed_match("03/04/2024", _pair("date", "2024-03-04", "us"))
    assert typed_match("03/04/2024", _pair("date", "2024-04-03", "de"))
    assert not typed_match("someday", _pair("date", "2024-04-03"))
    assert typed_match("thirty days", _pair("integer", 30))
    assert typed_match("30 days' notice", _pair("integer", 30))
    assert not typed_match("60 days", _pair("integer", 30))
    assert typed_match("Acme Ltd, Leeds", _pair("text", "Acme Ltd"))
    assert typed_match("Acme Ltd", _pair("text", "Acme Ltd."))
    assert not typed_match("Ltd", _pair("text", "Acme Holdings Ltd"))


def test_run_reports_retrieval_answers_and_savings(report: AskEvalReport) -> None:
    meta = report.meta
    assert meta.documents == 6
    assert meta.questions == len(report.records) // 2
    assert set(report.strategies) == {"full", "retrieve"}
    bm25 = report.retrieval["bm25/bank"]
    assert bm25.questions == meta.answerable
    assert bm25.recall_at["5"] is not None
    assert bm25.recall_at["5"] >= bm25.recall_at["1"]  # type: ignore[operator]
    full, retrieve = report.strategies["full"], report.strategies["retrieve"]
    assert retrieve.input_tokens < full.input_tokens
    assert report.headline.input_tokens_saved is not None
    assert report.headline.input_tokens_saved > 0
    assert full.gold_in_context == 1.0
    assert full.citations > 0
    assert full.projected_cost_usd is not None
    assert full.projected_cost_usd > 0
    assert full.cost_usd == 0.0  # fake models are priced at $0
    assert set(full.slices) == {"doc_type", "kind", "pages", "gold_page"}
    markdown = render_ask_markdown(report)
    assert "## Full vs retrieve" in markdown
    assert "Fake provider" in markdown


def test_report_round_trip_and_gate(report: AskEvalReport, tmp_path: Path) -> None:
    json_path, md_path = write_ask_report(report, tmp_path)
    assert md_path.read_text().startswith("# Ask eval")
    loaded = load_ask_report(json_path)
    same = compare_ask_reports(loaded, report)
    assert same.passed
    worse = report.model_copy(deep=True)
    worse.strategies["retrieve"].normalized_accuracy = 0.5
    worse.strategies["full"].input_tokens_per_question *= 1.5
    failed = compare_ask_reports(report, worse, AskThresholds())
    assert not failed.passed
    regressions = {r.check.metric for r in failed.results if r.status.value == "REGRESSION"}
    assert regressions == {"retrieve.normalized_accuracy", "full.input_tokens_per_question"}
    other_questions = report.model_copy(deep=True)
    other_questions.meta.qa_sha256 = "different"
    assert not compare_ask_reports(report, other_questions).passed
    assert "Dataset mismatch" in render_ask_comparison(
        compare_ask_reports(report, other_questions), report, other_questions
    )
    without_dense = report.model_copy(deep=True)
    base_with_dense = report.model_copy(deep=True)
    base_with_dense.retrieval["dense/bank"] = report.retrieval["bm25/bank"].model_copy(
        update={"retriever": "dense"}
    )
    skipped = compare_ask_reports(base_with_dense, without_dense)
    assert skipped.passed
    assert any(r.status.value == "skipped" for r in skipped.results)


def test_cli_eval_ask_and_compare_ask(dataset: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    result = runner.invoke(
        app,
        ["eval-ask", "--data", str(dataset), "--out", str(out), "--limit", "3", "--top-k", "3"],
    )
    assert result.exit_code == 0, result.output
    assert "retrieve vs full" in result.output
    result = runner.invoke(app, ["compare-ask", str(out / "report.json"), str(out / "report.json")])
    assert result.exit_code == 0, result.output
    assert "**Result: PASS**" in result.output
    assert runner.invoke(app, ["eval-ask", "--data", str(tmp_path)]).exit_code == 2
    bad = ["eval-ask", "--data", str(dataset), "--query", "keywords"]
    assert runner.invoke(app, bad).exit_code == 2


def test_parse_text_source_on_rendered_pdfs(tmp_path: Path) -> None:
    pytest.importorskip("pypdfium2")
    from docfunnel.datasets.pdfs import write_pdf_dataset

    write_pdf_dataset(tmp_path, n=2, seed=11)
    extractor = build_extractor(Settings(provider="fake", model="fake-pro"))
    config = AskEvalConfig(
        dataset=tmp_path,
        text_source="parse",
        ocr_engine="none",
        parse_workers=1,
        recall_retrievers=("bm25",),
        strategies=("full",),
    )
    report = run_ask_eval(config, extractor, provider="fake", model="fake-pro")
    assert report.meta.parser.startswith("pypdfium2")
    assert report.strategies["full"].questions == report.meta.questions

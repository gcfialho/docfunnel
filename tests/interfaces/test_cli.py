import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from docfunnel.cli import app

from helpers import DATASET, US_RECEIPT

runner = CliRunner()


@pytest.fixture(autouse=True)
def offline_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DOCFUNNEL_PROVIDER", "DOCFUNNEL_MODEL", "DOCFUNNEL_FALLBACK"):
        monkeypatch.delenv(name, raising=False)


def test_extract_file(tmp_path: Path) -> None:
    source = tmp_path / "receipt.txt"
    source.write_text(US_RECEIPT)
    result = runner.invoke(app, ["extract", str(source), "--model", "fake-pro"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["document"]["total"] == 29.42


def test_extract_stdin_and_fail_on_review() -> None:
    misprinted = US_RECEIPT.replace("$29.42", "$99.42")
    result = runner.invoke(
        app,
        ["extract", "-", "-m", "fake-pro", "--fail-on-review", "--no-include-calls"],
        input=misprinted,
    )
    assert result.exit_code == 3
    assert "calls" not in json.loads(result.output)


def test_extract_reports_configuration_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    source = tmp_path / "r.txt"
    source.write_text(US_RECEIPT)
    result = runner.invoke(app, ["extract", str(source), "--provider", "openai"])
    assert result.exit_code == 2


@pytest.mark.integration
def test_eval_then_compare(tmp_path: Path) -> None:
    base_dir, cand_dir = tmp_path / "base", tmp_path / "cand"
    common = ["eval", "--dataset", str(DATASET), "--limit", "25"]
    assert (
        runner.invoke(app, [*common, "--out", str(base_dir), "-f", "fake:fake-pro"]).exit_code == 0
    )
    assert runner.invoke(app, [*common, "--out", str(cand_dir)]).exit_code == 0
    assert (base_dir / "report.md").exists()

    same = runner.invoke(
        app, ["compare", str(base_dir / "report.json"), str(base_dir / "report.json")]
    )
    assert same.exit_code == 0
    assert "PASS" in same.output

    out = tmp_path / "comparison.md"
    worse = runner.invoke(
        app,
        [
            "compare",
            str(base_dir / "report.json"),
            str(cand_dir / "report.json"),
            "--out",
            str(out),
        ],
    )
    assert worse.exit_code == 1, worse.output
    assert "REGRESSION" in out.read_text()


def test_generate_dataset(tmp_path: Path) -> None:
    out = tmp_path / "d.jsonl"
    result = runner.invoke(app, ["generate-dataset", "--out", str(out), "--n", "5"])
    assert result.exit_code == 0
    assert len(out.read_text().splitlines()) == 5


def test_parse_command(tmp_path: Path) -> None:
    pytest.importorskip("reportlab")
    from reportlab.pdfgen.canvas import Canvas

    pdf = tmp_path / "two.pdf"
    canvas = Canvas(str(pdf), invariant=1)
    for text in (
        "first page of the document with enough text",
        "second page, also with enough text to keep its text layer",
    ):
        canvas.drawString(60, 700, text)
        canvas.showPage()
    canvas.save()
    summary = runner.invoke(app, ["parse", str(pdf), "--ocr-engine", "none"])
    assert summary.exit_code == 0, summary.output
    assert "2 page(s)" in summary.output
    assert "p2: text_layer" in summary.output
    as_json = runner.invoke(app, ["parse", str(pdf), "--format", "json", "--ocr-engine", "none"])
    assert json.loads(as_json.output)["pages"][1]["blocks"][0]["char_span"] == [0, 57]
    as_text = runner.invoke(app, ["parse", str(pdf), "--format", "text", "--ocr-engine", "none"])
    assert "also with enough text" in as_text.output
    as_markdown = runner.invoke(
        app, ["parse", str(pdf), "--format", "markdown", "--ocr-engine", "none"]
    )
    assert as_markdown.exit_code == 0, as_markdown.output
    # Page 1 is short enough to be routed to OCR; with no engine it keeps the text layer.
    assert as_markdown.output.startswith(
        "# two\n\n## Page 1\n\n> Page error: OCR needed but no OCR engine is installed\n\n"
        "first page of the document"
    )
    assert "\n\n## Page 2\n\nsecond page, also with enough text" in as_markdown.output
    bad = runner.invoke(app, ["parse", str(pdf), "--format", "xml"])
    assert bad.exit_code == 2


CONTRACT = (
    "1. Term\nThis Agreement shall remain in force for 24 months.\n"
    "2. Fees and Payment\nClient shall pay Provider a monthly fee of $2,000.00, invoiced monthly.\n"
    "3. Governing Law\nThis Agreement is governed by the laws of the State of Texas."
)


def test_ask_command_text_and_json(tmp_path: Path) -> None:
    source = tmp_path / "contract.txt"
    source.write_text(CONTRACT)
    result = runner.invoke(app, ["ask", str(source), "What is the monthly fee?", "-m", "fake-pro"])
    assert result.exit_code == 0, result.output
    assert "A: $2,000.00" in result.output
    assert "[exact] contract:p1:" in result.output
    assert "retrieve (bm25, top 5)" in result.output
    result = runner.invoke(
        app,
        ["ask", str(source), "How long is the term?", "--format", "json", "--context", "full"],
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["answer"] == "24 months"
    assert body["context"]["strategy"] == "full"
    assert "calls" not in body


def test_ask_command_bank_and_errors(tmp_path: Path) -> None:
    source = tmp_path / "contract.txt"
    source.write_text(CONTRACT)
    result = runner.invoke(
        app, ["ask", str(source), "--bank", "contract", "--format", "json", "-m", "fake-pro"]
    )
    assert result.exit_code == 0, result.output
    answers = {r["question"]: r["answer"] for r in json.loads(result.output)}
    assert answers["Which law governs the agreement?"] == "the State of Texas"
    assert answers["Who is the Provider under the agreement?"] is None
    assert runner.invoke(app, ["ask", str(source)]).exit_code == 2
    assert runner.invoke(app, ["ask", str(source), "q", "--bank", "contract"]).exit_code == 2
    assert runner.invoke(app, ["ask", str(source), "q", "--context", "all"]).exit_code == 2
    assert runner.invoke(app, ["ask", str(source), "--bank", "letter"]).exit_code == 2
    assert runner.invoke(app, ["ask", str(tmp_path / "missing.txt"), "q"]).exit_code == 2


def test_ask_command_fail_on_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docfunnel.providers import fake

    source = tmp_path / "contract.txt"
    source.write_text(CONTRACT)
    always_bad = {"fake-mini": fake.FaultProfile(bad_citation=1.0, fenced_output=0.0)}
    monkeypatch.setattr(fake, "FAULT_PROFILES", always_bad)
    result = runner.invoke(
        app, ["ask", str(source), "Which law governs the agreement?", "--fail-on-review"]
    )
    assert result.exit_code == 3, result.output
    assert "INVALID" in result.output
    assert "review: invalid_citation" in result.output

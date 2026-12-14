# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/). While the version is `0.x`, module paths may change between minor releases.

## [Unreleased]

### Changed

- **Presented as a proof of concept.** The README, the docs and the package metadata now state the idea, how it was tested, what held up and what did not, instead of describing a product.
  - The original cost hypothesis was mostly not supported.
  - `hybrid-ocr` is reported as an in-sample result on one API model.
  - The business rules are reported as missing most consistent errors.
  - `docs/roadmap.md` became limitations and next experiments.
- **The end-to-end eval's `docfunnel` route is now `text`,** the same name as in the library. Reports written with the old name still load.
- **Package grouped by pipeline stage.** The extraction modules moved into `docfunnel.extract` (`schema`, `normalize`, `validation`, `prompts`, `extractor`, `pricing`), the generators into `docfunnel.datasets` (`receipts`, `pdfs`, plus `locales` and `scan` split out of them), and the evaluations into `docfunnel.evals.extract` and `docfunnel.evals.parse`. Pieces both evals share are in `docfunnel.evals.{gate,stats,text,formatting}`. Update imports such as `docfunnel.schema` to `docfunnel.extract.schema` and `docfunnel.synthetic_pdf` to `docfunnel.datasets.pdfs`.
- `evals/parse_eval.py` (781 lines) split into `models`, `environment`, `scoring`, `bench`, `runner`, `report` and `compare`; the public API is re-exported from `docfunnel.evals.parse`.
- CLI commands are grouped in `--help` (Pipeline, Evaluate & gate, Datasets, Serve); `compare-parse` takes its defaults from `ParseThresholds`.
- `docfunnel.__version__` is read from the installed package metadata, so `pyproject.toml` is the only place the version is set.
- Tests mirror the package layout (`tests/parse`, `tests/extract`, `tests/providers`, `tests/evals`, `tests/datasets`, `tests/interfaces`).
- README shortened to an overview; details moved to `docs/` (architecture, usage, providers, both evaluations, roadmap).
- Pipeline diagrams redrawn: one subgraph per stage, one node shape per role, and colours that read on light and dark backgrounds. Schema errors loop back to the model; business-rule failures go to review.
- Error messages for a missing extra, API key, cassette or Tesseract binary now include the command or flag that fixes them.

### Added

- **Ask mode:** `docfunnel ask`, `POST /ask` and the MCP tool `ask_document` answer a question about any document with full or retrieved context. Citations (chunk id and verbatim quote) are checked in code and mapped to a page and character span; answers without valid evidence get `needs_review`. A question bank per document type (`--bank invoice|contract`) carries retrieval queries with the field labels in every locale.
- **Retrieval** (`docfunnel.retrieval`): layout-aware, page-bounded chunks that keep sections and table rows together; BM25, model2vec dense retrieval (optional `retrieve` extra) and reciprocal rank fusion.
- **Ask eval:** `generate-pdfs` also writes `qa.jsonl` (587 questions with gold page, quote and span, in `docfunnel.datasets.qa`); `eval-ask` and `compare-ask` report recall@k, answer accuracy, citation validity, hallucination and tokens for `full` against `retrieve`, with a CI baseline. Results so far are from the `fake` provider only. See `docs/ask.md`.
- `Extractor.run_structured` runs the retry, repair and fallback loop for any pydantic output model; extraction and ask mode share it.
- **Python API:** `docfunnel.parse_document` and `docfunnel.extract_document` (plus async variants) take a local path, an http(s) URL or bytes.
- **Safe downloads** (`docfunnel.sources`): http(s) only, size cap, timeout, every host and redirect checked against private addresses, optional host allowlist and local directory confinement; the file type comes from the path, the `Content-Type` or the first bytes.
- **MCP:** a `parse_document` tool (Markdown per page, page selection, size cap), and `extract_document` now takes a `source`. Configured with `DOCFUNNEL_INPUT_DIR`, `DOCFUNNEL_ALLOW_URLS`, `DOCFUNNEL_ALLOW_PRIVATE_URLS` and `DOCFUNNEL_MAX_DOWNLOAD_MB`.
- `docfunnel parse` and `docfunnel extract` accept URLs.
- MCP tools declare a title and all four annotation hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`), so hosts can decide when to ask before a call.
- `docs/agents.md`: setup for Claude Code, the Claude Agent SDK, the OpenAI Agents SDK, Gemini CLI and LiteLLM.
- `Makefile` with `install`, `check`, `eval`, `gate`, `eval-parse`, `gate-parse`, `baselines`, `docker` and other targets.
- `CONTRIBUTING.md`, this changelog, `.pre-commit-config.yaml`, `.editorconfig`, Dependabot for GitHub Actions and uv, issue and pull request templates.
- Cross-platform parse results, including the x86_64 GitHub runner, in `docs/evaluation/parse-stage.md`.
- **Routes** (`docfunnel.inputs`): what the model is sent for a PDF or image: `text` (the default, as before), `hybrid`, `hybrid-ocr` (text, plus each scanned page's image and OCR text) or `native` (the file). `extract_document(route=...)`, `docfunnel extract --route`, the MCP `extract_document` tool, `POST /extract` and `DOCFUNNEL_ROUTE` all take it.
- **Proof-of-concept report** (`docs/evaluation/real-models.md`). It covers:
  - hypotheses, method and results;
  - 95% Wilson intervals, and exact McNemar tests between the routes of each model;
  - how many wrong answers the business rules did not flag;
  - verdicts, limits and the experiments that would confirm them. Committed runs moved to `reports/e2e/NN-name/`; `docfunnel e2e-summary` regenerates their index and the chart, and a test fails if either drifts from the reports.
- `examples/invoice_inbox.py`: an accounts-payable inbox that writes accepted invoices to CSV and the rest, with reasons, to a review queue. Runs offline with the `fake` provider and is tested.
- **End-to-end eval** (`docfunnel generate-e2e`, `docfunnel eval-e2e`): invoices from 1 to 10 pages through the same routes, with a spending cap per provider and a stop after repeated calls that fail without using a token. Results and costs from real runs are in `docs/evaluation/findings.md`.
- **File input:** `CompletionRequest.attachments` (PDF or image). Gemini, Anthropic and OpenAI send them natively; a `[[attachment:N]]` marker in the prompt places a file between the text around it.
- **Ollama provider** (`ollama:<tag>`, `OLLAMA_HOST`): local models through Ollama's OpenAI-compatible endpoint, with a JSON Schema constraint and thinking off. It takes page images but not PDF files.
- **Model variants:** `provider:model+key=value` overrides one request setting for a run, for example `anthropic:claude-haiku-5-5+effort=medium`. The base name is sent to the API and priced.
- `DOCFUNNEL_MAX_OUTPUT_TOKENS` (default 2,048) and `DOCFUNNEL_COMPACT_OUTPUT` (one-letter line-item keys, off by default).
- Thinking and reasoning tokens are reported apart (`reasoning_tokens`), still counted in the output tokens and the cost.
- Gemini 3.1 Flash-Lite and Gemini 3.8 Flash in the model and price tables.

### Fixed

- A business rule (`line_items_missing`) sends an answer to review when it has a subtotal but no line items; models that skip long item lists were being accepted.
- Confidence scores are plain numbers (prompt `v2`): the nullable form exceeded Anthropic's limit of 16 union-typed parameters in a structured-output schema.

## [0.1.0] - 2026-11-03

First public version.

### Added

- **Parse stage:** pypdfium2 text layer with per-page OCR routing, RapidOCR and Tesseract on the CPU, a page-level process pool, and JSON, text and Markdown output.
- **Synthetic PDFs:** seeded multi-page invoices and contracts in four locales, with digital, scanned and mixed variants and page-level ground truth.
- **Parse-stage eval and CI gate:** OCR routing precision and recall, CER and WER by noise level, field recall and throughput with the hardware recorded.
- **LLM extraction:** Pydantic contract, shared normalization, business rules and review routing, repair prompts, backoff, fallback chains, per-call cost and latency.
- **Providers:** OpenAI, Anthropic and Gemini with native structured output and per-model reasoning settings; an offline `fake` provider with fault injection; record and replay cassettes.
- **LLM-step eval and CI gate:** field accuracy, exact match, schema compliance, hallucination rate, review precision and recall, cost and latency.
- **Interfaces:** CLI, FastAPI service, MCP server and Docker image.
- `mypy --strict` over `src/` and `tests/`.

[Unreleased]: https://github.com/gcfialho/docfunnel/compare/94fa020...HEAD
[0.1.0]: https://github.com/gcfialho/docfunnel/tree/94fa020

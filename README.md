# docfunnel

*Previously named `llm-document-extraction-evals`.*

**A CPU-first document pipeline: parse PDFs and scans page by page, run OCR only where it is needed, then extract validated JSON with an LLM, or ask the document questions and get answers with citations that are checked in code. Every stage has its own evaluation, and CI gates regressions.**

[![CI](https://github.com/gcfialho/docfunnel/actions/workflows/ci.yml/badge.svg)](https://github.com/gcfialho/docfunnel/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
[![uv](https://img.shields.io/badge/packaged%20with-uv-6340ac)](https://docs.astral.sh/uv/)
[![Ruff](https://img.shields.io/badge/lint-ruff-d7ff64)](https://docs.astral.sh/ruff/)
[![mypy: strict](https://img.shields.io/badge/mypy-strict-2a6db2)](https://mypy.readthedocs.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Most of the cost of document AI is the LLM call, not the parsing. Reading the text layer of a digital PDF takes milliseconds per page and OCR on a CPU is cheap, so the plan is to do as much as possible before the LLM: get exact text where the PDF has it, OCR only the pages that need it, keep page numbers and character offsets so answers can cite their source, and send the model only what it needs. This repository builds that pipeline in stages. Phase 1 is the parse stage and its evaluation; it feeds the LLM extraction step that already handles schema validation, repair, fallback, human-review routing and cost tracking. Phase 2 is the funnel itself: [ask the document](#ask-the-document) a question, send the model only the chunks that matter, and verify every citation. The [roadmap](#limitations--roadmap) lists the next stages.

## Highlights

- **Fast CPU parse stage.** PDFs are read with `pypdfium2` (PDFium, the engine in Chrome). Each page is turned into the same structure, `ParsedDocument -> Page -> Block`, with the page number, character span into the page text, bounding box and source (`text_layer` or `ocr`) of every block, so later stages can cite page and span. The result can be printed as JSON, plain text or Markdown (a `## Page N` section per page, with a note on pages that came from OCR).
- **OCR only where it is needed, decided per page.** Cheap signals from the text layer (alphanumeric characters, broken-encoding markers, share of the page covered by images) route each page to the text layer or to OCR, so a digital invoice with one scanned annex gets OCR on that one page only. OCR runs on the CPU: RapidOCR (PP-OCR models on ONNX Runtime, no torch) by default, Tesseract as the baseline.
- **Page-level process pool.** The unit of work is `(file, page)`, so one long document does not hold up the other workers. Workers are processes because PDFium is not thread-safe; the OCR model loads once per worker, and a failure or timeout on one page is recorded on that page without failing the document.
- **Multi-page synthetic PDFs with exact ground truth.** A seeded generator renders multi-page invoices (line items across pages, totals on the last page) and contracts (clauses, schedule, signatures) to PDF in four locales, plus scanned versions with deterministic rotation, blur, low contrast, noise and JPEG artefacts. It records the text of every page, which pages are scanned, and where each field is printed (page, quote, character span).
- **Stage-level parse eval.** OCR routing precision and recall, CER and WER by noise level, field recall (is the printed value in the parsed text of its page?), and throughput with the hardware written into the report. `docfunnel compare-parse` gates the quality metrics in CI.
- **Ask the document, with citations checked in code.** `docfunnel ask`, `POST /ask` and the MCP tool `ask_document` answer a question from the whole document (`full`) or from the top-k retrieved chunks (`retrieve`). The answer schema is `{answer, evidence: [{chunk_id, quote}]}`; the code checks that every quote is really in the chunk it cites, maps it back to a page and character span, and flags invalid citations for review.
- **Layout-aware chunks and CPU retrieval.** Chunks never cross a page, never split a row, keep sections and tables apart (long tables are cut between rows and keep their header as context), and carry stable ids (`pdf-002:p2:b3-6`) and character spans. Retrieval runs in memory per document: BM25, dense embeddings with model2vec (MIT, ~30 MB, no torch; optional extra), and both fused with reciprocal rank fusion.
- **Ask eval with ground truth.** The PDF generator also writes 587 question/answer pairs with the gold page and quote. `docfunnel eval-ask` reports recall@k, exact and normalized answer match, citation validity, tokens, cost and latency, and compares `full` with `retrieve` on the same questions; `docfunnel compare-ask` gates it in CI.
- **Schema-constrained extraction.** A Pydantic contract (`ReceiptExtraction`) covers vendor, tax ID, document number, date, currency, subtotal, tax, total, payment method and line items, plus a confidence score for each field. Money is stored as `Decimal`, and inputs like `"1.234,50 €"`, `"R$ 15.120,00"` and `"15/03/2024"` are normalized.
- **Business-rule validation.** Line items must sum to the subtotal, subtotal plus tax must equal the total, quantity times unit price must equal the line total, dates must be plausible, and required fields must be present. Each result comes back with a `needs_review` flag and machine-readable reasons such as `total_mismatch:subtotal,tax,total` or `low_confidence:date`.
- **Failure handling, cheapest fix first.** Markdown fences and surrounding prose are stripped in code. Invalid JSON or a schema error triggers a repair prompt that includes the exact validation errors. Rate limits and 5xx errors are retried with exponential backoff and jitter. Once a model has used up its attempts, a fallback chain takes over. The pipeline never raises on bad model output.
- **Provider-agnostic.** OpenAI, Anthropic and Gemini can be selected with environment variables or CLI flags. There is also a deterministic offline `fake` provider and a record/replay cassette provider, so CI needs no API keys or network.
- **Cost and latency per call.** Every call records tokens, USD cost from a configurable price table, latency, attempt number and purpose (`extract` or `repair`). Reports aggregate p50 and p95 latency.
- **Extraction eval and regression gate.** Field-level accuracy with normalization, document exact match, schema compliance, hallucination rate, line-item F1, review-flag precision and recall, retry and fallback rates, cost and latency, broken down by layout, locale and noise. `docfunnel compare` exits non-zero when quality drops or cost rises beyond configurable thresholds.
- **Several ways in.** A CLI (`parse`, `extract`, `ask`, `eval`, `eval-parse`, `eval-ask`, `compare`, `compare-parse`, `compare-ask`, `generate-dataset`, `generate-pdfs`), a FastAPI service (`POST /extract`, `POST /ask`), an MCP server exposing `extract_document` and `ask_document` tools, and a Docker image.
- **No real or personal data.** Both datasets are generated by seeded scripts, so the labels are correct by construction and there are no licensing questions.

## Quickstart

Requires [uv](https://docs.astral.sh/uv/). The steps below work offline with the fake provider.

```bash
git clone https://github.com/gcfialho/docfunnel.git
cd docfunnel
uv sync --all-extras        # or: uv sync --extra cpu  (pypdfium2 + RapidOCR only)

# Parse a PDF: one line per page with the OCR decision, source, blocks and time
uv run docfunnel parse examples/invoice_mixed_scan.pdf
#   p1: text_layer                 source=text_layer blocks=83 ...
#   p2: ocr:scan_with_stray_text   source=ocr        blocks=30 ...
uv run docfunnel parse examples/invoice_multipage.pdf --format json   # pages, blocks, spans, boxes
uv run docfunnel parse examples/invoice_mixed_scan.pdf --format markdown   # one section per page

# Ask a question: the answer cites chunk ids and quotes, and every quote is verified
uv run docfunnel ask examples/invoice_multipage.pdf "What is the total amount due?"
uv run docfunnel ask examples/invoice_multipage.pdf --bank invoice   # the invoice question bank

# Extract one document (prints validated JSON, review decision and per-call accounting)
uv run docfunnel extract examples/receipt_us.txt
uv run docfunnel extract examples/receipt_misprinted.txt --fail-on-review   # exit code 3

# LLM-step eval on the labelled dataset -> reports/latest/report.{json,md}
uv run docfunnel eval --fallback fake:fake-pro
uv run docfunnel compare reports/baseline/fake-mini+fallback/report.json reports/latest/report.json

# Parse-stage eval on the synthetic PDF set -> reports/parse-latest/report.{json,md}
uv run docfunnel generate-pdfs                       # 50 PDFs + manifest.jsonl in data/synthetic/pdf
uv run docfunnel eval-parse --ocr-engine rapidocr    # add --ocr-engine tesseract to compare
uv run docfunnel compare-parse reports/baseline/parse/report.json reports/parse-latest/report.json

# Ask eval on the same set (questions in qa.jsonl) -> reports/ask-latest/report.{json,md}
uv run docfunnel eval-ask
uv run docfunnel compare-ask reports/baseline/ask/report.json reports/ask-latest/report.json
```

The two example PDFs are copies of `pdf-037` and `pdf-010` from the generated set. Dense and hybrid retrieval need the `retrieve` extra (`uv sync --extra retrieve`, included in `--all-extras`); the model is downloaded from the Hugging Face Hub on first use. Tesseract needs the system binary (`brew install tesseract` or `apt-get install tesseract-ocr`); without it, the Tesseract tests are skipped.

With a real model (keys are read from the environment; see [`.env.example`](.env.example)):

```bash
export OPENAI_API_KEY=...
uv run docfunnel extract examples/invoice_br.txt \
  --provider openai --model gpt-6-luna \
  --fallback anthropic:claude-haiku-5-5
```

Each provider defaults to the low-cost tier of its current model family: `gpt-6-luna` (OpenAI, $0.10 / $0.50 per 1M input / output tokens), `claude-haiku-5-5` (Anthropic, $0.10 / $0.50 up to 100K input tokens) and `gemini-3.5-flash-lite` (Gemini, $0.30 / $2.50). For a fallback that steps up in capability rather than switching vendor, use `openai:gpt-6.1-terra` or `anthropic:claude-sonnet-5-5`.

**What each adapter sends.** Request parameters come from a per-model table in [`providers/capabilities.py`](src/docfunnel/providers/capabilities.py), not from the model name. Where the model supports it, the extraction schema is sent as a native structured-output constraint (a strict, provider-neutral subset of the JSON Schema: every field required, optional values as `null`). The system prompt keeps the schema too, and pydantic still validates every answer.

| Model | Output format | Reasoning / thinking | Sampling | Output-token floor |
|---|---|---|---|---|
| `gpt-6-luna` | `response_format` `json_schema` (strict) | `reasoning_effort: "none"` | not sent | 4,096 |
| `gpt-6.1-terra` | `json_schema` (strict) | `reasoning_effort: "low"` | not sent | 16,000 |
| `gpt-4o-mini`, `gpt-4.1-mini` | `json_schema` (strict) | none | `temperature: 0` | none |
| `claude-haiku-5-5`, `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5-1` | `output_config.format` | adaptive thinking (the default), `effort: "low"` | not sent | 8,192 |
| `claude-haiku-4-5` | `output_config.format` | none (thinking is off by default) | not sent | none |
| `gemini-3.5-flash-lite` | `response_json_schema` | `thinking_level: "minimal"` | not sent | 8,192 |
| `gemini-2.5-flash-lite` | JSON MIME type | none | `temperature: 0` | none |
| any other model | JSON mode / MIME type (OpenAI, Gemini); `output_config.format` (Anthropic) | none | not sent | none |

The floor raises the output-token limit (2,048 by default) because reasoning and thinking tokens count against it. Thinking and reasoning tokens are billed as output, and they are counted in `output_tokens` and the cost (Gemini reports them separately; they are added in). The Anthropic adapter never sends `temperature`: the `anthropic` 2.x SDK sends API version `2026-10-21`, which rejects sampling parameters on every model. Claude models that think are not asked to disable it: the Haiku 5.5 migration guide says to lower `effort` instead (at `low` the model skips thinking on simple tasks), and Sonnet 5.5, Opus 5.5 and Fable 5.1 reject `thinking: disabled`. A refusal (OpenAI `refusal`, Anthropic `stop_reason: "refusal"`) is a non-retryable error, so the fallback chain takes over.

Sources, checked on 2026-11-03: OpenAI [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna), [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra), [Using GPT-6](https://developers.openai.com/api/docs/guides/latest-model), [Reasoning](https://developers.openai.com/api/docs/guides/reasoning) and [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs); Anthropic [Structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs), [Steering thinking](https://platform.claude.com/docs/en/build-with-claude/thinking-steering-and-cost) and the [Claude Haiku 5.5 migration guide](https://platform.claude.com/docs/en/models/haiku-5-5/migration-guide); Google [Gemini 3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite), [What's new in Gemini 3.6 Flash and 3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/generate-content/whats-new-gemini-3.6), [Thinking](https://ai.google.dev/gemini-api/docs/thinking) and [Structured output](https://ai.google.dev/gemini-api/docs/structured-output); plus the installed SDKs (`openai` 3.42, `anthropic` 2.4, `google-genai` 2.34). **None of these settings has been exercised against the live APIs yet**: the tests check the request each SDK would send, offline. Run one real extraction per provider before relying on them.

**HTTP API**

```bash
uv run docfunnel serve            # OpenAPI docs at http://127.0.0.1:8000/docs
curl -s localhost:8000/extract -H 'content-type: application/json' \
  -d "{\"text\": $(jq -Rs . < examples/receipt_us.txt)}"
```

`POST /extract` accepts `{"text": ...}` or `{"path": ...}`. Path input (txt, PDF, or an image) goes through the parse stage and only works inside the directory set by `DOCFUNNEL_INPUT_DIR`; it is disabled by default. `POST /ask` takes the same input plus `question`, `context` (`full` | `retrieve` | `auto`), `retriever` (`bm25` | `dense` | `hybrid`), `top_k` and `chunk_tokens`; form feeds (`\f`) in `text` separate pages.

```bash
curl -s localhost:8000/ask -H 'content-type: application/json' \
  -d '{"text": "1. Term\nThis Agreement shall remain in force for 24 months.", "question": "How long is the term?"}'
```

**Docker**

```bash
docker build -t docfunnel .
docker run --rm -p 8000:8000 docfunnel                     # fake provider
docker run --rm -p 8000:8000 -e DOCFUNNEL_PROVIDER=openai -e OPENAI_API_KEY docfunnel
```

The image includes the PDF text layer but not the OCR or dense-retrieval extras, to stay small (455 MB on linux/arm64); scanned pages are flagged with `OCR needed but no OCR engine is installed`.

**MCP server** (stdio) with two tools, `extract_document` and `ask_document` (question plus `text` or a `path` inside `DOCFUNNEL_INPUT_DIR`), for example in an MCP client config:

```json
{
  "mcpServers": {
    "docfunnel": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/docfunnel",
               "--extra", "mcp", "docfunnel", "mcp"],
      "env": { "DOCFUNNEL_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "..." }
    }
  }
}
```

## How it works

```mermaid
flowchart LR
    A["File<br/>pdf · image · txt"] --> B["Split into pages<br/>(page pool: one task per page)"]
    B --> C{"Page has a usable<br/>text layer?"}
    C -->|yes| D["pypdfium2<br/>text + line boxes"]
    C -->|"no text · garbled ·<br/>scan with stray text"| E["Render page<br/>CPU OCR: RapidOCR | Tesseract"]
    D --> F["ParsedDocument<br/>pages · blocks · spans · source"]
    E --> F
    F -->|extract| P["Prompt<br/>JSON Schema + extraction rules"]
    F -->|ask| CH["Chunks<br/>page-bounded · sections · tables<br/>ids + char spans"]
    CH --> RT{"Context"}
    RT -->|full| X["All chunks"]
    RT -->|retrieve| RR["Top-k: BM25 | dense | hybrid (RRF)"]
    X --> AP["Prompt<br/>question + labelled excerpts"]
    RR --> AP
    P --> M{{"LLM provider<br/>OpenAI · Anthropic · Gemini · fake · replay<br/>retry · repair · fallback"}}
    AP --> M
    M -->|extraction| G["Pydantic schema<br/>+ business rules"]
    M -->|"answer + evidence"| V["Citation check<br/>quote in chunk? → page + span"]
    G --> H{"needs_review?"}
    V --> H
    H -->|no| K["Auto-accept"]
    H -->|yes| L["Human review<br/>(with reasons)"]
    M -.->|"tokens · cost · latency"| Q[("CallRecord")]
```

Design choices:

- **Decide OCR per page, from signals PDFium already has.** A page goes to OCR when it has fewer than 40 alphanumeric characters, when more than 5% of its text is broken-encoding markers, or when images cover more than half of it and it has fewer than 200 characters (a scan with a digital stamp). The thresholds come from the design notes and similar libraries, and are measured rather than trusted: the parse eval reports routing precision and recall on pages labelled scanned or digital. `--force-ocr` covers PDFs with an old, bad invisible OCR layer.
- **Processes, not threads, and one thread per process.** PDFium is not thread-safe. OpenCV, BLAS and ONNX Runtime each default to "all cores", which oversubscribes the CPU when there are N workers, so each worker is limited to one thread. On the machine below, 12 processes with 1 thread each parsed the set 3x faster than 1 process with 12 threads.
- **Reading order for OCR is rebuilt in code.** OCR engines return one box per table cell, and on a skewed scan the boxes of one row drift apart vertically. Box centres are deskewed with the median baseline angle before grouping them into rows, so `Description  Qty  Unit  Amount` stays on one line.
- **Problems with the answer get retried. Problems with the document go to review.** A schema error means the model made a mistake, so it gets a repair turn. A total that doesn't add up may be what's actually printed on the page, so retrying won't help. That case goes to a human with the reason attached.
- **Every field is nullable.** The prompt tells the model to return `null` for anything not printed. Without that option, the schema would push the model to invent values. Allowing null also makes hallucination measurable: a value returned where the label is null counts as a hallucinated field.
- **Normalization is shared.** `docfunnel.normalize` is the single definition of when two values are equal. Schema coercion, business rules and eval metrics all use it, so `"1.234,50"` and `1234.5` are treated the same everywhere.
- **SDK-level retries are disabled.** The extractor controls the retry policy, so every attempt shows up in the accounting.
- **One call engine for every task.** Extraction and ask mode go through the same retry, repair and fallback loop (`Extractor.run_structured`), so an ask call is retried, repaired and accounted for exactly like an extraction call.

## Evaluation: parse stage

### Dataset

`docfunnel generate-pdfs` (seed 11) writes 50 PDFs with 134 pages and a `manifest.jsonl` with the ground truth. The PDFs are not committed; CI regenerates them, and the eval checks the manifest hash against the baseline.

| Dimension | Values |
| --- | --- |
| Document types | multi-page invoice (line items across pages, repeated table header, totals on the last page, optional terms), contract (parties, clauses with term, fee, notice period, liability cap and governing law, a schedule, signatures) |
| Locales | US (Letter), UK, DE, BR (A4); the currency, number and date formats of the receipt dataset |
| Variants | digital, scanned light (200 dpi, up to 0.8° rotation, light blur and noise, JPEG q70), scanned heavy (150 dpi, up to 2° rotation, lower contrast, more noise, speckle, JPEG q35), mixed (one scanned page in a digital PDF) |
| Pages | 78 digital, 30 scanned light, 26 scanned heavy; 1 to 4 pages per document |
| Hard cases | digital pages printed over a full-page letterhead image; scans with a digital scanner stamp (`ocr:scan_with_stray_text`) |
| Ground truth | reference text of every page, scanned/digital label, and for each field its value, gold page, printed quote and character span |

### Metrics

| Metric | Definition |
| --- | --- |
| OCR routing precision / recall | Over pages: "routed to OCR" against "page is a scanned image". |
| CER / WER | Levenshtein distance over characters / words divided by the reference length, after collapsing whitespace. Micro-averaged over pages. |
| Field recall | Share of labelled fields whose printed value (whitespace ignored) appears in the parsed text of its gold page: an upper bound on what the LLM step can extract. |
| Throughput | Pages per second. Text extraction is measured in one process (best of 3). The pipeline is measured in the page pool after warm-up, with cold start, per-page OCR latency inside a worker and peak worker memory reported separately. |

### Results

Command: `uv run docfunnel eval-parse --ocr-engine rapidocr --ocr-engine tesseract --out reports/baseline/parse` (full report: [`reports/baseline/parse/report.md`](reports/baseline/parse/report.md)). Hardware: Apple M4 Pro (12 cores), 24 GB RAM, macOS (Darwin 25.6, arm64), Python 3.12.12; pypdfium2 5.14.0, RapidOCR 3.10.0 with ONNX Runtime 1.31.1, Tesseract 5.5.3 with the `eng` model; 12 worker processes, OCR at 200 dpi.

OCR routing: accuracy 99.3%, precision 98.2%, recall 100.0%. All 56 scanned pages went to OCR. The one false positive is a short last page of a digital invoice printed over a full-page letterhead image, which the "scan with stray text" rule takes for a scan. It costs one unnecessary OCR call; it does not lose text.

| Pages | Engine | CER | WER | Field recall |
| --- | --- | ---: | ---: | ---: |
| digital (78) | text layer | 0.0% | 0.0% | 100.0% |
| scanned light (30) | RapidOCR | 1.6% | 1.9% | 100.0% |
| scanned heavy (26) | RapidOCR | 5.5% | 18.9% | 73.7% |
| scanned light (30) | Tesseract | 6.0% | 14.3% | 90.7% |
| scanned heavy (26) | Tesseract | 37.3% | 75.2% | 27.4% |

| Throughput | Result |
| --- | ---: |
| Text extraction, 1 process: pypdfium2 / pypdf (the previous loader) | 1,745 / 252 pages/s (6.9x) |
| pypdfium2 with OCR decision and line blocks with boxes, 1 process | 905 pages/s |
| Full set, 12 workers, RapidOCR: all pages / OCR pages | 3.05 / 1.3 pages/s |
| Full set, 12 workers, Tesseract: all pages / OCR pages | 25.2 / 10.7 pages/s |
| OCR latency per page inside a worker, p50: RapidOCR / Tesseract | 9.2 / 0.97 s |
| Cold start: spawn 12 workers and load RapidOCR in each | 0.75 s |
| Peak memory of one RapidOCR worker | 1.86 GB |
| Full set, RapidOCR, 1 process x 12 threads (`--workers 1 --ocr-threads 12`) | 1.03 pages/s |

What this shows:

- **Digital pages need no OCR, and the text layer is exact.** CER is 0.0% on all 78 digital pages, and every field printed on them is found.
- **RapidOCR is more accurate, Tesseract is faster.** On heavy scans RapidOCR keeps CER at 5.5% where Tesseract reaches 37.3%, and finds 73.7% of the printed field values against 27.4%. Tesseract is about 8x faster on this machine. The `eng` Tesseract model also reads `ä` as `a` and `ã` as `a`, which counts as errors on DE and BR documents.
- **Heavy scans lose field values even when CER looks low.** WER on heavy scans (18.9%) is much higher than CER (5.5%): a single wrong character breaks a word, and amounts and IDs are single words. A quarter of the field values on heavy scans are not recoverable as printed; this is the slice where a better OCR model or a GPU would pay off.
- **pypdfium2 is 6.9x faster than pypdf on these PDFs**, not the ~30x reported by the py-pdf benchmark. The generated PDFs are simple (standard fonts, no compressed object streams), which favours pypdf. Either way, text extraction is not the bottleneck: OCR is, at 1 to 11 pages/s against hundreds.
- **Rendering at 150 instead of 200 dpi** (`--dpi 150`) gave 1.5 instead of 1.3 OCR pages/s with RapidOCR, with CER 1.3% (light) and 6.9% (heavy). 200 dpi stays the default because heavy scans are where errors matter.

Throughput depends heavily on hardware. CI reports it but gates only quality metrics, plus one relative check in the same job: pypdfium2 must stay at least 3x faster than pypdf.

OCR output is not bit-identical across platforms. Running the CI job in a Linux arm64 container (`python:3.12-slim`, 4 workers) on the same generated set gave the same routing and digital-page results, RapidOCR CER 1.7% (light) and 4.5% (heavy), and field recall 95.1% against 94.2% here; the gate tolerances (1 pp CER, 2 pp field recall) cover this. The x86 GitHub runner has not been checked yet because the repository has no remote.

## Ask the document

Ask mode answers one question about one document and returns the answer with its evidence. Two things are measured on every answer: how many tokens it took, and whether the evidence is real.

```bash
uv run docfunnel ask examples/invoice_multipage.pdf "What is the total amount due?" --retriever hybrid
```

```text
Q: What is the total amount due?
A: 214.490,26 €
   [exact] invoice_multipage:p4:b15-19 p4 (567, 598): 'Gesamtbetrag (EUR) 214.490,26 €'
   context retrieve (hybrid, top 5): 5 of 14 chunks, ~701 of ~1,564 tokens (55% less); 1 call(s), 1,198 in / 32 out tokens, $0.000000, 490 ms
```

The citation says which chunk, page and character span (`page.text[567:598]`) the answer came from. Most of the 490 ms is loading the embedding model on first use. With the default BM25 retriever the same command takes 5 ms, but no word of the English question appears on this German invoice, so nothing matches and the whole document is sent (the question bank below exists for this case). When the evidence does not hold up, the answer is flagged. With the default `fake-mini` provider, this question hits one of its injected faults (a paraphrased "quote"):

```text
Q: What is the line total for item Wartungsvertrag #D526?
A: 14.400,00
   [INVALID] invoice_multipage:p1:b7-48 quote_not_found: 'The answer is 14.400,00'
   review: invalid_citation:quote_not_found:invoice_multipage:p1:b7-48
```

### How it works

- **Chunking** ([`retrieval/chunking.py`](src/docfunnel/retrieval/chunking.py)). Blocks are grouped into visual rows and paragraphs with the same layout rules as the Markdown export. A heading (`3. Fees and Payment`, an all-caps title, `Schedule A`) starts a chunk and names the section of the chunks after it, across pages. A table (a header row followed by rows ending in two or more numbers) gets chunks of its own; a long table is cut between rows into pieces of similar size, and every piece carries the header row as context. Small paragraphs of one section are packed up to a token budget (200 estimated tokens by default). A chunk never crosses a page, so `page.text[start:end] == chunk.text`, and its id is `{doc_id}:p{page}:b{first}-{last}`: the same parse gives the same ids.
- **Retrieval** ([`retrieval/search.py`](src/docfunnel/retrieval/search.py)), built in memory per document, with no vector store. BM25 uses a tokenizer that keeps codes and amounts whole (`inv-2023-82135`, plus its parts), folds accents and strips a few English suffixes. Dense retrieval embeds the chunks with [model2vec](https://github.com/MinishLab/model2vec) `potion-base-8M` (static embeddings: numpy only, 30 MB, about 8,400 chunks/s on one core here). Hybrid fuses both rankings with reciprocal rank fusion (`1 / (60 + rank)`). Chunks are indexed with their section and table header.
- **Context.** `full` sends every chunk; `retrieve` sends the top-k chunks (5 by default) in document order; `auto` sends the whole document when it fits in 2,000 tokens. Both strategies show the same labelled excerpts (`[pdf-002:p2:b3-6 | page 2 | section: 12. Term]`), so they differ only in which chunks are sent. When retrieval matches nothing at all (BM25 with no shared word), the whole document is sent and the result says so.
- **Answer and citations** ([`ask/`](src/docfunnel/ask/)). The model must return `{"answer": str | null, "evidence": [{"chunk_id", "quote"}]}`, sent as a native structured-output schema where the model supports it and validated with pydantic. The call goes through the extractor's retry, repair and fallback loop. Each citation is then checked: the chunk must be one of those shown, and the quote must be in it, verbatim, after folding case, spaces, quotes and dashes, or as a fuzzy match (score of at least 90, at least 12 characters) whose digits are exactly those of the quote, so a quote that changes an amount by one digit is rejected. A valid quote is mapped to its page and character span. An answer without evidence, or with an invalid citation, gets `needs_review` and a reason.
- **Question bank** ([`ask/questions.py`](src/docfunnel/ask/questions.py)). Fixed questions per document type (invoice: number, date, vendor, tax ID, customer, subtotal, tax, total, payment method, payment due days; contract: provider, client, effective date, term, monthly fee, payment terms, notice period, liability cap, governing law). Each has a `retrieval_query` with the labels the pipeline knows for that field in its four locales: an English question and a German invoice ("What is the total amount due?" and `Gesamtbetrag (EUR)`) share no word, so BM25 alone cannot connect them. The model still sees the question as asked. `docfunnel ask --bank invoice` runs the whole bank (one call per question).
- **Offline fake provider.** The `fake` provider has an ask mode too, so CI needs no API key. It is a rule-based reader of the excerpts in the prompt, written for the synthetic templates: it recognises the bank questions and item questions, answers from the excerpts only, and quotes the exact text its rule matched. `fake-mini` also injects faults, keyed on question and document so `full` and `retrieve` see the same ones, at configured rates: malformed JSON (10%; 58 of the 587 questions here, all repaired by the extractor), citations whose quote is not in the cited chunk (8%), and invented answers to unanswerable questions (15%). **It is a test of the harness, not a model:** if retrieval drops the chunk with the answer, it cannot answer, like a model that follows the "excerpts only" rule; but it does not get worse with long or noisy context, as real models do.

### Dataset

`docfunnel generate-pdfs` also writes `qa.jsonl`: 587 questions over the same 50 PDFs, derived from the ground truth, so the answers are correct by construction (the manifest is unchanged, so the parse baseline still applies).

| Kind | Questions | Gold |
| --- | ---: | --- |
| Bank questions | 479 | the printed answer, a typed value (amount, ISO date, integer, text), and the gold page, quote and character span of the evidence |
| Line-item questions (2 per invoice) | 58 | "What is the line total for item Installation #S750?": one row in tables of 12 to 170 rows |
| Unanswerable | 69 | 50 questions from the other document type's bank (an invoice has no governing law) and 19 invoices whose terms do not state a payment period |

### Metrics

| Metric | Definition |
| --- | --- |
| Recall@k, MRR | A gold chunk is a chunk on the gold page that overlaps the gold quote. Recall@k: share of answerable questions with a gold chunk in the top k. Reported with the bank's retrieval query and with the raw question. |
| Exact match, token F1 | Against the printed answer, after SQuAD-style normalization (case, accents, punctuation, articles). |
| Normalized match | Exact match, or the same typed value: `R$ 1.234,50` = `1234.50`, `03/04/2024` read with the document's locale, `thirty days` = 30; text by containment. |
| Not found, hallucination | Unanswerable questions answered `null` (right) or with a value (hallucination). |
| Citation validity | Share of citations whose quote is in the cited, shown chunk. **Grounded answers**: right answer with at least one valid citation. **Page-citation accuracy**: right answers with a valid citation on the gold page. |
| Tokens, cost, latency | Input and output tokens as reported by the provider, cost from the price table, latency per question (retrieval plus LLM). **Projected cost**: the same token counts at the list price of `claude-haiku-5-5` ($0.10 / $0.50 per 1M tokens), because fake models are priced at $0. |

### Results: fake provider only (not a real model)

> **Read this first.** These numbers come from the deterministic **fake provider**, a rule-based reader with injected faults. They measure the pipeline around the model: how much context retrieval removes, whether the evidence survives retrieval, and whether the citation check catches bad citations. **They say nothing about how an LLM answers.** Token counts are the fake provider's estimates of the real prompts (about 4 characters per token). Real-model numbers are pending an API key; the commands are below.

Command: `uv run docfunnel eval-ask` (full report: [`reports/baseline/ask/report.md`](reports/baseline/ask/report.md)); `fake-mini`, reference page text, 200-token chunks, BM25, top 5, bank retrieval queries. Hardware: Apple M4 Pro (12 cores), macOS (Darwin 25.6, arm64), Python 3.12.12.

**Full vs retrieve, same 587 questions:**

| | `full` | `retrieve` | Change |
| --- | ---: | ---: | ---: |
| Input tokens per question | 1,973 | 852 | **-56.8%** |
| Context tokens per question (excerpts only) | 1,188 | 324 | -72.8% |
| Projected cost per 1,000 questions (`claude-haiku-5-5` prices) | $0.2120 | $0.0999 | -$0.1121 |
| Accuracy, all questions | 99.0% | 99.0% | +0.0 pp |
| Normalized match (answerable) / exact match | 100.0% / 100.0% | 100.0% / 100.0% | |
| Hallucination on unanswerable questions | 8.7% | 8.7% | |
| Citation validity | 90.9% (47 invalid of 518) | 90.9% | |
| Gold chunk in the context | 100.0% | 100.0% | |
| Sent the whole document because nothing matched | 0 | 35 questions | |

The 47 invalid citations are the injected ones: with `fake-pro` (no faults, `uv run docfunnel eval-ask --model fake-pro`) citation validity is 100.0% (0 of 518 invalid). Per question, the pipeline overhead is small: retrieval p50 is 0.02 ms and building the BM25 index takes 0.68 ms per document on average.

**Retrieval** (518 answerable questions):

| Retriever | Query | Recall@1 | Recall@3 | Recall@5 | Recall@10 | MRR |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| BM25 | bank retrieval query | 87.8% | 99.4% | 100.0% | 100.0% | 0.94 |
| BM25 | raw question | 62.0% | 73.0% | 77.0% | 77.6% | 0.68 |
| dense (model2vec) | bank retrieval query | 75.1% | 95.2% | 99.2% | 99.8% | 0.85 |
| dense (model2vec) | raw question | 58.9% | 85.7% | 95.4% | 99.2% | 0.74 |
| hybrid (RRF) | bank retrieval query | 84.8% | 98.8% | 99.8% | 100.0% | 0.92 |
| hybrid (RRF) | raw question | 66.0% | 89.6% | 95.8% | 99.4% | 0.79 |

**Retrieve variants** (`uv run docfunnel eval-ask --retriever {bm25,hybrid} --query {bank,question} --top-k {3,5}`; accuracy over all 587 questions, `full` = 99.0% with 1,973 input tokens per question):

| Retriever, query, k | Recall@k | Input tokens per question | Saved vs `full` | Accuracy | vs `full` |
| --- | ---: | ---: | ---: | ---: | ---: |
| BM25, bank query, 5 (default) | 100.0% | 852 | 56.8% | 99.0% | +0.0 pp |
| BM25, bank query, 3 | 99.4% | 739 | 62.5% | 98.5% | -0.5 pp |
| hybrid, bank query, 5 | 99.8% | 931 | 52.8% | 98.8% | -0.2 pp |
| BM25, raw question, 5 | 77.0% | 952 | 51.7% | 90.0% | -9.0 pp |
| hybrid, raw question, 5 | 95.8% | 962 | 51.3% | 95.2% | -3.8 pp |
| hybrid, raw question, 3 | 89.6% | 748 | 62.1% | 89.8% | -9.2 pp |

The chunk budget changes little on these documents (most sections are short): with BM25, the bank query and k = 5, budgets of 100 and 400 tokens saved 61.1% and 54.1% of input tokens at the same 99.0% accuracy (`--chunk-tokens 100` / `400`).

**End to end, from the PDFs** (`uv run docfunnel eval-ask --text-source parse --ocr-engine rapidocr`, report in [`reports/baseline/ask-parse-rapidocr/`](reports/baseline/ask-parse-rapidocr/report.md)): the same questions on the output of the parse stage (text layer, RapidOCR on the 56 scanned pages) instead of the reference text.

| Gold page | Questions | Accuracy, `full` | Accuracy, `retrieve` | Input tokens per question, `full` / `retrieve` |
| --- | ---: | ---: | ---: | ---: |
| digital | 298 | 100.0% | 100.0% | 2,041 / 812 |
| scanned light | 104 | 98.1% | 98.1% | 2,075 / 821 |
| scanned heavy | 116 | 74.1% | 74.1% | 1,765 / 778 |
| unanswerable | 69 | 91.3% | 91.3% | 1,869 / 1,178 |
| **all** | 587 | 93.5% | 93.5% | 1,972 / 850 (-56.9%) |

What this shows (about the pipeline, not about a model):

- **Retrieval cut the input by 56.8% without losing evidence.** With the bank queries, the gold chunk was in the top 5 for every answerable question, so the answers did not change. Going to k = 3 saves 62.5% and starts to drop evidence (-0.5 pp).
- **The query matters more than the retriever.** Asked as written, BM25 finds the gold chunk in the top 5 for 77.0% of questions: English questions about German and Portuguese invoices share no words with the labels. Dense embeddings close most of that gap (95.4%), hybrid gets 95.8%, and the bank's retrieval queries bring BM25 to 100.0%. For free-form questions, use `--retriever hybrid`; for fixed questions, write the retrieval query.
- **Short documents save less.** One-page documents went from 891 to 745 input tokens per question (-16%); four-page documents from 2,456 to 928 (-62%). The instructions and schema cost about 380 tokens per call either way. This is why `--context auto` sends documents under 2,000 tokens whole.
- **Unanswerable questions save less.** When nothing matches the retrieval query, the whole document is sent (35 of the 69 unanswerable questions, and no answerable one), so unanswerable questions cost 1,173 input tokens on average with `retrieve` against 1,869 with `full`.
- **OCR, not retrieval, is where accuracy goes.** From the parsed PDFs, retrieval keeps the same 56.9% saving and the same accuracy as `full`. The loss is on heavy scans (74.1%), where the printed value is misread before any LLM sees it, the same slice where the parse eval found 73.7% field recall.
- **The citation check catches what it should.** All 47 injected bad citations were flagged (`invalid_citation:quote_not_found`), as were all 6 invented answers (`no_evidence`), and none of the `fake-pro` citations were. On the parsed PDFs the same holds with OCR text: 43 invalid of 487 citations, the injected ones.

A real model also degrades with longer or noisier context, and it can paraphrase quotes or cite the wrong chunk without being told to. Those are the effects these runs cannot show, and the reason to run the same eval with an API key.

### Reproduce with a real model

```bash
export ANTHROPIC_API_KEY=...         # or OPENAI_API_KEY / GEMINI_API_KEY
uv run docfunnel eval-ask --provider anthropic --model claude-haiku-5-5 \
  --out reports/ask-claude-haiku-5-5 --workers 4 \
  --record cassettes/ask-claude-haiku-5-5.json     # re-score later with --provider replay
uv run docfunnel eval-ask --provider anthropic --retriever hybrid --query question   # free-form questions
```

## Evaluation: LLM step

The extraction step is scored on short receipts and invoices given as text.

### Dataset

`data/synthetic/receipts.jsonl` contains 60 documents generated by `docfunnel generate-dataset` (seeded; a test checks that the committed file matches the generator). It covers:

| Dimension | Values |
| --- | --- |
| Locales | US (USD, `MM/DD/YYYY`), UK (GBP, VAT), DE (EUR, decimal comma, MwSt), BR (BRL, CNPJ, Pix) |
| Layouts | thermal POS receipt (30), tabular invoice (19), minimal ticket (11) |
| Variants | clean (45), OCR noise such as `T0TAL` or `1O,5O` (8), misprinted totals that *should* be reviewed (7) |
| Hard cases | absent optional fields (tax ID, number, tax, payment), a "Bill to" customer next to the vendor, thousands separators |

### Metrics

| Metric | Definition |
| --- | --- |
| Field accuracy | Share of (document, field) pairs that are right after normalization, over 9 header fields. "Both null" counts as right. |
| Document exact match | All header fields right and line items matched one-to-one (description fuzzy ≥ 0.8, quantity and total exact). |
| Schema compliance | Share of documents that end with a schema-valid result. "First attempt" is the same measure before repair or fallback. |
| Hallucination rate | `hallucinated / (hallucinated + true nulls)`: how often a field that is *not* on the document gets a value. |
| Review precision / recall | Measured against `should_review = misprinted document OR extraction has any error`. |
| Cost, latency | Sum of per-call costs from the price table. p50 and p95 of end-to-end latency per document. |

### Results: fake provider only (not a real model)

> **Read this first.** The numbers below were produced by running the harness with the **deterministic `fake` provider**. That provider is a regex parser written for these templates, with **fault injection**: malformed JSON, schema violations, hard failures and confident hallucinations, each at a fixed rate. The numbers show that the harness and the failure handling work end to end. **They say nothing about how any LLM performs.** No real-model results are published here; to get them, use the commands under "Reproduce with a real model" below.

Command: `uv run docfunnel eval --provider fake --model fake-mini [--fallback fake:fake-pro]` (reports in [`reports/baseline/`](reports/baseline/)).

| Metric | `fake-mini` | `fake-mini` with `fake-pro` fallback |
| --- | ---: | ---: |
| Documents | 60 | 60 |
| Field accuracy (9 header fields) | 96.7% | 98.1% |
| Document exact match | 88.3% | 90.0% |
| Schema compliance, first attempt | 83.3% | 83.3% |
| Schema compliance, final | 98.3% | **100.0%** |
| Hallucination rate | 1.7% | 1.7% |
| Line items F1 | 98.0% | 100.0% |
| Review flag rate | 16.7% | 15.0% |
| Review precision / recall | 100.0% / 71.4% | 100.0% / 69.2% |
| Docs needing a retry / fallback | 16.7% / 0.0% | 16.7% / 1.7% |
| Tokens (input / output) | 63,199 / 8,688 | 64,109 / 8,889 |
| Cost | $0 (fake models are priced at $0) | $0 |
| Latency p50 / p95 | 0.2 / 0.3 ms (harness overhead only) | 0.2 / 0.3 ms |

What the run shows about the system (not about any model):

- **Repair works.** 10 of 60 first answers (16.7%) were malformed or broke the schema. A repair turn fixed every one except the single document where the primary model always fails, and the fallback model recovered that one.
- **Errors cluster where expected.** Clean documents reach 99.8% field accuracy. OCR-noised ones drop to 87.5% field accuracy and 37.5% exact match. Those slices are in the per-run `report.md`.
- **Business rules catch what confidence can't.** All 7 misprinted receipts are flagged (`total_mismatch` or `line_items_total_mismatch`) even though the extraction itself was correct.
- **Review recall is about 70%, and the misses are the useful finding.** They are *confident* hallucinations (for example, an invented `tax` of 1.00 with confidence 0.85 on a minimal ticket that prints only a total) and quietly missed optional fields. Self-reported confidence doesn't catch these. Measuring hallucination against labels, and keeping rules that cross-check fields, is how you find them.

Example regression gate output, comparing the no-fallback run against the baseline (`docfunnel compare`, exit code 1):

```text
| Metric                   | Baseline | Candidate |   Delta | Tolerance | Status     |
| field_accuracy           |    98.1% |     96.7% | -1.5 pp |    1.0 pp | REGRESSION |
| schema_compliance_rate   |   100.0% |     98.3% | -1.7 pp |    0.0 pp | REGRESSION |
| hallucination_rate       |     1.7% |      1.7% | +0.0 pp |    1.0 pp | pass       |
| ...                                                                                 |
```

### Reproduce with a real model

```bash
uv sync --all-extras
export OPENAI_API_KEY=...            # or ANTHROPIC_API_KEY / GEMINI_API_KEY
uv run docfunnel eval --provider openai --model gpt-6-luna \
  --out reports/openai-gpt-6-luna --workers 4 \
  --record cassettes/gpt-6-luna.json         # keep every response for offline re-scoring

# Re-score later with no network or cost, e.g. after changing a metric:
uv run docfunnel eval --provider replay --model gpt-6-luna \
  --cassette cassettes/gpt-6-luna.json --out reports/replay

# Gate a prompt/model change:
uv run docfunnel compare reports/openai-gpt-6-luna/report.json reports/candidate/report.json \
  --max-cost-increase 0.10 --max-p95-latency-increase 0.25
```

Prices come from [`src/docfunnel/pricing.json`](src/docfunnel/pricing.json): standard list prices in USD per 1M tokens, copied from the official OpenAI, Anthropic and Google pricing pages on 2026-11-03. Each entry records its source URL and that date. Where a provider charges more for long prompts, the entry has a `long_context` tier that applies to the whole call above the threshold (Claude Haiku 5.5 above 100K input tokens, GPT-6 models above 272K). Batch and cache discounts are not modelled. Prices change, so re-check the source pages, or point `DOCFUNNEL_PRICING_FILE` at your own table. Models missing from the table are reported with cost "unknown", never as $0.

## Project structure

```text
src/docfunnel/
├── parse/
│   ├── model.py         # ParsedDocument -> Page -> Block: page numbers, char spans, boxes, source
│   ├── pdf.py           # pypdfium2 text layer, page signals, per-page OCR decision
│   ├── ocr.py           # RapidOCR / Tesseract behind one interface, deskewed row assembly
│   ├── pipeline.py      # parse_file, PagePool (page-level process pool), timeouts, error isolation
│   └── markdown.py      # ParsedDocument -> Markdown: page sections, paragraphs, OCR notes
├── retrieval/
│   ├── chunking.py      # page-bounded, layout-aware chunks: sections, table pieces, stable ids, spans
│   ├── search.py        # BM25, dense (cosine) and hybrid (RRF) retrievers, built per document
│   └── embeddings.py    # model2vec static embeddings (optional extra 'retrieve')
├── ask/
│   ├── service.py       # context strategies (full | retrieve | auto), the ask() entry point
│   ├── prompts.py       # labelled excerpts, answer schema; the inverse parser used by the fake provider
│   ├── citations.py     # quote-in-chunk verification (exact / normalized / fuzzy), page + span mapping
│   ├── questions.py     # question bank per document type, with retrieval queries
│   └── schema.py        # AskAnswer (model output), CitationCheck, ContextInfo, AskResult
├── synthetic_pdf.py     # seeded multi-page invoices/contracts -> PDF, scan simulation, ground truth
├── synthetic_qa.py      # question/answer pairs with gold page, quote and span (qa.jsonl)
├── schema.py            # Pydantic contracts: ReceiptExtraction, ExtractionResult, CallRecord
├── normalize.py         # amounts, dates, currencies, identifiers: one definition of "equal"
├── validation.py        # business rules + needs_review decision
├── prompts.py           # system / user / repair prompts, tolerant JSON parsing
├── extractor.py         # retry -> repair -> fallback loop for any pydantic output, cost & latency
├── pricing.py/.json     # price table with sources, check dates and long-context tiers
├── config.py            # env-driven settings, extractor factory
├── providers/           # openai, anthropic, gemini, fake (offline; fake_ask.py for ask mode), replay
├── evals/               # LLM-step eval (dataset, metrics, runner, reports, compare), parse_eval.py, ask_eval.py
├── synthetic.py         # seeded receipt/invoice text generator with ground truth
├── loaders.py           # file -> text for the extractor, through the parse stage
├── api.py               # FastAPI app
├── mcp_server.py        # MCP server with the extract_document and ask_document tools
└── cli.py               # docfunnel parse | extract | ask | eval | eval-parse | eval-ask | compare-* | ...
data/synthetic/          # bundled receipt dataset; generated PDFs go to data/synthetic/pdf (git-ignored)
reports/baseline/        # committed baselines used by the CI gates (LLM step, parse, ask) and local runs
examples/                # sample documents for the quickstart
tests/                   # unit, integration, API, CLI, MCP, SDK-adapter, parse, retrieval, ask and eval tests
```

## Testing

```bash
uv run pytest                      # 335 tests, about 12 s on the machine above, no API keys
uv run pytest --cov=docfunnel      # 96% line coverage
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # typed (mypy --strict) over src/ and tests/; needs all extras
```

- **Unit:** normalization edge cases (separators, locales, ambiguous dates), schema coercion and rejection, every business rule, JSON parsing, metrics (field outcomes, one-to-one line-item matching, percentiles, CER/WER), price lookup and long-context tiers, OCR routing rules, row assembly on skewed scans.
- **Parse stage:** text-layer pages, blocks, spans and boxes; image-only and stray-text pages with and without OCR; RapidOCR and Tesseract on a rendered scan (skipped when the engine is missing); page-level error isolation; the process pool against sequential parsing; Markdown export (row and paragraph grouping, OCR notes, escaping).
- **Synthetic PDFs:** deterministic ground truth, field spans that point at the printed quote, invoice labels that obey the business rules, and rendered PDFs that match the reference text.
- **Extractor:** a scripted provider drives the repair, backoff, transient-error retry, fallback, total-failure and cost-accounting paths, for extraction and for any pydantic output (`run_structured`).
- **Chunking and retrieval:** spans that slice the page exactly, sections carried across pages, long tables cut between rows with balanced pieces and the header kept, text-layer runs of one row kept together, stable ids; the tokenizer, BM25 ranking, RRF fusion, and dense retrieval with a stub embedder. One test loads the real model2vec model; it is skipped when the extra is missing or the model cannot be downloaded (the only test that may use the network).
- **Ask mode:** exact, normalized and fuzzy quote matching (and rejection of a fuzzy match that changes a digit), every citation problem (unknown chunk, chunk not shown, empty quote, quote not found), span mapping back to the page, the prompt round trip, every bank question through the fake provider, fault injection, review reasons, the `auto` strategy and the no-hits fallback.
- **Ask eval:** answer matching (amounts, locale dates, number words, text), gold evidence that points at the printed quote, the question mix, a run on a small generated set with both text sources, the report round trip and the `compare-ask` gate.
- **Provider adapters:** OpenAI, Anthropic and Gemini adapters are tested against stubbed SDK clients: the request built for each model in the capability table (structured output, reasoning effort or thinking level, sampling, token floors), token usage including thinking tokens, refusals, and retryable or non-retryable classification. A second set runs the real SDK clients on a mock HTTP transport and checks the JSON body sent for each default model. None of this touches the network or a live API.
- **Integration:** the full LLM eval through the fake provider, the parse and ask evals on small generated sets, the three regression gates, the FastAPI app (`/extract`, `/ask`) via `TestClient`, the CLI via `CliRunner`, and both MCP tools via `list_tools` and `call_tool`.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs lint, type checking (mypy --strict) and tests (with Tesseract installed), the **LLM eval regression gate** with the fake provider, the **parse eval gate** (regenerates the PDF set, runs RapidOCR on the CPU, compares routing, CER and field recall against the committed baseline), the **ask eval gate** (fake provider, reference text, BM25: recall@k, accuracy, hallucination, citation validity, grounded rate, input tokens per question and the token saving of `retrieve` against the committed baseline; dense and hybrid metrics are skipped because the job does not install the `retrieve` extra), and a Docker build with smoke tests (`extract`, `parse`, `ask`). No job needs an API key or a GPU.

## Limitations & roadmap

Phase 1 is the parse stage and its evaluation; phase 2 (this version) adds chunking, retrieval and ask mode with verified citations, and their evaluation. Known limitations:

- **No real-model numbers yet.** Both LLM-facing evals (extraction and ask) have only been run with the fake provider, and no request has been sent to the OpenAI, Anthropic or Gemini APIs. The adapters follow the providers' current documentation and the installed SDKs (see "What each adapter sends"), but the first real call per provider is still the real test. The ask results above show what retrieval removes and keeps, not how a model reads.
- **The synthetic documents are short.** One to four pages (about 900 to 2,500 input tokens per question with `full`), so the savings from retrieval are moderate; contracts and reports of dozens of pages are where `retrieve` pays off most, and where long-context models degrade. The generator does not produce them yet.
- **The ask questions are templated, and the bank's retrieval queries were written for these templates.** Recall with the bank query (100% at k = 5) is an upper bound; recall with the raw question (77.0% BM25, 95.8% hybrid) is closer to free-form use.
- **Citations are checked, not their meaning.** The check proves that the quote is in the cited chunk, not that it supports the answer; a model can quote the right line and still misread it. Measuring that needs answer labels (as here) or an LLM judge.
- **Extraction still receives flat text.** Ask mode uses chunks and citations; the receipt extractor does not have evidence in its schema yet.
- **Synthetic scans are easier than real ones.** The noise is simulated; real phone photos, thermal receipts and fax artefacts are not covered. There is no public, permissively licensed scan set in the repo yet (CORD v2 and olmOCR-bench subsets are planned).
- **No `garbled` test pages.** The rule for broken text layers (fonts without a Unicode map) exists and is unit-tested, but the generator does not produce such PDFs yet.
- **Lines, not layout.** Blocks are text lines; chunking infers paragraphs, headings and table rows from boxes and text patterns. Multi-column reading order and complex tables need a layout model (Docling as an optional extra, planned).
- **Tesseract runs with the `eng` model only**, which costs it accuracy on German and Portuguese text; `ParseOptions(tesseract_lang="eng+deu+por")` is available when those models are installed.

Next phases:

- **Phase 3: route the document, then read it.**
  - *Classification cascade:* more document types in the generator (bank statements, NDAs, purchase orders, letters, hard negatives such as a proforma vs an invoice); rules, then TF-IDF with logistic regression, then static embeddings (the model2vec model already used for retrieval), and the LLM only when confidence stays low; macro-F1, risk-coverage curves and the tokens avoided. The class picks the question bank and the schema.
  - *Image to a multimodal LLM vs OCR:* for scanned pages, send the page image to a multimodal model instead of OCR text, and compare on the same questions: accuracy (the heavy-scan slice, where OCR loses a quarter of the values), tokens per page and cost, with the router sending only the pages that need it.
  - *Optional agentic reading with LangGraph:* for long documents and multi-step questions, an agent that searches, reads more chunks and follows cross-references, measured against single-shot `retrieve` on the same questions (accuracy vs calls and tokens).
  - Also: real-model runs recorded in cassettes, evidence inside the extraction schema, a quality-vs-cost Pareto chart with per-stage cost and latency, and CORD v2 / olmOCR-bench subsets.
- **Phase 4 (optional): GPU benchmark.** A single, reproducible run of GPU OCR and layout models (Docling, PaddleOCR-VL, olmOCR-2) on the same pages, with price and date recorded, to find which pages (likely the heavy scans) justify a GPU route.

## Author

**Guilherme Fialho**: Data & ML Engineer (GenAI / LLMs). [LinkedIn](https://www.linkedin.com/in/guilherme-cagide-fialho) · [GitHub](https://github.com/gcfialho)

Released under the [MIT License](LICENSE).

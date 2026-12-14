# Ask the document

Ask mode answers one question about one document and returns the answer with its evidence. Two things are measured on every answer: how many tokens it took, and whether the evidence is real.

> Ask mode has been measured with the offline `fake` provider only. The real-model runs in the [proof-of-concept report](evaluation/real-models.md) are about extraction, not ask mode.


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

## How it works

- **Chunking** ([`retrieval/chunking.py`](../src/docfunnel/retrieval/chunking.py)). Blocks are grouped into visual rows and paragraphs with the same layout rules as the Markdown export. A heading (`3. Fees and Payment`, an all-caps title, `Schedule A`) starts a chunk and names the section of the chunks after it, across pages. A table (a header row followed by rows ending in two or more numbers) gets chunks of its own; a long table is cut between rows into pieces of similar size, and every piece carries the header row as context. Small paragraphs of one section are packed up to a token budget (200 estimated tokens by default). A chunk never crosses a page, so `page.text[start:end] == chunk.text`, and its id is `{doc_id}:p{page}:b{first}-{last}`: the same parse gives the same ids.
- **Retrieval** ([`retrieval/search.py`](../src/docfunnel/retrieval/search.py)), built in memory per document, with no vector store. BM25 uses a tokenizer that keeps codes and amounts whole (`inv-2023-82135`, plus its parts), folds accents and strips a few English suffixes. Dense retrieval embeds the chunks with [model2vec](https://github.com/MinishLab/model2vec) `potion-base-8M` (static embeddings: numpy only, 30 MB, about 8,400 chunks/s on one core here). Hybrid fuses both rankings with reciprocal rank fusion (`1 / (60 + rank)`). Chunks are indexed with their section and table header.
- **Context.** `full` sends every chunk; `retrieve` sends the top-k chunks (5 by default) in document order; `auto` sends the whole document when it fits in 2,000 tokens. Both strategies show the same labelled excerpts (`[pdf-002:p2:b3-6 | page 2 | section: 12. Term]`), so they differ only in which chunks are sent. When retrieval matches nothing at all (BM25 with no shared word), the whole document is sent and the result says so.
- **Answer and citations** ([`ask/`](../src/docfunnel/ask/)). The model must return `{"answer": str | null, "evidence": [{"chunk_id", "quote"}]}`, sent as a native structured-output schema where the model supports it and validated with pydantic. The call goes through the extractor's retry, repair and fallback loop. Each citation is then checked: the chunk must be one of those shown, and the quote must be in it, verbatim, after folding case, spaces, quotes and dashes, or as a fuzzy match (score of at least 90, at least 12 characters) whose digits are exactly those of the quote, so a quote that changes an amount by one digit is rejected. A valid quote is mapped to its page and character span. An answer without evidence, or with an invalid citation, gets `needs_review` and a reason.
- **Question bank** ([`ask/questions.py`](../src/docfunnel/ask/questions.py)). Fixed questions per document type (invoice: number, date, vendor, tax ID, customer, subtotal, tax, total, payment method, payment due days; contract: provider, client, effective date, term, monthly fee, payment terms, notice period, liability cap, governing law). Each has a `retrieval_query` with the labels the pipeline knows for that field in its four locales: an English question and a German invoice ("What is the total amount due?" and `Gesamtbetrag (EUR)`) share no word, so BM25 alone cannot connect them. The model still sees the question as asked. `docfunnel ask --bank invoice` runs the whole bank (one call per question).
- **Offline fake provider.** The `fake` provider has an ask mode too, so CI needs no API key. It is a rule-based reader of the excerpts in the prompt, written for the synthetic templates: it recognises the bank questions and item questions, answers from the excerpts only, and quotes the exact text its rule matched. `fake-mini` also injects faults, keyed on question and document so `full` and `retrieve` see the same ones, at configured rates: malformed JSON (10%; 58 of the 587 questions here, all repaired by the extractor), citations whose quote is not in the cited chunk (8%), and invented answers to unanswerable questions (15%). **It is a test of the harness, not a model:** if retrieval drops the chunk with the answer, it cannot answer, like a model that follows the "excerpts only" rule; but it does not get worse with long or noisy context, as real models do.

## Dataset

`docfunnel generate-pdfs` also writes `qa.jsonl`: 587 questions over the same 50 PDFs, derived from the ground truth, so the answers are correct by construction (the manifest is unchanged, so the parse baseline still applies).

| Kind | Questions | Gold |
| --- | ---: | --- |
| Bank questions | 479 | the printed answer, a typed value (amount, ISO date, integer, text), and the gold page, quote and character span of the evidence |
| Line-item questions (2 per invoice) | 58 | "What is the line total for item Installation #S750?": one row in tables of 12 to 170 rows |
| Unanswerable | 69 | 50 questions from the other document type's bank (an invoice has no governing law) and 19 invoices whose terms do not state a payment period |

## Metrics

| Metric | Definition |
| --- | --- |
| Recall@k, MRR | A gold chunk is a chunk on the gold page that overlaps the gold quote. Recall@k: share of answerable questions with a gold chunk in the top k. Reported with the bank's retrieval query and with the raw question. |
| Exact match, token F1 | Against the printed answer, after SQuAD-style normalization (case, accents, punctuation, articles). |
| Normalized match | Exact match, or the same typed value: `R$ 1.234,50` = `1234.50`, `03/04/2024` read with the document's locale, `thirty days` = 30; text by containment. |
| Not found, hallucination | Unanswerable questions answered `null` (right) or with a value (hallucination). |
| Citation validity | Share of citations whose quote is in the cited, shown chunk. **Grounded answers**: right answer with at least one valid citation. **Page-citation accuracy**: right answers with a valid citation on the gold page. |
| Tokens, cost, latency | Input and output tokens as reported by the provider, cost from the price table, latency per question (retrieval plus LLM). **Projected cost**: the same token counts at the list price of `claude-haiku-5-5` ($0.10 / $0.50 per 1M tokens), because fake models are priced at $0. |

## Results: fake provider only (not a real model)

> **Read this first.** These numbers come from the deterministic **fake provider**, a rule-based reader with injected faults. They measure the pipeline around the model: how much context retrieval removes, whether the evidence survives retrieval, and whether the citation check catches bad citations. **They say nothing about how an LLM answers.** Token counts are the fake provider's estimates of the real prompts (about 4 characters per token). Real-model numbers are pending an API key; the commands are below.

Command: `uv run docfunnel eval-ask` (full report: [`reports/baseline/ask/report.md`](../reports/baseline/ask/report.md)); `fake-mini`, reference page text, 200-token chunks, BM25, top 5, bank retrieval queries. Hardware: Apple M4 Pro (12 cores), macOS (Darwin 25.6, arm64), Python 3.12.12.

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

**End to end, from the PDFs** (`uv run docfunnel eval-ask --text-source parse --ocr-engine rapidocr`, report in [`reports/baseline/ask-parse-rapidocr/`](../reports/baseline/ask-parse-rapidocr/report.md)): the same questions on the output of the parse stage (text layer, RapidOCR on the 56 scanned pages) instead of the reference text.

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

## Reproduce with a real model

```bash
export ANTHROPIC_API_KEY=...         # or OPENAI_API_KEY / GEMINI_API_KEY
uv run docfunnel eval-ask --provider anthropic --model claude-haiku-5-5 \
  --out reports/ask-claude-haiku-5-5 --workers 4 \
  --record cassettes/ask-claude-haiku-5-5.json     # re-score later with --provider replay
uv run docfunnel eval-ask --provider anthropic --retriever hybrid --query question   # free-form questions
```

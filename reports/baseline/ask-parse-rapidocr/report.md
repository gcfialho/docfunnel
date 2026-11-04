# Ask eval: `fake-mini, parse stage (pypdfium2 + RapidOCR)`

- Created: 2026-11-04T11:54:18+00:00; docfunnel 0.1.0
- Dataset: `data/synthetic/pdf` (manifest sha256 `930684d54d91`, QA sha256 `e1518e702554`)
- 587 questions (518 answerable) over 50 documents; text from: pypdfium2@5.14.0 | pypdfium2@5.14.0+rapidocr@3.10.0
- Provider `fake:fake-mini`; chunks: 711, budget 200, mean 84.6 tokens; retrieve = `bm25` top 5, searching with the bank retrieval query
- Projected cost at the list price of `claude-haiku-5-5` (token estimates x price; not a bill)
- Hardware: Apple M4 Pro, 12 cores, Darwin 25.6.0 (arm64), Python 3.12.12

> **Fake provider.** Answers come from a rule-based reader of the excerpts (`docfunnel.providers.fake_ask`), with injected faults. The numbers measure the harness (retrieval, context size, citation checks), not any LLM.

## Full vs retrieve

| | full | retrieve | change |
| --- | ---: | ---: | ---: |
| Input tokens per question | 1,972 | 850 | -56.9% |
| Projected cost per 1k questions | $0.2114 | $0.0992 | $-0.1122 |
| Accuracy (all questions) | 93.5% | 93.5% | +0.0 pp |

## Retrieval

Gold chunk = a chunk on the gold page that overlaps the gold quote.

| Retriever | Query | Questions | Recall@1 | Recall@3 | Recall@5 | Recall@10 | MRR | Index ms (mean/doc) | Search ms (p50) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| bm25 | bank | 496 | 86.9% | 98.8% | 99.4% | 99.4% | 0.9289 | 1.762 | 0.02 |
| bm25 | question | 496 | 61.3% | 73.4% | 77.4% | 78.0% | 0.6738 | 1.762 | 0.017 |
| dense | bank | 496 | 75.0% | 94.8% | 99.0% | 99.8% | 0.8498 | 8.5 | 0.157 |
| dense | question | 496 | 58.7% | 84.1% | 95.0% | 99.2% | 0.7311 | 8.5 | 0.15 |
| hybrid | bank | 496 | 84.9% | 98.6% | 99.8% | 100.0% | 0.9186 | 8.494 | 0.194 |
| hybrid | question | 496 | 65.3% | 88.7% | 95.8% | 99.4% | 0.7816 | 8.494 | 0.197 |

## Answers

| Metric | full | retrieve |
| --- | ---: | ---: |
| Questions (answerable / not) | 518 / 69 | 518 / 69 |
| Exact match (answerable) | 93.6% | 93.6% |
| Normalized match (answerable) | 93.8% | 93.8% |
| Token F1 (answerable) | 93.8% | 93.8% |
| Answered 'not found' (answerable) | 5.2% | 5.2% |
| Not found correctly (unanswerable) | 91.3% | 91.3% |
| Hallucination (unanswerable) | 8.7% | 8.7% |
| Overall accuracy | 93.5% | 93.5% |
| Gold chunk in context | 100.0% | 100.0% |
| Citation validity | 91.2% (43 invalid of 487) | 91.2% (43 invalid of 487) |
| Grounded answers | 85.5% | 85.5% |
| Page-citation accuracy | 91.1% | 91.1% |
| Flagged for review | 9.0% | 9.0% |
| Retrieval fell back to full (no hits) | 0 | 38 |
| Calls (repairs) | 645 (58) | 645 (58) |
| Context tokens per question (estimate) | 1,180 | 321 |
| Input / output tokens | 1,157,567 / 16,622 | 498,923 / 16,630 |
| Cost (price table) | $0.0000 | $0.0000 |
| Projected cost per 1k questions | $0.2114 | $0.0992 |
| Latency p50 / p95 | 0.125 / 0.587 ms | 0.083 / 0.246 ms |
| Retrieval p50 | 0.001 ms | 0.023 ms |

### By document type

| Document type | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| contract | 92.9% (n=210) | 2,308 | 92.9% (n=210) | 862 |
| invoice | 93.9% (n=377) | 1,785 | 93.9% (n=377) | 843 |

### By question kind

| Question kind | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| bank | 93.7% (n=479) | 2,012 | 93.7% (n=479) | 784 |
| item | 93.1% (n=58) | 1,687 | 93.1% (n=58) | 1,040 |
| negative | 92.0% (n=50) | 1,920 | 92.0% (n=50) | 1,261 |

### By pages per document

| Pages per document | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| 1 | 90.8% (n=65) | 896 | 90.8% (n=65) | 737 |
| 2 | 95.7% (n=184) | 1,721 | 95.7% (n=184) | 825 |
| 3 | 91.3% (n=208) | 2,228 | 91.3% (n=208) | 859 |
| 4 | 95.4% (n=130) | 2,455 | 95.4% (n=130) | 927 |

### By gold page (none: unanswerable)

| Gold page (none: unanswerable) | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| digital | 100.0% (n=298) | 2,041 | 100.0% (n=298) | 812 |
| none | 91.3% (n=69) | 1,869 | 91.3% (n=69) | 1,178 |
| scanned_heavy | 74.1% (n=116) | 1,765 | 74.1% (n=116) | 778 |
| scanned_light | 98.1% (n=104) | 2,075 | 98.1% (n=104) | 821 |

# Ask eval: `baseline: fake-mini, reference text`

- Created: 2026-11-04T11:52:47+00:00; docfunnel 0.1.0
- Dataset: `data/synthetic/pdf` (manifest sha256 `930684d54d91`, QA sha256 `e1518e702554`)
- 587 questions (518 answerable) over 50 documents; text from: reference text
- Provider `fake:fake-mini`; chunks: 675, budget 200, mean 89.8 tokens; retrieve = `bm25` top 5, searching with the bank retrieval query
- Projected cost at the list price of `claude-haiku-5-5` (token estimates x price; not a bill)
- Hardware: Apple M4 Pro, 12 cores, Darwin 25.6.0 (arm64), Python 3.12.12

> **Fake provider.** Answers come from a rule-based reader of the excerpts (`docfunnel.providers.fake_ask`), with injected faults. The numbers measure the harness (retrieval, context size, citation checks), not any LLM.

## Full vs retrieve

| | full | retrieve | change |
| --- | ---: | ---: | ---: |
| Input tokens per question | 1,973 | 852 | -56.8% |
| Projected cost per 1k questions | $0.2120 | $0.0999 | $-0.1121 |
| Accuracy (all questions) | 99.0% | 99.0% | +0.0 pp |

## Retrieval

Gold chunk = a chunk on the gold page that overlaps the gold quote.

| Retriever | Query | Questions | Recall@1 | Recall@3 | Recall@5 | Recall@10 | MRR | Index ms (mean/doc) | Search ms (p50) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| bm25 | bank | 518 | 87.8% | 99.4% | 100.0% | 100.0% | 0.9361 | 0.682 | 0.017 |
| bm25 | question | 518 | 62.0% | 73.0% | 77.0% | 77.6% | 0.6751 | 0.682 | 0.014 |
| dense | bank | 518 | 75.1% | 95.2% | 99.2% | 99.8% | 0.8519 | 0.844 | 0.128 |
| dense | question | 518 | 58.9% | 85.7% | 95.4% | 99.2% | 0.7369 | 0.844 | 0.134 |
| hybrid | bank | 518 | 84.8% | 98.8% | 99.8% | 100.0% | 0.9184 | 1.49 | 0.16 |
| hybrid | question | 518 | 66.0% | 89.6% | 95.8% | 99.4% | 0.7883 | 1.49 | 0.152 |

## Answers

| Metric | full | retrieve |
| --- | ---: | ---: |
| Questions (answerable / not) | 518 / 69 | 518 / 69 |
| Exact match (answerable) | 100.0% | 100.0% |
| Normalized match (answerable) | 100.0% | 100.0% |
| Token F1 (answerable) | 100.0% | 100.0% |
| Answered 'not found' (answerable) | 0.0% | 0.0% |
| Not found correctly (unanswerable) | 91.3% | 91.3% |
| Hallucination (unanswerable) | 8.7% | 8.7% |
| Overall accuracy | 99.0% | 99.0% |
| Gold chunk in context | 100.0% | 100.0% |
| Citation validity | 90.9% (47 invalid of 518) | 90.9% (47 invalid of 518) |
| Grounded answers | 90.9% | 90.9% |
| Page-citation accuracy | 90.9% | 90.9% |
| Flagged for review | 9.0% | 9.0% |
| Retrieval fell back to full (no hits) | 0 | 35 |
| Calls (repairs) | 645 (58) | 645 (58) |
| Context tokens per question (estimate) | 1,188 | 324 |
| Input / output tokens | 1,158,231 / 17,296 | 499,935 / 17,306 |
| Cost (price table) | $0.0000 | $0.0000 |
| Projected cost per 1k questions | $0.2120 | $0.0999 |
| Latency p50 / p95 | 0.085 / 0.224 ms | 0.071 / 0.125 ms |
| Retrieval p50 | 0.001 ms | 0.02 ms |

### By document type

| Document type | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| contract | 99.5% (n=210) | 2,325 | 99.5% (n=210) | 857 |
| invoice | 98.7% (n=377) | 1,777 | 98.7% (n=377) | 849 |

### By question kind

| Question kind | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| bank | 99.6% (n=479) | 2,014 | 99.6% (n=479) | 784 |
| item | 100.0% (n=58) | 1,680 | 100.0% (n=58) | 1,063 |
| negative | 92.0% (n=50) | 1,922 | 92.0% (n=50) | 1,255 |

### By pages per document

| Pages per document | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| 1 | 100.0% (n=65) | 891 | 100.0% (n=65) | 745 |
| 2 | 100.0% (n=184) | 1,709 | 100.0% (n=184) | 835 |
| 3 | 99.5% (n=208) | 2,243 | 99.5% (n=208) | 852 |
| 4 | 96.2% (n=130) | 2,456 | 96.2% (n=130) | 928 |

### By gold page (none: unanswerable)

| Gold page (none: unanswerable) | full accuracy | full tokens/q | retrieve accuracy | retrieve tokens/q |
| --- | ---: | ---: | ---: | ---: |
| digital | 100.0% (n=298) | 2,035 | 100.0% (n=298) | 818 |
| none | 91.3% (n=69) | 1,869 | 91.3% (n=69) | 1,173 |
| scanned_heavy | 100.0% (n=116) | 1,767 | 100.0% (n=116) | 776 |
| scanned_light | 100.0% (n=104) | 2,094 | 100.0% (n=104) | 819 |

# IBM MTRAG Human Govt retrieval benchmark

This benchmark measures the WenShu `BM25Index` component over the full official Govt release. IBM built Govt from publicly reachable pages around `.gov` and `.mil` seed sites, covering services and guidance in areas including veterans' affairs, parks, and motor vehicles. The corpus consists of 7,661 source documents and 49,607 official passages. These are counts from the archives pinned in [sources.json](sources.json). IBM's GitHub corpus table lists 8,578 documents and 72,422 passages in the Govt row, while the paper's Govt row and Appendix B.1 agree with the archive counts. [Pinned IBM corpus README](https://github.com/IBM/mt-rag-benchmark/blob/e0970de1b1207c2a9506adf238e6e1a22037e38a/corpora/README.md), [Katsis et al., TACL 2025](https://aclanthology.org/2025.tacl-1.36/)

## Reproduce

Run from the project root with Python 3.11 or newer and `jieba==0.42.1`. The baseline ran with Python 3.12. The data manifest pins the IBM Git revision and SHA-256 of every download. Specify a data cache outside the project checkout. Omit `--fetch` to require local inputs and run offline.

```powershell
$govtCache = Join-Path $env:LOCALAPPDATA 'wenshu-bench/govt'
py -3.12 benchmarks/mtrag-govt/benchmark.py --cache $govtCache --output (Join-Path $govtCache 'rerun') --fetch
py -3.12 -m unittest discover -s benchmarks/mtrag-govt -v
```

`--smoke` evaluates three query IDs at the start, middle and end of sorted ID order against the full index. The default evaluates all 201. The stock implementation tokenizes the full corpus and scans the index once per distinct query ID in each mode. Progress is printed to stderr. Use a separate output directory to retain the frozen baseline. Each summary records the SHA-256 of the project `bm25.py` used during that run.

## Protocol

- Index the official passage `text` as `content` and its `title` as `source_name`, preserving archive order. Call the project's `BM25Index.index` and `BM25Index.search` directly with their default BM25 parameters. Keep all lexical hits to compute complete ranks. WenShu's document parsing, ingestion, hybrid retrieval, query rewriting, answer generation, and service latency are outside the measurement.
- Evaluate all 201 Qrels query IDs for each variant. The pinned reference task metadata confirms that these cover all 177 `ANSWERABLE` and all 24 `PARTIAL` Govt tasks. The 12 `UNANSWERABLE` and one `CONVERSATIONAL` Govt tasks have no positive retrieval labels. There are 521 grade-1 query–passage pairs across 407 unique official passages, each resolving by exact corpus ID. The qrels and answerability labels are used only to score and group results. [IBM human retrieval format](https://github.com/IBM/mt-rag-benchmark/blob/e0970de1b1207c2a9506adf238e6e1a22037e38a/mtrag-human/retrieval_tasks/README.md)
- `last_turn` sends only the released last-user-turn text. `ibm_rewrite` sends IBM's released standalone rewrite for that task. Both take text verbatim from the corresponding official JSONL. IBM describes generating its rewrites with Mixtral 8×7B Instruct using conversation history. The benchmark calls no external models. [MTRAG paper, Appendix C.1](https://aclanthology.org/anthology-files/pdf/tacl/2025.tacl-1.36.pdf#page=18)
- Govt's IDs have the form `document_id-start-end`. The qrel IDs match the full passage-level IDs in the pinned release. Passage scoring preserves both offset fields. Document scoring removes the suffix and assigns a document its position in the passage ranking after keeping only its first occurrence. This measures the ability to locate labelled source documents and gives credit for any hit from that document.
- Compare against a deterministic negative control that rotates query IDs by half the list length within each mode, requires a different conversation, and evaluates the resulting ranking against the original query's labels. Some different conversations can overlap in subject matter. Empty and out-of-vocabulary queries must return zero hits. These controls check retrieval and scoring alignment.

`full-summary.json` reports macro recall (mean fraction of relevant IDs retrieved per query) and hit rate (fraction of queries with at least one relevant ID) at ranks 1, 5, 10, 20 and 100. It includes the corresponding counts, mean reciprocal rank across the full lexical ranking, and MRR@10. Unranked labels contribute zero reciprocal rank and stay in the recall denominator. The summary also splits metrics by first turn versus follow-up and by answerability. `full-ranks.jsonl` stores each query ID, which query supplied the retrieval text, result counts, the labelled IDs and their ranks, and explicit `null` for unranked labels. Labels reflect IBM's judgments, so valid unjudged matches can receive no credit.

## Full-corpus retrieval results

| Query text | Passage macro recall@10 | Passage hit@10 | Passage MRR | Source macro recall@10 | Source hit@10 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Last user turn | 32.77% | 95/201 | 0.3013 | 48.52% | 117/201 |
| IBM rewrite | 41.17% | 118/201 | 0.3584 | 59.55% | 142/201 |

The first-turn passage recall@10 is 55.20% in both modes across 25 queries. On the 176 later turns, passage recall@10 rises from 29.58% to 39.18%. Across all turns, the supplied rewrite gains 31 top-ten passage hits and loses eight. The rotated controls have zero top-ten passage hits in both modes. Empty and out-of-vocabulary queries produce zero BM25 candidates.

The stock scan and the postings index produced byte-identical rank files for all 804 query and control records. These records contain the full-list positions of every positive passage and source plus each query's candidate counts. The common rank file has SHA-256 `4c893bf62200286706bbe0b1c4ef592afec7f17f4d90eae6c1123d85e24d8410`. The summaries match except for the implementation source hashes. [Stock summary](results/full-summary.json), [postings summary](results/postings-summary.json), [common ranked judgments](results/full-ranks.jsonl)

## Paired warm search timings

The benchmark bundles the exact 5.7 kB lexical scanning module from rc1 in [stock_bm25.py](stock_bm25.py). With the same verified external data cache, run the following comparison. The script verifies the stock source hash, checks the complete ranking and scores on 12 queries, and alternates the two engines when timing their top-five search. [Measured timings, rank digests and environment](results/lexical-paired.json)

```powershell
py -3.12 benchmarks/mtrag-govt/compare_lexical.py --cache $govtCache --report (Join-Path $govtCache 'paired.json')
```

## Public SDK pilot

```powershell
py -3.12 benchmarks/mtrag-govt/sdk_pilot.py --cache $govtCache --output (Join-Path $govtCache 'sdk-rerun')
```

The pilot uses the project's normal local startup importer and the public `wenshu.DocumentClient` on a real loopback HTTP socket. It uses memory storage, offline extractive replies, and 256-dimensional local hash embeddings to bound the in-memory vectors. It first checks the active document IDs and chunk count through the authenticated documents API. Every question starts a fresh SDK session in the `support` collection. The pilot checks unauthenticated rejection and records what the application returns for the out-of-vocabulary control.

The sample is the first 1,000 distinct official document IDs ordered by SHA-256 of `mtrag-govt-sdk-v1/` plus the document ID, with ID order as the tiebreaker. The query labels play no role in sampling. Each selected source is materialized as an external UTF-8 text file with its IBM title, if present, followed by its document text. After the project performs its usual cleaning and chunking, scoring uses the first citation for each source document in the API reply. Passage offsets belong to IBM's original passage segmentation, so the pilot reports source-level citation recall only.

The two query variants each issue 201 requests. The citation-recall denominator includes the 36 queries with at least one labelled source in the slice. Of those, 11 retain every labelled source and 25 retain some. Another 165 queries have no judged positive source in the slice and still count toward request success and citation coverage. `sdk-documents.txt` is the document allowlist, and `sdk-ranks.jsonl` contains only official IDs and diagnostic fields. A citation from outside the allowlist or `support` increments an error count without saving its content.

The public API returned 1,000 active source documents and 15,143 runtime chunks. All 402 scored requests succeeded with `extractive` status and zero out-of-collection citations. Unauthenticated chat returned HTTP 401, and the authenticated out-of-vocabulary query returned zero citations.

| Query text | At least one labelled source cited | Mean fraction of in-slice labelled sources cited | Source citation MRR |
| --- | ---: | ---: | ---: |
| Last user turn | 11/36 | 29.17% | 0.2500 |
| IBM rewrite | 16/36 | 41.67% | 0.3472 |

| Labelled sources in the slice | Last-turn hit rate | Rewrite hit rate | Both hit | Last turn only | Rewrite only | Neither hit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| All labelled sources, 11 queries | 6/11 (54.55%) | 7/11 (63.64%) | 6 | 0 | 1 | 4 |
| Some labelled sources, 25 queries | 5/25 (20.00%) | 9/25 (36.00%) | 5 | 0 | 4 | 16 |
| Combined, 36 queries | 11/36 (30.56%) | 16/36 (44.44%) | 11 | 0 | 5 | 20 |

The paired counts compare citation relevance to the released IBM source labels. Each query contributes one hit when at least one of its in-slice labelled documents appears among the returned citations.

The saved pilot results are [the summary](results/sdk-summary.json), [citation ranks](results/sdk-ranks.jsonl), and [source ID allowlist](results/sdk-documents.txt).

## Taiwan official corpus access

On 2026-12-04, the government catalogue identified dataset 18290 as the Ministry of Justice Information Bureau's `中文法規_命令資料檔下載` and listed the Open Government Data License v1.0 with source attribution. The Ministry of Justice separately documents that individual agencies publish `行政規則` through distributed databases. [Government catalogue dataset 18290](https://data.gov.tw/dataset/18290), [official license](https://data.gov.tw/license), [Ministry of Justice FAQ](https://www.moj.gov.tw/2204/2528/2634/2643/16947/)

The requested JSON endpoint and the catalogue-linked XML ZIP both terminated the TLS handshake in this environment. A direct connection to the JSON endpoint timed out. The access check ended before any archive was available to hash, sample, or evaluate. [Official JSON endpoint](https://law.moj.gov.tw/api/ch/order/json), [catalogue-linked XML ZIP](https://sendlaw.moj.gov.tw/PublicData/GetFile.ashx?AuData=CM&DType=XML)

## Data and attribution

IBM's pinned repository lists Apache License 2.0. The Govt archives contain text collected from many source websites. The IBM repository license is distinct from the rights that may attach to particular underlying site content. This benchmark fetches the release into an external local cache and keeps only source references, hashes, identifiers, ranks, and aggregate metrics in the project. The MTRAG paper is published under CC BY 4.0. [Pinned IBM LICENSE](https://github.com/IBM/mt-rag-benchmark/blob/e0970de1b1207c2a9506adf238e6e1a22037e38a/LICENSE), [Katsis et al., TACL 2025](https://aclanthology.org/2025.tacl-1.36/)

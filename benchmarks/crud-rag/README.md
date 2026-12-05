# CRUD-RAG Chinese retrieval evaluation

This benchmark measures whether the top five retrieved corpus units contain the
complete source excerpts provided with a CRUD-RAG question. It runs the lexical
retriever without an LLM. It uses all 48 files in the official retrieval
directory and all 2,394 questions from the paper's Read split. The data are
fetched into an external working directory. [Upstream code and data](https://github.com/IAAR-Shanghai/CRUD_RAG/tree/1aace383994e1f68efa12cf2a8e2dadfb4102ceb)

## Reproduce

Run from the project root. Python 3.12, jieba 0.42.1, NumPy 2.4.2, SciPy 1.17.1
and pyahocorasick 2.3.1 were used in the recorded run.
On Windows PowerShell, replace `python` with `py -3.12`, `curl` with
`curl.exe`, and the example paths with quoted local paths. The initial
index and SQLite batch cache can both be placed outside the source checkout.

```sh
git clone --filter=blob:none --sparse https://github.com/IAAR-Shanghai/CRUD_RAG.git /path/to/crud-data
git -C /path/to/crud-data checkout --detach 1aace383994e1f68efa12cf2a8e2dadfb4102ceb
git -C /path/to/crud-data sparse-checkout set data/80000_docs data/crud_split
python -m pip install jieba==0.42.1 numpy==2.4.2 scipy==1.17.1 pyahocorasick==2.3.1
python -m unittest discover -s benchmarks/crud-rag -v
python benchmarks/crud-rag/benchmark.py --corpus /path/to/crud-data/data/80000_docs --split /path/to/crud-data/data/crud_split/split_merged.json --cache /path/to/index --out /path/to/dev --partition dev
python benchmarks/crud-rag/benchmark.py --corpus /path/to/crud-data/data/80000_docs --split /path/to/crud-data/data/crud_split/split_merged.json --cache /path/to/index --out /path/to/holdout --partition holdout
```

Cache the index once and use the same cache for both runs. The runner checks
the Git tree hash of the complete corpus and the SHA-256 of the paper split. The
cache manifest records the source hash of the project BM25 implementation and
the jieba version. Ranking uses the project's tokens, term frequencies, BM25
defaults and stable tie order. NumPy performs the posting-list arithmetic.

The full rankings for 64 deterministic development questions on 609 sampled
corpus lines matched the Python implementation across all 38,569 candidates,
including their scores. Reproduce this check with the command below.
[Parity record](results/lexical-parity.json)

```sh
python benchmarks/crud-rag/check_parity.py --corpus /path/to/crud-data/data/80000_docs --split /path/to/crud-data/data/crud_split/split_merged.json
```

## What counts as evidence

Each nonempty physical line is one retrievable unit. The corpus has 86,834 such
lines in the news shards and 5,130 in the additional hallucination shards. The
unit's ID is its zero-based ordinal in lexically sorted shard name and line
order. The upstream application instead loads each file into LlamaIndex and
uses its configurable node parser. This repository's line-level retrieval
metric is a project diagnostic. The official answer evaluation uses its own
generation and scoring pipeline. [Upstream retrieval implementation](https://github.com/IAAR-Shanghai/CRUD_RAG/blob/1aace383994e1f68efa12cf2a8e2dadfb4102ceb/src/retrievers/base.py)

The evaluator searches for every complete gold excerpt as a contiguous string
in the released text after ignoring whitespace. A reference can span adjacent
lines. If the same excerpt occurs at several positions, any complete occurrence
counts. All lines intersecting that occurrence must appear in the first five.
Files can only be joined at the numbered seam of the same named shard series.
Titles, the question text, semantic similarity, and reference answers play no
role in matching. The retriever receives the question alone.

The complete split has 3,065 distinct whitespace-normalized source excerpts.
2,243 could be mapped, 135 have multiple occurrences, and 1,025 are recoverable
only across multiple lines. None required crossing a shard boundary.
The number of questions with all source excerpts mapped is 0/800 single-source,
785/797 two-source and 777/797 three-source. Full-corpus exact-evidence recall
for single-source questions is undefined. The scorer records an unmappable
question in the coverage audit and excludes it from the mapped-only denominator.

`ranks.jsonl` saves top-32 row IDs and scores, every alternative occurrence
for each excerpt and the question ID (task name and zero-based position). The
summary reports three denominators for each stratum: total questions, fully
mapped questions, and questions on which an oracle could fit all evidence into
five lines. The latter makes the effect of corpus segmentation observable.
It also reports a stratum in which every source has an occurrence within one line.

## Development results

Questions with the same upstream event use the same partition. The first eight
hex digits of SHA-256 over `crud-topic-v1:` plus the event are interpreted as a
number. The development partition contains events for which this number modulo
four is zero. The remaining events are reserved for confirmation.

| Source excerpts required | Development questions | Fully mapped | Oracle can cover within five lines | BM25 covers all excerpts in top five |
| --- | ---: | ---: | ---: | ---: |
| One | 191 | 0 | 0 | Undefined |
| Two | 190 | 189 | 189 | 45/189 |
| Three | 190 | 188 | 180 | 20/188 |

The development summary includes every denominator and the number of source
units covered. [Saved summary](results/lexical-dev.json)

A development experiment reranked the top 32 by normalized BM25 plus mean
TF-IDF cosine similarity to the leading BM25 hits. The grid used one, two or
three leading rows and weights of 0.35, 0.7 and 1.2, along with unmodified BM25.
Equal weight was given to mapped two- and three-source success rates. The best
setting (one seed, weight 0.35) produced 43/189 and 22/188. It recovered two
three-source questions and lost two two-source questions. This experiment
did not justify changing the default or evaluating the treatment on holdout.
[Grid and paired changes](results/feedback-dev.json)

```sh
python benchmarks/crud-rag/feedback.py --ranks /path/to/dev/ranks.jsonl --cache /path/to/index --out /path/to/dev/feedback.json --rule /path/to/new-rule.json
```

## Late semantic reranking

`dense.py` reranks the saved top-32 BM25 candidates with a local ONNX encoder.
The pinned files below are sufficient for CPU inference. No model API key is
needed. Reuse the lexical ranks from the commands above.

```sh
python -m pip install onnxruntime==1.20.1 tokenizers==0.22.2
curl -fL https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/onnx/model_quantized.onnx -o /path/to/model.onnx
curl -fL https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/tokenizer.json -o /path/to/tokenizer.json
python benchmarks/crud-rag/dense.py --corpus /path/to/crud-data/data/80000_docs --split /path/to/crud-data/data/crud_split/split_merged.json --ranks /path/to/dev/ranks.jsonl /path/to/holdout/ranks.jsonl --graph /path/to/model.onnx --tokenizer /path/to/tokenizer.json --cache /path/to/bge-batches.sqlite --out /path/to/bge-results
```

The runner validates the graph and tokenizer hashes. Texts are truncated to 256
tokens, pooled at CLS and L2 normalized. Only questions get the Chinese retrieval
instruction. Passage vectors are cached in float16, query vectors in float32.
The score is BM25 divided by the highest shortlist BM25 score, plus 0.5 times
the shortlist min–max normalized float32 cosine similarity. Stable ties retain
BM25 order. The denominator for a constant cosine range is bounded at 1e-8.
The same strict gold-span criterion is applied to both rankings.

The cleaned reproduction groups the union of candidate texts in batches of
eight sorted by character length and row ID. Query batches are sorted by
prefixed text length and question hash. The encoder uses dynamic int8
quantization, so the other texts in a batch can alter a vector. Resume the same
command to reuse completed batches by exact input digests, batch membership and
encoder profile. The initial exploratory run encoded some corpus rows before
forming the shortlist and had different batch membership. Byte-identical
embeddings across those two schedules or CPU environments are not assumed.

`summary.json` records input hashes, runtime versions, cache reuse, mapped
denominators and the paired gains/losses. `pairs.jsonl` gives the actual top-five
IDs and evidence coverage of each query. These are retrieval results; evaluating
the generated answer and its citations requires a separate end-to-end run.

## Public SDK citation pilot

`sdk_eval.py` imports the selected articles through the standard local application
and sends every question through an authenticated `DocumentClient.ask`. Use the
backend dependencies and the local ONNX files from the previous section. The
second command expects `model.onnx` and `tokenizer.json` in `/path/to`.

```sh
python benchmarks/crud-rag/sdk_eval.py --split /path/to/crud-data/data/crud_split/split_merged.json --per-group 25 --distractors 200 --partition both --output /path/to/sdk-hash.json
python benchmarks/crud-rag/sdk_eval.py --split /path/to/crud-data/data/crud_split/split_merged.json --per-group 25 --distractors 200 --partition both --embedding-directory /path/to --output /path/to/sdk-bge.json
```

The 150 questions cover 25 single-, two-, and three-document tasks in each of two
event-disjoint partitions. The shared collection contains the source articles
required by those tasks plus 200 distractors, for 486 distinct articles. Each
question starts a fresh SDK session. The score counts questions whose returned
citations include **every distinct reference article**. It measures source
coverage on this selected collection. Correctness of the answer itself needs a
separate judgment.

| Partition | Runtime | One source | Two sources | Three sources | All |
| --- | --- | ---: | ---: | ---: | ---: |
| Development | BM25 + hash embeddings | 25/25 | 15/25 | 6/25 | 46/75 |
| Development | BM25 + local BGE | 25/25 | 16/25 | 5/25 | 46/75 |
| Holdout | BM25 + hash embeddings | 25/25 | 18/25 | 7/25 | 50/75 |
| Holdout | BM25 + local BGE | 25/25 | 19/25 | 8/25 | 52/75 |

On the holdout, two questions gained complete citations and none lost them.
The paired difference was +2.67 percentage points. The event-bootstrap 95%
interval was 0.00 to +6.58 points. Each profile also passed 13 separate checks
using two collections with conflicting receipts, two department-bound accounts,
and an unrestricted reader. The report includes missing source IDs, inline
reference counts, and request errors per question. The repository contains the
[aggregate results and source fingerprints](results/sdk-paired.json).

## Reproduce the reduced-pool comparison

The [archived holdout results](results/pooled-holdout.json) use all 3,072 distinct
reference texts as the searchable pool. Each trimmed reference text is one
document identified by its SHA-256. A question passes when the top five contain
all of its distinct sources. Use the verified paper split and local model files
from the reproduction steps above.

```sh
python benchmarks/crud-rag/pooled.py --split /path/to/crud-data/data/crud_split/split_merged.json --graph /path/to/model.onnx --tokenizer /path/to/tokenizer.json --cache /path/to/pooled-vectors --partition holdout --out /path/to/pooled-holdout
```

The runner compares native BM25, a cosine blend within its top 50, and RRF over
the whole pool. Cached article and question vectors are float32. Articles and
prefixed questions are batched separately in groups of eight, ordered by text
length and then SHA-256. The archive used sparse-matrix BM25 arithmetic.
Different floating-point accumulation near a tie or a different quantized CPU
runtime can change individual ranks. This diagnostic uses QA reference texts;
the full-corpus experiment above evaluates search among the original news records.

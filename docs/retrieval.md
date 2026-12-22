# Retrieval

What one `lancedb_search` call does, why it sometimes returns nothing on purpose, and
how well it works on a corpus anyone can rebuild.

## One call, one pass

```
query
  1. exact memory id?                        -> that memory
  2. exact literals (paths, key=value)       -> whole-token scan of every row
  3. route (deterministic, no model call)
       quoted text, path, "exact"/"verbatim" -> lexical  (BM25 only)
       "depends", "part of", "related"...    -> graph    (hybrid seeds + one hop)
       anything else                         -> hybrid
  4. hybrid: embed the query (Ollama), run a vector query and a BM25 query
     (top 20-50 each), fuse the ranks with RRF (k=60)
  5. evidence gate: keep a candidate only if cosine distance <= 0.30
     or BM25 score >= 12.80
  6. expansion: graph route adds one-hop typed neighbours; otherwise, when a
     result is a hub (3+ memories point to it with part_of), its children fill
     the free slots. Direct results keep their rank.
  7. compact rendering: at most 6 results, 4 facts of 220 characters and 6
     relations each, plus the id to fetch the full memory
```

The router, the gate and the expansion are plain code: no LLM call anywhere on the read
path. Fusion is done by the plugin (two LanceDB queries, ranks merged in Python), not by
LanceDB's built-in hybrid query, so the gate can look at the raw BM25 score and cosine
distance of each candidate.

Hermes ships an LLM query rewriter that memory providers may use for automatic recall
(`plugins/memory/query_rewrite.py`). This plugin does not use it.

## No automatic retry

The plugin never retries, rewrites or broadens a query on its own. If nothing passes
the gate, the response is explicit:

```json
{"success": true, "count": 0, "results": [], "abstained": true,
 "abstention_reason": "below_calibrated_evidence",
 "hint": "Nothing passed the evidence gate. Try other words (names, paths, error text), a category filter, or mode=lexical for exact text."}
```

Retrying is the agent's decision: a second query with the project name, a path, or
`mode=lexical`, as the hint suggests. That keeps the plugin predictable
(one call, one embedding, a bounded result) and puts the judgment where the context is.
It also means the quality of recall depends partly on how well the model searches.

## The evidence gate

Without a gate, a vector search always returns its nearest neighbours, relevant or not.
For an agent that would treat results as memory, an unrelated hit is worse than none.
The gate keeps a candidate when either signal is strong:

- `SEARCH_MAX_COSINE_DISTANCE = 0.30`: semantically close;
- `SEARCH_MIN_BM25_SCORE = 12.80`: strong lexical overlap.

Both thresholds were calibrated on a real store (the author's, about 700 memories at the
time) so that every "no answer" question abstained while answerable ones still passed.
They are not universal:

- **BM25 scores depend on the engine version.** Identical rows and code scored 12.774
  under `lancedb==0.34.0` and 14.398 under 0.38.0. The engine is pinned, and every search
  in diagnostics mode reports the running engine beside the calibrated one.
- **BM25 scores depend on the corpus.** IDF changes with the number and content of
  rows: on a very small store few lexical matches reach 12.80, so recall leans on the
  vector side.
- **Cosine distance depends on the embedding model.** The 0.30 floor is for
  `nomic-embed-text`. Another model needs its own calibration.
- **Lexical search is not gated.** Quoted strings, paths and "exact" queries return the
  best BM25 matches even when weak, because the caller asked for text matching.

When embedding fails (Ollama down), hybrid search abstains with
`degraded: true, degraded_reason: embedding_unavailable` instead of falling back to
ungated BM25: a weak lexical match presented as memory is the failure the gate exists
to prevent. `message` then names the cause and the fix (Ollama stopped, model missing).

## Compact results

A search result is what answers a question and what lets the agent dig further:

```json
{"id": "6e09f210-7ed", "key": "Homelab:Jellyfin_Transcode", "category": "tech", "tier": 2,
 "facts": ["hw_accel=VAAPI on the iGPU", "..."], "more_facts": 3,
 "relations": ["part_of -> Homelab:Overview (1a2b3c4d-5e6)"], "match": "hybrid", "age": "3 weeks"}
```

`lancedb_get(id)` returns the whole memory; `view: "full"` returns every stored field and
the scoring detail. On the public benchmark below a search response averages about 1,000
characters; on the author's store, one query returned 1.1k characters compact against
3k for the full rows.

## Benchmarks

Two benchmarks, with different purposes.

### Public benchmark (reproducible)

`audit/public-bench/` holds a fictional corpus written in the shape real memories take
(terse `key=value` facts, corrections with symptom/cause/fix, decisions with their
reason, hubs and typed relations, superseded facts left in place) across five invented
"worlds": a homelab, an indie game, a freelance SaaS client, a personal AI agent setup
and a Linux desktop. Each world has 30 labeled questions, about 60% French and 40%
English, half phrased as questions and half as the keyword queries agents actually send.

Results (20 December 2026, store compacted as routine maintenance would leave it, one
`lancedb_search` call per question through the plugin's own handler, default settings):

| Question type | n | Right memory first | Right memory in the results |
|---|---|---|---|
| exact path | 15 | 93% | 100% |
| exact identifier (port, version, error code) | 20 | 90% | 90% |
| config value, asked without quoting it | 20 | 75% | 80% |
| project by name | 20 | 75% | 75% |
| relation ("what does X depend on") | 10 | 20% | 50% |
| superseded fact (expects the newer memory) | 10 | 20% | 40% |
| paraphrase (none of the memory's words) | 30 | 3% | 3% |
| **all answerable** | 125 | **54%** | **59%** (MRR 0.56) |

| No-answer questions | n | Returned something anyway |
|---|---|---|
| near miss (same topic, not stored) | 20 | 30% |
| off-topic | 5 | 0% |

| Cost | |
|---|---|
| search latency, warm | median 15 ms (8 ms of it embedding), p95 41 ms |
| first search after the model unloaded | +0.5 s |
| response size | about 1,000 characters on average (6 compact results at most) |
| embedding model while loaded | 336 MB of VRAM (or RAM) |
| store size, 357 memories | 1.6 MB compacted, 30 MB as written before any maintenance |

Same questions, other modes: hybrid without hub/relation expansion 57% in results;
lexical only 75% in results, but it has no gate, so every no-answer question returned
something.

What this says:

- **Concrete queries work; paraphrases do not.** Names, paths, identifiers and config
  keys come back. A question that shares no words with the memory almost always
  abstains. In a vector-only probe (`probe_embedding_prefixes.py`), the expected memory
  ranks in the top 6 for 40% of paraphrases, but never within the 0.30 cosine floor: the
  gate, not the ranking, drops them. Across all answerable questions only 39% of expected
  memories are within 0.30, while 20% of no-answer questions have a neighbour that close.
  With `nomic-embed-text`, an absolute cosine threshold separates relevant from
  irrelevant poorly.
- **The gate leaks on near misses.** 30% of plausible-but-unstored questions still got a
  result: a related memory close enough to clear the gate.
- **Superseded facts are not demoted.** A `supersedes` relation does not affect ranking;
  the old memory often comes first.
- **French and English** score close (57% and 61% in results).
- **Maintenance matters for speed.** The same store before compaction: median 76 ms,
  p95 340 ms.

The probe also measured `nomic-embed-text`'s task prefixes (`search_query:` /
`search_document:`), which the plugin does not send: vector-only rank-1 goes from 56% to
62% and the share of expected memories within the floor from 39% to 52%, with no change
on no-answer questions. Using them would mean re-embedding every row and re-calibrating
the gate.

How to read it honestly:

- The corpus and the questions were written together (by LLM agents, from a spec). Even
  with an instruction to avoid the memory's words, paraphrase questions are easier than
  real ones, and no-answer questions were chosen by someone who knew what was stored.
- It measures one search call. A real agent that rephrases after an abstention does
  better than "hit at 6"; one that never searches does worse.
- Timings are for this machine (below) with a warm embedding model. The first search
  after the model unloaded pays the cold cost listed in the environment line.

Run it yourself (Ollama with `nomic-embed-text` running; builds a throwaway store under
`$TMPDIR`, never touches yours):

```bash
PYTHONPATH=/path/to/hermes-agent python audit/public-bench/run_public_bench.py \
  --output /tmp/public-bench.json
```

### Private calibration set

`audit/repro/` is the set the gate was calibrated on: 40 questions labeled against the
author's own store, which stays private. Only the questions and memory ids are in the
repository. It guarded regressions while the store stayed the same, and it does not
survive a rebuild: on 20 December 2026, none of the 39 labeled ids existed any more
(the store had been reconstructed since), so its recall numbers can no longer be
reproduced, even by the author. The no-answer half still runs: one false result out of
three on each split, against zero when it was frozen. It is kept as a record of how the
thresholds were chosen, not as current evidence.

```bash
PYTHONPATH="$PWD:/path/to/hermes-agent" OLLAMA_HOST=http://127.0.0.1:11434 \
  python audit/repro/benchmark-retrieval.py --prepare-fixture --replace-fixture \
  --output /tmp/bench-retrieval.json
```

It copies the live store read-only into `/tmp` before running.

## Inspecting a search

The visualizer exposes the same search with diagnostics:

```bash
curl -fsS --get --data-urlencode 'q=jellyfin transcode' --data 'diagnostics=1' \
  http://127.0.0.1:7777/api/search | python3 -m json.tool
```

The response shows the route, the abstention reason, each result's cosine distance and
BM25 score, timings split between embedding and search, the active thresholds, and
`calibrated_engine` / `running_engine` / `matches`. A `matches: false` means the BM25
scores are not comparable with the calibration.

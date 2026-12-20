# Public retrieval benchmark

A fictional corpus (357 memories across five invented users: homelab, indie game,
freelance SaaS client, personal AI agent setup, Linux desktop) and 150 labeled questions,
to measure `lancedb_search` on data anyone can rebuild. Results and how to read them:
[docs/retrieval.md](../../docs/retrieval.md#benchmarks).

| File | |
|---|---|
| `worlds/*.json` | memories (structured, as `lancedb_add` takes them) and 30 questions each |
| `check_world.py` | validates a world file's shape and labels |
| `run_public_bench.py` | builds a throwaway store, compacts it, asks every question through the plugin's handler, writes `results.json` |
| `probe_embedding_prefixes.py` | vector-only probe: distances to the expected memory, with and without nomic task prefixes |
| `results.json` | the last published run |

```bash
python audit/public-bench/check_world.py audit/public-bench/worlds/*.json
PYTHONPATH=/path/to/hermes-agent python audit/public-bench/run_public_bench.py --db /tmp/lancedb-public-bench
```

Needs Ollama with `nomic-embed-text`. The worlds were written by LLM agents from a fixed
spec that mimics real usage; treat paraphrase and no-answer scores as optimistic.

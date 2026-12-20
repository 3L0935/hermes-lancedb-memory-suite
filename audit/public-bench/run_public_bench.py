#!/usr/bin/env python3
"""Public, reproducible retrieval benchmark on a fictional corpus.

Builds a throwaway LanceDB store from worlds/*.json (invented memories written in
the shape real users store: terse key=value facts, corrections, decisions, hubs),
then asks the labeled questions through the plugin's own lancedb_search handler,
so the numbers are what an agent actually receives.

Nothing here reads or writes a real memory store.

Usage (from the repository root, Ollama running with nomic-embed-text):
  PYTHONPATH=/path/to/hermes-agent python audit/public-bench/run_public_bench.py \
      --db "$TMPDIR/lancedb-public-bench" --output audit/public-bench/results.json
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import time
import types
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
TOP_K = 6  # lancedb_search default (plugin DEFAULT_SEARCH_TOP_K)


def load_plugin():
    """Import plugin/ as a package so its relative imports and provider work."""
    spec = importlib.util.spec_from_file_location(
        "lancedb_suite_bench", ROOT / "plugin" / "__init__.py",
        submodule_search_locations=[str(ROOT / "plugin")],
    )
    provider = importlib.util.module_from_spec(spec)
    sys.modules["lancedb_suite_bench"] = provider
    spec.loader.exec_module(provider)
    contract = importlib.import_module("lancedb_suite_bench.memory_contract")
    store = importlib.import_module("lancedb_suite_bench.store")
    return contract, store, provider


def load_worlds(paths):
    memories, questions = [], []
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for memory in data["memories"]:
            memory["world"] = data["world"]
        for question in data["questions"]:
            question["world"] = data["world"]
        memories += data["memories"]
        questions += data["questions"]
    keys = [m["key"] for m in memories]
    duplicates = {k for k in keys if keys.count(k) > 1}
    if duplicates:
        raise SystemExit(f"duplicate keys across worlds: {sorted(duplicates)}")
    return memories, questions


def build_store(contract, store_mod, memories, db_path: Path):
    if db_path.exists():
        shutil.rmtree(db_path)
    store = store_mod.LanceDBStore(str(db_path))
    ids: dict[str, str] = {}
    deferred = []
    started = time.perf_counter()

    def relations_for(memory, resolvable_only):
        out = []
        for rel in memory.get("relations") or []:
            target = ids.get(rel["target_key"])
            if target:
                out.append({"type": rel["type"], "target_id": target})
            elif not resolvable_only:
                raise KeyError(rel["target_key"])
        return out

    # Targets first (hubs, superseded rows), then the rest; edges whose target
    # does not exist yet are completed by an update once every row is written.
    remaining = list(memories)
    with store.write_batch():
        while remaining:
            progress = False
            for memory in list(remaining):
                pending = [r for r in memory.get("relations") or [] if r["target_key"] not in ids]
                if pending and any(r["target_key"] in {m["key"] for m in remaining} - {memory["key"]} for r in pending):
                    continue
                write = contract.MemoryWrite.from_mapping({
                    "domain": memory["domain"], "subject": memory["subject"],
                    "facts": memory["facts"], "tier": memory["tier"],
                    "category": memory["category"],
                    "relations": relations_for(memory, True),
                })
                result = store.add_memory(write)
                ids[memory["key"]] = result["memory_id"]
                if len(relations_for(memory, True)) != len(memory.get("relations") or []):
                    deferred.append(memory)
                remaining.remove(memory)
                progress = True
            if not progress:  # relation cycle: write one without its open edges
                memory = remaining.pop(0)
                write = contract.MemoryWrite.from_mapping({
                    "domain": memory["domain"], "subject": memory["subject"],
                    "facts": memory["facts"], "tier": memory["tier"],
                    "category": memory["category"],
                    "relations": relations_for(memory, True),
                })
                ids[memory["key"]] = store.add_memory(write)["memory_id"]
                deferred.append(memory)
        for memory in deferred:
            store.update_memory(contract.MemoryPatch.from_mapping({
                "memory_id": ids[memory["key"]],
                "domain": memory["domain"], "subject": memory["subject"],
                "facts": memory["facts"], "tier": memory["tier"],
                "category": memory["category"],
                "relations": relations_for(memory, False),
            }))
    build_seconds = time.perf_counter() - started
    return store, ids, build_seconds


def ollama_model_memory(host: str, model: str):
    try:
        with urllib.request.urlopen(f"{host}/api/ps", timeout=5) as response:
            for row in json.load(response).get("models", []):
                if row.get("name", "").startswith(model):
                    return {"size_bytes": row.get("size"), "size_vram_bytes": row.get("size_vram")}
    except Exception:
        return None
    return None


def cold_embedding_ms(store, model: str):
    """One embedding right after unloading the model: the cost of the first
    search after `embed_keep_alive` expired."""
    try:
        subprocess.run(["ollama", "stop", model], check=True, capture_output=True, timeout=30)
    except Exception:
        return None
    time.sleep(1.0)
    started = time.perf_counter()
    store._embed("cold start probe")
    return round((time.perf_counter() - started) * 1000, 1)


def run_variant(provider_obj, store, questions, variant):
    """Run every question once; return per-question observations."""
    original_embed = store._embed
    observations = []
    for question in questions:
        timing = {"calls": 0, "seconds": 0.0}

        def measured(text, _orig=original_embed, _t=timing):
            begin = time.perf_counter()
            try:
                return _orig(text)
            finally:
                _t["calls"] += 1
                _t["seconds"] += time.perf_counter() - begin

        store._embed = measured
        args = {"query": question["query"], "top_k": TOP_K}
        if variant == "lexical":
            args["mode"] = "lexical"
        elif variant == "hybrid_no_expansion":
            args.update(mode="hybrid", relation_depth=0)
        begin = time.perf_counter()
        raw = provider_obj.handle_tool_call("lancedb_search", args)
        elapsed = time.perf_counter() - begin
        store._embed = original_embed
        payload = json.loads(raw)
        observations.append({
            "question_id": question["id"],
            "result_ids": [str(r.get("id", "")) for r in payload.get("results", [])],
            "abstained": bool(payload.get("abstained")),
            "route": payload.get("route"),
            "response_chars": len(raw),
            "embedding_calls": timing["calls"],
            "embedding_ms": round(timing["seconds"] * 1000, 3),
            "total_ms": round(elapsed * 1000, 3),
            "error": payload.get("error"),
        })
    return observations


def _prefix_match(result_ids, wanted_ids):
    # compact results carry a 12-char id prefix
    return [i for i, rid in enumerate(result_ids) if any(w.startswith(rid) or rid.startswith(w) for w in wanted_ids)]


def score(questions, observations, ids):
    by_id = {o["question_id"]: o for o in observations}
    groups = defaultdict(list)
    for question in questions:
        obs = by_id[question["id"]]
        expected = [ids[k] for k in question["expected_keys"]]
        avoid = [ids[k] for k in question.get("avoid_keys") or []]
        row = {"category": question["category"], "language": question["language"]}
        if question["expect_abstain"]:
            row["false_result"] = bool(obs["result_ids"])
        else:
            hits = _prefix_match(obs["result_ids"], expected)
            row["hit1"] = bool(hits) and hits[0] == 0
            row["hit_k"] = bool(hits)
            row["rr"] = 1.0 / (hits[0] + 1) if hits else 0.0
            if avoid:
                old = _prefix_match(obs["result_ids"], avoid)
                row["newer_first"] = bool(hits) and (not old or hits[0] < old[0])
        row["response_chars"] = obs["response_chars"]
        row["total_ms"] = obs["total_ms"]
        row["embedding_ms"] = obs["embedding_ms"]
        for key in ("all", question["category"], f"lang:{question['language']}"):
            groups[key].append(row)
    return {name: summarize(rows) for name, rows in sorted(groups.items())}


def summarize(rows):
    answerable = [r for r in rows if "hit_k" in r]
    no_answer = [r for r in rows if "false_result" in r]
    corrections = [r for r in rows if "newer_first" in r]
    totals = sorted(r["total_ms"] for r in rows)
    out = {"questions": len(rows), "answerable": len(answerable), "no_answer": len(no_answer)}
    if answerable:
        out["hit_at_1"] = round(statistics.fmean(r["hit1"] for r in answerable), 3)
        out[f"hit_at_{TOP_K}"] = round(statistics.fmean(r["hit_k"] for r in answerable), 3)
        out["mrr"] = round(statistics.fmean(r["rr"] for r in answerable), 3)
    if no_answer:
        out["no_answer_false_result_rate"] = round(statistics.fmean(r["false_result"] for r in no_answer), 3)
    if corrections:
        out["newer_ranked_first"] = round(statistics.fmean(r["newer_first"] for r in corrections), 3)
    out["median_total_ms"] = round(statistics.median(totals), 1)
    out["p95_total_ms"] = round(totals[min(len(totals) - 1, int(len(totals) * 0.95))], 1)
    out["median_embedding_ms"] = round(statistics.median(r["embedding_ms"] for r in rows), 1)
    out["mean_response_chars"] = round(statistics.fmean(r["response_chars"] for r in rows))
    return out


def directory_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--worlds", nargs="*", default=sorted(str(p) for p in (HERE / "worlds").glob("*.json")))
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("TMPDIR", "/tmp")) / "lancedb-public-bench")
    parser.add_argument("--output", type=Path, default=HERE / "results.json")
    parser.add_argument("--model", default=os.environ.get("LANCE_EMBED_MODEL", "nomic-embed-text"))
    parser.add_argument("--no-cold-probe", action="store_true")
    parser.add_argument("--no-compact", action="store_true",
                        help="measure the store as written, without the compaction maintenance would do")
    args = parser.parse_args()
    host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
    if not host.startswith("http"):
        host = "http://" + host
    os.environ["LANCE_EMBED_KEEP_ALIVE"] = "10m"  # measure warm search, cold is probed separately

    contract, store_mod, provider_mod = load_plugin()
    memories, questions = load_worlds(args.worlds)
    print(f"corpus: {len(memories)} memories, {len(questions)} questions, {len(args.worlds)} worlds")
    store, ids, build_seconds = build_store(contract, store_mod, memories, args.db)
    store.refresh_fts_index()
    print(f"built in {build_seconds:.1f}s at {args.db}")
    bytes_unmaintained = directory_bytes(args.db)
    if not args.no_compact:
        # A deployed store is compacted by routine maintenance; measure that state.
        # This is a throwaway store, so a full optimize with zero retention is fine here.
        import lancedb
        from datetime import timedelta
        raw = lancedb.connect(str(args.db))
        for name in ("memories", "memory_edges", "memory_conflicts", "memory_conflicts_archive"):
            try:
                raw.open_table(name).optimize(cleanup_older_than=timedelta(0))
            except Exception as error:  # an absent table is fine
                print(f"optimize {name}: {error}")
        store = store_mod.LanceDBStore(str(args.db))
        store.refresh_fts_index()
        print(f"compacted: {bytes_unmaintained} -> {directory_bytes(args.db)} bytes")

    provider = provider_mod.LanceDBMemoryProvider({"db_path": str(args.db)})
    provider._store = store
    provider._db_path = str(args.db)

    store._embed("warm-up")  # load the model once before timing
    results = {}
    for variant in ("auto", "hybrid_no_expansion", "lexical"):
        observations = run_variant(provider, store, questions, variant)
        results[variant] = {"metrics": score(questions, observations, ids), "observations": observations}
        print(variant, json.dumps(results[variant]["metrics"]["all"]))

    import lancedb
    environment = {
        "engine": f"lancedb=={lancedb.__version__}",
        "embedding_model": args.model,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "processor": platform.processor() or platform.machine(),
        "store_rows": store.count(),
        "store_bytes_as_written": bytes_unmaintained,
        "store_bytes": directory_bytes(args.db),
        "compacted": not args.no_compact,
        "build_seconds": round(build_seconds, 1),
        "process_max_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "ollama_model_memory": ollama_model_memory(host, args.model),
        "cold_embedding_ms": None if args.no_cold_probe else cold_embedding_ms(store, args.model),
        "top_k": TOP_K,
    }
    print("environment", json.dumps(environment))
    report = {"environment": environment, "variants": results,
              "question_ids": {q["id"]: q["world"] for q in questions}}
    args.output.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {args.output}")


if __name__ == "__main__":
    main()

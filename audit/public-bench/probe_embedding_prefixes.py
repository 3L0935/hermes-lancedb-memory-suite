"""Vector-only probe on the public-bench store: cosine distance from each question to its
expected memory, with and without nomic task prefixes. Read-only. Usage:
  python probe_embedding_prefixes.py <bench-db> audit/public-bench/worlds/*.json
"""
import json, sys, urllib.request
import numpy as np
import lancedb

db = lancedb.connect(sys.argv[1])
rows = db.open_table("memories").to_arrow().select(["id", "content"]).to_pylist()
key_of = {}
for r in rows:
    key_of[r["content"].split(" ", 1)[0]] = r
qs = []
for path in sys.argv[2:]:
    qs += json.load(open(path))["questions"]

def embed(texts):
    out = []
    for i in range(0, len(texts), 32):
        body = json.dumps({"model": "nomic-embed-text", "input": texts[i:i+32], "keep_alive": "10m"}).encode()
        req = urllib.request.Request("http://127.0.0.1:11434/api/embed", body, {"Content-Type": "application/json"})
        out += json.load(urllib.request.urlopen(req))["embeddings"]
    v = np.array(out, dtype=np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)

docs = [r["content"] for r in rows]
ids = [r["id"] for r in rows]
results = {}
for label, dp, qp in (("no_prefix", "", ""), ("nomic_prefix", "search_document: ", "search_query: ")):
    D = embed([dp + d for d in docs])
    Q = embed([qp + q["query"] for q in qs])
    dist = 1 - Q @ D.T
    stats = {"answerable_best_dist": [], "rank1": 0, "top6": 0, "gate_pass_expected": 0, "noans_min_dist": [], "noans_pass": 0, "n_ans": 0, "n_no": 0}
    per_cat = {}
    for qi, q in enumerate(qs):
        order = np.argsort(dist[qi])
        if q["expect_abstain"]:
            stats["n_no"] += 1
            stats["noans_min_dist"].append(float(dist[qi][order[0]]))
            stats["noans_pass"] += int(dist[qi][order[0]] <= 0.30)
            continue
        stats["n_ans"] += 1
        exp = [i for i, r in enumerate(rows) if r["content"].split(" ", 1)[0] in q["expected_keys"]]
        best = min(dist[qi][e] for e in exp)
        rank = min(int(np.where(order == e)[0][0]) for e in exp)
        stats["answerable_best_dist"].append(float(best))
        stats["rank1"] += rank == 0
        stats["top6"] += rank < 6
        stats["gate_pass_expected"] += int(best <= 0.30)
        c = per_cat.setdefault(q["category"], [0, 0, 0])
        c[0] += 1; c[1] += rank < 6; c[2] += int(best <= 0.30)
    a = np.array(stats["answerable_best_dist"]); n = np.array(stats["noans_min_dist"])
    results[label] = {
        "vector_only_hit1": round(stats["rank1"] / stats["n_ans"], 3),
        "vector_only_hit6": round(stats["top6"] / stats["n_ans"], 3),
        "expected_within_0.30": round(stats["gate_pass_expected"] / stats["n_ans"], 3),
        "answerable_dist_median": round(float(np.median(a)), 3),
        "noanswer_nearest_dist_median": round(float(np.median(n)), 3),
        "noanswer_nearest_within_0.30": round(stats["noans_pass"] / stats["n_no"], 3),
        "per_category_hit6_and_within_gate": {k: [v[0], round(v[1] / v[0], 2), round(v[2] / v[0], 2)] for k, v in per_cat.items()},
    }
print(json.dumps(results, indent=1))

"""Make the screenshot copy of the public-bench store look lived-in.

Runs on a throwaway COPY only. Spreads created/updated timestamps over 120 days
(deterministic) so the timeline and age-based pages have something to show.
The Conflicts page stays empty: the write contract refuses contradicting claims.
Usage: python prep-demo-store.py <plugin_dir> <db_copy>
"""
import importlib.util
import random
import sys
import time
import types

plugin_dir, db_path = sys.argv[1], sys.argv[2]
pkg = types.ModuleType("demo_plugin")
pkg.__path__ = [plugin_dir]
sys.modules["demo_plugin"] = pkg
for name in ("memory_contract", "store"):
    spec = importlib.util.spec_from_file_location(f"demo_plugin.{name}", f"{plugin_dir}/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"demo_plugin.{name}"] = mod
    spec.loader.exec_module(mod)
store_mod = sys.modules["demo_plugin.store"]
contract = sys.modules["demo_plugin.memory_contract"]

store = store_mod.LanceDBStore(db_path)
rows = store._table.to_arrow().select(["id", "content"]).to_pylist()
rng = random.Random(7)
now = time.time()
day = 86400.0

with store.write_batch():
    for r in store._table.to_arrow().select(["id"]).to_pylist():
        age = rng.betavariate(1.2, 3.5) * 120 * day
        created_at = now - age
        updated_at = created_at + rng.random() * min(age, 20 * day)
        store._table.update(where=f"id = '{r['id']}'",
                            values={"created_at": created_at, "updated_at": updated_at,
                                    "accessed_at": updated_at})
store.refresh_fts_index()
print("dates spread over 120 days")

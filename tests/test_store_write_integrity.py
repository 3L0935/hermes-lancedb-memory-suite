"""Regressions from the 1.10 audit: write rollback, recall, literals, Ollama URL."""
import numpy as np
import pytest
from unittest.mock import patch

import plugin as provider_module
from plugin.memory_contract import MemoryWrite
from plugin import store as store_module
from plugin.store import LanceDBStore


def token_embedding(_self, text):
    vector = np.zeros(768, dtype=np.float32)
    for token in {part.lower().strip(".,:=[]") for part in text.split()}:
        vector[hash(token) % 768] += 1.0
    norm = np.linalg.norm(vector)
    return vector / norm if norm else vector


def write(subject, facts, relations=(), category="project"):
    return MemoryWrite.from_mapping({
        "domain": "Proj", "subject": subject, "facts": list(facts), "tier": 2,
        "category": category, "relations": list(relations), "write_mode": "create",
    })


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(LanceDBStore, "_embed", token_embedding)
    return LanceDBStore(tmp_path / "db")


def test_failed_relation_write_takes_the_row_back_and_the_retry_writes_the_edge(store):
    target = store.add_memory(write("Target", ["t=1"]))["memory_id"]
    relation = {"type": "uses", "target_id": target}

    with patch.object(LanceDBStore, "_replace_relations", side_effect=RuntimeError("edge table down")):
        with pytest.raises(RuntimeError):
            store.add_memory(write("Source", ["s=1"], [relation]))

    assert [row["content"] for row in store.get_all()] == ["Proj:Target t=1 [Tier=2]"]
    retry = store.add_memory(write("Source", ["s=1"], [relation]))
    assert retry["status"] == "created"
    edges = store.get_typed_edges()
    assert [(edge["from"], edge["to"]) for edge in edges] == [(retry["memory_id"], target)]


def test_prefetch_keeps_direct_hits_when_neighbors_have_no_score(store):
    hub = store.add_memory(write("Hub", ["alpha overview hub"]))["memory_id"]
    for index in range(3):
        store.add_memory(write(f"Child{index}", [f"child number {index}"],
                               [{"type": "part_of", "target_id": hub}]))
    query = "Proj:Hub alpha overview hub"
    assert any(row.get("score") is None for row in store.search(query, top_k=5))

    provider = provider_module.LanceDBMemoryProvider(config={"auto_prefetch": True})
    provider._store = store
    injected = provider.prefetch(query)

    assert injected.startswith("## LanceDB Memory")
    assert "Proj:Hub alpha overview hub" in injected
    assert provider.recall_status() is not None


@pytest.mark.parametrize("query, expected", [
    ("which service has port=80", []),
    ("which service has port=8080", ["Proj:Web port=8080 [Tier=2]"]),
    ("port=8080.", ["Proj:Web port=8080 [Tier=2]"]),
    ("files under /opt/app", ["Proj:Deploy root=/opt/app/current [Tier=2]"]),
    ("files under /opt/app-old", []),
])
def test_exact_literals_match_whole_tokens_only(store, query, expected):
    store.add_memory(write("Web", ["port=8080"]))
    store.add_memory(write("Deploy", ["root=/opt/app/current"]))

    hits = store._search_exact_literals(query, top_k=5)

    assert [row["content"] for row in hits] == expected


def test_tier_marker_is_not_an_exact_literal(store):
    store.add_memory(write("Web", ["port=8080"]))
    store.add_memory(write("Db", ["port=5432"]))

    assert store._search_exact_literals("Tier=2", top_k=5) == []


@pytest.mark.parametrize("raw, expected", [
    (None, "http://localhost:11434"),
    ("", "http://localhost:11434"),
    ("127.0.0.1:11434", "http://127.0.0.1:11434"),
    ("0.0.0.0", "http://127.0.0.1:11434"),
    ("gpu-box", "http://gpu-box:11434"),
    ("[::]:11500", "http://[::1]:11500"),
    ("http://host.docker.internal:11435/", "http://host.docker.internal:11435"),
    ("https://ollama.example/proxy/", "https://ollama.example/proxy"),
])
def test_ollama_host_is_normalized_like_the_ollama_cli(raw, expected):
    assert store_module.ollama_base_url(raw) == expected


def test_memories_filter_by_tier_marker(store):
    for subject, tier in (("One", 1), ("Two", 2), ("Three", 3)):
        store.add_memory(MemoryWrite.from_mapping({
            "domain": "Proj", "subject": subject, "facts": [f"n={tier}"], "tier": tier,
            "category": "project", "relations": [], "write_mode": "create",
        }))

    page = store.get_by_filters(tier="1")

    assert [row["content"] for row in page["memories"]] == ["Proj:One n=1 [Tier=1]"]
    assert page["total"] == 1
    assert store.get_by_filters(tier="")["total"] == 3

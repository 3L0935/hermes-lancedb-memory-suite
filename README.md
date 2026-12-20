<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="LanceDB Memory, extended memory for Hermes Agent" width="100%">
  </picture>
</p>

<p align="center">
  <strong>A local, searchable memory for <a href="https://github.com/nousresearch/hermes-agent">Hermes Agent</a>, next to the one it already has.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Hermes-memory%20provider-A98BFF" alt="Hermes memory provider">
  <img src="https://img.shields.io/badge/storage-LanceDB%200.34-5BD69B" alt="LanceDB 0.34">
  <img src="https://img.shields.io/badge/embeddings-Ollama%20%C2%B7%20nomic--embed--text-6CB6FF" alt="Ollama nomic-embed-text">
  <img src="https://img.shields.io/badge/storage%20%26%20embeddings-local-FFB547" alt="Local storage and embeddings">
  <a href="https://github.com/3L0935/hermes-lancedb-memory-suite/actions/workflows/tests.yml"><img src="https://github.com/3L0935/hermes-lancedb-memory-suite/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT">
</p>

---

Hermes puts its persona (`SOUL.md`) and a small core memory (`MEMORY.md`, `USER.md`) in
every prompt. The core memory is the right place for who you are and how you work, and
the wrong place for the port of a
service, the fix for a bug you hit last month, or why a project chose SQLite. This
plugin gives the agent a second memory for that record: a LanceDB table on your disk
that it searches when a task calls for it, and writes to when something is settled.

## Core memory, extended memory

| | Core: `MEMORY.md` / `USER.md` (built into Hermes) | Extended: this plugin |
|---|---|---|
| In context | always, every session | only what a search returns |
| Holds | who the user is, day-to-day context, conventions that apply everywhere | paths, configs, commands, bug fixes, decisions and their reason, task-specific preferences |
| Size | a few kB | hundreds or thousands of small memories |
| Cost per turn | its whole size | nothing until searched, then a compact result |

`SOUL.md` (identity and behaviour) is not memory and stays out of this split. The two
memories coexist and are not synchronized: the plugin never touches the core memory. The
one bridge is an optional daily review, which proposes moving a line from one to the
other (or moves it, if you chose its `full auto` mode).

## How it works

```mermaid
flowchart LR
    A[Session starts] --> B[Hermes loads SOUL.md,<br/>MEMORY.md, USER.md]
    B --> C[Plugin adds a short usage policy:<br/>when to search, when to write]
    C --> D{Task needs<br/>past knowledge?}
    D -- no --> E[Normal turn]
    D -- yes --> F[lancedb_search]
    F --> G{Evidence<br/>gate}
    G -- pass --> H[Compact results<br/>used in the answer]
    G -- nothing passes --> I[Abstains with a hint]
    I -. agent rephrases<br/>and searches again .-> F
    E & H --> J{Something durable<br/>settled?}
    J -- yes --> K[lancedb_add / lancedb_update]
```

- **Recall is a tool call.** Nothing is injected into your turns by default; the agent
  searches with a deliberate query and sees the results before using them.
- **One search, one pass.** A deterministic router (no LLM) picks lexical, hybrid
  (vector + BM25) or one-hop graph retrieval; an evidence gate drops weak candidates.
  The plugin never retries on its own: rephrasing after an abstention is the agent's call.
- **Writes go through a contract.** Each memory is `Domain:Subject` plus a few short
  facts, a tier, a category and typed relations. Nothing silently merges or overwrites;
  a write that contradicts a stored `key=value` claim on the same subject is refused.

Full walkthrough, with what is automatic, what the agent decides and what you decide:
[docs/architecture.md](docs/architecture.md).

## Design choices, and what they cost

- **Small and local over general.** One embedded database (a directory, no server), one
  local embedding model, no LLM on the read path. The cost: Ollama must run, and search
  quality is bounded by a 768-dimension embedding model and a fixed threshold, not by a
  reranker.
- **Precision over recall.** The gate prefers returning nothing to returning something
  unrelated, because the agent treats results as memory. The cost: questions phrased
  very differently from the stored text often abstain, and the agent has to search
  again with concrete words (a name, a path, an error message).
- **Short structured facts over documents.** The contract keeps memories small (12 facts,
  2,000 characters at most) so results stay cheap to read. The cost: this is not a place
  for long notes or whole documents.
- **The agent decides when to remember.** No conversation is ingested automatically
  during normal use. The optional daily review is the exception: an agent run that reads
  the last 24 hours of conversations and stores what is worth keeping, within the mode
  you picked. The cost: recall depends on the model following its usage rules; a model
  that never searches never benefits.

## Numbers

Measured on a public, fictional corpus of 357 memories and 150 labeled questions that
anyone can rebuild (`audit/public-bench/`), one search call per question. The questions
deliberately include vague natural-language ones, not only exact lookups, so the overall
figure hides a wide spread: read it by query type.

| | |
|---|---|
| Right memory in the results | 59% overall: 90-100% for exact paths and identifiers, 75-80% for names and config values, 3% for paraphrases sharing no words with the memory |
| Questions with no stored answer that still got a result | 24% (30% for same-topic near misses, 0% off-topic) |
| Search latency, warm | median 15 ms, of which 8 ms is the embedding; +0.5 s on the first search after the model unloads |
| Memory used | the embedding model, about 340 MB of VRAM or RAM while loaded (unloaded after 30 s idle by default) |
| Disk | about 5 kB per memory once compacted (most of it the 768-float vector): 1.6 MB for the 357 fictional memories, 4.4 MB for the author's 803. Before compaction the same stores took 30 MB and 13 MB |
| Context cost | about 1,000 characters per search |

In short: it finds what you can name, and is weak on vague questions, so the agent's
query wording matters. What these numbers mean, how they were measured and what they do
not show: [docs/retrieval.md](docs/retrieval.md#benchmarks).

## Requirements

- Hermes Agent, on Linux, macOS or Windows (the test suite runs on all three)
- [Ollama](https://ollama.com) with `nomic-embed-text` (`ollama pull nomic-embed-text`)
- Optional, for the visualizer: Docker, or Python and systemd user units

## Get started

**Recommended: ask your agent.** Paste this to Hermes:

```text
Set up the LanceDB memory suite for me. If the plugin is not installed yet, install it with
`hermes plugins install lancedb-suite`, then follow its shipped skill lancedb-suite:lancedb-setup.
Check first, then tell me in my language what you found, what you will do and which options I
have, and wait for my answer before changing anything.
```

The setup skill checks your machine read-only, proposes the steps and options in one
message (how proactively memory is used, visualizer, remote access, daily review), and
applies only what you accept. You still install Ollama yourself if it is missing, and
restart the gateway when it asks.

**By hand:**

```bash
ollama pull nomic-embed-text
hermes plugins install lancedb-suite
hermes plugins enable lancedb-suite
hermes config set memory.provider lancedb-suite
hermes gateway restart
```

Settings, the visualizer, remote access and troubleshooting: [docs/setup.md](docs/setup.md).

## Visualizer (optional)

A local web UI over the same store: browse and edit memories, the relation graph,
duplicates and conflicts, health and maintenance. Screenshots and API:
[docs/visualizer.md](docs/visualizer.md).

<p align="center">
  <img src="docs/screenshots/07-graph-typed.png" alt="Typed relations in a fictional memory store" width="100%">
</p>

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | components, the session lifecycle, write path, who does what |
| [Retrieval](docs/retrieval.md) | routing, the evidence gate, abstention, benchmarks and their limits |
| [Memory contract](docs/memory-contract-v2.md) | the shape of a memory and the validation rules |
| [Setup](docs/setup.md) | install, settings, visualizer, remote access, troubleshooting |
| [Visualizer](docs/visualizer.md) | pages, screenshots, HTTP API |
| [Maintenance](docs/maintenance.md) | compaction, reindex, backups, daily review, scripts |
| [Contributing](CONTRIBUTING.md) | tests, deployment from a checkout, design notes |

The plugin ships three skills the agent loads on demand:
[`lancedb-setup`](plugin/skills/lancedb-setup/SKILL.md) (guided setup),
[`memory-writing`](plugin/skills/memory-writing/SKILL.md) (how to write a memory) and
[`lancedb-memory-system`](plugin/skills/lancedb-memory-system/SKILL.md) (operating
manual: who does what, safe edits, maintenance). Your own rules about memory go into a
fourth, personal `memory-writing` skill the agent creates the first time you give one.

## License

MIT, see [LICENSE](LICENSE). The portrait in the logo is the Hermes Agent mascot by
Nous Research (MIT).

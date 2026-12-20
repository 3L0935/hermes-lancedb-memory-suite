# Hermes LanceDB Memory Suite

Local-first vector memory for [Hermes Agent](https://github.com/nousresearch/hermes-agent).
LanceDB-only storage with Ollama embeddings, entity extraction, hybrid search
(BM25 + vector), and an interactive web dashboard. No server, no daemon, no API
key, and no data leaving your machine.

> **Requires a local Ollama and the `nomic-embed-text` model.**
> Embeddings are 768-dim and generated locally, so Ollama must be running on
> `localhost:11434` with that model pulled before the plugin can search or
> write anything. See [Requirements](#requirements) and
> [Step 1](#1-install-ollama--embedding-model). There is no hosted fallback:
> if Ollama is down, retrieval and writes fail closed rather than degrade.

## Philosophy

A working system with a small footprint, not a product with a roadmap. Those
negations are the design, not a starting point to grow past: "light" is a
constraint, so anything that needs a second service, a background worker, or
an LLM call on the read path did not get in. Accuracy is aimed where it
changes a decision rather than where it scores best. The retrieval gate
prefers abstaining to answering, the write contract refuses to merge two
same-subject memories, and every number in this README comes with the command
that produced it.

## What this is

A complete memory system for Hermes Agent that persists across sessions, not a
visualizer with a plugin attached:

- **Plugin** (`plugin/`) - LanceDB memory provider for Hermes. 8 MCP tools:
  search, add, update, delete, get, list, graph, conflicts. Auto entity extraction,
  auto-tagging, quality decay, target-ID relations, local query routing, one-hop
  graph recall, and deterministic contradiction detection.
- **Visualizer** (`server/` + `static/`) - lightweight web UI, normally run in
  Docker on port 7777, with an optional systemd fallback on port 7778. Five
  sections: Overview, Memories (list, timeline, tags), Graph (links, clusters),
  Hygiene (conflicts, duplicates, stale, review) and Health. [See the screenshots](#visualizer).
- **Scripts** (`scripts/`) - relation migration, contradiction backfill,
  re-embedding, duplicate consolidation, deployment, and verification.
- **Audit harness** (`audit/repro/`) - the retrieval retention gate, write-cost
  measurement, and frozen calibration baselines behind the numbers below.
- **Docs** (`docs/`) - setup guide, the versioned write contract, measured
  investigations, and the skill references.

## Why LanceDB

- **Embedded, not served.** LanceDB is a Rust columnar format on disk. There is no
  server and no daemon to supervise, and the database is a directory you can copy.
- **Native hybrid search.** BM25 (Tantivy FTS) and vector cosine fused through
  Reciprocal Rank Fusion, in the engine. No separate search stack to run.
- **Fully local embeddings.** `nomic-embed-text` (768-dim) through Ollama. No API
  call, no key, no corpus leaving the machine.
- **Versioned writes.** Every write is an MVCC version, and superseded versions can
  be compacted on demand. One measured reclaim went from 157.8 MB to 2.9 MB.
- **Engine-specific calibration is treated as real.** BM25 scores change between
  LanceDB releases, so the abstention threshold is pinned to `lancedb==0.34.0` and
  every search response reports the running engine beside the calibrated one.

## Numbers on a real database

Measured on the author's live instance (not a fixture), 11 November 2026:

| Metric | Value |
|--------|-------|
| Memories | 729 |
| Entities | 2,135 |
| Typed edges | 436 |
| Semantic edges | 3,350 |
| Tables | 4 (`memories`, `memory_edges`, `memory_conflicts`, `memory_conflicts_archive`) |
| Footprint | 6.3 MB of database, 21 MB with the two managed backups |
| Hybrid search | about 50 ms warm, one Ollama call per query |

Retrieval gate, frozen final split (`audit/repro/`): recall@5 0.85 and no-answer false
results 0.0 when it was frozen. Re-run on a copy of the same store two months later, it reads
0.74: 5 of the 34 answerable labels point to memories deleted since, and 18% of the rows had
fallen out of the content FTS index. On the labels that still exist the store scores 0.83,
and 0.90 (MRR 0.80) once compacted and fully indexed, with no-answer false results still at
0.0. That second gap is why routine maintenance now reindexes when FTS coverage lags.

## Architecture

```
~/.hermes/plugins/lancedb-suite/                       <- Canonical plugin copy
~/.hermes/hermes-agent/plugins/memory/lancedb-suite/   <- Runtime compatibility copy
~/.hermes/lancedb/                               <- Persistent LanceDB tables
~/.hermes/lancedb-viz/                           <- Deployed visualizer files
```

The canonical user plugin survives Hermes Agent source-tree updates. The runtime
copy is retained for bundled-first discovery compatibility. Both are synced from
this repository's `plugin/` directory.

**Data flow:**

```
Agent → MCP tools (lancedb_search, lancedb_add, lancedb_update, ...)
  → MemoryWrite / MemoryPatch
    → memory_contract.py (normalize, validate, fingerprint, render)
      → LanceDBStore preflight (idempotency, subject match, conflicts)
        → Ollama /api/embed (nomic-embed-text, 768-dim)
          → Entity extraction + auto-tagging
            → LanceDB table (memories + vectors)
            → BM25 index (Tantivy FTS)
            → memory_edges table (typed relations with concrete target IDs)
            → memory_conflicts table (non-destructive key=value contradictions)
```

Search defaults to a deterministic local router: exact strings and identifiers
use lexical retrieval, relationship questions use hybrid seeds plus one-hop edge
traversal, and all other queries use hybrid BM25/vector retrieval. It adds no
model call and no service.

## Requirements

- **Hermes Agent** installed and running
- **Ollama** running on localhost:11434 (embeddings only; local, no key). The Docker
  visualizer reaches it through a relay unit, see step 4.
- **nomic-embed-text** model pulled: `ollama pull nomic-embed-text`
- **Python 3.11+** with `lancedb==0.34.0`, `pyarrow`, `httpx`, `numpy`
- **Docker** for the primary visualizer deployment
- **systemd user services** only for the optional fallback deployment

## Quick Start

### Let your agent do it

Paste this to your Hermes agent:

```text
Set up the LanceDB memory suite for me. If the plugin is not installed yet, install it with
`hermes plugins install lancedb-suite`, then follow its shipped skill lancedb-suite:lancedb-setup
(also at https://github.com/3L0935/hermes-lancedb-memory-suite/blob/main/plugin/skills/lancedb-setup/SKILL.md).
Check first, then tell me in my language what you found, what you will do and which options I
have, and wait for my answer before changing anything.
```

The skill makes the agent look first (read-only), then send one message: what is already
there, the required steps (plugin, embedding model, memory provider, gateway restart), and the
options with their defaults: how proactively the agent uses memory (`proactive` by default),
web visualizer (none, Docker or systemd), access from other devices, the daily memory review and its policies, moving technical notes out of
`MEMORY.md` / `USER.md`, and how long the embedding model stays loaded. It applies only what you
agree to, checks each step, and records `memory.lancedb-suite.setup_done` so it does not ask
again. Until then, the plugin's system-prompt block reminds the agent to offer it once, at a
pause, never mid-task.

**After `hermes plugins update`.** An update runs no setup and prints nothing from the plugin.
`setup_done` stores the setup revision you went through. When a release adds a setup choice
(the current revision is 2: the daily review policies), the agent mentions only the new choices,
once, at a pause, and records the new revision whatever you answer. This includes re-creating
an existing daily review job: a cron job keeps the prompt it was created with, so an update
alone does not change it. Nothing is forced; `declined` silences the offer for good.

The rest of this section is the same setup by hand.

### 1. Install Ollama + embedding model

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull nomic-embed-text
```

### 2. Install the plugin

Two paths. Pick one, not both.

**Via Hermes (recommended).** The plugin lives in the `plugin/` subdirectory of this
repository, which the installer understands:

```bash
hermes plugins install 3L0935/hermes-lancedb-memory-suite/plugin
hermes plugins enable lancedb-suite
```

This installs into `~/.hermes/plugins/lancedb-suite/` and pins the revision. The plugin is
also in the Hermes plugin catalog, pinned to a reviewed commit, under its bare name:

```bash
hermes plugins install lancedb-suite
```

**From a checkout (development).** Bundled-first discovery means the gateway reads
`~/.hermes/hermes-agent/plugins/memory/lancedb-suite/`, not the user plugin directory, so a local
checkout has to be synced to both copies:

```bash
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
for D in "$HERMES_HOME/plugins/lancedb-suite" \
         "$HERMES_HOME/hermes-agent/plugins/memory/lancedb-suite"; do
  mkdir -p "$D"
  cp plugin/*.py plugin/plugin.yaml "$D/"          # every module: __init__ imports hubs.py
  cp -r plugin/skills "$D/"                        # shipped skills (lancedb-suite:<name>)
done
```

`scripts/deploy-local.sh` does exactly this, plus the visualizer files.

**Dependencies.** The manifest declares them (`python_dependencies` in `plugin.yaml`), so a
catalog install surfaces them. A checkout install needs them explicitly:

```bash
"$HOME/.hermes/hermes-agent/venv/bin/pip" install -r requirements.txt
```

`~/.hermes/hermes-agent/venv/` exists only on older installs. Installs managed by the Hermes
package manager keep the interpreter under `~/.hermes/installs/<id>/environments/<id>/venv/`
(`ls -d ~/.hermes/installs/*/environments/*/venv/bin/python3`); there, `hermes plugins enable
lancedb-suite` installs the manifest dependencies. Commands below that name
`hermes-agent/venv/bin/python` take that interpreter instead.

Do not replace this with an unpinned `pip install lancedb`. The BM25 score is produced by
the retrieval engine, not by this repository alone: identical rows and code scored
differently under LanceDB 0.34.0 and 0.38.0. The abstention threshold is calibrated for the
pinned `lancedb==0.34.0` engine.

### 3. Configure Hermes

In `~/.hermes/config.yaml`:

```yaml
memory:
  provider: lancedb-suite
  lancedb-suite:
    db_path: ~/.hermes/lancedb
    embed_model: nomic-embed-text
```

`hermes memory setup` asks for these. `db_path` and `embed_model` are the only settings you
normally need; the others tune how the agent uses memory:

| Key | Default | Meaning |
|-----|---------|---------|
| `usage` | `proactive` | How much the agent leans on memory. `proactive`: searches at the start of any task touching a project or the setup, stores durable facts as soon as they are settled without asking. `normal`: searches before answering about past work, stores corrections, decisions and fixes. `light`: searches and stores when asked. |
| `write_nudge_every` | follows `usage` (8 / 12 / 0) | Every N user turns, one line reminds the agent to store what it just learned. No store read, no memory content. `0` disables it. |
| `embed_keep_alive` | `30s` | How long Ollama keeps the embedding model loaded. Every search embeds its query: after this idle time the next search pays a 0.8-2 s model reload. `10m` or `-1` avoid it and hold ~350 MB of VRAM or RAM. |
| `auto_prefetch` | `false` | Push automatically recalled memories into every turn. See below. |

**Why `auto_prefetch` defaults to off.** Hermes calls `prefetch()` before every non-trivial
turn and splices the returned text onto the user message as relevant memory
(`agent/turn_context.py`, `compose_user_api_content`). Measured against a real database, that
push is not trustworthy: the query "and where is the backup" returned an unrelated
skills-backup entry and a Skate3 patch, the latter through the vector path at cosine 0.2957,
under the 0.3 floor. An explicit `lancedb_search` has no such failure mode — the query is
deliberate, the results are visible before you use them, and a bad hit is discarded instead
of injected. Set `auto_prefetch: true` to restore the push.

Turning it off also removes the embedding round-trip from the turn's critical path, so a
hung Ollama no longer costs the 30s HTTP timeout before the model sees your message.

Restart Hermes:

```bash
hermes gateway restart
hermes tools | grep lancedb
```

### 4. Deploy the visualizer

The canonical UI is the `lancedb-viz` Docker container on `127.0.0.1:7777`,
started by the `docker-compose.yml` at the repository root. Start it, then
synchronize the plugin. Because `deploy-local.sh` rewrites both
plugin copies but does not restart `hermes-gateway`, restart the gateway after
deploying plugin changes; otherwise its Python process keeps the previously
imported module while the container serves the new code.

The container reaches Ollama at `host.docker.internal:11435`. Ollama listens on
`127.0.0.1:11434` by default, which a container cannot reach, so install the
small relay first (needs `socat`; it forwards the docker bridge address only,
nothing on the LAN):

```bash
install -m 0644 systemd/ollama-container-relay.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now ollama-container-relay.service
```

Without it the dashboard loads, but search, edits and the Health page's Ollama
probe fail. If your Ollama already listens on the bridge or the LAN, skip the relay
and set `LANCEDB_VIZ_OLLAMA_HOST=http://host.docker.internal:11434` in `.env`
(template: `.env.example`).

```bash
# from the root of your clone
docker compose up -d --build
./scripts/deploy-local.sh --dry-run
./scripts/deploy-local.sh
hermes gateway restart
./scripts/verify-setup.sh
```

Dashboard: `http://localhost:7777`

The disabled systemd user unit on port 7778 is a recovery fallback, not an
equivalent deployment path. Use `./scripts/deploy-local.sh --systemd-fallback`
only when deliberately recovering without the canonical Docker service.

For the full setup guide, see [docs/setup.md](docs/setup.md).

## MCP Tools

The plugin exposes 8 tools to the Hermes agent:

| Tool | Purpose |
|------|---------|
| `lancedb_search` | Auto-routed lexical, hybrid, or one-hop graph recall. Supports explicit `mode` and `relation_depth`. |
| `lancedb_add` | Create a validated memory from structured fields. Exact retries are idempotent; same-subject writes are preflighted before embedding. |
| `lancedb_update` | Replace a memory by ID from its complete structured form, re-embed changed content, and echo the replaced content. |
| `lancedb_delete` | Delete a memory and clean incoming and outgoing typed edges. |
| `lancedb_get` | Get a single memory by ID with all fields. |
| `lancedb_list` | Exact listing with category, tier, and quality filters. |
| `lancedb_graph` | Export the memory graph. |
| `lancedb_conflicts` | List deterministic same-subject `key=value` contradictions. |

### Strict write contract

`lancedb_add` and `lancedb_update` accept structured data. Callers must not
construct or parse the persisted string themselves.

```json
{
  "domain": "Project",
  "subject": "ApiGateway",
  "facts": ["transport=SSE", "port=7777", "reconnect uses exponential backoff"],
  "tier": 2,
  "category": "tech",
  "relations": [{"type": "depends", "target_id": "memory-id"}]
}
```

The five fields `domain`, `subject`, `facts`, `tier`, and `category` are
required. Facts may be dense `key=value` claims or concise single-sentence
prose. Current limits are 12 facts, 1,000 characters per fact, and 2,000
characters across all facts. These limits were selected against existing data;
the measured distribution and rationale are documented in
`plugin/memory_contract.py`.

- **Tier 1**: correction, safety rule, critical command, or recurring failure.
- **Tier 2**: reusable configuration, architecture, endpoint, or workflow fact.
- **Tier 3**: durable background context.
- **Categories**: `project`, `tech`, `fact`, `correction`, `user_pref`,
  `decision`, `insight`, `reference`, `pattern`, and `question`.
- **Relations**: `part_of`, `depends`, `requires`, `runs_on`, `connects_to`,
  `uses`, `extends`, `supersedes`, `invalidates`, and `contradicts`.

The contract normalizes labels and whitespace, rejects embedded tier or
relation markers, validates categories and relations, and renders the internal
canonical representation:

```
Domain:Subject fact one. fact two. [Tier=N]
```

Typed relations are persisted separately. The legacy `::relations::` syntax is
accepted only by fenced import and migration adapters, not by agent tools.

#### Non-destructive add behavior

`write_mode` defaults to `create`:

| Preflight result | Tool result |
|------------------|-------------|
| Exact canonical fingerprint already exists | `success: true`, `status: idempotent`, existing `memory_id` |
| Same subject, no conflicting explicit claim | `success: false`, `status: update_suggested`, existing ID and content |
| Same subject, conflicting `key=value` claim | Blocked with `error.code: conflicting_claims` |
| New subject | `success: true`, `status: created` |

`write_mode="upsert_subject"` is explicit and only succeeds when exactly one
non-conflicting same-subject memory exists. Its response includes
`replaced_content`. For intentional claim corrections, use `lancedb_update`
with a known memory ID. No write path silently merges or overwrites content.

Generic subjects are accepted with an `overly_broad_subject` warning because
they increase false conflict matches. Embedding failures are retryable errors
and never create a zero-vector row.

Validation failures use a stable machine-readable shape:

```json
{
  "success": false,
  "error": {
    "code": "invalid_category",
    "field": "category",
    "message": "category is not supported",
    "received": "note",
    "expected": ["project", "tech", "fact"]
  },
  "retryable": false
}
```

The `expected` value may contain the full supported set; it is abbreviated in
this example. Successful and preflight responses echo `canonical_content`.

See [docs/skills/memory-writing.md](docs/skills/memory-writing.md) for the full writing guide.

### Quality score

Retrieval exposes separate read-only signals instead of rewriting quality when
a result or detail view is opened:

| Field | Meaning |
|-------|---------|
| `persisted_quality` | Durable utility value stored with the memory |
| `freshness` | Read-time `0.985^days since accessed_at`, never persisted by a read |
| `protected` | True for tier-1 critical rules and corrections |
| `quality` | Effective utility; tier-1 entries have a 0.5 floor |

Age alone does not make a memory false or low-quality. Detail, list, lexical,
and hybrid reads use the same decoration path and do not create MVCC versions.

### Recall is a tool call, not a push

The plugin does not inject memories into your turns by default. Recall happens when the agent
calls `lancedb_search`, with a deliberate query, and reads the results before using them. See
`auto_prefetch` under [Configure Hermes](#3-configure-hermes) for the measurement behind that
default and how to re-enable the push.

What the agent is told instead is *when* to use the tools. The system prompt block is a short
set of rules: search before answering about a named project, the user's setup or a past
decision; write without being asked after a correction, a decision, or a config or fix found
with effort; load the `lancedb-suite:memory-writing` skill before the first write of a
session. The two skills ship inside the plugin and are registered as `lancedb-suite:<name>`,
so a catalog install has them (earlier versions kept them in `docs/skills/`, which the catalog
never installed).

### Compact results

A search returns what answers a question and what lets the agent dig further, nothing else:

```json
{"id": "6e09f210-7ed", "key": "Hermes:Gateway-Restart", "category": "tech", "tier": 2,
 "facts": ["Plugin gateway-restart: tool gateway_restart ...", "..."], "more_facts": 5,
 "relations": ["part_of -> Hermes:Gateway (1a2b3c4d-5e6)"], "match": "hybrid", "age": "today"}
```

At most 4 facts of 220 characters and 6 relations per result, 6 results by default. On a real
store that is about a third of the full rows (1.1k against 3k characters for the same query).
`lancedb_get(id)` returns the whole memory; `view: "full"` returns every stored field and the
scoring detail, for debugging retrieval. `lancedb_list` follows the same rule.

### Writing small, linked memories

Every stored character is paid again at each recall. The contract still accepts legacy-sized
memories, but a successful write now comes back with advice when it is not shaped for recall:

| Warning | When |
|---|---|
| `long_fact` | a fact is over 240 characters: one claim per fact, `key=value` preferred |
| `no_relations` | 3 or more facts and no typed relation: link it with `part_of`, `supersedes`... |
| `overly_broad_subject` | the subject is the domain itself or a generic word |

The relation types have a one-line meaning each in the tool schema and in the skill, so
`connects_to` stops serving as "related".

### Hubs: one per project, a star of `part_of`

Retrieval works best when every project has one short hub memory and every memory about the
project declares `part_of` that hub; a family of projects (all the mods of one game, all the
subsystems of an agent) gets an umbrella hub above them. Two levels at most.

- **Writing**: `lancedb_add` without relations answers with `suggested_relations`, the
  existing hubs that match the subject (`Projet:Quock` for `Projet:Quock_Build`). Never
  written automatically; the agent confirms with `lancedb_update`.
- **Searching**: when a direct result is a hub (3+ memories declare `part_of` to it), its
  children fill the free result slots. Direct results keep their rank and an abstaining
  search stays empty, so the calibration is unaffected. On a real store, "kanban
  dispatcher" went from 1 result to 6 and recovered the memory a new hub had displaced.
- **An existing store**: `scripts/propose-hubs.py` groups memories by project (the domain
  when it names one, like `BO3:`, else the first word of the subject; never shared
  entities, which produced mostly wrong edges), proposes the hub of each group or a hub to
  create, and writes a JSON plan to review and edit. `--apply plan.json` backs up the
  database, creates the hubs and only *adds* `part_of` relations. Run maintenance right
  after: rewritten rows leave the FTS index until compaction, and lexical scores dip.

```bash
scripts/propose-hubs.py --db-path ~/.hermes/lancedb --out hub-plan.json   # read-only
# review / edit hub-plan.json
scripts/propose-hubs.py --db-path ~/.hermes/lancedb --apply hub-plan.json
```

### Daily memory review

Writing in the middle of a task competes with the task. The optional daily review is an LLM
cron job (one agent run per day) that:

- reads the last 24 hours of conversations and stores what was learned but never written,
  updating memories instead of duplicating them;
- consolidates: when the visualizer is up, it reads its near-duplicate groups and audit
  (read-only GETs), merges true duplicates into the richest row, links related-but-distinct
  ones, and repairs broken relation targets;
- supersedes memories that turned out wrong and settles the open conflicts it can;
- keeps the built-in `MEMORY.md` / `USER.md` lean.

You pick one policy:

| Policy | LanceDB | `MEMORY.md` / `USER.md` |
|---|---|---|
| `conservative` (default) | merges, links, repairs and deletes on its own | rephrases or compacts without losing anything; **proposes** deletions and moves |
| `full auto` | same | also deletes stale entries, moves technical detail to LanceDB and personal facts to `USER.md` |
| `report only` | stores new facts, proposes the rest | proposes everything |

Proposals are numbered lines in the report; nothing proposed changes until you say yes, and a
refused proposal is not repeated. Under every policy a run deletes at most 8 memories, always
after carrying their facts into the keeper, never a `[Tier=1]` memory unless it is an exact
duplicate, and never because of age alone. It answers `[SILENT]` when there is nothing to do.

Schedule it from the automation gallery: `/blueprint lancedb-suite:daily-review` (time,
policy, delivery), or ask the agent, which offers the policies during setup (skill
`lancedb-suite:lancedb-setup`).

The built-in `MEMORY.md` / `USER.md` blocks are unaffected and stay injected on every session.
They are a separate path in the core (`agent/system_prompt.py`, `_memory_parts`) and are not
bounded by any provider setting. They are also far too small to hold a technical corpus of this
kind: 545 entries at ~371 characters average is ~202k characters, against a 2,500-character
budget. The two systems are additive: the built-in carries durable identity and conventions,
this plugin carries the technical record.

### Mutation concurrency

All public store mutations share a process-local re-entrant lock keyed by the
resolved database path. The lock covers structured preflight and commit, so two
store instances in one process cannot both create the same canonical memory.
`_fresh()` keeps MVCC handles current, but neither mechanism provides atomicity
between separate processes. Cross-process writers must be externally
serialized; this limitation is explicit rather than inferred from MVCC.

### Auto-tagging

Tags are auto-extracted from entities at write time:

| Score | Type | Examples |
|-------|------|----------|
| 3 | Known tech keywords | hermes, docker, python, godot, steam |
| 2 | CamelCase projects / ALL CAPS acronyms | BloodReaver, VIGIL |
| 1 | Other non-blocked words | kept if space available |

A noise filter (~140+ words) blocks generic FR/EN words.

### Hybrid search

LanceDB native hybrid retrieval combines BM25 (Tantivy FTS) and vector cosine
through Reciprocal Rank Fusion. It abstains with no result when every candidate
is below both calibrated evidence thresholds:

- `SEARCH_MIN_BM25_SCORE = 12.80`
- `SEARCH_MAX_COSINE_DISTANCE = 0.30`

A candidate is retained when its BM25 score is at least 12.80 or its cosine
distance is at most 0.30. The BM25 threshold is specific to
`lancedb==0.34.0`; changing the engine invalidates that calibration even when
the code and corpus are identical. Exact and relationship-shaped queries are
routed locally without an LLM call.

## Visualizer

A lightweight web UI served on `127.0.0.1:7777`. Its eleven pages are grouped in five
sections; each page keeps its own URL (`/#graph`, `/#stale`, `/#review`...), and a
section name (`/#overview`, `/#hygiene`, `/#health`) opens the last view used in it.
On a phone or a folded foldable the sections sit in a bottom tab bar.

Since 1.6 every colour comes from `static/tokens.css` ("Phosphor UV": violet-tinted
dark surfaces, one ultraviolet accent, one colour per memory category). To retheme the
visualizer, override those custom properties; the variable names of earlier versions
(`--panel`, `--border`, `--accent`...) still resolve.

> The screenshots come from `docs/screenshots/`, taken against a **fictional vault** of 40
> invented memories (a homelab and two side projects). Nothing in them comes from a real
> database. Rebuild the vault with `scripts/demo/build-fictional-vault.py` and retake them
> with `scripts/demo/readme-screenshots.cjs`.

### Overview

Totals, what was written in the last 24 hours, memories without any typed relation, the
category and tier breakdown, recently written and most linked memories, and what needs
attention. Each
attention tile counts exactly what its page lists.

![Overview](docs/screenshots/01-overview.png)

### Graph

The graph opens on the **whole corpus** and draws embedding-similarity edges only.
Clicking a memory does not reload it: the sidebar opens over the graph and the node and
its neighbours glow. `Escape`, the close button, or a click on empty canvas clears it.
The API and slider both default to cosine similarity `0.8` (`th` is a supported alias
for `threshold`). Every memory remains visible, including rows without a usable vector.
Semantic edges use mutual top-8 neighbours and a fixed 1,200-edge cap; the UI reports
this policy. Declared relations and category/entity hub connectors are separate and
are never charged to the semantic cap.

| Whole corpus | Memory selected |
|---|---|
| ![Graph, whole corpus](docs/screenshots/05-graph.png) | ![Graph with a memory selected](docs/screenshots/06-graph-selected.png) |

**Typed** overlays the declared relations (`part_of`, `supersedes`, `depends`...), each type
with its colour and direction. **Clusters** groups memories by semantic similarity and reports
concentration, coverage and isolated memories.

| Typed relations | Clusters |
|---|---|
| ![Typed relations overlay](docs/screenshots/07-graph-typed.png) | ![Semantic clusters](docs/screenshots/08-clusters.png) |

### Memories

The list (filters by category, tier and type, bulk delete), the timeline by day, and every tag
with rename, merge and delete. Memories read as their key followed by their facts.

| List | Timeline | Tags |
|---|---|---|
| ![Memories](docs/screenshots/02-memories.png) | ![Timeline](docs/screenshots/03-timeline.png) | ![Tags](docs/screenshots/04-tags.png) |

### Hygiene

Open conflicts (same subject, same claim key, different values), near-duplicate groups,
stale candidates, and the read-only review inbox. Nothing here cleans automatically.

| Conflicts | Duplicates | Review |
|---|---|---|
| ![Conflicts](docs/screenshots/09-conflicts.png) | ![Duplicates](docs/screenshots/10-duplicates.png) | ![Review](docs/screenshots/11-review.png) |

### Health

On-request local diagnostics (embedding pipeline, FTS coverage, size, backups, last
maintenance, per-table fragments) and the on-demand UMAP projection of at most the first 500
stored rows (invalid vectors are omitted). Opening the page does not precompute anything.

When the FTS card says `lagging`, **Reindex now** folds the unindexed rows into the content
index right away (`POST /api/maintenance/reindex`, index-only `optimize_indices()`: no data file
is rewritten, so no backup). It takes the writer lock like compaction and answers 409 when a
writer or a compaction holds it. The hourly timer does the same on its own, but only above
5% of unindexed rows.

| Diagnostics | Embedding projection |
|---|---|
| ![Health diagnostics](docs/screenshots/12-health.png) | ![Embedding projection](docs/screenshots/15-projection.png) |

### Phone and foldables

Under 768px the sections move to a bottom tab bar and lists become two-line rows, so nothing
scrolls sideways. Graph filters fold behind one button.

| Overview | Graph |
|---|---|
| <img src="docs/screenshots/13-phone-overview.png" width="300" alt="Overview on a phone"> | <img src="docs/screenshots/14-phone-graph.png" width="300" alt="Graph on a phone"> |

### Pages

| Section | Page (URL hash) | What it shows |
|---|---|---|
| Overview | **Dashboard** (`#dashboard`) | totals, writes in the last 24h, memories without relations, category and tier breakdown, recently written, most linked, open conflicts |
| Memories | **Memories** (`#memories`) | paginated list (20/page), filters by category, type, tag, quality, date, and search |
| Memories | **Timeline** (`#timeline`) | memories grouped by day |
| Memories | **Tags** (`#tags`) | every tag with its count, plus rename, merge and delete |
| Hygiene | **Duplicates** (`#duplicates`) | near-duplicate groups by cosine similarity, threshold slider |
| Hygiene | **Conflicts** (`#conflicts`) | same-subject claims that contradict each other, open and resolved |
| Hygiene | **Review** (`#review`) | bounded read-only consistency inbox: format drift, contradictions, broken references |
| Health | **Embeddings** (`#embedding`) | UMAP 2D projection of all vectors + local health diagnostics |
| Graph | **Clusters** (`#clusters`) | deterministic semantic clusters plus largest-group concentration, coverage, isolated-memory count, and a low-discrimination warning |
| Hygiene | **Stale** (`#stale`) | old and low-quality memories, the cleanup candidates |
| Graph | **Graph** (`#graph`) | whole corpus by default, embedding links, optional typed-relation overlay, hub grouping, freshness halo, tier filter |

### API endpoints

The standard-library server handles requests concurrently. Each request owns its
LanceDB handle so table-version refreshes are never shared between threads. Graph
and projection calculations share two admission slots; a third request waits at
most 250 ms, then receives `503` with `Retry-After: 1`. This keeps small routes
responsive without claiming to reduce CPU-bound Python work.

JSON and compressible static responses negotiate gzip, including explicit
`gzip;q=0` refusal, and send `Vary: Accept-Encoding` plus the encoded body's real
length. Memory JSON remains `Cache-Control: no-store`. Mutable static URLs use a
representation-specific content `ETag` with `Cache-Control: private, no-cache`, so
unchanged revalidation returns 304; they are deliberately not marked `immutable`.

```
GET  /api/graph                         — whole corpus; `threshold`/`th` default 0.8, mutual top-8 semantic edges capped at 1,200
GET  /api/stats                         — raw statistics
GET  /api/typed-edges                   — all persisted typed edges
GET  /api/search                        — routed search (`q`, `top_k`, `diagnostics`)
GET  /api/export                        — download the memory export
GET  /api/memory?id=:id                 — legacy memory detail lookup
GET  /api/memories                      — paginated and filtered list
GET  /api/memories/:id                  — memory detail lookup
GET  /api/tags                          — all tags with counts
GET  /api/timeline                      — memories grouped by day
GET  /api/duplicates                    — duplicate groups (`threshold`)
GET  /api/projection                    — UMAP projection (`n_neighbors`, `min_dist`)
GET  /api/health                        — read-only storage and dependency diagnostics
GET  /api/maintenance/compact/plan      — read-only thresholds, compaction, and backup plan
GET  /api/clusters                      — stable semantic clusters + diagnostics (`threshold`, `min_size`)
GET  /api/stale                         — stale memories (`days`, `quality_max`)
GET  /api/conflicts                     — contradiction ledger (`status`, `memory_id`, `limit`)
GET  /api/review                        — bounded read-only review inbox
GET  /api/dashboard                     — enriched dashboard statistics
GET  /api/refresh                       — discard the request store and invalidate derived caches
POST /api/delete                        — legacy delete (`memory_id` in JSON body)
POST /api/update                        — legacy memory update
POST /api/update_entities               — legacy entity update
POST /api/import                        — import memories
POST /api/conflicts/:id/resolve          — resolve a conflict with an audit note
POST /api/memories/bulk-delete           — delete a bounded ID set
POST /api/memories/bulk-tag              — add or remove tags in bulk
POST /api/memories/bulk-type             — set memory type in bulk
POST /api/tags/rename                    — rename one tag
POST /api/tags/delete                    — remove one tag
POST /api/tags/merge                     — merge tags
POST /api/maintenance/compact            — confirmed backup, compaction, and verification
POST /api/maintenance/reindex            — index-only FTS reindex of memories, under the writer lock
POST /api/memories/:id                   — contract-validated memory update
POST /api/memories/:id/access            — return access_count (frozen: reads stopped counting on 2026-09-11, reads never write)
POST /api/memories/:id/preview           — validate and render an update without writing
```

### Search diagnostics

Opt in with `diagnostics=1` when investigating routing or abstention:

```bash
curl -fsS --get \
  --data-urlencode 'q=memory retrieval policy' \
  --data 'top_k=5' \
  --data 'diagnostics=1' \
  http://127.0.0.1:7777/api/search | python3 -m json.tool
```

The response reports the selected route, abstention reason, timing, result
match type, cosine distance and BM25 score when available. Its `diagnostics`
object includes the active thresholds plus `calibrated_engine`,
`running_engine`, and `matches`. A false `matches` value means the BM25 score
is not comparable with the calibration and must be investigated before using
the result as evidence.

### Maintenance and compaction

Store construction and every read path leave the existing FTS index untouched.
The outer writer batch owns one FTS refresh when the `memories` version changes;
raw batch scripts must use `with store.write_batch():` so they share that
boundary and the inter-process writer lock. LanceDB 0.34.0 searches unindexed
fragments during an active batch, and the regression suite verifies recall both
before and after the refresh.

The read-only health response separates database bytes, managed backup bytes,
their total footprint, estimated active bytes, and estimated overhead. Overhead
includes retained history and index storage; it is **not** an estimate of what
can be reclaimed. Reclaimable bytes and post-maintenance size are reported as
unknown (`null`). Legacy `history_bytes` is an alias for overhead. Physical,
nonempty and empty index-directory counts are diagnostic only; absence from the
current version does not prove that an index is unused by retained snapshots.

`lancedb-viz-maintenance.timer` checks hourly. Routine maintenance selects actions
independently for each table:

- Clean expired, untagged, noncurrent versions at most once every 24 hours.
  The default retention is 24 hours. Expiration can enable cleanup even when
  no new writes have occurred.
- Compact fragments above 16 fragments (`LANCEDB_MAINTENANCE_MAX_FRAGMENTS`), with a
  separate one-hour cooldown. Repeating the same already-compacted table version does not
  authorize another compaction. On a 729-row store, 51 fragments doubled search time.
- Reindex the `memories` table (index-only `optimize_indices()`, no rewrite of data
  files) when more than 5% of its rows are missing from the content FTS index (`LANCEDB_MAINTENANCE_MAX_FTS_UNINDEXED_PCT`). Those rows are still
  searched (LanceDB scans unindexed fragments) but slower and scored apart from the indexed
  set; on the same store 18% were missing, and after compaction plus reindex two benchmark
  answers came back over the gate.

The plan is rechecked under the writer lock, before backup creation. A skip
returns `action=not_needed` and creates no backup or maintenance state. Actual
runs report `action=maintained`, per-table actions and engine statistics, the
signed `database_delta_bytes` (positive means growth), and the signed change in
database-plus-backup footprint. A compaction can increase storage while its
previous files remain protected by retention.

Configure `LANCEDB_MAINTENANCE_CLEANUP_INTERVAL_SECONDS`,
`LANCEDB_MAINTENANCE_COOLDOWN_SECONDS`, and `LANCEDB_ROUTINE_RETENTION_SECONDS`.
All maintenance thresholds are read by the visualizer process, so with Docker set
them in `.env` (see `.env.example`) and recreate the container with
`docker compose up -d`; the compose file passes them through.
The old reclaimable-byte/ratio environment thresholds no longer trigger routine
maintenance. Existing successful-run state is migrated into per-table cooldowns.
New state timestamps include their UTC offset; naive engine and legacy timestamps
are interpreted in the process's local timezone.

Split cleanup/compaction uses the public `pylance==9.0.0` API, tested alongside
`lancedb==0.34.0`. After upgrading dependencies, rebuild the viz image; restarting
an old image alone is insufficient. Missing dependencies fail before any backup
or mutation, without falling back to full `optimize()`.

Zero-age cleanup is reserved for an explicit reclaim after old readers have drained:

```bash
curl -fsS 'http://127.0.0.1:7777/api/maintenance/compact/plan?mode=reclaim' \
  | python3 -m json.tool
curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  --data '{"confirmed":true,"mode":"reclaim"}' \
  http://127.0.0.1:7777/api/maintenance/compact \
  | python3 -m json.tool
```

Apply budgets space for the complete backup and compaction scratch, creates an
atomic `lancedb-pre-compact-*` copy, verifies its tables, row counts, IDs and
sample content, then rotates older managed backups. It retains the two newest
verified recovery copies. Compaction verifies row counts, readable versions,
active index directories and the memories FTS index. Manual index-directory
deletion is skipped because a directory absent from the current version can be
needed by a retained or tagged snapshot. A failed response includes
`failed_step`; once backup creation succeeds it also includes `backup_created`,
which remains available for recovery. Cooperating store writers share an
advisory lock with maintenance; pause any raw writer that does not use
`store.write_batch()`.

## Scripts

### deploy-local.sh

Synchronizes the repository into the canonical user plugin, the runtime
compatibility copy, and the visualizer deployment. It does not restart the
Hermes gateway: Python does not reload the already imported plugin module, so
always restart `hermes-gateway` after plugin changes. By default the script
restarts and verifies the existing Docker container on port 7777. The
`--systemd-fallback` flag targets only the disabled recovery service on 7778.
Deployment also installs and enables the hourly maintenance timer; it targets
the primary Docker endpoint on port 7777.

```bash
./scripts/deploy-local.sh --dry-run
./scripts/deploy-local.sh
hermes gateway restart
./scripts/deploy-local.sh --dry-run --systemd-fallback
```

### docker-run.sh

A shortcut for `docker compose up -d` from the repository root (`--rebuild` adds
`--build`), then a wait for `/api/stats`. It uses the same compose file, so ports,
mounts, `.env` and the Ollama relay are the documented ones.

### verify-setup.sh

Run the post-deployment smoke checks against the canonical Docker service:

```bash
./scripts/verify-setup.sh
```

For deliberate fallback recovery on port 7778, set
`LANCEDB_VIZ_MODE=systemd`.

### Retrieval retention gate

The deterministic harness copies the live database read-only into a disposable
fixture below `/tmp`; it never benchmarks by writing the real database. Run it
with the pinned host environment and record the engine with every measurement:

```bash
# from the repository root
PYTHONPATH="$PWD:$HOME/.hermes/hermes-agent" \
OLLAMA_HOST=http://127.0.0.1:11434 \
"$HOME/.hermes/hermes-agent/venv/bin/python" \
  audit/repro/benchmark-retrieval.py \
  --prepare-fixture \
  --replace-fixture \
  --output /tmp/bench-retrieval.json
```

The final-split gate requires exact abstention and preservation of every
`old_critical_correction`. MRR and recall are corpus-dependent, so they only
guard against collapse toward the frozen lexical control; the same-run hybrid
delta is reported but never decides promotion. Frozen targets, measured corpus
noise, cost, and calibrated engine live in
`audit/repro/retrieval-baseline-reference.json`; each result records engine,
table versions, and row counts under `corpus_versions`.

### audit-memory-format.py

Reads `id`, `content`, and `category` directly from an existing LanceDB table
and emits a JSON drift report. It never repairs rows. Use `--fail-on-drift` to
return exit code 1 when invalid or non-canonical content is found.

```bash
python3 scripts/audit-memory-format.py --db-path /path/to/lancedb --pretty
python3 scripts/audit-memory-format.py --db-path /path/to/lancedb --fail-on-drift
```

### migrate-memory-format.py

Reads projected fields and classifies rows as `canonical`, `auto_fix`,
`quarantine`, or `warning_only`. It is always a dry-run: `auto_fix` means a
change is mechanically unambiguous, not that the script applies it. There is
no write or apply mode.

```bash
python3 scripts/migrate-memory-format.py \
  --source-db /path/to/lancedb \
  --dry-run --pretty
```

Review the JSON report before planning a separately approved migration on a
verified copy. This hardening does not promote `domain`, `subject`, or `facts`
to LanceDB columns; the current table schema is unchanged. Any future schema
migration must use create, copy, verify, and drop—not `rename_table()`.

### migrate_graph_retention.py

Backfills concrete target IDs on legacy relations, removes source-orphaned edges on apply, and builds the deterministic conflict ledger. Dry-run is the default. Back up the database before `--apply`.

```bash
~/.hermes/hermes-agent/venv/bin/python scripts/migrate_graph_retention.py
~/.hermes/hermes-agent/venv/bin/python scripts/migrate_graph_retention.py --apply
```

### reembed-entries.py

Re-embed all entries after batch content modifications (>5 entries).
Ollama must be running.

```bash
~/.hermes/hermes-agent/venv/bin/python3 scripts/reembed-entries.py [--dry-run]
```

### auto-merge-duplicates.py

Detect and merge duplicate memories by vector similarity.

```bash
# Dry run (default)
python3 scripts/auto-merge-duplicates.py --threshold 0.92

# Actually merge
python3 scripts/auto-merge-duplicates.py --threshold 0.92 --apply
```

Behavior:
- Detects groups with cosine similarity >= threshold (default 0.92)
- Picks the best entry (quality > access_count > content length > oldest)
- Merges tags from all duplicates into the keeper
- Deletes duplicates with exact content match (safe auto-merge)
- Skips duplicates with different content (needs manual review)

## Testing

Hermes supplies the provider base classes, so tests run against a Hermes
checkout. Replace `/path/to/hermes-agent` with that checkout:

```bash
PYTHONPATH=$PWD:/path/to/hermes-agent \
  /path/to/hermes-agent/venv/bin/python -m pytest -q tests
node --check static/app.js
node --check static/graph.js
```

The whole suite (368 tests at 1.11.3) passes on a clean checkout. Ollama, the visualizer container, and a live
database are not required: tests build temporary synthetic data. The suite covers
the write contract, store links and retention, write budgets, auto-merge,
migration scripts, the FTS and disk-growth invariants, server security, and the
frontend modules through `node --test`.

Two invariants worth knowing before you change retrieval:

- Tests must not read source files as text to assert on their shape, and they
  must not freeze values that are expected to change.
- The retrieval gate judges frozen absolute targets, because a same-run baseline
  can be flipped by adding a single memory with no code change.

## Docker deployment

The `docker-compose.yml` at the repository root is the service definition. It
builds image `lancedb-viz:local`, runs it as container `lancedb-viz`, publishes
port 7777 on the address set by `LANCEDB_VIZ_BIND` (default `127.0.0.1`; see
[Remote access](#remote-access-lan-tailscale)), bind-mounts `server.py`,
`maintenance.py` and `static/`, the Hermes Agent tree read-only, and the LanceDB
data plus `~/.hermes/backups/` read-write.

```bash
docker compose up -d --build      # from the repository root
docker compose ps
```

Running it from another Compose definition (a homelab dashboard, for example)
works too: keep the container name `lancedb-viz` and port 7777, which
`deploy-local.sh` and `verify-setup.sh` rely on. `scripts/docker-run.sh` is a
shortcut for the root compose file. The systemd unit
on `127.0.0.1:7778` is disabled and reserved for recovery.

### Remote access (LAN, Tailscale)

The viz listens on loopback unless you choose otherwise. Two settings, read by
the compose file (and `scripts/docker-run.sh`, which runs it):

| Variable | Default | Effect |
|---|---|---|
| `LANCEDB_VIZ_BIND` | `127.0.0.1` | Address the port is published on: `127.0.0.1` this host only, a Tailscale IP (`100.x.y.z`) the tailnet only, `0.0.0.0` LAN and tailnet. |
| `LANCEDB_VIZ_TRUSTED_HOSTS` | empty | Extra hosts allowed to **read by name and write** (comma-separated): a tailnet name like `host.tail1234.ts.net`, or the LAN / `100.x` address you open the viz with, to write from it. |

Start from the template: `cp .env.example .env`, edit it, then `docker compose up -d`
(a `docker restart` keeps the old ports and environment).

API **reads** are served when the `Host` header is this machine, a trusted host,
or a bare IP address (`http://192.168.1.20:7777`, `http://100.x.y.z:7777`). Any
other hostname gets `403 Host not allowed`: a DNS-rebinding page reaches the port
under its own name, so it cannot read the store. Open the viz under a name
(MagicDNS, a LAN hostname) only after adding that name to
`LANCEDB_VIZ_TRUSTED_HOSTS`. Writes (edit, delete, import, maintenance) are
stricter: refused with `403 Local same-origin request required` unless the `Host`
header is this machine or a trusted host, and the browser `Origin` matches it. A
bare IP can read but not write until it is trusted. Trust only devices you
control, there is no login.

Three ways to use it over Tailscale:

1. **Tailnet only**: `LANCEDB_VIZ_BIND=100.x.y.z` (this host's Tailscale IP), then
   open `http://100.x.y.z:7777`. Add the IP or MagicDNS name to
   `LANCEDB_VIZ_TRUSTED_HOSTS` to edit from there.
2. **LAN and tailnet**: `LANCEDB_VIZ_BIND=0.0.0.0`. Same trust rule.
3. **Through `tailscale serve`**, viz left on loopback: `tailscale serve --bg 7777`
   serves it over HTTPS on the tailnet name (needs HTTPS enabled on the tailnet);
   trust that name to edit, an `https` origin is accepted for trusted hosts. Do not
   combine `serve --tcp 7777` with a `0.0.0.0` bind: both claim port 7777 on the
   tailnet address and the container's port is never published.

After changing the bind, **recreate** the container (`docker compose up -d
--force-recreate`): `docker restart` keeps the old port specification. Check from
another machine, not from the host: `curl http://<address>:7777/api/stats`.

## License

MIT — see [LICENSE](LICENSE).

# Architecture

How the plugin fits into a Hermes session, what happens on a write and on a search, and
which parts are automatic, agent-driven or yours to decide. Everything here is checked
against the code; file references point to where the behavior lives.

## Two memories, two jobs

Hermes already has a memory: `MEMORY.md` and `USER.md`, a few thousand characters
injected into the system prompt of every session (`agent/system_prompt.py`,
`_memory_parts`). That is the **core memory**: who the user is, how they like to work,
the conventions and facts that matter in any conversation. It is always in context, so
it has to stay small and curated.

This plugin adds an **extended memory**: a LanceDB table the agent searches when a task
calls for it. It holds the detailed record that would not fit, or would be wasted, in
every prompt: paths, ports, configs and commands, the cause and fix of a bug solved last
month, a decision and its reason, a small preference that only matters for one kind of
task. Nothing from it enters the conversation unless the agent asks.

| | Core (`MEMORY.md` / `USER.md`) | Extended (this plugin) |
|---|---|---|
| Loaded | every session, in the system prompt | on demand, through `lancedb_search` |
| Size | a few kB (Hermes budgets it) | hundreds to thousands of memories |
| Holds | who the user is, day-to-day context, standing conventions | technical record, corrections, decisions, situational preferences |
| Written by | the `memory` tool | `lancedb_add` / `lancedb_update` |
| Cost per turn | its full size, always | zero until searched, then a compact result |

The two are independent. Nothing synchronizes them, and the plugin never reads or writes
`MEMORY.md` / `USER.md` itself. The one place they meet is the optional daily review
(see [maintenance.md](maintenance.md#daily-memory-review)), an agent run that can propose
moving a technical line out of `MEMORY.md` into LanceDB, or a personal fact the other way
(and makes the move itself only in its `full auto` mode).

On the author's machine in December 2026 the split looked like this: 801 memories in LanceDB (452 tech,
99 corrections, 74 decisions, 63 project notes, 20 preferences, the rest references,
facts, insights and patterns), against about 3.6 kB of core memory.

## Components

```
plugin/                 the memory provider Hermes loads (the only required part)
  __init__.py           provider class, system-prompt block, 8 tool schemas and handlers
  memory_contract.py    validation and canonical rendering of a memory
  store.py              LanceDB storage, search, gate, relations, conflicts, locking
  hubs.py               hub detection and relation suggestions
  skills/               shipped skills: lancedb-setup, memory-writing, lancedb-memory-system
server/ + static/       optional web visualizer (Python standard-library server, vanilla JS)
systemd/                hourly maintenance timer, Ollama relay for the container, fallback unit
scripts/                deploy, verify, migrations, hub proposals, re-embedding
audit/                  retrieval benchmarks (public fictional corpus, private calibration set)
```

What has to run:

- **Hermes** with the plugin selected (`memory.provider: lancedb-suite`). The plugin runs
  inside the Hermes process; LanceDB is a library writing to a directory
  (`~/.hermes/lancedb`), there is no database server.
- **Ollama** with `nomic-embed-text`, for embeddings. This is a daemon, and the one hard
  dependency: every write and every hybrid search embeds text through it.

What is optional: the visualizer (a Docker container or a systemd unit), the hourly
maintenance timer that talks to it, the daily review cron job.

## A session, step by step

```mermaid
sequenceDiagram
    participant U as User
    participant H as Hermes
    participant P as lancedb-suite plugin
    participant O as Ollama
    participant L as LanceDB (files)

    H->>P: initialize(session)  opens the store, no embedding
    H->>H: system prompt = SOUL.md + MEMORY.md + USER.md
    H->>P: system_prompt_block()
    P->>L: count rows
    P-->>H: short usage policy (when to search, when to write)
    U->>H: message
    H->>P: prefetch()  (default: no store read, every N turns a one-line write reminder)
    H->>H: model decides, may call lancedb_search
    H->>P: lancedb_search(query)
    P->>O: embed query (hybrid route only)
    P->>L: BM25 + vector, evidence gate, relation expansion
    P-->>H: compact results, or abstained + hint
    Note over H: on an empty result the agent may rephrase and search again
    H->>P: lancedb_add / lancedb_update (when something durable was settled)
    P->>O: embed content
    P->>L: insert row, edges, conflict check, FTS refresh
```

1. **Session start.** Hermes builds the system prompt: `SOUL.md`, then the core memory
   blocks, then each memory provider's `system_prompt_block()`. The plugin's block is a
   few lines: that LanceDB is active and how many memories it holds, the usage rules for
   the configured `usage` level, and "load the `memory-writing` skill before your first
   write". It contains no memory content. The prompt is cached for the session and only
   rebuilt at a context compaction.
2. **Each turn.** Hermes calls the provider's `prefetch()`. With the default
   `auto_prefetch: false` it does not touch the store: every `write_nudge_every` turns
   (8 at `proactive`) it returns one line reminding the agent to store what was just
   settled, otherwise nothing. `sync_turn()` is a no-op: the plugin never ingests a
   conversation. (The optional daily review does read recent conversations, as a
   separate scheduled agent run; see the table below.)
3. **Search.** The model decides to call `lancedb_search`, following the usage rules.
   One call is one retrieval pass (see [retrieval.md](retrieval.md)). There is no
   automatic retry or query rewriting in the plugin. When nothing passes the evidence
   gate, the response says `abstained: true` and carries a hint ("try other words, a
   category filter, or `mode=lexical`"); whether to search again is the agent's call.
4. **Write.** When the conversation settles something durable, the model calls
   `lancedb_add` (or `lancedb_update` on an existing memory). The proactive usage level
   tells it to do so without asking; `light` tells it to wait to be asked.

What the agent gets for this is a memory it can consult like a reference, at the cost
of the tool calls it chooses to make. What it does not get is recall it did not ask for:
a question the agent never searches for gets no help from the store.

### Why recall is a tool call and not a push

Hermes lets a provider inject recalled memories into every turn (`prefetch()`). The
plugin supports it (`auto_prefetch: true`) but ships with it off. Measured against a
real store, automatic recall on ambiguous turns ("and where is the backup") spliced
unrelated memories into the user message as if they were relevant. An explicit search
has a deliberate query, its results are visible to the model before it uses them, and a
bad hit costs nothing. Turning the push off also takes the embedding call off the
critical path of every turn.

The trade-off is real: recall depends on the model following its usage rules. A model
that never searches never benefits. The `usage` setting and the write reminder exist to
push that behavior, not to guarantee it.

## Write path

```
lancedb_add(domain, subject, facts, tier, category, relations)
  memory_contract.MemoryWrite     normalize labels, validate limits and enums,
                                  render "Domain:Subject fact. fact. [Tier=N]"
  store preflight (under lock)    exact fingerprint exists      -> idempotent, same id
                                  same subject, no conflict     -> update_suggested, nothing written
                                  same subject, key=value clash -> blocked (conflicting_claims)
  Ollama /api/embed               768-dim vector; failure = retryable error, no row written
  entities + tags                 regex extraction, no model call
  LanceDB insert                  memories row; typed edges in memory_edges (target ids)
  conflict ledger                 memory_conflicts, non-destructive
  FTS refresh                     once, at the end of the outer write batch
```

Nothing silently merges or overwrites. Changing a stored claim is an explicit
`lancedb_update` by id, whose response echoes what it replaced. The contract is
documented in [memory-contract-v2.md](memory-contract-v2.md); the advice the agent gets
on top of it (small memories, typed relations, hubs) lives in the shipped
[`memory-writing`](../plugin/skills/memory-writing/SKILL.md) skill.

## Who does what

| | What | Where |
|---|---|---|
| **Automatic** | open the store at session start, emit the usage-policy block | `initialize`, `system_prompt_block` |
| | write reminder every N turns (no memory content) | `prefetch` / `_write_nudge` |
| | routing, evidence gate, hub and relation expansion, compact formatting | `store.search_with_diagnostics`, `compact_memory` |
| | contract validation, conflict detection, FTS refresh after writes | `memory_contract`, `store.add_memory` |
| | hourly maintenance: cleanup, compaction, FTS reindex (only if the timer is installed) | `server/maintenance.py`, `systemd/` |
| **Agent-driven** | when to search and with which words; whether to search again after an abstention | usage rules in the system prompt |
| | what to store, how to split it, which relations to declare, when to update | `memory-writing` skill |
| | the daily review, if scheduled (an agent run, bounded by its policy) | `daily-review` blueprint, registered in `__init__.py` |
| **Yours** | consenting to setup steps, restarting the gateway after an install or update | `lancedb-setup` skill |
| | answering the daily review's proposals; edits and deletions in the visualizer | visualizer, chat |
| | an explicit space reclaim (`mode=reclaim`) | [maintenance.md](maintenance.md) |

## Storage

Four LanceDB tables in one directory:

| Table | Content |
|---|---|
| `memories` | one row per memory: canonical content, vector (768 floats), category, tier, tags, entities, timestamps, quality |
| `memory_edges` | typed relations with concrete source and target ids |
| `memory_conflicts` | open same-subject `key=value` contradictions |
| `memory_conflicts_archive` | resolved ones, with their audit note |

Every write is a new table version (LanceDB is MVCC). Old versions and small fragments
accumulate until maintenance cleans and compacts them; see
[maintenance.md](maintenance.md).

Concurrency: mutations take a process-local lock plus an advisory file lock shared with
maintenance (`store.write_batch()`). Two cooperating processes serialize; a raw script
that writes without `write_batch()` does not, and must be paused during maintenance.

## Where the plugin lives at runtime

Hermes discovers memory providers bundled-first, so a development checkout has two
copies to keep in sync: the user plugin `~/.hermes/plugins/lancedb-suite/` (survives
Hermes updates, what a catalog install writes) and the runtime copy
`~/.hermes/hermes-agent/plugins/memory/lancedb-suite/`. `scripts/deploy-local.sh`
writes both (over a catalog install, only with `--overwrite-catalog-plugin`). A changed plugin is live only after the gateway restarts: Python does not
reload an imported module.

## Known boundaries

- `store.py` carries contract checks, mutations, retrieval and visualizer analytics in
  one 3,500-line module, and the visualizer calls some of its private methods. The
  reasons it has not been split yet are in
  [dev/architecture-boundaries.md](dev/architecture-boundaries.md).
- Lexical search (quoted strings, paths, the word "exact") is not gated: it returns the
  best BM25 matches even when they are weak. See [retrieval.md](retrieval.md#the-evidence-gate).
- The evidence gate is calibrated for one engine version and one embedding model. A
  different `lancedb` version or model needs a re-calibration.
- One external memory provider at a time is a Hermes rule: selecting this plugin replaces
  any other external provider, never the core memory.

---
name: lancedb-memory-system
description: "Use when operating, cleaning up, reorganizing or repairing the user's LanceDB memory: who does what, safe edits, health, maintenance."
version: 8.0.0
triggers:
  - "lancedb memory"
  - "vector memory"
  - "clean up memory"
  - "reorganize memory"
  - "merge memories"
  - "rename domain"
  - "memory health check"
  - "tune memory"
  - "memory tools missing"
  - "lancedb rebuild"
  - "graph shows nothing"
---

# LanceDB Memory System: operating manual

How the memory works on the user's machine, who is responsible for what, and how to
change the store cleanly when the user asks. Writing a single memory well is the
`memory-writing` skill; installing and configuring is the `lancedb-setup` skill. This one
covers everything in between: inspecting, reorganizing, repairing and maintaining.

## The four skills

| Skill | Role |
|---|---|
| `lancedb-suite:lancedb-memory-system` (this one) | operating manual: who does what, safe modifications, health, maintenance, troubleshooting |
| `lancedb-suite:lancedb-setup` | guided install and configuration, with the user's consent |
| `lancedb-suite:memory-writing` | how to write a memory: when, the shape, relations, updates |
| `memory-writing` (no prefix, the user's own) | this user's rules about their memory; created with `skill_manage` the first time they give one, wins over the shipped skill |

The user's own skill holds **rules** ("always link to the project hub", "ask before
deleting"). Their settings and deployment facts (visualizer URL, review time, what runs
where) are technical facts: store them as a LanceDB memory, not in a skill. If an older
personal skill named `lancedb-memory-system` exists, read it too.

## Core memory and extended memory

- **Core**: `MEMORY.md` / `USER.md`, injected into every session by Hermes. The user's
  day-to-day context: who they are, how they work, conventions that apply everywhere.
  Small by design. Written with the built-in `memory` tool.
- **Extended**: this LanceDB store, read only when you search it. The detailed record:
  paths, ports, configs, commands, the cause and fix of past bugs, decisions and their
  reason, preferences that only matter for one kind of task. Written with `lancedb_add`
  / `lancedb_update`.

Nothing synchronizes the two. Moving an entry from one to the other is an edit of the
user's core memory: propose it, then do it (recipe below).

## Who does what

| Who | Does | Never does |
|---|---|---|
| **Plugin** (automatic) | opens the store, puts a short usage policy in the system prompt, adds a one-line write reminder every N turns, validates every write (contract, conflicts), routes and gates searches, refreshes the text index after writes | inject memories into turns (unless `auto_prefetch: true`), ingest conversations, retry or rewrite a search, merge or delete anything on its own |
| **You** (the agent) | decide when to search and with which words, search again after an abstention, decide what to store and how to link it, carry out the edits the user asks for | edit the database files or tables directly, delete in bulk or touch tier 1 without a yes, change settings without asking |
| **The user** | consents to setup steps and behavior changes, restarts the gateway, answers proposals, edits in the visualizer | (nothing is forced on them) |
| **Optional services** | visualizer (read/edit UI and HTTP API), hourly maintenance timer (cleanup, compaction, reindex through that API), daily review (an agent run bounded by its policy) | run unless installed |

## Where things live

```
$HERMES_HOME/plugins/lancedb-suite/     the plugin (a catalog install writes only this)
$HERMES_HOME/lancedb/                   the database: 4 LanceDB tables
$HERMES_HOME/backups/                   lancedb-pre-compact-* copies made by maintenance
http://127.0.0.1:7777                   visualizer, if installed (7778 for the systemd variant)
```

`$HERMES_HOME` is usually `~/.hermes`. The repository's `scripts/`, `server/` and
`systemd/` exist only if the user cloned it (the setup skill does when they choose the
visualizer). Check before citing a script.

Tables: `memories` (one row per memory: canonical content, 768-float vector, category,
tags, entities, quality, timestamps), `memory_edges` (typed relations, source and target
ids), `memory_conflicts` and `memory_conflicts_archive` (same-subject `key=value`
contradictions, open and resolved).

## Changing the store when the user asks

### Ground rules

1. **Small and asked for: just do it.** The user corrects one fact, asks to link two
   memories, to delete one: do it and report.
2. **Bulk, destructive or tier 1: propose first.** More than five memories, any batch
   deletion, anything touching a `[Tier=1]` memory, any rename of a domain: show the list
   (id, key, before -> after), wait for yes. Record their standing answer ("you can merge
   duplicates without asking") in their `memory-writing` skill.
3. **Back up before bulk changes**, while nothing else writes:
   `cp -a "$HERMES_HOME/lancedb" "$HERMES_HOME/backups/lancedb-manual-$(date +%Y%m%d-%H%M%S)"`,
   or `GET /api/export` from the visualizer. Say where the backup is.
4. **Go through the tools.** `lancedb_add`, `lancedb_update`, `lancedb_delete`,
   `lancedb_conflicts` (and the visualizer's API, which uses the same store code) apply
   the contract, the writer lock, conflict checks, edge cleanup and the index refresh.
   Writing the tables with Python or `lancedb` directly skips all of it.
5. **Verify after.** `lancedb_get` on each changed id, one `lancedb_search` that should
   find the result, `lancedb_list` `total` when counts changed. Report what changed with
   the ids.

### Tool behavior to rely on

- `lancedb_update` takes the memory id and the complete form (`domain`, `subject`,
  `facts`, `tier`, `category`): it replaces the content and re-embeds it, the id stays,
  and the response echoes the replaced content. `relations` replaces the relation list
  when given and keeps it when omitted.
- `lancedb_add` never overwrites: same subject returns `update_suggested` with the
  existing id; conflicting `key=value` claims are blocked. Use `lancedb_update` on that id.
- `lancedb_delete` removes the row and every typed edge from or to it.
- `lancedb_graph` exports all nodes and typed edges: use it to find what points to a
  memory before deleting or merging it.
- Relations take `target_id` (from a search). A `target` label only resolves when exactly
  one memory matches it.

### Recipes

**Fix a wrong fact.** `lancedb_search` the subject, `lancedb_update` with the corrected
facts. If it was right once and is now outdated (an old port, a past version) and the
history matters, add a new memory that declares `supersedes` -> old id instead.

**Merge duplicates.** Candidates: `GET /api/duplicates` (visualizer) or two searches that
return the same thing. Pick the keeper (more facts, more relations, lower tier number).
`lancedb_update` the keeper with the union of facts (12 facts and 2,000 characters at
most) and relations. In `lancedb_graph`, find edges pointing to the duplicate and
re-point them by updating their source memories. Then `lancedb_delete` the duplicate.

**Split an overloaded memory.** Add focused memories, each with `part_of` -> the project
hub (or the original if it becomes the hub), then `lancedb_update` the original down to
what remains.

**Rename a domain or subject.** `lancedb_update` each memory with the new label; ids and
id-based relations survive. Memories that referenced it by label (`target` without id)
lose the link: check `lancedb_graph` and re-link by id.

**Give a project a hub.** One short `project` memory per project (what it is, where it
lives); every memory of the project gets `part_of` -> hub. A memory with 3+ incoming
`part_of` becomes a hub: searches that hit it fill free result slots with its children.
`lancedb_add` without relations answers with `suggested_relations` (existing matching
hubs): confirm with `lancedb_update`. With a clone of the repository,
`scripts/propose-hubs.py` plans hubs for a whole store (read-only, then `--apply` after
review, backup included); run maintenance right after, rewritten rows leave the text
index until then.

**Resolve a conflict.** `lancedb_conflicts` lists open ones (same subject, same key,
different values). Ask which value is right if you do not know, `lancedb_update` the wrong
memory, then `lancedb_conflicts` `action: resolve` with a note.

**Delete.** One: `lancedb_delete`. Several: show the list, back up, then delete one by
one or with `POST /api/memories/bulk-delete` (visualizer). Never because of age alone.

**Move between core and extended memory.** A technical line in `MEMORY.md`:
`lancedb_add` it, check it is stored, then remove the line with the `memory` tool. A
day-to-day fact or a general preference found in LanceDB: add it to `USER.md` /
`MEMORY.md` with the `memory` tool, then `lancedb_delete` it. Propose the list first: the
user owns their core memory.

**Tags.** Derived from entities at write time; they drive the visualizer's filters, not
search (search reads content and its vector). Rename, merge or delete them in the
visualizer (Tags page or `/api/tags/*`) when the user wants a cleaner view.

**Start over.** Only on an explicit request, after saying what will be lost. Stop
writes (the gateway), move the directory aside rather than deleting it
(`mv "$HERMES_HOME/lancedb" "$HERMES_HOME/lancedb-old-$(date +%Y%m%d)"`), restart the
gateway: the store recreates empty tables.

**Restore a backup.** Stop the gateway and the visualizer, move the current directory
aside, copy the backup to `$HERMES_HOME/lancedb`, start both, check the row count.

**Change the embedding model.** Not a setting flip: the table stores 768-dimension
vectors, every row must be re-embedded (`scripts/reembed-entries.py` in the repository),
and the cosine threshold below is calibrated for `nomic-embed-text`. Present it as a
migration with its cost; do it only with a backup and the user's yes.

## Search: what to expect

- One call is one pass: exact id, exact literals (paths, `key=value`), then a
  deterministic route: lexical for quoted text, paths and "exact"; one-hop graph for
  "depends / part of / related"; hybrid (vector + BM25, rank fusion) otherwise.
- The hybrid route keeps a result only if it clears an evidence gate:
  `SEARCH_MAX_COSINE_DISTANCE = 0.30` or `SEARCH_MIN_BM25_SCORE = 12.80` (constants in
  `store.py`). Below both, the search abstains and says so (`abstained: true`, a hint).
- Nothing retries for you. After an abstention, search again with other words: the
  `Domain:Subject`, a path, an error string, a category filter, or `mode: lexical`.
- A bare single word often abstains (one short token rarely clears either threshold)
  while `mode: lexical` finds it.
- Lexical mode is not gated: it returns the best text matches even when weak. Read them
  before using them.
- If Ollama is down, hybrid search abstains with `degraded: true` and writes fail with a
  retryable error. Both carry a `message` with the cause and the fix: relay it to the user,
  then retry the same call. On Windows, Linux and WSL the plugin first tries to start a
  local Ollama itself, so that first call can take about 15 s. No row is ever written without a vector.
  A store that looks empty may be a dead embedder: count rows before concluding anything
  was lost.
- The BM25 threshold is tied to the pinned engine `lancedb==0.34.0`; diagnostics report
  `calibrated_engine` and `running_engine`.

Results are compact (id, key, up to 4 facts, up to 6 relations, 6 results). Use
`lancedb_get(id)` for the whole memory, `view: "full"` for scoring details.

## Settings

Under `memory.lancedb-suite` in `config.yaml` (set with `hermes config set`). Changing
any of them changes behavior: propose with the trade-off, apply on yes, then the gateway
must restart.

| Key | Default | Meaning |
|---|---|---|
| `usage` | `proactive` | `proactive`: search at the start of related tasks, store settled facts without asking. `normal`: search before answering about past work, store corrections, decisions, fixes. `light`: when asked. |
| `write_nudge_every` | 8 / 12 / 0 by usage | one-line write reminder every N user turns; `0` off |
| `embed_keep_alive` | `30s` | how long Ollama keeps the model loaded; longer avoids a 0.5-2 s reload on the next search, at about 350 MB of VRAM or RAM |
| `auto_prefetch` | `false` | push recalled memories into every turn; off because off-topic recall got injected as context |
| `db_path`, `embed_model` | `$HERMES_HOME/lancedb`, `nomic-embed-text` | see "Change the embedding model" before touching the second |
| `setup_done` | unset | setup revision the user went through, or `declined` |

Questions that orient the settings, when the user wants to tune: how often they come
back to past work (reminder, daily review); whether you may store without asking
(`usage`); whether a local LLM shares the GPU (`embed_keep_alive`); whether searches miss
things they know are stored (check maintenance first, then query habits; the thresholds
only change with a re-calibration); whether the visualizer should be reachable from other
devices (`LANCEDB_VIZ_BIND`, `LANCEDB_VIZ_TRUSTED_HOSTS`, see the setup skill).

## Health check

Measure, then suggest, then let the user pick:

1. `curl -fsS http://127.0.0.1:7777/api/stats`: size, categories, tiers, ages. Ignore
   `access` (reads stopped counting in 2026-09). Memories without typed relations are a
   better signal: many means an unlinked store.
2. `curl -fsS http://127.0.0.1:7777/api/maintenance/compact/plan`: fragments, text-index
   lag, whether maintenance is due.
3. `curl -fsS http://127.0.0.1:7777/api/review`: format drift, contradictions, broken
   references (read-only).
4. `lancedb_conflicts`: open contradictions.
5. A few `lancedb_search` calls on topics the user cares about.

Without the visualizer, steps 4 and 5 still work, plus `lancedb_list` with filters.
Report as "what I saw -> what I suggest -> what it costs", one decision per line.

## Maintenance

Every write is a new LanceDB version. Without maintenance, versions and small fragments
pile up: the directory grows and searches slow down; rows missing from the text index
are still searched but scored apart, which costs recall.

The hourly timer (installed with the visualizer on Linux) checks the plan and acts per
table: cleans versions older than 24 h (at most daily), compacts above 16 fragments
(one-hour cooldown), and reindexes the text index when more than 5% of rows are
missing from it. Thresholds are environment variables of the visualizer process
(`LANCEDB_MAINTENANCE_MAX_FRAGMENTS`, `LANCEDB_MAINTENANCE_MAX_FTS_UNINDEXED_PCT`,
`LANCEDB_MAINTENANCE_COOLDOWN_SECONDS`, `LANCEDB_ROUTINE_RETENTION_SECONDS`,
`LANCEDB_MAINTENANCE_CLEANUP_INTERVAL_SECONDS`), set in the `.env` next to its compose
file and applied by recreating the container (`docker compose up -d`).

By hand:

```bash
# index-only reindex (no data rewrite, no backup; 409 while a writer holds the lock)
curl -fsS -X POST -H 'Content-Type: application/json' --data '{}' \
  http://127.0.0.1:7777/api/maintenance/reindex
# full reclaim: backup, compaction, cleanup of every old version (ask first)
curl -fsS -X POST -H 'Content-Type: application/json' \
  --data '{"confirmed":true,"mode":"reclaim"}' http://127.0.0.1:7777/api/maintenance/compact
```

A compaction makes a verified `lancedb-pre-compact-*` backup first and keeps the two
newest. A failure reports `failed_step` and, once the backup exists, `backup_created`.

Without the visualizer there is no timer: say so when the user asks why the directory
grows, and offer to install it (setup skill).

## Troubleshooting

**`lancedb_*` tools missing.** In order: `memory.provider` is `lancedb-suite`
(`hermes config get memory.provider`); the plugin is enabled (`hermes plugins list`; a
`hermes update` can disable a plugin whose dependencies do not resolve and clear the
provider: `hermes plugins enable lancedb-suite`, `hermes config set memory.provider
lancedb-suite`); the session's toolset includes `memory` (a cron job or profile with a
restricted allowlist hides provider tools: add `memory`); the gateway restarted since the
install or update. You cannot restart the gateway you run in: ask the user, or schedule
it outside your process (`systemd-run --user --collect bash -lc 'sleep 3 && hermes
gateway restart'`).

**Every call fails with `'NoneType' object has no attribute`.** The store did not
open: usually `lancedb` missing from Hermes' environment (`hermes plugins enable
lancedb-suite` installs it), or an import error in the gateway log. The data is untouched.

**Searches return nothing on things that are stored.** Count rows first (`lancedb_list`
`total`). Then Ollama (`curl -fsS http://127.0.0.1:11434/api/tags` lists the model).
Then the query (single word, see above). Then maintenance: a lagging text index or many
fragments (`/api/maintenance/compact/plan`).

**The visualizer answers `403 Host not allowed`.** It was opened under a host name that
is not local and not in `LANCEDB_VIZ_TRUSTED_HOSTS` (DNS-rebinding guard): open it by IP
or add the name. A page that says a read failed shows the server's error: fix the store,
not the page.

**`lancedb_update` refuses a memory with an error about its old content.** The stored
row is not in canonical form (legacy import). With a clone of the repository,
`scripts/audit-memory-format.py` lists such rows read-only; rewriting them is a migration
on a backup, with the user's yes.

## With a clone of the repository

For contributors and for users who run the visualizer. The repository is the source:
never patch a deployed copy, the next deploy overwrites it.

```bash
docker compose up -d --build            # visualizer image and container (port 7777)
./scripts/deploy-local.sh --dry-run     # then without --dry-run: sync plugin copies + viz files
                                        # catalog install: --viz-only (keeps the pinned plugin)
hermes gateway restart                  # required after any plugin/ change (Python does not reload)
./scripts/verify-setup.sh
```

Dependencies are pinned (`lancedb==0.34.0`): the BM25 threshold is calibrated on that
engine. Rebuild the image after a dependency change; `docker restart` does not.

| To change | Edit |
|---|---|
| field limits, categories, relation types | `plugin/memory_contract.py` |
| evidence thresholds, embedder | `plugin/store.py` (then re-run the benchmarks) |
| maintenance triggers | `server/maintenance.py` or the env variables above |
| visualizer | `server/server.py`, `static/` |

Release gate and benchmarks:

```bash
PYTHONPATH=$PWD:/path/to/hermes-agent python -m pytest -q tests
PYTHONPATH=/path/to/hermes-agent python audit/public-bench/run_public_bench.py   # fictional corpus, throwaway store
PYTHONPATH="$PWD:/path/to/hermes-agent" python audit/repro/benchmark-retrieval.py \
  --prepare-fixture --replace-fixture --output /tmp/bench-retrieval.json         # private calibration set
```

A change to retrieval or to the write contract is a behavior change: re-run the public
benchmark and compare before releasing it.

# Maintenance

LanceDB writes are versioned: every add, update or delete creates a new table version and
usually a new small data fragment. That is what makes writes safe and reads consistent,
and it is also why an untended store grows on disk and slows down. This page covers
what keeps it in shape, the daily review that keeps the content in shape, and the
scripts for one-off repairs.

## What maintenance does

Three actions, chosen per table by a plan that is recomputed under the writer lock:

| Action | When | Effect |
|---|---|---|
| **Cleanup** | at most every 24 h | deletes table versions older than the retention (24 h by default) |
| **Compaction** | more than 16 fragments, one-hour cooldown | rewrites small fragments into large ones |
| **Reindex** | more than 5% of `memories` rows missing from the text index | folds them into the BM25 index (`optimize_indices()`, no data rewrite) |

Why it matters for recall, not only for disk: rows written since the last index build
are still searched (LanceDB scans unindexed fragments), but they are scored apart from
the indexed set. On a 729-row store with 51 fragments and 18% of rows unindexed, search
time had doubled and two benchmark answers had dropped under the evidence gate;
compaction plus reindex brought both back.

Before compacting, maintenance writes a verified backup (`lancedb-pre-compact-*` in
`~/.hermes/backups/`: tables, row counts, ids and sample content checked) and keeps the
two newest. A failed run reports `failed_step`, and `backup_created` once the backup
exists. Nothing is restored automatically. Index directories are never deleted by
hand: one absent from the current version can still serve a retained snapshot.

## Who runs it

- **The hourly timer** (`lancedb-viz-maintenance.timer`, installed by
  `scripts/deploy-local.sh` on Linux) asks the visualizer for the plan and runs it when
  something is due. It is a client of the visualizer's API: without the visualizer there
  is no routine maintenance, and the store only grows.
- **You**, by hand, through the same API (below) or the Health page of the visualizer
  (**Reindex now** when the text index lags).
- **Writers** refresh the text index once at the end of each write batch. That is not
  maintenance: it keeps new rows searchable, and the reindex above catches what it misses.

Thresholds are environment variables of the visualizer process. With Docker, set them
in `.env` (template `.env.example`) and recreate the container (`docker compose up -d`):

| Variable | Default |
|---|---|
| `LANCEDB_MAINTENANCE_MAX_FRAGMENTS` | 16 |
| `LANCEDB_MAINTENANCE_MAX_FTS_UNINDEXED_PCT` | 5 |
| `LANCEDB_MAINTENANCE_COOLDOWN_SECONDS` | 3600 |
| `LANCEDB_ROUTINE_RETENTION_SECONDS` | 86400 |
| `LANCEDB_MAINTENANCE_CLEANUP_INTERVAL_SECONDS` | 86400 |

`GET /api/maintenance/compact/plan` shows the values in effect (`thresholds`).

## By hand

```bash
# read-only: what is due, fragment counts, index lag, sizes
curl -fsS http://127.0.0.1:7777/api/maintenance/compact/plan | python3 -m json.tool

# routine run (only what is due)
curl -fsS -X POST -H 'Content-Type: application/json' --data '{"confirmed":true}' \
  http://127.0.0.1:7777/api/maintenance/compact | python3 -m json.tool

# index-only reindex, no backup; 409 while a writer or a compaction holds the lock
curl -fsS -X POST -H 'Content-Type: application/json' --data '{}' \
  http://127.0.0.1:7777/api/maintenance/reindex

# explicit reclaim: also drops every old version (run when nothing else is reading)
curl -fsS 'http://127.0.0.1:7777/api/maintenance/compact/plan?mode=reclaim' | python3 -m json.tool
curl -fsS -X POST -H 'Content-Type: application/json' --data '{"confirmed":true,"mode":"reclaim"}' \
  http://127.0.0.1:7777/api/maintenance/compact | python3 -m json.tool
```

The health response separates database bytes, backup bytes and an "overhead" estimate
(history plus indexes). Overhead is not what a reclaim frees: reclaimable bytes are
reported as unknown on purpose. Measured on the author's store: an early reclaim went
from 157.8 MB to 2.9 MB; in December 2026 a reclaim took 803 memories from 13 MB to
4.4 MB, about 5 kB per memory.

Scripts that write the tables directly must do it inside `with store.write_batch():`,
which takes the same advisory lock as maintenance. Pause any writer that does not.

## Daily memory review

Writing in the middle of a task competes with the task, so some things never get
written. The optional daily review is an agent run (a Hermes cron job, one per day)
that:

- reads the last 24 hours of conversations and stores what was settled but never
  written, updating memories instead of duplicating them;
- consolidates: with the visualizer up, it reads the near-duplicate groups and the
  review inbox (read-only), merges true duplicates into the richest row, links
  related-but-distinct ones, repairs broken relation targets;
- supersedes memories that turned out wrong and settles the conflicts it can;
- keeps `MEMORY.md` / `USER.md` lean, under the policy you chose.

| Policy | LanceDB | `MEMORY.md` / `USER.md` |
|---|---|---|
| `conservative` (default) | merges, links, repairs and deletes on its own | rephrases or compacts without losing anything; **proposes** deletions and moves |
| `full auto` | same | also deletes stale entries, moves technical detail to LanceDB and personal facts to `USER.md` |
| `report only` | stores new facts, proposes the rest | proposes everything |

Limits under every policy: at most 8 deletions a run, always after carrying the facts
into the keeper; never a `[Tier=1]` memory unless it is an exact duplicate; never because
of age alone; no secrets. It answers `[SILENT]` when there is nothing to do. Proposals
come as numbered lines in the report; nothing proposed changes until you say yes.

It costs one agent run a day with your configured model. Schedule it with
`/blueprint lancedb-suite:daily-review` (time, policy, delivery) or through the setup
skill. A job keeps the prompt it was created with: after an update that changes the
review, re-create it.

## Scripts (repository clone)

All of them default to read-only or dry-run; back up before any `--apply`.

| Script | Purpose |
|---|---|
| `scripts/deploy-local.sh` | sync a checkout into both plugin copies and the visualizer files, install the timer; `--dry-run` first, `--viz-only` over a catalog install |
| `scripts/verify-setup.sh` | post-deploy smoke test against the visualizer |
| `scripts/docker-run.sh` | shortcut for `docker compose up -d [--build]`, then waits for the API |
| `scripts/compact-if-needed.py` | the timer's job: run the plan through the API |
| `scripts/propose-hubs.py` | plan one hub per project and the `part_of` links, apply a reviewed plan (backs up, only adds relations); run maintenance after |
| `scripts/auto-merge-duplicates.py` | detect near-duplicates by vector similarity; with `--apply`, merges only exact-content duplicates and leaves the rest for review |
| `scripts/reembed-entries.py` | recompute vectors (after an embedding model change or batch content edits); `--apply` to write |
| `scripts/audit-memory-format.py` | read-only report of rows not in canonical form; `--fail-on-drift` for CI |
| `scripts/migrate-memory-format.py` | classify such rows (`canonical`, `auto_fix`, `quarantine`, `warning_only`); dry-run only, no apply mode |
| `scripts/migrate_graph_retention.py` | older stores: backfill relation target ids, remove orphaned edges, build the conflict ledger |

Agents changing a store on the user's behalf follow the recipes in the
[`lancedb-memory-system`](../plugin/skills/lancedb-memory-system/SKILL.md) skill: tools
first, backup before bulk changes, a yes before anything destructive.

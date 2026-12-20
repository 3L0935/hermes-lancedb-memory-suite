# Visualizer

An optional web UI over the same LanceDB store: browse and edit memories, see the graph,
review hygiene problems, check health and run maintenance. It is a Python
standard-library server (`server/server.py`) and a vanilla JS page (`static/`), usually
run in Docker on `127.0.0.1:7777`. Install: [setup.md](setup.md#the-visualizer).

> Every screenshot here comes from the fictional corpus of the public benchmark
> (`audit/public-bench/worlds/`). Nothing comes from a real store. To retake them: build
> the corpus with `audit/public-bench/run_public_bench.py --db <dir>`, copy that store,
> spread its dates with `scripts/demo/prep-demo-store.py`, serve it with a visualizer, then
> run `scripts/demo/readme-screenshots.cjs <outdir> <viz-url>`.

Eleven pages in five sections; each page has its own URL hash (`/#graph`, `/#stale`...),
and a section name (`/#overview`, `/#hygiene`, `/#health`) opens the last page used in
it. Under 768 px the sections move to a bottom tab bar.

## Overview

Totals, writes in the last 24 hours, memories without any typed relation, category and
tier breakdown, recently written and most linked memories, and what needs attention.
Each attention tile counts exactly what its page lists.

![Overview](screenshots/01-overview.png)

## Memories

The list (filters by category, tier, type, tag, quality and date; bulk delete, tag and
type), the timeline by day, and every tag with rename, merge and delete.

| List | Timeline | Tags |
|---|---|---|
| ![Memories](screenshots/02-memories.png) | ![Timeline](screenshots/03-timeline.png) | ![Tags](screenshots/04-tags.png) |

## Graph

Opens on the whole corpus with embedding-similarity edges (mutual top-8 neighbours above
cosine 0.8, capped at 1,200 edges). Clicking a memory opens it in a side panel and
highlights its neighbours. **Typed** overlays the declared relations (`part_of`,
`supersedes`, `depends`...), each with its colour and direction. **Clusters** groups
memories by similarity and reports concentration, coverage and isolated memories.

| Whole corpus | Memory selected |
|---|---|
| ![Graph](screenshots/05-graph.png) | ![Graph with a memory selected](screenshots/06-graph-selected.png) |

| Typed relations | Clusters |
|---|---|
| ![Typed relations](screenshots/07-graph-typed.png) | ![Clusters](screenshots/08-clusters.png) |

## Hygiene

Open conflicts (same subject, same claim key, different values), near-duplicate groups,
stale candidates, and a read-only review inbox (format drift, contradictions, broken
references). Nothing here cleans on its own.

| Conflicts | Duplicates | Review |
|---|---|---|
| ![Conflicts](screenshots/09-conflicts.png) | ![Duplicates](screenshots/10-duplicates.png) | ![Review](screenshots/11-review.png) |

## Health

On-request diagnostics: embedding pipeline, text-index coverage, sizes, backups, last
maintenance, fragments per table, and an on-demand UMAP projection of up to 500 vectors.
When the text index lags, **Reindex now** folds the missing rows in (see
[maintenance.md](maintenance.md)).

| Diagnostics | Embedding projection |
|---|---|
| ![Health](screenshots/12-health.png) | ![Projection](screenshots/15-projection.png) |

## Phone

| Overview | Graph |
|---|---|
| <img src="screenshots/13-phone-overview.png" width="300" alt="Overview on a phone"> | <img src="screenshots/14-phone-graph.png" width="300" alt="Graph on a phone"> |

## Theme

Every colour comes from `static/tokens.css` ("Phosphor UV": violet-tinted dark surfaces,
one ultraviolet accent, one colour per memory category). Override those custom
properties to retheme it.

## HTTP API

Reads are open to this machine, bare IP addresses and trusted hosts; writes to this
machine and trusted hosts only, with a matching `Origin` (see
[setup.md](setup.md#reaching-it-from-other-devices)). Errors come back as HTTP 200 with
an `{"error": ...}` body: check for it.

```
GET  /api/dashboard                  enriched statistics for the Overview page
GET  /api/stats                      raw statistics
GET  /api/memories                   paginated, filtered list
GET  /api/memories/:id               one memory (legacy: /api/memory?id=)
GET  /api/search                     routed search: q, top_k, diagnostics=1
GET  /api/timeline                   memories grouped by day
GET  /api/tags                       tags with counts
GET  /api/graph                      whole corpus, threshold (alias th) default 0.8
GET  /api/typed-edges                all typed relations
GET  /api/clusters                   semantic clusters: threshold, min_size
GET  /api/duplicates                 near-duplicate groups: threshold
GET  /api/conflicts                  contradiction ledger: status, memory_id, limit
GET  /api/stale                      old, low-quality memories: days, quality_max
GET  /api/review                     bounded read-only review inbox
GET  /api/projection                 UMAP projection: n_neighbors, min_dist
GET  /api/health                     storage and dependency diagnostics
GET  /api/maintenance/compact/plan   maintenance plan, thresholds, sizes (mode=reclaim)
GET  /api/export                     export every memory
GET  /api/refresh                    drop cached handles and derived caches

POST /api/memories/:id               contract-validated update
POST /api/memories/:id/preview       validate and render an update without writing
POST /api/memories/bulk-delete       delete a bounded id set
POST /api/memories/bulk-tag          add or remove tags
POST /api/memories/bulk-type         set the type
POST /api/tags/rename | merge | delete
POST /api/conflicts/:id/resolve      resolve with an audit note
POST /api/import                     import memories
POST /api/maintenance/compact        backup, compaction, verification ({"confirmed": true})
POST /api/maintenance/reindex        index-only text reindex
POST /api/delete | update | update_entities   legacy routes
POST /api/memories/:id/access        legacy, returns access_count (reads stopped counting in 2026-09)
```

`/api/search?diagnostics=1` reports the route, the abstention reason, timings split
between embedding and search, each result's cosine distance and BM25 score, the active
thresholds, and whether the running engine matches the calibrated one.

Implementation notes: requests are served concurrently, each with its own LanceDB
handle; graph and projection share two admission slots (a third request waits 250 ms,
then gets `503` with `Retry-After: 1`). JSON and static responses negotiate gzip; static
files carry a content `ETag` and revalidate (`304`).

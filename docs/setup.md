# Setup

Two ways in: let your agent do it (recommended), or do it by hand. Both end in the same
place. The plugin is the only required part; the visualizer, the maintenance timer and
the daily review are optional.

## Requirements

- **Hermes Agent**, running, on Linux, macOS or Windows. The plugin and its tests run on
  all three; the hourly maintenance timer is a systemd unit, so on macOS and Windows
  schedule `scripts/compact-if-needed.py` yourself (see the visualizer section).
- **Ollama** with `nomic-embed-text` (`ollama pull nomic-embed-text`). Every write and
  every hybrid search embeds text through it. There is no hosted fallback: if Ollama is
  down, searches abstain and writes fail with a retryable error that names the cause and
  the fix. The plugin first tries to start a local Ollama itself: on Windows with
  `ollama list`, which launches the app, then `ollama serve` if the app does not bring the
  server up; on Linux with `systemctl start` when a service is installed (never asking for
  a password, so a system service may be refused), otherwise with `ollama serve`; on WSL
  also through `ollama.exe`. Not on macOS, and never for a remote `OLLAMA_HOST`.
- Python dependencies are declared in the plugin manifest and installed by
  `hermes plugins enable`. `lancedb==0.34.0` is pinned on purpose: the search threshold is
  calibrated on that engine.
- For the visualizer only: Docker (Compose v2), or a Python venv and systemd user units.

## With your agent (recommended)

Paste this to Hermes:

```text
Set up the LanceDB memory suite for me. If the plugin is not installed yet, install it with
`hermes plugins install lancedb-suite`, then follow its shipped skill lancedb-suite:lancedb-setup.
Check first, then tell me in my language what you found, what you will do and which options I
have, and wait for my answer before changing anything.
```

The [`lancedb-setup`](../plugin/skills/lancedb-setup/SKILL.md) skill works in three phases:

1. **Look** (read-only, no permission needed): plugin, provider, Ollama and the model,
   existing data, Docker / systemd, an existing review job, your connected platforms, the
   size of `MEMORY.md` / `USER.md`.
2. **Propose**, in one message: what it found, the required steps (plugin, model,
   provider, gateway restart), and numbered options with defaults: how proactively the
   agent uses memory, the visualizer (none, Docker, systemd), access from other devices,
   the daily review and its policy, moving technical notes out of `MEMORY.md` /
   `USER.md`, how long the embedding model stays loaded. Then it waits.
3. **Apply** only what you agreed to, checking each step, and records
   `memory.lancedb-suite.setup_done` so it does not ask again.

What it cannot do for you:

- **Install Ollama.** It asks you to, and does not install system packages itself.
- **Restart the gateway it runs in.** A restart kills the agent's own turn. It asks you
  to run `hermes gateway restart` from a terminal, or schedules it outside its own process
  on systemd hosts. The `lancedb_*` tools appear in the next session.

Until setup has been offered, the plugin's system-prompt block reminds the agent to
mention it once, at a pause, never in the middle of a task. Answering no sets
`setup_done: declined` and silences it.

**After `hermes plugins update`.** An update runs no setup. When a release adds a setup
choice, the system-prompt block names it and the agent offers only that choice, once.
A daily review job keeps the prompt it was created with until you re-create it.

## By hand

### 1. Ollama and the model

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull nomic-embed-text
```

### 2. The plugin

```bash
hermes plugins install lancedb-suite      # from the Hermes plugin catalog (pinned, reviewed commit)
hermes plugins enable lancedb-suite       # also installs the Python dependencies
```

Or from GitHub: `hermes plugins install 3L0935/hermes-lancedb-memory-suite/plugin`. Either
way it lands in `~/.hermes/plugins/lancedb-suite/`.

### 3. Select it

```bash
hermes config set memory.provider lancedb-suite
hermes gateway restart
hermes tools | grep lancedb               # eight lancedb_* tools
```

Optional settings, under `memory.lancedb-suite` in `~/.hermes/config.yaml`:

| Key | Default | Meaning |
|---|---|---|
| `db_path` | `~/.hermes/lancedb` | where the tables live |
| `embed_model` | `nomic-embed-text` | must produce 768-dimension vectors; changing it is a migration (re-embed every row, re-calibrate the gate) |
| `usage` | `proactive` | `proactive`: search at the start of any task touching a project or your setup, store settled facts without asking. `normal`: search before answering about past work, store corrections, decisions and fixes. `light`: search and store when asked. |
| `write_nudge_every` | 8 / 12 / 0 (by `usage`) | every N user turns, one line reminds the agent to store what was settled; no memory content; `0` disables |
| `embed_keep_alive` | `30s` | how long Ollama keeps the model loaded; past it, the next search pays a 0.5-2 s reload; `10m` or `-1` avoid it and hold about 350 MB of VRAM or RAM |
| `auto_prefetch` | `false` | push recalled memories into every turn; see [architecture.md](architecture.md#why-recall-is-a-tool-call-and-not-a-push) |
| `setup_done` | unset | setup revision you went through, or `declined` |

`hermes memory setup` asks for the first two. Every change needs a gateway restart.

That is a working install. Everything below is optional.

## The visualizer

A web UI over the same store (browse, search, edit, graph, hygiene, health) and the HTTP
API the maintenance timer uses. It needs a clone of the repository, because a catalog
install ships only the plugin. Check out the exact commit your plugin was installed
from: a catalog install records it in `.hermes-catalog.json` (a tag can move, the sha
cannot).

```bash
git clone https://github.com/3L0935/hermes-lancedb-memory-suite
cd hermes-lancedb-memory-suite
git checkout "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sha"])' "${HERMES_HOME:-$HOME/.hermes}/plugins/lancedb-suite/.hermes-catalog.json")"
```

Without that file (plugin installed from GitHub or a checkout), use the tag of your
plugin version: `git checkout "v<version from plugin.yaml>"`.

Named profile: run the commands below with that profile's `HERMES_HOME` exported. The
compose mounts and the systemd units follow it (default `~/.hermes`), so the visualizer
reads that profile's database. One visualizer per host.

### Docker on Linux (canonical)

The container reaches Ollama at `host.docker.internal:11435`. Ollama listens on
`127.0.0.1:11434` by default, which a container cannot reach, so install the small relay
first (needs `socat`; it forwards the docker bridge address only, nothing on the LAN):

```bash
install -m 0644 systemd/ollama-container-relay.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now ollama-container-relay.service
```

If your Ollama already listens on the bridge or the LAN, skip the relay and set
`LANCEDB_VIZ_OLLAMA_HOST=http://host.docker.internal:11434` in `.env`.

```bash
cp .env.example .env               # bind address, trusted hosts, maintenance thresholds
docker compose up -d --build
./scripts/deploy-local.sh --viz-only --dry-run
./scripts/deploy-local.sh --viz-only   # viz files + the hourly maintenance timer; the plugin is left as installed
./scripts/verify-setup.sh
```

Dashboard: `http://127.0.0.1:7777`. Pages, API and screenshots:
[visualizer.md](visualizer.md).

### Docker Desktop (Windows, macOS)

Skip the relay and the systemd units. Set
`LANCEDB_VIZ_OLLAMA_HOST=http://host.docker.internal:11434` in `.env`, then
`docker compose up -d --build`. The maintenance timer is systemd-only: schedule
`python scripts/compact-if-needed.py --base-url http://127.0.0.1:7777` hourly with the
system's scheduler, or skip it.

### systemd, no Docker

Port 7778, with its own venv. The steps (venv, unit drop-ins, `deploy-local.sh
--viz-only --systemd-fallback`, enabling the units) are in the setup skill, section "Visualizer".
Verify with `LANCEDB_VIZ_MODE=systemd ./scripts/verify-setup.sh`.

### Reaching it from other devices

Two variables in `.env`, applied by recreating the container
(`docker compose up -d --force-recreate`; `docker restart` keeps the old ports):

| Variable | Default | Effect |
|---|---|---|
| `LANCEDB_VIZ_BIND` | `127.0.0.1` | address the port is published on: loopback, a Tailscale IP (tailnet only), or `0.0.0.0` (LAN and tailnet) |
| `LANCEDB_VIZ_TRUSTED_HOSTS` | empty | extra hosts allowed to read by name and to write (comma-separated) |

Reads are served when the `Host` header is this machine, a trusted host or a bare IP;
any other host name gets `403 Host not allowed`, which blocks DNS rebinding. Writes need
this machine or a trusted host, with a matching `Origin`. There is no login: trust only
devices you control. With `tailscale serve --bg 7777` the viz stays on loopback and is
served over HTTPS on the tailnet name (trust that name to edit); do not combine
`serve --tcp 7777` with a `0.0.0.0` bind, both claim the port.

## The daily review (optional)

An agent run once a day that stores what the last 24 hours taught and was never
written, consolidates duplicates, repairs relations, and keeps `MEMORY.md` / `USER.md`
lean under the policy you pick (`conservative`, `full auto`, `report only`). Details in
[maintenance.md](maintenance.md#daily-memory-review). Schedule it with
`/blueprint lancedb-suite:daily-review`, or through the setup skill.

## Verify

```bash
hermes plugins doctor lancedb-suite
hermes tools | grep lancedb
curl -fsS http://127.0.0.1:7777/api/stats | python3 -m json.tool     # with the visualizer
curl -fsS http://127.0.0.1:7777/api/health | python3 -m json.tool
```

Then ask the agent to remember something and to find it again in a new session.

To measure retrieval on your machine, run the public benchmark
(`audit/public-bench/run_public_bench.py`, see [retrieval.md](retrieval.md#benchmarks)).
The private calibration harness `audit/repro/benchmark-retrieval.py` only makes sense on
the store it was labeled for.

## Troubleshooting

**No `lancedb_*` tools.** Check `hermes config get memory.provider` (must be
`lancedb-suite`), `hermes plugins list` (enabled), and that the gateway restarted. A
`hermes update` can disable a plugin whose dependencies do not resolve and clear the
provider: `hermes plugins enable lancedb-suite`, `hermes config set memory.provider
lancedb-suite`, restart. A cron job or profile with a restricted toolset needs `memory`
in its allowlist.

**Every call fails with `'NoneType' object has no attribute`.** The store did not open,
usually a missing dependency: `hermes plugins enable lancedb-suite`, restart. Data is
not touched.

**Searches return nothing.** Count rows first (`lancedb_list`), then check Ollama
(`curl -fsS http://127.0.0.1:11434/api/tags`). An empty store and a dead embedder look the
same from the agent's side.

**The dashboard loads but search and edits fail.** The container cannot reach Ollama:
the relay is missing or `LANCEDB_VIZ_OLLAMA_HOST` is wrong.

**`403 Host not allowed` from another device.** Open it by IP, or add the name to
`LANCEDB_VIZ_TRUSTED_HOSTS` and recreate the container.

**The visualizer container does not start.** `docker compose ps`,
`docker compose logs --tail 100 lancedb-viz`.

More, from the agent's side: the shipped
[`lancedb-memory-system`](../plugin/skills/lancedb-memory-system/SKILL.md) skill.

## Developing from a checkout

Hermes discovers memory providers bundled-first, so a checkout must be synced to two
copies: `~/.hermes/plugins/lancedb-suite/` and
`~/.hermes/hermes-agent/plugins/memory/lancedb-suite/`. `scripts/deploy-local.sh` writes
both (every module, the skills, the visualizer files). Over a catalog install it stops
unless you pass `--overwrite-catalog-plugin` (or `--viz-only` to leave the plugin alone). A plugin change is live only
after `hermes gateway restart`; a dependency or Dockerfile change only after
`docker compose up -d --build`. Tests and conventions: [CONTRIBUTING.md](../CONTRIBUTING.md).

Older stores may need `scripts/migrate_graph_retention.py` (relation target ids and the
conflict ledger): back up first, run its dry run, then `--apply`. Maintenance and
compaction (`/api/maintenance/compact`) are covered in [maintenance.md](maintenance.md).

---
name: lancedb-setup
description: "Use when setting up lancedb-suite: guided, consented setup."
version: 1.0.0
---

# Guided setup of lancedb-suite

You are setting up the LanceDB memory suite for the user. Work in three phases:
look (read-only), propose (one message, then wait), apply (only what they agreed
to). Speak to the user in the language they normally use with you, in plain
words; keep commands and paths as they are.

Never change anything before the user says yes in phase 2. Read-only checks
need no permission.

## Phase 1: look (read-only)

Collect, quietly, what is already there. Skip a check whose answer you know.

| Check | How |
|---|---|
| Plugin installed and enabled | `hermes plugins list` (look for `lancedb-suite`) |
| Active memory provider | `hermes config get memory.provider` (or read `memory:` in `$HERMES_HOME/config.yaml`) |
| Setup already done | `memory.lancedb-suite.setup_done` in the same file: a revision number (older `true` = 1), or `declined` |
| Ollama and the model | `curl -fsS http://127.0.0.1:11434/api/tags` lists `nomic-embed-text` |
| Existing memories | `$HERMES_HOME/lancedb/memories.lance` exists; if the tools are loaded, `lancedb_list limit=1` |
| Visualizer running | `curl -fsS http://127.0.0.1:7777/api/stats` (Docker) or `:7778` (systemd) |
| Docker / systemd user units | `docker compose version`; `systemctl --user --version` |
| Daily review job | your cronjob tool, `action=list`: the "LanceDB daily memory review" job, or any job whose prompt already curates memory from recent sessions (then propose adapting that one, not a second job) |
| Connected platforms | `hermes status` (line `Platforms:`, e.g. `Discord, Telegram`); the surface of the current conversation (CLI, desktop, a platform) |
| Built-in memory | sizes of `$HERMES_HOME/memories/MEMORY.md` and `USER.md` against `memory.memory_char_limit` / `memory.user_char_limit` |
| Interpreter (package-manager installs) | `ls -d $HERMES_HOME/installs/*/environments/*/venv/bin/python3`; older installs use `$HERMES_HOME/hermes-agent/venv/bin/python` |

## Phase 2: propose, in one message

Write one message with three parts, then stop and wait for the answer.

1. **What I found**: two to five lines (what works, what is missing).
2. **What I will do** (the required part, nothing optional):
   - install and enable the plugin if it is not (`hermes plugins install lancedb-suite`, `hermes plugins enable lancedb-suite`; the enable step installs its Python dependencies);
   - `ollama pull nomic-embed-text` if the model is missing. If Ollama itself is missing, say so and ask the user to install it (https://ollama.com); do not install system packages yourself;
   - set `memory.provider: lancedb-suite` (`hermes config set memory.provider lancedb-suite`). If another provider is active, say which and that it will be replaced, and ask;
   - restart the gateway at the end (they run it, see Phase 3).
3. **Options**: number them, each with its default in brackets, so the user can answer "ok" or "1 no, 3 at 9:00".
   0. **How much I use memory** [proactive, recommended]: one plain sentence each.
      - **proactive**: I look in memory at the start of any task that touches your projects or setup, and I store decisions, fixes, paths and preferences as soon as they are settled, without asking. This is what makes the memory useful out of the box.
      - **normal**: I look before answering about past work, and store corrections, decisions and fixes.
      - **light**: I look when you ask, and store when you ask.
   1. **Visualizer** (a local web UI: graph, search, edits, health, maintenance) [Docker if `docker compose` works, otherwise none]: none / Docker (recommended) / systemd (no Docker, runs with a Python venv).
   2. **Reach it from other devices** (phone, laptop) [this machine only]: this machine only / LAN / Tailscale; and may those devices edit, or only read? Say plainly that the visualizer has no login: any device that can reach it reads every stored memory.
   3. **Daily memory review** (one agent run a day: stores what conversations taught, merges duplicates, repairs links, keeps MEMORY.md / USER.md lean) [yes, 13:00, conservative]. Offer the policies as a choice, one plain sentence each:
      - **conservative** (recommended): cleans LanceDB by itself (merges duplicates, repairs links, at most 8 deletions a run); in MEMORY.md / USER.md it only rephrases or compacts without losing anything, and asks before deleting or moving an entry;
      - **full auto**: also deletes and moves MEMORY.md / USER.md entries by itself (technical detail to LanceDB, personal facts to USER.md);
      - **report only**: stores new facts, and only proposes every other change;
      - **no review**.
      Also ask the time, and where to send the report: list the platforms they have connected (from `hermes status`, e.g. "Discord (your home channel)", "Telegram"), plus "here" and, on the desktop app, its inbox. Default: the platform they use most, else here.
   4. **Move technical notes out of the built-in memory now** [no]: only if MEMORY.md / USER.md hold paths, ports, commands or project internals. You would copy each into LanceDB, then remove the line, and show the list first.
   5. **Embedding model kept loaded** [30s]: longer (`10m`) avoids a 1-2 s delay on the first search after a pause, at the cost of ~350 MB of VRAM or RAM. Ask only if a local LLM shares the GPU.

If `setup_done` is already set, do not run this unless the user asked: offer only what is missing.

## Update: new choices after a plugin update

`hermes plugins update` runs no setup and shows no message, so the plugin's system-prompt block tells you when a release added setup choices the user never saw (it names them and the revision). Then, at a pause and not mid-task:

1. Look only at what those choices touch. A daily review job keeps the prompt it was created with: if one exists (the "LanceDB daily memory review" job, or another job that curates memory), compare its prompt with the current `DAILY_REVIEW_PROMPT` in the plugin's `__init__.py`.
2. One short message in the user's language: what is new, what it would change for them, the choice with its default (for the review: re-create the job with the current prompt and their policy, keeping their time and delivery, or leave it as is). Wait.
3. Apply what they agreed to, then set `memory.lancedb-suite.setup_done` to the revision the block named, also when they said no, so the offer does not come back.

## Phase 3: apply what was agreed

Do each step, check it, and report one line per step. Stop at the first failure and say what failed.

**Required**

- Plugin, model, provider as proposed. Then the gateway restart: you cannot restart the gateway you run in (it kills this turn, and one gateway serves every profile). Ask the user to run `hermes gateway restart` from a terminal. The `lancedb_*` tools appear in the next session.

**Visualizer (option 1)** needs the repository, since a catalog install ships only the plugin. Check out the exact commit the plugin was installed from, which a catalog install records in `.hermes-catalog.json`; never a tag, a tag can move:

```bash
git clone https://github.com/3L0935/hermes-lancedb-memory-suite ~/hermes-lancedb-memory-suite
cd ~/hermes-lancedb-memory-suite
git checkout "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sha"])' "$HERMES_HOME/plugins/lancedb-suite/.hermes-catalog.json")"
```

- No `.hermes-catalog.json` (plugin installed from GitHub or a checkout, so there is no catalog pin): tell the user, then use the tag of their plugin version, `git checkout "v$(grep '^version' "$HERMES_HOME/plugins/lancedb-suite/plugin.yaml" | awk '{print $2}')"`.
- Every command below runs with the `HERMES_HOME` of the profile the user wants to browse (the agent's own shell has it): the compose mounts and the systemd units follow it, so a named profile gets its own database, not the default one. One visualizer per host.
- The deploy always uses `--viz-only`: it installs the visualizer files and units and leaves the catalog-installed plugin untouched.

- Docker on Windows or macOS (Docker Desktop): skip the relay and the systemd units; set `LANCEDB_VIZ_OLLAMA_HOST=http://host.docker.internal:11434` in `.env` (Docker Desktop forwards it to the host), then step 2 and `docker compose up -d --build`. The hourly maintenance timer is systemd-only: offer a scheduled task that runs `python scripts/compact-if-needed.py --base-url http://127.0.0.1:7777` hourly, or skip it.
- Docker on Linux:
  1. Ollama relay (the container cannot reach `127.0.0.1:11434`), needs `socat`: `install -m 0644 systemd/ollama-container-relay.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now ollama-container-relay.service`. Skip it if Ollama already listens on the docker bridge; then set `LANCEDB_VIZ_OLLAMA_HOST=http://host.docker.internal:11434` in `.env`.
  2. `cp .env.example .env`; for option 2 set `LANCEDB_VIZ_BIND` (`0.0.0.0` for LAN + Tailscale, or the Tailscale IP only) and, if they may edit from there, `LANCEDB_VIZ_TRUSTED_HOSTS` with the exact addresses or names they will open it with. The visualizer has no login: every device on that network can read all memories.
  3. `docker compose up -d --build`, then `./scripts/deploy-local.sh --viz-only` (viz files and the hourly maintenance timer; the plugin is not touched), then `./scripts/verify-setup.sh`.
- systemd (no Docker):
  1. A venv for the visualizer: `python3 -m venv "$HERMES_HOME/lancedb-viz/venv" && "$HERMES_HOME/lancedb-viz/venv/bin/pip" install -r requirements.txt`.
  2. Drop-ins first (the shipped unit points at the old `hermes-agent/venv`), in `~/.config/systemd/user/lancedb-viz.service.d/override.conf`: `[Service]`, `ExecStart=`, then `ExecStart=<HERMES_HOME>/lancedb-viz/venv/bin/python <HERMES_HOME>/lancedb-viz/server.py --host 127.0.0.1 --port 7778` with `<HERMES_HOME>` written out as the absolute path (use `--host 0.0.0.0` for option 2, and add `Environment=LANCEDB_VIZ_TRUSTED_HOSTS=...` if they may edit); and in `~/.config/systemd/user/lancedb-viz-maintenance.service.d/override.conf`: `[Service]`, `Environment=LANCEDB_VIZ_URL=http://127.0.0.1:7778`.
  3. `./scripts/deploy-local.sh --viz-only --systemd-fallback` (copies the viz files, installs the units rendered on `$HERMES_HOME`, restarts the visualizer), then `systemctl --user enable --now lancedb-viz.service lancedb-viz-maintenance.timer` and `LANCEDB_VIZ_MODE=systemd ./scripts/verify-setup.sh`.
- Give the user the URL that answered.

**Daily review (option 3)**: create the job with your cronjob tool: `name="LanceDB daily memory review"`, their schedule, `skills=["lancedb-suite:memory-writing"]`, `prompt` = the `DAILY_REVIEW_PROMPT` string from the plugin's `__init__.py` with `{mode}` replaced by their policy (`conservative`, `full auto` or `report only`), `deliver` = their choice (a bare platform name such as `discord` or `telegram` posts to its home channel; `platform:chat_id` for a specific chat; omit for here; `inbox` on the desktop app), and `attach_to_session=true` unless the policy is full auto, so they can answer the report's proposals in its thread. The user can also do it alone with `/blueprint lancedb-suite:daily-review` (same policies in the form). The review only consolidates LanceDB when the visualizer answers; without one it still captures and handles the built-in memory.

**Built-in move (option 4)**: show the lines first. For each: `lancedb_add` (load `lancedb-suite:memory-writing` first), check it was stored, then remove the line with the memory tool. Personal facts stay in USER.md.

**Keep-alive (option 5)**: `hermes config set memory.lancedb-suite.embed_keep_alive 10m`.

**Memory use (option 0)**: `hermes config set memory.lancedb-suite.usage <proactive|normal|light>` (proactive is also the default when unset). If the user's own instructions (SOUL or equivalent) already say how to use memory, keep the level consistent with them and say so.

**Finish**

- `hermes config set memory.lancedb-suite.setup_done <revision>` with the revision named in the plugin's system-prompt block (`SETUP_REVISION` in `__init__.py`), or `declined` if they said no to everything, so you do not offer this again.
- Record the choices that matter later (visualizer mode and URL, review time and policies) in memory, as one LanceDB memory once the tools are loaded, or in MEMORY.md if they are not yet.
- Close with: what is running, the URL, the review time, and what they must still do (the gateway restart if pending).

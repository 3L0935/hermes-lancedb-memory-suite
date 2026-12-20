# Contributing

## Setup

```bash
git clone https://github.com/3L0935/hermes-lancedb-memory-suite.git
cd hermes-lancedb-memory-suite
```

You need Hermes Agent, Ollama, and Docker. See [docs/setup.md](docs/setup.md) for the full guide.

## Reproducible tests from a clean checkout

Hermes supplies the provider base classes and the tested Python environment.
Replace `/path/to/hermes-agent` with that checkout, then run from this repository:

```bash
PYTHONPATH=$PWD:/path/to/hermes-agent /path/to/hermes-agent/venv/bin/python -m pytest -q tests
node --check static/app.js
node --check static/graph.js
```

The Python command is the release gate. Ollama, the visualizer container, and a
live LanceDB database are not required; tests create temporary synthetic data.

## Project structure

```
plugin/          the memory provider (store.py, __init__.py, memory_contract.py, hubs.py) and its shipped skills
server/          visualizer backend (standard-library HTTP server, maintenance)
static/          visualizer frontend (vanilla JS: app.js, graph.js, index.html, style.css, tokens.css)
scripts/         deploy, verify, migrations, hub proposals, re-embedding; demo/ for logo and screenshots
systemd/         maintenance timer, Ollama relay for the container, fallback visualizer unit
audit/           retrieval benchmarks: public-bench/ (fictional, reproducible), repro/ (private calibration set)
docs/            user documentation; docs/dev/ for design history
```

Design history (plans, specs, measured investigations, known architecture boundaries)
lives in [docs/dev/](docs/dev/README.md). It records why things are the way they are; the
user documentation in `docs/` describes how they are now.

## Making changes

### Plugin (store.py, __init__.py)

The plugin runs inside Hermes' Python environment. On package-manager installs that is
`~/.hermes/installs/<id>/environments/<id>/venv/bin/python3` (older installs:
`~/.hermes/hermes-agent/venv/bin/python`), written `$HERMES_PY` below. Test imports after
any change. The provider directory is `lancedb-suite`, and a literal dotted import cannot
carry a hyphen (SyntaxError), so resolve it by name:

```bash
cd ~/.hermes/hermes-agent
"$HERMES_PY" -c "import importlib; print(importlib.import_module('plugins.memory.lancedb-suite').LanceDBMemoryProvider().name)"
```

A change to retrieval (router, gate, expansion, embeddings) or to the write contract is a
behavior change: run the public benchmark before and after
(`audit/public-bench/run_public_bench.py`) and say what moved in the PR. Behavior an agent
relies on (a shipped skill, a system-prompt line) is also tested with a real agent, not
only by unit tests.

### Visualizer (server/ + static/)

The canonical viz runs in the `lancedb-viz` Docker container on port 7777. Start
or recreate it from the repository root with `docker compose up -d --build`. Synchronize repository changes with:

```bash
./scripts/deploy-local.sh --dry-run
./scripts/deploy-local.sh
```

If `~/.hermes/plugins/lancedb-suite` came from the catalog (it holds
`.hermes-catalog.json`), the script stops instead of replacing the pinned plugin: pass
`--overwrite-catalog-plugin` to deploy your checkout over it on purpose, or `--viz-only`
to deploy the visualizer alone.

After changes:

- `static/` files (HTML/CSS/JS): instant, just refresh the browser
- `server/server.py` or `server/maintenance.py`: the deploy script restarts `lancedb-viz`
- `plugin/`: restart `hermes-gateway` separately; the deploy script cannot reload an imported Python module

The disabled systemd service on port 7778 is a recovery fallback, not the
normal contributor deployment.

### Frontend pitfalls

The SPA is split across 4 files. Two rules to avoid silent JS deaths:

1. **Never duplicate `const` declarations** between `graph.js` and `app.js`. If `catColors` is declared in `graph.js`, don't redeclare it in `app.js` — the browser throws `SyntaxError: Identifier has already been declared` and ALL JS dies silently.
2. **Any function using `await` must be `async function`**. Missing `async` kills the entire script with no visible error in the UI.

### Scripts

Test scripts against your local DB before committing:

```bash
"$HERMES_PY" scripts/reembed-entries.py --dry-run
python3 scripts/auto-merge-duplicates.py --threshold 0.92
```

## Commit style

```
type: concise subject line

Types: fix, feat, refactor, docs, chore
```

## Before pushing

1. `./scripts/deploy-local.sh --dry-run` — inspect the exact sync/restart actions
2. `./scripts/deploy-local.sh` — synchronize and restart the canonical container
3. `systemctl --user restart hermes-gateway.service` — required when `plugin/` changed
4. `curl -s http://localhost:7777/api/stats | python3 -m json.tool` — API responds
5. `./scripts/verify-setup.sh` — smoke test passes
6. No personal references (paths, usernames, project names) in docs or code comments

## License

By contributing, you agree your changes are licensed under MIT.

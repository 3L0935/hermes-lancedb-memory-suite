#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_AGENT_HOME="${HERMES_AGENT_HOME:-$HERMES_HOME/hermes-agent}"
CANONICAL="$HERMES_HOME/plugins/lancedb-suite"
RUNTIME="$HERMES_AGENT_HOME/plugins/memory/lancedb-suite"
VIZ="$HERMES_HOME/lancedb-viz"
UNIT="$HOME/.config/systemd/user/lancedb-viz.service"
MAINTENANCE_UNIT="$HOME/.config/systemd/user/lancedb-viz-maintenance.service"
MAINTENANCE_TIMER="$HOME/.config/systemd/user/lancedb-viz-maintenance.timer"
DRY_RUN=0
SYSTEMD_FALLBACK=0
# --viz-only: deploy the visualizer, its scripts and the systemd units, never the
# plugin. That is the mode for a catalog install: the plugin there is pinned to an
# exact commit by the catalog, and a checkout must not replace it.
VIZ_ONLY=0
OVERWRITE_CATALOG_PLUGIN=0

usage() {
  printf 'Usage: %s [--dry-run] [--systemd-fallback] [--viz-only] [--overwrite-catalog-plugin]\n' "$0" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --systemd-fallback) SYSTEMD_FALLBACK=1 ;;
    --viz-only) VIZ_ONLY=1 ;;
    --overwrite-catalog-plugin) OVERWRITE_CATALOG_PLUGIN=1 ;;
    *)
      usage
      exit 2
      ;;
  esac
  shift
done

# A catalog install leaves .hermes-catalog.json (repo + pinned sha) in the plugin
# directory. Syncing a checkout over it would swap catalog-verified code for
# whatever is checked out, so a plugin deploy there needs an explicit opt-in.
if [[ "$VIZ_ONLY" -eq 0 && -f "$CANONICAL/.hermes-catalog.json" && "$OVERWRITE_CATALOG_PLUGIN" -eq 0 ]]; then
  printf '%s is a catalog install (.hermes-catalog.json).\n' "$CANONICAL" >&2
  printf 'Use --viz-only to deploy the visualizer alone, or --overwrite-catalog-plugin\n' >&2
  printf 'to replace the catalog-pinned plugin with this checkout on purpose.\n' >&2
  exit 3
fi

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '+ '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

wait_for_http() {
  local url="$1"
  local attempt
  for attempt in {1..20}; do
    if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  printf 'Timed out waiting for %s\n' "$url" >&2
  return 1
}

run install -d "$VIZ/static" "$VIZ/scripts" "$(dirname "$UNIT")"
if [[ "$VIZ_ONLY" -eq 0 ]]; then
  run install -d "$CANONICAL" "$RUNTIME"
  # Every module of the plugin: a fixed list once left hubs.py behind and the
  # provider failed to import after a gateway restart.
  for file in plugin.yaml $(cd "$ROOT/plugin" && ls *.py); do
    run install -m 0644 "$ROOT/plugin/$file" "$CANONICAL/$file"
    run install -m 0644 "$ROOT/plugin/$file" "$RUNTIME/$file"
  done
  # Skills ship inside the plugin (registered as lancedb-suite:<name>).
  for skill_dir in "$ROOT"/plugin/skills/*/; do
    name="$(basename "$skill_dir")"
    for target in "$CANONICAL" "$RUNTIME"; do
      run install -d "$target/skills/$name"
      run install -m 0644 "$skill_dir/SKILL.md" "$target/skills/$name/SKILL.md"
    done
  done
fi
run install -m 0644 "$ROOT/server/server.py" "$VIZ/server.py"
# server.py imports maintenance.py (health diagnostics + manual compaction);
# without it the deployed viz fails to import and serves no new routes.
run install -m 0644 "$ROOT/server/maintenance.py" "$VIZ/maintenance.py"
# The Review page loads audit-memory-format.py at runtime. Shipping only
# compact-if-needed.py left /api/review failing with "No such file or directory"
# in production, so every script server.py can load is deployed.
# memory_contract.py goes beside it because the script imports the contract, and the
# deployed viz directory has no plugin/ subdirectory to fall back on.
run install -m 0755 "$ROOT/scripts/compact-if-needed.py" "$VIZ/scripts/compact-if-needed.py"
run install -m 0755 "$ROOT/scripts/audit-memory-format.py" "$VIZ/scripts/audit-memory-format.py"
run install -m 0644 "$ROOT/plugin/memory_contract.py" "$VIZ/scripts/memory_contract.py"
for file in "$ROOT"/static/*; do
  run install -m 0644 "$file" "$VIZ/static/$(basename "$file")"
done
# The units ship with %h/.hermes; render them on the active HERMES_HOME so a named
# profile's visualizer reads that profile's database, not the default one.
install_unit() {
  local src="$1" dest="$2"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '+ render %q -> %q (%%h/.hermes -> %q)\n' "$src" "$dest" "$HERMES_HOME"
  else
    local home_escaped
    home_escaped="$(printf '%s' "$HERMES_HOME" | sed 's/[&|\\]/\\&/g')"
    sed "s|%h/\.hermes|$home_escaped|g" "$src" > "$dest.tmp"
    chmod 0644 "$dest.tmp"
    mv "$dest.tmp" "$dest"
  fi
}
install_unit "$ROOT/systemd/lancedb-viz.service" "$UNIT"
install_unit "$ROOT/systemd/lancedb-viz-maintenance.service" "$MAINTENANCE_UNIT"
run install -m 0644 "$ROOT/systemd/lancedb-viz-maintenance.timer" "$MAINTENANCE_TIMER"
run systemctl --user daemon-reload

if [[ "$SYSTEMD_FALLBACK" -eq 1 ]]; then
  run systemctl --user restart lancedb-viz.service
else
  run docker restart lancedb-viz
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  if [[ "$SYSTEMD_FALLBACK" -eq 1 ]]; then
    systemctl --user is-active --quiet lancedb-viz.service
    wait_for_http http://127.0.0.1:7778/
    printf 'Deployment verified: optional systemd fallback active on 127.0.0.1:7778\n'
  else
    docker inspect --format '{{.State.Running}}' lancedb-viz | grep -qx true
    wait_for_http http://127.0.0.1:7777/
    run systemctl --user enable --now lancedb-viz-maintenance.timer
    printf 'Deployment verified: primary Docker viz active on 127.0.0.1:7777\n'
  fi
else
  if [[ "$SYSTEMD_FALLBACK" -eq 0 ]]; then
    run systemctl --user enable --now lancedb-viz-maintenance.timer
  fi
  printf 'Dry-run only; no files or services changed.\n'
fi
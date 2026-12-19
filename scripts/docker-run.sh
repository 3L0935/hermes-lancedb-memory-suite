#!/usr/bin/env bash
# Build and start the visualizer with the repository's docker-compose.yml.
# Usage: ./scripts/docker-run.sh [--rebuild]
# Kept for old instructions; it is `docker compose up -d [--build]` from the
# repository root, so ports, mounts, .env and the Ollama relay match the
# documented deployment.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ "${1:-}" == "--rebuild" ]] || ! docker image inspect lancedb-viz:local >/dev/null 2>&1; then
  docker compose up -d --build
else
  docker compose up -d
fi
PORT=7777
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS "http://127.0.0.1:${PORT}/api/stats" >/dev/null 2>&1; then
    printf 'LanceDB Viz running at http://127.0.0.1:%s\n' "$PORT"
    exit 0
  fi
  sleep 2
done
printf 'Container started but /api/stats does not answer yet: docker logs lancedb-viz\n' >&2
exit 1

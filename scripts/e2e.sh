#!/usr/bin/env bash
# Build jukebox, start it with real OwnTone and a fifo speaker, run the end-to-end
# checks, and tear everything down (also on failure). Safe to rerun.
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE=(docker compose -f tests/integration/compose.e2e.yaml)

# Test the production OwnTone config, plus a fifo output standing in for speakers.
{
  cat deploy/owntone.conf
  printf '\nfifo {\n\tnickname = "E2E Fifo"\n\tpath = "/var/cache/owntone/fifo"\n}\n'
} > tests/integration/.owntone.e2e.conf

cleanup() {
  if [[ "${KEEP:-0}" != "1" ]]; then
    "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
"${COMPOSE[@]}" up -d --build --wait --wait-timeout 180 jukebox owntone fifo-reader lan-probe
if ! python3 -I tests/integration/e2e.py; then
  echo "--- jukebox logs"; "${COMPOSE[@]}" logs --tail 60 jukebox
  echo "--- owntone logs"; "${COMPOSE[@]}" logs --tail 60 owntone | grep -v 'main: -'
  exit 1
fi

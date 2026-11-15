#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

export GRAFIT_DEMO_PORT="${GRAFIT_DEMO_PORT:-3199}"
export UID

compose=(docker compose -p grafit-screenshots -f docker-compose.demo.yml --profile screenshots)

cleanup() {
    "${compose[@]}" down --volumes --remove-orphans
}
trap cleanup EXIT

cleanup
mkdir -p docs/screenshots
"${compose[@]}" build screenshots
"${compose[@]}" up --detach grafana
"${compose[@]}" run --rm --no-deps screenshots "$@"

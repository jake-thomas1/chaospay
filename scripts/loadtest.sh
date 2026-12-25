#!/usr/bin/env bash
# Measure API latency in a throwaway Compose project with its own empty database.
# Usage: scripts/loadtest.sh [rounds] [seconds per measurement]
# Close other programs first: anything else that uses the CPU changes the result.
set -euo pipefail
cd "$(dirname "$0")/.."

rounds="${1:-3}"
duration="${2:-8}"
random() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

# These override .env, so the demo's database and passwords are never touched.
CHAOSPAY_ADMIN_TOKEN="$(random)"
POSTGRES_PASSWORD="$(random)"
CHAOSPAY_DB_APP_PASSWORD="$(random)"
export CHAOSPAY_ADMIN_TOKEN POSTGRES_PASSWORD CHAOSPAY_DB_APP_PASSWORD
export COMPOSE_PROGRESS=quiet  # keep container messages out of the results
export CHAOSPAY_PORT="${CHAOSPAY_LOAD_PORT:-18000}"

compose() { docker compose --project-name chaospay-load "$@"; }
trap 'compose down --volumes --timeout 5 >/dev/null 2>&1' EXIT

compose build --quiet api
compose up --detach --wait api worker >/dev/null 2>&1

echo "Commit:   $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "CPU:      $(lscpu | sed -n 's/^Model name: *//p' | head -1), $(nproc) logical CPUs visible"
echo "Memory:   $(free -h | awk '/^Mem:/ {print $2}')"
echo "Kernel:   $(uname -sr)"
echo "Docker:   $(docker version --format '{{.Server.Version}}')"
echo "Postgres: $(compose exec -T postgres postgres --version)"
echo "Setup:     1 API process, 1 worker, all containers on this machine"

# Rounds go through every level, so a slow spell or a growing database affects them equally.
for ((round = 1; round <= rounds; round++)); do
  for concurrency in 1 8 32; do
    printf '\nRound %s: ' "$round"
    compose run --rm --no-TTY --no-deps runner loadtest \
      --concurrency "$concurrency" --duration "$duration" --warmup 1 || {
        echo "Stopped: this measurement had errors, so its figures are not valid." >&2
        exit 1
      }
  done
done

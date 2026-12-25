#!/usr/bin/env bash
# Build and start everything, then test both sample shops.
# Succeeds only if the buggy shop fails and the correct shop passes.
set -euo pipefail
cd "$(dirname "$0")/.."

seed="${1:-7}"
random() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

if [[ ! -f .env ]]; then
  # Postgres keeps the password it was created with, so new secrets would not open old data.
  volume="${COMPOSE_PROJECT_NAME:-chaospay}_postgres-data"
  if docker volume inspect "$volume" >/dev/null 2>&1; then
    echo "There is a database from an earlier setup, but no .env file with its passwords." >&2
    echo "Copy that setup's .env here, or delete its data with: docker compose down --volumes" >&2
    exit 1
  fi
  (
    umask 077
    printf 'CHAOSPAY_ADMIN_TOKEN=%s\nPOSTGRES_PASSWORD=%s\nCHAOSPAY_DB_APP_PASSWORD=%s\n' \
      "$(random)" "$(random)" "$(random)" > .env
  )
  echo "Created .env with random secrets."
fi

docker compose build api
docker compose up --detach --wait

run_shop() {
  docker compose run --rm --no-TTY runner test --shop-url "http://$1" --name "$2" --seed "$seed"
}

buggy=0
run_shop shop-buggy:8001 buggy-shop || buggy=$?
echo
correct=0
run_shop shop-correct:8002 correct-shop || correct=$?
echo

port="$(docker compose port api 8000 | sed 's/.*://')"
echo "Dashboard: http://127.0.0.1:${port}  (sign in with CHAOSPAY_ADMIN_TOKEN from .env)"
echo "Stop with: docker compose down        (add --volumes to delete the data too)"

if [[ $buggy -eq 1 && $correct -eq 0 ]]; then
  echo "Demo OK: the buggy shop failed and the correct shop passed."
else
  echo "Unexpected result: buggy shop exited $buggy (wanted 1), correct shop exited $correct (wanted 0)." >&2
  exit 1
fi

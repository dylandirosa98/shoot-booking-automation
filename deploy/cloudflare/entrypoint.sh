#!/bin/sh
# Starts the scheduler inside its Cloudflare container.
#
# 1. Restore /data/db.sqlite3 from R2 (the container's disk is wiped on every restart or sleep).
# 2. Run Litestream, which streams every database change back to R2 while it runs the web server.
#    On shutdown (SIGTERM) Litestream stops the web server, then makes a final copy to R2.
#
# It refuses to start with an empty database unless ALLOW_EMPTY_DATABASE=true, so a wrong bucket
# or a missing R2 key can never quietly start a blank scheduler (which would then be copied to R2).
set -eu

DB=/data/db.sqlite3
CONFIG=/app/deploy/cloudflare/litestream.yml
export DATABASE_URL="sqlite:///${DB}"
export SCHEDULER_JOBS="${SCHEDULER_JOBS:-external}"
export LITESTREAM_PATH="${LITESTREAM_PATH:-scheduler/db.sqlite3}"

if [ -z "${LITESTREAM_BUCKET:-}" ]; then
  if [ "${ALLOW_NO_REPLICA:-false}" = "true" ]; then
    echo "entrypoint: LITESTREAM_BUCKET not set; running WITHOUT a copy in R2 (local testing only)." >&2
    exec /app/deploy/cloudflare/serve.sh
  fi
  echo "entrypoint: LITESTREAM_BUCKET is not set; refusing to run without the R2 copy of the database." >&2
  exit 1
fi

for name in LITESTREAM_ENDPOINT LITESTREAM_ACCESS_KEY_ID LITESTREAM_SECRET_ACCESS_KEY; do
  eval "value=\${$name:-}"
  if [ -z "$value" ]; then
    echo "entrypoint: $name is not set." >&2
    exit 1
  fi
done

if [ ! -f "$DB" ]; then
  echo "entrypoint: restoring the database from R2 (${LITESTREAM_BUCKET}/${LITESTREAM_PATH})..."
  litestream restore -config "$CONFIG" -if-replica-exists "$DB"
fi

if [ ! -f "$DB" ]; then
  if [ "${ALLOW_EMPTY_DATABASE:-false}" != "true" ]; then
    echo "entrypoint: no database copy found in R2 at ${LITESTREAM_BUCKET}/${LITESTREAM_PATH}." >&2
    echo "entrypoint: refusing to start an empty scheduler. Seed R2 first (scripts/cloudflare/seed-r2.sh)," >&2
    echo "entrypoint: or set ALLOW_EMPTY_DATABASE=true for a brand-new install." >&2
    exit 1
  fi
  echo "entrypoint: no copy in R2 and ALLOW_EMPTY_DATABASE=true: starting a new, empty database."
fi

exec litestream replicate -config "$CONFIG" -exec /app/deploy/cloudflare/serve.sh

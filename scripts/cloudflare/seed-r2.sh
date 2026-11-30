#!/usr/bin/env bash
# Upload a SQLite database to R2 as the scheduler's starting copy (run once, at cutover).
#
#   scripts/cloudflare/seed-r2.sh /path/to/scheduler.sqlite3
#
# Needs Docker and the same R2 settings the container uses, in the environment:
#   LITESTREAM_BUCKET, LITESTREAM_ENDPOINT, LITESTREAM_ACCESS_KEY_ID, LITESTREAM_SECRET_ACCESS_KEY
#   (optional) LITESTREAM_PATH (default scheduler/db.sqlite3), IMAGE (default puckpro-scheduler:dev),
#   DOCKER_NETWORK (for the local check), FORCE=1 to replace an existing copy (never needed at cutover).
#
# It refuses to write over a copy that already exists in R2, then restores what it uploaded into a
# scratch file and checks it is identical (SQLite integrity check + same row count in every table).
set -euo pipefail

DB=${1:?usage: seed-r2.sh /path/to/scheduler.sqlite3}
DB=$(cd "$(dirname "$DB")" && pwd)/$(basename "$DB")
IMAGE=${IMAGE:-puckpro-scheduler:dev}
: "${LITESTREAM_BUCKET:?set LITESTREAM_BUCKET}" "${LITESTREAM_ENDPOINT:?set LITESTREAM_ENDPOINT}"
: "${LITESTREAM_ACCESS_KEY_ID:?set LITESTREAM_ACCESS_KEY_ID}" "${LITESTREAM_SECRET_ACCESS_KEY:?set LITESTREAM_SECRET_ACCESS_KEY}"
export LITESTREAM_PATH=${LITESTREAM_PATH:-scheduler/db.sqlite3}

[ -f "$DB" ] || { echo "seed-r2: $DB does not exist" >&2; exit 1; }
python3 -c "import sqlite3,sys; sqlite3.connect(sys.argv[1]).execute('PRAGMA wal_checkpoint(TRUNCATE)')" "$DB"

run() {
  docker run --rm ${DOCKER_NETWORK:+--network "$DOCKER_NETWORK"} \
    -e LITESTREAM_BUCKET -e LITESTREAM_ENDPOINT -e LITESTREAM_ACCESS_KEY_ID -e LITESTREAM_SECRET_ACCESS_KEY -e LITESTREAM_PATH \
    -v "$DB":/seed/db.sqlite3:ro --user 0 --entrypoint sh "$IMAGE" -c "$1"
}
CONFIG=/app/deploy/cloudflare/litestream.yml

if [ "${FORCE:-0}" != "1" ]; then
  if run "litestream restore -config $CONFIG -if-replica-exists -o /tmp/existing.sqlite3 /data/db.sqlite3 && test -f /tmp/existing.sqlite3"; then
    echo "seed-r2: a database copy already exists at $LITESTREAM_BUCKET/$LITESTREAM_PATH; not overwriting it." >&2
    echo "seed-r2: (delete that prefix in R2 first, or FORCE=1 if you are sure)" >&2
    exit 1
  fi
fi

echo "seed-r2: uploading $(basename "$DB") ($(du -h "$DB" | cut -f1)) to $LITESTREAM_BUCKET/$LITESTREAM_PATH ..."
# Litestream takes a snapshot when replication starts and makes a final sync when -exec's command exits.
run "cp /seed/db.sqlite3 /data/db.sqlite3 && litestream replicate -config $CONFIG -exec 'sleep 5'"

echo "seed-r2: restoring it back to check the upload ..."
HERE=$(cd "$(dirname "$0")/../.." && pwd)
expected=$(python3 "$HERE/deploy/cloudflare/db_summary.py" "$DB")
actual=$(run "litestream restore -config $CONFIG -o /tmp/check.sqlite3 /data/db.sqlite3 && python /app/deploy/cloudflare/db_summary.py /tmp/check.sqlite3")
if [ "$expected" != "$actual" ]; then
  echo "seed-r2: the copy restored from R2 does not match $DB" >&2
  diff <(echo "$expected") <(echo "$actual") >&2 || true
  exit 1
fi
echo "seed-r2: OK — R2 holds an exact copy ($(echo "$expected" | awk -F'|' '{s+=$2} END {print s}') rows in $(echo "$expected" | wc -l) tables)."

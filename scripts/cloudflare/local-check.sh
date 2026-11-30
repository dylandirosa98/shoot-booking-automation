#!/usr/bin/env bash
# Proves the Cloudflare container works before anything is deployed.
#
#   scripts/cloudflare/local-check.sh [database.sqlite3]
#
# Runs the real image next to SeaweedFS (an S3 server standing in for R2) on a Docker network with
# NO internet access, so the app cannot reach Google, Pipedrive or anyone else whatever data it has.
# With no argument it uses a small generated database; pass a copy made by `copy_database` to test
# with real data (the copy is never modified; checks write only to a scratch copy inside Docker).
#
# Checks: refuses to start without a copy in R2 -> seeds R2 -> starts -> health, login wall, staff
# sign-in through the HTTPS proxy headers, footage feed, timed jobs -> a change survives a normal
# stop -> a change survives a hard crash (kill -9) -> reports memory and response times.
#
# CPUS / MEMORY default to Cloudflare's "basic" instance (1/4 vCPU, 1 GiB). Try CPUS=0.0625 MEMORY=256m
# for "lite". IMAGE (default puckpro-scheduler:check), SKIP_BUILD=1 to reuse a built image.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
IMAGE=${IMAGE:-puckpro-scheduler:check}
CPUS=${CPUS:-0.25}
MEMORY=${MEMORY:-1g}
NET=pp-sched-check
S3=pp-sched-check-s3
APP=pp-sched-check-app
BUCKET=scheduler-check
HOSTNAME_PUBLIC=scheduler.puckpromedia.com
CRON_SECRET=check-cron-secret-$RANDOM$RANDOM
FEED_SECRET=check-feed-secret-$RANDOM$RANDOM
WORK=$(mktemp -d)
PASS=0
FAIL=0

cleanup() {
  docker rm -f "$APP" "$S3" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
step() { printf '\n\033[1m%s\033[0m\n' "$*"; }
check() { local name=$1; shift; if "$@"; then ok "$name"; else bad "$name"; fi; }

r2_env=(-e LITESTREAM_BUCKET=$BUCKET -e LITESTREAM_ENDPOINT=http://$S3:8333
        -e LITESTREAM_ACCESS_KEY_ID=local -e LITESTREAM_SECRET_ACCESS_KEY=local)

start_app() {  # start a fresh container (fresh disk, like a Cloudflare restart)
  docker rm -f "$APP" >/dev/null 2>&1 || true
  docker run -d --name "$APP" --network "$NET" --cpus "$CPUS" --memory "$MEMORY" \
    "${r2_env[@]}" -e LITESTREAM_PATH="${1:-scheduler/db.sqlite3}" \
    -e SECRET_KEY=local-check-secret-key -e DEBUG=False \
    -e PUBLIC_HOSTS=$HOSTNAME_PUBLIC -e BEHIND_HTTPS_PROXY=true -e REQUIRE_LOGIN=true \
    -e SCHEDULER_JOBS=external -e CRON_SECRET=$CRON_SECRET -e FOOTAGE_FEED_SECRET=$FEED_SECRET \
    -e WEB_CONCURRENCY="${WEB_CONCURRENCY:-2}" \
    "$IMAGE" >/dev/null
}

wait_healthy() {
  local started=$SECONDS
  for _ in $(seq 1 180); do
    if [ "$(docker inspect -f '{{.State.Running}}' "$APP" 2>/dev/null)" != "true" ]; then return 1; fi
    if docker exec "$APP" python /app/deploy/cloudflare/probe.py get /healthz 2>/dev/null | grep -q '^200 '; then
      BOOT_SECONDS=$((SECONDS - started)); return 0
    fi
    sleep 1
  done
  return 1
}

probe() { docker exec "$APP" python /app/deploy/cloudflare/probe.py "$@" --host=$HOSTNAME_PUBLIC; }
shell() { docker exec -e DATABASE_URL=sqlite:////data/db.sqlite3 -e SCHEDULER_JOBS=external "$APP" \
            python manage.py shell --no-imports -v 0 -c "$1" 2>/dev/null | tail -n 1; }

# ---------------------------------------------------------------------------
step "Setup"
if [ "${SKIP_BUILD:-0}" != "1" ]; then
  docker build -q -t "$IMAGE" "$ROOT" >/dev/null && ok "image builds ($IMAGE, $(docker image inspect -f '{{.Size}}' "$IMAGE" | awk '{printf "%d MB", $1/1e6}'))"
fi
docker network create --internal "$NET" >/dev/null
docker run -d --name "$S3" --network "$NET" chrislusf/seaweedfs:3.97 server -s3 -dir=/data -ip=$S3 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$S3" sh -c "echo 's3.bucket.create -name $BUCKET' | weed shell -master=$S3:9333 -filer=$S3:8888" 2>/dev/null \
    | grep -q "created bucket\|already exists" && break
  sleep 1
done
ok "S3 stand-in for R2 is up (no internet on this network)"

if [ $# -ge 1 ]; then
  cp "$1" "$WORK/seed.sqlite3"
  echo "  using a copy of $1"
else
  # Generate a small database with the image itself (no Python setup needed on this computer).
  docker run --rm --network none -v "$WORK":/out --user 0 --entrypoint sh "$IMAGE" -c '
    export DATABASE_URL=sqlite:////out/seed.sqlite3 SCHEDULER_JOBS=external SECRET_KEY=x
    python manage.py migrate --noinput -v 0 && python manage.py shell --no-imports -v 0 -c "
from django.utils import timezone; from datetime import timedelta
from scheduler.models import Videographer, Shoot
v = Videographer.objects.create(name=\"Check Person\", email=\"check@example.com\", state=\"PA\", rating=4)
for i in range(40):
    Shoot.objects.create(pipedrive_activity_id=str(9000+i), location=\"Rink %d, Philadelphia, PA\" % i,
        shoot_datetime=timezone.now()+timedelta(days=i-5), confirmed_videographer=v if i % 2 else None)
"' >/dev/null
  echo "  using a generated database (40 shoots)"
fi
SHOOTS_IN_FEED_WINDOW=$(python3 - "$WORK/seed.sqlite3" <<'PY'
import sqlite3, sys, datetime
db = sqlite3.connect(sys.argv[1])
now = datetime.datetime.now(datetime.UTC)
lo = (now - datetime.timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
hi = (now + datetime.timedelta(days=180)).strftime("%Y-%m-%d %H:%M:%S")
print(db.execute("select count(*) from scheduler_shoot where shoot_datetime between ? and ?", (lo, hi)).fetchone()[0])
PY
)

# ---------------------------------------------------------------------------
step "Refuses to start without a database copy in R2"
start_app "nothing-here/db.sqlite3"
docker wait "$APP" >/dev/null 2>&1 || true
code=$(docker inspect -f '{{.State.ExitCode}}' "$APP")
check "exits instead of starting an empty scheduler (exit $code)" test "$code" != 0
check "says why" sh -c "docker logs $APP 2>&1 | grep -q 'refusing to start an empty scheduler'"

step "Seed R2 with the database"
check "seed-r2.sh uploads and verifies the copy" env DOCKER_NETWORK=$NET IMAGE=$IMAGE LITESTREAM_BUCKET=$BUCKET \
  LITESTREAM_ENDPOINT=http://$S3:8333 LITESTREAM_ACCESS_KEY_ID=local LITESTREAM_SECRET_ACCESS_KEY=local \
  "$ROOT/scripts/cloudflare/seed-r2.sh" "$WORK/seed.sqlite3"
check "seed-r2.sh refuses to overwrite it" sh -c "! env DOCKER_NETWORK=$NET IMAGE=$IMAGE LITESTREAM_BUCKET=$BUCKET \
  LITESTREAM_ENDPOINT=http://$S3:8333 LITESTREAM_ACCESS_KEY_ID=local LITESTREAM_SECRET_ACCESS_KEY=local \
  $ROOT/scripts/cloudflare/seed-r2.sh $WORK/seed.sqlite3 >/dev/null 2>&1"

# ---------------------------------------------------------------------------
step "Start from R2 (CPUS=$CPUS MEMORY=$MEMORY)"
start_app
if wait_healthy; then ok "healthy after ${BOOT_SECONDS}s (restore + migrate + gunicorn)"; else
  bad "did not become healthy"; docker logs "$APP" 2>&1 | tail -30; exit 1; fi
check "restored, not empty: same shoots as the seed" test "$(shell 'from scheduler.models import Shoot; print(Shoot.objects.count())')" = \
  "$(python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('select count(*) from scheduler_shoot').fetchone()[0])" "$WORK/seed.sqlite3")"

step "Web"
check "/healthz answers"                      sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py get /healthz | grep -q '^200 .*\"jobs\": \"external\"'"
check "dashboard needs a login"               sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py get / --host=$HOSTNAME_PUBLIC | grep -q '^302 .* /admin/login/?next=/'"
check "send-invite button is refused when signed out" sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py post /shoots/1/manual-send/ --host=$HOSTNAME_PUBLIC | grep -Eq '^(302|403) '"
check "unknown host is rejected"              sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py get /healthz --host=evil.example.com | grep -q '^400 '"
shell "from django.contrib.auth.models import User; User.objects.create_user('local-check', password='local-check-pw-1234', is_staff=True)" >/dev/null
check "staff sign-in works through the HTTPS proxy headers (CSRF + Secure cookies)" \
  sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py login local-check local-check-pw-1234 --host=$HOSTNAME_PUBLIC | grep -q '^200 .*dashboard OK'"
check "footage feed refuses a wrong secret"   sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py get /api/footage/shoots/ wrong --host=$HOSTNAME_PUBLIC | grep -q '^401 '"
feed=$(probe get /api/footage/shoots/ "$FEED_SECRET")
feed_count=$(docker exec "$APP" python -c "
import http.client, json
c = http.client.HTTPConnection('127.0.0.1', 8080); c.request('GET', '/api/footage/shoots/', headers={'Host': '$HOSTNAME_PUBLIC', 'Authorization': 'Bearer $FEED_SECRET'})
print(len(json.loads(c.getresponse().read())['shoots']))")
check "footage feed (what video.puckpromedia.com reads) returns all $SHOOTS_IN_FEED_WINDOW shoots in its window" test "$feed_count" = "$SHOOTS_IN_FEED_WINDOW"

step "Timed jobs (what the Worker's cron calls)"
check "refuses without the cron secret"  sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py post /internal/cron/poll-invites/ --host=$HOSTNAME_PUBLIC | grep -q '^403 '"
check "shoot-reminders tick (off by default)" sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py post /internal/cron/shoot-reminders/?wait=1 $CRON_SECRET --host=$HOSTNAME_PUBLIC | grep -q '^200 .*disabled'"
poll=$(probe post "/internal/cron/poll-invites/?wait=1" "$CRON_SECRET")
case "$poll" in
  200*) ok "poll-invites tick ran: ${poll%% \{*}ms" ;;
  *)    bad "poll-invites tick: $poll" ;;
esac
check "the cron's normal call starts the job in the background (202)" sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py post /internal/cron/shoot-reminders/ $CRON_SECRET --host=$HOSTNAME_PUBLIC | grep -q '^202 '"
sleep 2
check "/healthz reports the last runs" sh -c "docker exec $APP python /app/deploy/cloudflare/probe.py get /healthz | grep -q '\"poll-invites\": {\"status\": \"ok\"'"

# ---------------------------------------------------------------------------
step "Durability: a change survives a normal stop (deploys, sleep, host maintenance)"
marker="stop-check-$RANDOM"
shell "from scheduler.models import Videographer; Videographer.objects.create(name='$marker', email='x@example.com', state='PA', rating=1)" >/dev/null
docker stop -t 60 "$APP" >/dev/null
check "Litestream made its final copy on shutdown" sh -c "docker logs $APP 2>&1 | grep -q 'litestream shut down'"
start_app
wait_healthy || { bad "restart failed"; docker logs "$APP" 2>&1 | tail -20; }
check "the change is there after a restart on a fresh disk" test "$(shell "from scheduler.models import Videographer; print(Videographer.objects.filter(name='$marker').count())")" = 1

step "Durability: a change survives a hard crash (kill -9, no chance to clean up)"
marker="crash-check-$RANDOM"
shell "from scheduler.models import Videographer; Videographer.objects.create(name='$marker', email='x@example.com', state='PA', rating=1)" >/dev/null
sleep 3   # Litestream ships changes about once a second
docker kill -s KILL "$APP" >/dev/null
start_app
wait_healthy || { bad "restart after crash failed"; docker logs "$APP" 2>&1 | tail -20; }
check "the change is there after a crash" test "$(shell "from scheduler.models import Videographer; print(Videographer.objects.filter(name='$marker').count())")" = 1
check "database passes SQLite's integrity check" test "$(shell "from django.db import connection; c = connection.cursor(); c.execute('PRAGMA integrity_check'); print(c.fetchone()[0])")" = ok

# ---------------------------------------------------------------------------
step "Size and speed (CPUS=$CPUS MEMORY=$MEMORY)"
login_line=$(probe login local-check local-check-pw-1234)
feed_line=$(probe get /api/footage/shoots/ "$FEED_SECRET")
mem=$(docker stats --no-stream --format '{{.MemUsage}}' "$APP")
echo "  boot to healthy:         ${BOOT_SECONDS}s"
echo "  dashboard (signed in):   $(echo "$login_line" | awk '{print $2}') ms"
echo "  footage feed:            $(echo "$feed_line" | awk '{print $2}') ms"
echo "  memory in use:           $mem"

printf '\n%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" = 0 ]

# Running the scheduler on Cloudflare (moving off Railway)

Status: **live on Cloudflare since 2026-11-30 15:09 ET** (branch `feat/cloudflare-migration`, deployed from it).
Railway's app is paused (`railway down`) and disconnected from GitHub (so a push to `main` can't start it
again next to Cloudflare); the Railway project and its Postgres are kept, unchanged, for a rollback (below)
until the Cloudflare version has run for a while.

**Shipping a change now:** pushing to `main` deploys nothing. Merge it into this branch (or this branch into
`main`), then `cd cloudflare && npm run deploy` (Docker needed). The container restarts in about 10 s.

**Dec 2, 2026 deploy** (Worker version `06e7d221`, commit `e6e643c` = `feat/studio-api` fast-forwarded into this
branch; rollback point tagged `pre-studio-api-rollback` = `e4fd5e2`): the private Studio API (`/api/studio/v1/`,
`STUDIO_API_SECRET`) that video.puckpromedia.com's Schedule tab uses, migration `0021` (events; no database-level
foreign key, so `e4fd5e2` still runs on it), `?ids=` on the footage feed, one send per shoot / one change per edit job
(locks, 409 when busy), Studio reassign fixes, and the Worker resends a change only when it never reached Django.
What happened: the first deploy (06:05 UTC) was built with a rootless Docker (`DOCKER_HOST=unix:///run/user/1000/docker.sock`,
the user isn't in the `docker` group) and took over 7 minutes to come up ("The container just exited", 1101); it was
rolled back to `e4fd5e2` (back at 06:18), then deployed again at 06:25 with no downtime (the layers were cached by then).
Cloudflare's own image switch starts the container with the settings it had before, so `STUDIO_API_SECRET` only
reached Django after a rotation (`wrangler secret put STUDIO_API_SECRET` with a new value forces one clean restart; the
same value must then go to puckpro-films). Rollback: platform first (`SCHEDULING_SECTION=off` or its rollback in the
platform's docs/CLOUDFLARE.md), then `git checkout --detach pre-studio-api-rollback && cd cloudflare && npm run deploy`.

| Live piece | Where |
|---|---|
| Scheduler | https://scheduler.puckpromedia.com (Worker `puckpro-scheduler`, Jack's account) |
| Database copy | R2 bucket `puckpro-scheduler-db`, path `scheduler/db.sqlite3` (`trial/` = a pre-cutover test copy) |
| Video site feed | `puckpro-films` secret `SCHEDULER_FEED_URL` → `https://scheduler.puckpromedia.com/api/footage/shoots/` |
| Pipedrive | webhooks #1385023–#1385025 (create/change/delete activity), Basic auth = `PIPEDRIVE_WEBHOOK_SECRET` |
| Weekly opportunities upload | `RAILWAY_SYNC_URL` in `~/.config/game-opportunities/env` on the ThinkPad |

## How it works

```
Jack's browser ─┐
Pipedrive       ├─> scheduler.puckpromedia.com ─> Worker "puckpro-scheduler" ─> one container: this Django app
video site feed ┘                                   (cloudflare/src)               gunicorn + SQLite file
                                                         │                              │ Litestream: every change
Cron Trigger, every 5 minutes ─> POST /internal/cron/... ┘                              └─> copied to R2 within ~1 s
```

- **Same app, same code.** The Django app runs unchanged in a container (`Dockerfile`) on Cloudflare Containers,
  in Jack@puckpromedia.com's Cloudflare account next to the video site.
- **Database: one SQLite file instead of Railway Postgres.** Litestream streams every change to the R2 bucket
  `puckpro-scheduler-db` and restores the file whenever the container starts (Cloudflare wipes a container's
  disk on every restart). The data is small: 3,472 rows, 1.8 MB.
- **Timed jobs: Cloudflare Cron instead of APScheduler.** Every 5 minutes the Worker calls
  `/internal/cron/poll-invites/` (check Calendar replies, escalate invites past their deadline) and the
  reminder ticks. This is what APScheduler did inside the Railway process.
- **Login required.** The dashboard and its buttons need a staff login (`/admin/login/`). On Railway they are
  open to anyone with the address. Webhooks and the video-site feed keep their own secrets.

## What changed in the app (all off by default, so Railway behaves exactly as before)

| Setting | Railway (default) | Cloudflare | What it does |
|---|---|---|---|
| `SCHEDULER_JOBS` | `in-process` | `external` | `external` = no APScheduler; timer calls `/internal/cron/<task>/` with `CRON_SECRET` |
| `REQUIRE_LOGIN` | `false` | `true` | Django's `LoginRequiredMiddleware`; machine endpoints are marked `@login_not_required` |
| `PUBLIC_HOSTS` | unset | `scheduler.puckpromedia.com,…workers.dev` | allowed hosts + CSRF-trusted origins |
| `BEHIND_HTTPS_PROXY` | `false` | `true` | trust `X-Forwarded-Proto` from the Worker; Secure cookies |
| `DATABASE_URL=sqlite:///…` | Postgres | SQLite | WAL mode, `IMMEDIATE` transactions, 20 s busy timeout |
| `STUDIO_API_SECRET` | unset | set when Studio → Schedule goes live | turns on the private JSON API `/api/studio/v1/` for PuckPro Studio (Bearer secret + `X-Studio-User`); unset = 503 |

Also new: `/healthz`, the `copy_database` command, and `bootstrap_prod` no longer has a built-in default
password (without `BOOTSTRAP_ADMIN_PASSWORD` a new admin gets no usable password).

## Cost (Workers Paid is already on Jack's account)

| | Railway today | Cloudflare `basic` (default) | Cloudflare `lite` |
|---|---|---|---|
| Size | shared | 1/4 vCPU, 1 GiB | 1/16 vCPU, 256 MiB |
| Monthly | ~$3 for this app (Hobby plan $5 minimum) | ~$7 (memory + disk, always on) | ~$1.75 |
| Cold start (measured locally on the real data) | — | 6 s | 24 s |
| Dashboard page, signed in | — | 0.4–0.9 s | 1.2 s |
| Memory used | — | 124 MiB | 89 MiB |

The container is always on in practice because the video site reads the shoot feed every 2 minutes. To switch
size, change `instance_type` in `cloudflare/wrangler.jsonc` and set `WEB_CONCURRENCY` to `1` for `lite`.
Pricing: memory $0.0000025/GiB-s after 25 GiB-h, disk $0.00000007/GB-s after 200 GB-h, CPU only when busy.

## Checks (run any time; they change nothing outside this computer)

```bash
python manage.py test scheduler          # 209 tests (183 existing + 26 for this)
cd cloudflare && npm ci && npm run check  # Worker types, 17 tests, deploy dry run (builds the image)
scripts/cloudflare/local-check.sh         # real container + S3 stand-in, no internet: 22 checks
scripts/cloudflare/local-check.sh /path/to/copy.sqlite3       # same, with a copy of the real data
CPUS=0.0625 MEMORY=256m WEB_CONCURRENCY=1 scripts/cloudflare/local-check.sh   # at "lite" size
```

`local-check.sh` proves: it refuses to start with no database in R2; R2 seeding + verification; restore on
start; login wall; staff sign-in through the HTTPS proxy headers; the video-site feed; timed-job auth;
**a change survives a normal stop, and a hard crash (kill -9)**; SQLite integrity afterwards.

`npm run dev` (wrangler dev with the real container) needs Docker containers to reach this computer. This
computer's firewall (ufw) blocks that, so use `local-check.sh` here, or allow `docker0` in ufw.

## One-time setup (nothing changes for anyone)

1. **R2 bucket + token for the database copy.**
   `CLOUDFLARE_ACCOUNT_ID=41fec6388de57c8aa060f0fde68c2975 npx wrangler r2 bucket create puckpro-scheduler-db`
   Then in the dashboard: R2 → Manage API tokens → Create → *Object Read & Write*, **only** bucket
   `puckpro-scheduler-db`. Keep the Access Key ID and Secret Access Key.
2. **Secrets.** From `cloudflare/`:
   ```bash
   python3 ../scripts/cloudflare/copy-railway-settings.py          # dry run: lists what it will copy
   python3 ../scripts/cloudflare/copy-railway-settings.py --apply  # copies 10 settings + a new CRON_SECRET
   npx wrangler secret put LITESTREAM_ACCESS_KEY_ID                 # from step 1
   npx wrangler secret put LITESTREAM_SECRET_ACCESS_KEY
   npx wrangler secret put PIPEDRIVE_WEBHOOK_SECRET                 # new: puckpro:<long random string>
   ```
3. **Deploy (timed jobs still off: `CRON_ENABLED` is `"false"`).** `npm run deploy`. First deploys take a few
   minutes while Cloudflare provisions the container. Until R2 is seeded the container refuses to start;
   that is expected.

## Cutover (about 20 minutes; the scheduler is offline for about 10)

Pick a quiet time (no one booking, no invite expiring in the next half hour).

1. **Stop Railway's app** (its timed jobs and webhooks stop; Pipedrive retries webhooks it can't deliver):
   `railway down -p 06566c05-fffb-4a0e-947b-fd89f41feadc -s web -e production -y`
2. **Copy the database** (Railway's public Postgres address; `copy_database` only reads it, and checks every row):
   ```bash
   export DATABASE_URL="$(railway variable list -p 06566c05-fffb-4a0e-947b-fd89f41feadc -s Postgres -e production --json | jq -r .DATABASE_PUBLIC_URL)"
   SCHEDULER_JOBS=external python manage.py copy_database --target sqlite:///$HOME/scheduler-cutover.sqlite3
   unset DATABASE_URL
   ```
3. **Fresh admin password** for the copy, before it goes live:
   `DATABASE_URL=sqlite:///$HOME/scheduler-cutover.sqlite3 SCHEDULER_JOBS=external python manage.py changepassword info@puckpromedia.com`
4. **Upload it to R2** (refuses to overwrite an existing copy; restores it back to check):
   `docker build -t puckpro-scheduler:dev . && LITESTREAM_BUCKET=puckpro-scheduler-db LITESTREAM_ENDPOINT=https://41fec6388de57c8aa060f0fde68c2975.r2.cloudflarestorage.com LITESTREAM_ACCESS_KEY_ID=… LITESTREAM_SECRET_ACCESS_KEY=… scripts/cloudflare/seed-r2.sh ~/scheduler-cutover.sqlite3`
5. **Turn on the timed jobs and deploy:** set `"CRON_ENABLED": "true"` in `cloudflare/wrangler.jsonc`, then `npm run deploy`.
6. **Check it:** `curl https://scheduler.puckpromedia.com/healthz` → `{"ok": true, "jobs": "external"}`; sign in at
   `https://scheduler.puckpromedia.com/`; `npx wrangler tail` shows a cron run within 5 minutes with HTTP 200s.
7. **Point everything at the new address:**
   - Video site (in `puckpro-platform`): `npx wrangler secret put SCHEDULER_FEED_URL` →
     `https://scheduler.puckpromedia.com/api/footage/shoots/` (Studio → Team & settings shows the next sync).
   - Pipedrive: `PIPEDRIVE_API_TOKEN=… PIPEDRIVE_WEBHOOK_SECRET=<same as step 2> python3 scripts/cloudflare/repoint-pipedrive-webhooks.py --apply`
     (moves the 3 activity webhooks; run without `--apply` first to see them).
   - Office computer, weekly Game Opportunities upload: add
     `RAILWAY_SYNC_URL=https://scheduler.puckpromedia.com` to `~/.config/game-opportunities/env`.
   - Meta lead ads: only if used (Railway has no `FACEBOOK_APP_SECRET`, so it rejects them today): callback
     `https://scheduler.puckpromedia.com/webhook/facebook/`.
8. **Give it a few days**, then delete the Railway project `vigilant-acceptance` (keep the step-2 SQLite file and a
   `pg_dump` as the final backup) and cancel the Railway Hobby plan if nothing else is on it.

### Rolling back (while the Railway project still exists)

1. `npx wrangler deploy` with `"CRON_ENABLED": "false"` (stops the Cloudflare timed jobs).
2. Bring Railway back (it was disconnected from GitHub at cutover):
   `railway service source connect -p 06566c05-fffb-4a0e-947b-fd89f41feadc -e production --service web --repo dylandirosa98/shoot-booking-automation --branch main`,
   then `railway service redeploy -p 06566c05-fffb-4a0e-947b-fd89f41feadc -s web -e production --from-source -y`.
3. Video site: `SCHEDULER_FEED_URL` back to `https://web-production-09290.up.railway.app/api/footage/shoots/`.
   Pipedrive: `repoint-pipedrive-webhooks.py --from scheduler.puckpromedia.com --to web-production-09290.up.railway.app --apply`.
4. Anything booked while on Cloudflare lives only in its database. Download it (below) and copy it to a **new,
   empty** Postgres with `DATABASE_URL=sqlite:///copy.sqlite3 python manage.py copy_database --target postgres://…`
   (it refuses a non-empty target and resets the id counters).

## Tested live (2026-11-30, after the cutover)

| Test | Result |
|---|---|
| Full test suite inside the production image | 218 pass |
| Restore the live database from R2, compare with the cutover snapshot | integrity ok, no row lost, latest changes present |
| Sign in and open every page (dashboard, all shoot tabs, 40 shoot pages, admin lists) | 57/58 load (the 58th, shoot reminders in admin, was never registered); median 0.19 s |
| Every way in without a secret (webhooks, feed, assign, uploads, cron, buttons, admin) | all refused; the Facebook webhook accepted unsigned posts (also on Railway), fixed |
| Forced restart while probing every 0.5 s | 0 failed requests; one waited 12 s while the container came back |
| Deploy restart before the wait-and-resend fix | 3 failed requests and ~20 s unavailable (fixed: requests now wait and resend) |
| 400 requests, 12 at a time | 0 errors; slow under that much load (dashboard ~8 s): a quarter CPU shared 12 ways. One video-site sync timed out during it and succeeded 2 minutes later |
| "All shoots" page | was 1,269 queries / ~6 s; now 10 queries, same HTML on all 7 tabs |

Capacity: one person at a time gets 0.2–0.9 s pages. For many simultaneous users, `standard-1` (1/2 vCPU,
4 GiB, ~$26/month) roughly doubles throughput. `WEB_THREADS=4` is set as a secret (same as the default; it was
used to force a restart test).

## Day to day

- **Logs:** `cd cloudflare && npx wrangler tail` (Worker, cron runs and container output), or the Cloudflare dashboard.
- **Backup copy:** R2 always holds the latest database. To download it:
  `docker run --rm -e LITESTREAM_BUCKET=puckpro-scheduler-db -e LITESTREAM_ENDPOINT=… -e LITESTREAM_ACCESS_KEY_ID=… -e LITESTREAM_SECRET_ACCESS_KEY=… -e LITESTREAM_PATH=scheduler/db.sqlite3 -v $PWD:/out --user 0 --entrypoint litestream puckpro-scheduler:dev restore -config /app/deploy/cloudflare/litestream.yml -o /out/scheduler.sqlite3 /data/db.sqlite3`
  (add `-timestamp 2026-12-01T15:00:00Z` for the database as it was at that moment).
- **Deploys** restart the container: about 6 s offline while it restores from R2. Requests during that wait;
  they don't fail.
- **Only one container, ever** (`max_instances: 1`): the database is a single file. Don't raise it.
- **Changing a setting or secret** restarts the container on the next request (about 10 s): a running container
  keeps the settings it started with, so the Worker compares a fingerprint of them and restarts it cleanly
  (final copy to R2, then restore). Worker-only settings (`CRON_ENABLED`) don't restart it.
- `/healthz` shows which database copy the container restored from (`"replica": "scheduler/db.sqlite3"`).
- The database copy uses the account's existing R2 key (the one the video site's uploads use). A key limited to
  the `puckpro-scheduler-db` bucket would be tidier: create one (R2 → Manage API tokens) and replace the two
  `LITESTREAM_*` secrets.

## Files

| Path | What |
|---|---|
| `Dockerfile`, `.dockerignore` | the container image (Python 3.12 + Litestream 0.5.18, checksum-pinned) |
| `deploy/cloudflare/entrypoint.sh` | restore from R2, refuse an empty start, run Litestream + the app |
| `deploy/cloudflare/serve.sh`, `gunicorn.conf.py` | migrations + gunicorn, Django started once |
| `deploy/cloudflare/litestream.yml` | where the database copy goes (R2) |
| `cloudflare/` | the Worker: `src/index.ts` (container), `src/handlers.ts` (routing, cron), tests, `wrangler.jsonc` |
| `scheduler/cron.py`, `views.healthz`, `views.internal_cron` | timed-job endpoint (one run per task at a time) |
| `scheduler/management/commands/copy_database.py` | Postgres → SQLite (and back), every row verified |
| `scripts/cloudflare/` | `local-check.sh`, `seed-r2.sh`, `copy-railway-settings.py`, `repoint-pipedrive-webhooks.py` |

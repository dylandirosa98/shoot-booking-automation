#!/bin/sh
# The web server itself (run by Litestream in entrypoint.sh). gunicorn.conf.py applies migrations
# in the gunicorn master before the workers start, so Django boots only once.
set -eu
cd /app
exec gunicorn -c /app/deploy/cloudflare/gunicorn.conf.py

# The scheduler as one container, for Cloudflare Containers (see CLOUDFLARE.md).
# Railway does not use this file (it builds with Railpack from requirements.txt + Procfile).
FROM python:3.12-slim-bookworm

# Litestream copies the SQLite database to R2 continuously and restores it when a container starts.
ARG LITESTREAM_VERSION=0.5.18
ARG LITESTREAM_SHA256=d3687b9fd0f2e9426bbd3da828429ff3f1dfc5c9b74d54fdf028e4ee510e7dea

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && curl -fsSL -o /tmp/litestream.tar.gz \
      "https://github.com/benbjohnson/litestream/releases/download/v${LITESTREAM_VERSION}/litestream-${LITESTREAM_VERSION}-linux-x86_64.tar.gz" \
 && echo "${LITESTREAM_SHA256}  /tmp/litestream.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/litestream.tar.gz -C /usr/local/bin litestream \
 && rm /tmp/litestream.tar.gz \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN SECRET_KEY=build-only-not-secret DEBUG=False python manage.py collectstatic --noinput -v 0 \
 && useradd --system --uid 10001 --home-dir /app app \
 && mkdir -p /data && chown app:app /data

USER app
EXPOSE 8080
ENTRYPOINT ["/app/deploy/cloudflare/entrypoint.sh"]

#!/usr/bin/env python3
"""Copy the scheduler's settings from Railway into the Cloudflare Worker, without printing secrets.

    python3 scripts/cloudflare/copy-railway-settings.py            # dry run: what would be copied
    python3 scripts/cloudflare/copy-railway-settings.py --apply    # upload with `wrangler secret bulk`

Reads the Railway "web" service (railway CLI, logged in) and keeps only the settings the container
uses (CONTAINER_ENV_KEYS in cloudflare/src/handlers.ts). Settings that wrangler.jsonc already sets as
plain vars are compared instead of copied. Adds a new random CRON_SECRET when none is set yet.
Hosting-specific settings (DATABASE_URL, ALLOWED_HOSTS, RAILWAY_*) are never copied.
"""
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CF = ROOT / "cloudflare"
RAILWAY_PROJECT = os.getenv("RAILWAY_PROJECT", "06566c05-fffb-4a0e-947b-fd89f41feadc")  # vigilant-acceptance
RAILWAY_SERVICE = os.getenv("RAILWAY_SERVICE", "web")
NEVER = {"DATABASE_URL", "ALLOWED_HOSTS", "PUBLIC_HOSTS", "DEBUG", "SCHEDULER_JOBS", "BEHIND_HTTPS_PROXY"}


def container_keys() -> list[str]:
    src = (CF / "src" / "handlers.ts").read_text()
    block = src.split("CONTAINER_ENV_KEYS = [", 1)[1].split("] as const", 1)[0]
    block = re.sub(r"//.*", "", block)
    return re.findall(r'"([A-Z0-9_]+)"', block)


def wrangler_vars() -> dict:
    raw = (CF / "wrangler.jsonc").read_text()
    raw = re.sub(r"^\s*//.*$", "", raw, flags=re.M)
    raw = re.sub(r",\s*([}\]])", r"\1", raw)
    return json.loads(raw)["vars"]


def main() -> int:
    apply = "--apply" in sys.argv
    out = subprocess.run(["railway", "variable", "list", "-p", RAILWAY_PROJECT, "-s", RAILWAY_SERVICE,
                          "-e", "production", "--json"], capture_output=True, text=True)
    if out.returncode != 0:
        print("Could not read Railway settings (is `railway` logged in?)", file=sys.stderr)
        return 1
    railway = json.loads(out.stdout)
    keys, plain = container_keys(), wrangler_vars()

    to_upload, compared, skipped = {}, [], []
    for key in keys:
        if key in NEVER or key not in railway or railway[key] == "":
            continue
        if key in plain:
            same = str(plain[key]) == str(railway[key])
            compared.append(f"  {key:<34} {'same as Railway' if same else 'DIFFERENT from Railway: check wrangler.jsonc'}")
        else:
            to_upload[key] = railway[key]
    skipped = sorted(k for k in railway if k not in keys and not k.startswith("RAILWAY_") and k not in NEVER)
    if "CRON_SECRET" not in to_upload:
        to_upload["CRON_SECRET"] = secrets.token_urlsafe(32)

    print(f"Secrets to set on the Worker ({len(to_upload)}):")
    for key in sorted(to_upload):
        print(f"  {key}  ({'new, random' if key == 'CRON_SECRET' and key not in railway else 'from Railway'})")
    print("Plain vars already in wrangler.jsonc:")
    print("\n".join(compared) or "  (none)")
    if skipped:
        print("On Railway but not used by the container (not copied): " + ", ".join(skipped))
    missing = [k for k in ("LITESTREAM_ACCESS_KEY_ID", "LITESTREAM_SECRET_ACCESS_KEY") if k not in to_upload]
    if missing:
        print("Still needed (the R2 token for the database bucket; see CLOUDFLARE.md): " + ", ".join(missing))

    if not apply:
        print("\nDry run. Run again with --apply to upload.")
        return 0
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        os.chmod(handle.name, 0o600)
        json.dump(to_upload, handle)
    try:
        result = subprocess.run(["npx", "wrangler", "secret", "bulk", handle.name], cwd=CF)
    finally:
        os.unlink(handle.name)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())

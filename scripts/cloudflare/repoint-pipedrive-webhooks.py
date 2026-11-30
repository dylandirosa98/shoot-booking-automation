#!/usr/bin/env python3
"""Move Pipedrive's webhooks from the Railway address to the Cloudflare one (run at cutover).

    PIPEDRIVE_API_TOKEN=... python3 scripts/cloudflare/repoint-pipedrive-webhooks.py
        dry run: lists the webhooks that point at the old address; changes nothing
    PIPEDRIVE_API_TOKEN=... PIPEDRIVE_WEBHOOK_SECRET=puckpro:<random> \\
        python3 scripts/cloudflare/repoint-pipedrive-webhooks.py --apply
        creates each webhook again on the new address, then deletes the old one

--from / --to change the hosts (default: the Railway host -> scheduler.puckpromedia.com).

With PIPEDRIVE_WEBHOOK_SECRET set ("user:password"), the new webhooks send it as HTTP Basic auth,
which the app checks (views._check_pipedrive_auth): the Railway webhooks have no secret today, so
anyone could post fake shoots. Set the same value as the Worker secret PIPEDRIVE_WEBHOOK_SECRET.
The token never appears in the output.
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

API = "https://api.pipedrive.com/v1/webhooks"
OLD_HOST = "web-production-09290.up.railway.app"
NEW_HOST = "scheduler.puckpromedia.com"


def call(method: str, url: str, token: str, form: dict | None = None) -> dict:
    sep = "&" if "?" in url else "?"
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(f"{url}{sep}api_token={urllib.parse.quote(token)}", data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        raise SystemExit(f"Pipedrive {method} {url.split('?')[0]} failed: HTTP {err.code} {err.read()[:300]!r}") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="old", default=OLD_HOST)
    parser.add_argument("--to", dest="new", default=NEW_HOST)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    token = os.getenv("PIPEDRIVE_API_TOKEN", "").strip()
    if not token:
        print("Set PIPEDRIVE_API_TOKEN (an admin's Pipedrive API token).", file=sys.stderr)
        return 1
    secret = os.getenv("PIPEDRIVE_WEBHOOK_SECRET", "").strip()
    if args.apply and secret and ":" not in secret:
        print("PIPEDRIVE_WEBHOOK_SECRET must look like user:password (Pipedrive sends it as Basic auth).", file=sys.stderr)
        return 1

    hooks = call("GET", API, token).get("data") or []
    moving = [h for h in hooks if urllib.parse.urlsplit(h.get("subscription_url", "")).hostname == args.old]
    print(f"{len(hooks)} Pipedrive webhooks; {len(moving)} point at {args.old}:")
    for h in moving:
        path = urllib.parse.urlsplit(h["subscription_url"]).path
        print(f"  #{h['id']}  {h.get('event_action')}.{h.get('event_object')}  -> {path}  "
              f"(version {h.get('version')}, basic auth {'yes' if h.get('http_auth_user') else 'no'}, "
              f"last delivery {h.get('last_delivery_time') or 'never'}, last status {h.get('last_http_status') or '-'})")
    others = sorted({urllib.parse.urlsplit(h.get('subscription_url', '')).hostname for h in hooks} - {args.old})
    if others:
        print("Other webhook destinations (left alone): " + ", ".join(h or "?" for h in others))
    if not args.apply:
        print("\nDry run. Run again with --apply to move them.")
        return 0
    if not secret:
        print("\nWARNING: no PIPEDRIVE_WEBHOOK_SECRET: the new webhooks will have no secret, like today.")

    for h in moving:
        new_url = urllib.parse.urlsplit(h["subscription_url"])._replace(netloc=args.new, scheme="https").geturl()
        form = {"subscription_url": new_url, "event_action": h["event_action"], "event_object": h["event_object"]}
        if h.get("version"):
            form["version"] = h["version"]
        if h.get("user_id"):
            form["user_id"] = h["user_id"]
        if secret:
            form["http_auth_user"], form["http_auth_password"] = secret.split(":", 1)
        created = call("POST", API, token, form).get("data") or {}
        if not created.get("id"):
            raise SystemExit(f"Could not create the replacement for #{h['id']}; the old webhook is untouched.")
        call("DELETE", f"{API}/{h['id']}", token)
        print(f"  moved #{h['id']} -> #{created['id']}  {h['event_action']}.{h['event_object']}  {new_url}")
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

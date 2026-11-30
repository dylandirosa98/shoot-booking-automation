"""HTTP checks run *inside* the container by scripts/cloudflare/local-check.sh (no curl in the image).

Every request carries the headers the Cloudflare Worker adds (Host = the public name,
X-Forwarded-Proto: https), so this exercises the same CSRF / secure-cookie path as production.

    python probe.py get <path> [bearer]            -> prints "<status> <ms> <location or first 1000 bytes>"
    python probe.py post <path> [cron-secret]
    python probe.py login <username> <password>    -> signs in through /admin/login/, then loads "/"
"""
import http.client
import re
import sys
import time

HOST = sys.argv[-1] if sys.argv[-1].startswith("--host=") else None
args = [a for a in sys.argv[1:] if not a.startswith("--host=")]
PUBLIC_HOST = HOST.split("=", 1)[1] if HOST else "scheduler.puckpromedia.com"


def request(method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=120)
    h = {"Host": PUBLIC_HOST, "X-Forwarded-Proto": "https", **(headers or {})}
    started = time.monotonic()
    conn.request(method, path, body=body, headers=h)
    resp = conn.getresponse()
    data = resp.read()
    ms = int((time.monotonic() - started) * 1000)
    return resp, data, ms


def show(resp, data, ms):
    tail = resp.getheader("Location") or data[:1000].decode("utf-8", "replace").replace("\n", " ")
    print(resp.status, ms, tail)


def cookies(resp):
    out = {}
    for header, value in resp.getheaders():
        if header.lower() == "set-cookie":
            name, rest = value.split("=", 1)
            out[name] = rest.split(";", 1)[0]
            if "secure" not in value.lower():
                sys.exit(f"cookie {name} is not marked Secure")
    return out


cmd = args[0]
if cmd == "get":
    headers = {"Authorization": f"Bearer {args[2]}"} if len(args) > 2 else {}
    show(*request("GET", args[1], headers))
elif cmd == "post":
    headers = {"X-Cron-Secret": args[2]} if len(args) > 2 else {}
    show(*request("POST", args[1], headers, body=b""))
elif cmd == "login":
    user, password = args[1], args[2]
    resp, data, _ = request("GET", "/admin/login/?next=/")
    jar = cookies(resp)
    token = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', data).group(1).decode()
    form = f"csrfmiddlewaretoken={token}&username={user}&password={password}&next=/"
    resp, data, _ = request("POST", "/admin/login/?next=/", {
        "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items()),
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": f"https://{PUBLIC_HOST}", "Referer": f"https://{PUBLIC_HOST}/admin/login/?next=/",
    }, body=form.encode())
    if resp.status != 302:
        sys.exit(f"login failed: HTTP {resp.status} {data[:300]!r}")
    jar.update(cookies(resp))
    resp, data, ms = request("GET", "/", {"Cookie": "; ".join(f"{k}={v}" for k, v in jar.items())})
    show(resp, b"dashboard OK" if resp.status == 200 and b"<html" in data.lower() else data, ms)

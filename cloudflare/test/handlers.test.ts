import { describe, expect, it, vi, afterEach } from "vitest";
import {
  CONTAINER_ENV_KEYS, containerEnv, handleFetch, handleScheduled, isContainerUnavailable, needsRestart, publicHosts,
  settingsFingerprint,
  tasksFor, type Fetcher,
} from "../src/handlers";
import { readFileSync } from "node:fs";

/** Records what the Worker sends to the container and answers with `respond`. */
function fakeContainer(respond: (req: Request) => Response = () => new Response("{}", { status: 200 })) {
  const seen: Request[] = [];
  const container: Fetcher = { fetch: async (req) => { seen.push(req); return respond(req); } };
  return { container, seen };
}

const at = (iso: string) => new Date(iso).getTime();
const here = (relative: string) => decodeURIComponent(new URL(relative, import.meta.url).pathname);

afterEach(() => vi.restoreAllMocks());

describe("visitor requests", () => {
  it("reach the container with the HTTPS proxy headers Django trusts", async () => {
    const { container, seen } = fakeContainer();
    await handleFetch(new Request("https://scheduler.puckpromedia.com/shoots/12/?x=1", {
      method: "POST", body: "a=1", headers: { "Content-Type": "application/x-www-form-urlencoded", Cookie: "sessionid=abc" },
    }), container);
    expect(seen).toHaveLength(1);
    const req = seen[0];
    expect(req.url).toBe("https://scheduler.puckpromedia.com/shoots/12/?x=1");
    expect(req.method).toBe("POST");
    expect(await req.text()).toBe("a=1");
    expect(req.headers.get("X-Forwarded-Proto")).toBe("https");
    expect(req.headers.get("X-Forwarded-Host")).toBe("scheduler.puckpromedia.com");
    expect(req.headers.get("Cookie")).toBe("sessionid=abc");
  });

  it("cannot reach the timed-job endpoints or smuggle the cron secret", async () => {
    const { container, seen } = fakeContainer();
    const blocked = await handleFetch(new Request("https://scheduler.puckpromedia.com/internal/cron/poll-invites/", { method: "POST" }), container);
    expect(blocked.status).toBe(404);
    expect(seen).toHaveLength(0);

    await handleFetch(new Request("https://scheduler.puckpromedia.com/webhook/pipedrive/", {
      method: "POST", headers: { "X-Cron-Secret": "guess", "X-Forwarded-Proto": "http" },
    }), container);
    expect(seen[0].headers.get("X-Cron-Secret")).toBeNull();
    expect(seen[0].headers.get("X-Forwarded-Proto")).toBe("https");
  });

  it("wait through a container restart and resend, body included", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    let calls = 0;
    const bodies: string[] = [];
    const container: Fetcher = { fetch: async (req) => {
      calls++;
      bodies.push(await req.text());
      if (calls <= 3) return new Response(calls === 1 ? "Container suddenly disconnected, try again"
        : "Error proxying request to container: The container is not running, consider calling start()", { status: 500 });
      return new Response("ok", { status: 200 });
    } };
    const res = await handleFetch(new Request("https://scheduler.puckpromedia.com/webhook/pipedrive/", {
      method: "POST", body: '{"meta":{}}', headers: { "Content-Type": "application/json" },
    }), container, { waitMs: 1 });
    expect(res.status).toBe(200);
    expect(calls).toBe(4);
    expect(bodies).toEqual(Array(4).fill('{"meta":{}}'));
  });

  it("never resend a change Django may already have made (a send, a new shoot): only when it never arrived", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    for (const [answer, expectedCalls] of [
      ["Container suddenly disconnected, try again", 1],
      ["Error proxying request to container: Network connection lost.", 1],
      ["Error proxying request to container: The container is not running, consider calling start()", 2],
      ["Failed to start container: x", 2],
      ["Error proxying request to container: connect(): Connection refused: the container is not listening on port 8080", 2],
    ] as const) {
      let calls = 0;
      const container: Fetcher = { fetch: async () => (++calls === 1 ? new Response(answer, { status: 500 }) : new Response("{}", { status: 200 })) };
      const res = await handleFetch(new Request("https://scheduler.puckpromedia.com/api/studio/v1/shoots/5/send", {
        method: "POST", body: '{"action":"send"}', headers: { "Content-Type": "application/json" },
      }), container, { waitMs: 1 });
      expect([answer, calls]).toEqual([answer, expectedCalls]);
      expect(res.status).toBe(expectedCalls === 1 ? 500 : 200);
    }
    // Page loads still wait through a restart.
    let reads = 0;
    const flaky: Fetcher = { fetch: async () => (++reads === 1 ? new Response("Container suddenly disconnected, try again", { status: 500 }) : new Response("ok")) };
    expect((await handleFetch(new Request("https://scheduler.puckpromedia.com/api/studio/v1/overview"), flaky, { waitMs: 1 })).status).toBe(200);
    expect(reads).toBe(2);
  });

  it("give up after the retries and pass on the last answer; never retry the app's own errors", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    let calls = 0;
    const down: Fetcher = { fetch: async () => { calls++; return new Response("Error proxying request to container: x", { status: 500 }); } };
    expect((await handleFetch(new Request("https://scheduler.puckpromedia.com/"), down, { retries: 2, waitMs: 1 })).status).toBe(500);
    expect(calls).toBe(3);
    calls = 0;
    const appError: Fetcher = { fetch: async () => { calls++; return new Response("<h1>Server Error (500)</h1>", { status: 500, headers: { "content-type": "text/html" } }); } };
    expect((await handleFetch(new Request("https://scheduler.puckpromedia.com/"), appError, { waitMs: 1 })).status).toBe(500);
    expect(calls).toBe(1);
  });

  it("pass the container's answer through unchanged", async () => {
    const { container } = fakeContainer(() => new Response("redirect", { status: 302, headers: { Location: "/admin/login/?next=/" } }));
    const res = await handleFetch(new Request("https://scheduler.puckpromedia.com/"), container);
    expect(res.status).toBe(302);
    expect(res.headers.get("Location")).toBe("/admin/login/?next=/");
  });
});

describe("timed jobs", () => {
  const env = { CRON_ENABLED: "true", CRON_SECRET: "s3cret", PUBLIC_HOSTS: "scheduler.puckpromedia.com, x.workers.dev" };

  it("run the invite poll and reminders every 5 minutes, reconciliation every 15", () => {
    expect(tasksFor(at("2026-12-01T14:05:00Z"))).toEqual(["poll-invites", "shoot-reminders"]);
    expect(tasksFor(at("2026-12-01T14:15:00Z"))).toEqual(["poll-invites", "shoot-reminders", "reconcile-reminders"]);
    expect(tasksFor(at("2026-12-01T14:00:00Z"))).toContain("reconcile-reminders");
  });

  it("do nothing until CRON_ENABLED is true (Railway still running)", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    const { container, seen } = fakeContainer();
    expect(await handleScheduled(at("2026-12-01T14:05:00Z"), { ...env, CRON_ENABLED: "false" }, container)).toEqual([]);
    expect(await handleScheduled(at("2026-12-01T14:05:00Z"), { ...env, CRON_ENABLED: undefined }, container)).toEqual([]);
    expect(seen).toHaveLength(0);
  });

  it("call each task in the container with the secret, on the public host", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    const { container, seen } = fakeContainer();
    const runs = await handleScheduled(at("2026-12-01T14:30:00Z"), env, container);
    expect(runs.map((r) => r.task)).toEqual(["poll-invites", "shoot-reminders", "reconcile-reminders"]);
    expect(seen.map((r) => r.url)).toEqual([
      "https://scheduler.puckpromedia.com/internal/cron/poll-invites/",
      "https://scheduler.puckpromedia.com/internal/cron/shoot-reminders/",
      "https://scheduler.puckpromedia.com/internal/cron/reconcile-reminders/",
    ]);
    for (const req of seen) {
      expect(req.method).toBe("POST");
      expect(req.headers.get("X-Cron-Secret")).toBe("s3cret");
      expect(req.headers.get("X-Forwarded-Proto")).toBe("https");
    }
  });

  it("report a failed task as a failed run, after trying the others", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    const { container, seen } = fakeContainer((req) =>
      new Response("{}", { status: req.url.includes("poll-invites") ? 500 : 200 }));
    await expect(handleScheduled(at("2026-12-01T14:05:00Z"), env, container)).rejects.toThrow("poll-invites (HTTP 500)");
    expect(seen).toHaveLength(2);
  });

  it("treat 'previous tick still running' as fine", async () => {
    vi.spyOn(console, "log").mockImplementation(() => {});
    const { container } = fakeContainer(() => new Response('{"status":"busy"}', { status: 409 }));
    const runs = await handleScheduled(at("2026-12-01T14:05:00Z"), env, container);
    expect(runs.every((r) => r.status === 409)).toBe(true);
  });

  it("refuse to run half-configured", async () => {
    const { container } = fakeContainer();
    await expect(handleScheduled(0, { CRON_ENABLED: "true", PUBLIC_HOSTS: "a.example" }, container)).rejects.toThrow("CRON_SECRET");
    await expect(handleScheduled(0, { CRON_ENABLED: "true", CRON_SECRET: "x" }, container)).rejects.toThrow("PUBLIC_HOSTS");
  });
});

describe("container settings", () => {
  it("copies only known settings, and fixes the two Cloudflare ones", () => {
    const env = containerEnv({
      SECRET_KEY: "k", GOOGLE_OAUTH_REFRESH_TOKEN: "t", EMPTY: "", CLOUDFLARE_API_TOKEN: "never", SCHEDULER: {},
      SCHEDULER_JOBS: "in-process", BEHIND_HTTPS_PROXY: "false", NOTIFY_EMAIL: "",
    });
    expect(env).toEqual({ SECRET_KEY: "k", GOOGLE_OAUTH_REFRESH_TOKEN: "t", SCHEDULER_JOBS: "external", BEHIND_HTTPS_PROXY: "true" });
  });

  it("covers every setting the Django app reads", () => {
    // Settings read with os.getenv in config/settings.py that the container needs (everything except
    // build/local-only ones). Keeps this list honest when someone adds a setting on the Django side.
    const settings = readFileSync(here("../../config/settings.py"), "utf8");
    const read = [...settings.matchAll(/os\.getenv\("([A-Z0-9_]+)"/g)].map((m) => m[1]);
    const notForTheContainer = new Set(["DATABASE_URL", "RAILWAY_PUBLIC_DOMAIN", "SCHEDULER_JOBS", "BEHIND_HTTPS_PROXY"]);
    const missing = read.filter((k) => !notForTheContainer.has(k) && !(CONTAINER_ENV_KEYS as readonly string[]).includes(k));
    expect(missing).toEqual([]);
  });

  it("fingerprints settings independent of order, and changes with any value", async () => {
    const a = await settingsFingerprint({ SECRET_KEY: "k", REQUIRE_LOGIN: "true" });
    expect(a).toBe(await settingsFingerprint({ REQUIRE_LOGIN: "true", SECRET_KEY: "k" }));
    expect(a).not.toBe(await settingsFingerprint({ SECRET_KEY: "k", REQUIRE_LOGIN: "false" }));
    expect(a).not.toBe(await settingsFingerprint({ SECRET_KEY: "k" }));
    expect(a).toMatch(/^[0-9a-f]{64}$/);
  });

  it("restarts only a running container whose settings changed", () => {
    expect(needsRestart(true, "old", "new")).toBe(true);
    expect(needsRestart(true, "same", "same")).toBe(false);
    expect(needsRestart(false, "old", "new")).toBe(false);   // a stopped one just starts with the new settings
    expect(needsRestart(true, undefined, "new")).toBe(false); // unknown: recorded as current instead
  });

  it("does not restart for Worker-only settings like CRON_ENABLED", async () => {
    const before = await settingsFingerprint(containerEnv({ SECRET_KEY: "k", CRON_ENABLED: "false" }));
    const after = await settingsFingerprint(containerEnv({ SECRET_KEY: "k", CRON_ENABLED: "true" }));
    expect(after).toBe(before);
  });

  it("tells a restarting container apart from the app's own errors", async () => {
    const lib = (text: string, status = 500) => new Response(text, { status });
    expect(await isContainerUnavailable(lib("Error proxying request to container: The container is not running, consider calling start()"))).toBe(true);
    expect(await isContainerUnavailable(lib("Error proxying request to container: The container just exited"))).toBe(true);
    expect(await isContainerUnavailable(lib("Failed to start container: timeout"))).toBe(true);
    expect(await isContainerUnavailable(lib("There is no Container instance available at this time.", 503))).toBe(true);
    // the app's errors pass through untouched
    expect(await isContainerUnavailable(new Response("<h1>Server Error (500)</h1>", { status: 500, headers: { "content-type": "text/html" } }))).toBe(false);
    expect(await isContainerUnavailable(new Response('{"task":"poll-invites","status":"error"}', { status: 500, headers: { "content-type": "application/json" } }))).toBe(false);
    expect(await isContainerUnavailable(lib("Error proxying request to container", 200))).toBe(false);
    // and the response can still be read afterwards
    const r = lib("Error proxying request to container: x");
    await isContainerUnavailable(r);
    expect(await r.text()).toContain("Error proxying");
  });

  it("splits PUBLIC_HOSTS", () => {
    expect(publicHosts({ PUBLIC_HOSTS: " a.com , b.dev ,," })).toEqual(["a.com", "b.dev"]);
    expect(publicHosts({})).toEqual([]);
  });
});

describe("wrangler.jsonc", () => {
  const raw = readFileSync(here("../wrangler.jsonc"), "utf8");
  const config = JSON.parse(raw.replace(/^\s*\/\/.*$/gm, "").replace(/,\s*([}\]])/g, "$1"));

  it("runs exactly one container", () => {
    expect(config.containers).toHaveLength(1);
    expect(config.containers[0].max_instances).toBe(1);
    expect(config.containers[0].class_name).toBe("SchedulerContainer");
  });

  it("runs the timed jobs every 5 minutes, behind an explicit switch", () => {
    // "true" since the 2026-11-30 cutover; set "false" to stop them (e.g. when rolling back to Railway).
    expect(["true", "false"]).toContain(config.vars.CRON_ENABLED);
    expect(config.triggers.crons).toEqual(["*/5 * * * *"]);
  });

  it("requires a login for the dashboard", () => {
    expect(config.vars.REQUIRE_LOGIN).toBe("true");
  });

  it("serves every public host it routes", () => {
    const hosts = config.vars.PUBLIC_HOSTS.split(",");
    for (const route of config.routes) expect(hosts).toContain(route.pattern);
    expect(hosts).toContain(`${config.name}.puckpromedia.workers.dev`);
  });

  it("keeps secrets out of plain vars", () => {
    for (const key of Object.keys(config.vars)) expect(key).not.toMatch(/SECRET|TOKEN|PASSWORD|ACCESS_KEY/);
  });
});

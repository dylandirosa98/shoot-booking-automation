// The Worker's logic, kept free of Cloudflare-only imports so it can be unit-tested (test/handlers.test.ts).
// src/index.ts wires it to the real container.

/** Anything with a fetch(): the container's Durable Object stub in production, a fake in tests. */
export interface Fetcher {
  fetch(request: Request): Promise<Response>;
}

export interface SchedulerEnv {
  /** Comma-separated public host names; the first one is used for the timed-job calls. */
  PUBLIC_HOSTS?: string;
  /** "true" only once Railway is switched off (see CLOUDFLARE.md). Until then the timed jobs do nothing. */
  CRON_ENABLED?: string;
  /** Shared with the container (X-Cron-Secret on /internal/cron/...). */
  CRON_SECRET?: string;
  [key: string]: unknown;
}

/**
 * Settings the Django app reads (config/settings.py and the code), copied from the Worker's vars and
 * secrets into the container's environment. Anything not listed here never reaches the container.
 */
export const CONTAINER_ENV_KEYS = [
  // Django
  "SECRET_KEY", "DEBUG", "ALLOWED_HOSTS", "PUBLIC_HOSTS", "REQUIRE_LOGIN", "CRON_SECRET", "WEB_CONCURRENCY", "WEB_THREADS",
  // Database copy in R2 (Litestream)
  "LITESTREAM_BUCKET", "LITESTREAM_PATH", "LITESTREAM_ENDPOINT", "LITESTREAM_ACCESS_KEY_ID", "LITESTREAM_SECRET_ACCESS_KEY",
  "ALLOW_EMPTY_DATABASE",
  // Google Calendar / Drive / email
  "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REFRESH_TOKEN", "GOOGLE_CALENDAR_OWNER_EMAIL",
  "GOOGLE_DRIVE_PARENT_FOLDER_ID", "GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT", "NOTIFY_EMAIL",
  // Pipedrive, Facebook lead ads, ClickUp
  "PIPEDRIVE_WEBHOOK_SECRET", "PIPEDRIVE_API_TOKEN", "PIPEDRIVE_COMPANY_DOMAIN", "PIPEDRIVE_LEAD_OWNER_ID", "PIPEDRIVE_FACEBOOK_LABEL_ID",
  "FACEBOOK_VERIFY_TOKEN", "FACEBOOK_APP_SECRET", "FACEBOOK_PAGE_ACCESS_TOKEN", "FACEBOOK_PAGE_ID", "FACEBOOK_GRAPH_API_VERSION",
  "CLICKUP_API_TOKEN",
  // Scheduling rules
  "ESCALATION_HOURS", "SCORE_PENALTY_PER_MINUTE", "MAX_DRIVE_MINUTES",
  // PuckPro video site, game opportunities upload
  "FOOTAGE_FEED_SECRET", "FOOTAGE_SITE_URL", "OPPORTUNITIES_SYNC_SECRET",
  // PuckPro Studio → Schedule (private JSON API under /api/studio/v1/)
  "STUDIO_API_SECRET",
  // Shoot SMS reminders (off unless SHOOT_REMINDERS_ENABLED=true)
  "SHOOT_REMINDERS_ENABLED", "SHOOT_REMINDERS_SEND_ENABLED", "SHOOT_REMINDERS_PIPEDRIVE_API_TOKEN",
  "SHOOT_REMINDERS_BLUEBUBBLES_URL", "SHOOT_REMINDERS_BLUEBUBBLES_PASSWORD", "SHOOT_REMINDERS_EXPECTED_SENDER_NUMBER",
  "SHOOT_REMINDERS_VERIFIED_SENDER_NUMBER", "SHOOT_REMINDERS_SENDER_VERIFIED",
] as const;

/** The container's environment: the listed settings, plus two that must be fixed on Cloudflare. */
export function containerEnv(env: SchedulerEnv): Record<string, string> {
  const out: Record<string, string> = {};
  for (const key of CONTAINER_ENV_KEYS) {
    const value = env[key];
    if (typeof value === "string" && value !== "") out[key] = value;
  }
  // No always-on process for APScheduler here: the cron below drives the timed jobs.
  out.SCHEDULER_JOBS = "external";
  // The Worker always sets X-Forwarded-Proto and is the only way in, so Django may trust it.
  out.BEHIND_HTTPS_PROXY = "true";
  return out;
}

/**
 * A fingerprint of the container's settings. A running container keeps the settings it started with,
 * and a Worker deploy that doesn't change the image doesn't restart it: comparing fingerprints is how
 * the Worker knows a changed secret/var needs a restart (src/index.ts).
 */
export async function settingsFingerprint(settings: Record<string, string>): Promise<string> {
  const sorted = Object.keys(settings).sort().map((key) => [key, settings[key]]);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(sorted)));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Restart only a running container whose recorded settings differ (unknown = assume current). */
export function needsRestart(running: boolean, startedWith: string | undefined, wanted: string): boolean {
  return running && startedWith !== undefined && startedWith !== wanted;
}

/**
 * True for the Containers library's own "container is starting/stopping" answers (not the app's errors).
 * During a deploy or host maintenance the old container stops before the new one is up; for those
 * few seconds the library answers 500 at once instead of waiting.
 */
export async function isContainerUnavailable(response: Response, request?: Request): Promise<boolean> {
  if (response.status !== 500 && response.status !== 503) return false;
  if ((response.headers.get("content-type") ?? "").includes("text/html")) return false;  // Django's own error page
  const text = await response.clone().text();
  if (request && !safeToResend(request)) return NEVER_DELIVERED.test(text);
  return /^(Error proxying request to container|Failed to start container|There is no Container instance|Container suddenly disconnected)/.test(text);
}

/**
 * Answers that mean the request never reached Django. "Container suddenly disconnected" and other proxy errors can
 * come after Django already acted (sent a Calendar invite, created a shoot), so a change is only resent after these.
 */
const NEVER_DELIVERED = /^(Failed to start container|There is no Container instance|Error proxying request to container: (The container is not running|.*the container is not listening))/i;

/** Reads, and webhooks (Pipedrive and Facebook resend those themselves and Django ignores repeats), may always be resent. */
export function safeToResend(request: Request): boolean {
  return request.method === "GET" || request.method === "HEAD" || new URL(request.url).pathname.startsWith("/webhook/");
}

export function publicHosts(env: SchedulerEnv): string[] {
  return String(env.PUBLIC_HOSTS ?? "").split(",").map((h) => h.trim()).filter(Boolean);
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * A visitor's request, as the container should see it. /internal/* is only for the cron below.
 * While the container restarts (deploys, host maintenance: about 20 s) the request waits and is
 * resent, so visitors and webhooks get a slow answer instead of an error.
 */
export async function handleFetch(request: Request, container: Fetcher,
                                  opts: { retries?: number; waitMs?: number } = {}): Promise<Response> {
  const url = new URL(request.url);
  if (url.pathname.startsWith("/internal/")) {
    return new Response("Not found", { status: 404 });
  }
  const headers = new Headers(request.headers);
  headers.set("X-Forwarded-Proto", "https");
  headers.set("X-Forwarded-Host", url.host);
  headers.delete("X-Cron-Secret");
  const forwarded = new Request(request, { headers });
  const retries = opts.retries ?? 15, waitMs = opts.waitMs ?? 2_000;
  let response = await container.fetch(forwarded.clone());
  for (let attempt = 1; attempt <= retries && (await isContainerUnavailable(response, request)); attempt++) {
    console.log(JSON.stringify({ request: url.pathname, container: "restarting; resending", attempt }));
    await sleep(waitMs);
    response = await container.fetch(forwarded.clone());
  }
  return response;
}

/** Cron Trigger "*\/5 * * * *": which timed jobs this tick runs (was APScheduler + the reminder worker). */
export function tasksFor(scheduledTime: number): string[] {
  const tasks = ["poll-invites", "shoot-reminders"];
  if (new Date(scheduledTime).getUTCMinutes() % 15 === 0) tasks.push("reconcile-reminders");
  return tasks;
}

export interface CronRun {
  task: string;
  status: number;
  body: string;
}

/**
 * One cron tick: POST /internal/cron/<task>/ to the container for each task, one after another.
 * Throws when a task fails so the run shows as failed in Cloudflare's dashboard and logs.
 */
export async function handleScheduled(scheduledTime: number, env: SchedulerEnv, container: Fetcher): Promise<CronRun[]> {
  if (env.CRON_ENABLED !== "true") {
    console.log(JSON.stringify({ cron: "skipped", reason: "CRON_ENABLED is not true (Railway still runs the jobs)" }));
    return [];
  }
  const host = publicHosts(env)[0];
  if (!host || !env.CRON_SECRET) {
    throw new Error("PUBLIC_HOSTS and CRON_SECRET must be set before CRON_ENABLED=true");
  }
  const runs: CronRun[] = [];
  for (const task of tasksFor(scheduledTime)) {
    const response = await container.fetch(new Request(`https://${host}/internal/cron/${task}/`, {
      method: "POST",
      headers: { "X-Cron-Secret": String(env.CRON_SECRET), "X-Forwarded-Proto": "https" },
    }));
    const body = (await response.text()).slice(0, 1000);
    runs.push({ task, status: response.status, body });
    console.log(JSON.stringify({ cron: task, status: response.status, body }));
  }
  // 409 = the previous tick of that task is still running; skipping it is expected, not a failure.
  const failed = runs.filter((r) => r.status >= 400 && r.status !== 409);
  if (failed.length) {
    throw new Error(`Timed jobs failed: ${failed.map((r) => `${r.task} (HTTP ${r.status})`).join(", ")}`);
  }
  return runs;
}

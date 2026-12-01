// The videographer scheduler on Cloudflare.
//
//   visitor / Pipedrive / video.puckpromedia.com
//        -> this Worker (handleFetch) -> SchedulerContainer (one Durable Object) -> the Django container
//   Cron Trigger every 5 minutes -> handleScheduled -> POST /internal/cron/<task>/ in the container
//
// There is exactly one container (one Durable Object name, max_instances 1): its SQLite database is a
// single file, continuously copied to R2 by Litestream (see ../deploy/cloudflare/entrypoint.sh).
import { Container, getContainer } from "@cloudflare/containers";
import {
  containerEnv, handleFetch, handleScheduled, isContainerUnavailable, needsRestart, settingsFingerprint, type SchedulerEnv,
} from "./handlers";

interface Env extends SchedulerEnv {
  SCHEDULER: DurableObjectNamespace<SchedulerContainer>;
}

const PORT = 8080;
// Restore from R2 + migrations + gunicorn took 6 s locally at "basic" size; leave room for image pulls.
const START_TIMEOUT_MS = 180_000;
// Settings fingerprint the running container was started with (Durable Object storage).
const STARTED_WITH = "startedWithSettings";
// Resends while a restarting container comes back (2 s apart, plus each start wait).
const RETRIES = 15;

export class SchedulerContainer extends Container<Env> {
  defaultPort = PORT;
  // The video site asks for the shoot feed every 2 minutes, so in practice it never sleeps. If it
  // does, the disk is wiped and the next start restores the database from R2.
  sleepAfter = "30m";
  enableInternet = true; // Google Calendar/Drive, Pipedrive, ClickUp, Facebook, R2

  constructor(ctx: DurableObjectState<{}>, env: Env) {
    super(ctx, env);
    this.envVars = containerEnv(env);
  }

  private restarting?: Promise<void>;

  override async fetch(request: Request): Promise<Response> {
    await this.restartIfSettingsChanged();
    // During a deploy or host maintenance the old container stops a few seconds before the new one
    // is up, and the library answers 500 "container is not running" at once. Wait and resend instead
    // (about 20 s at most), so visitors and webhooks see a slow answer rather than an error.
    const original = request.clone();
    await this.ensureStarted();
    let response = await this.containerFetch(request, PORT);
    for (let attempt = 1; attempt <= RETRIES && (await isContainerUnavailable(response, original)); attempt++) {
      console.log(JSON.stringify({ container: "unavailable mid-request; waiting to resend", attempt }));
      await new Promise((resolve) => setTimeout(resolve, 2_000));
      try {
        await this.ensureStarted();
      } catch (error) {
        console.log(JSON.stringify({ container: "not up yet", error: String(error) }));
      }
      response = await this.containerFetch(original.clone(), PORT);
    }
    return response;
  }

  private async ensureStarted(): Promise<void> {
    const state = await this.getState();
    if (state.status !== "healthy") {
      // The library's default wait for the port is 20 s; a cold start can take longer.
      await this.startAndWaitForPorts({ ports: PORT, cancellationOptions: { portReadyTimeoutMS: START_TIMEOUT_MS } });
    }
  }

  /**
   * A running container keeps the settings it started with. After a secret or var changes, stop it
   * (SIGTERM: gunicorn finishes, Litestream makes its final copy to R2) so the next start restores
   * the database and picks up the new settings. One restart at a time.
   */
  private async restartIfSettingsChanged(): Promise<void> {
    if (this.restarting) return this.restarting;
    const wanted = await settingsFingerprint(this.envVars ?? {});
    const state = await this.getState();
    const running = state.status === "running" || state.status === "healthy";
    const startedWith = await this.ctx.storage.get<string>(STARTED_WITH);
    if (running && startedWith === undefined) {
      // Started before fingerprints were recorded: its settings are the current ones.
      await this.ctx.storage.put(STARTED_WITH, wanted);
      return;
    }
    if (!needsRestart(running, startedWith, wanted)) return;
    this.restarting = (async () => {
      console.log(JSON.stringify({ container: "restarting for new settings" }));
      await this.stop("SIGTERM");
      for (let i = 0; i < 240; i++) {
        const now = await this.getState();
        if (now.status === "stopped" || now.status === "stopped_with_code") break;
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
    })().finally(() => { this.restarting = undefined; });
    return this.restarting;
  }

  override async onStart(): Promise<void> {
    await this.ctx.storage.put(STARTED_WITH, await settingsFingerprint(this.envVars ?? {}));
    console.log(JSON.stringify({ container: "started" }));
  }

  override onStop(params: { exitCode?: number; reason?: string }): void {
    console.log(JSON.stringify({ container: "stopped", ...params }));
  }

  override onError(error: unknown): unknown {
    console.error(JSON.stringify({ container: "error", error: String(error) }));
    throw error;
  }
}

const scheduler = (env: Env) => getContainer(env.SCHEDULER, "scheduler");

export default {
  fetch(request: Request, env: Env): Promise<Response> {
    return handleFetch(request, scheduler(env));
  },
  async scheduled(controller: ScheduledController, env: Env): Promise<void> {
    await handleScheduled(controller.scheduledTime, env, scheduler(env));
  },
} satisfies ExportedHandler<Env>;

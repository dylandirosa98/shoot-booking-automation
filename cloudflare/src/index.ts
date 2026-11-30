// The videographer scheduler on Cloudflare.
//
//   visitor / Pipedrive / video.puckpromedia.com
//        -> this Worker (handleFetch) -> SchedulerContainer (one Durable Object) -> the Django container
//   Cron Trigger every 5 minutes -> handleScheduled -> POST /internal/cron/<task>/ in the container
//
// There is exactly one container (one Durable Object name, max_instances 1): its SQLite database is a
// single file, continuously copied to R2 by Litestream (see ../deploy/cloudflare/entrypoint.sh).
import { Container, getContainer } from "@cloudflare/containers";
import { containerEnv, handleFetch, handleScheduled, type SchedulerEnv } from "./handlers";

interface Env extends SchedulerEnv {
  SCHEDULER: DurableObjectNamespace<SchedulerContainer>;
}

const PORT = 8080;
// Restore from R2 + migrations + gunicorn took 6 s locally at "basic" size; leave room for image pulls.
const START_TIMEOUT_MS = 180_000;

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

  override async fetch(request: Request): Promise<Response> {
    const state = await this.getState();
    if (state.status !== "healthy") {
      // The library's default wait for the port is 20 s; a cold start can take longer.
      await this.startAndWaitForPorts({ ports: PORT, cancellationOptions: { portReadyTimeoutMS: START_TIMEOUT_MS } });
    }
    return this.containerFetch(request, PORT);
  }

  override onStart(): void {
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

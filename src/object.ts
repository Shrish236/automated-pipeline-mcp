// The Durable Object: one instance, the single writer for the record. Its SQLite database holds
// the fire records, the pause flag and the last poll's view of the sprint.

import { DurableObject } from "cloudflare:workers";
import { ConfigError, loadConfig, secretsOf } from "./config";
import type { Env } from "./env";
import { makeLogger } from "./log";
import { PipelineCore, PipelineError } from "./pipeline";
import { SqlStore } from "./store";

// Cron runs every 2 minutes, so three missed runs plus a minute means something is wrong.
const STALE_AFTER_MS = 3 * 2 * 60_000 + 60_000;

export type Reply<T> = { ok: true; value: T } | { ok: false; error: string };

export class PipelineObject extends DurableObject<Env> {
  private readonly store: SqlStore;
  private core: PipelineCore | null = null;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.store = new SqlStore(ctx.storage.sql);
    // Anything still pending belongs to an instance that is gone: it may have been sent.
    ctx.blockConcurrencyWhile(async () => {
      const recovered = this.store.recoverPending();
      if (recovered) console.log(JSON.stringify({ level: "warn", msg: "marked interrupted fires as unknown", count: recovered }));
      if (!this.store.getSetting("created_at")) this.store.setSetting("created_at", new Date().toISOString());
    });
  }

  private build(): PipelineCore {
    if (this.core) return this.core;
    const config = loadConfig(this.env);
    this.core = new PipelineCore({
      config,
      store: this.store,
      fetch: (input, init) => fetch(input, init),
      log: makeLogger(secretsOf(config)),
    });
    return this.core;
  }

  private async guard<T>(work: (core: PipelineCore) => Promise<T> | T): Promise<Reply<T>> {
    try {
      return { ok: true, value: await work(this.build()) };
    } catch (error) {
      if (error instanceof ConfigError || error instanceof PipelineError) {
        return { ok: false, error: error.message };
      }
      console.log(JSON.stringify({ level: "error", msg: "unexpected failure", error: error instanceof Error ? error.name : "error" }));
      return { ok: false, error: "internal error" };
    }
  }

  async poll(): Promise<Reply<string[]>> {
    const reply = await this.guard((core) => core.poll());
    if (!reply.ok) {
      this.store.setSetting("last_poll_error", reply.error);
      console.log(JSON.stringify({ level: "error", msg: "poll not run", error: reply.error }));
    }
    return reply;
  }

  fireOnDemand(stage: string, key: string): Promise<Reply<Record<string, unknown>>> {
    return this.guard((core) => core.fireOnDemand(stage, key));
  }

  status(): Promise<Reply<Record<string, unknown>>> {
    return this.guard((core) => core.status());
  }

  setPaused(paused: boolean): Promise<Reply<boolean>> {
    return this.guard((core) => core.setPaused(paused));
  }

  baseline(): Promise<Reply<{ recorded: number }>> {
    return this.guard(async (core) => ({ recorded: await core.baseline() }));
  }

  /** Open to anyone, so it carries no ticket data: only whether the poller is alive. */
  health(): { healthy: boolean; body: Record<string, unknown> } {
    let dryRun: boolean | null = null;
    let configError: string | null = null;
    try {
      dryRun = loadConfig(this.env).dryRun;
    } catch (error) {
      configError = error instanceof ConfigError ? error.message : "invalid configuration";
    }
    const lastOk = this.store.getSetting("last_poll_ok_at");
    const reference = lastOk ?? this.store.getSetting("created_at");
    const age = reference ? Date.now() - new Date(reference).getTime() : 0;
    const healthy = !configError && age < STALE_AFTER_MS;
    return {
      healthy,
      body: {
        status: configError ? "misconfigured" : healthy ? "ok" : "degraded",
        ...(configError ? { error: configError } : {}),
        dry_run: dryRun,
        paused: this.store.isPaused(),
        last_poll_ok_at: lastOk,
      },
    };
  }
}

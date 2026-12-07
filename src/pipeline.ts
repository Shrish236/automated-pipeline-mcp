// The pipeline core. The poller, the MCP tools and the baseline command all fire through here, so
// they share one record and one lock and can never fire the same entry twice.

import { Budget, BudgetError } from "./budget";
import type { Config } from "./config";
import { STAGES, isValidTicketKey, skipReason, stageForStatus, type Stage, type Ticket } from "./domain";
import { JiraClient, JiraError } from "./jira";
import type { Logger } from "./log";
import { RoutineClient } from "./routines";
import * as outcomes from "./store";
import type { Entry, SqlStore } from "./store";

// Below the 50-per-invocation limit, with room for the fires themselves.
const JIRA_BUDGET = 42;
const NOT_FIRED = "not_fired";

/** A request that cannot proceed. The message is safe to show to an MCP client. */
export class PipelineError extends Error {}

export interface PipelineDeps {
  config: Config;
  store: SqlStore;
  fetch: typeof fetch;
  log: Logger;
  now?: () => Date;
}

/** Runs one function at a time. A Durable Object interleaves requests at every await. */
class Mutex {
  private tail: Promise<void> = Promise.resolve();

  async run<T>(fn: () => Promise<T>): Promise<T> {
    const previous = this.tail;
    let release!: () => void;
    this.tail = new Promise<void>((resolve) => (release = resolve));
    await previous;
    try {
      return await fn();
    } finally {
      release();
    }
  }
}

const keyNumber = (ticket: Ticket): number => Number(ticket.key.split("-")[1]);

export class PipelineCore {
  private readonly mutex = new Mutex();
  private readonly now: () => Date;

  constructor(private readonly deps: PipelineDeps) {
    this.now = deps.now ?? (() => new Date());
  }

  private stamp(): string {
    return this.now().toISOString();
  }

  private jira(budget: Budget): JiraClient {
    const { config } = this.deps;
    return new JiraClient(
      { baseUrl: config.jiraBaseUrl, email: config.jiraEmail, token: config.jiraApiToken },
      this.deps.fetch,
      budget,
    );
  }

  private skip(ticket: Ticket): string | null {
    return skipReason(ticket, this.deps.config.skipLabels, this.deps.config.skipTypes);
  }

  private settled(entry: Entry): boolean {
    const { store, config } = this.deps;
    return store.isSettled(entry, { dryRun: config.dryRun, maxAttempts: config.maxAttempts });
  }

  // ---- firing ----------------------------------------------------------------------------------

  /** Fire one routine and record it. The caller holds the lock. */
  private async fireLocked(
    entry: Entry,
    source: string,
    routines: RoutineClient,
  ): Promise<{ outcome: string; http_status: number | null }> {
    const { store, config, log } = this.deps;
    const context = { ticket: entry.key, stage: entry.routine, source };
    if (config.dryRun) {
      store.record(entry, source, outcomes.DRY_RUN, this.stamp());
      log("info", "dry run: would fire routine", context);
      return { outcome: outcomes.DRY_RUN, http_status: null };
    }

    // Written before the request: a crash after the POST must not lead to a second fire.
    const id = store.record(entry, source, outcomes.PENDING, this.stamp());
    let result;
    try {
      result = await routines.fire(entry.routine as Stage, entry.key);
    } catch (error) {
      store.finish(id, outcomes.FAILED, null, this.stamp()); // refused before anything was sent
      throw error;
    }
    store.finish(id, result.outcome, result.httpStatus, this.stamp());
    const fields = { ...context, outcome: result.outcome, http_status: result.httpStatus };
    if (result.outcome === outcomes.OK) {
      log("info", "fired routine", fields);
    } else if (result.outcome === outcomes.UNKNOWN) {
      log("error", "routine fire outcome unknown, not retrying", fields);
    } else {
      const attempts = store.failedAttempts(entry);
      if (attempts >= config.maxAttempts) log("error", "routine fire failed, giving up", { ...fields, attempts });
      else log("warn", "routine fire failed, will retry", { ...fields, attempts });
    }
    return { outcome: result.outcome, http_status: result.httpStatus };
  }

  /** The MCP path. Only a known stage and a well-formed key reach Jira or a routine. */
  async fireOnDemand(stageName: string, key: string): Promise<Record<string, unknown>> {
    if (!(STAGES as readonly string[]).includes(stageName)) {
      throw new PipelineError(`stage must be one of: ${STAGES.join(", ")}`);
    }
    if (!isValidTicketKey(key)) throw new PipelineError("ticket_key must look like SS-123");
    const stage = stageName as Stage;

    const jira = this.jira(new Budget(5));
    let ticket: Ticket | null;
    let enteredAt: string;
    try {
      ticket = await jira.getTicket(key);
      if (!ticket) throw new PipelineError(`${key} does not exist`);
      const reason = this.skip(ticket);
      if (reason) throw new PipelineError(`${key} is excluded from automation (${reason})`);
      enteredAt = await jira.statusEnteredAt(ticket);
    } catch (error) {
      if (error instanceof PipelineError) throw error;
      if (error instanceof JiraError || error instanceof BudgetError) {
        throw new PipelineError("Jira is not reachable right now");
      }
      throw error;
    }

    const routines = new RoutineClient(this.deps.config.routines, this.deps.fetch, new Budget(2));
    const entry: Entry = { key, status: ticket.status, enteredAt, routine: stage };
    const result = await this.mutex.run(() => this.fireLocked(entry, "mcp", routines));
    return { ticket: key, stage, status: ticket.status, ...result };
  }

  // ---- polling ---------------------------------------------------------------------------------

  /** One poll. Returns "KEY:stage" for each routine fired (or that a dry run would fire). */
  async poll(): Promise<string[]> {
    const { store, config, log } = this.deps;
    store.setSetting("last_poll_at", this.stamp());
    const jira = this.jira(new Budget(JIRA_BUDGET));
    const routines = new RoutineClient(config.routines, this.deps.fetch, new Budget(config.maxFiresPerPoll + 1));

    let tickets: Ticket[];
    try {
      tickets = await jira.sprintTickets();
    } catch (error) {
      const message = error instanceof Error ? error.message : "poll failed";
      store.setSetting("last_poll_error", message);
      log("error", "poll failed", { error: message });
      return [];
    }

    let budget = config.maxFiresPerPoll;
    const fired: string[] = [];
    const seen: Record<string, unknown>[] = [];
    let deferred = 0;

    for (const ticket of [...tickets].sort((a, b) => keyNumber(a) - keyNumber(b))) {
      const view: Record<string, unknown> = { key: ticket.key, status: ticket.status };
      const stage = stageForStatus(ticket.status);
      const reason = this.skip(ticket);
      if (reason || !stage) {
        seen.push({ ...view, skipped: reason ?? "status has no routine" });
        continue;
      }

      let enteredAt = store.cachedEnteredAt(ticket.key, ticket.status, ticket.updated);
      if (!enteredAt) {
        try {
          enteredAt = await jira.statusEnteredAt(ticket);
          store.cacheEnteredAt(ticket.key, ticket.status, ticket.updated, enteredAt);
        } catch (error) {
          const budgetUsed = error instanceof BudgetError;
          if (budgetUsed) deferred += 1;
          else log("error", "changelog failed", { ticket: ticket.key, error: error instanceof Error ? error.message : "error" });
          seen.push({ ...view, stage, error: budgetUsed ? "deferred to the next poll" : "changelog unavailable" });
          continue;
        }
      }

      const entry: Entry = { key: ticket.key, status: ticket.status, enteredAt, routine: stage };
      await this.mutex.run(async () => {
        // Checked under the lock so an MCP fire between check and fire cannot be doubled.
        if (budget > 0 && !store.isPaused() && !this.settled(entry)) {
          await this.fireLocked(entry, "poller", routines);
          budget -= 1;
          fired.push(`${ticket.key}:${stage}`);
        }
      });

      const history = store.firedRoutines(ticket.key);
      seen.push({
        ...view,
        stage,
        entered_at: enteredAt,
        current_entry: store.entryOutcome(entry) ?? NOT_FIRED,
        fired_stages: Object.fromEntries(STAGES.map((s) => [s, history.has(s)])),
      });
    }

    store.setSetting("seen", JSON.stringify(seen));
    store.setSetting("last_poll_ok_at", this.stamp());
    store.setSetting("last_poll_error", "");
    log("info", "poll finished", { tickets: tickets.length, fired: fired.length, deferred, paused: store.isPaused() });
    return fired;
  }

  /**
   * Record every ticket now in flight as already handled, without firing anything. Run once before
   * DRY_RUN is switched off, so tickets the old Jira automation already started are not fired again.
   */
  async baseline(): Promise<number> {
    const { store, config } = this.deps;
    const jira = this.jira(new Budget(JIRA_BUDGET));
    let recorded = 0;
    for (const ticket of await jira.sprintTickets()) {
      const stage = stageForStatus(ticket.status);
      if (!stage || this.skip(ticket)) continue;
      const enteredAt = await jira.statusEnteredAt(ticket);
      const entry: Entry = { key: ticket.key, status: ticket.status, enteredAt, routine: stage };
      const done = store.isSettled(entry, { dryRun: false, maxAttempts: config.maxAttempts });
      if (!done) {
        store.record(entry, "baseline", outcomes.BASELINE, this.stamp());
        recorded += 1;
      }
    }
    return recorded;
  }

  // ---- status ----------------------------------------------------------------------------------

  setPaused(paused: boolean): boolean {
    this.deps.store.setPaused(paused);
    this.deps.log("info", paused ? "poller paused" : "poller resumed");
    return paused;
  }

  status(): Record<string, unknown> {
    const { store, config } = this.deps;
    return {
      dry_run: config.dryRun,
      paused: store.isPaused(),
      last_poll_at: store.getSetting("last_poll_at"),
      last_poll_ok_at: store.getSetting("last_poll_ok_at"),
      last_poll_error: store.getSetting("last_poll_error") || null,
      tickets: JSON.parse(store.getSetting("seen") ?? "[]"),
      recent_fires: store.recent(20),
      recent_failures: store.recentFailures(20),
    };
  }
}

// Fires one Claude Code routine. The request body is the ticket key and nothing else.

import { Budget } from "./budget";
import type { RoutineConfig } from "./config";
import { isValidTicketKey, type Stage } from "./domain";
import { FAILED, OK, UNKNOWN } from "./store";

const TIMEOUT_MS = 20_000;

// Required by the routine fire endpoint (research preview).
const HEADERS = {
  "anthropic-beta": "experimental-cc-routine-2026-04-01",
  "anthropic-version": "2023-06-01",
  "Content-Type": "application/json",
};

export interface FireResult {
  outcome: typeof OK | typeof FAILED | typeof UNKNOWN;
  httpStatus: number | null;
}

export class RoutineClient {
  constructor(
    private readonly routines: Partial<Record<Stage, RoutineConfig>>,
    private readonly doFetch: typeof fetch,
    private readonly budget: Budget,
  ) {}

  /**
   * POST the key to the stage's routine.
   *
   * The endpoint has no idempotency key, so a request that may have reached it is never retried.
   * Workers cannot tell a failed connection from a timeout, so any thrown error is "unknown". Only
   * an HTTP error response is "failed", which a later poll may retry.
   */
  async fire(stage: Stage, key: string): Promise<FireResult> {
    if (!isValidTicketKey(key)) throw new Error("invalid ticket key");
    const routine = this.routines[stage];
    if (!routine) throw new Error(`no routine configured for ${stage}`);
    this.budget.take();
    try {
      const response = await this.doFetch(routine.url, {
        method: "POST",
        headers: { ...HEADERS, Authorization: `Bearer ${routine.token}` },
        body: JSON.stringify({ text: key }),
        redirect: "manual", // never forward the bearer token to a redirect target
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      return { outcome: response.ok ? OK : FAILED, httpStatus: response.status };
    } catch {
      return { outcome: UNKNOWN, httpStatus: null };
    }
  }
}

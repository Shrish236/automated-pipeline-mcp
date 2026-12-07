// Settings, read from the Worker's bindings. Secrets never appear in logs or tool results.

import { STAGES, type Stage } from "./domain";
import type { Env } from "./env";

export const DEFAULT_SKIP_LABELS = ["manual", "needs-user", "spike"];
export const DEFAULT_SKIP_TYPES = ["epic", "analysis & design"];
export const MIN_AUTH_SECRET_LENGTH = 32;
export const MAX_FIRES_PER_POLL = 3;
export const MAX_RETRIES = 2;

/** A setting is missing or malformed. The message names the variable only, never a value. */
export class ConfigError extends Error {}

export interface RoutineConfig {
  url: string;
  token: string;
}

export interface Config {
  jiraBaseUrl: string;
  jiraEmail: string;
  jiraApiToken: string;
  mcpAuthSecret: string;
  routines: Partial<Record<Stage, RoutineConfig>>;
  dryRun: boolean;
  maxFiresPerPoll: number;
  maxAttempts: number;
  skipLabels: ReadonlySet<string>;
  skipTypes: ReadonlySet<string>;
}

function parseBool(name: string, raw: string): boolean {
  const value = raw.trim().toLowerCase();
  if (["1", "true", "yes", "on"].includes(value)) return true;
  if (["0", "false", "no", "off"].includes(value)) return false;
  throw new ConfigError(`${name} must be true or false`);
}

function csv(raw: string | undefined, fallback: string[]): Set<string> {
  const parts = (raw ?? "")
    .split(",")
    .map((p) => p.trim().toLowerCase())
    .filter(Boolean);
  return new Set(parts.length ? parts : fallback);
}

// https only, except loopback, where a token never leaves the machine (local dev and e2e tests).
function requireSecureUrl(name: string, raw: string): void {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new ConfigError(`${name} must be an https URL`);
  }
  const loopback = url.hostname === "localhost" || url.hostname === "127.0.0.1";
  if (url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) {
    throw new ConfigError(`${name} must be an https URL`);
  }
}

/** Just the bearer secret, which is all the Worker needs to authenticate a request. */
export function loadAuthSecret(env: Env): string {
  const secret = (env.MCP_AUTH_SECRET ?? "").trim();
  if (!secret) throw new ConfigError("MCP_AUTH_SECRET is required");
  if (secret.length < MIN_AUTH_SECRET_LENGTH) {
    throw new ConfigError(`MCP_AUTH_SECRET must be at least ${MIN_AUTH_SECRET_LENGTH} characters`);
  }
  return secret;
}

export function loadConfig(env: Env): Config {
  const get = (name: keyof Env): string => String(env[name] ?? "").trim();
  const need = (name: keyof Env): string => {
    const value = get(name);
    if (!value) throw new ConfigError(`${name} is required`);
    return value;
  };

  const dryRun = parseBool("DRY_RUN", get("DRY_RUN") || "true");
  const routines: Partial<Record<Stage, RoutineConfig>> = {};
  for (const stage of STAGES) {
    const upper = stage.toUpperCase();
    const urlName = `ROUTINE_${upper}_URL` as keyof Env;
    const tokenName = `ROUTINE_${upper}_TOKEN` as keyof Env;
    const url = get(urlName);
    const token = get(tokenName);
    if (dryRun && !(url && token)) continue; // a dry run never calls a routine
    if (!url) throw new ConfigError(`${urlName} is required when DRY_RUN is false`);
    if (!token) throw new ConfigError(`${tokenName} is required when DRY_RUN is false`);
    requireSecureUrl(urlName, url);
    routines[stage] = { url, token };
  }

  const baseUrl = get("JIRA_BASE_URL") || "https://sitestackdev.atlassian.net";
  requireSecureUrl("JIRA_BASE_URL", baseUrl);

  return {
    jiraBaseUrl: baseUrl.replace(/\/+$/, ""),
    jiraEmail: need("JIRA_EMAIL"),
    jiraApiToken: need("JIRA_API_TOKEN"),
    mcpAuthSecret: loadAuthSecret(env),
    routines,
    dryRun,
    maxFiresPerPoll: MAX_FIRES_PER_POLL,
    maxAttempts: 1 + MAX_RETRIES,
    skipLabels: csv(env.SKIP_LABELS, DEFAULT_SKIP_LABELS),
    skipTypes: csv(env.SKIP_TYPES, DEFAULT_SKIP_TYPES),
  };
}

/** Every value the log filter must mask. */
export function secretsOf(config: Config): string[] {
  const values = [config.jiraEmail, config.jiraApiToken, config.mcpAuthSecret];
  for (const routine of Object.values(config.routines)) values.push(routine.url, routine.token);
  return values.filter(Boolean);
}

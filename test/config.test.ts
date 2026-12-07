import { describe, expect, it } from "vitest";
import { ConfigError, loadAuthSecret, loadConfig, secretsOf } from "../src/config";
import type { Env } from "../src/env";

const live = (extra: Record<string, string> = {}): Env =>
  ({
    DRY_RUN: "false",
    JIRA_EMAIL: "a@example.test",
    JIRA_API_TOKEN: "jira-token",
    MCP_AUTH_SECRET: "s".repeat(40),
    ROUTINE_IMPLEMENT_URL: "https://r.test/a", ROUTINE_IMPLEMENT_TOKEN: "t1",
    ROUTINE_CODE_REVIEW_URL: "https://r.test/b", ROUTINE_CODE_REVIEW_TOKEN: "t2",
    ROUTINE_VERIFICATION_URL: "https://r.test/c", ROUTINE_VERIFICATION_TOKEN: "t3",
    ROUTINE_MERGE_CHECK_URL: "https://r.test/d", ROUTINE_MERGE_CHECK_TOKEN: "t4",
    ...extra,
  }) as unknown as Env;

describe("configuration", () => {
  it("defaults to dry run", () => {
    const env = live();
    delete env.DRY_RUN;
    expect(loadConfig(env).dryRun).toBe(true);
  });

  it("needs no routine secrets in a dry run", () => {
    const env = { JIRA_EMAIL: "a@example.test", JIRA_API_TOKEN: "x", MCP_AUTH_SECRET: "s".repeat(40) } as unknown as Env;
    expect(loadConfig(env).routines).toEqual({});
  });

  it.each(["ROUTINE_IMPLEMENT_URL", "ROUTINE_MERGE_CHECK_TOKEN"])("a live run needs %s", (name) => {
    const env = live();
    delete (env as unknown as Record<string, string>)[name];
    expect(() => loadConfig(env)).toThrow(name);
  });

  it.each(["JIRA_EMAIL", "JIRA_API_TOKEN", "MCP_AUTH_SECRET"])("requires %s", (name) => {
    const env = live();
    delete (env as unknown as Record<string, string>)[name];
    expect(() => loadConfig(env)).toThrow(name);
  });

  it("refuses a short MCP secret", () => {
    expect(() => loadAuthSecret(live({ MCP_AUTH_SECRET: "short" }))).toThrow(/at least 32/);
  });

  it.each(["http://routines.test/fire", "ftp://x/fire", "routines.test/fire"])("refuses routine URL %s", (url) => {
    expect(() => loadConfig(live({ ROUTINE_IMPLEMENT_URL: url }))).toThrow(/https/);
  });

  it("allows plain http only to loopback (local development)", () => {
    expect(loadConfig(live({ JIRA_BASE_URL: "http://127.0.0.1:18443" })).jiraBaseUrl).toBe("http://127.0.0.1:18443");
    expect(() => loadConfig(live({ JIRA_BASE_URL: "http://jira.example.test" }))).toThrow(/https/);
    expect(() => loadConfig(live({ JIRA_BASE_URL: "http://localhost.evil.test" }))).toThrow(/https/);
  });

  it("rejects an unparseable DRY_RUN", () => {
    expect(() => loadConfig(live({ DRY_RUN: "maybe" }))).toThrow(/DRY_RUN/);
  });

  it("lists every secret for the log filter", () => {
    const secrets = secretsOf(loadConfig(live()));
    expect(secrets).toEqual(expect.arrayContaining(["jira-token", "t1", "t4", "https://r.test/a"]));
  });

  it("error messages name the variable and never a value", () => {
    try {
      loadConfig(live({ MCP_AUTH_SECRET: "tiny-secret-value" }));
    } catch (error) {
      expect(error).toBeInstanceOf(ConfigError);
      expect((error as Error).message).not.toContain("tiny-secret-value");
    }
  });
});

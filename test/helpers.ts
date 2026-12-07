import { env, runInDurableObject } from "cloudflare:test";
import { DEFAULT_SKIP_LABELS, DEFAULT_SKIP_TYPES, MAX_FIRES_PER_POLL, MAX_RETRIES, type Config } from "../src/config";
import { JQL } from "../src/domain";
import { PipelineCore } from "../src/pipeline";
import { SqlStore } from "../src/store";

export const JIRA_TOKEN = "jira-token-SECRET-1234";
export const ROUTINE_TOKEN = "routine-token-SECRET-5678";
export const MCP_SECRET = "m".repeat(40);

export function testConfig(overrides: Partial<Config> = {}): Config {
  const routines: Config["routines"] = {};
  for (const stage of ["implement", "code_review", "verification", "merge_check"] as const) {
    routines[stage] = { url: `https://routines.test/${stage}/fire`, token: ROUTINE_TOKEN };
  }
  return {
    jiraBaseUrl: "https://jira.test",
    jiraEmail: "agent@example.test",
    jiraApiToken: JIRA_TOKEN,
    mcpAuthSecret: MCP_SECRET,
    routines,
    dryRun: false,
    maxFiresPerPoll: MAX_FIRES_PER_POLL,
    maxAttempts: 1 + MAX_RETRIES,
    skipLabels: new Set(DEFAULT_SKIP_LABELS),
    skipTypes: new Set(DEFAULT_SKIP_TYPES),
    ...overrides,
  };
}

export interface FakeIssue {
  key: string;
  status: string;
  issueType: string;
  labels: string[];
  created: string;
  updated: string;
  statusChanges: { at: string; to: string }[];
}

const STATUSES = ["In Progress", "Code Review", "Verification", "Ready For Merge"];

/** A fake Jira and fake routine endpoints behind one fetch function. No real network is used. */
export class FakeWorld {
  issues = new Map<string, FakeIssue>();
  searches: string[] = [];
  changelogCalls = 0;
  jiraDown = false;
  /** When set, the changelog has not yet recorded the newest status change (search is ahead of it). */
  changelogLag = false;
  authHeaders: string[] = [];
  routineRequests: { url: string; headers: Headers; body: unknown }[] = [];
  routineScript: (number | "throw")[] = [];
  private clock = 0;

  /** Strictly increasing, so two moves never share an entry time. */
  private tick(): string {
    this.clock += 1;
    return `2026-12-02T${String(Math.floor(this.clock / 60)).padStart(2, "0")}:${String(this.clock % 60).padStart(2, "0")}:00.000+0000`;
  }

  add(key: string, status = "In Progress", extra: Partial<FakeIssue> = {}): FakeIssue {
    const at = this.tick();
    const issue: FakeIssue = {
      key, status, issueType: "Story", labels: [], created: "2026-12-01T09:00:00.000+0000",
      updated: at, statusChanges: [{ at, to: status }], ...extra,
    };
    this.issues.set(key, issue);
    return issue;
  }

  move(key: string, status: string): void {
    const issue = this.issues.get(key)!;
    const at = this.tick();
    issue.status = status;
    issue.updated = at;
    issue.statusChanges.push({ at, to: status });
  }

  private view(issue: FakeIssue) {
    return {
      key: issue.key,
      fields: {
        status: { name: issue.status }, issuetype: { name: issue.issueType },
        labels: issue.labels, created: issue.created, updated: issue.updated,
      },
    };
  }

  routineFires(stage?: string, key?: string) {
    return this.routineRequests.filter(
      (r) => (!stage || r.url.includes(`/${stage}/`)) && (!key || (r.body as { text?: string }).text === key),
    );
  }

  fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    const url = new URL(request.url);
    if (url.host === "jira.test") return this.jira(url, request);
    if (url.host === "routines.test") return this.routine(url, request);
    throw new Error(`unexpected network call to ${url.host}`);
  };

  private jira(url: URL, request: Request): Response {
    this.authHeaders.push(request.headers.get("authorization") ?? "");
    if (this.jiraDown) return new Response(null, { status: 503 });
    if (url.pathname === "/rest/api/3/search/jql") {
      this.searches.push(url.searchParams.get("jql") ?? "");
      const hits = [...this.issues.values()].filter((i) => STATUSES.includes(i.status)).map((i) => this.view(i));
      return Response.json({ issues: hits, isLast: true });
    }
    const parts = url.pathname.split("/");
    const issue = this.issues.get(parts[5] ?? "");
    if (!issue) return new Response(null, { status: 404 });
    if (url.pathname.endsWith("/changelog")) {
      this.changelogCalls += 1;
      const changes = this.changelogLag ? issue.statusChanges.slice(0, -1) : issue.statusChanges;
      const values: unknown[] = changes.map((change) => ({
        created: change.at, items: [{ field: "status", toString: change.to }],
      }));
      // A later non-status edit must not count as entering the status.
      values.push({ created: "2030-01-01T00:00:00.000+0000", items: [{ field: "labels" }] });
      return Response.json({ values, isLast: true });
    }
    return Response.json(this.view(issue));
  }

  private async routine(url: URL, request: Request): Promise<Response> {
    const body = await request.json().catch(() => null);
    this.routineRequests.push({ url: url.toString(), headers: request.headers, body });
    const next = this.routineScript.shift() ?? 200;
    if (next === "throw") throw new TypeError("network error");
    return new Response(null, { status: next });
  }
}

export { JQL };

/** Run a test body with a fresh pipeline core backed by a real Durable Object SQLite database. */
export async function withCore<T>(
  body: (ctx: { core: PipelineCore; store: SqlStore; world: FakeWorld; logs: string[] }) => Promise<T>,
  opts: { config?: Partial<Config>; world?: FakeWorld } = {},
): Promise<T> {
  const stub = env.PIPELINE.get(env.PIPELINE.newUniqueId());
  const world = opts.world ?? new FakeWorld();
  return runInDurableObject(stub, async (_instance, state) => {
    const store = new SqlStore(state.storage.sql);
    const logs: string[] = [];
    const core = new PipelineCore({
      config: testConfig(opts.config),
      store,
      fetch: world.fetch,
      log: (level, msg, fields = {}) => logs.push(JSON.stringify({ level, msg, ...fields })),
    });
    return body({ core, store, world, logs });
  });
}

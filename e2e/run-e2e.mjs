// End-to-end check, local only. Starts the real Worker with `wrangler dev` against a fake Jira and
// fake routine endpoints on 127.0.0.1, drives it with the real MCP client, and checks what reached
// the fakes. No real Jira or routine can be reached: the only URLs the Worker is given are the fakes.
//
//   npm run e2e

import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

const WORKER_PORT = 18790;
const FAKE_PORT = 18791;
const BASE = `http://127.0.0.1:${WORKER_PORT}`;
const SECRETS = {
  JIRA_API_TOKEN: "e2e-jira-token-AAAA1111",
  MCP_AUTH_SECRET: "e2e-mcp-secret-".padEnd(48, "Z"),
  ROUTINE_TOKEN: "e2e-routine-token-BBBB2222",
};
const STAGES = ["implement", "code_review", "verification", "merge_check"];
const STATUS_STAGE = {
  "In Progress": "implement",
  "Code Review": "code_review",
  Verification: "verification",
  "Ready For Merge": "merge_check",
};

let failures = 0;
let checks = 0;
function check(name, ok, detail = "") {
  checks += 1;
  if (!ok) failures += 1;
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok || !detail ? "" : `  -- ${detail}`}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---- fake Jira and routines --------------------------------------------------------------------
const issues = new Map();
const routineHits = [];
let routineScript = [];
let clock = 0;
const tick = () => {
  clock += 1;
  const h = String(Math.floor(clock / 60)).padStart(2, "0");
  const m = String(clock % 60).padStart(2, "0");
  return `2026-12-02T${h}:${m}:00.000+0530`;
};
function addIssue(key, status, extra = {}) {
  const at = tick();
  issues.set(key, { key, status, issueType: "Story", labels: [], updated: at, changes: [{ at, to: status }], ...extra });
}
function moveIssue(key, status) {
  const issue = issues.get(key);
  const at = tick();
  issue.status = status;
  issue.updated = at;
  issue.changes.push({ at, to: status });
}
const view = (i) => ({
  key: i.key,
  fields: { status: { name: i.status }, issuetype: { name: i.issueType }, labels: i.labels, created: "2026-12-01T09:00:00.000+0530", updated: i.updated },
});

const fake = http.createServer((req, res) => {
  const url = new URL(req.url, "http://x");
  let body = "";
  req.on("data", (c) => (body += c));
  req.on("end", () => {
    const send = (status, json) => {
      res.writeHead(status, { "content-type": "application/json" });
      res.end(json === undefined ? "" : JSON.stringify(json));
    };
    if (url.pathname.startsWith("/routine/")) {
      const stage = url.pathname.split("/")[2];
      routineHits.push({ stage, authorization: req.headers.authorization, beta: req.headers["anthropic-beta"], body });
      const next = routineScript.shift() ?? 200;
      if (next === "drop") return req.socket.destroy();
      return send(next, next === 200 ? { ok: true } : undefined);
    }
    if (req.headers.authorization !== `Basic ${Buffer.from(`e2e@example.test:${SECRETS.JIRA_API_TOKEN}`).toString("base64")}`) {
      return send(401, { error: "bad credentials" });
    }
    if (url.pathname === "/rest/api/3/search/jql") {
      const wanted = new Set(Object.keys(STATUS_STAGE));
      return send(200, { issues: [...issues.values()].filter((i) => wanted.has(i.status)).map(view), isLast: true });
    }
    const m = url.pathname.match(/^\/rest\/api\/3\/issue\/([^/]+)(\/changelog)?$/);
    const issue = m && issues.get(m[1]);
    if (!issue) return send(404, { errorMessages: ["not found"] });
    if (m[2]) {
      const values = issue.changes.map((c) => ({ created: c.at, items: [{ field: "status", toString: c.to }] }));
      values.push({ created: "2030-01-01T00:00:00.000+0530", items: [{ field: "labels" }] });
      return send(200, { values, isLast: true });
    }
    return send(200, view(issue));
  });
});

// ---- the Worker ----------------------------------------------------------------------------------
let worker = null;
let workerLog = "";
const persistDir = mkdtempSync(join(tmpdir(), "pipeline-e2e-"));

async function startWorker({ dryRun, persist = persistDir }) {
  const vars = {
    DRY_RUN: String(dryRun),
    JIRA_BASE_URL: `http://127.0.0.1:${FAKE_PORT}`,
    JIRA_EMAIL: "e2e@example.test",
    JIRA_API_TOKEN: SECRETS.JIRA_API_TOKEN,
    MCP_AUTH_SECRET: SECRETS.MCP_AUTH_SECRET,
  };
  for (const stage of STAGES) {
    vars[`ROUTINE_${stage.toUpperCase()}_URL`] = `http://127.0.0.1:${FAKE_PORT}/routine/${stage}`;
    vars[`ROUTINE_${stage.toUpperCase()}_TOKEN`] = SECRETS.ROUTINE_TOKEN;
  }
  const args = ["wrangler", "dev", "--port", String(WORKER_PORT), "--test-scheduled", "--persist-to", persist];
  for (const [k, v] of Object.entries(vars)) args.push("--var", `${k}:${v}`);
  // Everything the Worker talks to is on loopback, so no proxy is wanted. A new process group lets
  // stopWorker kill wrangler together with the workerd it starts.
  const childEnv = { ...process.env };
  for (const name of ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"]) delete childEnv[name];
  worker = spawn("npx", args, { stdio: ["ignore", "pipe", "pipe"], env: childEnv, detached: true });
  worker.stdout.on("data", (d) => (workerLog += d));
  worker.stderr.on("data", (d) => (workerLog += d));
  for (let i = 0; i < 120; i++) {
    try {
      if ((await fetch(`${BASE}/health`)).status === 200) return;
    } catch {}
    await sleep(500);
  }
  throw new Error(`worker did not start\n${workerLog.slice(-2000)}`);
}

async function stopWorker() {
  if (!worker) return;
  const group = worker.pid;
  try {
    process.kill(-group, "SIGTERM");
  } catch {}
  await sleep(1500);
  try {
    process.kill(-group, "SIGKILL");
  } catch {}
  // The next start needs the port, so wait until nothing answers on it.
  for (let i = 0; i < 40; i++) {
    try {
      await fetch(`${BASE}/health`);
    } catch {
      worker = null;
      return;
    }
    await sleep(250);
  }
  throw new Error("worker did not stop");
}

const poll = async () => {
  const r = await fetch(`${BASE}/__scheduled?cron=*/2+*+*+*+*`);
  await r.text();
  await sleep(300);
};
const hits = (stage, key) =>
  routineHits.filter((h) => (!stage || h.stage === stage) && (!key || JSON.parse(h.body || "{}").text === key));

async function mcp(headers = { authorization: `Bearer ${SECRETS.MCP_AUTH_SECRET}` }) {
  const client = new Client({ name: "e2e", version: "0" });
  await client.connect(new StreamableHTTPClientTransport(new URL(`${BASE}/mcp`), { requestInit: { headers } }));
  return client;
}
const tool = async (client, name, args) => {
  const r = await client.callTool({ name, arguments: args });
  const text = r.content?.[0]?.text ?? "";
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {}
  return { isError: !!r.isError, text, json };
};

// ---- scenarios -----------------------------------------------------------------------------------
async function main() {
  await new Promise((r) => fake.listen(FAKE_PORT, "127.0.0.1", r));
  addIssue("SS-101", "In Progress");
  addIssue("SS-102", "Code Review");
  addIssue("SS-103", "Verification");
  addIssue("SS-104", "Ready For Merge");
  addIssue("SS-105", "In Progress", { labels: ["manual"] });
  addIssue("SS-106", "In Progress", { issueType: "Epic" });
  addIssue("SS-107", "Code Review", { labels: ["spike"] });
  addIssue("SS-108", "In Progress", { issueType: "Analysis & design" });

  console.log("\n== A. dry run ==");
  await startWorker({ dryRun: true });
  await poll();
  check("dry run sends no request", routineHits.length === 0, `${routineHits.length} sent`);
  const c1 = await mcp();
  let status = (await tool(c1, "pipeline_status", {})).json;
  check("status reports dry_run", status.dry_run === true);
  check("status lists the four eligible tickets", status.tickets.filter((t) => !t.skipped).length === 4, JSON.stringify(status.tickets.map((t) => t.key)));
  check("manual, Epic, spike and Analysis & design are skipped", ["SS-105", "SS-106", "SS-107", "SS-108"].every((k) => status.tickets.find((t) => t.key === k)?.skipped));
  const dry = await tool(c1, "fire_routine", { stage: "implement", ticket_key: "SS-101" });
  check("fire_routine in dry run sends nothing", !dry.isError && dry.json.outcome === "dry_run" && routineHits.length === 0, dry.text);
  await c1.close();

  console.log("\n== B. going live ==");
  await stopWorker();
  await startWorker({ dryRun: false });
  await poll();
  check("first live poll fires 3 (the cap)", routineHits.length === 3, `${routineHits.length}`);
  check("routed by status", hits("implement", "SS-101").length === 1 && hits("code_review", "SS-102").length === 1 && hits("verification", "SS-103").length === 1);
  const first = routineHits[0];
  check("body is the ticket key only", first.body === JSON.stringify({ text: "SS-101" }), first.body);
  check("routine bearer token and beta header sent", first.authorization === `Bearer ${SECRETS.ROUTINE_TOKEN}` && first.beta === "experimental-cc-routine-2026-04-01");
  await poll();
  check("second poll fires the one left over", routineHits.length === 4 && hits("merge_check", "SS-104").length === 1, `${routineHits.length}`);
  await poll();
  check("third poll fires nothing", routineHits.length === 4);

  console.log("\n== C. status changes ==");
  moveIssue("SS-101", "Code Review");
  await poll();
  check("a move fires the next routine", hits("code_review", "SS-101").length === 1 && routineHits.length === 5);
  moveIssue("SS-101", "In Progress");
  await poll();
  check("sent back to In Progress fires implement again", hits("implement", "SS-101").length === 2 && routineHits.length === 6);

  console.log("\n== D. failures ==");
  addIssue("SS-120", "In Progress");
  routineScript = [500, 500, 500, 500];
  const before = routineHits.length;
  for (let i = 0; i < 5; i++) await poll();
  check("HTTP errors: tried 3 times in all, then stopped", hits("implement", "SS-120").length === 3 && routineHits.length === before + 3, `${hits("implement", "SS-120").length}`);
  addIssue("SS-121", "In Progress");
  routineScript = ["drop"];
  for (let i = 0; i < 3; i++) await poll();
  check("a dropped connection is never retried", hits("implement", "SS-121").length === 1, `${hits("implement", "SS-121").length}`);
  routineScript = [];

  console.log("\n== E. MCP tools ==");
  const c2 = await mcp();
  const tools = (await c2.listTools()).tools.map((t) => t.name).sort();
  check("exactly three tools", JSON.stringify(tools) === JSON.stringify(["fire_routine", "pause_poller", "pipeline_status"]), tools.join());
  const fired = await tool(c2, "fire_routine", { stage: "verification", ticket_key: "SS-103" });
  check("fire_routine returns the HTTP status", !fired.isError && fired.json.http_status === 200 && hits("verification", "SS-103").length === 2, fired.text);
  for (const key of ["SS-1\n", "ss-101", "SS-101 and more", "../x"]) {
    const n = routineHits.length;
    const r = await tool(c2, "fire_routine", { stage: "implement", ticket_key: key });
    check(`refuses key ${JSON.stringify(key)}`, r.isError && routineHits.length === n, r.text);
  }
  const missing = await tool(c2, "fire_routine", { stage: "implement", ticket_key: "SS-999" });
  check("refuses a ticket that does not exist", missing.isError && /does not exist/.test(missing.text), missing.text);
  const manual = await tool(c2, "fire_routine", { stage: "implement", ticket_key: "SS-105" });
  check("refuses a manual ticket", manual.isError && /excluded/.test(manual.text), manual.text);
  const badStage = await tool(c2, "fire_routine", { stage: "deploy", ticket_key: "SS-101" }).catch((e) => ({ isError: true, text: String(e) }));
  check("refuses an unknown stage", badStage.isError);

  console.log("\n== F. pause ==");
  const paused = await tool(c2, "pause_poller", { paused: true });
  check("pause_poller pauses", paused.json?.paused === true);
  addIssue("SS-130", "In Progress");
  const n1 = routineHits.length;
  await poll();
  check("paused poller fires nothing", routineHits.length === n1);
  const demand = await tool(c2, "fire_routine", { stage: "implement", ticket_key: "SS-130" });
  check("fire_routine still works while paused", !demand.isError && routineHits.length === n1 + 1, demand.text);
  await tool(c2, "pause_poller", { paused: false });
  await c2.close();

  console.log("\n== G. authentication ==");
  for (const [name, headers] of [["no header", {}], ["wrong secret", { authorization: "Bearer wrong" }]]) {
    const r = await fetch(`${BASE}/mcp`, { method: "POST", headers: { "content-type": "application/json", accept: "application/json, text/event-stream", ...headers }, body: "{}" });
    check(`/mcp with ${name} is 401`, r.status === 401);
  }
  check("/health is open", (await fetch(`${BASE}/health`)).status === 200);
  check("baseline needs the secret", (await fetch(`${BASE}/admin/baseline`, { method: "POST" })).status === 401);

  console.log("\n== H. restart keeps the record ==");
  await stopWorker();
  const n2 = routineHits.length;
  await startWorker({ dryRun: false });
  await poll();
  await poll();
  check("nothing fires again after a restart", routineHits.length === n2, `${routineHits.length - n2} extra`);

  console.log("\n== I. baseline ==");
  await stopWorker();
  const fresh = mkdtempSync(join(tmpdir(), "pipeline-e2e-fresh-"));
  await startWorker({ dryRun: false, persist: fresh });
  const base = await fetch(`${BASE}/admin/baseline`, { method: "POST", headers: { authorization: `Bearer ${SECRETS.MCP_AUTH_SECRET}` } });
  const baseBody = await base.json();
  check("baseline records tickets in flight", base.status === 200 && baseBody.recorded >= 6, JSON.stringify(baseBody));
  const n3 = routineHits.length;
  await poll();
  check("after baseline the poller fires nothing for them", routineHits.length === n3);
  moveIssue("SS-102", "Verification");
  await poll();
  check("new movement still fires", hits("verification", "SS-102").length === 1);
  rmSync(fresh, { recursive: true, force: true });

  console.log("\n== J. logs ==");
  for (const [name, secret] of Object.entries(SECRETS)) {
    check(`log has no ${name}`, !workerLog.includes(secret));
  }
}

try {
  await main();
} catch (error) {
  failures += 1;
  console.log(`FAIL  unexpected error: ${error?.stack ?? error}`);
  console.log(`--- worker log (tail) ---\n${workerLog.slice(-3000)}`);
} finally {
  await stopWorker();
  fake.close();
  rmSync(persistDir, { recursive: true, force: true });
}
console.log(`\n${checks - failures}/${checks} checks passed`);
process.exit(failures ? 1 : 0);

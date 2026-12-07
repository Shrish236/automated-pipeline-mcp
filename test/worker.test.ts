import { SELF, env } from "cloudflare:test";
import { describe, expect, it } from "vitest";

const SECRET = "test-mcp-secret-0123456789012345678901234567890";
const auth = { authorization: `Bearer ${SECRET}` };

async function rpc(method: string, params: unknown = {}, headers: Record<string, string> = auth) {
  const response = await SELF.fetch("https://worker.test/mcp", {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/json, text/event-stream", ...headers },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
  });
  return { response, body: (await response.json()) as any };
}

const call = (name: string, args: unknown) => rpc("tools/call", { name, arguments: args });

describe("authentication", () => {
  it.each([
    ["no header", {}],
    ["wrong secret", { authorization: "Bearer nope" }],
    ["wrong scheme", { authorization: `Basic ${SECRET}` }],
    ["secret without scheme", { authorization: SECRET }],
  ])("rejects /mcp with %s", async (_n, headers) => {
    const { response } = await rpc("tools/list", {}, headers as Record<string, string>);
    expect(response.status).toBe(401);
    expect(response.headers.get("www-authenticate")).toBe("Bearer");
  });

  it("rejects the baseline endpoint and unknown paths without the secret", async () => {
    expect((await SELF.fetch("https://worker.test/admin/baseline", { method: "POST" })).status).toBe(401);
    expect((await SELF.fetch("https://worker.test/anything")).status).toBe(401);
  });

  it("gives an authorised request to an unknown path a 404", async () => {
    const response = await SELF.fetch("https://worker.test/anything", { headers: auth });
    expect(response.status).toBe(404);
  });
});

describe("/health", () => {
  it("is open and shows nothing but poller state", async () => {
    const response = await SELF.fetch("https://worker.test/health");
    expect(response.status).toBe(200);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).toMatchObject({ status: "ok", dry_run: true, paused: false });
    expect(Object.keys(body).sort()).toEqual(["dry_run", "last_poll_ok_at", "paused", "status"]);
    expect(JSON.stringify(body)).not.toContain(SECRET);
  });
});

describe("MCP", () => {
  it("lists exactly the three tools", async () => {
    const { body } = await rpc("tools/list");
    expect(body.result.tools.map((t: { name: string }) => t.name).sort()).toEqual([
      "fire_routine", "pause_poller", "pipeline_status",
    ]);
  });

  it("offers fire_routine no field that could carry a URL, token or free text", async () => {
    const { body } = await rpc("tools/list");
    const tool = body.result.tools.find((t: { name: string }) => t.name === "fire_routine");
    expect(Object.keys(tool.inputSchema.properties).sort()).toEqual(["stage", "ticket_key"]);
    expect(tool.inputSchema.properties.stage.enum).toEqual(["implement", "code_review", "verification", "merge_check"]);
  });

  it.each(["SS-1\n", "ss-1", "SS-1 and more", "../x", ""])("refuses ticket key %j", async (key) => {
    const { body } = await call("fire_routine", { stage: "implement", ticket_key: key });
    expect(body.result.isError).toBe(true);
    expect(body.result.content[0].text).toMatch(/ticket_key must look like/);
  });

  it("refuses an unknown stage", async () => {
    const { body } = await call("fire_routine", { stage: "deploy", ticket_key: "SS-1" });
    expect(body.result?.isError ?? !!body.error).toBe(true);
  });

  it("pauses and resumes, and reports it in status", async () => {
    const paused = await call("pause_poller", { paused: true });
    expect(JSON.parse(paused.body.result.content[0].text)).toEqual({ paused: true });
    const status = await call("pipeline_status", {});
    expect(JSON.parse(status.body.result.content[0].text)).toMatchObject({ paused: true, dry_run: true });
    await call("pause_poller", { paused: false });
    const health = await SELF.fetch("https://worker.test/health");
    expect(((await health.json()) as { paused: boolean }).paused).toBe(false);
  });

  it("returns no secret from any tool", async () => {
    const status = await call("pipeline_status", {});
    const text = JSON.stringify(status.body);
    for (const secret of [SECRET, env.JIRA_API_TOKEN as string]) expect(text).not.toContain(secret);
  });
});

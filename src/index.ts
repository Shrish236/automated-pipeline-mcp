// Worker entry: /health, the MCP endpoint and the baseline command, all behind the bearer secret
// except /health. The cron trigger runs the poll.

import { isAuthorized } from "./auth";
import { ConfigError, loadAuthSecret } from "./config";
import type { Env } from "./env";
import { handleMcp } from "./mcp";

export { PipelineObject } from "./object";

const json = (body: unknown, status = 200, headers: HeadersInit = {}): Response =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

const pipelineOf = (env: Env) => env.PIPELINE.get(env.PIPELINE.idFromName("main"));

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    const pipeline = pipelineOf(env);

    if (pathname === "/health" && request.method === "GET") {
      const { healthy, body } = await pipeline.health();
      return json(body, healthy ? 200 : 503);
    }

    let secret: string;
    try {
      secret = loadAuthSecret(env);
    } catch (error) {
      return json({ error: error instanceof ConfigError ? error.message : "misconfigured" }, 503);
    }
    if (!(await isAuthorized(request, secret))) {
      return json({ error: "unauthorized" }, 401, { "www-authenticate": "Bearer" });
    }

    if (pathname === "/mcp") return handleMcp(request, pipeline);

    if (pathname === "/admin/baseline" && request.method === "POST") {
      const result = await pipeline.baseline();
      return result.ok ? json(result.value) : json({ error: result.error }, 500);
    }

    return json({ error: "not found" }, 404);
  },

  async scheduled(_controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(pipelineOf(env).poll());
  },
} satisfies ExportedHandler<Env>;

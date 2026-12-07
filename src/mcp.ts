// The MCP tools. None takes a URL, a token or free text that reaches a routine.

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { z } from "zod";
import { STAGES } from "./domain";
import type { PipelineObject, Reply } from "./object";

export type PipelineStub = Pick<DurableObjectStub<PipelineObject>, "fireOnDemand" | "status" | "setPaused">;

const text = (value: unknown) => ({ content: [{ type: "text" as const, text: JSON.stringify(value) }] });
const refusal = (message: string) => ({ isError: true, content: [{ type: "text" as const, text: message }] });

function reply<T>(result: Reply<T>) {
  return result.ok ? text(result.value) : refusal(result.error);
}

export function buildServer(pipeline: PipelineStub): McpServer {
  const server = new McpServer(
    { name: "sitestack-pipeline", version: "0.2.0" },
    {
      instructions:
        "Fire the SiteStack Claude Code routines for a Jira ticket, inspect what the poller sees, and pause or resume automatic firing.",
    },
  );

  server.registerTool(
    "fire_routine",
    {
      description:
        "Fire one routine for one ticket now. ticket_key must look like SS-123. Refused when the ticket does not exist or is excluded from automation (label manual, needs-user or spike, or an Epic). With DRY_RUN on, nothing is sent.",
      inputSchema: { stage: z.enum(STAGES), ticket_key: z.string() },
      annotations: { readOnlyHint: false, destructiveHint: false },
    },
    async ({ stage, ticket_key }) => reply(await pipeline.fireOnDemand(stage, ticket_key)),
  );

  server.registerTool(
    "pipeline_status",
    {
      description: "The tickets the poller sees, what has fired for each, and the last 20 fire records.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async () => reply(await pipeline.status()),
  );

  server.registerTool(
    "pause_poller",
    {
      description: "Stop (true) or resume (false) automatic firing. fire_routine keeps working.",
      inputSchema: { paused: z.boolean() },
      annotations: { readOnlyHint: false, idempotentHint: true },
    },
    async ({ paused }) => {
      const result = await pipeline.setPaused(paused);
      return result.ok ? text({ paused: result.value }) : refusal(result.error);
    },
  );

  return server;
}

/** Stateless Streamable HTTP: a fresh server and transport per request, JSON responses. */
export async function handleMcp(request: Request, pipeline: PipelineStub): Promise<Response> {
  const server = buildServer(pipeline);
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined,
    enableJsonResponse: true,
  });
  await server.connect(transport);
  return transport.handleRequest(request);
}

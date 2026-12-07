"""The MCP tools. None of them takes a URL, a token or free text that reaches a routine."""

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .service import Pipeline, PipelineError

StageName = Literal["implement", "code_review", "verification", "merge_check"]


def build_mcp(pipeline: Pipeline) -> FastMCP:
    mcp = FastMCP(
        "sitestack-pipeline",
        instructions=(
            "Fire the SiteStack Claude Code routines for a Jira ticket, inspect what the poller "
            "sees, and pause or resume automatic firing."
        ),
        stateless_http=True,
        json_response=True,
        # Every request must carry the bearer secret (see auth.py), which a DNS-rebinding page
        # cannot supply, so the Host/Origin allow-list would only block the real public hostname.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    async def fire_routine(stage: StageName, ticket_key: str) -> dict[str, Any]:
        """Fire one routine for one ticket now. ticket_key must look like SS-123.

        Refused when the ticket does not exist or is excluded from automation (label manual,
        needs-user or spike, or an Epic). With DRY_RUN on, nothing is sent.
        """
        try:
            return await pipeline.fire_on_demand(stage, ticket_key)
        except PipelineError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def pipeline_status() -> dict[str, Any]:
        """The tickets the poller sees, what has fired for each, and the last 20 fire records."""
        return pipeline.status()

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
    async def pause_poller(paused: bool) -> dict[str, Any]:
        """Stop (true) or resume (false) automatic firing. fire_routine keeps working."""
        return {"paused": pipeline.set_paused(paused)}

    return mcp

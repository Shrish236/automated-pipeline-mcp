"""Read-only Jira Cloud client: the sprint search, one ticket, and when it entered its status."""

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .domain import JQL, Ticket, is_valid_ticket_key

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
_MAX_PAGES = 20  # hard ceiling so a misbehaving API cannot loop the poller forever


class JiraError(RuntimeError):
    """A Jira call failed. The message carries the status code, never headers or bodies."""


def to_utc(raw: str) -> str:
    """Normalise a Jira timestamp (for example 2026-12-07T10:15:30.123+0530) to UTC ISO form."""
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _ticket(issue: dict[str, Any]) -> Ticket:
    fields = issue["fields"]
    return Ticket(
        key=issue["key"],
        status=fields["status"]["name"],
        issue_type=fields["issuetype"]["name"],
        labels=tuple(fields.get("labels") or ()),
        created=fields["created"],
    )


class JiraClient:
    """The caller owns the httpx client, which carries the base URL and Basic credentials."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response:
        try:
            response = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise JiraError(f"Jira request failed: {type(exc).__name__}") from None
        return response

    async def sprint_tickets(self) -> list[Ticket]:
        tickets: list[Ticket] = []
        token: str | None = None
        for _ in range(_MAX_PAGES):
            params: dict[str, Any] = {
                "jql": JQL,
                "fields": "status,issuetype,labels,created",
                "maxResults": _PAGE_SIZE,
            }
            if token:
                params["nextPageToken"] = token
            response = await self._get("/rest/api/3/search/jql", params)
            if response.status_code != httpx.codes.OK:
                raise JiraError(f"Jira search returned {response.status_code}")
            body = response.json()
            tickets += [_ticket(issue) for issue in body.get("issues", [])]
            token = body.get("nextPageToken")
            if body.get("isLast", True) or not token:
                return tickets
        raise JiraError("Jira search did not finish within the page limit")

    async def get_ticket(self, key: str) -> Ticket | None:
        """The ticket, or None when Jira says it does not exist. The key is checked first."""
        if not is_valid_ticket_key(key):
            raise ValueError("invalid ticket key")
        response = await self._get(
            f"/rest/api/3/issue/{key}", {"fields": "status,issuetype,labels,created"}
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        if response.status_code != httpx.codes.OK:
            raise JiraError(f"Jira issue lookup returned {response.status_code}")
        return _ticket(response.json())

    async def status_entered_at(self, ticket: Ticket) -> str:
        """When the ticket entered its current status: its newest status change, in UTC.

        A ticket created straight into this status has no status change, so its creation time
        is used.
        """
        newest: str | None = None
        start = 0
        for _ in range(_MAX_PAGES):
            response = await self._get(
                f"/rest/api/3/issue/{ticket.key}/changelog",
                {"startAt": start, "maxResults": _PAGE_SIZE},
            )
            if response.status_code != httpx.codes.OK:
                raise JiraError(f"Jira changelog returned {response.status_code}")
            body = response.json()
            for history in body.get("values", []):
                if any(item.get("field") == "status" for item in history.get("items", [])):
                    moment = to_utc(history["created"])
                    if newest is None or moment > newest:
                        newest = moment
            start += len(body.get("values", []))
            if body.get("isLast", True) or not body.get("values"):
                return newest or to_utc(ticket.created)
        raise JiraError("Jira changelog did not finish within the page limit")

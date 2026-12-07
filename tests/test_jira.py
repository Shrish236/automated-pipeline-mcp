"""Jira response shapes, taken from a real changelog of the SS project (values shortened)."""

import httpx
import pytest

from sitestack_pipeline.domain import Ticket
from sitestack_pipeline.jira import JiraClient, to_utc

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-07T22:04+0530", "2026-12-07T16:34:00.000Z"),  # no seconds, as in a real changelog
        ("2026-12-07T22:04:18.123+0530", "2026-12-07T16:34:18.123Z"),
        ("2026-12-07T22:04:18+05:30", "2026-12-07T16:34:18.000Z"),
        ("2026-12-03T00:35:29.913+0530", "2026-12-02T19:05:29.913Z"),
        ("2026-12-07T16:34:00.000Z", "2026-12-07T16:34:00.000Z"),
    ],
)
def test_jira_timestamps_normalise_to_utc(raw: str, expected: str) -> None:
    assert to_utc(raw) == expected


REAL_CHANGELOG = {
    "startAt": 0,
    "maxResults": 20,
    "total": 4,
    "isLast": True,
    "values": [
        {"created": "2026-12-03T01:11+0530", "items": [{"field": "Link", "toString": "blocks"}]},
        {
            "created": "2026-12-07T02:51+0530",
            "items": [{"field": "issuetype", "toString": "Story"}],
        },
        {
            "created": "2026-12-07T22:04+0530",
            "items": [
                {
                    "field": "status",
                    "from": "10000",
                    "fromString": "Backlog",
                    "to": "3",
                    "toString": "In Progress",
                }
            ],
        },
        {
            "created": "2026-12-07T22:04+0530",
            "items": [{"field": "Sprint", "fieldId": "customfield_10020", "toString": "Sprint 1"}],
        },
    ],
}


def client(payload: dict[str, object]) -> JiraClient:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    return JiraClient(httpx.AsyncClient(base_url="https://jira.test", transport=transport))


TICKET = Ticket("SS-109", "In Progress", "Story", (), "2026-12-03T00:35:29.913+0530")


async def test_entry_time_comes_from_the_status_item_not_from_other_edits() -> None:
    assert await client(REAL_CHANGELOG).status_entered_at(TICKET) == "2026-12-07T16:34:00.000Z"


async def test_a_ticket_with_no_status_change_uses_its_creation_time() -> None:
    changelog = {"values": [REAL_CHANGELOG["values"][0]], "isLast": True}  # type: ignore[index]
    assert await client(changelog).status_entered_at(TICKET) == "2026-12-02T19:05:29.913Z"


async def test_the_newest_status_change_wins_whatever_the_order() -> None:
    older = {"created": "2026-12-01T10:00+0000", "items": [{"field": "status", "toString": "x"}]}
    newer = {"created": "2026-12-05T10:00+0000", "items": [{"field": "status", "toString": "y"}]}
    changelog = {"values": [newer, older], "isLast": True}
    assert await client(changelog).status_entered_at(TICKET) == "2026-12-05T10:00:00.000Z"

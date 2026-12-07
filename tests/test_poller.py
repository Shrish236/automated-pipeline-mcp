import dataclasses
import io
import json
import logging
from collections.abc import Callable

import httpx
import pytest

from conftest import JIRA_TOKEN, MCP_SECRET, ROUTINE_TOKEN
from fakes import FakeJira, FakeRoutines
from sitestack_pipeline import store
from sitestack_pipeline.domain import JQL
from sitestack_pipeline.logging_setup import JsonFormatter
from sitestack_pipeline.service import Pipeline

pytestmark = pytest.mark.anyio
MakePipeline = Callable[..., Pipeline]


async def test_fires_the_routine_for_each_status_with_only_the_key(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    jira.add("SS-2", "Code Review")
    jira.add("SS-3", "Verification")
    jira.add("SS-4", "Ready For Merge")
    fired = await make_pipeline().poll_once()

    assert fired == ["SS-1:implement", "SS-2:code_review", "SS-3:verification"]  # cap of 3
    assert routines.bodies() == [{"text": "SS-1"}, {"text": "SS-2"}, {"text": "SS-3"}]
    assert [u.split("/")[3] for u in routines.urls()] == [
        "implement",
        "code_review",
        "verification",
    ]
    first = routines.requests[0]
    assert first.headers["authorization"] == f"Bearer {ROUTINE_TOKEN}"
    assert first.headers["anthropic-beta"] == "experimental-cc-routine-2026-04-01"
    assert jira.searches == [JQL]


async def test_merge_check_routine_is_used_for_ready_for_merge(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-4", "Ready For Merge")
    await make_pipeline().poll_once()
    assert routines.urls() == ["https://routines.test/merge_check/fire"]


@pytest.mark.parametrize(
    ("labels", "issue_type"),
    [
        (("manual",), "Story"),
        (("Manual",), "Story"),
        (("MANUAL", "x"), "Task"),
        (("spike",), "Story"),
        (("needs-user",), "Story"),
        ((), "Epic"),
        ((), "Analysis & design"),
    ],
)
async def test_skipped_tickets_never_fire(
    make_pipeline: MakePipeline,
    jira: FakeJira,
    routines: FakeRoutines,
    labels: tuple[str, ...],
    issue_type: str,
) -> None:
    jira.add("SS-5", "In Progress", labels=labels, issue_type=issue_type)
    pipeline = make_pipeline()
    assert await pipeline.poll_once() == []
    assert routines.requests == []
    assert "skipped" in pipeline.status()["tickets"][0]


async def test_a_ticket_fires_once_per_entry_into_a_status(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    issue = jira.add("SS-1", "In Progress")
    pipeline = make_pipeline()
    await pipeline.poll_once()
    await pipeline.poll_once()
    await pipeline.poll_once()
    assert len(routines.requests) == 1

    issue.status = "Code Review"
    issue.status_changes.append("2026-12-03T10:00:00.000+0000")
    await pipeline.poll_once()
    assert len(routines.requests) == 2

    # Sent back to In Progress: a new entry, so it fires again.
    issue.status = "In Progress"
    issue.status_changes.append("2026-12-04T10:00:00.000+0000")
    await pipeline.poll_once()
    await pipeline.poll_once()
    assert routines.urls()[-1].endswith("/implement/fire")
    assert len(routines.requests) == 3


async def test_entered_at_is_the_newest_status_change_in_utc(
    make_pipeline: MakePipeline, jira: FakeJira
) -> None:
    jira.add(
        "SS-1",
        "In Progress",
        status_changes=["2026-12-02T10:00:00.000+0000", "2026-12-04T10:00:00.000+0530"],
    )
    pipeline = make_pipeline()
    await pipeline.poll_once()
    assert pipeline.status()["tickets"][0]["entered_at"] == "2026-12-04T04:30:00.000Z"


async def test_ticket_created_in_its_status_uses_the_creation_time(
    make_pipeline: MakePipeline, jira: FakeJira
) -> None:
    jira.add("SS-1", "In Progress", status_changes=[])
    pipeline = make_pipeline()
    await pipeline.poll_once()
    assert pipeline.status()["tickets"][0]["entered_at"] == "2026-12-01T09:00:00.000Z"


async def test_at_most_three_fires_per_poll_and_one_per_ticket(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    for number in range(1, 8):
        jira.add(f"SS-{number}", "In Progress")
    pipeline = make_pipeline()
    first = await pipeline.poll_once()
    second = await pipeline.poll_once()
    third = await pipeline.poll_once()
    fourth = await pipeline.poll_once()

    assert [len(first), len(second), len(third), len(fourth)] == [3, 3, 1, 0]
    keys = [body["text"] for body in routines.bodies()]  # type: ignore[index]
    assert sorted(keys) == [f"SS-{n}" for n in range(1, 8)]
    assert len(set(keys)) == len(keys)


async def test_a_failed_fire_is_retried_twice_then_dropped(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    routines.script = [500, 429, 502, 200]
    pipeline = make_pipeline()
    for _ in range(5):
        await pipeline.poll_once()
    assert len(routines.requests) == 3  # the first try and two retries, never a fourth
    failures = pipeline.status()["recent_failures"]
    assert [f["http_status"] for f in failures] == [502, 429, 500]


async def test_a_retry_that_succeeds_stops_retrying(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    routines.script = [500, 200]
    pipeline = make_pipeline()
    for _ in range(4):
        await pipeline.poll_once()
    assert len(routines.requests) == 2


async def test_a_timeout_is_recorded_as_unknown_and_never_retried(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    routines.script = [httpx.ReadTimeout("slow")]
    pipeline = make_pipeline()
    for _ in range(3):
        await pipeline.poll_once()
    assert len(routines.requests) == 1
    assert pipeline.status()["recent_failures"][0]["outcome"] == store.UNKNOWN


async def test_a_connection_failure_is_retried(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    routines.script = [httpx.ConnectError("down"), 200]
    pipeline = make_pipeline()
    await pipeline.poll_once()
    await pipeline.poll_once()
    assert len(routines.requests) == 2


async def test_a_crash_between_request_and_record_does_not_fire_again(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    pipeline = make_pipeline()
    entered_at = "2026-12-02T10:00:00.000Z"
    pipeline.store.record("SS-1", "In Progress", entered_at, "implement", "poller", store.PENDING)
    assert pipeline.store.recover_pending() == 1
    await pipeline.poll_once()
    assert routines.requests == []


async def test_dry_run_sends_nothing_and_does_not_block_the_real_fire(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    dry = make_pipeline(dry_run=True)
    assert await dry.poll_once() == ["SS-1:implement"]
    assert await dry.poll_once() == []  # not logged again
    assert routines.requests == []
    assert dry.status()["recent_fires"][0]["outcome"] == store.DRY_RUN

    live = dataclasses.replace(dry.settings, dry_run=False)
    pipeline = make_pipeline(settings=live)  # same database file, DRY_RUN now off
    assert await pipeline.poll_once() == ["SS-1:implement"]
    assert len(routines.requests) == 1


async def test_paused_poller_fires_nothing_but_still_reports(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    pipeline = make_pipeline()
    pipeline.set_paused(True)
    assert await pipeline.poll_once() == []
    assert routines.requests == []
    assert pipeline.status()["tickets"][0]["current_entry"] == "not_fired"
    pipeline.set_paused(False)
    assert await pipeline.poll_once() == ["SS-1:implement"]


async def test_pause_survives_a_restart(make_pipeline: MakePipeline) -> None:
    first = make_pipeline()
    first.set_paused(True)
    assert make_pipeline().store.is_paused()


async def test_baseline_records_in_flight_tickets_without_firing(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    jira.add("SS-2", "Code Review", labels=("manual",))
    pipeline = make_pipeline()
    assert await pipeline.baseline() == 1
    assert await pipeline.poll_once() == []
    assert routines.requests == []


async def test_a_jira_outage_fires_nothing_and_is_reported(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    jira.down = True
    pipeline = make_pipeline()
    assert await pipeline.poll_once() == []
    assert routines.requests == []
    assert pipeline.status()["last_poll_error"]


async def test_status_reports_each_ticket_and_stage(
    make_pipeline: MakePipeline, jira: FakeJira
) -> None:
    jira.add("SS-1", "In Progress")
    jira.add("SS-2", "Code Review", labels=("manual",))
    pipeline = make_pipeline()
    await pipeline.poll_once()
    report = pipeline.status()
    by_key = {t["key"]: t for t in report["tickets"]}
    assert by_key["SS-1"]["current_entry"] == store.OK
    assert by_key["SS-1"]["fired_stages"]["implement"] is True
    assert by_key["SS-1"]["fired_stages"]["code_review"] is False
    assert by_key["SS-2"]["skipped"] == "label:manual"
    assert len(report["recent_fires"]) == 1


async def test_no_secret_reaches_the_logs_or_the_status(
    make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
) -> None:
    jira.add("SS-1", "In Progress")
    jira.add("SS-2", "Code Review")
    routines.script = [500]
    pipeline = make_pipeline()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(pipeline.settings.secrets))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        await pipeline.poll_once()
        logging.getLogger("test").error("leak %s", ROUTINE_TOKEN)  # the filter is the last defence
    finally:
        root.removeHandler(handler)
    output = stream.getvalue() + json.dumps(pipeline.status())
    for secret in (JIRA_TOKEN, ROUTINE_TOKEN, MCP_SECRET, "routines.test"):
        assert secret not in output

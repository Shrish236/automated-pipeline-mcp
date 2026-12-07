"""The pipeline core. The poller and the MCP tools both fire through here, so they share one
record and one lock and can never fire the same entry twice."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from . import store
from .config import Settings
from .domain import Stage, Ticket, is_valid_ticket_key, skip_reason, stage_for_status
from .jira import JiraClient, JiraError
from .routines import RoutineClient

logger = logging.getLogger(__name__)

NOT_FIRED = "not_fired"


class PipelineError(Exception):
    """A request that cannot proceed. The message is safe to show to an MCP client."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key_number(ticket: Ticket) -> int:
    return int(ticket.key.split("-")[1])


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        records: store.Store,
        jira: JiraClient,
        routines: RoutineClient,
    ) -> None:
        self.settings = settings
        self.store = records
        self._jira = jira
        self._routines = routines
        self.http_clients: tuple[httpx.AsyncClient, ...] = ()
        self._lock = asyncio.Lock()
        self._seen: list[dict[str, Any]] = []
        self.last_poll_at: str | None = None
        self.last_ok_at: str | None = None
        self.last_error: str | None = None

    # ---- firing -------------------------------------------------------------------------

    def _settled(self, ticket: Ticket, stage: Stage, entered_at: str) -> bool:
        return self.store.is_settled(
            ticket.key,
            ticket.status,
            entered_at,
            stage.value,
            dry_run=self.settings.dry_run,
            max_attempts=self.settings.max_attempts,
        )

    async def _fire_locked(
        self, stage: Stage, ticket: Ticket, entered_at: str, source: str
    ) -> dict[str, Any]:
        """Fire one routine and record it. The caller holds the lock."""
        entry = (ticket.key, ticket.status, entered_at, stage.value, source)
        context: dict[str, Any] = {"ticket": ticket.key, "stage": stage.value, "source": source}
        if self.settings.dry_run:
            self.store.record(*entry, store.DRY_RUN)
            logger.info("dry run: would fire routine", extra=context)
            return {"outcome": store.DRY_RUN, "http_status": None}

        # Written before the request: a crash after the POST must not lead to a second fire.
        fire_id = self.store.record(*entry, store.PENDING)
        try:
            result = await self._routines.fire(stage, ticket.key)
        except BaseException:
            self.store.finish(fire_id, store.UNKNOWN, None)  # cancelled mid-request
            raise
        self.store.finish(fire_id, result.outcome, result.http_status)
        context |= {"outcome": result.outcome, "http_status": result.http_status}
        if result.outcome == store.OK:
            logger.info("fired routine", extra=context)
        elif result.outcome == store.UNKNOWN:
            logger.error("routine fire outcome unknown, not retrying", extra=context)
        else:
            failed = self.store.failed_attempts(ticket.key, ticket.status, entered_at, stage.value)
            if failed >= self.settings.max_attempts:
                logger.error("routine fire failed, giving up", extra=context | {"attempts": failed})
            else:
                logger.warning(
                    "routine fire failed, will retry", extra=context | {"attempts": failed}
                )
        return {"outcome": result.outcome, "http_status": result.http_status}

    async def fire_on_demand(self, stage_name: str, key: str) -> dict[str, Any]:
        """The MCP path. Only a known stage and a well-formed key reach Jira or a routine."""
        try:
            stage = Stage(stage_name)
        except ValueError:
            raise PipelineError(
                "stage must be one of: " + ", ".join(s.value for s in Stage)
            ) from None
        if not is_valid_ticket_key(key):
            raise PipelineError("ticket_key must look like SS-123")
        try:
            ticket = await self._jira.get_ticket(key)
            if ticket is None:
                raise PipelineError(f"{key} does not exist")
            reason = skip_reason(ticket, self.settings.skip_labels, self.settings.skip_types)
            if reason:
                raise PipelineError(f"{key} is excluded from automation ({reason})")
            entered_at = await self._jira.status_entered_at(ticket)
        except JiraError:
            raise PipelineError("Jira is not reachable right now") from None
        async with self._lock:
            result = await self._fire_locked(stage, ticket, entered_at, "mcp")
        return {"ticket": key, "stage": stage.value, "status": ticket.status, **result}

    # ---- polling ------------------------------------------------------------------------

    async def poll_once(self) -> list[str]:
        """One poll. Returns "KEY:stage" for each routine fired (or that a dry run would fire)."""
        self.last_poll_at = _now()
        try:
            tickets = await self._jira.sprint_tickets()
        except JiraError as exc:
            self.last_error = str(exc)
            logger.error("poll failed", extra={"error": self.last_error})
            return []

        budget = self.settings.max_fires_per_poll
        fired: list[str] = []
        seen: list[dict[str, Any]] = []
        for ticket in sorted(tickets, key=_key_number):
            view: dict[str, Any] = {"key": ticket.key, "status": ticket.status}
            stage = stage_for_status(ticket.status)
            reason = skip_reason(ticket, self.settings.skip_labels, self.settings.skip_types)
            if reason or stage is None:
                seen.append(view | {"skipped": reason or "status has no routine"})
                continue
            try:
                entered_at = await self._jira.status_entered_at(ticket)
            except JiraError as exc:
                logger.error("changelog failed", extra={"ticket": ticket.key, "error": str(exc)})
                seen.append(view | {"stage": stage.value, "error": "changelog unavailable"})
                continue

            async with self._lock:
                # Checked under the lock so an MCP fire between check and fire cannot be doubled.
                if (
                    budget > 0
                    and not self.store.is_paused()
                    and not self._settled(ticket, stage, entered_at)
                ):
                    await self._fire_locked(stage, ticket, entered_at, "poller")
                    budget -= 1
                    fired.append(f"{ticket.key}:{stage.value}")
            outcome = self.store.entry_outcome(ticket.key, ticket.status, entered_at, stage.value)
            history = self.store.fired_routines(ticket.key)
            seen.append(
                view
                | {
                    "stage": stage.value,
                    "entered_at": entered_at,
                    "current_entry": outcome or NOT_FIRED,
                    "fired_stages": {s.value: s.value in history for s in Stage},
                }
            )

        self._seen = seen
        self.last_ok_at = _now()
        self.last_error = None
        logger.info(
            "poll finished",
            extra={"tickets": len(tickets), "fired": len(fired), "paused": self.store.is_paused()},
        )
        return fired

    async def run_poller(self) -> None:
        """Poll forever. A crash in one poll is logged and the next poll still happens."""
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception("poll crashed")
            await asyncio.sleep(self.settings.poll_interval_seconds)

    async def baseline(self) -> int:
        """Record every ticket now in flight as already handled, without firing anything.

        Run once before DRY_RUN is switched off, so tickets the old Jira automation already
        started are not fired a second time.
        """
        count = 0
        for ticket in await self._jira.sprint_tickets():
            stage = stage_for_status(ticket.status)
            if stage is None or skip_reason(
                ticket, self.settings.skip_labels, self.settings.skip_types
            ):
                continue
            entered_at = await self._jira.status_entered_at(ticket)
            if not self.store.is_settled(
                ticket.key,
                ticket.status,
                entered_at,
                stage.value,
                dry_run=False,
                max_attempts=self.settings.max_attempts,
            ):
                self.store.record(
                    ticket.key, ticket.status, entered_at, stage.value, "baseline", store.BASELINE
                )
                count += 1
        return count

    # ---- status -------------------------------------------------------------------------

    def set_paused(self, paused: bool) -> bool:
        self.store.set_paused(paused)
        logger.info("poller paused" if paused else "poller resumed")
        return paused

    def status(self) -> dict[str, Any]:
        def rows(records: list[store.FireRecord]) -> list[dict[str, Any]]:
            return [r.__dict__ for r in records]

        return {
            "dry_run": self.settings.dry_run,
            "paused": self.store.is_paused(),
            "last_poll_at": self.last_poll_at,
            "last_poll_ok_at": self.last_ok_at,
            "last_poll_error": self.last_error,
            "tickets": self._seen,
            "recent_fires": rows(self.store.recent(20)),
            "recent_failures": rows(self.store.recent_failures(20)),
        }

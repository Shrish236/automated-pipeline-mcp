"""Fires one Claude Code routine. The request body is the ticket key and nothing else."""

import logging
from dataclasses import dataclass

import httpx

from . import store
from .config import Routine
from .domain import Stage, is_valid_ticket_key

logger = logging.getLogger(__name__)

# Required by the routine fire endpoint (research preview).
_HEADERS = {
    "anthropic-beta": "experimental-cc-routine-2026-04-01",
    "anthropic-version": "2023-06-01",
    "Content-Type": "application/json",
}


@dataclass(frozen=True)
class FireResult:
    outcome: str
    http_status: int | None


class RoutineClient:
    def __init__(self, client: httpx.AsyncClient, routines: dict[Stage, Routine]) -> None:
        self._client = client
        self._routines = routines

    async def fire(self, stage: Stage, key: str) -> FireResult:
        """POST the key to the stage's routine.

        The endpoint has no idempotency key, so a request that may have reached it (a timeout, a
        dropped connection) is reported as unknown and is never retried. Only an HTTP error
        response, or a failure to connect at all, is reported as failed and may be retried.
        """
        if not is_valid_ticket_key(key):
            raise ValueError("invalid ticket key")
        routine = self._routines[stage]
        try:
            response = await self._client.post(
                routine.url,
                json={"text": key},
                headers={**_HEADERS, "Authorization": f"Bearer {routine.token}"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return FireResult(store.FAILED, None)  # nothing was sent
        except httpx.HTTPError:
            return FireResult(store.UNKNOWN, None)  # may have been sent
        outcome = store.OK if response.is_success else store.FAILED
        return FireResult(outcome, response.status_code)

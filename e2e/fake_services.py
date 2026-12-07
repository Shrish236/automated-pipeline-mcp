"""A fake Jira and fake routine endpoints, served over HTTPS on localhost for the e2e run.

Nothing here talks to the internet. The fake routines are the only "routines" the pipeline can
reach during the e2e run, so no real routine can fire.
"""

import base64
import json
import threading
from dataclasses import dataclass, field

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from sitestack_pipeline.domain import JQL

OPEN_STATUSES = ("In Progress", "Code Review", "Verification", "Ready For Merge")


@dataclass
class Issue:
    key: str
    status: str
    issue_type: str = "Story"
    labels: tuple[str, ...] = ()
    created: str = "2026-12-01T09:00:00.000+0000"
    changes: list[tuple[str, str]] = field(default_factory=list)  # (created, to_status)


@dataclass
class RoutineHit:
    stage: str
    body: object
    authorized: bool
    has_beta_header: bool


class FakeWorld:
    """State shared by the fake Jira and the fake routines, and handles to change it."""

    def __init__(self, jira_email: str, jira_token: str, routine_tokens: dict[str, str]) -> None:
        self._basic = "Basic " + base64.b64encode(f"{jira_email}:{jira_token}".encode()).decode()
        self._routine_tokens = routine_tokens
        self._lock = threading.Lock()
        self._clock_minutes = 0
        self.issues: dict[str, Issue] = {}
        self.hits: list[RoutineHit] = []
        self.jira_auth_failures = 0
        self.jql_seen: set[str] = set()
        self.routine_failures: dict[str, list[int]] = {}  # ticket key -> statuses to return

    def stamp(self) -> str:
        """A strictly increasing timestamp, so two moves never share an entry time."""
        with self._lock:
            self._clock_minutes += 1
            minute = self._clock_minutes
        return f"2026-12-02T{minute // 60:02d}:{minute % 60:02d}:00.000+0000"

    def add(self, key: str, status: str, **kwargs: object) -> None:
        issue = Issue(key=key, status=status, **kwargs)  # type: ignore[arg-type]
        issue.changes.append((self.stamp(), status))
        self.issues[key] = issue

    def move(self, key: str, status: str) -> None:
        issue = self.issues[key]
        issue.status = status
        issue.changes.append((self.stamp(), status))

    def fires(self, stage: str | None = None, key: str | None = None) -> list[RoutineHit]:
        return [
            h
            for h in list(self.hits)
            if (stage is None or h.stage == stage)
            and (key is None or (isinstance(h.body, dict) and h.body.get("text") == key))
        ]

    # ---- HTTP handlers ------------------------------------------------------------------

    def _jira_ok(self, request: Request) -> bool:
        if request.headers.get("authorization") != self._basic:
            self.jira_auth_failures += 1
            return False
        return True

    @staticmethod
    def _view(issue: Issue) -> dict[str, object]:
        return {
            "key": issue.key,
            "fields": {
                "status": {"name": issue.status},
                "issuetype": {"name": issue.issue_type},
                "labels": list(issue.labels),
                "created": issue.created,
            },
        }

    async def search(self, request: Request) -> Response:
        if not self._jira_ok(request):
            return Response(status_code=401)
        self.jql_seen.add(request.query_params.get("jql", ""))
        hits = [self._view(i) for i in self.issues.values() if i.status in OPEN_STATUSES]
        return JSONResponse({"issues": hits, "isLast": True})

    async def issue(self, request: Request) -> Response:
        if not self._jira_ok(request):
            return Response(status_code=401)
        found = self.issues.get(request.path_params["key"])
        return JSONResponse(self._view(found)) if found else Response(status_code=404)

    async def changelog(self, request: Request) -> Response:
        if not self._jira_ok(request):
            return Response(status_code=401)
        found = self.issues.get(request.path_params["key"])
        if not found:
            return Response(status_code=404)
        values = [
            {"created": at, "items": [{"field": "status", "toString": to}]}
            for at, to in found.changes
        ]
        values.append({"created": "2030-01-01T00:00:00.000+0000", "items": [{"field": "labels"}]})
        return JSONResponse({"values": values, "isLast": True})

    async def routine(self, request: Request) -> Response:
        stage = request.path_params["stage"]
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        authorized = request.headers.get("authorization") == f"Bearer {self._routine_tokens[stage]}"
        self.hits.append(RoutineHit(stage, body, authorized, "anthropic-beta" in request.headers))
        key = body.get("text") if isinstance(body, dict) else None
        queue = self.routine_failures.get(str(key))
        return Response(status_code=queue[0] if queue else 200)

    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/rest/api/3/search/jql", self.search),
                Route("/rest/api/3/issue/{key}/changelog", self.changelog),
                Route("/rest/api/3/issue/{key}", self.issue),
                Route("/routines/{stage}/fire", self.routine, methods=["POST"]),
            ]
        )


class HttpsServer:
    """Runs the fake app on a background thread with the throwaway certificate."""

    def __init__(self, app: Starlette, port: int, cert: str, key: str) -> None:
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            ssl_certfile=cert,
            ssl_keyfile=key,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        for _ in range(100):
            if self._server.started:
                return
            threading.Event().wait(0.05)
        raise RuntimeError("fake services did not start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


# Expected JQL, asserted against what the pipeline really sends.
EXPECTED_JQL = JQL

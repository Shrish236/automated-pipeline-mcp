"""In-memory stand-ins for Jira and the routine endpoints, served through httpx.MockTransport."""

import json
from dataclasses import dataclass, field

import httpx

STATUSES = ("In Progress", "Code Review", "Verification", "Ready For Merge")


@dataclass
class FakeIssue:
    key: str
    status: str
    issue_type: str = "Story"
    labels: tuple[str, ...] = ()
    created: str = "2026-12-01T09:00:00.000+0000"
    status_changes: list[str] = field(default_factory=lambda: ["2026-12-02T10:00:00.000+0000"])


class FakeJira:
    def __init__(self) -> None:
        self.issues: dict[str, FakeIssue] = {}
        self.searches: list[str] = []
        self.down = False

    def add(self, key: str, status: str = "In Progress", **kwargs: object) -> FakeIssue:
        issue = FakeIssue(key=key, status=status, **kwargs)  # type: ignore[arg-type]
        self.issues[key] = issue
        return issue

    def _fields(self, issue: FakeIssue) -> dict[str, object]:
        return {
            "key": issue.key,
            "fields": {
                "status": {"name": issue.status},
                "issuetype": {"name": issue.issue_type},
                "labels": list(issue.labels),
                "created": issue.created,
            },
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        path = request.url.path
        if path == "/rest/api/3/search/jql":
            self.searches.append(request.url.params["jql"])
            hits = [self._fields(i) for i in self.issues.values() if i.status in STATUSES]
            return httpx.Response(200, json={"issues": hits, "isLast": True})
        parts = path.split("/")
        issue = self.issues.get(parts[5]) if len(parts) > 5 else None
        if issue is None:
            return httpx.Response(404)
        if path.endswith("/changelog"):
            values = [
                {"created": ts, "items": [{"field": "status", "toString": issue.status}]}
                for ts in issue.status_changes
            ]
            # A later non-status edit must not count as entering the status.
            values.append(
                {"created": "2026-12-06T00:00:00.000+0000", "items": [{"field": "labels"}]}
            )
            return httpx.Response(200, json={"values": values, "isLast": True})
        return httpx.Response(200, json=self._fields(issue))


class FakeRoutines:
    """Records every request. `script` holds one result per request: a status or an exception."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.script: list[int | Exception] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self.script.pop(0) if self.script else 200
        if isinstance(result, Exception):
            raise result
        return httpx.Response(result)

    def bodies(self) -> list[object]:
        return [json.loads(r.content) for r in self.requests]

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

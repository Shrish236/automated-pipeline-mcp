from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from fakes import FakeJira, FakeRoutines
from sitestack_pipeline.app import build_pipeline
from sitestack_pipeline.config import Settings, load_settings
from sitestack_pipeline.service import Pipeline

JIRA_TOKEN = "jira-token-SECRET-1234"
ROUTINE_TOKEN = "routine-token-SECRET-5678"
MCP_SECRET = "m" * 40


def env(db_path: str, *, dry_run: bool) -> dict[str, str]:
    values = {
        "JIRA_EMAIL": "agent@example.test",
        "JIRA_API_TOKEN": JIRA_TOKEN,
        "MCP_AUTH_SECRET": MCP_SECRET,
        "DRY_RUN": "true" if dry_run else "false",
        "PIPELINE_DB_PATH": db_path,
    }
    for stage in ("IMPLEMENT", "CODE_REVIEW", "VERIFICATION", "MERGE_CHECK"):
        values[f"ROUTINE_{stage}_URL"] = f"https://routines.test/{stage.lower()}/fire"
        values[f"ROUTINE_{stage}_TOKEN"] = ROUTINE_TOKEN
    return values


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may reach a real Jira or a real routine."""

    async def refuse(*_: object, **__: object) -> httpx.Response:
        raise AssertionError("a test tried to use the real network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def jira() -> FakeJira:
    return FakeJira()


@pytest.fixture
def routines() -> FakeRoutines:
    return FakeRoutines()


@pytest.fixture
def make_pipeline(
    tmp_path: Path, jira: FakeJira, routines: FakeRoutines
) -> Callable[..., Pipeline]:
    def make(*, dry_run: bool = False, settings: Settings | None = None) -> Pipeline:
        settings = settings or load_settings(
            env(str(tmp_path / "pipeline.sqlite3"), dry_run=dry_run)
        )
        return build_pipeline(
            settings,
            httpx.AsyncClient(
                base_url=settings.jira_base_url, transport=httpx.MockTransport(jira.handler)
            ),
            httpx.AsyncClient(transport=httpx.MockTransport(routines.handler)),
        )

    return make

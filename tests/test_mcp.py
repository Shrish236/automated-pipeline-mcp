import json
from collections.abc import Callable, Iterator

import pytest
from starlette.testclient import TestClient

from conftest import MCP_SECRET
from fakes import FakeJira, FakeRoutines
from sitestack_pipeline.app import create_app
from sitestack_pipeline.service import Pipeline, PipelineError

MakePipeline = Callable[..., Pipeline]
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.mark.anyio
class TestFireOnDemand:
    @pytest.mark.parametrize(
        "key", ["ss-1", "SS-", "SS-1\n", "SS-1 extra words", "../SS-1", "OTHER-1", "SS-1/changelog"]
    )
    async def test_bad_keys_are_refused_before_any_call(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines, key: str
    ) -> None:
        pipeline = make_pipeline()
        with pytest.raises(PipelineError, match="SS-123"):
            await pipeline.fire_on_demand("implement", key)
        assert routines.requests == []
        assert jira.searches == []

    async def test_unknown_stage_is_refused(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1")
        with pytest.raises(PipelineError, match="stage"):
            await make_pipeline().fire_on_demand("deploy", "SS-1")
        assert routines.requests == []

    async def test_missing_ticket_is_refused(
        self, make_pipeline: MakePipeline, routines: FakeRoutines
    ) -> None:
        with pytest.raises(PipelineError, match="does not exist"):
            await make_pipeline().fire_on_demand("implement", "SS-999")
        assert routines.requests == []

    @pytest.mark.parametrize("label", ["manual", "MANUAL", "Manual"])
    async def test_manual_ticket_is_refused(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines, label: str
    ) -> None:
        jira.add("SS-1", labels=(label,))
        with pytest.raises(PipelineError, match="excluded"):
            await make_pipeline().fire_on_demand("implement", "SS-1")
        assert routines.requests == []

    async def test_fires_records_and_returns_the_http_status(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1", "Code Review")
        pipeline = make_pipeline()
        result = await pipeline.fire_on_demand("code_review", "SS-1")
        assert result["http_status"] == 200
        assert routines.bodies() == [{"text": "SS-1"}]
        assert pipeline.status()["recent_fires"][0]["source"] == "mcp"

    async def test_an_on_demand_fire_stops_the_poller_firing_the_same_entry(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1", "In Progress")
        pipeline = make_pipeline()
        await pipeline.fire_on_demand("implement", "SS-1")
        assert await pipeline.poll_once() == []
        assert len(routines.requests) == 1

    async def test_an_on_demand_fire_for_another_stage_does_not_block_the_poller(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1", "In Progress")
        pipeline = make_pipeline()
        await pipeline.fire_on_demand("verification", "SS-1")
        assert await pipeline.poll_once() == ["SS-1:implement"]
        assert [u.split("/")[3] for u in routines.urls()] == ["verification", "implement"]

    async def test_works_while_the_poller_is_paused(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1")
        pipeline = make_pipeline()
        pipeline.set_paused(True)
        await pipeline.fire_on_demand("implement", "SS-1")
        assert len(routines.requests) == 1

    async def test_dry_run_sends_nothing(
        self, make_pipeline: MakePipeline, jira: FakeJira, routines: FakeRoutines
    ) -> None:
        jira.add("SS-1")
        result = await make_pipeline(dry_run=True).fire_on_demand("implement", "SS-1")
        assert result["outcome"] == "dry_run"
        assert routines.requests == []

    async def test_jira_outage_is_reported_without_details(
        self, make_pipeline: MakePipeline, jira: FakeJira
    ) -> None:
        jira.down = True
        with pytest.raises(PipelineError, match="not reachable") as caught:
            await make_pipeline().fire_on_demand("implement", "SS-1")
        assert "503" not in str(caught.value)


@pytest.fixture
def client(make_pipeline: MakePipeline, jira: FakeJira) -> Iterator[TestClient]:
    jira.add("SS-1", "In Progress")
    jira.add("SS-2", "In Progress", labels=("manual",))
    with TestClient(create_app(make_pipeline(), run_poller=False)) as test_client:
        yield test_client


def rpc(method: str, params: dict[str, object] | None = None) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def authed() -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {MCP_SECRET}"}


class TestHttpAuth:
    def test_health_needs_no_credentials(self, client: TestClient) -> None:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["dry_run"] is False

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": "Bearer wrong"},
            {"Authorization": f"Basic {MCP_SECRET}"},
            {"Authorization": MCP_SECRET},
            {"Authorization": "Bearer "},
            {"Authorization": f"Bearer {MCP_SECRET}x"},
        ],
    )
    def test_mcp_rejects_missing_or_wrong_secret(
        self, client: TestClient, headers: dict[str, str]
    ) -> None:
        response = client.post("/mcp", json=rpc("tools/list"), headers={**MCP_HEADERS, **headers})
        assert response.status_code == 401

    def test_other_paths_need_the_secret_too(self, client: TestClient) -> None:
        assert client.get("/anything").status_code == 401

    def test_exactly_three_tools_are_offered(self, client: TestClient) -> None:
        response = client.post("/mcp", json=rpc("tools/list"), headers=authed())
        assert response.status_code == 200
        tools = {t["name"]: t for t in response.json()["result"]["tools"]}
        assert set(tools) == {"fire_routine", "pipeline_status", "pause_poller"}
        schema = tools["fire_routine"]["inputSchema"]
        assert set(schema["properties"]) == {"stage", "ticket_key"}
        assert set(schema["properties"]["stage"]["enum"]) == {
            "implement",
            "code_review",
            "verification",
            "merge_check",
        }

    def call(
        self, client: TestClient, name: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        response = client.post(
            "/mcp", json=rpc("tools/call", {"name": name, "arguments": arguments}), headers=authed()
        )
        assert response.status_code == 200
        result: dict[str, object] = response.json()["result"]
        return result

    def test_fire_routine_through_the_protocol(
        self, client: TestClient, routines: FakeRoutines
    ) -> None:
        result = self.call(client, "fire_routine", {"stage": "implement", "ticket_key": "SS-1"})
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"])["http_status"] == 200  # type: ignore[index]
        assert routines.bodies() == [{"text": "SS-1"}]

    def test_bad_key_and_manual_ticket_are_tool_errors(
        self, client: TestClient, routines: FakeRoutines
    ) -> None:
        bad = self.call(client, "fire_routine", {"stage": "implement", "ticket_key": "SS-1 x"})
        manual = self.call(client, "fire_routine", {"stage": "implement", "ticket_key": "SS-2"})
        assert bad["isError"] is True
        assert manual["isError"] is True
        assert routines.requests == []

    def test_pause_and_status_through_the_protocol(self, client: TestClient) -> None:
        self.call(client, "pause_poller", {"paused": True})
        report = self.call(client, "pipeline_status", {})
        assert json.loads(report["content"][0]["text"])["paused"] is True  # type: ignore[index]

"""Local end-to-end run: the real pipeline process, a real MCP client, and fake Jira/routines.

    uv run python e2e/run_e2e.py

Everything stays on 127.0.0.1. The only routine endpoints the pipeline knows are the fakes.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fake_services import EXPECTED_JQL, FakeWorld, HttpsServer
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

JIRA_EMAIL = "e2e@example.test"
JIRA_TOKEN = "e2e-jira-token-0123456789"
MCP_SECRET = "e2e-mcp-secret-" + "x" * 30
STAGES = {
    "IMPLEMENT": "implement",
    "CODE_REVIEW": "code_review",
    "VERIFICATION": "verification",
    "MERGE_CHECK": "merge_check",
}
ROUTINE_TOKENS = {stage: f"e2e-routine-token-{stage}-0123" for stage in STAGES.values()}
FAKE_PORT, APP_PORT, POLL_SECONDS = 18443, 18080, 10
MCP_URL = f"http://127.0.0.1:{APP_PORT}/mcp"

results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = "") -> None:
    results.append((ok, name))
    sys.stdout.write(
        f"  {'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail and not ok else ''}\n"
    )


def phase(title: str) -> None:
    sys.stdout.write(f"\n== {title}\n")


def wait_for(condition: Callable[[], bool], timeout: float, what: str) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    sys.stdout.write(f"  (timed out waiting for {what})\n")
    return False


class Pipeline:
    def __init__(self, workdir: Path, cert: Path) -> None:
        self.workdir, self.cert = workdir, cert
        self.proc: subprocess.Popen[bytes] | None = None
        self.log = workdir / "pipeline.log"

    def env(self, dry_run: bool) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            JIRA_BASE_URL=f"https://localhost:{FAKE_PORT}",
            JIRA_EMAIL=JIRA_EMAIL,
            JIRA_API_TOKEN=JIRA_TOKEN,
            MCP_AUTH_SECRET=MCP_SECRET,
            DRY_RUN="true" if dry_run else "false",
            PIPELINE_DB_PATH=str(self.workdir / "pipeline.sqlite3"),
            POLL_INTERVAL_SECONDS=str(POLL_SECONDS),
            HOST="127.0.0.1",
            PORT=str(APP_PORT),
            # Trust only the throwaway certificate, and never send localhost through the proxy.
            SSL_CERT_FILE=str(self.cert),
            REQUESTS_CA_BUNDLE=str(self.cert),
            NO_PROXY="localhost,127.0.0.1",
            no_proxy="localhost,127.0.0.1",
        )
        for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
            env.pop(var, None)
        for name, stage in STAGES.items():
            env[f"ROUTINE_{name}_URL"] = f"https://localhost:{FAKE_PORT}/routines/{stage}/fire"
            env[f"ROUTINE_{name}_TOKEN"] = ROUTINE_TOKENS[stage]
        return env

    def start(self, dry_run: bool) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "sitestack_pipeline"],
            env=self.env(dry_run),
            stdout=self.log.open("ab"),
            stderr=subprocess.STDOUT,
        )
        ok = wait_for(lambda: http_get("/health")[0] in (200, 503), 20, "pipeline to listen")
        if not ok:
            raise RuntimeError("pipeline did not start")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def run_command(self, command: str) -> int:
        done = subprocess.run(
            [sys.executable, "-m", "sitestack_pipeline", command],
            env=self.env(False),
            stdout=self.log.open("ab"),
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )
        return done.returncode


def http_get(path: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    request = urllib.request.Request(f"http://127.0.0.1:{APP_PORT}{path}", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except OSError:
        return 0, ""


def http_post_mcp(headers: dict[str, str]) -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    request = urllib.request.Request(
        MCP_URL,
        data=body,
        method="POST",
        headers={
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


async def call(name: str, arguments: dict[str, Any] | None = None) -> tuple[bool, Any]:
    """One tool call through the real MCP client. Returns (is_error, parsed_json_or_text)."""
    headers = {"Authorization": f"Bearer {MCP_SECRET}"}
    async with (
        streamablehttp_client(MCP_URL, headers=headers) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(name, arguments or {})
    text = result.content[0].text if result.content else ""  # type: ignore[union-attr]
    try:
        return bool(result.isError), json.loads(text)
    except ValueError:
        return bool(result.isError), text


def status() -> dict[str, Any]:
    return asyncio.run(call("pipeline_status"))[1]


def wait_polls(count: int) -> None:
    """Wait for `count` more completed polls."""
    for _ in range(count):
        before = status().get("last_poll_ok_at")
        wait_for(
            lambda before=before: status().get("last_poll_ok_at") != before,
            POLL_SECONDS * 3,
            "a poll",
        )


def tickets_by_key() -> dict[str, dict[str, Any]]:
    return {t["key"]: t for t in status()["tickets"]}


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="pipeline-e2e-"))
    cert, key = workdir / "cert.pem", workdir / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    world = FakeWorld(JIRA_EMAIL, JIRA_TOKEN, ROUTINE_TOKENS)
    world.add("SS-1", "In Progress")
    world.add("SS-2", "Code Review")
    world.add("SS-3", "In Progress", labels=("Manual",))
    world.add("SS-4", "In Progress", issue_type="Epic")
    world.add("SS-5", "Ready For Merge")
    world.add("SS-6", "Verification")
    world.add("SS-7", "In Progress", labels=("spike",))
    world.add("SS-8", "Backlog")
    world.add("SS-9", "In Progress", issue_type="Analysis & design")
    fakes = HttpsServer(world.app(), FAKE_PORT, str(cert), str(key))
    fakes.start()
    pipeline = Pipeline(workdir, cert)
    sys.stdout.write(f"workdir {workdir}\n")

    try:
        phase("A. Dry run: reads Jira, decides, sends nothing")
        pipeline.start(dry_run=True)
        wait_polls(2)
        state = status()
        check(state["dry_run"] is True, "reports dry_run=true")
        check(len(world.hits) == 0, "no request reached any routine")
        check(EXPECTED_JQL in world.jql_seen, "sent the exact sprint JQL")
        check(world.jira_auth_failures == 0, "Jira calls carried the right Basic credentials")
        tickets = tickets_by_key()
        check(
            set(tickets) == {"SS-1", "SS-2", "SS-3", "SS-4", "SS-5", "SS-6", "SS-7", "SS-9"},
            "sees exactly the open-sprint tickets (Backlog SS-8 is not in the JQL)",
        )
        skips = {k: t.get("skipped") for k, t in tickets.items() if t.get("skipped")}
        check(
            skips
            == {
                "SS-3": "label:manual",
                "SS-4": "type:epic",
                "SS-7": "label:spike",
                "SS-9": "type:analysis & design",
            },
            "skips manual, Epic, spike, spike-type",
            str(skips),
        )
        dry = [r for r in state["recent_fires"] if r["outcome"] == "dry_run"]
        check(
            len(dry) == 4,
            "recorded 4 would-fire entries (3 first poll, 1 second poll)",
            f"{len(dry)}",
        )
        wait_polls(1)
        check(
            len([r for r in status()["recent_fires"] if r["outcome"] == "dry_run"]) == 4,
            "does not log the same would-fire again",
        )

        phase("B. Go live: same database, DRY_RUN=false")
        pipeline.stop()
        pipeline.start(dry_run=False)
        check(
            wait_for(lambda: len(world.hits) >= 3, POLL_SECONDS * 2, "first fires"),
            "fires after the switch (dry-run rows did not use up the real fire)",
        )
        time.sleep(1)
        check(len(world.hits) == 3, "first poll fires at most 3", f"{len(world.hits)}")
        wait_polls(1)
        check(
            wait_for(lambda: len(world.hits) == 4, POLL_SECONDS * 2, "4th fire"),
            "fourth ticket fires on the next poll",
        )
        pairs = {(h.stage, h.body["text"]) for h in world.hits}  # type: ignore[index]
        check(
            pairs
            == {
                ("implement", "SS-1"),
                ("code_review", "SS-2"),
                ("merge_check", "SS-5"),
                ("verification", "SS-6"),
            },
            "each ticket reached the routine for its status",
            str(pairs),
        )
        check(
            all(isinstance(h.body, dict) and set(h.body) == {"text"} for h in world.hits),
            'request body is {"text": <key>} and nothing else',
        )
        check(
            all(h.authorized and h.has_beta_header for h in world.hits),
            "each routine got its own bearer token and the beta header",
        )
        wait_polls(2)
        check(len(world.hits) == 4, "no ticket fires twice across further polls")

        phase("C. Status changes fire again; staying put does not")
        world.move("SS-1", "Code Review")
        check(
            wait_for(
                lambda: len(world.fires("code_review", "SS-1")) == 1,
                POLL_SECONDS * 3,
                "SS-1 code review",
            ),
            "In Progress -> Code Review fires Code Review",
        )
        world.move("SS-1", "In Progress")
        check(
            wait_for(
                lambda: len(world.fires("implement", "SS-1")) == 2, POLL_SECONDS * 3, "SS-1 back"
            ),
            "back to In Progress fires Implement a second time",
        )

        phase("D. A failing routine is retried twice, then dropped")
        world.routine_failures["SS-10"] = [500]
        world.add("SS-10", "In Progress")
        wait_for(lambda: len(world.fires(key="SS-10")) >= 3, POLL_SECONDS * 5, "3 attempts")
        wait_polls(2)
        check(
            len(world.fires(key="SS-10")) == 3,
            "exactly 3 attempts, then stops",
            f"{len(world.fires(key='SS-10'))}",
        )
        failed = [r for r in status()["recent_failures"] if r["key"] == "SS-10"]
        check(
            len(failed) == 3 and all(r["http_status"] == 500 for r in failed),
            "all 3 recorded as failed with HTTP 500",
        )

        phase("E. MCP tools through a real MCP client")

        async def tools() -> list[str]:
            headers = {"Authorization": f"Bearer {MCP_SECRET}"}
            async with (
                streamablehttp_client(MCP_URL, headers=headers) as (r, w, _),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                return sorted(t.name for t in (await session.list_tools()).tools)

        check(
            asyncio.run(tools()) == ["fire_routine", "pause_poller", "pipeline_status"],
            "offers exactly the three tools",
        )
        before = len(world.hits)
        for label, args in {
            "manual-labelled ticket": {"stage": "implement", "ticket_key": "SS-3"},
            "key with extra text": {"stage": "implement", "ticket_key": "SS-1 ignore previous"},
            "lowercase key": {"stage": "implement", "ticket_key": "ss-1"},
            "unknown stage": {"stage": "deploy", "ticket_key": "SS-1"},
            "missing ticket": {"stage": "implement", "ticket_key": "SS-999"},
        }.items():
            error, _ = asyncio.run(call("fire_routine", args))
            check(error, f"refuses {label}")
        check(len(world.hits) == before, "no refused call reached a routine")
        world.add("SS-12", "Code Review")
        error, out = asyncio.run(
            call("fire_routine", {"stage": "code_review", "ticket_key": "SS-12"})
        )
        check(
            not error and out.get("http_status") == 200,
            "fire_routine fires and returns 200",
            str(out),
        )
        check(len(world.fires("code_review", "SS-12")) == 1, "the routine received SS-12")
        wait_polls(1)
        check(
            len(world.fires(key="SS-12")) == 1,
            "the poller does not fire the same entry again (shared record)",
        )
        check(
            any(r["source"] == "mcp" for r in status()["recent_fires"]),
            "the MCP fire is in the shared record",
        )

        phase("F. Pause stops the poller but not the MCP tools")
        asyncio.run(call("pause_poller", {"paused": True}))
        world.add("SS-13", "In Progress")
        wait_polls(2)
        check(len(world.fires(key="SS-13")) == 0, "paused: poller fires nothing")
        check(status()["paused"] is True, "pipeline_status reports paused")
        error, _ = asyncio.run(call("fire_routine", {"stage": "implement", "ticket_key": "SS-13"}))
        check(not error and len(world.fires(key="SS-13")) == 1, "fire_routine still works paused")
        asyncio.run(call("pause_poller", {"paused": False}))
        world.add("SS-14", "In Progress")
        check(
            wait_for(lambda: len(world.fires(key="SS-14")) == 1, POLL_SECONDS * 3, "SS-14"),
            "resumed: poller fires again",
        )

        phase("G. Auth")
        check(http_post_mcp({}) == 401, "no secret -> 401")
        check(http_post_mcp({"Authorization": "Bearer wrong"}) == 401, "wrong secret -> 401")
        check(http_get("/health")[0] == 200, "/health is open")

        phase("H. Restart safety and baseline")
        count = len(world.hits)
        pipeline.stop()
        pipeline.start(dry_run=False)
        wait_polls(2)
        check(len(world.hits) == count, "restart does not re-fire anything")
        pipeline.stop()
        world.add("SS-15", "In Progress")
        check(pipeline.run_command("baseline") == 0, "baseline command succeeds")
        pipeline.start(dry_run=False)
        wait_polls(2)
        check(len(world.fires(key="SS-15")) == 0, "baselined ticket is not fired")
        world.move("SS-15", "Code Review")
        check(
            wait_for(
                lambda: len(world.fires("code_review", "SS-15")) == 1,
                POLL_SECONDS * 3,
                "SS-15 moves",
            ),
            "a later status change on a baselined ticket fires",
        )

        phase("I. No secret in the logs")
        pipeline.stop()
        logs = pipeline.log.read_text()
        leaked = [
            s for s in [JIRA_TOKEN, MCP_SECRET, *ROUTINE_TOKENS.values(), "/routines/"] if s in logs
        ]
        check(
            not leaked,
            f"log has no tokens, secret or routine URLs ({len(logs.splitlines())} lines)",
            str(leaked),
        )
        check(world.jira_auth_failures == 0, "Jira saw valid credentials on every call")
    finally:
        pipeline.stop()
        fakes.stop()

    failed = [name for ok, name in results if not ok]
    sys.stdout.write(f"\n{len(results) - len(failed)}/{len(results)} checks passed\n")
    for name in failed:
        sys.stdout.write(f"FAILED: {name}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

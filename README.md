# sitestack-pipeline

Replaces the Jira automation that starts the four SiteStack Claude Code routines, and exposes an
MCP server so Claude can start them on demand.

- **Poller** (every 5 minutes): finds the tickets in the open sprint, works out when each entered
  its current status, and fires the matching routine once per entry into that status.
- **MCP server** (Streamable HTTP, bearer-secret auth): `fire_routine`, `pipeline_status`,
  `pause_poller`.
- **Safe by default**: `DRY_RUN=true` logs what would fire and sends nothing. Nothing real fires
  until you switch it off.

## How it decides

| Jira status | Routine (stage) |
|---|---|
| In Progress | Implement Ticket (`implement`) |
| Code Review | Code Review (`code_review`) |
| Verification | Verification (`verification`) |
| Ready For Merge | Merge Check (`merge_check`) |

JQL: `project = SS AND sprint in openSprints() AND status in ("In Progress","Code Review","Verification","Ready For Merge")`

Rules, all in `src/sitestack_pipeline/`:

- **Skipped:** any ticket labelled `manual`, `needs-user` or `spike` (case-insensitive), and issue
  types `Epic` and `Analysis & design`. Change with `SKIP_LABELS` and `SKIP_TYPES`.
- **One fire per entry into a status.** The entry time is the newest status change in the Jira
  changelog (the creation time if there is none). The record key is
  `(ticket, status, entered_at, routine)`. A ticket sent back to In Progress has a new entry time,
  so it fires again.
- **Limits:** one routine per ticket per poll, at most 3 fires per poll (the rest wait for the next
  poll, oldest ticket key first).
- **Failures:** an HTTP error or a failed connection is retried on later polls, at most twice, then
  logged as failed and dropped. A timeout or dropped connection after the request went out is
  recorded as `unknown` and is **never retried**, because the routine fire endpoint has no
  idempotency key and a retry could start a second agent session.
- **Crash safety:** a `pending` row is written before each request. After a crash it becomes
  `unknown`, so a restart cannot fire the same entry twice.
- **Dry run does not use up the real fire.** Dry-run rows only suppress repeated dry-run logging;
  after you set `DRY_RUN=false` the same tickets fire for real.
- The request body is `{"text": "SS-109"}`: the ticket key and nothing else.

## MCP tools

| Tool | What it does |
|---|---|
| `fire_routine(stage, ticket_key)` | `stage` is `implement`, `code_review`, `verification` or `merge_check`; `ticket_key` must match `^SS-[0-9]+$`. Checks the ticket exists and is not excluded (same skip rules as the poller), fires, records it in the same store, returns the HTTP status. Works while the poller is paused. |
| `pipeline_status()` | Tickets the poller sees, each with its status, stage, whether that entry has fired, which stages have ever fired, plus the last 20 fire records and recent failures. |
| `pause_poller(paused)` | Stops or resumes automatic firing. The state is stored, so it survives a restart. |

No tool takes a URL, a token or free text that reaches a routine. URLs and tokens come only from the
environment.

Every request except `GET /health` needs `Authorization: Bearer <MCP_AUTH_SECRET>`.

## Configuration

All secrets are environment variables. They are never logged (a log filter also masks any
configured secret that slips into a message), never committed, and never returned by a tool.
Copy `.env.example` to `.env` (`chmod 600`) on the server.

| Variable | Required | Notes |
|---|---|---|
| `DRY_RUN` | no, default `true` | `false` sends real requests |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | yes | [Create a token](https://id.atlassian.com/manage-profile/security/api-tokens). The account needs Browse access to project SS. |
| `JIRA_BASE_URL` | no | default `https://sitestackdev.atlassian.net` |
| `MCP_AUTH_SECRET` | yes | at least 32 characters; `openssl rand -hex 32` |
| `ROUTINE_<STAGE>_URL`, `ROUTINE_<STAGE>_TOKEN` | when `DRY_RUN=false` | `<STAGE>` is `IMPLEMENT`, `CODE_REVIEW`, `VERIFICATION`, `MERGE_CHECK`. The URL is the routine's fire URL (`https://api.anthropic.com/v1/claude_code/routines/<id>/fire`); the token is shown once when you create the routine's API trigger. |
| `DOMAIN` | for compose | hostname Caddy gets a certificate for |
| `POLL_INTERVAL_SECONDS` | no, default 300 | minimum 10 |
| `SKIP_LABELS`, `SKIP_TYPES` | no | comma separated, case-insensitive |
| `PIPELINE_DB_PATH` | no | SQLite file; `/data/pipeline.sqlite3` in the container |
| `LOG_LEVEL` | no | default `INFO` |

## Run it locally (dry run)

```bash
uv sync
cp .env.example .env   # fill in JIRA_EMAIL, JIRA_API_TOKEN, MCP_AUTH_SECRET; keep DRY_RUN=true
set -a; . ./.env; set +a
uv run python -m sitestack_pipeline    # serves on http://127.0.0.1:8080
curl -s http://127.0.0.1:8080/health
```

Checks: `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest`.
The tests mock Jira and the routine endpoints and block real network access.

### End-to-end test (local, about 4 minutes)

```bash
uv run python e2e/run_e2e.py
```

Starts the real server as a subprocess with a 10-second poll interval, against a fake Jira and fake
routine endpoints served over HTTPS on 127.0.0.1 (throwaway certificate, trusted only by the
child process, proxy bypassed). A real MCP client drives the tools. It checks dry run, the switch
to live firing, the 3-per-poll cap, per-status routing, the exact request body and bearer tokens,
re-fire on a new status entry, the retry limit, every MCP tool and refusal, pause and resume, auth,
restart safety, the `baseline` command, and that no secret reaches the log. No real routine can be
reached: the only routine URLs it knows are the fakes. Exit code is 1 if any check fails.

## Going live (do these in order)

1. Run in dry run for a day. Read `pipeline_status` and the logs; confirm the tickets and stages are
   the ones you expect.
2. **Turn off the four Jira Automation rules** that fire the routines. Otherwise every status
   change fires twice.
3. Run `docker compose run --rm pipeline python -m sitestack_pipeline baseline`. It records every
   ticket now in flight as already handled, without firing, so go-live does not re-run agents on
   work that is already underway.
4. Fill in the `ROUTINE_*` variables, set `DRY_RUN=false`, `docker compose up -d`.
5. Move one low-risk ticket and watch the first fire in the logs.

## Hosting: a separate Oracle Cloud Always Free account

The routines run in Anthropic's cloud, so this service only needs to be always on and reachable over
HTTPS. It runs on its own VM in its own Oracle account, apart from the app environment.

1. **Instance.** Ubuntu 24.04, shape `VM.Standard.E2.1.Micro` (AMD, 1/8 OCPU, 1 GB). Two of these
   are free and are separate from the Arm allowance. Do not use `VM.Standard.A1.Flex` if the app
   environment already uses the Arm allowance: since June 2026 the whole free Arm pool is 2 OCPUs
   and 12 GB. The images are multi-arch, so either works. Paste `deploy/cloud-init.yaml` into the
   instance's cloud-init field.
2. **Reserved public IP.** Attach one, so the DNS name never changes.
3. **VCN security list.** Ingress TCP 22 (limit it to your own IP), TCP 80 and TCP 443 (and UDP 443
   if you want HTTP/3). Port 80 is needed for the certificate challenge.
4. **Idle reclamation (a real risk, not solved).** Oracle may reclaim an Always Free instance
   that, over 7 days, has 95th-percentile CPU below 20% and network below 20% (and memory below 20%
   on Arm shapes). A poller looks idle. Oracle's
   [Always Free page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm) lists no
   exemption for Pay As You Go; user reports say Oracle's warning emails offered conversion, which
   is unconfirmed. Ask Oracle Support to confirm for your account type, and keep the reply. Until
   then, point an external uptime monitor at `/health` so a reclaim is noticed quickly. Nothing is
   lost: after a rebuild, run `baseline` before going live again. Add a budget alert at USD 1.
5. **Share an account with the app environment?** Compute fits (the micro is outside the Arm
   pool), but block storage does not by default: all boot and block volumes in a tenancy share
   200 GB, and a boot volume is at least 47 GB. An app VM with a 50 GB boot and a 150 GB data volume
   already uses all 200 GB, so a second VM's boot volume is billed. Either shrink the data volume,
   or use a separate account. Keep this VM behind its own network security group, so ports 80 and
   443 are opened for this VM only.
6. **Hostname without buying a domain.** Let's Encrypt needs a name. Free option: create a
   subdomain at [duckdns.org](https://www.duckdns.org), set its IP to the reserved IP once (no token
   is needed on the VM because the IP never changes), and set `DOMAIN=<name>.duckdns.org`. Better
   long term: any domain you own (about USD 10 a year) with an A record to the reserved IP.
   Alternative: Tailscale Funnel gives a public `*.ts.net` HTTPS name with no open ports, but then
   Caddy is replaced by Funnel and you depend on Tailscale.
7. **Deploy.** SSH in (log out and in once after cloud-init, so the `docker` group applies).
   ```bash
   git clone https://github.com/Shrish236/automated-pipeline-mcp && cd automated-pipeline-mcp
   deploy/configure.sh                 # prompts for hostname, Jira email and token; writes .env (mode 600)
   docker compose up -d --build
   deploy/verify.sh <your hostname>    # health, 404, 401 and redirect checks over the public URL
   ```
   If the repo is private, clone with a read-only deploy key or a fine-grained token. The first
   start requests the certificate and can take a minute; it needs DNS pointing at the VM and ports
   80 and 443 open. If `verify.sh` fails on HTTPS, `docker compose logs caddy` says why. The stack
   starts in dry run.
8. **Update.** `git pull && docker compose up -d --build`. The SQLite record lives in the
   `pipeline_data` volume and survives rebuilds. Back it up occasionally; losing it makes the
   poller treat every in-flight ticket as new (run `baseline` again before re-enabling).
9. **Watch it.** `/health` returns 503 if the poller has died or has not completed a poll for
   three intervals. Point a free external uptime monitor at `https://$DOMAIN/health`.

## Add it to Claude as a custom connector

1. In Claude, open **Settings → Connectors → Add custom connector** (menu names change; see the
   [custom connector docs](https://claude.com/docs/connectors/custom)).
2. URL: `https://<DOMAIN>/mcp`.
3. Under request headers, add `Authorization` with the value `Bearer <MCP_AUTH_SECRET>`. Include the
   word `Bearer` yourself.
4. Start a chat with the connector enabled and ask for `pipeline_status`. Leave `DRY_RUN=true`
   while you try `fire_routine`.

Claude Code CLI instead:
`claude mcp add --transport http sitestack-pipeline https://<DOMAIN>/mcp --header "Authorization: Bearer <MCP_AUTH_SECRET>"`

## Known limits

- The routine fire API is a research preview (beta header `experimental-cc-routine-2026-04-01`);
  its shape may change. There is no idempotency key, hence the no-retry rule for ambiguous failures.
- Single process, single SQLite file. Do not run two copies against the same Jira and routines.
- Pinned to `mcp<2`. The 2.x SDK renamed `FastMCP`; moving to it is a separate change.
- Tested: unit tests, a local end-to-end run (`e2e/run_e2e.py`), the real Docker image, and the
  full compose stack with Caddy (HTTPS routing, 401 and 404 behaviour, non-root user, state kept
  across a rebuild), all on x86-64. The changelog and search response shapes were checked against
  the real SS Jira project.
- Not yet exercised: a real routine fire, Let's Encrypt issuance, `deploy/cloud-init.yaml`, an
  arm64 build, the Oracle firewall setup and the Claude connector screen.

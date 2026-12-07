# sitestack-pipeline

Replaces the Jira automation that starts the four SiteStack Claude Code routines, and exposes an
MCP server so Claude can start them on demand. It runs as a Cloudflare Worker on the free plan:
no server to look after, HTTPS included.

- **Poller**: a cron trigger every 5 minutes finds the tickets in the open sprint, works out when
  each entered its current status, and fires the matching routine once per entry into that status.
- **MCP server** (Streamable HTTP at `/mcp`, bearer-secret auth): `fire_routine`,
  `pipeline_status`, `pause_poller`.
- **Safe by default**: `DRY_RUN` is `"true"` in `wrangler.jsonc`. It logs what would fire and sends
  nothing until you change it.

## How it decides

| Jira status | Routine (stage) |
|---|---|
| In Progress | Implement Ticket (`implement`) |
| Code Review | Code Review (`code_review`) |
| Verification | Verification (`verification`) |
| Ready For Merge | Merge Check (`merge_check`) |

JQL: `project = SS AND sprint in openSprints() AND status in ("In Progress","Code Review","Verification","Ready For Merge")`

- **Skipped:** labels `manual`, `needs-user` and `spike` (case-insensitive), and issue types `Epic`
  and `Analysis & design`. Change with `SKIP_LABELS` and `SKIP_TYPES` (comma separated).
- **One fire per entry into a status.** The entry time is the newest status change in the Jira
  changelog (the creation time if there is none). The record key is
  `(ticket, status, entered_at, routine)`. A ticket sent back to In Progress has a new entry time,
  so it fires again. A comment or other edit does not.
- **Limits:** one routine per ticket per poll, at most 3 fires per poll (the rest wait for the next
  poll, lowest ticket number first).
- **Failures:** an HTTP error response from the routine API is retried on later polls, at most
  twice (three attempts in all), then logged as failed. Anything else (timeout, dropped
  connection, any thrown error) is recorded as `unknown` and **never retried**: the fire endpoint
  has no idempotency key, so a retry could start a second agent session.
- **Crash safety:** a `pending` row is written before each request. If the Worker is interrupted
  it becomes `unknown` on the next start, so the same entry is never fired twice.
- **Dry run does not use up the real fire.** Dry-run rows only suppress repeated dry-run logging;
  after you set `DRY_RUN` to `"false"` the same tickets fire for real.
- The request body is `{"text": "SS-109"}`: the ticket key and nothing else.
- **One writer.** All state lives in one Durable Object (SQLite). The poller, the MCP tools and the
  baseline command all fire through it, behind one lock.
- **Jira lag guard.** If the changelog has not yet recorded the move that search shows, the ticket
  is left for the next poll instead of firing on a stale time.

## MCP tools

| Tool | What it does |
|---|---|
| `fire_routine(stage, ticket_key)` | `stage` is `implement`, `code_review`, `verification` or `merge_check`; `ticket_key` must match `^SS-[0-9]+$`. Checks the ticket exists and is not excluded (same skip rules as the poller), fires, records it in the same store, returns the HTTP status. Works while the poller is paused. |
| `pipeline_status()` | Tickets the poller saw on its last run (status, stage, whether that entry has fired, which stages have ever fired), plus the last 20 fire records and recent failures. |
| `pause_poller(paused)` | Stops or resumes automatic firing. Stored, so it survives restarts and deploys. |

No tool takes a URL, a token or free text that reaches a routine. URLs and tokens come only from
the Worker's configuration.

Every request except `GET /health` needs `Authorization: Bearer <MCP_AUTH_SECRET>`.

Other endpoints: `GET /health` (open; poller state only, 503 if the poller has not completed a poll
for about 16 minutes or the configuration is invalid) and `POST /admin/baseline` (see "Going live").

## Configuration

Secrets are Worker secrets, set with `npx wrangler secret put NAME` (a hidden prompt, nothing in
shell history). They are never logged (a filter also masks any configured secret that slips into a
message), never committed, and never returned by a tool. `DRY_RUN` is a plain variable in
`wrangler.jsonc`.

| Name | Required | Notes |
|---|---|---|
| `DRY_RUN` | no, default `true` | variable in `wrangler.jsonc`; `"false"` sends real requests |
| `JIRA_EMAIL`, `JIRA_API_TOKEN` | secrets, yes | [Create a token](https://id.atlassian.com/manage-profile/security/api-tokens). The account needs Browse access to project SS. |
| `JIRA_BASE_URL` | no | default `https://sitestackdev.atlassian.net` |
| `MCP_AUTH_SECRET` | secret, yes | at least 32 characters; `openssl rand -hex 32` |
| `ROUTINE_<STAGE>_URL`, `ROUTINE_<STAGE>_TOKEN` | secrets, when `DRY_RUN` is `"false"` | `<STAGE>` is `IMPLEMENT`, `CODE_REVIEW`, `VERIFICATION`, `MERGE_CHECK`. The URL is the routine's fire URL (`https://api.anthropic.com/v1/claude_code/routines/<id>/fire`); the token is shown once when you create the routine's API trigger. Must be `https` (plain `http` only to loopback, for local tests). |
| `SKIP_LABELS`, `SKIP_TYPES` | no | variables, comma separated, case-insensitive |

## Deploy

You need a Cloudflare account (free) and Node 20 or newer.

```bash
npm install
npx wrangler login
npx wrangler secret put JIRA_EMAIL
npx wrangler secret put JIRA_API_TOKEN
npx wrangler secret put MCP_AUTH_SECRET
npm run deploy
curl https://sitestack-pipeline.<your-subdomain>.workers.dev/health
```

The first `secret put` offers to create the Worker if it does not exist yet; say yes. The routine
secrets (eight of them) can wait until you leave dry run. A deploy never touches stored state.

Watch it: `npx wrangler tail`, or Workers & Pages → sitestack-pipeline → Logs in the dashboard.
Point a free uptime monitor at `/health`.

## Going live (in this order)

1. Deploy and leave `DRY_RUN` at `"true"`. Ask Claude for `pipeline_status` and read the logs;
   confirm the tickets and stages are the ones you expect.
2. **Turn off the four Jira Automation rules** that fire the routines. Otherwise every status
   change fires twice.
3. Record what is already in flight, without firing it, so go-live does not re-run agents on work
   that is already underway:
   ```bash
   curl -X POST -H "Authorization: Bearer $MCP_AUTH_SECRET" https://sitestack-pipeline.<your-subdomain>.workers.dev/admin/baseline
   ```
4. Set the eight `ROUTINE_*` secrets, set `DRY_RUN` to `"false"` in `wrangler.jsonc`, `npm run deploy`.
5. Move one low-risk ticket and watch the first fire in the logs.

## Add it to Claude as a custom connector

1. In Claude, open **Settings → Connectors → Add custom connector** (menu names change; see the
   [custom connector docs](https://claude.com/docs/connectors/custom)).
2. URL: `https://sitestack-pipeline.<your-subdomain>.workers.dev/mcp`.
3. Under request headers, add `Authorization` with the value `Bearer <MCP_AUTH_SECRET>`. Include
   the word `Bearer` yourself.
4. Start a chat with the connector enabled and ask for `pipeline_status`. Keep `DRY_RUN` on while
   you try `fire_routine`.

Claude Code CLI instead:
`claude mcp add --transport http sitestack-pipeline https://<host>/mcp --header "Authorization: Bearer <MCP_AUTH_SECRET>"`

## Develop and test

```bash
npm install
npm run typecheck
npm test          # vitest inside the Workers runtime; Jira and routines are fakes
npm run e2e       # about 2 minutes
```

`npm run e2e` starts the real Worker with `wrangler dev` against a fake Jira and fake routine
endpoints on 127.0.0.1, and drives it with a real MCP client. It checks dry run, the switch to live
firing, the 3-per-poll cap, routing, the exact request body and tokens, re-fire on a new status
entry, the retry limit, dropped connections, every tool and refusal, pause and resume, auth,
restart safety, `baseline`, and that no secret reaches the log. No real routine can be reached: the
only URLs it gives the Worker are the fakes.

## Limits and risks

- **Free plan:** 100,000 requests per day, 50 outbound requests and 10 ms CPU per invocation,
  5 cron triggers. A poll uses a handful of requests and stays inside its own budget (it defers
  extra tickets to the next poll). Exceeding a limit makes requests fail; it does not bill.
  Confirm current numbers on Cloudflare's [limits page](https://developers.cloudflare.com/workers/platform/limits/).
- **The URL is public.** The secret protects every action, but anyone who finds the URL can send
  junk requests and use up the daily quota, which would stall the poller until the next day.
  Keep the URL out of public places. A Cloudflare WAF or rate-limit rule on the route fixes it if
  it ever happens.
- The routine fire API is a research preview (beta header `experimental-cc-routine-2026-04-01`);
  its shape may change.
- Thrown errors cannot be told apart (could not connect versus timed out after sending), so all of
  them are `unknown` and not retried. A routine that failed to start this way needs a manual
  `fire_routine`.
- Do not run a second copy against the same Jira and routines.
- Not yet exercised: a deploy to Cloudflare, a real routine fire, and the Claude connector screen.
  Everything else is covered by the tests above.
- The first version was a Python service for a VM; it is kept on the `main` branch history
  (commit 9e5b4c6).

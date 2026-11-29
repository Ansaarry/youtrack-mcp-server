# youtrack-mcp-server

[![CI](https://github.com/Ansaarry/youtrack-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/Ansaarry/youtrack-mcp-server/actions/workflows/ci.yml)

An MCP server that lets Claude (or any MCP client) search YouTrack issues and work out their SLA breach times, read-only by default.

## Why MCP

Ops questions like "what breaches today?" or "is SHOP-119 still inside SLA once you take out the time it sat in Pending live?" need live tracker data and one exact, repeatable calculation. A language model should not do that date arithmetic in its head, and pasting exports into a chat goes stale within the hour.

The [Model Context Protocol](https://modelcontextprotocol.io) fits this well:

- **One server, many clients.** The same process works in Claude Desktop, Claude Code and any other MCP client. You don't need a separate plugin for each.
- **The maths lives in tested code.** The model calls `sla_status` and gets the breach time back. It doesn't derive the time itself. The rule is in `sla.py` and is covered by unit tests, including the daylight-saving cases.
- **The operator decides what the model can do.** Tools carry read-only annotations, and the only write tool refuses to post unless the person running the server turns writes on. The token never reaches the model.

## How it fits together

```mermaid
flowchart LR
    subgraph Client["MCP client (Claude Desktop, Claude Code, ...)"]
        LLM[Model]
    end
    subgraph Server["youtrack-mcp-server (stdio)"]
        Tools["Tools / resource / prompt<br/>server.py"]
        Service["OpsService + SLA maths<br/>service.py, sla.py"]
        Iface{{"Backend interface"}}
        Rest["YouTrackRestBackend<br/>httpx"]
        Mock["MockBackend<br/>25 sample issues (JSON)"]
    end
    YT[("YouTrack<br/>REST API")]

    LLM <-- "JSON-RPC over stdio" --> Tools
    Tools --> Service --> Iface
    Iface --> Rest <-- "HTTPS, Bearer token" --> YT
    Iface --> Mock
```

With no token set, the server uses the mock backend, so you can try it without a YouTrack account.

## Tools, resource and prompt

| Name | Kind | What it does |
| --- | --- | --- |
| `search_issues(query, limit=20)` | tool, read-only | Passes a YouTrack query (`project: SHOP #Unresolved State: {Pending live}`) straight through. Returns ID, summary, state, priority, assignee, due date and last update for each match. Limit 1–100. |
| `get_issue(issue_id, max_comments=10)` | tool, read-only | Returns the fields, the description and the most recent comments. The description is cut at 4,000 characters and each comment at 1,500, and the result says how much was left out. |
| `sla_status(issue_id, as_of=None)` | tool, read-only | Returns the due date, paused minutes, exact breach time (UTC and local), minutes remaining, a status (`on_track`, `paused`, `breached`, `met`, `no_due_date`) and a one-line explanation. |
| `list_due_and_overdue(project, as_of=None)` | tool, read-only | Lists open issues whose breach time falls today, plus overdue issues grouped into 1–7, 8–30 and 31+ calendar days late. |
| `add_comment(issue_id, text)` | tool, write | Posts a comment, but only when `YOUTRACK_ALLOW_WRITE=true`. Otherwise it returns `posted: false` with a reason and sends nothing. |
| `youtrack://sla-policy` | resource | The active SLA rule, paused states, field names, time zone and whether writes are on. |
| `weekly_ops_review(project)` | prompt | Tells the model which tools to call, in what order, and which sections to write for a weekly SLA review. |

Every tool returns structured content with an output schema, so clients get typed JSON as well as text.

### The SLA rule

```
breach_at = due_at + minutes spent in a paused state
```

- The paused states are configurable. The default is `Pending live` and `Blocked - external dependency`. They are matched case-insensitively against the `State` field history, which the real backend reads from the issue's activity stream.
- If an issue is paused right now, the result says `paused` and the breach time is provisional, because it keeps moving until the issue is resumed.
- A pause that **starts after the breach time** does not count. You can't un-breach an issue by moving it to Pending live. Those minutes are reported as `ignored_paused_minutes`.
- For a resolved issue, the rule is checked at the moment of resolution: `met` or `breached`.
- All arithmetic is done in UTC. The reporting time zone (`YOUTRACK_TIMEZONE`) only decides calendar days ("due today", "9 days overdue") and the local times shown.

## Quickstart (mock mode, no account needed)

Requires Python 3.11 or newer.

```bash
git clone https://github.com/Ansaarry/youtrack-mcp-server.git
cd youtrack-mcp-server
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pytest                             # 94 tests
youtrack-mcp-server                # waits for an MCP client on stdin/stdout; Ctrl+C to stop
```

To click through the tools in a browser, use the MCP Inspector (needs Node.js):

```bash
npx @modelcontextprotocol/inspector youtrack-mcp-server
```

The sample data describes a fictional e-commerce platform, with 22 `SHOP` issues and 3 `PAY` issues. When the data loads, every date moves forward by whole days so that the fixture's reference morning becomes today. That way "due today" and "overdue" always have something in them. Set `YOUTRACK_MOCK_SHIFT_TO_NOW=false` to keep the dates as written (2026-11-29).

## Configuration

All settings come from environment variables. See [`.env.example`](.env.example).

| Variable | Default | Meaning |
| --- | --- | --- |
| `YOUTRACK_URL` | none | Base URL, e.g. `https://yourco.youtrack.cloud` or `https://yt.example.com/youtrack`. Don't include `/api`; the client adds it. |
| `YOUTRACK_TOKEN` | none | Permanent token. If both URL and token are set, the REST backend is used. |
| `YOUTRACK_BACKEND` | auto | Set `mock` or `rest` to override the automatic choice. |
| `YOUTRACK_ALLOW_WRITE` | `false` | `true` turns on `add_comment`. |
| `YOUTRACK_PAUSED_STATES` | `Pending live,Blocked - external dependency` | Comma-separated list of state names that pause the clock. |
| `YOUTRACK_TIMEZONE` | `UTC` | IANA zone used for calendar days and local times, e.g. `Asia/Riyadh`. |
| `YOUTRACK_STATE_FIELD` | `State` | Name of the state custom field. |
| `YOUTRACK_DUE_FIELD` | `Due Date` | Name of the date or date-time custom field that holds the SLA due date. |
| `YOUTRACK_TIMEOUT` | `15` | HTTP timeout in seconds. |
| `YOUTRACK_MOCK_FIXTURE` | bundled | Path to your own fixture JSON in the same format. |

### Claude Code

```bash
# Mock mode
claude mcp add --transport stdio youtrack -- youtrack-mcp-server

# Real YouTrack, read-only
claude mcp add --transport stdio \
  -e YOUTRACK_URL=https://yourco.youtrack.cloud \
  -e YOUTRACK_TOKEN=perm:your-token \
  -e YOUTRACK_TIMEZONE=Asia/Riyadh \
  youtrack -- youtrack-mcp-server
```

Keep `--transport stdio` before the server name, and put the server command after `--`. Add `--scope user` to make the server available in all your projects. The default scope, `local`, applies to the current project only. To share the server with a team, commit a `.mcp.json` file and let each person supply their own token through environment-variable expansion:

```json
{
  "mcpServers": {
    "youtrack": {
      "command": "youtrack-mcp-server",
      "env": {
        "YOUTRACK_URL": "${YOUTRACK_URL}",
        "YOUTRACK_TOKEN": "${YOUTRACK_TOKEN}",
        "YOUTRACK_TIMEZONE": "${YOUTRACK_TIMEZONE:-UTC}"
      }
    }
  }
}
```

To check the connection, run `claude mcp list`, or type `/mcp` inside a session.

### Claude Desktop

Edit `claude_desktop_config.json` (Settings > Developer > Edit Config). It lives at `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS and `%APPDATA%\Claude\claude_desktop_config.json` on Windows.

```json
{
  "mcpServers": {
    "youtrack": {
      "command": "/absolute/path/to/youtrack-mcp-server/.venv/bin/youtrack-mcp-server",
      "env": {
        "YOUTRACK_URL": "https://yourco.youtrack.cloud",
        "YOUTRACK_TOKEN": "perm:your-token",
        "YOUTRACK_TIMEZONE": "Asia/Riyadh"
      }
    }
  }
}
```

On Windows the command is `C:\\path\\to\\youtrack-mcp-server\\.venv\\Scripts\\youtrack-mcp-server.exe`. Backslashes must be escaped in JSON. Use an absolute path, because the desktop app does not see your shell's `PATH` or an activated venv. Leave out `env` to run in mock mode. Fully quit and restart Claude Desktop after editing. Server logs go to stderr, which Desktop writes to `mcp-server-youtrack.log` in its logs folder.

## Example conversation

> **Illustrative.** This transcript was written to show how the tools are meant to be used. It is not a recorded session, and a real model's wording will differ. The tool results quoted below are real outputs from the mock backend with `YOUTRACK_TIMEZONE=Asia/Riyadh` at the fixture's reference time (2026-11-29 10:00 Riyadh).

**User:** What's breaching today in SHOP, and is anything badly overdue?

**Assistant** calls `list_due_and_overdue(project="SHOP")` and receives counts `due_today: 3, overdue_1_7d: 3, overdue_8_30d: 4, overdue_31d_plus: 2`.

> Three SHOP issues have their breach time today:
> - **SHOP-103** (accented search). It breached at 08:00 and is already late.
> - **SHOP-119** (EU tax rounding). It breaches at 16:00. Its due date was yesterday, but it spent 24 hours in paused states.
> - **SHOP-101** (checkout 500 with coupon + gift card). It breaches at 18:00, and a fix is in review.
>
> Overdue: 3 issues are 1–7 days late (SHOP-120 image CDN 403s, SHOP-104 duplicate webhooks, SHOP-105 inventory sync), 4 are 8–30 days late, and 2 are more than 30 days late (SHOP-108, SHOP-109).

**User:** Why isn't SHOP-119 overdue if it was due yesterday?

**Assistant** calls `sla_status(issue_id="SHOP-119")`:

```json
{
  "status": "on_track",
  "due_at": "2026-11-28T13:00:00Z",
  "paused_minutes": 1440.0,
  "breach_at": "2026-11-29T13:00:00Z",
  "breach_at_local": "2026-11-29 16:00 Asia/Riyadh (UTC+03:00)",
  "minutes_remaining": 360.0,
  "explanation": "Due 2026-11-28 16:00 Asia/Riyadh (UTC+03:00) plus 1440 paused minutes (1d) gives a breach time of 2026-11-29 16:00 Asia/Riyadh (UTC+03:00)."
}
```

> It was paused twice: 12 hours in *Pending live* while a hotfix waited for release, then 12 hours in *Blocked - external dependency* waiting on the tax-rules provider. Those 1,440 minutes push the breach time from yesterday 16:00 to today 16:00, which leaves 6 hours.

**User:** Add a comment to SHOP-119 saying we'll ship before 16:00.

**Assistant** calls `add_comment(...)` and receives `posted: false` with the reason *"Writing is disabled. This server runs read-only unless YOUTRACK_ALLOW_WRITE=true is set in its environment."*

> I can't post comments with this setup, because the server is read-only. Here's the text, so you can paste it yourself: "Fix will be live before today's 16:00 SLA breach time."

## Security notes

- **Read-only by default.** `add_comment` is the only tool that writes. It checks `YOUTRACK_ALLOW_WRITE` on every call, and the setting can only come from the server's own environment. Nothing the model sends can switch it on. The tool also carries `readOnlyHint: false` so clients can ask for confirmation first.
- **Token scope.** Create a dedicated YouTrack account for the server, give it read access only to the projects it needs, and generate a permanent token for that account (Profile > Account Security > Tokens), scoped to YouTrack only. If you turn writes on, that account needs permission to add comments, and nothing more. The token's permissions are the real limit. The write flag only adds a second check on top.
- **The token stays on the server.** The token is read from the environment, sent only in the `Authorization` header, and kept out of the settings `repr` and the logs. Tool results never include it.
- **Prompt injection.** Issue descriptions and comments are written by people, and they reach the model as data. Treat them as untrusted, which is one more reason to keep writes off unless you need them. The `add_comment` description tells the model to show the user the exact text and get their agreement before posting.
- **Path safety.** Issue IDs are URL-encoded before they are put into request paths. Retries apply to reads only. A failed `POST` is never resent, so a timeout can't produce duplicate comments.

## Design decisions

- **Official SDK.** The server is built on the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) v2. In v2 the FastMCP class is called `MCPServer`, with the same decorator API. Tool parameters use `Annotated[..., Field(description=...)]`, so every argument has a description in the JSON schema that the model reads.
- **A pure SLA module.** `sla.py` has no I/O and takes the clock as an argument (`as_of`), so every edge case can be tested with fixed timestamps. It converts everything to UTC first. Python subtracts two datetimes that share a tzinfo by wall-clock time, which would make a pause across a DST change an hour too long. A test covers that case and fails without the conversion.
- **Breach time includes pauses, and calendar days are local.** "Due today" and the overdue bands use the breach time, not the raw due date. Otherwise a ticket that sat in Pending live would show up as overdue even though its clock was stopped. Days are counted by local calendar date, because "8 days overdue" means dates on a wall calendar, not multiples of 24 hours.
- **One backend interface, two implementations.** `Backend` is a small `Protocol` with methods for search, get, state history, open-with-due-date and comment. The mock and the REST client both implement it, and tests can swap in a spy. The tool layer (`OpsService`) has no knowledge of HTTP.
- **REST client details.** Every call sends an explicit `fields=` parameter, because YouTrack returns only the attributes you ask for. Results are paginated with `$top`/`$skip` in pages of 100. State history comes from `/api/issues/{id}/activities?categories=CustomFieldCategory`, filtered to the state field. Errors are mapped to readable messages: 401 and 403 mean token or permission problems, 400 means a bad query (including YouTrack's own `error_description`), 404 means the issue is missing, and 429 or 5xx mean YouTrack is unavailable. There is one retry for reads on 502, 503, 504 and timeouts. The tests run against `httpx.MockTransport`. They have not been run against a live instance as part of this repo's CI.
- **Bounded concurrency.** `list_due_and_overdue` needs every candidate issue's state history. It fetches them in parallel with a limit of 8 requests at a time, which keeps the report fast without flooding a self-hosted instance.
- **Output kept small.** Results are trimmed summaries with explicit `truncated` and `omitted` counters, so the model knows when it is seeing only part of an issue.
- **The mock is a real backend.** It supports a useful subset of YouTrack query syntax (field filters with braces and comma lists, `#Unresolved`, `has:`, free text). The demo and the tests exercise the same tool code that runs against YouTrack.

### Known limits

- Only the `State` history counts as a pause. A separate "paused minutes" custom field, or business-hours calendars, are not supported.
- The mock query language is a subset. Unsupported syntax is treated as free text rather than raising an error.
- The REST paths and `fields` follow the YouTrack REST API documentation. The tests check that requests are shaped correctly, but not how a specific YouTrack version behaves.

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest
```

CI runs the same checks on Linux with Python 3.11, 3.12 and 3.13, and on Windows with Python 3.12.

## License

[MIT](LICENSE) © Syed Ansar Ahmed

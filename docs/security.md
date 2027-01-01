# Security

This is a single-user tool for your own machine. The goal: nothing outside your user account can drive
it, nothing it exposes runs arbitrary code, it never touches Claude credentials, and every change is
recorded.

## What it never does

- Read, copy or forward Claude Desktop or Claude Code credentials, OAuth tokens, or their auth storage.
- Intercept Desktop traffic or call undocumented Desktop APIs.
- Use your Claude credentials itself. The session backend relays what Claude writes in your chat.
  The headless backend runs the official `claude` CLI, which authenticates itself with its own login
  or the `setup-token` token you configure. The gateway never calls Anthropic with your credentials.
- Desktop detection only checks that the install folder exists; it doesn't open anything inside it.

## Files

- On Linux and macOS, `~/.claude-companion` is readable only by you (mode 700) and so is the token (600).
  Folders made by an older version are corrected at the next start. On Windows, your profile folder's own
  permissions apply.

## Network

- The gateway binds to `127.0.0.1` and refuses to start on another address unless
  `COMPANION_ALLOW_NON_LOCAL_BIND=true`.
- Requests with a non-local `Host` header get 403. This blocks DNS-rebinding attacks from web pages.
- Every endpoint except `/api/health` needs the 256-bit random token in
  `~/.claude-companion/gateway.token`, compared in constant time. A web page can't read that file, so
  it can't call the gateway.
- The dashboard binds to `127.0.0.1`. It reads the token on the server only; the browser never sees it.
  Its mutations are Next.js server actions, which check the request origin.

## Code execution

- No MCP tool or API endpoint runs shell commands or code you pass it.
- Agents run commands, but only commands listed in `agents.toml`, a file you edit yourself. Tools can
  list and run registered agents and can never add or change one. Commands run without a shell.
- Agent processes don't get the gateway's provider keys (every `COMPANION_*` variable is stripped,
  except the run's own contract variables). Timeouts and cancels kill the whole process tree.
- Workflows and scorers are selected by name from fixed lists. Regex patterns are capped at 200
  characters and input at 20,000 characters.
- Inputs are validated with Pydantic models and JSON Schemas (types, lengths, ranges, unknown fields
  rejected for dataset items).

## Permissions and oversight

- Gateway switches: write, execute, paid calls, a per-run budget, and MCP approvals (see
  [configuration](configuration.md#permissions)). They apply to every client.
- Claude Code itself asks before each tool call unless you allow it.
- Human approvals in workflows can only come from the dashboard by default, so Claude can't approve
  its own output.
- The audit log records dataset versions, experiments, runs, agent runs, workflows, task submissions
  and cancellations, with the actor (`mcp`, `dashboard`, `api`). View it on the Settings page or at
  `/api/audit`.

## Headless backend

- `claude -p` runs with no built-in tools, no MCP servers, no settings sources, an empty working
  folder and no saved session, so a request can't make it read files, run commands or reach your MCP
  servers. It can only produce the `{content, tool_calls}` JSON, and tool calls are checked against
  the tools your agent offered. Your agent runs those tools itself.
- The system prompt and tool definitions reach the CLI in a temporary file that only you can read and that is
  deleted after the call; the conversation goes in on stdin. Only the tool names and the model id are
  command-line arguments. The gateway never starts a `.cmd` or `.bat` file, because `cmd.exe` would run
  commands hidden in an argument. For an npm install on Windows it starts the `claude.exe` behind `claude.cmd`.
- `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_SIMPLE` and the
  gateway's `COMPANION_*` settings are removed from its environment.
- `COMPANION_CLAUDE_OAUTH_TOKEN` grants access to your Claude subscription. Keep it in the git-ignored
  `.env` and treat it like a password. Don't use it to serve other people.

## Serving agents you don't fully trust

Everything in a bridge request is untrusted text: the agent's prompt, and any web page, log or document
it read. It can contain instructions aimed at the Claude that answers. What limits the damage is which
tools that Claude has.

| | `/serve-agent-parallel` | `/serve-agent` |
|---|---|---|
| Who reads the request | A `model-responder` helper | The same kind of helper |
| Tools it has | Only claim, read, extend and answer a bridge request | The same |
| Requests per helper | One | Up to 10, so text in one could influence the answer to a later one |
| Use it for | Any agent | Your own agents, with input you trust |

- **Never give `model-responder` a shell, file, web or other MCP tool.** A malicious request could then
  use it on your machine. A test fails if the shipped helper gets any tool beyond the bridge ones.
- If you ask a chat to answer requests itself, without a helper, it reads them with everything your session can do,
  including shell and files. Keep Claude Code's permission prompts on then.
- A helper can still be talked into a wrong answer. That answer only goes back to the agent that asked,
  so treat it like any model output: your agent decides what its tools may do.
- Anyone with the gateway token can use your Claude plan, up to the
  [usage limits](configuration.md#usage-limits). Don't share it.

## What is stored, and for how long

| Where | What | Kept |
|---|---|---|
| `companion.db` | Full text of each `claude-session` request and answer | Until you delete it, unless you set `COMPANION_BRIDGE_RETENTION_DAYS` |
| `companion.db` | Prompts, tool results and answers of every `nokey run`, whichever model answered | The same setting |
| `companion.db` | The command, folder, counts and timings of every `nokey run` | Until you delete it |
| Files you made with `nokey save` or `nokey show --html` | The full text of that run | Until you delete them |
| `companion.db` | Counts, timings, agent names, tags, tool names, token estimates | Until you delete it |
| `companion.db`, `agent_runs/`, `reports/` | Evaluation inputs, outputs and trajectories | Until you delete them |
| `~/.claude/projects/` | Claude Code's own transcripts of the chats and helpers that answered, including the request text | Set by Claude Code, not by this project |

- `COMPANION_BRIDGE_RETENTION_DAYS=0` removes a bridge request's text as soon as it finishes. `7` removes
  it after 7 days, including requests already stored. Counts and timings stay, so stats keep working.
- Removed text is overwritten in the SQLite file, but a copy can stay in `companion.db-wal` for a while,
  and in any backup you made.
- The setting doesn't touch evaluation data or Claude Code's transcripts. For those transcripts, see
  `cleanupPeriodDays` in Claude Code's settings.
- `claude-headless` requests are stored only as part of a `nokey run`, and the CLI is told not to save a session.

## Secrets

- Provider keys live in `~/.claude-companion/.env`, are held as secret strings, and are never returned
  by any endpoint (a test checks that the provider listing doesn't contain them).
- `.env` is git-ignored. If you copy the gateway token into a project's `.env`, keep it git-ignored too.

## Known limits

- Any process running as your user can read the token file and call the gateway, as with any local
  developer tool.
- The `X-Companion-Actor` header is set by the client. The approval rule is a guardrail against Claude
  approving its own work through MCP, not a boundary against code running as you.
- Answers that come through the bridge are written by Claude in your chat. Review what your agent does
  with them, as you would with any model output.

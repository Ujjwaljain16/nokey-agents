# Troubleshooting

Start with the doctor. (No `companion` command? Run `uv tool install --editable .` in this repository.) It checks the install, token, port, gateway, MCP server and project, and prints the
fix for each problem:

```powershell
nokey doctor
```

## The gateway hangs

Any companion tool call replaces it: if the gateway holds its port but doesn't answer for 15 seconds, the
MCP server stops it and starts a new one. To do it by hand:

```powershell
nokey doctor --restart
```

Requests being served at that moment are lost. Only a process confirmed to be this gateway is stopped, so
with another program on the port you get a message instead.

## 429 `daily_limit` or `rate_limit`

A [usage limit](configuration.md#usage-limits) protects your Claude plan. Check that the agent isn't in a
loop before you raise it.

## The `companion` tools don't show up in the Code tab

- The session must be started in this repository, or in a project whose `.mcp.json` lists `companion`.
- Claude Code asks once to allow project MCP servers. If you declined, re-enable it from Claude Code's
  MCP settings (`/mcp`).
- `uv` must be on the PATH that Claude Desktop sees. Check with `uv --version` in a new terminal.

## New or changed tools are missing after updating the code

After a `git pull`, run `uv sync`, then `nokey doctor --restart`.

A running session keeps the MCP server it started with. Reconnect `companion` (`/mcp` → reconnect) or
start a new session.

## "gateway not reachable at http://127.0.0.1:8765"

- With `COMPANION_AUTOSTART=false`, start it yourself: `uv run companion-gateway`.
- Otherwise the gateway the MCP server started died. Look at `~/.claude-companion/gateway.log`. The
  next tool call starts a new one (older versions of the MCP server didn't; reconnect it).
- Port 8765 in use by something else: set `COMPANION_PORT` for the gateway, the MCP server (in
  `.mcp.json` `env`) and the dashboard.

## The gateway stops when the Code session ends

A gateway started by the MCP server can be killed together with it: MCP clients stop the server's
process tree on exit. Waiting evaluations and workflows resume after a restart; running ones are
marked failed. Run `uv run companion-gateway` yourself when you need it to stay up, for example for the
dashboard or long agent runs.

## My agent's call through the bridge hangs, then returns 504

Nobody was serving. Ask Claude to "serve my agent" before or while the agent runs. Raise
`COMPANION_BRIDGE_TIMEOUT_S` if you need more than 900 s, and set your client's own timeout at least
as high.

## My agent got two answers / Claude saw the same request twice

The client retried. Set `max_retries=0` (OpenAI, Anthropic SDKs) for the bridge.

## `claude-headless` returns 503 "claude CLI is not signed in"

Run `claude setup-token` in a normal terminal (not inside Claude Desktop), put the token in
`~/.claude-companion/.env` as `COMPANION_CLAUDE_OAUTH_TOKEN`, restart the gateway, and run
`uv run companion-headless-check`. If a fresh token still gets 401, that's a known Claude Code issue
with `setup-token` tokens. Fall back to the session paths or an API key.

## `claude-headless` returns 503 "claude CLI not found"

Install Claude Code so `claude` is on PATH, or set `COMPANION_CLAUDE_BIN` to the executable.

## `claude-headless` returns 503 "is a batch file"

`claude` on your PATH is a `.cmd` or `.bat` file, and the `claude.exe` it starts wasn't found next to it. Set
`COMPANION_CLAUDE_BIN` to the full path of `claude.exe`.

## `claude-headless` returns 502 "unusable reply twice"

The CLI's reply didn't fit the `{content, tool_calls}` schema, or it named a tool you didn't offer,
on both tries. Check that your tool definitions have names and JSON-schema parameters.

## Answering fails with `expired` or `already_answered`

`expired` (HTTP 410): the agent hung up or timed out before the answer came, so nothing can be delivered.
Raise the agent's own client timeout if it happens often. `already_answered` (HTTP 409): another helper's
answer was delivered first. Don't retry either one.

## Two helpers answered the same request

They can't: requests are claimed atomically. A claim that isn't answered within
`COMPANION_BRIDGE_CLAIM_TTL_S` is handed out again, so if a helper is very slow, have it call
`extend_model_request`, or raise that value.

## Bridge returns 401

The API key must be the contents of `~/.claude-companion/gateway.token` (no newline), not an Anthropic
key.

## Agent run items fail with "agent exited with code N without writing a result"

The agent crashed before writing `COMPANION_RESULT_FILE`. Look at `stderr_tail` in the item (dashboard
run page, `analyze_failures`) or at `~/.claude-companion/agent_runs/<run>/<item>/`. Using `ca.run(...)`
from the helper always writes a result, including the traceback.

## Agent run items time out

Raise `timeout_s` in `agents.toml`. If the agent uses the bridge, remember that every model call waits
for Claude, so allow a few seconds per call.

## "agent 'x' is not registered"

Check the path that `list_agents` reports, and the TOML syntax (`GET /api/agents` shows parse
errors). Names allow letters, digits, `_`, `.` and `-`.

## `uv sync` fails: "failed to remove file ... companion-mcp.exe ... used by another process"

A Code session started with an older `.mcp.json` holds the executable open. Close those sessions and run
`uv sync` again. The current `.mcp.json` doesn't use that file, so new sessions don't cause this.

## "database is locked"

Fixed with a 30 s SQLite lock timeout. If it still happens under heavy parallel agent runs, lower
`parallel` or switch to Postgres.

## Dashboard says "Gateway unavailable"

Start the gateway. The dashboard and gateway must agree on `COMPANION_HOME` (token location) and
`COMPANION_PORT`.

## Costs show as "unknown"

The model has no price entry. Add it with `COMPANION_PRICING_FILE`. Bridge calls are always $0, and
their tokens are estimates.

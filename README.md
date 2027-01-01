# NoKey Agents

**Build AI agents with the Claude Code you already have. No API key.**

You have an agent. It wants `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`, and you don't have one. Put
`nokey run` in front:

```
nokey run python my_agent.py
```

![An agent fails without an API key, then runs with nokey run while Claude Code answers its model calls](docs/images/demo.gif)

<sub>A real run of [trip_agent.py](examples/agents/trip_agent.py), redrawn for readability with the waits shortened.</sub>

Your agent runs unchanged, and the Claude Code session you're already signed in to answers its model
calls, including tool calls. It works with the OpenAI and Anthropic SDKs, and most frameworks built on them.

It's for building and testing your own agents on your own machine. It runs on your Claude plan, so it isn't
free, unlimited or meant for production.

## Find out what breaks your agent

```
nokey crashtest python trip_agent.py
```

![nokey crashtest breaks the sample agent in seven ways: it survives four and crashes on bad arguments, broken JSON and an empty answer. nokey show then explains one crash](docs/images/crashtest.gif)

<sub>A real result for the sample agent, redrawn for readability with the command, waits and long lines shortened.</sub>

It runs your agent once normally and once per fault, and your tools really run each time, so use test data.

Every model call goes through your machine, so you can also:

| | |
|---|---|
| `nokey run --step` | See each answer before your agent does, and edit it |
| `nokey replay --from 3` | Run again with saved answers, then live from step 3 |
| `nokey explain` | Ask Claude where the run went wrong |
| `nokey save` | Turn a run into a test that needs no key and no model |

All of it: [debug your agent](docs/debugging.md).

## Common questions

**Does Claude Code have to stay open?** Yes. One chat running `/serve-agent` answers the calls, so keep it
open. To run without a chat, use the [`claude-headless`](docs/model-backends.md) model after one
`claude setup-token`.

**How do I connect my Claude account?** You don't. Be signed in to Claude Desktop and run `nokey setup`. This
tool never sees your login.

**Can I use it as the API for my own app?** Yes, while the app runs on your machine and you are the one using
it.

**Can other people use that app?** No. The gateway only listens on your machine, and Anthropic doesn't allow
developers to route their users' requests through a Claude plan. Rate limits don't change that. Use a real
API key once others use it; your agent's code stays the same.

## Get started

You need [uv](https://docs.astral.sh/uv/), Git, and Claude Desktop with the Code tab, signed in.

**1. Install**

```powershell
git clone https://github.com/Ujjwaljain16/nokey-agents.git
```

```powershell
cd nokey-agents
```

```powershell
uv sync
```

```powershell
uv tool install --editable .
```

```powershell
nokey setup
```

**2. Let Claude answer.** In Claude Desktop, open the **Code** tab in this folder, allow the `companion`
server when asked, and type:

```
/serve-agent
```

**3. Run an agent**, in a terminal:

```powershell
nokey run uv run --no-sync python examples/agents/trip_agent.py
```

You'll see each model call arrive in the chat and get answered. Then try your own agent, from any folder.

Stuck? `nokey doctor` checks everything and prints the fix. The [quickstart](docs/quickstart.md) has the
same steps with more detail.

## How it works

```
your agent ──normal OpenAI / Anthropic request──▶ gateway on 127.0.0.1 ──▶ Claude in your Code session
           ◀────────normal API response────────── gateway              ◀── its answer or tool calls
```

`nokey run` starts a small local gateway and sets the SDKs' base URL and key for that one process. The
gateway holds each request until Claude, in your chat, answers it through MCP.

It never reads, copies or forwards your Claude login. There is no hidden API: Claude answers in a chat you
can watch.

## What works

| | |
|---|---|
| OpenAI Chat Completions, OpenAI Responses and Anthropic Messages | Yes, in Python and JavaScript, including the OpenAI Agents SDK |
| Tool calls, several at once, forced tool choice | Yes; arguments are checked against your schema |
| Streaming | Yes. In a chat the whole answer arrives at once; `claude-headless` sends plain text as it's written |
| Structured output | Yes; answers that don't match your JSON schema go back to Claude to fix |
| Images | Yes, when sent inline (base64), in a chat. Web links aren't fetched |
| Audio, documents, embeddings, OpenAI's hosted tools | No |
| Speed | Seconds per call. With parallel helpers, typically 17 s |
| Size | Up to 200,000 characters per request |

Details: [what's supported](docs/session-bridge.md#whats-supported).

If your code sets its own `base_url` or `api_key`, change those two lines instead: see
[connect an agent](docs/session-bridge.md#connect-an-agent).

## Which way to run it

| You want to | Use |
|---|---|
| Build or debug an agent, at the lowest cost to your plan | `/serve-agent` |
| Get independent answers, for evaluations or agents you don't trust | `/serve-agent-parallel` |
| Run unattended on your Claude plan | model `claude-headless`, after one `claude setup-token` |
| Ship to other people, run CI, or go to production | **A real API key.** Your agent's code stays the same |
| Run bulk jobs for free, offline | Ollama |

Trade-offs, billing and setup: [model backends](docs/model-backends.md).

## Before you rely on it

- **It uses your plan.** It stops at 1,000 requests a day, 30 a minute and 8 at once, so a looping agent
  can't burn through it. [Change the limits](docs/configuration.md#usage-limits).
- **Requests are untrusted text.** For agents you didn't write, use `/serve-agent-parallel`: each
  request gets its own helper, which can't touch your files or shell. [Why this matters](docs/security.md#serving-agents-you-dont-fully-trust).
- **Prompts are stored on your machine** until you delete them, or for as long as you choose.
  [What is stored](docs/security.md#what-is-stored-and-for-how-long).
- **Personal use only.** Don't share your plan or build a product on it. Check that your use fits
  Anthropic's current terms.

## Also included

- **[Agent evaluations](docs/agent-runner.md):** run your agent over a dataset, score its answers and tool
  use, compare versions, and see why items failed.
- **[Datasets, scorers and judges](docs/evaluations.md):** 11 built-in scorers, plus Claude or any provider as
  a judge.
- **[Workflows](docs/workflows.md):** a LangGraph example with human approval.
- **Dashboard:** runs, traces, usage and approvals at `http://127.0.0.1:3765`
  ([setup](dashboard/README.md)).
- **[30 MCP tools](docs/mcp-tools.md)**, so you can ask Claude to do any of this in the chat.

## Docs

- **Start:** [Quickstart](docs/quickstart.md) · [Troubleshooting](docs/troubleshooting.md)
- **Run agents:** [Debugging](docs/debugging.md) · [Model backends](docs/model-backends.md) · [Session bridge](docs/session-bridge.md) ·
  [Security](docs/security.md) · [Configuration](docs/configuration.md)
- **Evaluate agents:** [Agent runner](docs/agent-runner.md) · [Evaluations](docs/evaluations.md) ·
  [Workflows](docs/workflows.md)
- **Internals:** [Architecture](docs/architecture.md) · [MCP tools](docs/mcp-tools.md) · HTTP API at
  `http://127.0.0.1:8765/docs` while the gateway runs

## Development

```powershell
uv run --no-sync python -m pytest -q
```

```powershell
cd dashboard; pnpm install; pnpm test; pnpm lint; pnpm build
```

The tests use the real OpenAI and Anthropic SDKs, a real MCP server process and real agent processes.

| Folder | What's in it |
|---|---|
| `src/companion/` | Gateway, MCP server, bridge, agent runner, the `nokey` command |
| `examples/agents/` | Sample agents |
| `sdk/` | Python and TypeScript helpers for evaluated agents |
| `dashboard/` | Next.js dashboard |

NoKey Agents is an independent project. It isn't made or endorsed by Anthropic.

## License

[MIT](LICENSE)

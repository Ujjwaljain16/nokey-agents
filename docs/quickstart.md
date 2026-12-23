# Quickstart: run a sample agent on Claude

One page, no API key. You'll run a small travel agent that uses two tools, with Claude in your Claude
Code session as its model.

You need [uv](https://docs.astral.sh/uv/), and Claude Desktop with the Code tab, signed in.

## 1. Install and check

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

The `uv tool install` line makes the `companion` command work in every folder. If your terminal can't find it,
run `uv tool update-shell` and open a new one.

`setup` starts the gateway and runs the doctor. Every line should say `ok`; anything else comes with its
fix.

## 2. Start serving

1. In Claude Desktop, open the **Code** tab and start a session in the `nokey-agents` folder.
2. Allow the `companion` server when asked.
3. Type `/serve-agent`.

That chat is now the model. Leave it open.

## 3. Run the agent

In a terminal, in the same folder:

```powershell
nokey run uv run --no-sync python examples/agents/trip_agent.py "How far is Paris from Berlin by road, in miles?"
```

The chat answers three model calls: look up the distance, convert it, and reply. Each takes a few
seconds, then the agent prints its answer, about 545 miles, with the tool calls it made.

[examples/agents/trip_agent.py](../examples/agents/trip_agent.py) is a normal
OpenAI-SDK agent.

## 4. Use your own agent

Put `nokey run` in front of its normal command, from its own folder:

```powershell
nokey run python my_agent.py
```

That's all for most agents that use the OpenAI or Anthropic SDK. `nokey run` sets `OPENAI_BASE_URL`, `OPENAI_API_KEY`,
`ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` for that one process, and any model id works. Your real keys, if
you have them, aren't used. If no chat is serving, it tells you after 15 seconds.

If your code sets its own URL or key, those win, so change them there:

```python
from pathlib import Path
from openai import OpenAI

token = (Path.home() / ".claude-companion" / "gateway.token").read_text().strip()
client = OpenAI(base_url="http://127.0.0.1:8765/v1", api_key=token, timeout=900, max_retries=0)
# then use model="claude-session"
```

To serve from another project's folder, connect it once. This adds `companion` to its `.mcp.json` and
copies the serve commands, without overwriting your files:

```powershell
nokey setup D:\path\to\your-project
```

Before you serve an agent you didn't write, read
[Serving agents you don't fully trust](security.md#serving-agents-you-dont-fully-trust).

## If something goes wrong

Run the doctor first. It checks the install, token, port, gateway, MCP server and project:

```powershell
nokey doctor
```

| You see | Do this |
|---|---|
| The agent still asks for a key, or calls the real API | Its code sets its own URL or key. Change them as in step 4 |
| `404 ... Responses API isn't supported` | Switch the agent to Chat Completions. In the OpenAI Agents SDK: `set_default_openai_api("chat_completions")` |
| The agent hangs | No chat is serving. Type `/serve-agent` in the Code session |
| `401` | The API key must be the contents of `~/.claude-companion/gateway.token` |
| `429 daily_limit` or `rate_limit` | A [usage limit](configuration.md#usage-limits) was reached. Check that the agent isn't looping |
| `504` | Nobody answered within 900 s. Start serving, then run the agent again |
| Tools missing in the chat | Type `/mcp` and allow or reconnect `companion` |

More: [troubleshooting.md](troubleshooting.md).

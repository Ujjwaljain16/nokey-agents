# Session model bridge

Run an agent you are building on Claude, through your signed-in Claude Desktop Code session, with no
API key. This page covers the `claude-session` backend and the wire formats shared by all backends.
For parallel helpers and the headless `claude -p` backend, and for choosing between them, see
[model-backends.md](model-backends.md).

## How it works

```
your agent ──POST /v1/chat/completions or /v1/messages──▶ gateway ──session task──▶ Claude in the Code tab
           ◀────────────── normal API response ────────── gateway ◀─answer_model_request─┘
```

1. Your agent sends a normal OpenAI- or Anthropic-format request to the gateway.
2. The gateway parks it and holds the HTTP request open.
3. Claude, asked to "serve my agent", calls `wait_for_model_request`, sees the system prompt, messages
   and tools in a normalized form, and replies with `answer_model_request`: text, tool calls, or both.
4. The gateway turns that into a standard API response, including tool-call IDs and the stop reason,
   and your agent continues.

Nothing here touches Claude credentials. The gateway never calls Anthropic; it only relays what Claude
writes in your chat.

## Connect an agent

The easy way is `nokey run python my_agent.py`, which needs no code changes. It sets the values below as
environment variables for that process. To set them in your code instead:

| | OpenAI format | Anthropic format |
|---|---|---|
| Base URL | `http://127.0.0.1:8765/v1` | `http://127.0.0.1:8765` |
| Endpoint | `POST /chat/completions`, `GET /models` | `POST /v1/messages` |
| API key | contents of `~/.claude-companion/gateway.token` | same, as `x-api-key` or `Authorization: Bearer` |
| Model | `claude-session` (any id is accepted) | same |

Optional headers: `X-Agent-Name` labels the requests in traces; `X-Companion-Tag` links calls to an
agent-runner item (the helper in `sdk/` sets it for you).

```python
from pathlib import Path
from openai import OpenAI

token = (Path.home() / ".claude-companion" / "gateway.token").read_text().strip()
client = OpenAI(base_url="http://127.0.0.1:8765/v1", api_key=token,
                default_headers={"X-Agent-Name": "my-agent"}, timeout=900, max_retries=0)
```

```python
import anthropic
client = anthropic.Anthropic(base_url="http://127.0.0.1:8765", api_key=token, timeout=900, max_retries=0)
```

With LangChain: `ChatAnthropic(model="claude-session", base_url="http://127.0.0.1:8765", api_key=token)`,
or `ChatOpenAI(model="claude-session", base_url="http://127.0.0.1:8765/v1", api_key=token)`. Any
framework that lets you set a base URL works the same way.

Set a long timeout (the default wait is 900 s) and turn off client retries. A retry sends a second,
duplicate request that Claude would also have to answer.

## Serve it

In the Code tab run `/serve-agent`. A helper loops `wait_for_model_request` → `answer_model_request` until no
request arrives, and a new one takes over after 10 requests. For independent, parallel answers use
`/serve-agent-parallel` instead. While the queue is empty, both run `python -m companion.bridge_wait` in
the background and Claude sleeps until it exits, so waiting costs no model turns.

To see one investigation's requests as a group, send its id in the `X-Companion-Tag` header; it appears
in `watch_model_requests`.

Then run your agent. Try the examples:

```powershell
nokey run uv run --no-sync python examples/agents/trip_agent.py "How far is Paris from Berlin by road, in miles?"
```

```powershell
uv run python examples/agents/anthropic_sdk_agent.py
```

## What's supported

| Feature | Status |
|---|---|
| Text replies | yes |
| Tool calling, including several calls in one reply | yes; the gateway rejects tool names the request didn't offer and arguments that don't match the tool's schema |
| Tool results / multi-turn history | yes; normalized for Claude as `role: tool` messages |
| Streaming (`stream: true`) | yes, as valid SSE in every format. From a chat, the whole answer arrives at once. `claude-headless` sends plain text as it's written; with tools or a JSON format it waits, to check the answer first |
| `tool_choice` | enforced in every format: `none`, `required`/`any`, and one named tool |
| Structured output (`response_format`) | checked: an answer that isn't valid JSON, or doesn't match the schema, goes back to Claude with the reason |
| Images | PNG, JPEG, GIF and WebP sent inline as base64, up to 10 of 5 MB each. Web links aren't fetched, and Claude is told so. Not with `claude-headless` |
| Documents, audio | **not supported**: replaced with a mark, so the model knows something is missing |
| `max_tokens`, `temperature`, `stop` | `max_tokens` is shown to Claude but not enforced; the others are ignored |
| Thinking blocks in the history | dropped |
| Token usage | returned, but **estimated** (characters / 4); no cache fields |
| Cost | recorded as $0 (runs on your Claude plan) |
| OpenAI Responses API | yes, with function tools, structured output, streaming and `previous_response_id` (the last 200 responses, until the gateway restarts). Hosted tools such as `web_search`, `background` and `conversation` get an error |
| Embeddings, prompt caching, `count_tokens`, batches | not supported |

## Limits

- **Speed:** each call is one turn in the chat, typically a few seconds. With parallel helpers, a typical
  answer took 17 s and the slowest 5% over 41 s, across 870 real requests; that includes waiting for a
  helper to start. `/serve-agent` starts a
  helper once per 10 requests; `/serve-agent-parallel` starts one for every request. Requests are claimed, so
  no two servers answer the same one.
- **Someone has to serve:** with no session serving, a request waits up to `COMPANION_BRIDGE_TIMEOUT_S`
  (900 s), then gets a 504.
- **One model per serving chat:** every `claude-session` answer comes from the model that chat or its
  helpers run on, whatever model id you send. To pick a model per request, use `claude-headless/<model>`.
- **Usage limits:** 1,000 requests a day, 30 a minute and 8 at once by default, then HTTP 429. See
  [configuration](configuration.md#usage-limits).
- **Size:** a request's messages plus tools are capped at 200,000 characters (HTTP 413 above that).
- **Disconnects:** if your agent gives up on a request, the gateway expires it and Claude never sees
  it.

Good uses: building and debugging an agent, recording test cassettes, small agent-runner evaluations.
For bulk runs, use a provider key or a local model (Ollama) through the same agent code.

## Where to see it

Each bridge call is an execution of kind `model_request`, with a `bridge.model_request` span. It shows
up in the dashboard's Traces and Usage pages, with provider `claude-session`.

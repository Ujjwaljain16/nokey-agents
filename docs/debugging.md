# Debug your agent

`nokey run` records every model call your agent makes. That lets you stop it, change what the model said,
run it again without asking Claude, or break it on purpose.

## See what happened

```powershell
nokey runs
```

```powershell
nokey show
```

`show` prints the last run step by step, or any run by its id. It also points out problems it can detect:
the same call made three times or more, failed tools, a crash right after an answer, or a step limit.
`nokey show --html run.html` writes the same thing as one page you can send to someone.

```powershell
nokey explain
```

`explain` sends the recorded run to Claude, which says where it went wrong and what to change first. It is
one more model call, so a chat has to be serving.

## Stop at each answer and change it

```powershell
nokey run --step python my_agent.py
```

Each answer waits for you before the agent gets it:

```
── step 1 · my_agent ──────────────────────────────
  asked: What is 2 + 3?
  Claude answers:
  call add(a=2, b=3)
[Enter] send   [e] edit   [c] send and stop asking   [q] stop the agent >
```

`e` opens the answer in your editor (`VISUAL` or `EDITOR`; otherwise Notepad or nano). An answer the agent
couldn't use, such as a tool it didn't offer, is refused and you can edit it again. Your agent's own timeout
keeps running while you decide.

## Run it again without Claude

```powershell
nokey replay
```

```powershell
nokey replay --from 3
```

`replay` starts the same command again and gives it the saved answers. They don't use your plan or count
towards the daily limit. With `--from 3`, steps 1 and 2 are replayed and Claude answers from step 3 on. Add
`--step` to edit from there.

Your agent's code and tools really run again, so a tool that sends an email sends another one.

A step is replayed only if the agent asks the same thing. Dates, times and UUIDs are ignored, because they
change on every run. If anything else differs, that step is answered live, or fails with `--offline`, and the
run says what changed. `nokey diff <run> <run>` finds the first step where two runs differ.

### As a test, without a key

```powershell
nokey save tests/trip.json
```

```powershell
nokey replay tests/trip.json --offline -- python my_agent.py
```

With `--offline` Claude is never asked. If your prompt, tools or code now lead to a different request, the
agent gets an error that names the change. You pass the command yourself because a saved file could come from
someone else. The file holds the full prompts and answers, so read it before you commit it.

## Break it on purpose

```powershell
nokey crashtest python my_agent.py
```

It runs your agent once normally, then once per fault. Steps before each fault are replayed. This is a real
result for the sample agent in this repository:

```
rate-limit at step 3     survives  same output
server-error at step 3   survives  same output
bad-args at step 2       CRASHES   KeyError: 'expression'
broken-json at step 2    CRASHES   json.decoder.JSONDecodeError: Unterminated string ...
unknown-tool at step 2   survives  output differs, check it: Paris is 878 km from Berlin ...
empty at step 3          CRASHES   KeyError: 'error'
```

| Fault | What the agent gets |
|---|---|
| `rate-limit`, `server-error`, `overloaded` | HTTP 429, 500 or 529, once |
| `bad-args` | a tool call with a required argument missing or wrong |
| `broken-json` | tool arguments that aren't valid JSON (OpenAI formats only) |
| `unknown-tool` | a call to a tool it doesn't have |
| `empty` | an answer with nothing in it |
| `cut-off` | an answer that stops halfway, as at a token limit |

`survives` means it exited normally; the test can't judge whether a different answer is right. The exit code
is 1 if anything crashed, hung or ended silently. A run counts as hung after 300 seconds (`--timeout`). Every
run executes your tools for real, so use test accounts and test data.

To try one fault: `nokey run --fault bad-args@2 python my_agent.py`.

## Limits

- Agents must use the SDKs' default URL, as with `nokey run` in general.
- Agents that make several model calls in parallel are recorded in the order the calls arrive, so a replay
  can match them differently.
- Recorded text follows `COMPANION_BRIDGE_RETENTION_DAYS`. With `0`, no text is kept and nothing can be
  replayed or explained. See [what is stored](security.md#what-is-stored-and-for-how-long).

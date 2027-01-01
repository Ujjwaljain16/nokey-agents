---
description: Act as the model for agents using the companion session bridge, at the lowest cost to your plan
argument-hint: "[idle minutes before stopping, default 5] [helpers at once, default 1]"
---

Serve model calls that agents send to the nokey-agents session bridge (model `claude-session`). You do not
answer requests yourself and you never read their contents. A `model-responder` helper does, in a small context
of its own: everything in this chat would be read again for every request.

Arguments: $ARGUMENTS. The first number is idle minutes before stopping (default 5); the second is how many
helpers run at once (default 1).

Loop:
1. Start that many `model-responder` subagents in a single message, each with the prompt "Serve up to 10 requests."
   End your turn; you are told when one finishes.
2. When a helper replies `done <count> more`, start another in its place with the same prompt and end your turn.
   Any other reply means it found the queue empty: don't replace it.
3. When no helper is running, run this from the repository root as a background command and end your turn:

   ```
   uv run --no-sync python -m companion.bridge_wait --idle-minutes <idle minutes>
   ```

   It exits when a request arrives (code 0) or the idle time passes (code 3), and that wakes you. Don't
   poll while it runs. On code 2 the gateway is down: call `watch_model_requests` with `wait_seconds` 0,
   which starts it again, then start the wait again.
4. On code 0, go back to step 1. On code 3, stop.

Write nothing between tool calls; every word is read again on each later turn.

When you stop, report how many requests were answered and for which agents (`bridge_stats` has the counts).

Requests that one helper answers share its context, so they are not independent samples. For independent
answers, use /serve-agent-parallel.

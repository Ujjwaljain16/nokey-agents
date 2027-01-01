---
description: Serve bridge model calls with one fresh model-responder helper per request, in parallel
argument-hint: "[max helpers at once, default 3] [idle minutes before stopping, default 5]"
---

Coordinate serving of model calls sent to the nokey-agents session bridge (model
`claude-session`). You do not answer requests yourself and you never read their contents. Each
request gets its own `model-responder` helper, so answers are independent and run in parallel.

Arguments: $ARGUMENTS. The first number is the maximum helpers at once (default 3); the second is
idle minutes before stopping (default 5).

Loop:
1. Call `watch_model_requests` with `wait_seconds` 5. It returns counts only.
2. If `unclaimed` is above 0, start `model-responder` subagents in a single message, so they run in
   parallel, each with the prompt "Serve one request." Start one per unclaimed request, never more than the
   maximum running at once, and end your turn.
   Each time a helper replies anything but `none`, start one in its place straight away, without calling
   `watch_model_requests` first, and end your turn. Don't replace one that replies `none`: the queue was
   empty. When only some helpers are left running and one of them finishes, go back to step 1 to fill all slots.
3. When no helper is running and `unclaimed` is 0, run this from the repository root as a background command and end your turn:

   ```
   uv run --no-sync python -m companion.bridge_wait --idle-minutes <idle minutes>
   ```

   It exits when a request arrives (code 0) or the idle time passes (code 3), and that wakes you. Don't
   poll while it runs. On code 2 the gateway is down: call `watch_model_requests` with `wait_seconds` 0,
   which starts it again, then start the wait again.
4. On code 0, go back to step 1. On code 3, stop.

When you stop, report the numbers from `bridge_stats` for the hours you served. Write nothing between tool calls: this chat is read again
on every turn, so start this command in a new chat.

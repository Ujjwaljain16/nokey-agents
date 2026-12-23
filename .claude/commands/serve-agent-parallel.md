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
   parallel, each with the prompt "Serve one request." Start one per unclaimed request, less any helper
   you started that hasn't claimed yet, and never more than the maximum running at once. Don't wait for
   the whole group: each time one helper finishes, go back to step 1 and fill the free slot. A helper
   that replies `none` found nothing to claim; that's fine.
3. If `unclaimed` is 0 and no helper is running, run this from the repository root as a background command and end your turn:

   ```
   uv run --no-sync python -m companion.bridge_wait --idle-minutes <idle minutes>
   ```

   It exits when a request arrives (code 0) or the idle time passes (code 3), and that wakes you. Don't
   poll while it runs. On code 2 the gateway is down: call `watch_model_requests` with `wait_seconds` 0,
   which starts it again, then start the wait again.
4. On code 0, go back to step 1. On code 3, stop.

When you stop, report the numbers from `bridge_stats` for the hours you served. Keep your own messages short; this loop can run for a long time.

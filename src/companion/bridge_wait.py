"""`python -m companion.bridge_wait`: block until the session bridge has an
unclaimed request, then exit. A serving chat runs it in the background and is
woken when it exits, so an idle queue costs no model turns.

Exit codes: 0 a request is waiting, 3 nothing arrived in time, 2 no gateway.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

from companion.config import get_settings


def wait(client: httpx.Client, idle_s: float, down_s: float = 60) -> tuple[int, dict]:
    deadline = time.monotonic() + idle_s
    last_ok = time.monotonic()
    while True:
        remaining = deadline - time.monotonic()
        try:
            r = client.get("/api/bridge/pending", params={"wait": max(0, min(remaining, 50))})
            if r.status_code == 401:
                return 2, {"error": "gateway rejected the token"}
            r.raise_for_status()
            last_ok = time.monotonic()
            body = r.json()
            if body["unclaimed"] and body.get("free_slots", 1):
                return 0, {"unclaimed": body["unclaimed"], "claimed": body["claimed"]}
        except httpx.HTTPError as e:
            # A gateway restart is normal, so allow it some time to come back.
            if time.monotonic() - last_ok > down_s:
                return 2, {"error": f"gateway not reachable: {type(e).__name__}"}
            time.sleep(min(2, down_s))
        if time.monotonic() >= deadline:
            return 3, {"unclaimed": 0, "idle": True}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--idle-minutes", type=float, default=5)
    args = p.parse_args()
    s = get_settings()
    url = os.environ.get("COMPANION_GATEWAY_URL", f"http://127.0.0.1:{s.port}")
    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {s.gateway_token()}"},
                      timeout=httpx.Timeout(65, connect=3)) as c:
        code, out = wait(c, args.idle_minutes * 60)
    print(json.dumps(out), flush=True)
    sys.exit(code)


if __name__ == "__main__":
    main()

"""Comparing model requests, and the fault names. Used by the gateway and by the `nokey` command, so it
imports nothing heavy: the command has to start at once."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

HTTP_FAULTS = {
    "rate-limit": (429, "rate_limit: injected by nokey to test your agent", {"Retry-After": "1"}),
    "server-error": (500, "server_error: injected by nokey to test your agent", {}),
    "overloaded": (529, "overloaded: injected by nokey to test your agent", {}),
}
TOOL_FAULTS = ("bad-args", "broken-json", "unknown-tool")

# Values that differ on every run without changing what the agent is asking.
_VOLATILE = [
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{32}\b"), "<hex>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"), "<date>"),
]


def canonical(req: dict) -> dict:
    """What has to be equal for a saved answer to fit. Tool call ids are random, so only their order counts."""
    ids: dict[Any, str] = {}

    def short(i: Any) -> str:
        return ids.setdefault(i, f"call{len(ids) + 1}")

    messages = []
    for m in req.get("messages") or []:
        m = dict(m)
        if m.get("tool_calls"):
            m["tool_calls"] = [{**c, "id": short(c.get("id"))} for c in m["tool_calls"]]
        if "tool_call_id" in m:
            m["tool_call_id"] = short(m["tool_call_id"])
        messages.append(m)
    images = req.get("image_hashes") or [hashlib.sha256(i["data"].encode()).hexdigest() for i in req.get("images") or []]
    return {"system": req.get("system") or "", "messages": messages, "tools": req.get("tools") or [],
            "tool_choice": req.get("tool_choice"), "response_format": req.get("response_format"), "images": images}


def _steady(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    for pattern, name in _VOLATILE:
        text = pattern.sub(name, text)
    return text


def fingerprint(req: dict) -> str:
    return hashlib.sha256(_steady(canonical(req)).encode()).hexdigest()


def first_change(old: dict, new: dict) -> str:
    """Says in one line where two requests start to differ."""
    a, b = canonical(old), canonical(new)
    if _steady(a["system"]) != _steady(b["system"]):
        return "the system prompt changed"
    if _steady(a["tools"]) != _steady(b["tools"]):
        before, after = {t["name"] for t in a["tools"]}, {t["name"] for t in b["tools"]}
        if before != after:
            return f"the tools changed: {', '.join([f'+{n}' for n in sorted(after - before)] + [f'-{n}' for n in sorted(before - after)])}"
        changed = [t["name"] for t, u in zip(a["tools"], b["tools"], strict=False) if _steady(t) != _steady(u)]
        return f"the definition of tool {', '.join(changed) or '(order)'} changed"
    for i, (m, n) in enumerate(zip(a["messages"], b["messages"], strict=False), 1):
        if _steady(m) != _steady(n):
            return f"message {i} ({n['role']}) changed from {clip(said(m))!r} to {clip(said(n))!r}"
    if len(a["messages"]) != len(b["messages"]):
        return f"it has {len(b['messages'])} messages, the saved one has {len(a['messages'])}"
    return next((f"{k} changed" for k in ("tool_choice", "response_format", "images") if _steady(a[k]) != _steady(b[k])),
                "nothing changed")


def said(m: dict) -> str:
    calls = ", ".join(show_call(c) for c in m.get("tool_calls") or [])
    return " ".join(x for x in (m.get("content") or "", calls) if x)


def show_call(c: dict) -> str:
    args = c.get("arguments") or {}
    return f"{c['name']}({', '.join(f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in args.items())})"


def clip(text: str, n: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"

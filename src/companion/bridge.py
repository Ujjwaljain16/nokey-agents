"""Session model bridge.

Gives agents under development an OpenAI-compatible (/v1/chat/completions)
and Anthropic-compatible (/v1/messages) endpoint whose "model" is the Claude
session in the Desktop Code tab. Each request is parked as a session task;
Claude picks it up with the wait_for_model_request MCP tool and replies with
answer_model_request, in the open, inside the user's normal conversation.
Nothing here holds or forwards Claude credentials: the gateway never calls
Anthropic, it only relays what Claude writes in the chat.

It is slow (one chat turn per model call) and sequential, so it suits
building and debugging agents and small benchmark runs, not bulk throughput.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema.validators import validator_for
from pydantic import BaseModel, Field
from referencing import Registry
from sqlalchemy import func, select, update

from companion.core import Core, NotFound
from companion.headless import HeadlessBackend, HeadlessError
from companion.models import Execution, SessionTask, utcnow
from companion.telemetry import tracer

BRIDGE_MODEL = "claude-session"
HEADLESS_MODEL = "claude-headless"


def backend_for(model: str | None, default: str) -> str:
    if model == BRIDGE_MODEL:
        return "session"
    if model and model.startswith(HEADLESS_MODEL):
        return "headless"
    return default


MAX_PAYLOAD_CHARS = 200_000
# Claude Code cuts off or spills large tool results to a file, so bigger requests are read in parts.
PART_CHARS = 24_000


class ToolCallIn(BaseModel):
    name: str = Field(max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AnswerIn(BaseModel):
    content: str = Field(default="", max_length=200_000)
    tool_calls: list[ToolCallIn] = Field(default_factory=list, max_length=32)


# request normalisation ------------------------------------------------------

def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
            parts.append(p.get("text", ""))
        elif isinstance(p, dict):
            parts.append(_omitted(p.get("type")))
    return "\n".join(parts)


def _omitted(kind: Any) -> str:
    """Leaves a visible mark, so the model can say it didn't get something instead of guessing."""
    return f"[{'image' if kind in ('image_url', 'input_image') else kind or 'content'} omitted]"


def normalize_openai(body: dict) -> dict:
    system, messages = [], []
    for m in body.get("messages", []):
        role = m.get("role")
        if role in ("system", "developer"):
            system.append(_text(m.get("content")))
        elif role == "tool":
            messages.append({"role": "tool", "tool_call_id": m.get("tool_call_id"), "content": _text(m.get("content"))})
        else:
            out = {"role": role, "content": _text(m.get("content"))}
            if m.get("tool_calls"):
                out["tool_calls"] = [
                    {"id": c.get("id"), "name": c["function"]["name"], "arguments": _loads(c["function"].get("arguments"))}
                    for c in m["tool_calls"] if c.get("type", "function") == "function"
                ]
            messages.append(out)
    tools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
              "parameters": t["function"].get("parameters", {})}
             for t in body.get("tools") or [] if t.get("type", "function") == "function"]
    return {"format": "openai", "model": body.get("model"), "system": "\n\n".join(system), "messages": messages,
            "tools": tools, "tool_choice": body.get("tool_choice"),
            "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens"),
            "response_format": body.get("response_format")}


def normalize_anthropic(body: dict) -> dict:
    system = body.get("system")
    system = _text(system) if isinstance(system, list) else (system or "")
    messages = []
    for m in body.get("messages", []):
        content = m.get("content")
        if isinstance(content, str):
            messages.append({"role": m["role"], "content": content})
            continue
        text, calls = [], []
        for block in content or []:
            kind = block.get("type")
            if kind == "text":
                text.append(block.get("text", ""))
            elif kind == "tool_use":
                calls.append({"id": block.get("id"), "name": block.get("name"), "arguments": block.get("input", {})})
            elif kind == "tool_result":
                messages.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                                 "content": _text(block.get("content")), "is_error": block.get("is_error", False)})
            elif kind not in ("thinking", "redacted_thinking"):
                text.append(_omitted(kind))
        if text or calls:
            out: dict[str, Any] = {"role": m["role"], "content": "\n".join(text)}
            if calls:
                out["tool_calls"] = calls
            messages.append(out)
    tools = [{"name": t["name"], "description": t.get("description", ""), "parameters": t.get("input_schema", {})}
             for t in body.get("tools") or [] if "name" in t and "input_schema" in t]
    return {"format": "anthropic", "model": body.get("model"), "system": system, "messages": messages, "tools": tools,
            "tool_choice": body.get("tool_choice"), "max_tokens": body.get("max_tokens")}


def _loads(s: Any) -> Any:
    if isinstance(s, dict):
        return s
    try:
        return json.loads(s or "{}")
    except json.JSONDecodeError:
        return {"_raw": s}


def _estimate_tokens(obj: Any) -> int:
    return max(1, len(json.dumps(obj, ensure_ascii=False)) // 4)


# response building -------------------------------------------------------------

def openai_response(req: dict, ans: AnswerIn, usage: dict) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": ans.content or None}
    if ans.tool_calls:
        msg["tool_calls"] = [{"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                              "function": {"name": c.name, "arguments": json.dumps(c.arguments)}} for c in ans.tool_calls]
    return {"id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion", "created": int(time.time()),
            "model": req.get("model") or BRIDGE_MODEL,
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if ans.tool_calls else "stop"}],
            "usage": {"prompt_tokens": usage["input"], "completion_tokens": usage["output"],
                      "total_tokens": usage["input"] + usage["output"],
                      "prompt_tokens_details": {"cached_tokens": usage.get("cached", 0)}}}


def anthropic_response(req: dict, ans: AnswerIn, usage: dict) -> dict:
    content: list[dict] = []
    if ans.content:
        content.append({"type": "text", "text": ans.content})
    for c in ans.tool_calls:
        content.append({"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:24]}", "name": c.name, "input": c.arguments})
    return {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant",
            "model": req.get("model") or BRIDGE_MODEL, "content": content,
            "stop_reason": "tool_use" if ans.tool_calls else "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": usage["input"] - usage.get("cached", 0), "output_tokens": usage["output"],
                      "cache_read_input_tokens": usage.get("cached", 0)}}


def _sse(data: Any, event: str | None = None) -> str:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data)}\n\n"


def openai_stream_events(full: dict) -> list[str]:
    msg = full["choices"][0]["message"]
    base = {"id": full["id"], "object": "chat.completion.chunk", "created": full["created"], "model": full["model"]}
    out = [_sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": msg["content"] or ""}, "finish_reason": None}]})]
    for i, c in enumerate(msg.get("tool_calls") or []):
        out.append(_sse({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": i, **c}]}, "finish_reason": None}]}))
    out.append(_sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": full["choices"][0]["finish_reason"]}],
                     "usage": full["usage"]}))
    out.append("data: [DONE]\n\n")
    return out


def anthropic_stream_events(full: dict) -> list[str]:
    start = {**full, "content": [], "stop_reason": None, "usage": {"input_tokens": full["usage"]["input_tokens"], "output_tokens": 0}}
    out = [_sse({"type": "message_start", "message": start}, "message_start")]
    for i, block in enumerate(full["content"]):
        if block["type"] == "text":
            out.append(_sse({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}, "content_block_start"))
            out.append(_sse({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"]}}, "content_block_delta"))
        else:
            out.append(_sse({"type": "content_block_start", "index": i,
                             "content_block": {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}}, "content_block_start"))
            out.append(_sse({"type": "content_block_delta", "index": i,
                             "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}, "content_block_delta"))
        out.append(_sse({"type": "content_block_stop", "index": i}, "content_block_stop"))
    out.append(_sse({"type": "message_delta", "delta": {"stop_reason": full["stop_reason"], "stop_sequence": None},
                     "usage": {"output_tokens": full["usage"]["output_tokens"]}}, "message_delta"))
    out.append(_sse({"type": "message_stop"}, "message_stop"))
    return out


# the bridge itself ---------------------------------------------------------------

class Bridge:
    def __init__(self, core: Core, timeout_s: float, claim_ttl_s: float = 180):
        self.core = core
        self.timeout_s = timeout_s
        self.claim_ttl_s = claim_ttl_s
        self.claim_lock = asyncio.Lock()
        self.waiters: dict[str, asyncio.Future[AnswerIn]] = {}
        self.tags: dict[str, str | None] = {}
        self.arrived = asyncio.Event()
        self.recent: deque[float] = deque()
        self.day: tuple[str, int] | None = None
        self.day_lock = asyncio.Lock()

    async def used_today(self) -> int:
        """Requests since local midnight, counted from the database once so a restart doesn't reset it."""
        async with self.day_lock:
            midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
            key = midnight.date().isoformat()
            if self.day is None or self.day[0] != key:
                async with self.core.sessions() as s:
                    n = await s.scalar(select(func.count()).select_from(Execution).where(
                        Execution.kind == "model_request", Execution.created_at >= midnight.astimezone(timezone.utc)))
                self.day = (key, n or 0)
            return self.day[1]

    def _last_minute(self) -> int:
        while self.recent and self.recent[0] < time.monotonic() - 60:
            self.recent.popleft()
        return len(self.recent)

    async def meter(self) -> dict:
        s = self.core.settings
        return {"today": await self.used_today(), "daily_limit": s.bridge_daily_limit,
                "last_minute": self._last_minute(), "per_minute_limit": s.bridge_per_minute_limit,
                "max_helpers": s.bridge_max_helpers}

    async def admit(self) -> None:
        """Counts one request, or refuses it with 429 when a limit is reached."""
        s = self.core.settings
        today = await self.used_today()
        if s.bridge_daily_limit and today >= s.bridge_daily_limit:
            raise HTTPException(429, f"daily_limit: {today} of {s.bridge_daily_limit} bridge requests used today; resets at local "
                                     "midnight, or raise COMPANION_BRIDGE_DAILY_LIMIT", headers={"Retry-After": "3600"})
        if s.bridge_per_minute_limit and self._last_minute() >= s.bridge_per_minute_limit:
            retry = max(1, math.ceil(60 - (time.monotonic() - self.recent[0])))
            raise HTTPException(429, f"rate_limit: over {s.bridge_per_minute_limit} bridge requests in a minute; is the agent in a "
                                     "loop? Change COMPANION_BRIDGE_PER_MINUTE_LIMIT if this is expected",
                                headers={"Retry-After": str(retry)})
        self.recent.append(time.monotonic())
        assert self.day is not None
        self.day = (self.day[0], self.day[1] + 1)

    def _live(self, t: SessionTask) -> bool:
        return t.id in self.waiters and not self.waiters[t.id].done()

    def free_slots(self, tasks: list[SessionTask]) -> int:
        busy = sum(self._live(t) and self._claim_fresh(t) for t in tasks)
        return max(0, self.core.settings.bridge_max_helpers - busy)

    async def scrub(self, task_id: str | None = None) -> int:
        """Removes the text of finished requests that are past the retention period. Keeps what the stats need."""
        days = self.core.settings.bridge_retention_days
        if days is None:
            return 0
        done = 0
        q = (select(SessionTask).where(SessionTask.kind == "llm", SessionTask.status.in_(["resolved", "expired"]),
                                       SessionTask.resolved_at <= utcnow() - timedelta(days=days),
                                       SessionTask.payload["scrubbed"].as_boolean().is_(None)).limit(200))
        if task_id:
            q = q.where(SessionTask.id == task_id)
        while True:
            async with self.core.sessions() as s:
                rows = (await s.scalars(q)).all()
                for t in rows:
                    t.payload = {**{k: t.payload.get(k) for k in ("source", "agent", "tag", "format", "model")},
                                 "messages": [], "tools": [], "scrubbed": True}
                    if t.response:
                        t.response = {"content": "", "tool_calls": [{"name": c["name"], "arguments": {}}
                                                                    for c in t.response.get("tool_calls", [])]}
                await s.commit()
            done += len(rows)
            if len(rows) < 200:
                return done

    async def scrub_loop(self) -> None:
        while True:
            try:
                await self.scrub()
            except Exception:
                logging.getLogger(__name__).exception("failed to remove old request text")
            await asyncio.sleep(60)

    def _announce(self) -> None:
        # A fresh event per arrival: several waiters share it, and clearing one
        # event could swallow an arrival another waiter has not seen yet.
        self.arrived, old = asyncio.Event(), self.arrived
        old.set()

    async def submit(self, normalized: dict, agent: str, tag: str | None = None) -> tuple[str, str, asyncio.Future[AnswerIn]]:
        size = len(json.dumps(normalized))
        if size > MAX_PAYLOAD_CHARS:
            raise HTTPException(413, f"request is {size} characters; the session bridge accepts up to {MAX_PAYLOAD_CHARS}")
        ex = await self.core.create_execution("model_request", {"agent": agent, "format": normalized["format"],
                                                                 "model": normalized.get("model"), "tag": tag}, "api")
        task = await self.core.open_task(ex.id, "llm", {"source": "bridge", "agent": agent, "tag": tag, **normalized})
        self.tags[task.id] = tag
        await self.core.set_status(ex.id, status="waiting", message="waiting for the Claude session to answer")
        fut: asyncio.Future[AnswerIn] = asyncio.get_running_loop().create_future()
        self.waiters[task.id] = fut
        self._announce()
        return ex.id, task.id, fut

    async def wait_result(self, execution_id: str, task_id: str, fut: asyncio.Future[AnswerIn], normalized: dict,
                          disconnected=None) -> tuple[AnswerIn, dict]:
        started = time.perf_counter()
        with tracer().start_as_current_span("bridge.model_request", attributes={
                "companion.execution_id": execution_id, "gen_ai.system": BRIDGE_MODEL,
                "gen_ai.request.model": normalized.get("model") or BRIDGE_MODEL}) as span:
            try:
                deadline = time.monotonic() + self.timeout_s
                # Servers do not cancel a plain request when its client hangs up, so
                # check for that ourselves; otherwise Claude would answer a dead call.
                while True:
                    try:
                        ans = await asyncio.wait_for(asyncio.shield(fut), 1.0)
                        break
                    except asyncio.TimeoutError:
                        if time.monotonic() > deadline:
                            raise
                        if disconnected is not None and await disconnected():
                            raise asyncio.CancelledError from None
            except (asyncio.TimeoutError, asyncio.CancelledError):
                fut.cancel()
                await self._expire(task_id, execution_id, "no answer from the Claude session in time"
                                   if time.monotonic() > started + self.timeout_s else "caller disconnected")
                raise
            finally:
                self.waiters.pop(task_id, None)
            usage = {"input": _estimate_tokens(normalized["messages"]) + _estimate_tokens(normalized["system"]),
                     "output": _estimate_tokens(ans.model_dump())}
            span.set_attribute("gen_ai.usage.input_tokens", usage["input"])
            span.set_attribute("gen_ai.usage.output_tokens", usage["output"])
            span.set_attribute("companion.tool_calls", len(ans.tool_calls))
        latency = round((time.perf_counter() - started) * 1000, 1)
        await self.core.record_usage(provider=BRIDGE_MODEL, model=normalized.get("model") or BRIDGE_MODEL, source="bridge",
                                     execution_id=execution_id, input_tokens=usage["input"], output_tokens=usage["output"],
                                     cost_usd=0.0, latency_ms=latency, tag=self.tags.pop(task_id, None))
        await self.core.set_status(execution_id, status="succeeded", progress=1.0, message="answered",
                                   result={"tool_calls": [c.name for c in ans.tool_calls], "chars": len(ans.content),
                                           "tokens_estimated": True})
        await self.scrub(task_id)
        return ans, usage

    async def _expire(self, task_id: str, execution_id: str, why: str) -> None:
        async with self.core.sessions() as s:
            await s.execute(update(SessionTask).where(SessionTask.id == task_id, SessionTask.status.in_(["open", "claimed"]))
                            .values(status="expired", resolved_at=utcnow()))
            await s.commit()
        await self.core.set_status(execution_id, status="failed", error=why)
        await self.scrub(task_id)

    def _claim_fresh(self, t: SessionTask) -> bool:
        return self._claim_left(t) > 0

    def _claim_left(self, t: SessionTask) -> float:
        if t.status != "claimed" or t.claimed_at is None:
            return 0
        return max(0, self.claim_ttl_s - _age_s(t.claimed_at))

    def timing(self, t: SessionTask) -> dict:
        return {"expires_in_s": round(max(0, self.timeout_s - _age_s(t.created_at))),
                "claim_expires_in_s": round(self._claim_left(t)) if t.status == "claimed" else None}

    async def _live_tasks(self) -> list[SessionTask]:
        async with self.core.sessions() as s:
            tasks = (await s.scalars(select(SessionTask).where(SessionTask.kind == "llm",
                                                               SessionTask.status.in_(["open", "claimed"]))
                                     .order_by(SessionTask.created_at))).all()
        return [t for t in tasks if self._live(t)]

    async def next_request(self, wait_s: float, claimer: str = "session") -> SessionTask | None:
        """Hands out the oldest unclaimed request and claims it, so parallel servers
        each get a different one. A claim not answered within the TTL is handed out again."""
        deadline = time.monotonic() + wait_s
        while True:
            arrived = self.arrived
            async with self.core.sessions() as s:
                tasks = (await s.scalars(select(SessionTask).where(SessionTask.kind == "llm",
                                                                   SessionTask.status.in_(["open", "claimed"]))
                                         .order_by(SessionTask.created_at))).all()
            full = self.free_slots(list(tasks)) == 0
            for t in tasks:
                fut = self.waiters.get(t.id)
                if fut is not None and not fut.done():
                    if full or self._claim_fresh(t):
                        continue
                    async with self.claim_lock:
                        if self.free_slots(await self._live_tasks()) == 0:
                            full = True
                            continue
                        async with self.core.sessions() as s:
                            row = await s.get(SessionTask, t.id)
                            if row is None or row.status not in ("open", "claimed") or self._claim_fresh(row):
                                continue
                            row.status, row.claimed_at, row.claimed_by = "claimed", utcnow(), claimer[:80]
                            await s.commit()
                            return row
                # A brand-new task may not have its waiter registered yet (submit is
                # mid-flight); only expire ones that are stale or whose caller gave up.
                if fut is not None or _age_s(t.created_at) > 10:
                    await self._expire(t.id, t.execution_id, "caller disconnected" if fut is not None
                                       else "gateway restarted before it was answered")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                # Nothing signals a freed slot or a lapsed claim, so look again now and then.
                await asyncio.wait_for(arrived.wait(), min(remaining, 2))
            except asyncio.TimeoutError:
                pass

    async def extend(self, task_id: str) -> SessionTask:
        """Restarts the claim's clock, for a server that is still working on its answer."""
        async with self.claim_lock:
            async with self.core.sessions() as s:
                task = await s.get(SessionTask, task_id)
                if task is None or task.kind != "llm":
                    raise NotFound(f"model request {task_id} not found")
                fut = self.waiters.get(task_id)
                if task.status not in ("open", "claimed") or fut is None or fut.done():
                    raise closed(task)
                if task.status != "claimed":
                    raise HTTPException(409, f"model request {task_id} is not claimed; claim it with wait_for_model_request")
                task.claimed_at = utcnow()
                await s.commit()
                return task

    async def stats(self, hours: float) -> dict:
        since = utcnow() - timedelta(hours=hours)
        async with self.core.sessions() as s:
            rows = (await s.execute(
                select(SessionTask.payload["agent"].as_string(), SessionTask.status, SessionTask.created_at,
                       SessionTask.resolved_at, SessionTask.response)
                .where(SessionTask.kind == "llm", SessionTask.created_at >= since))).all()
        agents: dict[str, dict] = {}
        waits: list[float] = []
        expired = 0
        for agent, status, created, resolved, response in rows:
            a = agents.setdefault(agent or "agent", {"served": 0, "expired": 0, "tool_calls": {}, "_waits": []})
            if status == "expired":
                expired += 1
                a["expired"] += 1
            elif status == "resolved" and resolved is not None:
                took = (resolved - created).total_seconds()
                waits.append(took)
                a["served"] += 1
                a["_waits"].append(took)
                for c in (response or {}).get("tool_calls", []):
                    a["tool_calls"][c["name"]] = a["tool_calls"].get(c["name"], 0) + 1
        for a in agents.values():
            a.update(_percentiles(a.pop("_waits")))
        return {"hours": hours, "served_total": len(waits), "expired_total": expired, **_percentiles(waits),
                "by_agent": dict(sorted(agents.items(), key=lambda kv: -kv[1]["served"]))}

    async def answer(self, task_id: str, ans: AnswerIn, actor: str) -> dict:
        async with self.core.sessions() as s:
            task = await s.get(SessionTask, task_id)
            if task is None or task.kind != "llm":
                raise NotFound(f"model request {task_id} not found")
            if task.status == "resolved" and task.response == ans.model_dump():
                return {"request_id": task_id, "delivered": True, "duplicate": True,
                        "tool_calls": [c.name for c in ans.tool_calls]}
            if task.status not in ("open", "claimed"):
                raise closed(task)
            known = {t["name"] for t in task.payload.get("tools", [])}
            unknown = [c.name for c in ans.tool_calls if c.name not in known]
            if unknown:
                raise ValueError(f"tool(s) {unknown} are not offered in this request; offered: {sorted(known)}")
            if not ans.content and not ans.tool_calls:
                raise ValueError("give content, tool_calls, or both")
            wrong = choice_problem(task.payload.get("tool_choice"), task.payload.get("tools", []), ans.tool_calls)
            if wrong:
                raise ValueError(f"tool_choice: nothing was delivered; {wrong}. Answer again")
            problems = argument_problems(task.payload.get("tools", []), ans.tool_calls)
            if problems:
                raise ValueError("invalid_arguments: nothing was delivered; fix these and answer again: " + "; ".join(problems))
            fut = self.waiters.get(task_id)
            if fut is None or fut.done():
                task.status, task.resolved_at = "expired", utcnow()
                await s.commit()
                raise closed(task)
            task.status, task.response, task.resolved_by, task.resolved_at = "resolved", ans.model_dump(), actor, utcnow()
            await s.commit()
        fut.set_result(ans)
        return {"request_id": task_id, "delivered": True, "tool_calls": [c.name for c in ans.tool_calls]}


def choice_problem(choice: Any, tools: list[dict], calls: list[ToolCallIn]) -> str | None:
    """Checks an answer against `tool_choice`, in the OpenAI or the Anthropic spelling."""
    kind = choice.get("type") if isinstance(choice, dict) else choice
    if kind == "none":
        return "this request allows no tool calls" if calls else None
    if not tools:
        return None
    if kind in ("required", "any"):
        return None if calls else "this request requires a tool call"
    if kind in ("tool", "function"):
        name = choice.get("name") or (choice.get("function") or {}).get("name")
        if name and (not calls or any(c.name != name for c in calls)):
            return f"this request requires a call to {name}, and no other tool"
    return None


def argument_problems(tools: list[dict], calls: list[ToolCallIn], limit: int = 5) -> list[str]:
    schemas = {t["name"]: t.get("parameters") for t in tools}
    out: list[str] = []
    for c in calls:
        schema = schemas.get(c.name)
        if not isinstance(schema, dict) or not schema:
            continue
        try:
            # The empty registry keeps a $ref in an agent's schema from triggering a network fetch.
            errors = list(validator_for(schema)(schema, registry=Registry()).iter_errors(c.arguments))
        except Exception:  # the agent's own schema is broken; that is not the answer's fault
            continue
        # Long messages start with the whole offending value, so name the broken rule instead.
        out += [f"{c.name}{e.json_path[1:]}: " + (e.message if len(e.message) <= 200 else
                f"breaks {e.validator} {json.dumps(e.validator_value)[:200]}") for e in errors]
    return out[:limit]


def _age_s(at: datetime) -> float:
    return (utcnow() - (at if at.tzinfo else at.replace(tzinfo=timezone.utc))).total_seconds()


def _percentiles(values: list[float]) -> dict:
    v = sorted(values)

    def pick(q: float) -> float | None:
        return round(v[max(0, math.ceil(q * len(v)) - 1)], 1) if v else None

    return {"p50_answer_s": pick(0.5), "p95_answer_s": pick(0.95)}


def closed(task: SessionTask) -> HTTPException:
    if task.status == "resolved":
        return HTTPException(409, f"already_answered: model request {task.id} was answered at "
                                  f"{task.resolved_at.isoformat() if task.resolved_at else 'an earlier time'}; "
                                  "that answer was delivered, so drop this one")
    return HTTPException(410, f"expired: the agent stopped waiting for model request {task.id} (it timed out or "
                              "hung up), so no answer can be delivered; do not retry")


def request_part(task: SessionTask, part: int) -> dict:
    """One slice of a large request. Joining `text` over all parts gives its JSON."""
    v = view(task)
    text = json.dumps({k: v[k] for k in ("system", "messages", "tools", "tool_choice", "max_tokens", "response_format")},
                      ensure_ascii=False)
    parts = max(1, math.ceil(len(text) / PART_CHARS))
    if not 1 <= part <= parts:
        raise HTTPException(404, f"model request {task.id} has parts 1 to {parts}")
    return {"request_id": task.id, "part": part, "parts": parts, "size_chars": len(text), "truncated": parts > 1,
            "text": text[(part - 1) * PART_CHARS:part * PART_CHARS]}


def view_in_parts(task: SessionTask) -> dict:
    first = request_part(task, 1)
    v = view(task)
    if first["parts"] == 1:
        return {**v, "truncated": False, "size_chars": first["size_chars"]}
    return {**{k: v[k] for k in ("request_id", "agent", "format", "model", "created_at")}, **first,
            "instructions": f"This request is too large for one result. `text` is part 1 of {first['parts']} of its JSON. "
                            f"Call read_model_request for parts 2 to {first['parts']} and read all of them before "
                            "answering. " + v["instructions"]}


def view(task: SessionTask) -> dict:
    p = task.payload
    return {"request_id": task.id, "agent": p.get("agent"), "format": p.get("format"), "model": p.get("model"),
            "system": p.get("system"), "messages": p.get("messages"), "tools": p.get("tools"),
            "tool_choice": p.get("tool_choice"), "max_tokens": p.get("max_tokens"),
            "response_format": p.get("response_format"), "created_at": task.created_at.isoformat(),
            "instructions": "You are acting as the model for this agent. Reply exactly as the model should: "
                            "answer_model_request with content and/or tool_calls (only tools listed here). "
                            "Do not add commentary meant for the user."}


def make_router(token: str, core_of) -> APIRouter:
    router = APIRouter()

    def check(authorization: str, x_api_key: str) -> None:
        supplied = (x_api_key or authorization.removeprefix("Bearer ")).strip()
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            raise HTTPException(401, "use the gateway token (~/.claude-companion/gateway.token) as the API key")

    def bridge(request: Request) -> Bridge:
        return request.app.state.bridge

    async def handle(request: Request, body: dict, fmt: str, agent: str, tag: str | None):
        core = core_of(request)
        core.require("execute", "api")
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise HTTPException(400, "messages must be a non-empty list")
        normalized = normalize_openai(body) if fmt == "openai" else normalize_anthropic(body)
        b = bridge(request)
        build = openai_response if fmt == "openai" else anthropic_response
        await b.admit()
        if backend_for(normalized.get("model"), core.settings.bridge_default_backend) == "headless":
            return await handle_headless(request, core, normalized, build, fmt, agent, tag, bool(body.get("stream")))
        ex_id, task_id, fut = await b.submit(normalized, agent, tag)

        if not body.get("stream"):
            # The body is already read, so the next ASGI message is the disconnect.
            async def listen() -> None:
                while (await request.receive())["type"] != "http.disconnect":
                    pass

            listener = asyncio.create_task(listen())

            async def gone() -> bool:
                return listener.done()

            try:
                ans, usage = await b.wait_result(ex_id, task_id, fut, normalized, gone)
            except asyncio.CancelledError:
                raise HTTPException(499, "client disconnected") from None
            except asyncio.TimeoutError:
                raise HTTPException(504, "the Claude session did not answer in time; is it serving requests "
                                         "(wait_for_model_request)?") from None
            finally:
                listener.cancel()
            return JSONResponse(build(normalized, ans, usage))

        async def events():
            waiter = asyncio.create_task(b.wait_result(ex_id, task_id, fut, normalized))
            try:
                while not waiter.done():
                    done, _ = await asyncio.wait({waiter}, timeout=10)
                    if not done:
                        yield ": waiting for the Claude session\n\n"
                ans, usage = waiter.result()
            except asyncio.TimeoutError:
                yield _sse({"type": "error", "error": {"type": "timeout", "message": "no answer from the Claude session"}}, "error")
                return
            finally:
                if not waiter.done():
                    waiter.cancel()
            full = build(normalized, ans, usage)
            for chunk in (openai_stream_events(full) if fmt == "openai" else anthropic_stream_events(full)):
                yield chunk

        return StreamingResponse(events(), media_type="text/event-stream")

    async def handle_headless(request: Request, core: Core, normalized: dict, build, fmt: str, agent: str,
                              tag: str | None, stream: bool):
        backend: HeadlessBackend = request.app.state.headless
        if len(json.dumps(normalized)) > MAX_PAYLOAD_CHARS:
            raise HTTPException(413, f"request exceeds {MAX_PAYLOAD_CHARS} characters")
        ex = await core.create_execution("model_request", {"agent": agent, "format": fmt, "backend": "headless",
                                                           "model": normalized.get("model"), "tag": tag}, "api")
        await core.set_status(ex.id, status="running", message="claude -p is answering")
        started = time.perf_counter()

        async def run():
            with tracer().start_as_current_span("bridge.headless_request", attributes={
                    "companion.execution_id": ex.id, "gen_ai.system": "claude-headless",
                    "gen_ai.request.model": normalized.get("model") or "claude-headless"}) as span:
                ans, usage = await backend.answer(normalized)
                span.set_attribute("gen_ai.usage.input_tokens", usage["input"])
                span.set_attribute("gen_ai.usage.output_tokens", usage["output"])
                span.set_attribute("companion.tool_calls", len(ans.tool_calls))
                return ans, usage

        async def finish(ans, usage):
            latency = round((time.perf_counter() - started) * 1000, 1)
            await core.record_usage(provider="claude-headless", model=normalized.get("model") or "claude-headless",
                                    source="bridge", execution_id=ex.id, input_tokens=usage["input"],
                                    output_tokens=usage["output"], cost_usd=0.0, latency_ms=latency, tag=tag)
            await core.set_status(ex.id, status="succeeded", progress=1.0, message="answered",
                                  result={"tool_calls": [c.name for c in ans.tool_calls], "chars": len(ans.content),
                                          "cached_tokens": usage["cached"],
                                          "api_equivalent_usd": usage.get("api_equivalent_usd")})

        async def fail(e: Exception):
            await core.set_status(ex.id, status="failed", error=str(e)[:500])
            await core.record_usage(provider="claude-headless", model=normalized.get("model") or "claude-headless",
                                    source="bridge", execution_id=ex.id, ok=False, error=str(e)[:500], tag=tag)

        if not stream:
            async def listen() -> None:
                while (await request.receive())["type"] != "http.disconnect":
                    pass

            work, listener = asyncio.create_task(run()), asyncio.create_task(listen())
            done, _ = await asyncio.wait({work, listener}, return_when=asyncio.FIRST_COMPLETED)
            if work not in done:  # caller hung up: stop the CLI process too
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await core.set_status(ex.id, status="cancelled", message="caller disconnected")
                raise HTTPException(499, "client disconnected")
            listener.cancel()
            try:
                ans, usage = work.result()
            except HeadlessError as e:
                await fail(e)
                raise HTTPException(e.status, str(e)) from None
            await finish(ans, usage)
            return JSONResponse(build(normalized, ans, usage))

        async def events():
            work = asyncio.create_task(run())
            try:
                while not work.done():
                    done, _ = await asyncio.wait({work}, timeout=10)
                    if not done:
                        yield ": claude -p is working\n\n"
                ans, usage = work.result()
            except HeadlessError as e:
                await fail(e)
                yield _sse({"type": "error", "error": {"type": "backend_error", "message": str(e)}}, "error")
                return
            finally:
                if not work.done():
                    work.cancel()
            await finish(ans, usage)
            full = build(normalized, ans, usage)
            for chunk in (openai_stream_events(full) if fmt == "openai" else anthropic_stream_events(full)):
                yield chunk

        return StreamingResponse(events(), media_type="text/event-stream")

    @router.post("/v1/chat/completions")
    async def chat_completions(request: Request, authorization: str = Header(default=""), x_api_key: str = Header(default=""),
                               x_agent_name: str = Header(default="agent"),
                       x_companion_tag: str = Header(default="")):
        check(authorization, x_api_key)
        return await handle(request, await request.json(), "openai", x_agent_name[:80], x_companion_tag[:120] or None)

    @router.post("/v1/messages")
    async def messages(request: Request, authorization: str = Header(default=""), x_api_key: str = Header(default=""),
                       x_agent_name: str = Header(default="agent"),
                       x_companion_tag: str = Header(default="")):
        check(authorization, x_api_key)
        return await handle(request, await request.json(), "anthropic", x_agent_name[:80], x_companion_tag[:120] or None)

    @router.get("/v1/models")
    async def models(authorization: str = Header(default=""), x_api_key: str = Header(default="")):
        check(authorization, x_api_key)
        return {"object": "list", "data": [
            {"id": BRIDGE_MODEL, "object": "model", "owned_by": "claude-code", "type": "model",
             "display_name": "Claude, answered in your Code tab session"},
            {"id": HEADLESS_MODEL, "object": "model", "owned_by": "claude-code", "type": "model",
             "display_name": "Claude via headless `claude -p` (append /<model> to pick one)"}]}

    @router.api_route("/v1/{path:path}", methods=["GET", "POST"])
    async def unsupported(path: str):
        hint = {"responses": "The Responses API isn't supported; use Chat Completions. In the OpenAI Agents SDK, call "
                             "set_default_openai_api('chat_completions')",
                "embeddings": "Claude has no embeddings; use a local model such as sentence-transformers or Ollama",
                "messages/count_tokens": "Token counting isn't supported"}.get(path.rstrip("/"), f"/v1/{path} isn't supported")
        raise HTTPException(404, f"{hint}. Supported: /v1/chat/completions, /v1/messages, /v1/models")

    @router.get("/api/bridge/backends")
    async def backends(request: Request, authorization: str = Header(default="")):
        check(authorization, "")
        core = core_of(request)
        live = await bridge(request)._live_tasks()
        return {"default_backend": core.settings.bridge_default_backend,
                "session": {"model": BRIDGE_MODEL, "waiting_requests": len(live),
                            "claim_ttl_s": core.settings.bridge_claim_ttl_s, "timeout_s": core.settings.bridge_timeout_s},
                "headless": {"model": HEADLESS_MODEL, **request.app.state.headless.status()}}

    @router.get("/api/bridge/next")
    async def next_request(request: Request, wait: float = 50, split: bool = False,
                           authorization: str = Header(default=""), x_companion_actor: str = Header(default="api")):
        # Splitting is opt-in: an MCP server from before read_model_request could not fetch the rest.
        check(authorization, "")
        b = bridge(request)
        task = await b.next_request(min(max(wait, 0), 55), x_companion_actor)
        if task is None:
            return {"request": None}
        return {"request": {**(view_in_parts(task) if split else view(task)), "tag": task.payload.get("tag"), **b.timing(task)}}

    @router.get("/api/bridge/stats")
    async def stats(request: Request, hours: float = Query(24, gt=0, le=24 * 365), authorization: str = Header(default="")):
        check(authorization, "")
        return await bridge(request).stats(hours)

    @router.get("/api/bridge/{task_id}/parts/{part}")
    async def read_part(task_id: str, part: int, request: Request, authorization: str = Header(default="")):
        """Reading a part also extends the claim, since it shows the server is still working."""
        check(authorization, "")
        b = bridge(request)
        task = await b.extend(task_id)
        return {**request_part(task, part), **b.timing(task)}

    @router.post("/api/bridge/{task_id}/extend")
    async def extend(task_id: str, request: Request, authorization: str = Header(default="")):
        check(authorization, "")
        b = bridge(request)
        return {"request_id": task_id, **b.timing(await b.extend(task_id))}

    @router.get("/api/bridge/pending")
    async def pending(request: Request, wait: float = 0, authorization: str = Header(default="")):
        """Waiting requests without their payloads, for a coordinator that hands each
        one to a fresh helper. Waits up to `wait` seconds for at least one unclaimed."""
        check(authorization, "")
        b = bridge(request)
        deadline = time.monotonic() + min(max(wait, 0), 55)
        while True:
            arrived = b.arrived
            live = await b._live_tasks()
            unclaimed = [t for t in live if not b._claim_fresh(t)]
            free = b.free_slots(live)
            remaining = deadline - time.monotonic()
            if (unclaimed and free) or remaining <= 0:
                break
            try:
                await asyncio.wait_for(arrived.wait(), min(remaining, 2))
            except asyncio.TimeoutError:
                pass
        return {"unclaimed": len(unclaimed), "claimed": len(live) - len(unclaimed), "free_slots": free, "usage": await b.meter(),
                "requests": [{"request_id": t.id, "agent": t.payload.get("agent"), "tag": t.payload.get("tag"),
                              "claimed": b._claim_fresh(t), "messages": len(t.payload.get("messages", [])),
                              "created_at": t.created_at.isoformat(), **b.timing(t)}
                             for t in live]}

    @router.post("/api/bridge/{task_id}/answer")
    async def answer(task_id: str, body: AnswerIn, request: Request, authorization: str = Header(default=""),
                     x_companion_actor: str = Header(default="api")):
        check(authorization, "")
        return await bridge(request).answer(task_id, body, x_companion_actor)

    return router

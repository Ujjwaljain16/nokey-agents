"""Session model bridge.

Gives agents under development an OpenAI-compatible (/v1/chat/completions and
/v1/responses) and Anthropic-compatible (/v1/messages) endpoint whose "model" is
the Claude session in the Desktop Code tab. Each request is parked as a session task;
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
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema.validators import validator_for
from referencing import Registry
from sqlalchemy import func, select, update

from companion.core import Core, NotFound
from companion.headless import HeadlessError
from companion.models import Execution, SessionTask, utcnow
from companion.runs import Runs
from companion.telemetry import tracer
from companion.wire import (BRIDGE_MODEL, BUILD, EVENTS, AnswerIn, ResponseStore, ToolCallIn, conversation_after,
                            normalize_anthropic, normalize_openai, normalize_responses, sse, whole_text)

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


def _estimate_tokens(obj: Any) -> int:
    return max(1, len(json.dumps(obj, ensure_ascii=False)) // 4)


# the bridge itself ---------------------------------------------------------------

class Bridge:
    def __init__(self, core: Core, timeout_s: float, claim_ttl_s: float = 180):
        self.core = core
        self.timeout_s = timeout_s
        self.claim_ttl_s = claim_ttl_s
        self.claim_lock = asyncio.Lock()
        self.answer_lock = asyncio.Lock()
        self.waiters: dict[str, asyncio.Future[AnswerIn]] = {}
        self.tags: dict[str, str | None] = {}
        self.arrived = asyncio.Event()
        self.recent: deque[float] = deque()
        self.day: tuple[str, int] | None = None
        self.day_lock = asyncio.Lock()
        self.runs = Runs(core)
        self.responses = ResponseStore()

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
                await self.runs.scrub()
            except Exception:
                logging.getLogger(__name__).exception("failed to remove old request text")
            await asyncio.sleep(60)

    def _announce(self) -> None:
        # A fresh event per arrival: several waiters share it, and clearing one
        # event could swallow an arrival another waiter has not seen yet.
        self.arrived, old = asyncio.Event(), self.arrived
        old.set()

    async def submit(self, normalized: dict, agent: str, tag: str | None = None) -> tuple[str, str, asyncio.Future[AnswerIn]]:
        check_size(normalized)
        ex = await self.core.create_execution("model_request", {"agent": agent, "format": normalized["format"],
                                                                 "model": normalized.get("model"), "tag": tag}, "api")
        task = await self.core.open_task(ex.id, "llm", {"source": "bridge", "agent": agent, "tag": tag, **normalized})
        self.tags[task.id] = tag
        await self.core.set_status(ex.id, status="waiting", message="waiting for the Claude session to answer")
        fut: asyncio.Future[AnswerIn] = asyncio.get_running_loop().create_future()
        self.waiters[task.id] = fut
        self._announce()
        return ex.id, task.id, fut

    async def wait_result(self, execution_id: str, task_id: str, fut: asyncio.Future[AnswerIn],
                          normalized: dict) -> tuple[AnswerIn, dict]:
        started = time.perf_counter()
        with tracer().start_as_current_span("bridge.model_request", attributes={
                "companion.execution_id": execution_id, "gen_ai.system": BRIDGE_MODEL,
                "gen_ai.request.model": normalized.get("model") or BRIDGE_MODEL}) as span:
            try:
                ans = await asyncio.wait_for(asyncio.shield(fut), self.timeout_s)
            except (asyncio.TimeoutError, asyncio.CancelledError) as e:
                fut.cancel()
                await self._expire(task_id, execution_id, "caller disconnected" if isinstance(e, asyncio.CancelledError)
                                   else "no answer from the Claude session in time")
                raise
            finally:
                self.waiters.pop(task_id, None)
                tag = self.tags.pop(task_id, None)
            usage = {"input": _estimate_tokens(normalized["messages"]) + _estimate_tokens(normalized["system"]),
                     "output": _estimate_tokens(ans.model_dump())}
            span.set_attribute("gen_ai.usage.input_tokens", usage["input"])
            span.set_attribute("gen_ai.usage.output_tokens", usage["output"])
            span.set_attribute("companion.tool_calls", len(ans.tool_calls))
        latency = round((time.perf_counter() - started) * 1000, 1)
        await self.core.record_usage(provider=BRIDGE_MODEL, model=normalized.get("model") or BRIDGE_MODEL, source="bridge",
                                     execution_id=execution_id, input_tokens=usage["input"], output_tokens=usage["output"],
                                     cost_usd=0.0, latency_ms=latency, tag=tag)
        await self.core.set_status(execution_id, status="succeeded", progress=1.0, message="answered",
                                   result={"tool_calls": [c.name for c in ans.tool_calls], "chars": len(ans.content),
                                           "tokens_estimated": True})
        await self.scrub(task_id)
        return ans, usage

    async def _expire(self, task_id: str, execution_id: str, why: str, *, if_open: bool = False) -> None:
        """`if_open` is for a caller that works from an older list: a request answered meanwhile stays as it is."""
        async with self.core.sessions() as s:
            done = await s.execute(update(SessionTask).where(SessionTask.id == task_id, SessionTask.status.in_(["open", "claimed"]))
                            .values(status="expired", resolved_at=utcnow()))
            await s.commit()
        if if_open and not done.rowcount:
            return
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

    async def next_request(self, wait_s: float, claimer: str = "session",
                           gone: Callable[[], bool] | None = None) -> SessionTask | None:
        """Hands out the oldest unclaimed request and claims it, so parallel servers
        each get a different one. A claim not answered within the TTL is handed out again.
        `gone` tells whether the server hung up while it waited; it then gets no claim."""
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
                        if gone is not None and gone():
                            return None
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
                                       else "gateway restarted before it was answered", if_open=True)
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
        # One at a time, so that of two answers to the same request the second is refused.
        async with self.answer_lock:
            return await self._answer(task_id, ans, actor)

    async def _answer(self, task_id: str, ans: AnswerIn, actor: str) -> dict:
        async with self.core.sessions() as s:
            task = await s.get(SessionTask, task_id)
            if task is None or task.kind != "llm":
                raise NotFound(f"model request {task_id} not found")
            if task.status == "resolved" and task.response == ans.model_dump():
                return {"request_id": task_id, "delivered": True, "duplicate": True,
                        "tool_calls": [c.name for c in ans.tool_calls]}
            if task.status not in ("open", "claimed"):
                raise closed(task)
            check_answer(task.payload, ans)
            fut = self.waiters.get(task_id)
            if fut is None or fut.done():
                task.status, task.resolved_at = "expired", utcnow()
                await s.commit()
                raise closed(task)
            task.status, task.response, task.resolved_by, task.resolved_at = "resolved", ans.model_dump(), actor, utcnow()
            await s.commit()
            if fut.done():  # the agent gave up while this was being saved
                task.status, task.response = "expired", None
                await s.commit()
                raise closed(task)
            fut.set_result(ans)  # right after the check: the agent could give up during any await between them
        return {"request_id": task_id, "delivered": True, "tool_calls": [c.name for c in ans.tool_calls]}


def check_size(normalized: dict) -> None:
    size = len(json.dumps({k: v for k, v in normalized.items() if k != "images"}))
    if size > MAX_PAYLOAD_CHARS:
        raise HTTPException(413, f"request is {size} characters; the bridge accepts up to {MAX_PAYLOAD_CHARS}")


def check_answer(req: dict, ans: AnswerIn) -> None:
    """Raises ValueError for an answer that this request doesn't allow."""
    tools = req.get("tools") or []
    known = {t["name"] for t in tools}
    unknown = [c.name for c in ans.tool_calls if c.name not in known]
    if unknown:
        raise ValueError(f"tool(s) {unknown} are not offered in this request; offered: {sorted(known)}")
    if not ans.content and not ans.tool_calls:
        raise ValueError("give content, tool_calls, or both")
    wrong = choice_problem(req.get("tool_choice"), tools, ans.tool_calls)
    if wrong:
        raise ValueError(f"tool_choice: nothing was delivered; {wrong}. Answer again")
    problems = argument_problems(tools, ans.tool_calls)
    if problems:
        raise ValueError("invalid_arguments: nothing was delivered; fix these and answer again: " + "; ".join(problems))
    bad = None if ans.tool_calls else json_problem(req.get("response_format"), ans.content)
    if bad:
        raise ValueError(f"invalid_json: nothing was delivered; {bad}. Answer again with only that JSON as the content")


def json_problem(response_format: Any, content: str) -> str | None:
    """Checks text against the JSON output the agent asked for."""
    kind = (response_format or {}).get("type")
    if kind not in ("json_object", "json_schema"):
        return None
    try:
        data = json.loads(content)
    except ValueError as e:
        fenced = " (leave out the ``` fence)" if content.lstrip().startswith("```") else ""
        return f"the agent asked for JSON and the content isn't valid JSON{fenced}: {e}"
    if kind == "json_object":
        return None if isinstance(data, dict) else "the agent asked for a JSON object"
    schema = (response_format.get("json_schema") or {}).get("schema")
    return "; ".join(schema_problems(schema, data, "content")) or None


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
    return [p for c in calls for p in schema_problems(schemas.get(c.name), c.arguments, c.name)][:limit]


def schema_problems(schema: Any, value: Any, name: str, limit: int = 5) -> list[str]:
    if not isinstance(schema, dict) or not schema:
        return []
    try:
        # The empty registry keeps a $ref in an agent's schema from triggering a network fetch.
        errors = list(validator_for(schema)(schema, registry=Registry()).iter_errors(value))
    except Exception:  # the agent's own schema is broken; that is not the answer's fault
        return []
    # Long messages start with the whole offending value, so name the broken rule instead.
    return [f"{name}{e.json_path[1:]}: " + (e.message if len(e.message) <= 200 else
            f"breaks {e.validator} {json.dumps(e.validator_value)[:200]}") for e in errors[:limit]]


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
    return {"request_id": task.id, **({"images": v["images"]} if "images" in v else {}),
            "part": part, "parts": parts, "size_chars": len(text), "truncated": parts > 1,
            "text": text[(part - 1) * PART_CHARS:part * PART_CHARS]}


def view_in_parts(task: SessionTask) -> dict:
    first = request_part(task, 1)
    v = view(task)
    if first["parts"] == 1:
        return {**v, "truncated": False, "size_chars": first["size_chars"]}
    return {**{k: v[k] for k in ("request_id", "images", "agent", "format", "model", "created_at") if k in v}, **first,
            "instructions": f"This request is too large for one result. `text` is part 1 of {first['parts']} of its JSON. "
                            f"Call read_model_request for parts 2 to {first['parts']} and read all of them before "
                            "answering. " + v["instructions"]}


def view_after(task: SessionTask, seen: SessionTask | None) -> dict | None:
    """Only what is new in a request, for a chat that still has `seen` in its context. An agent sends its whole
    history with every call, so repeating it would make a run cost the square of its length. None when the request
    doesn't continue `seen`, or when the new part is too large for one result."""
    if seen is None or seen.kind != "llm" or seen.id == task.id or seen.payload.get("scrubbed"):
        return None
    new, old = task.payload, seen.payload
    if any(new.get(k) != old.get(k) for k in ("agent", "tag", "format", "system", "tools",
                                               "tool_choice", "max_tokens", "response_format")):
        return None
    before, images_before = old.get("messages") or [], old.get("images") or []
    messages, images = new.get("messages") or [], new.get("images") or []
    if not before or len(messages) <= len(before) or messages[:len(before)] != before or images[:len(images_before)] != images_before:
        return None
    out = {"request_id": task.id, "continues": seen.id, "agent": new.get("agent"), "new_messages": messages[len(before):],
           **{k: new[k] for k in ("tool_choice", "max_tokens", "response_format") if new.get(k) is not None}}
    if len(images) > len(images_before):
        out["new_images"] = list(range(len(images_before) + 1, len(images) + 1))
    out["instructions"] = (f"Same system prompt, tools and earlier messages as request {seen.id}; `new_messages` follow them. Answer as "
                           f"before. If you no longer have {seen.id} in full, first call read_model_request with request_id {task.id}, part 1 onwards, "
                           "and if it returns `images`, look at every one with view_request_image.")
    return out if len(json.dumps(out, ensure_ascii=False)) <= PART_CHARS else None


def view(task: SessionTask) -> dict:
    p = task.payload
    images = len(p.get("images") or [])
    return {"request_id": task.id, **({"images": images} if images else {}), "agent": p.get("agent"), "format": p.get("format"), "model": p.get("model"),
            "system": p.get("system"), "messages": p.get("messages"), "tools": p.get("tools"),
            "tool_choice": p.get("tool_choice"), "max_tokens": p.get("max_tokens"),
            "response_format": p.get("response_format"), "created_at": task.created_at.isoformat(),
            "instructions": "You are acting as the model for this agent. Reply exactly as the model should: "
                            "answer_model_request with content and/or tool_calls (only tools listed here). "
                            "Do not add commentary meant for the user."
                            + (f" It has {images} image(s): look at each with view_request_image before answering." if images else "")}


def make_router(token: str, core_of) -> APIRouter:
    router = APIRouter()

    def check(authorization: str, x_api_key: str) -> None:
        supplied = (x_api_key or authorization.removeprefix("Bearer ")).strip()
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            raise HTTPException(401, "use the gateway token (~/.claude-companion/gateway.token) as the API key")

    def bridge(request: Request) -> Bridge:
        return request.app.state.bridge

    async def handle(request: Request, body: dict, fmt: str, agent: str, tag: str | None):
        core, b = core_of(request), bridge(request)
        core.require("execute", "api")
        if fmt == "responses":
            normalized = normalize_responses(body, b.responses)
        else:
            normalized = normalize_openai(body) if fmt == "openai" else normalize_anthropic(body)
        normalized = whole_text(normalized)
        input_system = normalized.pop("input_system", [])
        if not normalized["messages"]:
            raise HTTPException(400, f"{'input' if fmt == 'responses' else 'messages'} must not be empty")
        run_id = request.scope.get("nokey_run")
        live = await b.runs.active(run_id) if run_id else None
        if live:
            agent = live.agent
        step = await b.runs.begin(live, normalized) if live else None
        try:
            if step and step.saved:
                produce = saved_answer(step.saved)
            else:
                await b.admit()
                headless = backend_for(normalized.get("model"), core.settings.bridge_default_backend) == "headless"
                produce = await (ask_headless if headless else ask_session)(request, normalized, agent, tag)
        except HTTPException:
            if step:
                b.runs.undo(step)
            raise

        # Text may only go out early when nothing can still change or reject the answer.
        plain = not (normalized["tools"] or normalized.get("response_format") or (live and (live.hold or live.faults)))

        async def answer(emit=None) -> dict:
            try:
                ans, usage = await produce(emit if plain else None)
                if step:
                    ans = await b.runs.complete(step, ans)
            except HTTPException as e:
                if step:
                    await b.runs.failed(step, str(e.detail))
                raise
            except asyncio.CancelledError:
                if step:
                    await b.runs.failed(step, "the agent hung up before the answer")
                raise
            return BUILD[fmt](normalized, ans, usage)

        def remember(full: dict) -> dict:
            if fmt == "responses" and body.get("store") is not False:
                b.responses.put(full["id"], conversation_after(normalized, full), normalized.get("images") or [],
                                input_system)
            return full

        if body.get("stream"):
            return StreamingResponse(stream(fmt, normalized, answer, remember), media_type="text/event-stream")

        # Servers do not cancel a plain request when its client hangs up, so listen for that;
        # otherwise Claude would answer a dead call. The body is read, so the next message is the hang-up.
        async def listen() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass

        work, listener = asyncio.create_task(answer()), asyncio.create_task(listen())
        try:
            await asyncio.wait({work, listener}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            if work.cancelled():
                raise HTTPException(499, "client disconnected")
            return JSONResponse(remember(work.result()))
        finally:
            listener.cancel()
            if not work.done():
                work.cancel()

    async def stream(fmt: str, normalized: dict, answer, remember):
        early: asyncio.Queue[str] = asyncio.Queue()
        work = asyncio.create_task(answer(early.put_nowait))

        async def texts():
            while True:
                get = asyncio.create_task(early.get())
                done, _ = await asyncio.wait({work, get}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    yield get.result()
                    continue
                get.cancel()
                if done:
                    return
                yield None

        full: dict = {}

        async def finish() -> dict:
            full.update(await work)
            return full

        try:
            async for chunk in EVENTS[fmt](normalized, texts(), finish):
                yield chunk
            remember(full)
        except HTTPException as e:
            yield sse({"type": "error", "error": {"type": "timeout" if e.status_code == 504 else "backend_error",
                                                  "message": str(e.detail)}}, "error")
        finally:
            if not work.done():
                work.cancel()

    def saved_answer(ans: AnswerIn):
        async def produce(emit) -> tuple[AnswerIn, dict]:
            return ans, {"input": 0, "output": 0}
        return produce

    async def ask_session(request: Request, normalized: dict, agent: str, tag: str | None):
        b = bridge(request)
        ex_id, task_id, fut = await b.submit(normalized, agent, tag)

        async def produce(emit) -> tuple[AnswerIn, dict]:
            try:
                return await b.wait_result(ex_id, task_id, fut, normalized)
            except asyncio.TimeoutError:
                raise HTTPException(504, "the Claude session did not answer in time; is it serving requests "
                                         "(wait_for_model_request)?") from None
        return produce

    async def ask_headless(request: Request, normalized: dict, agent: str, tag: str | None):
        core, backend = core_of(request), request.app.state.headless
        check_size(normalized)
        if normalized.get("images"):
            raise HTTPException(400, "claude-headless can't take images; use the model claude-session")
        model = normalized.get("model") or HEADLESS_MODEL
        ex = await core.create_execution("model_request", {"agent": agent, "format": normalized["format"], "backend": "headless",
                                                           "model": normalized.get("model"), "tag": tag}, "api")
        await core.set_status(ex.id, status="running", message="claude -p is answering")

        async def produce(emit) -> tuple[AnswerIn, dict]:
            started = time.perf_counter()
            try:
                with tracer().start_as_current_span("bridge.headless_request", attributes={
                        "companion.execution_id": ex.id, "gen_ai.system": HEADLESS_MODEL, "gen_ai.request.model": model}) as span:
                    ans, usage = await backend.answer(normalized, emit)
                    span.set_attribute("gen_ai.usage.input_tokens", usage["input"])
                    span.set_attribute("gen_ai.usage.output_tokens", usage["output"])
                    span.set_attribute("companion.tool_calls", len(ans.tool_calls))
            except asyncio.CancelledError:
                await core.set_status(ex.id, status="cancelled", message="caller disconnected")
                raise
            except HeadlessError as e:
                await core.set_status(ex.id, status="failed", error=str(e)[:500])
                await core.record_usage(provider=HEADLESS_MODEL, model=model, source="bridge", execution_id=ex.id, ok=False,
                                        error=str(e)[:500], tag=tag)
                raise HTTPException(e.status, str(e)) from None
            except Exception as e:
                await core.set_status(ex.id, status="failed", error=f"{type(e).__name__}: {e}"[:500])
                raise
            await core.record_usage(provider=HEADLESS_MODEL, model=model, source="bridge", execution_id=ex.id,
                                    input_tokens=usage["input"], output_tokens=usage["output"], cost_usd=0.0,
                                    latency_ms=round((time.perf_counter() - started) * 1000, 1), tag=tag)
            await core.set_status(ex.id, status="succeeded", progress=1.0, message="answered",
                                  result={"tool_calls": [c.name for c in ans.tool_calls], "chars": len(ans.content),
                                          "cached_tokens": usage["cached"], "api_equivalent_usd": usage.get("api_equivalent_usd")})
            return ans, usage
        return produce

    def endpoint(path: str, fmt: str) -> None:
        @router.post(path, name=fmt)
        async def call(request: Request, authorization: str = Header(default=""), x_api_key: str = Header(default=""),
                       x_agent_name: str = Header(default="agent"), x_companion_tag: str = Header(default="")):
            check(authorization, x_api_key)
            return await handle(request, await request.json(), fmt, x_agent_name[:80], x_companion_tag[:120] or None)

    endpoint("/v1/chat/completions", "openai")
    endpoint("/v1/responses", "responses")
    endpoint("/v1/messages", "anthropic")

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
        hint = {"embeddings": "Claude has no embeddings; use a local model such as sentence-transformers or Ollama",
                "messages/count_tokens": "Token counting isn't supported"}.get(path.rstrip("/"), f"/v1/{path} isn't supported")
        raise HTTPException(404, f"{hint}. Supported: /v1/chat/completions, /v1/responses, /v1/messages, /v1/models")

    @router.get("/api/bridge/{request_id}/images/{n}")
    async def image(request_id: str, n: int, request: Request, authorization: str = Header(default="")):
        check(authorization, "")
        async with core_of(request).sessions() as s:
            task = await s.get(SessionTask, request_id)
        images = (task.payload.get("images") or []) if task is not None and task.kind == "llm" else []
        if not 1 <= n <= len(images):
            raise NotFound(f"model request {request_id} has {len(images)} image(s)")
        return images[n - 1]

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
    async def next_request(request: Request, wait: float = 50, split: bool = False, after: str | None = None,
                           authorization: str = Header(default=""), x_companion_actor: str = Header(default="api")):
        # Splitting is opt-in: an MCP server from before read_model_request could not fetch the rest.
        check(authorization, "")
        b = bridge(request)
        await request.body()  # so that the next message is the hang-up

        # Not request.is_disconnected(): behind the gateway's middleware it always says no.
        async def listen() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass

        listener = asyncio.create_task(listen())
        try:
            task = await b.next_request(min(max(wait, 0), 55), x_companion_actor, listener.done)
        finally:
            listener.cancel()
        if task is None:
            return {"request": None}
        if after:
            async with core_of(request).sessions() as s:
                delta = view_after(task, await s.get(SessionTask, after))
            if delta:
                return {"request": {**delta, **b.timing(task)}}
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

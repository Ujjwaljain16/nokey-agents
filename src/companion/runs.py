"""Agent runs: every model call of one `nokey run`, in order.

A run is what makes an agent debuggable. Its steps can be looked at, replayed
without a model, continued live from any point, held for the developer to edit
before the agent sees them, or broken on purpose to test how the agent copes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections import Counter
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from companion.core import Core, NotFound
from companion.models import AgentRun, RunStep, utcnow
from companion.wire import AnswerIn, DamagedAnswer

HTTP_FAULTS = {
    "rate-limit": (429, "rate_limit: injected by nokey to test your agent", {"Retry-After": "1"}),
    "server-error": (500, "server_error: injected by nokey to test your agent", {}),
    "overloaded": (529, "overloaded: injected by nokey to test your agent", {}),
}
TOOL_FAULTS = ("bad-args", "broken-json", "unknown-tool")
FaultKind = Literal["rate-limit", "server-error", "overloaded", "bad-args", "broken-json", "unknown-tool", "empty", "cut-off"]

# Values that differ on every run without changing what the agent is asking.
_VOLATILE = [
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{32}\b"), "<hex>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"), "<date>"),
]


class Fault(BaseModel):
    kind: FaultKind
    at: int | None = Field(default=None, ge=1)  # None: the first step it fits


class RunIn(BaseModel):
    agent: str = Field(max_length=80)
    command: list[str] = Field(default_factory=list, max_length=200)
    cwd: str = Field(default="", max_length=1000)
    hold: bool = False
    faults: list[Fault] = Field(default_factory=list, max_length=20)
    replay: str | None = Field(default=None, max_length=32)
    replay_until: int | None = Field(default=None, ge=1)  # steps before this one are replayed
    offline: bool = False


class SavedStep(BaseModel):
    request: dict[str, Any]
    response: AnswerIn


class ImportIn(BaseModel):
    agent: str = Field(max_length=80)
    steps: list[SavedStep] = Field(max_length=2000)


class FinishIn(BaseModel):
    exit_code: int | None = None


# comparing requests ---------------------------------------------------------------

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
            return f"message {i} ({n['role']}) changed from {_clip(_said(m))!r} to {_clip(_said(n))!r}"
    if len(a["messages"]) != len(b["messages"]):
        return f"it has {len(b['messages'])} messages, the saved one has {len(a['messages'])}"
    return next((f"{k} changed" for k in ("tool_choice", "response_format", "images") if _steady(a[k]) != _steady(b[k])),
                "nothing changed")


def _said(m: dict) -> str:
    calls = ", ".join(show_call(c) for c in m.get("tool_calls") or [])
    return " ".join(x for x in (m.get("content") or "", calls) if x)


def show_call(c: dict) -> str:
    args = c.get("arguments") or {}
    return f"{c['name']}({', '.join(f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in args.items())})"


def _clip(text: str, n: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"


# what went wrong ------------------------------------------------------------------

def _failed_result(m: dict) -> bool:
    text = (m.get("content") or "").lstrip()
    if m.get("is_error") or text.startswith(("Error", "Traceback", "error:")):
        return True
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("error"))


def findings(steps: list[RunStep], exit_code: int | None, finished: bool) -> list[str]:
    """Problems that can be seen in the steps themselves, without asking a model."""
    out = []
    answered = [s for s in steps if s.response]
    calls = Counter(show_call(c) for s in answered for c in s.response["tool_calls"])
    out += [f"called {_clip(c)} {n} times with the same arguments; it may be in a loop" for c, n in calls.items() if n >= 3]
    seen: set[str] = set()
    for s in steps:
        for m in (s.request or {}).get("messages") or []:
            if m["role"] == "tool" and m.get("tool_call_id") not in seen and _failed_result(m):
                seen.add(m.get("tool_call_id"))
                out.append(f"a tool failed before step {s.n}: {_clip(m['content'])}")
    out += [f"step {s.n} got no answer: {_clip(s.error)}" for s in steps if s.error and not s.fault]
    if finished and answered:
        last = answered[-1].response["tool_calls"]
        if last and exit_code:
            out.append(f"it stopped with exit code {exit_code} right after being told to call {_clip(show_call(last[0]))}")
        elif last:
            out.append("it ended while the model still wanted a tool call; a step limit may be too low")
        elif exit_code:
            out.append(f"it stopped with exit code {exit_code} after its last answer")
    return out


# faults ----------------------------------------------------------------------------

def damage(kind: str, ans: AnswerIn, req: dict) -> DamagedAnswer | None:
    """The answer with one realistic model mistake in it, or None when the mistake doesn't fit this answer."""
    if kind in TOOL_FAULTS and not ans.tool_calls:
        return None
    out = DamagedAnswer(**ans.model_dump())
    if kind == "bad-args":
        call = out.tool_calls[0]
        schema = next((t["parameters"] for t in req.get("tools", []) if t["name"] == call.name), None) or {}
        required = [k for k in schema.get("required", []) if k in call.arguments] or list(call.arguments)
        if not required:
            return None
        call.arguments = {k: v for k, v in call.arguments.items() if k != required[0]}
    elif kind == "broken-json":
        if req.get("format") == "anthropic":  # its tool arguments travel as an object, never as text
            return None
        out.broken_json = True
    elif kind == "unknown-tool":
        out.tool_calls[0].name += "_v2"
    elif kind == "empty":
        out.content, out.tool_calls = "", []
    elif kind == "cut-off":
        if not ans.content or ans.tool_calls:
            return None
        out.content, out.cut_off = ans.content[:len(ans.content) // 2], True
    return out


# live runs ---------------------------------------------------------------------------

class Live:
    """A run that is being executed now."""

    def __init__(self, run: AgentRun, taken: int):
        self.id = run.id
        self.agent = run.agent
        self.options = RunIn.model_validate(run.options)
        self.count = taken
        self.hold = self.options.hold
        self.faults = list(self.options.faults)
        self.saved: list[RunStep] | None = None
        self.lock = asyncio.Lock()


class Step:
    def __init__(self, live: Live, n: int, req: dict):
        self.live, self.n, self.req = live, n, req
        self.key = fingerprint(req)
        self.saved: AnswerIn | None = None
        self.started = time.perf_counter()


class Held:
    def __init__(self, step: Step, ans: AnswerIn):
        self.step, self.ans = step, ans
        self.decision: asyncio.Future[AnswerIn] = asyncio.get_running_loop().create_future()

    def view(self) -> dict:
        last = next((m for m in reversed(self.step.req["messages"]) if m["role"] != "assistant"), None)
        return {"step": self.step.n, "agent": self.step.live.agent, "asked": _clip(_said(last), 400) if last else "",
                "answer": self.ans.model_dump()}


class Runs:
    def __init__(self, core: Core):
        self.core = core
        self.live: dict[str, Live] = {}
        self.held: dict[str, list[Held]] = {}
        self.changed = asyncio.Event()

    def _wake(self) -> None:
        self.changed, old = asyncio.Event(), self.changed
        old.set()

    @property
    def keeps_text(self) -> bool:
        return self.core.settings.bridge_retention_days != 0

    async def create(self, spec: RunIn) -> AgentRun:
        if spec.replay:
            source = await self.get(spec.replay)
            if not any(s.response for s in await self.steps(source.id)):
                raise ValueError(f"run {source.id} has no saved answers to replay (see COMPANION_BRIDGE_RETENTION_DAYS)")
        async with self.core.sessions() as s:
            run = AgentRun(id=secrets.token_hex(4), agent=spec.agent, command=spec.command, cwd=spec.cwd,
                           options=spec.model_dump(exclude={"command", "cwd"}), parent_id=spec.replay)
            s.add(run)
            await s.commit()
            return run

    async def import_steps(self, spec: ImportIn) -> AgentRun:
        run = await self.create(RunIn(agent=spec.agent))
        async with self.core.sessions() as s:
            s.add_all([RunStep(run_id=run.id, n=n, key=fingerprint(x.request), request=x.request, response=x.response.model_dump(),
                               source="imported") for n, x in enumerate(spec.steps, 1)])
            await s.commit()
        await self.finish(run.id, None)
        return run

    async def get(self, run_id: str) -> AgentRun:
        async with self.core.sessions() as s:
            if run_id == "last":
                run = await s.scalar(select(AgentRun).order_by(AgentRun.created_at.desc()).limit(1))
            else:
                run = await s.get(AgentRun, run_id)
        if run is None:
            raise NotFound("no runs yet; start one with `nokey run`" if run_id == "last" else f"run {run_id} not found")
        return run

    async def steps(self, run_id: str) -> list[RunStep]:
        async with self.core.sessions() as s:
            return list((await s.scalars(select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.n, RunStep.id))).all())

    async def active(self, run_id: str) -> Live:
        if run_id not in self.live:
            run = await self.get(run_id)
            async with self.core.sessions() as s:
                taken = await s.scalar(select(func.max(RunStep.n)).where(RunStep.run_id == run.id))
            self.live.setdefault(run.id, Live(run, taken or 0))
        return self.live[run_id]

    async def finish(self, run_id: str, exit_code: int | None) -> None:
        async with self.core.sessions() as s:
            await s.execute(update(AgentRun).where(AgentRun.id == run_id).values(exit_code=exit_code, finished_at=utcnow()))
            await s.commit()
        self.live.pop(run_id, None)

    async def _record(self, step: Step, source: str, response: dict | None = None, original: dict | None = None,
                      fault: str | None = None, error: str | None = None) -> None:
        request = {k: v for k, v in step.req.items() if k != "images"}
        if step.req.get("images"):
            request["image_hashes"] = canonical(step.req)["images"]
        async with self.core.sessions() as s:
            s.add(RunStep(run_id=step.live.id, n=step.n, key=step.key, source=source, fault=fault, error=error,
                          request=request if self.keeps_text else None, response=response if self.keeps_text else None,
                          original=original if self.keeps_text else None,
                          ms=round((time.perf_counter() - step.started) * 1000, 1)))
            await s.commit()

    async def begin(self, live: Live, req: dict) -> Step:
        """Numbers a model call and finds its saved answer. Raises when the call should fail instead."""
        async with live.lock:
            step = Step(live, live.count + 1, req)
            for f in live.faults:
                if f.kind in HTTP_FAULTS and f.at in (None, step.n):
                    live.faults.remove(f)
                    await self._record(step, "fault", fault=f.kind)
                    status, detail, headers = HTTP_FAULTS[f.kind]
                    raise HTTPException(status, detail, headers=headers or None)
            live.count += 1
            o = live.options
            if not o.replay or (o.replay_until and step.n >= o.replay_until):
                return step
            if live.saved is None:
                live.saved = [s for s in await self.steps(o.replay) if s.response and s.request]
            usable = [s for s in live.saved if not o.replay_until or s.n < o.replay_until]
            match = next((s for s in usable if s.key == step.key), None)
            if match:
                live.saved.remove(match)
                step.saved = AnswerIn.model_validate(match.original or match.response if match.fault else match.response)
            elif o.offline:
                near = next((s for s in live.saved if s.n == step.n), None)
                why = first_change(near.request, req) if near else "the saved run has no such step"
                await self._record(step, "live", error=f"doesn't match the saved run: {why}")
                # Not 409: the SDKs would retry it.
                raise HTTPException(422, f"replay_mismatch: step {step.n} doesn't match the saved run: {why}")
            return step

    async def complete(self, step: Step, ans: AnswerIn) -> AnswerIn:
        """Lets the developer and any planned fault change an answer, then records what the agent gets."""
        source, original, fault = "replay" if step.saved else "live", None, None
        live = step.live
        if live.hold:
            held = Held(step, ans)
            queue = self.held.setdefault(live.id, [])
            queue.append(held)
            self._wake()
            try:
                decided = await held.decision
            finally:
                queue.remove(held)
            if decided != ans:
                source, original, ans = "edited", ans.model_dump(), decided
        for f in live.faults:
            if f.kind not in HTTP_FAULTS and f.at in (None, step.n):
                broken = damage(f.kind, ans, step.req)
                if broken:
                    live.faults.remove(f)
                    original, fault, ans = ans.model_dump(), f.kind, broken
                    break
        await self._record(step, source, ans.model_dump(), original, fault)
        return ans

    async def failed(self, step: Step, why: str) -> None:
        await self._record(step, "live", error=why[:500])

    def undo(self, step: Step) -> None:
        """For a call that was refused before anything happened, so its retry gets the same number."""
        step.live.count -= 1

    async def next_held(self, run_id: str, wait_s: float) -> dict | None:
        deadline = time.monotonic() + wait_s
        while True:
            changed = self.changed
            waiting = [h for h in self.held.get(run_id, []) if not h.decision.done()]
            if waiting:
                return waiting[0].view()
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                await asyncio.wait_for(changed.wait(), left)
            except asyncio.TimeoutError:
                return None

    def decide(self, run_id: str, n: int, ans: AnswerIn | None, check) -> None:
        held = next((h for h in self.held.get(run_id, []) if h.step.n == n and not h.decision.done()), None)
        if held is None:
            raise NotFound(f"step {n} of run {run_id} isn't waiting for a decision")
        if ans is not None:
            check(held.step.req, ans)
        held.decision.set_result(ans or held.ans)

    def release(self, run_id: str) -> None:
        if run_id in self.live:
            self.live[run_id].hold = False
        for h in self.held.get(run_id, []):
            if not h.decision.done():
                h.decision.set_result(h.ans)

    async def scrub(self) -> None:
        days = self.core.settings.bridge_retention_days
        if days is None:
            return
        async with self.core.sessions() as s:
            await s.execute(update(RunStep).where(RunStep.created_at <= utcnow() - timedelta(days=days), RunStep.request.is_not(None))
                            .values(request=None, response=None, original=None))
            await s.commit()

    # views
    async def summary(self, run: AgentRun, steps: list[RunStep]) -> dict:
        return {"id": run.id, "agent": run.agent, "command": run.command, "cwd": run.cwd, "parent_id": run.parent_id,
                "created_at": run.created_at.isoformat(), "finished": run.finished_at is not None, "exit_code": run.exit_code,
                "steps": max((s.n for s in steps), default=0), "live_steps": sum(s.source in ("live", "edited") for s in steps),
                "faults": [s.fault for s in steps if s.fault]}

    async def detail(self, run_id: str) -> dict:
        run = await self.get(run_id)
        steps = await self.steps(run.id)
        return {**await self.summary(run, steps), "findings": findings(steps, run.exit_code, run.finished_at is not None),
                "timeline": [{"n": s.n, "source": s.source, "fault": s.fault, "error": s.error, "ms": s.ms, "request": s.request,
                              "response": s.response, "original": s.original} for s in steps]}


def make_router(runs_of, check, actor_dep) -> APIRouter:
    """`check` raises ValueError for an answer the request doesn't allow."""
    r = APIRouter(prefix="/api/runs")

    def not_from_mcp(actor: str) -> None:
        if actor == "mcp":
            raise HTTPException(403, "held answers are the developer's to decide, in their terminal")

    @r.post("")
    async def create(spec: RunIn, request: Request, actor: str = actor_dep):
        run = await runs_of(request).create(spec)
        return {"id": run.id}

    @r.post("/import")
    async def import_run(spec: ImportIn, request: Request, actor: str = actor_dep):
        return {"id": (await runs_of(request).import_steps(spec)).id}

    @r.get("")
    async def recent(request: Request, limit: int = 20, actor: str = actor_dep):
        runs = runs_of(request)
        async with runs.core.sessions() as s:
            rows = (await s.scalars(select(AgentRun).order_by(AgentRun.created_at.desc()).limit(min(max(limit, 1), 200)))).all()
        return {"runs": [await runs.summary(x, await runs.steps(x.id)) for x in rows]}

    @r.get("/{run_id}")
    async def detail(run_id: str, request: Request, actor: str = actor_dep):
        return await runs_of(request).detail(run_id)

    @r.post("/{run_id}/finish")
    async def finish(run_id: str, body: FinishIn, request: Request, actor: str = actor_dep):
        await runs_of(request).finish(run_id, body.exit_code)
        return await runs_of(request).detail(run_id)

    @r.get("/{run_id}/held")
    async def held(run_id: str, request: Request, wait: float = 0, actor: str = actor_dep):
        return {"held": await runs_of(request).next_held(run_id, min(max(wait, 0), 30))}

    @r.post("/{run_id}/held/{n}")
    async def decide(run_id: str, n: int, request: Request, answer: AnswerIn | None = None, actor: str = actor_dep):
        not_from_mcp(actor)
        runs_of(request).decide(run_id, n, answer, check)
        return {"ok": True}

    @r.post("/{run_id}/release")
    async def release(run_id: str, request: Request, actor: str = actor_dep):
        not_from_mcp(actor)
        runs_of(request).release(run_id)
        return {"ok": True}

    return r

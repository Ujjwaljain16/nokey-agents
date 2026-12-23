"""Limits on how much of the person's plan serving can use, how long request
text is kept, and what each API feature does on the session bridge."""

import asyncio
import json
from datetime import timedelta

import pytest

from companion.models import SessionTask, utcnow

TOOL = {"name": "look", "description": "", "parameters": {"type": "object", "properties": {}}}
OPENAI_TOOLS = [{"type": "function", "function": TOOL}, {"type": "function", "function": {**TOOL, "name": "other"}}]
ANTHROPIC_TOOLS = [{"name": n, "input_schema": TOOL["parameters"]} for n in ("look", "other")]


async def ask(gw, path="/v1/chat/completions", messages=None, count=1, **body):
    call = asyncio.create_task(gw.post(path, json={
        "model": "claude-session", "max_tokens": 50, "messages": messages or [{"role": "user", "content": "secret words"}], **body}))
    for _ in range(200):
        if call.done() or len((await gw.get("/api/bridge/pending")).json()["requests"]) >= count:
            return call
        await asyncio.sleep(0.02)
    raise AssertionError("request never reached the queue")


async def claim(gw):
    return (await gw.get("/api/bridge/next", params={"wait": 0})).json()["request"]


async def answer(gw, request, **body):
    return await gw.post(f"/api/bridge/{request['request_id']}/answer", json=body)


async def serve_one(gw, **kw):
    call = await ask(gw, **kw)
    req = await claim(gw)
    assert (await answer(gw, req, content="done")).status_code == 200
    assert (await call).status_code == 200
    return req["request_id"]


async def test_daily_limit_refuses_and_survives_a_restart(gw):
    gw.core.settings.bridge_daily_limit = 2
    await serve_one(gw)
    await serve_one(gw)
    r = await gw.post("/v1/messages", json={"model": "claude-session", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 429 and "daily_limit" in r.text and r.headers["retry-after"]
    assert (await gw.get("/api/usage")).json()["bridge"]["today"] == 2  # the refused call isn't counted
    gw.bridge.day = None  # what a restart forgets
    assert (await gw.bridge.meter())["today"] == 2
    gw.core.settings.bridge_daily_limit = 0
    await serve_one(gw)


async def test_per_minute_limit_stops_a_looping_agent(gw):
    gw.core.settings.bridge_per_minute_limit = 2
    await serve_one(gw)
    await serve_one(gw)
    r = await gw.post("/v1/chat/completions", json={"model": "claude-session", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 429 and "rate_limit" in r.text and 1 <= int(r.headers["retry-after"]) <= 60
    for i in range(len(gw.bridge.recent)):
        gw.bridge.recent[i] -= 61
    await serve_one(gw)


async def test_limits_also_cover_the_headless_backend(gw):
    gw.core.settings.bridge_daily_limit = 1
    await serve_one(gw)
    r = await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 429


async def test_helper_cap_holds_even_when_more_helpers_ask(gw):
    gw.core.settings.bridge_max_helpers = 2
    calls = [await ask(gw, count=i + 1) for i in range(3)]
    got = [t for t in await asyncio.gather(*(gw.bridge.next_request(0, f"h{i}") for i in range(3))) if t]
    assert len(got) == 2
    pending = (await gw.get("/api/bridge/pending")).json()
    assert pending["unclaimed"] == 1 and pending["free_slots"] == 0
    waiting = asyncio.create_task(gw.bridge.next_request(10, "h3"))
    await gw.post(f"/api/bridge/{got[0].id}/answer", json={"content": "a"})
    third = await asyncio.wait_for(waiting, 5)  # a freed slot is picked up without a new arrival
    for t in (got[1], third):
        await gw.post(f"/api/bridge/{t.id}/answer", json={"content": "a"})
    assert [r.status_code for r in await asyncio.gather(*calls)] == [200] * 3


async def stored(gw, task_id):
    async with gw.core.sessions() as s:
        t = await s.get(SessionTask, task_id)
        return json.dumps([t.payload, t.response])


async def test_request_text_is_kept_by_default_and_removed_when_asked(gw):
    kept = await serve_one(gw)
    assert await gw.bridge.scrub() == 0 and "secret words" in await stored(gw, kept)

    gw.core.settings.bridge_retention_days = 0
    gone = await serve_one(gw)
    assert "secret" not in await stored(gw, gone) and "done" not in await stored(gw, gone)

    gw.core.settings.bridge_retention_days = 7
    assert await gw.bridge.scrub() == 0  # not old enough
    async with gw.core.sessions() as s:
        (await s.get(SessionTask, kept)).resolved_at = utcnow() - timedelta(days=8)
        await s.commit()
    assert await gw.bridge.scrub() == 1 and "secret" not in await stored(gw, kept)
    assert await gw.bridge.scrub() == 0
    st = (await gw.get("/api/bridge/stats")).json()
    assert st["served_total"] == 2 and st["by_agent"]["agent"]["served"] == 2


@pytest.mark.parametrize("path,tools,must,named,none", [
    ("/v1/chat/completions", OPENAI_TOOLS, "required", {"type": "function", "function": {"name": "look"}}, "none"),
    ("/v1/messages", ANTHROPIC_TOOLS, {"type": "any"}, {"type": "tool", "name": "look"}, {"type": "none"}),
])
async def test_tool_choice_is_enforced(gw, path, tools, must, named, none):
    look, other = {"name": "look", "arguments": {}}, {"name": "other", "arguments": {}}
    for choice, wrong, right in ((must, {"content": "no"}, {"tool_calls": [other]}),
                                 (named, {"tool_calls": [other]}, {"tool_calls": [look]}),
                                 (none, {"tool_calls": [look]}, {"content": "ok"})):
        call = await ask(gw, path, tools=tools, tool_choice=choice)
        req = await claim(gw)
        r = await answer(gw, req, **wrong)
        assert r.status_code == 422 and "tool_choice" in r.text, choice
        assert (await answer(gw, req, **right)).status_code == 200, choice
        assert (await call).status_code == 200


@pytest.mark.parametrize("path,image", [
    ("/v1/chat/completions", {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}),
    ("/v1/messages", {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}),
])
async def test_images_leave_a_visible_mark(gw, path, image):
    for content in ([{"type": "text", "text": "what is this?"}, image], [image]):
        call = await ask(gw, path, [{"role": "user", "content": content}])
        req = await claim(gw)
        assert "[image omitted]" in req["messages"][0]["content"] and "AAAA" not in json.dumps(req)
        await answer(gw, req, content="I can't see it")
        await call


async def test_too_large_request_is_refused(gw):
    r = await gw.post("/v1/messages", json={"model": "claude-session", "max_tokens": 5,
                                            "messages": [{"role": "user", "content": "x" * 200_001}]})
    assert r.status_code == 413 and "200000" in r.text


async def test_thinking_blocks_in_history_are_dropped_quietly(gw):
    call = await ask(gw, "/v1/messages", [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "s"}, {"type": "text", "text": "hello"}]},
        {"role": "user", "content": "more"}])
    req = await claim(gw)
    assert [m["content"] for m in req["messages"]] == ["hi", "hello", "more"]
    await answer(gw, req, content="ok")
    await call

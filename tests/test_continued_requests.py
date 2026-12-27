"""A chat that serves a whole run gets each later request as only its new messages, and two
answers to one request can't both win."""

import asyncio
import os
import stat
import sys

import pytest
from mcp.client.client import Client

from companion.models import SessionTask
from companion.runs import Live, RunIn, Step
from companion.wire import AnswerIn
from tests.test_mcp_contract import live_gateway, stdio_params  # noqa: F401  (fixture)
from tests.test_serving_limits import OPENAI_TOOLS, answer, ask, claim

FIRST = [{"role": "system", "content": "You are helpful."}, {"role": "user", "content": "look around"}]
CALL = {"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}
SECOND = [*FIRST, {"role": "assistant", "content": None, "tool_calls": [CALL]}, {"role": "tool", "tool_call_id": "c1", "content": "a tree"}]


async def first_step(gw, **body):
    call = await ask(gw, messages=FIRST, tools=OPENAI_TOOLS, **body)
    req = await claim(gw)
    await answer(gw, req, tool_calls=[{"name": "look", "arguments": {}}])
    await call
    return req["request_id"]


async def next_after(gw, seen, messages, **body):
    call = await ask(gw, messages=messages, **{"tools": OPENAI_TOOLS, **body})
    req = (await gw.get("/api/bridge/next", params={"wait": 0, "split": True, "after": seen})).json()["request"]
    await answer(gw, req, content="done")
    assert (await call).status_code == 200
    return req


async def test_continued_request_has_only_new_messages(gw):
    seen = await first_step(gw)
    req = await next_after(gw, seen, SECOND)
    assert req["continues"] == seen and [m["role"] for m in req["new_messages"]] == ["assistant", "tool"]
    assert not {"system", "tools", "messages"} & set(req) and req["expires_in_s"] > 0


async def test_anything_else_comes_in_full(gw):
    seen = await first_step(gw)
    changed_system = [{"role": "system", "content": "Be rude."}, *SECOND[1:]]
    edited_history = [FIRST[0], {"role": "user", "content": "other"}, *SECOND[2:]]
    big = [*SECOND[:3], {**SECOND[3], "content": "x" * 30_000}]
    for messages, body in ((changed_system, {}), (edited_history, {}), (FIRST, {}), (big, {}), (SECOND, {"tools": OPENAI_TOOLS[:1]})):
        assert "continues" not in await next_after(gw, seen, messages, **body)
    assert "continues" not in await next_after(gw, "unknown", SECOND)


@pytest.mark.parametrize("before, now", [
    ({"tool_choice": "required"}, {}),
    ({}, {"tool_choice": "none"}),
    ({"max_tokens": 50}, {"max_tokens": None}),
    ({"response_format": {"type": "json_object"}}, {}),
])
async def test_changed_constraints_come_in_full(gw, before, now):
    seen = await first_step(gw, **before)
    req = await next_after(gw, seen, SECOND, **now)
    assert "continues" not in req and len(req["messages"]) == 3
    assert req["tool_choice"] == now.get("tool_choice") and req["response_format"] is None
    assert req["max_tokens"] == now.get("max_tokens", 50)  # ask() sends 50 unless told otherwise


async def test_unchanged_constraints_still_continue(gw):
    seen = await first_step(gw, tool_choice="auto", max_tokens=50)
    req = await next_after(gw, seen, SECOND, tool_choice="auto", max_tokens=50)
    assert req["continues"] == seen and req["max_tokens"] == 50


@pytest.mark.parametrize("field", ["agent", "tag", "format"])
async def test_another_agent_is_never_a_continuation(gw, field):
    from companion.bridge import view_after

    old = {"agent": "a", "tag": "t", "format": "openai", "messages": FIRST}
    seen = SessionTask(id="one", kind="llm", payload=old)
    new = {**old, "messages": SECOND}
    assert view_after(SessionTask(id="two", kind="llm", payload=new), seen)["continues"] == "one"
    assert view_after(SessionTask(id="two", kind="llm", payload={**new, field: "other"}), seen) is None


async def test_new_images_are_listed_and_a_swapped_one_is_noticed(gw):
    from companion.bridge import view_after

    old = {"messages": FIRST, "images": ["cat"]}
    seen = SessionTask(id="one", kind="llm", payload=old)
    more = view_after(SessionTask(id="two", kind="llm", payload={"messages": SECOND, "images": ["cat", "dog", "owl"]}), seen)
    assert more["new_images"] == [2, 3] and "request_id two" in more["instructions"]
    assert view_after(SessionTask(id="two", kind="llm", payload={"messages": SECOND, "images": ["dog"]}), seen) is None


async def test_rereading_a_continued_request_tells_of_earlier_images(gw):
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    first = [FIRST[0], {"role": "user", "content": [{"type": "text", "text": "look around"}, picture]}]
    call = await ask(gw, messages=first, tools=OPENAI_TOOLS)
    one = await claim(gw)
    await answer(gw, one, tool_calls=[{"name": "look", "arguments": {}}])
    await call
    call = await ask(gw, messages=[*first, *SECOND[2:]], tools=OPENAI_TOOLS)
    params = {"wait": 0, "split": True, "after": one["request_id"]}
    two = (await gw.get("/api/bridge/next", params=params)).json()["request"]
    assert two["continues"] == one["request_id"] and "new_images" not in two
    assert (await gw.get(f"/api/bridge/{two['request_id']}/parts/1")).json()["images"] == 1
    await answer(gw, two, content="done")
    assert (await call).status_code == 200


async def test_removed_text_cannot_be_continued(gw):
    gw.core.settings.bridge_retention_days = 0
    seen = await first_step(gw)
    req = await next_after(gw, seen, SECOND)
    assert "continues" not in req and req["system"] == "You are helpful."


async def test_answering_over_mcp_brings_the_next_request(live_gateway):  # noqa: F811
    import httpx

    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60) as agent:
        async def run():
            for messages in (FIRST, SECOND):
                r = await agent.post("/v1/chat/completions", json={"model": "claude-session", "messages": messages, "tools": OPENAI_TOOLS})
            return r.json()["choices"][0]["message"]["content"]

        run_task = asyncio.create_task(run())
        async with Client(stdio_params(live_gateway)) as c:
            async def call(tool, **args):
                return (await c.call_tool(tool, args)).structured_content

            one = (await call("wait_for_model_request", wait_seconds=20))["request"]
            out = await call("answer_model_request", request_id=one["request_id"], next_wait_seconds=20,
                             tool_calls=[{"name": "look", "arguments": {}}])
            two = out["request"]
            assert out["delivered"] and two["continues"] == one["request_id"] and two["new_messages"][-1]["content"] == "a tree"
            full = await call("read_model_request", request_id=two["request_id"], part=1)
            assert "You are helpful." in full["text"]
            last = await call("answer_model_request", request_id=two["request_id"], content="I see a tree", next_wait_seconds=1)
            assert last["delivered"] and last["request"] is None
        assert await run_task == "I see a tree"


async def test_only_one_of_two_simultaneous_answers_is_delivered(gw):
    call = await ask(gw)
    req = await claim(gw)
    results = await asyncio.gather(answer(gw, req, content="a"), answer(gw, req, content="b"))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = "a" if results[0].status_code == 200 else "b"
    assert (await call).json()["choices"][0]["message"]["content"] == winner


async def test_agent_that_gives_up_while_an_answer_is_saved(gw, monkeypatch):
    call = await ask(gw)
    req = await claim(gw)
    fut = gw.bridge.waiters[req["request_id"]]
    monkeypatch.setattr("companion.bridge.check_answer", lambda *a: asyncio.get_running_loop().call_soon(fut.cancel))
    r = await answer(gw, req, content="late")
    assert r.status_code == 410 and "expired" in r.text
    assert (await call).status_code == 499
    async with gw.core.sessions() as s:
        assert (await s.get(SessionTask, req["request_id"])).status == "expired"
    assert [e["status"] for e in (await gw.get("/api/executions")).json()] == ["failed"] and gw.bridge.tags == {}


async def test_answer_counts_from_the_moment_it_is_saved(gw, monkeypatch):
    """The agent hangs up while the session that saved the answer closes."""
    call = await ask(gw)
    req = await claim(gw)
    fut, sessions = gw.bridge.waiters[req["request_id"]], gw.core.sessions

    class HangUpOnClose:
        def __init__(self):
            self.session = sessions()

        async def __aenter__(self):
            return await self.session.__aenter__()

        async def __aexit__(self, *error):
            await self.session.__aexit__(*error)
            fut.cancel()

    monkeypatch.setattr(gw.core, "sessions", HangUpOnClose)
    r = await answer(gw, req, content="just in time")
    assert r.status_code == 200 and (await call).json()["choices"][0]["message"]["content"] == "just in time"


async def test_poll_with_an_old_list_leaves_an_answered_request_alone(gw):
    call = await ask(gw)
    req = await claim(gw)
    await answer(gw, req, content="done")
    await call
    async with gw.core.sessions() as s:
        task = await s.get(SessionTask, req["request_id"])
    await gw.bridge._expire(task.id, task.execution_id, "caller disconnected", if_open=True)
    assert [e["status"] for e in (await gw.get("/api/executions")).json()] == ["succeeded"]


async def test_chat_that_hung_up_claims_nothing(live_gateway):  # noqa: F811
    import httpx

    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        with pytest.raises(httpx.ReadTimeout):
            await c.get("/api/bridge/next", params={"wait": 20}, timeout=1)
        call = asyncio.create_task(c.post("/v1/chat/completions", json={"model": "claude-session", "messages": FIRST}))
        await asyncio.sleep(3)  # longer than the abandoned poll takes to look again
        req = (await c.get("/api/bridge/next", params={"wait": 5})).json()["request"]
        assert req is not None
        await c.post(f"/api/bridge/{req['request_id']}/answer", json={"content": "hi"})
        assert (await call).status_code == 200


async def test_failed_wait_does_not_hide_a_delivered_answer(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from companion import mcp_server

    async def delivered(*a, **k):
        return {"delivered": True}

    async def broken(*a):
        raise ToolError("gateway request failed")

    monkeypatch.setattr(mcp_server, "_call", delivered)
    monkeypatch.setattr(mcp_server, "_next_request", broken)
    out = await mcp_server.answer_model_request(None, "r1", content="x", next_wait_seconds=1)
    assert out == {"delivered": True, "request": None, "next_error": "gateway request failed"}


async def test_undo_never_hands_out_a_step_number_twice(gw):
    run = await gw.bridge.runs.create(RunIn(agent="a"))
    live = Live(run, 0)
    req = {"messages": [{"role": "user", "content": "x"}]}
    one, two = await gw.bridge.runs.begin(live, req), await gw.bridge.runs.begin(live, req)
    gw.bridge.runs.undo(one)
    assert (await gw.bridge.runs.begin(live, req)).n == 3
    assert isinstance(two, Step) and AnswerIn()


def test_empty_token_is_refused(settings):
    settings.gateway_token()
    settings.token_path.write_text("")
    with pytest.raises(RuntimeError, match="is empty"):
        settings.gateway_token()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no file modes")
def test_token_and_folder_are_private(settings):
    def mode(p):
        return stat.S_IMODE(os.stat(p).st_mode)

    settings.home.chmod(0o755)
    token = settings.gateway_token()
    assert mode(settings.home) == 0o700 and mode(settings.token_path) == 0o600
    settings.token_path.chmod(0o644)  # made by an older version
    assert settings.gateway_token() == token and mode(settings.token_path) == 0o600

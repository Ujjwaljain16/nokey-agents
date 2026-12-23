"""Session model bridge: real OpenAI and Anthropic SDK clients talk to a live
gateway while a stand-in for the Claude session serves the requests through
the same endpoints the MCP tools use."""

import asyncio
import json
import sys
from pathlib import Path

import anthropic
import httpx
import openai
import pytest

from tests.test_mcp_contract import live_gateway  # noqa: F401  (fixture)

sys.path.insert(0, str(Path(__file__).parent.parent / "examples" / "agents"))
import anthropic_sdk_agent  # noqa: E402
import trip_agent  # noqa: E402


def stand_in_claude(req: dict) -> dict:
    """Plays the model for the example agents, deciding from the transcript."""
    msgs = req["messages"]
    names = {t["name"] for t in req["tools"]}
    done = [m for m in msgs if m["role"] == "tool"]
    if "road_distance_km" in names:
        if not done:
            return {"tool_calls": [{"name": "road_distance_km", "arguments": {"a": "Paris", "b": "Berlin"}}]}
        if len(done) == 1:
            km = json.loads(done[0]["content"])["km"]
            return {"content": "Converting.", "tool_calls": [{"name": "calculate", "arguments": {"expression": f"{km} * 0.621371"}}]}
        miles = json.loads(done[1]["content"])["result"]
        return {"content": f"Paris to Berlin is 878 km by road, about {miles} miles."}
    if not done:
        return {"tool_calls": [{"name": "get_stock", "arguments": {"sku": "A-100"}},
                               {"name": "get_stock", "arguments": {"sku": "B-200"}}]}
    return {"content": "A-100 has 12 units; B-200 is out of stock."}


async def serve(base: str, token: str, stop: asyncio.Event, seen: list):
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}", "X-Companion-Actor": "mcp"},
                                 timeout=30) as c:
        while not stop.is_set():
            r = (await c.get("/api/bridge/next", params={"wait": 1})).json()
            if r["request"]:
                seen.append(r["request"])
                ans = await c.post(f"/api/bridge/{r['request']['request_id']}/answer", json=stand_in_claude(r["request"]))
                assert ans.status_code == 200, ans.text


async def with_server(settings, work):
    base, token = f"http://127.0.0.1:{settings.port}", settings.gateway_token()
    stop, seen = asyncio.Event(), []
    server = asyncio.create_task(serve(base, token, stop, seen))
    try:
        return await asyncio.to_thread(work, base, token), seen
    finally:
        stop.set()
        await server


async def test_openai_sdk_agent_runs_on_session_bridge(live_gateway):  # noqa: F811
    def work(base, token):
        client = openai.OpenAI(base_url=f"{base}/v1", api_key=token, default_headers={"X-Agent-Name": "trip_agent"})
        return trip_agent.run("How far is Paris from Berlin, in miles?", client, "claude-session")

    result, seen = await with_server(live_gateway, work)
    assert result["answer"].startswith("Paris to Berlin is 878 km") and result["steps"] == 3
    assert [c["name"] for c in result["tool_calls"]] == ["road_distance_km", "calculate"]
    assert result["tool_calls"][1]["result"]["result"] == pytest.approx(545.564, abs=0.01)
    assert seen[0]["agent"] == "trip_agent" and seen[0]["system"].startswith("You are a travel assistant")
    assert seen[2]["messages"][1]["tool_calls"][0]["name"] == "road_distance_km"  # history normalised for Claude


async def test_anthropic_sdk_agent_with_parallel_tool_calls(live_gateway):  # noqa: F811
    def work(base, token):
        client = anthropic.Anthropic(base_url=base, api_key=token, max_retries=0)
        return anthropic_sdk_agent.run("Do we have A-100 and B-200?", client, "claude-session")

    result, seen = await with_server(live_gateway, work)
    assert result["answer"] == "A-100 has 12 units; B-200 is out of stock."
    assert [c["args"]["sku"] for c in result["tool_calls"]] == ["A-100", "B-200"]
    assert [m["role"] for m in seen[1]["messages"]] == ["user", "assistant", "tool", "tool"]


async def test_streaming_both_formats(live_gateway):  # noqa: F811
    def work(base, token):
        oa = openai.OpenAI(base_url=f"{base}/v1", api_key=token)
        chunks = list(oa.chat.completions.create(model="claude-session", stream=True, tools=trip_agent.TOOLS,
                                                 messages=[{"role": "user", "content": "distance?"}]))
        call = chunks[1].choices[0].delta.tool_calls[0]
        an = anthropic.Anthropic(base_url=base, api_key=token, max_retries=0)
        with an.messages.stream(model="claude-session", max_tokens=100, tools=anthropic_sdk_agent.TOOLS,
                                messages=[{"role": "user", "content": "stock?"}]) as s:
            final = s.get_final_message()
        return call, final

    (call, final), _ = await with_server(live_gateway, work)
    assert call.function.name == "road_distance_km" and json.loads(call.function.arguments)["a"] == "Paris"
    assert final.stop_reason == "tool_use" and [b.input["sku"] for b in final.content] == ["A-100", "B-200"]


async def test_bridge_rejects_bad_answers_and_wrong_key(live_gateway):  # noqa: F811
    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    bad = openai.OpenAI(base_url=f"{base}/v1", api_key="sk-wrong", max_retries=0)
    with pytest.raises(openai.AuthenticationError):
        bad.models.list()

    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        pending = asyncio.create_task(c.post("/v1/chat/completions", json={
            "model": "claude-session", "tools": trip_agent.TOOLS, "messages": [{"role": "user", "content": "hi"}]}))
        req = None
        while req is None:
            req = (await c.get("/api/bridge/next", params={"wait": 2})).json()["request"]
        rid = req["request_id"]
        r = await c.post(f"/api/bridge/{rid}/answer", json={"tool_calls": [{"name": "rm_rf", "arguments": {}}]})
        assert r.status_code == 422 and "not offered" in r.text
        assert (await c.post(f"/api/bridge/{rid}/answer", json={})).status_code == 422
        assert (await c.post(f"/api/bridge/{rid}/answer", json={"content": "hello"})).status_code == 200
        assert (await c.post(f"/api/bridge/{rid}/answer", json={"content": "hello"})).json()["duplicate"] is True  # safe retry
        again = await c.post(f"/api/bridge/{rid}/answer", json={"content": "again"})
        assert again.status_code == 409 and "already_answered" in again.text
        resp = (await pending).json()
        assert resp["choices"][0]["message"]["content"] == "hello" and resp["choices"][0]["finish_reason"] == "stop"
        usage = (await c.get("/api/usage")).json()
        assert usage["by_model"][0]["provider"] == "claude-session" and usage["by_model"][0]["cost_usd"] == 0.0


async def test_new_request_is_not_expired_before_its_waiter_exists(gw):
    """Regression: a poll landing between the task commit and the waiter
    registration used to expire a live request as 'caller disconnected'."""
    from datetime import timedelta

    from companion.models import SessionTask, utcnow

    ex = await gw.core.create_execution("model_request", {}, "api")
    task = await gw.core.open_task(ex.id, "llm", {"source": "bridge", "messages": [], "tools": []})
    assert await gw.bridge.next_request(0) is None
    async with gw.core.sessions() as s:
        assert (await s.get(SessionTask, task.id)).status == "open"
        (await s.get(SessionTask, task.id)).created_at = utcnow() - timedelta(seconds=30)
        await s.commit()
    assert await gw.bridge.next_request(0) is None
    async with gw.core.sessions() as s:
        assert (await s.get(SessionTask, task.id)).status == "expired"


async def test_parallel_servers_claim_different_requests_and_stale_claims_return(gw):
    from datetime import timedelta

    from companion.models import SessionTask, utcnow

    reqs = [asyncio.create_task(gw.post("/v1/chat/completions", json={
        "model": "claude-session", "messages": [{"role": "user", "content": f"q{i}"}]})) for i in range(3)]
    for _ in range(100):
        if (await gw.get("/api/bridge/pending")).json()["unclaimed"] == 3:
            break
        await asyncio.sleep(0.05)
    pending = (await gw.get("/api/bridge/pending")).json()
    assert pending["unclaimed"] == 3 and "messages" not in json.dumps(pending["requests"][0]).replace('"messages": ', "")

    got = await asyncio.gather(*(gw.bridge.next_request(1, f"helper-{i}") for i in range(3)))
    assert len({t.id for t in got}) == 3  # each helper claimed a different request
    assert await gw.bridge.next_request(0) is None  # all claimed
    assert (await gw.get("/api/bridge/pending")).json() == {**(await gw.get("/api/bridge/pending")).json(), "unclaimed": 0, "claimed": 3}

    async with gw.core.sessions() as s:  # helper-0 died: its claim goes stale
        (await s.get(SessionTask, got[0].id)).claimed_at = utcnow() - timedelta(seconds=gw.core.settings.bridge_claim_ttl_s + 1)
        await s.commit()
    again = await gw.bridge.next_request(0, "helper-3")
    assert again is not None and again.id == got[0].id and again.claimed_by == "helper-3"

    for t in got:
        assert (await gw.post(f"/api/bridge/{t.id}/answer", json={"content": f"answer {t.id}"})).status_code == 200
    outs = [r.json()["choices"][0]["message"]["content"] for r in await asyncio.gather(*reqs)]
    assert sorted(outs) == sorted(f"answer {t.id}" for t in got)


async def test_timed_out_request_is_expired(live_gateway):  # noqa: F811
    from companion.config import Settings  # noqa: F401

    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=2) as c:
        with pytest.raises(httpx.ReadTimeout):
            await c.post("/v1/chat/completions", json={"model": "claude-session", "messages": [{"role": "user", "content": "x"}]})
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        await asyncio.sleep(3)  # disconnects are checked once a second
        assert (await c.get("/api/bridge/next", params={"wait": 0})).json()["request"] is None


async def ask(gw, text="hi", **headers):
    task = asyncio.create_task(gw.post("/v1/chat/completions", headers=headers, json={
        "model": "claude-session", "tools": trip_agent.TOOLS, "messages": [{"role": "user", "content": text}]}))
    for _ in range(100):
        if (await gw.get("/api/bridge/pending")).json()["requests"]:
            return task
        await asyncio.sleep(0.05)
    raise AssertionError("request never reached the queue")


async def test_large_request_is_read_in_parts(gw):
    from companion.bridge import PART_CHARS

    text = "start " + 'é"x' * 20_000 + " end"
    pending = await ask(gw, text)
    req = (await gw.get("/api/bridge/next", params={"wait": 0, "split": True})).json()["request"]
    assert req["truncated"] and req["parts"] > 2 and "messages" not in req
    whole = req["text"]
    for n in range(2, req["parts"] + 1):
        whole += (await gw.get(f"/api/bridge/{req['request_id']}/parts/{n}")).json()["text"]
    assert len(whole) == req["size_chars"]
    assert json.loads(whole)["messages"][0]["content"] == text and json.loads(whole)["tools"]
    assert (await gw.get(f"/api/bridge/{req['request_id']}/parts/{req['parts'] + 1}")).status_code == 404
    await gw.post(f"/api/bridge/{req['request_id']}/answer", json={"content": "ok"})
    assert (await pending).status_code == 200


async def test_small_request_and_unsplit_clients_get_the_whole_request(gw):
    pending = await ask(gw, "x" * 60_000)
    old = (await gw.get("/api/bridge/next", params={"wait": 0})).json()["request"]  # client without split support
    assert len(old["messages"][0]["content"]) == 60_000
    await gw.post(f"/api/bridge/{old['request_id']}/answer", json={"content": "ok"})
    await pending
    pending = await ask(gw, "short")
    small = (await gw.get("/api/bridge/next", params={"wait": 0, "split": True})).json()["request"]
    assert small["truncated"] is False and small["messages"][0]["content"] == "short"
    await gw.post(f"/api/bridge/{small['request_id']}/answer", json={"content": "ok"})
    await pending


async def test_extend_keeps_a_slow_claim_and_shows_time_left(gw):
    from datetime import timedelta

    from companion.models import SessionTask, utcnow

    pending = await ask(gw, **{"X-Companion-Tag": "incident-7"})
    row = (await gw.get("/api/bridge/pending")).json()["requests"][0]
    assert row["tag"] == "incident-7" and row["expires_in_s"] > 800 and row["claim_expires_in_s"] is None
    rid = row["request_id"]
    assert (await gw.post(f"/api/bridge/{rid}/extend")).status_code == 409  # nobody claimed it yet
    ttl = gw.core.settings.bridge_claim_ttl_s
    await gw.bridge.next_request(0, "slow")
    async with gw.core.sessions() as s:
        (await s.get(SessionTask, rid)).claimed_at = utcnow() - timedelta(seconds=ttl - 5)
        await s.commit()
    assert (await gw.get("/api/bridge/pending")).json()["requests"][0]["claim_expires_in_s"] <= 5
    assert (await gw.post(f"/api/bridge/{rid}/extend")).json()["claim_expires_in_s"] > ttl - 5
    await gw.post(f"/api/bridge/{rid}/answer", json={"content": "ok"})
    await pending
    assert (await gw.post(f"/api/bridge/{rid}/extend")).status_code == 409


async def test_wrong_tool_arguments_are_sent_back_for_a_fix(gw):
    pending = await ask(gw)
    task = await gw.bridge.next_request(0)

    async def answer(args):
        return await gw.post(f"/api/bridge/{task.id}/answer", json={"tool_calls": [{"name": "road_distance_km", "arguments": args}]})

    r = await answer({"a": "Paris"})
    assert r.status_code == 422 and "invalid_arguments" in r.text and "'b' is a required property" in r.text
    r = await answer({"a": "Paris", "b": 7})
    assert r.status_code == 422 and "road_distance_km.b" in r.text
    assert (await answer({"a": "Paris", "b": "Berlin"})).status_code == 200  # the claim survived both slips
    assert (await pending).json()["choices"][0]["finish_reason"] == "tool_calls"


def test_argument_check_never_blames_the_answer_for_a_broken_schema():
    from companion.bridge import ToolCallIn, argument_problems

    call = [ToolCallIn(name="t", arguments={"x": 1})]
    for schema in (None, {}, {"type": "nonsense"}, {"$ref": "http://127.0.0.1:9/schema.json"}):
        assert argument_problems([{"name": "t", "parameters": schema}], call) == []
    strict = {"type": "object", "properties": {}, "additionalProperties": False}
    assert "'x' was unexpected" in argument_problems([{"name": "t", "parameters": strict}], call)[0]
    short = {"type": "object", "properties": {"x": {"type": "string", "maxLength": 300}}}
    long = [ToolCallIn(name="t", arguments={"x": "w" * 400})]
    assert argument_problems([{"name": "t", "parameters": short}], long) == ["t.x: breaks maxLength 300"]


async def test_answering_after_the_caller_left_says_expired(gw):
    pending = await ask(gw)
    task = await gw.bridge.next_request(0)
    gw.bridge.waiters[task.id].cancel()
    r = await gw.post(f"/api/bridge/{task.id}/answer", json={"content": "late"})
    assert r.status_code == 410 and "expired" in r.text
    assert (await pending).status_code == 499


async def test_stats_count_served_requests_per_agent(gw):
    for agent, body in (("lead", {"tool_calls": [{"name": "calculate", "arguments": {"expression": "1"}}]}), ("lead", {"content": "x"}),
                        ("scout", {"content": "y"})):
        pending = await ask(gw, **{"X-Agent-Name": agent})
        task = await gw.bridge.next_request(0)
        await gw.post(f"/api/bridge/{task.id}/answer", json=body)
        await pending
    st = (await gw.get("/api/bridge/stats")).json()
    assert st["served_total"] == 3 and st["expired_total"] == 0 and st["p95_answer_s"] >= st["p50_answer_s"] >= 0
    assert st["by_agent"]["lead"]["served"] == 2 and st["by_agent"]["lead"]["tool_calls"] == {"calculate": 1}


async def test_arrival_wakes_every_waiter(gw):
    waiters = [asyncio.create_task(gw.get("/api/bridge/pending", params={"wait": 20})) for _ in range(3)]
    await asyncio.sleep(0.2)
    pending = await ask(gw)
    done = await asyncio.wait_for(asyncio.gather(*waiters), 5)
    assert all(r.json()["unclaimed"] == 1 for r in done)
    task = await gw.bridge.next_request(0)
    await gw.post(f"/api/bridge/{task.id}/answer", json={"content": "ok"})
    await pending


async def test_bridge_wait_exits_on_arrival_idle_and_missing_gateway(live_gateway):  # noqa: F811
    from companion.bridge_wait import wait

    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    head = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=base, headers=head, timeout=60) as sync:
        assert (await asyncio.to_thread(wait, sync, 0.5))[0] == 3
        waiting = asyncio.create_task(asyncio.to_thread(wait, sync, 30))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        async with httpx.AsyncClient(base_url=base, headers=head, timeout=30) as c:
            call = asyncio.create_task(c.post("/v1/chat/completions", json={
                "model": "claude-session", "messages": [{"role": "user", "content": "x"}]}))
            assert await asyncio.wait_for(waiting, 10) == (0, {"unclaimed": 1, "claimed": 0})
            req = (await c.get("/api/bridge/next", params={"wait": 0})).json()["request"]
            await c.post(f"/api/bridge/{req['request_id']}/answer", json={"content": "ok"})
            assert (await call).status_code == 200
    with httpx.Client(base_url="http://127.0.0.1:9", timeout=1) as dead:
        assert (await asyncio.to_thread(wait, dead, 30, 0))[0] == 2

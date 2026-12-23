"""The API formats, checked with the real SDKs: Responses API, images, JSON output and live streaming."""

import asyncio
import base64
import json
import sys
from pathlib import Path

import anthropic
import httpx
import openai
import pytest
from mcp.client.client import Client
from pydantic import BaseModel

from tests.test_headless import calls, headless  # noqa: F401  (fixture)
from tests.test_mcp_contract import live_gateway, stdio_params  # noqa: F401  (fixture)

PNG = base64.b64encode(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")).decode()
TOOL = {"type": "function", "name": "add", "description": "", "parameters": {
    "type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}, "strict": True}


@pytest.fixture
def oa(gw):
    return openai.AsyncOpenAI(base_url="http://127.0.0.1/v1", api_key=gw.headers["Authorization"].removeprefix("Bearer "),
                              max_retries=0, http_client=httpx.AsyncClient(transport=gw._transport))


async def serve(gw, *answers):
    """Answers the next requests in order and returns them."""
    seen = []
    for a in answers:
        task = await gw.bridge.next_request(10)
        seen.append(task.payload)
        r = await gw.post(f"/api/bridge/{task.id}/answer", json=a)
        assert r.status_code == 200, r.text
    return seen


async def test_responses_api_tool_loop(gw, oa):
    serving = asyncio.create_task(serve(gw, {"content": "Adding.", "tool_calls": [{"name": "add", "arguments": {"a": 1}},
                                                                                  {"name": "add", "arguments": {"a": 2}}]},
                                        {"content": "3"}, {"content": "still 3"}))
    first = await oa.responses.create(model="gpt-4o", instructions="Be exact.", input="sum?", tools=[TOOL])
    kinds = [i.type for i in first.output]
    assert kinds == ["message", "function_call", "function_call"] and first.output_text == "Adding." and first.status == "completed"
    history = [{"role": "user", "content": "sum?"}, *[i.model_dump(exclude_none=True) for i in first.output],
               *[{"type": "function_call_output", "call_id": i.call_id, "output": "ok"} for i in first.output[1:]]]
    second = await oa.responses.create(model="gpt-4o", input=history, tools=[TOOL])
    third = await oa.responses.create(model="gpt-4o", previous_response_id=second.id, input="sure?")
    seen = await serving
    assert second.output_text == "3" and third.output_text == "still 3" and third.usage.total_tokens > 0
    assert seen[0]["system"] == "Be exact." and seen[0]["tools"][0]["name"] == "add"
    assert [m["role"] for m in seen[1]["messages"]] == ["user", "assistant", "tool", "tool"]
    assert len(seen[1]["messages"][1]["tool_calls"]) == 2 and seen[1]["messages"][1]["content"] == "Adding."
    assert [m["content"] for m in seen[2]["messages"][-2:]] == ["3", "sure?"]


async def test_responses_api_stream_and_parse(gw, oa):
    class Total(BaseModel):
        total: int

    serving = asyncio.create_task(serve(gw, {"content": "Hi.", "tool_calls": [{"name": "add", "arguments": {"a": 1}}]},
                                        {"content": '{"total": 3}'}))
    async with oa.responses.stream(model="gpt-4o", input="x", tools=[TOOL]) as s:
        events = [e.type async for e in s]
        final = await s.get_final_response()
    assert events[0] == "response.created" and events[-1] == "response.completed" and "response.output_text.delta" in events
    assert final.output_text == "Hi." and json.loads(final.output[1].arguments) == {"a": 1}
    parsed = await oa.responses.parse(model="gpt-4o", input="x", text_format=Total)
    assert parsed.output_parsed.total == 3
    await serving


async def test_responses_api_says_what_it_cannot_do(gw, oa):
    for extra, why in (({"tools": [{"type": "web_search"}]}, "web_search"), ({"background": True}, "background"),
                       ({"previous_response_id": "resp_gone"}, "previous_response_id")):
        with pytest.raises(openai.APIStatusError, match=why):
            await oa.responses.create(model="gpt-4o", input="x", **extra)


@pytest.mark.parametrize("path,body", [
    ("/v1/chat/completions", {"response_format": {"type": "json_schema", "json_schema": {"name": "t", "schema": {
        "type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}}}),
    ("/v1/messages", {"max_tokens": 9, "output_config": {"format": {"type": "json_schema", "schema": {
        "type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}}}),
])
async def test_wrong_json_goes_back_to_claude(gw, path, body):
    call = asyncio.create_task(gw.post(path, json={"model": "m", "messages": [{"role": "user", "content": "x"}], **body}))
    task = await gw.bridge.next_request(5)
    for bad, why in (("sure, 5", "valid JSON"), ('```json\n{"n": 5}\n```', "fence"), ('{"n": "five"}', "integer"), ("{}", "required")):
        r = await gw.post(f"/api/bridge/{task.id}/answer", json={"content": bad})
        assert r.status_code == 422 and "invalid_json" in r.text and why in r.text
    assert (await gw.post(f"/api/bridge/{task.id}/answer", json={"content": '{"n": 5}'})).status_code == 200
    assert (await call).status_code == 200


async def test_claude_sees_images_through_mcp(live_gateway):  # noqa: F811
    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    data_url = f"data:image/png;base64,{PNG}"
    agents = [
        lambda: openai.OpenAI(base_url=f"{base}/v1", api_key=token).chat.completions.create(model="gpt-4o", messages=[
            {"role": "user", "content": [{"type": "text", "text": "what?"}, {"type": "image_url", "image_url": {"url": data_url}}]}]),
        lambda: openai.OpenAI(base_url=f"{base}/v1", api_key=token).responses.create(model="gpt-4o", input=[
            {"role": "user", "content": [{"type": "input_image", "image_url": data_url, "detail": "auto"}]}]),
        lambda: anthropic.Anthropic(base_url=base, api_key=token).messages.create(model="claude-sonnet-5-6", max_tokens=9, messages=[
            {"role": "user", "content": "take a picture"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "snap", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]}]}])]
    async with Client(stdio_params(live_gateway)) as c:
        for ask in agents:
            call = asyncio.create_task(asyncio.to_thread(ask))
            req = (await c.call_tool("wait_for_model_request", {"wait_seconds": 10})).structured_content["request"]
            assert req["images"] == 1 and PNG not in json.dumps(req) and "[image 1]" in req["messages"][-1]["content"]
            image = (await c.call_tool("view_request_image", {"request_id": req["request_id"], "number": 1})).content[0]
            assert image.type == "image" and image.data == PNG
            assert (await c.call_tool("view_request_image", {"request_id": req["request_id"], "number": 2})).is_error
            await c.call_tool("answer_model_request", {"request_id": req["request_id"], "content": "a dot"})
            await call


async def test_image_limits(gw):
    async def send(url):
        return await gw.post("/v1/chat/completions", json={"model": "m", "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]})

    assert (await send("data:image/png;base64,***")).status_code == 400
    assert (await send("data:image/svg+xml;base64,AAAA")).status_code == 400
    assert (await send("data:image/png;base64," + base64.b64encode(b"x" * 5_000_001).decode())).status_code == 413
    # A web address is never fetched; the model is told it can't see it.
    call = asyncio.create_task(send("http://127.0.0.1:9/a.png"))
    seen = await serve(gw, {"content": "can't see it"})
    assert "image not loaded" in seen[0]["messages"][0]["content"] and (await call).status_code == 200


@pytest.mark.parametrize("fmt", ["openai", "anthropic", "responses"])
async def test_headless_text_arrives_while_it_is_written(live_gateway, tmp_path, monkeypatch, fmt):  # noqa: F811
    log = tmp_path / "claude-calls"
    log.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "slow_text")
    fake = tmp_path / ("claude.cmd" if sys.platform == "win32" else "claude")
    real = Path(__file__).parent / "fake_claude.py"
    fake.write_text(f'@"{sys.executable}" "{real}" %*' if sys.platform == "win32" else f'#!/bin/sh\nexec "{sys.executable}" "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setattr("companion.headless.find_claude", lambda s: str(fake))
    base, token = f"http://127.0.0.1:{live_gateway.port}", live_gateway.gateway_token()
    loop = asyncio.get_running_loop()
    got: list[tuple[float, str]] = []

    def work():
        def note(t):
            if t:
                got.append((loop.time(), t))
        if fmt == "anthropic":
            with anthropic.Anthropic(base_url=base, api_key=token).messages.stream(
                    model="claude-headless", max_tokens=99, messages=[{"role": "user", "content": "story"}]) as s:
                for t in s.text_stream:
                    note(t)
                return s.get_final_message().content[0].text
        client = openai.OpenAI(base_url=f"{base}/v1", api_key=token)
        if fmt == "openai":
            for c in client.chat.completions.create(model="claude-headless", stream=True, messages=[{"role": "user", "content": "story"}]):
                note(c.choices[0].delta.content)
            return "".join(t for _, t in got)
        with client.responses.stream(model="claude-headless", input="story") as s:
            for e in s:
                note(e.delta if e.type == "response.output_text.delta" else None)
            return s.get_final_response().output_text

    assert await asyncio.to_thread(work) == "Once upon a time."
    assert [t for _, t in got] == ["Once ", "upon ", "a time."]
    assert got[-1][0] - got[0][0] > 0.3  # spread over the time the CLI took, not all at the end


async def test_headless_buffers_when_the_answer_needs_checking(gw, oa, headless):  # noqa: F811
    chunks = [c async for c in await oa.chat.completions.create(
        model="claude-headless", stream=True, messages=[{"role": "user", "content": "ping"}],
        tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}])]
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "pong"
    args = calls(headless)[0]["args"]
    assert "--json-schema" in args and "stream-json" not in args

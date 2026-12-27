"""Headless backend (path A): requests answered by `claude -p` processes,
here a stand-in CLI that mimics the real one's output and records how it was run."""

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import openai
import pytest

from companion.headless import MAX_SCHEMA_ARG, find_claude, render_prompt, schema_arg

sys.path.insert(0, str(Path(__file__).parent.parent / "examples" / "agents"))
import trip_agent  # noqa: E402

FAKE = str(Path(__file__).parent / "fake_claude.py")


@pytest.fixture
def headless(gw, tmp_path, monkeypatch):
    log = tmp_path / "claude-calls"
    log.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")       # set inside Desktop sessions; must not reach the CLI
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    backend = gw.app.state.headless
    backend.command_prefix = [sys.executable, FAKE]
    return log


def calls(log: Path) -> list[dict]:
    return sorted((json.loads(p.read_text()) for p in log.glob("call-*.json")), key=lambda c: c["start"])


async def test_openai_agent_tool_loop_on_headless(gw, headless):
    token = gw.headers["Authorization"].removeprefix("Bearer ")
    client = openai.AsyncOpenAI(base_url="http://127.0.0.1/v1", api_key=token, max_retries=0,
                                http_client=httpx.AsyncClient(transport=gw._transport))
    messages = [{"role": "system", "content": "You are a travel assistant."},
                {"role": "user", "content": "How far is Paris from Berlin in miles?"}]
    names = []
    for _ in range(4):
        r = await client.chat.completions.create(model="claude-headless", messages=messages, tools=trip_agent.TOOLS)
        msg = r.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if not msg.tool_calls:
            break
        for c in msg.tool_calls:
            names.append(c.function.name)
            messages.append({"role": "tool", "tool_call_id": c.id,
                             "content": trip_agent.run_tool(c.function.name, json.loads(c.function.arguments))})
    assert names == ["road_distance_km", "calculate"] and msg.content.startswith("Paris to Berlin is 878 km")
    assert r.usage.prompt_tokens == 115 and r.usage.prompt_tokens_details.cached_tokens == 100 and r.usage.completion_tokens == 7

    first = calls(headless)[0]
    a = first["args"]
    assert a[a.index("--tools") + 1] == "" and "--strict-mcp-config" in a and a[a.index("--setting-sources") + 1] == ""
    assert "--no-session-persistence" in a and a[a.index("--output-format") + 1] == "json"
    assert "You are a travel assistant." in first["system"] and "road_distance_km" in first["system"]
    assert not any("You are a travel assistant." in x for x in a)  # other users can read command lines
    assert not Path(a[a.index("--system-prompt-file") + 1]).exists()
    # What repeats on every step is in the system prompt, the same each time, so the prompt cache can reuse it.
    assert len({c["system"] for c in calls(headless)}) == 1 and "<agent_tools>" not in first["prompt"]
    assert json.loads(a[a.index("--json-schema") + 1])["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"] == ["road_distance_km", "calculate"]
    assert first["env_simple"] is None and first["env_api_key"] is None and first["env_companion"] == []
    assert Path(first["cwd"]).name == "headless"
    usage = (await gw.get("/api/usage")).json()["by_model"][0]
    assert usage["provider"] == "claude-headless" and usage["calls"] == 3 and usage["cost_usd"] == 0.0


async def test_requests_run_in_parallel_with_independent_processes(gw, headless, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "1.0")
    body = {"model": "claude-headless", "messages": [{"role": "user", "content": "ping"}]}
    started = time.perf_counter()
    rs = await asyncio.gather(*(gw.post("/v1/chat/completions", json=body) for _ in range(3)))
    elapsed = time.perf_counter() - started
    assert all(r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "pong" for r in rs)
    cs = calls(headless)
    assert len(cs) == 3 and elapsed < 2.8  # three 1 s calls overlapped (concurrency 3)
    assert max(c["start"] for c in cs) < min(c["end"] for c in cs)


async def test_anthropic_format_and_model_selection(gw, headless):
    r = await gw.post("/v1/messages", json={"model": "claude-headless/sonnet", "max_tokens": 100,
                                            "messages": [{"role": "user", "content": "ping"}]})
    data = r.json()
    assert data["content"] == [{"type": "text", "text": "pong"}] and data["stop_reason"] == "end_turn"
    assert data["usage"] == {"input_tokens": 15, "output_tokens": 7, "cache_read_input_tokens": 100}
    a = calls(headless)[0]["args"]
    assert a[a.index("--model") + 1] == "sonnet"


async def test_not_logged_in_gives_setup_hint(gw, headless, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "not_logged_in")
    r = await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 503 and "claude setup-token" in r.json()["detail"]


async def test_invalid_reply_is_retried_then_rejected(gw, headless, monkeypatch):
    body = {"model": "claude-headless", "tools": trip_agent.TOOLS, "messages": [{"role": "user", "content": "ping"}]}
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad_once")
    r = await gw.post("/v1/chat/completions", json=body)
    assert r.status_code == 200 and len(calls(headless)) == 2
    assert "previous reply was rejected" in calls(headless)[1]["prompt"]
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad")
    r = await gw.post("/v1/chat/completions", json=body)
    assert r.status_code == 502 and "unusable reply twice" in r.json()["detail"]


async def test_reply_parsed_from_result_when_no_structured_output(gw, headless, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "no_structured")
    r = await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]})
    assert r.json()["choices"][0]["message"]["content"] == "pong"


async def test_routing_by_model_and_default_backend(gw, headless):
    pending = asyncio.create_task(gw.post("/v1/chat/completions", json={"model": "claude-session",
                                                                        "messages": [{"role": "user", "content": "x"}]}))
    for _ in range(50):
        if (await gw.get("/api/bridge/pending")).json()["unclaimed"]:
            break
        await asyncio.sleep(0.05)
    assert calls(headless) == []  # claude-session never reaches the CLI
    req = (await gw.get("/api/bridge/next", params={"wait": 1})).json()["request"]
    await gw.post(f"/api/bridge/{req['request_id']}/answer", json={"content": "from the chat"})
    assert (await pending).json()["choices"][0]["message"]["content"] == "from the chat"

    gw.core.settings.bridge_default_backend = "headless"
    r = await gw.post("/v1/chat/completions", json={"model": "gpt-4o", "messages": [{"role": "user", "content": "x"}]})
    assert r.json()["choices"][0]["message"]["content"] == "pong" and len(calls(headless)) == 1
    backends = (await gw.get("/api/bridge/backends")).json()
    assert backends["default_backend"] == "headless" and backends["headless"]["available"]


async def test_system_prompt_longer_than_a_command_line(gw, headless):
    system = "é & echo hi | %PATH% \" " + "x" * 150_000
    r = await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": "ping"}]})
    assert r.status_code == 200 and system in calls(headless)[0]["system"]


async def test_cli_that_cannot_start_fails_the_execution(gw, headless, tmp_path):
    gw.app.state.headless.command_prefix = [str(tmp_path / "missing.exe")]
    r = await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 503 and "could not start" in r.json()["detail"]
    assert [e["status"] for e in (await gw.get("/api/executions")).json()] == ["failed"]


async def test_unexpected_error_fails_the_execution(gw, headless, monkeypatch):
    async def broken(*a):
        raise RuntimeError("boom")

    monkeypatch.setattr(gw.app.state.headless, "answer", broken)
    with pytest.raises(RuntimeError):
        await gw.post("/v1/chat/completions", json={"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]})
    assert [e["status"] for e in (await gw.get("/api/executions")).json()] == ["failed"]


@pytest.mark.parametrize("choice, example", [
    (None, "a"), ("required", "a"), ("none", None), ({"type": "none"}, None),
    ({"type": "function", "function": {"name": "b"}}, "b"), ({"type": "tool", "name": "b"}, "b"),
])
def test_tool_reminder_agrees_with_tool_choice(choice, example):
    text = render_prompt({"messages": [{"role": "user", "content": "x"}], "tools": [{"name": "a"}, {"name": "b"}], "tool_choice": choice})
    assert [n for n in "ab" if f'"name": "{n}"' in text] == ([example] if example else [])


async def test_batch_files_are_never_run(gw, headless, tmp_path):
    """cmd.exe would execute commands hidden in a tool name."""
    ran = tmp_path / "ran.txt"
    shim = tmp_path / "claude.cmd"
    shim.write_text(f'@echo off\r\necho ran > "{ran}"\r\n')
    gw.app.state.headless.command_prefix = None
    gw.core.settings.claude_bin = str(shim)
    body = {"model": "claude-headless", "messages": [{"role": "user", "content": "x"}]}
    r = await gw.post("/v1/chat/completions", json=body)
    assert r.status_code == 503 and "batch file" in r.json()["detail"] and not ran.exists()
    assert not (await gw.get("/api/bridge/backends")).json()["headless"]["available"]

    real = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    real.parent.mkdir(parents=True)
    real.touch()
    assert find_claude(gw.core.settings) == str(real)  # what an npm install looks like


@pytest.mark.parametrize("model", ["claude-headless/--mcp-config=x", "claude-headless/a b", "claude-x&calc"])
async def test_model_id_cannot_be_an_option(gw, headless, model):
    gw.core.settings.bridge_default_backend = "headless"
    r = await gw.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 400 and calls(headless) == []


def test_many_tool_names_do_not_overflow_the_command_line():
    names = [f"tool_{i}_{'x' * 50}" for i in range(1000)]
    assert "enum" in schema_arg(names[:3]) and len(schema_arg(names)) < MAX_SCHEMA_ARG

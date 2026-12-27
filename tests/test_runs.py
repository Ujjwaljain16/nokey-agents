"""`nokey run` as a debugger: recorded steps, replay, edits, faults and crash tests, with real agent
processes on the real OpenAI and Anthropic SDKs."""

import asyncio
import json
import sys
import threading
import time

import httpx
import pytest

from companion import cli, cli_runs
from companion.compare import fingerprint, first_change
from tests.test_mcp_contract import live_gateway  # noqa: F401  (fixture)

# A tool-using agent as people write them. VERSION lets a test change its prompt.
AGENT = """
import json, os, sys, uuid, datetime
from openai import OpenAI
tools = [{"type": "function", "function": {"name": "add", "parameters": {"type": "object",
          "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}}}]
messages = [{"role": "system", "content": f"You add numbers. Session {uuid.uuid4()}, {datetime.datetime.now().isoformat()}." + os.environ.get("VERSION", "")},
            {"role": "user", "content": "What is 2 + 3?"}]
client = OpenAI(max_retries=int(os.environ.get("RETRIES", "2")))
for _ in range(5):
    m = client.chat.completions.create(model="gpt-4o", messages=messages, tools=tools).choices[0].message
    messages.append(m.model_dump(exclude_none=True))
    if not m.tool_calls:
        break
    for c in m.tool_calls:
        args = json.loads(c.function.arguments)
        messages.append({"role": "tool", "tool_call_id": c.id, "content": str(args["a"] + args["b"])})
print(m.content or "")
"""


def model(req: dict) -> dict:
    if not req["tools"]:
        return {"content": "It looks fine."}
    results = [m for m in req["messages"] if m["role"] == "tool"]
    if not results:
        return {"tool_calls": [{"name": "add", "arguments": {"a": 2, "b": 3}}]}
    return {"content": f"The answer is {results[-1]['content']}."}


class Chat:
    """Stands in for the serving Claude chat, in its own thread, and counts what it was asked."""

    def __init__(self, settings, reply=model):
        self.seen, self.reply, self.stop = [], reply, threading.Event()
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{settings.port}", timeout=30,
                                 headers={"Authorization": f"Bearer {settings.gateway_token()}"})
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def serve(self):
        while not self.stop.is_set():
            req = self.http.get("/api/bridge/next", params={"wait": 0.5}).json()["request"]
            if req:
                self.seen.append(req)
                r = self.http.post(f"/api/bridge/{req['request_id']}/answer", json=self.reply(req))
                assert r.status_code == 200, r.text

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(10)


@pytest.fixture
def agent(live_gateway, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli, "get_settings", lambda: live_gateway)
    script = tmp_path / "adder.py"
    script.write_text(AGENT)
    return [sys.executable, str(script)]


@pytest.fixture
def api(live_gateway):  # noqa: F811
    return cli_runs.Api(live_gateway)


def last(api):
    return api("GET", "/api/runs/last")


def test_record_replay_and_continue_live(agent, api, live_gateway, tmp_path, capfd, monkeypatch):  # noqa: F811
    with Chat(live_gateway) as chat:
        assert cli.run(agent) == 0
        first = last(api)
        assert first["steps"] == 2 and first["agent"] == "adder" and first["exit_code"] == 0 and first["findings"] == []
        assert "The answer is 5." in capfd.readouterr().out and len(chat.seen) == 2

        # The prompt has a new uuid and time on every run; that alone must not break a replay.
        assert cli.replay(api, first["id"], [], None, True, False, []) == 0
        assert len(chat.seen) == 2 and "The answer is 5." in capfd.readouterr().out
        assert [s["source"] for s in last(api)["timeline"]] == ["replay", "replay"]

        assert cli.replay(api, first["id"], [], 2, False, False, []) == 0
        assert [s["source"] for s in last(api)["timeline"]] == ["replay", "live"] and len(chat.seen) == 3
        assert cli_runs.diff(api, first["id"], "last") == 0

        # A saved file works as a test: offline, and it says what changed.
        file = tmp_path / "saved" / "adder.json"
        cli_runs.save(api, first["id"], file)
        assert cli.replay(api, str(file), agent, None, True, False, []) == 0
        with pytest.raises(cli_runs.CliError, match="add the agent's command"):
            cli.replay(api, str(file), [], None, True, False, [])
        monkeypatch.setenv("VERSION", " Be brief.")
        assert cli.replay(api, str(file), agent, None, True, False, []) != 0
        assert "the system prompt changed" in last(api)["timeline"][0]["error"] and len(chat.seen) == 3
        # Without --offline the changed step is asked live.
        assert cli.replay(api, first["id"], [], None, False, False, []) == 0
        assert len(chat.seen) == 5


def test_commands_from_the_command_line(agent, api, live_gateway, tmp_path, monkeypatch, capsys):  # noqa: F811
    def nokey(*argv):
        monkeypatch.setattr(sys, "argv", ["nokey", *map(str, argv)])
        with pytest.raises(SystemExit) as e:
            cli.main()
        return e.value.code, capsys.readouterr().out

    file, page = tmp_path / "a.json", tmp_path / "a.html"
    with Chat(live_gateway):
        assert nokey("run", *agent)[0] == 0
        assert "adder" in nokey("runs")[1] and "step 2" in nokey("show")[1]
        assert nokey("show", "--html", page)[0] == 0 and page.exists()
        assert nokey("save", file)[0] == 0 and file.exists()
        assert nokey("replay", file, "--offline", "--", *agent)[0] == 0
        assert nokey("replay")[0] == 0
        assert nokey("diff", last(api)["parent_id"])[0] == 0
        assert nokey("explain")[0] == 0
    assert "unknown fault" in nokey("run", "--fault", "meteor", *agent)[0]


def test_program_given_as_a_relative_path(api, live_gateway, tmp_path, monkeypatch):  # noqa: F811
    """`.venv/Scripts/python.exe agent.py`, also when a replay starts it from another folder."""
    folder = tmp_path / "project"
    (folder / "bin").mkdir(parents=True)
    name = "hi.cmd" if sys.platform == "win32" else "hi"
    (folder / "bin" / name).write_text("@echo hi" if sys.platform == "win32" else "#!/bin/sh\necho hi\n")
    (folder / "bin" / name).chmod(0o755)
    for here in (folder, tmp_path):
        monkeypatch.chdir(here)
        _, child = cli.launch(live_gateway, api, [f"bin/{name}"], folder, capture=True)
        assert child.communicate(timeout=30)[0].strip() == "hi" and child.returncode == 0


def test_step_through_and_edit(agent, api, live_gateway, capfd, monkeypatch):  # noqa: F811
    edits = iter([{"content": "", "tool_calls": [{"name": "nope", "arguments": {}}]},
                  {"content": "", "tool_calls": [{"name": "add", "arguments": {"a": 40, "b": 2}}]}])
    monkeypatch.setattr(cli_runs, "_edit", lambda answer: next(edits))
    keys = iter(["e", "e", ""])
    with Chat(live_gateway):
        assert cli.run(agent, step=True, ask=lambda _: next(keys)) == 0
    out = capfd.readouterr()
    assert "The answer is 42." in out.out and "add(a=2, b=3)" in out.err
    assert "not sent" in out.err and "nope" in out.err  # an edit the agent can't use is refused, not delivered
    one = last(api)["timeline"][0]
    assert one["source"] == "edited" and one["original"]["tool_calls"][0]["arguments"] == {"a": 2, "b": 3}


def test_claude_cannot_decide_held_answers(api, live_gateway):  # noqa: F811
    run_id = api("POST", "/api/runs", {"agent": "x", "hold": True})["id"]
    base, head = f"http://127.0.0.1:{live_gateway.port}", {"Authorization": f"Bearer {live_gateway.gateway_token()}"}
    for path in ("held/1", "release"):
        r = httpx.post(f"{base}/api/runs/{run_id}/{path}", headers={**head, "X-Companion-Actor": "mcp"})
        assert r.status_code == 403


def test_http_fault_is_retried_on_the_same_step(agent, api, live_gateway, monkeypatch):  # noqa: F811
    with Chat(live_gateway) as chat:
        assert cli.run(agent, faults=[cli_runs.parse_fault("rate-limit@2")]) == 0
        steps = last(api)["timeline"]
        assert [(s["n"], s["fault"]) for s in steps] == [(1, None), (2, "rate-limit"), (2, None)] and len(chat.seen) == 2
        monkeypatch.setenv("RETRIES", "0")
        assert cli.run(agent, faults=[cli_runs.parse_fault("server-error")]) != 0
        assert last(api)["steps"] == 1
    with pytest.raises(cli_runs.CliError, match="unknown fault"):
        cli_runs.parse_fault("meteor@1")


def test_crashtest_finds_the_weak_spots(agent, api, live_gateway, capfd):  # noqa: F811
    with Chat(live_gateway) as chat:
        assert cli.crash(live_gateway, api, agent, 60) == 1
    rows = {line.split(" at step")[0]: line for line in capfd.readouterr().out.splitlines() if " at step " in line}
    assert "survives" in rows["rate-limit"] and "survives" in rows["server-error"]
    assert "CRASHES" in rows["bad-args"] and "KeyError" in rows["bad-args"]
    assert "CRASHES" in rows["broken-json"] and "JSONDecodeError" in rows["broken-json"]
    # This agent adds without looking at the tool's name, so a wrong name goes unnoticed.
    assert "survives" in rows["unknown-tool"] and "SILENT" in rows["empty"] and "output differs" in rows["cut-off"]
    # Everything before a fault is replayed: 2 calls for the normal run, 1 after the unknown tool.
    assert len(chat.seen) == 3


def test_explain_asks_the_chat(agent, api, live_gateway, capsys):  # noqa: F811
    with Chat(live_gateway, lambda r: {"content": "Step 2 was fine."} if r["agent"] == "nokey-explain" else model(r)) as chat:
        cli.run(agent)
        assert cli_runs.explain(api, live_gateway, "last", lambda *_: None) == 0
    assert "Step 2 was fine." in capsys.readouterr().out
    asked = chat.seen[-1]["messages"][0]["content"]
    assert "What is 2 + 3?" in asked and "call add(a=2, b=3)" in asked and "tool: 5" in asked


def test_show_and_html_escape_what_the_agent_said(agent, api, live_gateway, tmp_path, capsys):  # noqa: F811
    with Chat(live_gateway, lambda r: {"content": "<script>alert(1)</script>"}):
        cli.run(agent)
    page = tmp_path / "run.html"
    cli_runs.show(api, "last", page)
    text = page.read_text(encoding="utf-8")
    assert "<script>" not in text and "&lt;script&gt;" in text and "What is 2 + 3?" in text
    cli_runs.show(api, "last", None)
    cli_runs.runs(api)
    out = capsys.readouterr().out
    assert "step 1" in out and "user: What is 2 + 3?" in out and "adder" in out


async def test_findings_name_loops_and_failed_tools(gw):
    run_id = (await gw.post("/api/runs", json={"agent": "loopy"})).json()["id"]
    messages = [{"role": "user", "content": "go"}]
    tools = [{"type": "function", "function": {"name": "look", "parameters": {}}}]
    for i in range(3):
        call = asyncio.create_task(gw.post(f"/r/{run_id}/v1/chat/completions", json={"model": "m", "messages": messages, "tools": tools}))
        task = await gw.bridge.next_request(5)
        await gw.post(f"/api/bridge/{task.id}/answer", json={"tool_calls": [{"name": "look", "arguments": {"q": "x"}}]})
        said = (await call).json()["choices"][0]["message"]
        messages += [said, {"role": "tool", "tool_call_id": said["tool_calls"][0]["id"], "content": '{"error": "no such page"}'}]
    found = " ".join((await gw.post(f"/api/runs/{run_id}/finish", json={"exit_code": 0})).json()["findings"])
    assert "3 times with the same arguments" in found and "no such page" in found and "step limit" in found
    assert (await gw.post("/r/nope/v1/chat/completions", json={"model": "m", "messages": messages})).status_code == 404


async def test_retention_removes_the_text_of_runs(gw, settings):
    async def one_step():
        run_id = (await gw.post("/api/runs", json={"agent": "a"})).json()["id"]
        call = asyncio.create_task(gw.post(f"/r/{run_id}/v1/messages", json={
            "model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "my secret"}]}))
        task = await gw.bridge.next_request(5)
        await gw.post(f"/api/bridge/{task.id}/answer", json={"content": "ok"})
        assert (await call).status_code == 200
        return run_id

    settings.bridge_retention_days = 0
    never = await one_step()
    assert "my secret" not in (await gw.get(f"/api/runs/{never}")).text
    r = await gw.post("/api/runs", json={"agent": "a", "replay": never})
    assert r.status_code == 422 and "RETENTION" in r.text
    settings.bridge_retention_days = 1
    later = await one_step()
    assert "my secret" in (await gw.get(f"/api/runs/{later}")).text
    settings.bridge_retention_days = 0
    await gw.bridge.runs.scrub()
    assert "my secret" not in (await gw.get(f"/api/runs/{later}")).text


def test_fingerprint_ignores_only_what_changes_by_itself():
    def req(text="hi", call="call_1", when="2026-12-23T10:00:00Z"):
        return {"system": f"Now: {when}", "tools": [], "messages": [
            {"role": "user", "content": text}, {"role": "assistant", "content": "", "tool_calls": [{"id": call, "name": "f", "arguments": {}}]},
            {"role": "tool", "tool_call_id": call, "content": "ok"}]}

    assert fingerprint(req()) == fingerprint(req(call="call_9", when="2027-01-02 11:30"))
    assert fingerprint(req()) != fingerprint(req("bye"))
    assert "message 1 (user) changed from 'hi' to 'bye'" in first_change(req(), req("bye"))


def test_stopping_an_agent_ends_its_children(tmp_path):
    if sys.platform != "win32":
        pytest.skip("process groups are covered by the crash test there")
    import subprocess
    marker = tmp_path / "alive"
    grandchild = f"import time,pathlib\nwhile True: pathlib.Path({str(marker)!r}).write_text(str(time.time())); time.sleep(0.1)"
    child = subprocess.Popen([sys.executable, "-c", f"import subprocess,sys; subprocess.run([sys.executable,'-c',{grandchild!r}])"])
    while not marker.exists():
        time.sleep(0.1)
    cli_runs.stop(child)
    time.sleep(0.5)
    before = marker.read_text()
    time.sleep(0.5)
    assert marker.read_text() == before
    assert json.dumps(child.returncode)

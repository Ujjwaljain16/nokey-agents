"""doctor, setup, and recovering from a gateway that holds its port but hangs."""

import asyncio
import json
import os
import subprocess
import sys
import time

import httpx
import pytest

from companion import cli, mcp_server, process
from tests.test_mcp_contract import free_port, live_gateway  # noqa: F401  (fixture)

# Accepts connections and never answers. The comment makes its command line look like the real gateway's.
HUNG = "import socket,time; s=socket.socket(); s.bind(('127.0.0.1',{port})); s.listen(50); time.sleep(120)  # {label}"


@pytest.fixture
def squatter(settings):
    procs = []

    def run(label):
        settings.port = free_port()
        p = subprocess.Popen([sys.executable, "-c", HUNG.format(port=settings.port, label=label)])
        procs.append(p)
        deadline = time.monotonic() + 15
        while not process.port_open(settings.port):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        process.pid_path(settings).write_text(json.dumps({"pid": p.pid, "port": settings.port, "started_at": 1.0}))
        return p

    yield run
    for p in procs:
        if p.poll() is None:
            p.kill()


@pytest.fixture
def as_mcp(settings, monkeypatch):
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "_http", None)
    monkeypatch.setattr(mcp_server, "HANG_GRACE_S", 1.0)
    monkeypatch.delenv("COMPANION_AUTOSTART", raising=False)
    monkeypatch.delenv("COMPANION_GATEWAY_URL", raising=False)


async def test_hung_gateway_is_replaced(settings, squatter, as_mcp, monkeypatch):
    hung = squatter("companion.gateway")
    monkeypatch.setenv("COMPANION_PORT", str(settings.port))
    await mcp_server._ensure_gateway()
    try:
        assert hung.wait(5) is not None
        assert httpx.get(f"http://127.0.0.1:{settings.port}/api/health").json()["status"] == "ok"
        info = process.read_pid(settings)
        assert info and info["started_at"] > 1.0

        again = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "companion.gateway"], capture_output=True, text=True, timeout=40)
        assert again.returncode != 0 and "already in use" in again.stderr
        assert process.read_pid(settings) == info
    finally:
        assert process.stop_gateway(settings, process.read_pid(settings))


async def test_unknown_program_on_the_port_is_never_stopped(settings, squatter, as_mcp):
    other = squatter("someone else's server")
    with pytest.raises(mcp_server.ToolError, match="left alone"):
        await mcp_server._ensure_gateway()
    assert other.poll() is None
    assert cli.check_gateway(settings)[0].status == "fail"
    assert cli.restart(settings).status == "fail" and other.poll() is None


def test_doctor_names_a_hung_gateway(settings, squatter):
    squatter("companion.gateway")
    c = cli.check_gateway(settings)[0]
    assert c.status == "fail" and "hung" in c.detail and "--restart" in c.fix


def test_doctor_on_a_healthy_gateway_and_a_changed_token(live_gateway):  # noqa: F811
    process.pid_path(live_gateway).write_text(json.dumps({"pid": 1, "port": live_gateway.port, "started_at": time.time() + 60}))
    checks = cli.check_gateway(live_gateway)
    assert [(c.name, c.status) for c in checks] == [("gateway", "ok"), ("usage", "ok")]
    process.pid_path(live_gateway).write_text(json.dumps({"pid": 1, "port": live_gateway.port, "started_at": 1.0}))
    assert "older code" in cli.check_gateway(live_gateway)[0].detail
    live_gateway.token_path.write_text("x" * 40)
    assert ("token match", "fail") in [(c.name, c.status) for c in cli.check_gateway(live_gateway)]


def test_doctor_when_nothing_runs(settings):
    settings.port = free_port()
    assert cli.check_gateway(settings)[0].status == "warn"
    assert cli.check_token(settings).status == "warn"
    settings.token_path.write_text("")
    assert cli.check_token(settings).status == "fail"


async def test_doctor_mcp_check(settings):
    assert (await cli.check_mcp(settings)).status == "ok"


def test_setup_connects_a_project_without_overwriting(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "start", lambda s: True)
    monkeypatch.setattr(cli, "doctor", lambda p: 0)
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"mine": {"command": "x"}}}')
    mine = tmp_path / ".claude/commands/serve-agent.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own command")
    assert cli.setup(tmp_path) == 0
    servers = json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]
    assert servers["mine"] == {"command": "x"} and "--directory" in servers["companion"]["args"]
    assert mine.read_text() == "my own command" and "yours differs" in capsys.readouterr().out
    parallel = (tmp_path / ".claude/commands/serve-agent-parallel.md").read_text(encoding="utf-8")
    assert f'--directory "{cli.REPO.as_posix()}" python -m companion.bridge_wait' in parallel
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert cli.setup(tmp_path) == 0
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    (tmp_path / ".mcp.json").write_text("{nope")
    assert cli.setup(tmp_path) == 1 and (tmp_path / ".mcp.json").read_text() == "{nope"


def test_command_starts_without_loading_the_server():
    code = "import sys, companion.cli; print([m for m in ('anthropic', 'openai', 'fastapi', 'sqlalchemy') if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_helpers_have_no_file_or_shell_access():
    text = (cli.REPO / ".claude/agents/model-responder.md").read_text(encoding="utf-8")
    tools = next(x for x in text.splitlines() if x.startswith("tools:")).removeprefix("tools:").split(",")
    allowed = {"wait_for_model_request", "read_model_request", "extend_model_request", "view_request_image", "answer_model_request"}
    assert {t.strip().removeprefix("mcp__companion__") for t in tools} == allowed


# What people already have: no base URL, no key, their usual model id.
PLAIN_OPENAI = """
from openai import OpenAI
r = OpenAI().chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "hi"}])
print("openai:", r.choices[0].message.content)
"""
PLAIN_ANTHROPIC = """
import anthropic
r = anthropic.Anthropic().messages.create(model="claude-sonnet-5-5", max_tokens=20, messages=[{"role": "user", "content": "hi"}])
print("anthropic:", r.content[0].text)
"""


async def answer_next(settings, text):
    head = {"Authorization": f"Bearer {settings.gateway_token()}"}
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{settings.port}", headers=head, timeout=60) as c:
        for _ in range(20):
            req = (await c.get("/api/bridge/next", params={"wait": 3})).json()["request"]
            if req:
                assert (await c.post(f"/api/bridge/{req['request_id']}/answer", json={"content": text})).status_code == 200
                return req
    raise AssertionError("the agent never called")


@pytest.mark.parametrize("code,want", [(PLAIN_OPENAI, "openai: hello"), (PLAIN_ANTHROPIC, "anthropic: hello")])
async def test_run_needs_no_change_to_the_agent(live_gateway, tmp_path, code, want):  # noqa: F811
    script = tmp_path / "my_agent.py"
    script.write_text(code)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "ANTHROPIC_"))}
    env |= {"COMPANION_HOME": str(live_gateway.home), "COMPANION_PORT": str(live_gateway.port), "ANTHROPIC_AUTH_TOKEN": "real-one"}
    p = subprocess.Popen([sys.executable, "-m", "companion", "run", sys.executable, str(script)], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    req = await answer_next(live_gateway, "hello")
    out, err = await asyncio.to_thread(p.communicate, timeout=30)
    assert p.returncode == 0 and out.strip() == want, err  # nothing of ours on the agent's stdout
    if "anthropic" in want:
        assert req["agent"] == "my_agent"


def test_run_passes_on_the_exit_code_and_arguments(live_gateway, monkeypatch, capfd):  # noqa: F811
    monkeypatch.setattr(cli, "get_settings", lambda: live_gateway)
    assert cli.run([sys.executable, "-c", "import sys; print(sys.argv[1:]); sys.exit(7)", "a b", "--x"]) == 7
    assert "['a b', '--x']" in capfd.readouterr().out
    assert cli.run(["no-such-command-here"]) == 127
    assert cli.run([]) == 2


async def test_run_says_when_nobody_is_serving(live_gateway, tmp_path, monkeypatch, capfd):  # noqa: F811
    monkeypatch.setattr(cli, "get_settings", lambda: live_gateway)
    script = tmp_path / "a.py"
    script.write_text(PLAIN_OPENAI)
    running = asyncio.create_task(asyncio.to_thread(cli.run, [sys.executable, str(script)], 1))
    err = ""
    for _ in range(150):
        err += capfd.readouterr().err
        if "/serve-agent" in err:
            break
        await asyncio.sleep(0.2)
    assert "no Claude Code chat is serving" in err
    await answer_next(live_gateway, "late but fine")
    assert await asyncio.wait_for(running, 30) == 0


def test_agent_gets_its_own_python_not_ours(settings, tmp_path, monkeypatch):
    ours = cli.Path(sys.prefix)
    monkeypatch.setenv("VIRTUAL_ENV", str(ours))
    monkeypatch.setenv("PATH", os.pathsep.join([str(ours / "Scripts"), str(tmp_path)]))
    elsewhere = cli.agent_env(settings, ["python", "x.py"], tmp_path)
    assert elsewhere["PATH"] == str(tmp_path) and "VIRTUAL_ENV" not in elsewhere
    here = cli.agent_env(settings, ["python", "x.py"], ours.resolve().parent)
    assert str(ours / "Scripts") in here["PATH"]


def test_unsupported_endpoints_say_what_to_use(live_gateway):  # noqa: F811
    base = f"http://127.0.0.1:{live_gateway.port}/v1"
    r = httpx.post(f"{base}/batches", json={})
    assert r.status_code == 404 and "/v1/responses" in r.text
    assert "embeddings" in httpx.post(f"{base}/embeddings", json={}).text

"""`nokey run <command>` runs an agent on your Claude Code session, with no API key.
`nokey setup [project]` connects a project to the companion server.
`nokey doctor` finds what is wrong with an install and prints the fix."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import ValidationError

from companion import process
from companion.config import Settings, get_settings

REPO = Path(__file__).resolve().parents[2]
SERVED_FILES = [".claude/agents/model-responder.md", ".claude/commands/serve-agent.md",
                ".claude/commands/serve-agent-parallel.md"]
WAIT_COMMAND = "uv run --no-sync python -m companion.bridge_wait"


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str
    fix: str = ""


def check_install() -> Check:
    if not shutil.which("uv"):
        return Check("uv", "fail", "not on PATH, so Claude Code can't start the MCP server",
                     "install uv (https://docs.astral.sh/uv/), then restart Claude Desktop")
    exe = Path(sys.executable).parent / ("companion-gateway.exe" if sys.platform == "win32" else "companion-gateway")
    if not exe.exists():
        return Check("install", "warn", "the `companion-*` commands are missing (an interrupted `uv sync` does this)",
                     f"close Claude Code sessions that use companion, then run: uv sync --directory \"{REPO}\"")
    return Check("install", "ok", f"uv found, commands installed in {exe.parent}")


def check_token(s: Settings) -> Check:
    if not s.token_path.exists():
        return Check("token", "warn", f"{s.token_path} doesn't exist yet", "it is created when the gateway first starts")
    if len(s.token_path.read_text(encoding="utf-8").strip()) < 20:
        return Check("token", "fail", f"{s.token_path} is empty or too short",
                     "delete that file, restart the gateway, and reconnect `companion` in open sessions")
    return Check("token", "ok", str(s.token_path))


def newest_source() -> float:
    return max(p.stat().st_mtime for p in Path(__file__).parent.rglob("*.py"))


def check_gateway(s: Settings) -> list[Check]:
    url = f"http://127.0.0.1:{s.port}"
    info = process.read_pid(s)
    start = "ask Claude to run inspect_system_health (it starts the gateway), or run: uv run --no-sync python -m companion.gateway"
    if not process.port_open(s.port):
        return [Check("gateway", "warn", f"not running on port {s.port}", start)]
    try:
        r = httpx.get(f"{url}/api/health", timeout=5)
        ours = r.status_code == 200 and r.json().get("status") == "ok"
    except httpx.TimeoutException:
        if info and process.is_gateway(info["pid"]):
            return [Check("gateway", "fail", f"hung: process {info['pid']} holds port {s.port} but doesn't answer",
                          "run `nokey doctor --restart`, or call any companion tool: it restarts a hung gateway")]
        ours = False
    except (httpx.HTTPError, ValueError):
        ours = False
    if not ours:
        return [Check("port", "fail", f"another program is using port {s.port}",
                      f"stop it, or set COMPANION_PORT to a free port in {s.home / '.env'} and restart everything")]
    out = []
    if info is None:
        out.append(Check("gateway", "warn", "running, but started by an older version, so it can't be restarted for you",
                         "stop that process once, then start the gateway again"))
    elif info["started_at"] < newest_source():
        out.append(Check("gateway", "warn", f"running (process {info['pid']}) with older code than what's on disk",
                         "run `nokey doctor --restart` when no requests are being served"))
    else:
        out.append(Check("gateway", "ok", f"answering on port {s.port}, process {info['pid']}"))
    if s.token_path.exists():
        r = httpx.get(f"{url}/api/bridge/pending", headers={"Authorization": f"Bearer {s.gateway_token()}"}, timeout=10)
        if r.status_code == 401:
            out.append(Check("token match", "fail", "the gateway rejects the token on disk; it was changed after the gateway started",
                             "restart the gateway, then reconnect `companion` in open sessions"))
        elif r.status_code == 200:
            u = r.json().get("usage")
            if u:
                full = u["daily_limit"] and u["today"] >= u["daily_limit"]
                out.append(Check("usage", "warn" if full else "ok",
                                 f"{u['today']} requests today, limit {u['daily_limit'] or 'off'}; {r.json()['unclaimed']} waiting",
                                 "the daily limit is reached: wait until midnight or raise COMPANION_BRIDGE_DAILY_LIMIT" if full else ""))
    return out


async def check_mcp(s: Settings) -> Check:
    from mcp.client.client import Client
    from mcp.client.stdio import StdioServerParameters

    env = {**os.environ, "COMPANION_HOME": str(s.home), "COMPANION_PORT": str(s.port), "COMPANION_AUTOSTART": "false"}
    try:
        async with asyncio.timeout(40):
            async with Client(StdioServerParameters(command=sys.executable, args=["-m", "companion.mcp_server"], env=env)) as c:
                n = len((await c.list_tools()).tools)
        return Check("MCP server", "ok", f"starts and offers {n} tools")
    except Exception as e:
        return Check("MCP server", "fail", f"doesn't start: {type(e).__name__}: {str(e)[:200]}",
                     f"run it by hand to see the error: uv run --no-sync --directory \"{REPO}\" python -m companion.mcp_server")


def check_project(project: Path) -> Check:
    f = project / ".mcp.json"
    fix = f"run: uv run --no-sync --directory \"{REPO}\" python -m companion setup \"{project}\""
    try:
        servers = json.loads(f.read_text(encoding="utf-8-sig")).get("mcpServers", {})
    except FileNotFoundError:
        return Check("project", "warn", f"{f} doesn't exist, so sessions in this folder don't have companion", fix)
    except (ValueError, AttributeError):
        return Check("project", "fail", f"{f} isn't valid JSON", "fix or delete that file, then run setup")
    if "companion" not in servers:
        return Check("project", "warn", f"{f} doesn't list companion", fix)
    return Check("project", "ok", f"{f} lists companion. If its tools are missing in a session, type /mcp there and "
                                  "allow or reconnect it")


def show(checks: list[Check]) -> int:
    mark = {"ok": "  ok ", "warn": "warn ", "fail": "FAIL "}
    for c in checks:
        print(f"{mark[c.status]} {c.name}: {c.detail}")
        if c.status != "ok" and c.fix:
            print(f"        fix: {c.fix}")
    bad = sum(c.status == "fail" for c in checks)
    print("\nEverything needed is working." if all(c.status == "ok" for c in checks) else
          f"\n{bad} problem(s), {sum(c.status == 'warn' for c in checks)} warning(s).")
    return 1 if bad else 0


def restart(s: Settings) -> Check | None:
    """None when it's fine to go on. The gateway itself is started again by the next tool call."""
    info = process.read_pid(s)
    if not process.port_open(s.port):
        return None
    if info is None or not process.stop_gateway(s, info):
        return Check("restart", "fail", f"couldn't confirm which process on port {s.port} is the gateway, so nothing was stopped",
                     "stop it yourself, then run doctor again")
    print(f"Stopped gateway process {info['pid']}.")
    return None


def start(s: Settings) -> bool:
    from companion import mcp_server

    if not process.port_open(s.port):
        print("Starting the gateway (the first time can take a minute)...", flush=True)
    try:
        asyncio.run(mcp_server._ensure_gateway())
    except mcp_server.ToolError as e:
        print(f"FAIL  gateway: {e}\n")
        return False
    print(f"Gateway running on port {s.port}.\n")
    return True


def doctor(project: Path, do_restart: bool = False) -> int:
    try:
        s = get_settings()
    except ValidationError as e:
        return show([Check("settings", "fail", "; ".join(f"{x['loc'][0]}: {x['msg']}" for x in e.errors()),
                           "correct the COMPANION_* value in your environment or .env file")])
    if do_restart:
        problem = restart(s)
        if problem:
            return show([problem])
        if not start(s):
            return 1
    return show([check_install(), check_token(s), *check_gateway(s), asyncio.run(check_mcp(s)), check_project(project)])


def setup(project: Path) -> int:
    """Adds companion to a project. Never overwrites: files that differ are left alone and named."""
    if not project.is_dir():
        print(f"{project} is not a folder")
        return 1
    if project != REPO:
        f = project / ".mcp.json"
        try:
            config = json.loads(f.read_text(encoding="utf-8-sig")) if f.exists() else {}
            servers = config.setdefault("mcpServers", {})
            present = "companion" in servers
        except (ValueError, AttributeError, TypeError):
            print(f"{f} isn't valid; fix it first. Nothing was changed.")
            return 1
        if present:
            print(f"kept    {f} (already lists companion)")
        else:
            servers["companion"] = {"type": "stdio", "command": "uv", "args": [
                "run", "--no-sync", "--quiet", "--directory", REPO.as_posix(), "python", "-m", "companion.mcp_server"]}
            f.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            print(f"updated {f}")
        for rel in SERVED_FILES:
            text = (REPO / rel).read_text(encoding="utf-8").replace(
                WAIT_COMMAND, WAIT_COMMAND.replace("--no-sync", f'--no-sync --directory "{REPO.as_posix()}"')).replace(
                "run this from the repository root as", "run this as")
            dest = project / rel
            if dest.exists():
                same = dest.read_text(encoding="utf-8") == text
                print(f"kept    {dest}" + ("" if same else " (yours differs; delete it and run setup again to get the current one)"))
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
            print(f"added   {dest}")
    print()
    if not start(get_settings()):
        return 1
    code = doctor(project)
    print(f"\nNext: open a Claude Code session in {project}, allow the companion server when asked, and type /serve-agent.")
    return code


def agent_env(s: Settings, command: list[str], cwd: Path) -> dict[str, str]:
    """The environment that points the OpenAI and Anthropic SDKs, and what builds on them, at the gateway."""
    env = dict(os.environ)
    base, token = f"http://127.0.0.1:{s.port}", s.gateway_token()
    script = next((Path(a).stem for a in command if Path(a).suffix in (".py", ".js", ".mjs", ".ts")), Path(command[0]).stem)
    env.update({"OPENAI_BASE_URL": f"{base}/v1", "OPENAI_API_BASE": f"{base}/v1", "OPENAI_API_KEY": token,
                "ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": token,
                "ANTHROPIC_CUSTOM_HEADERS": f"X-Agent-Name: {script}"})
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    # `uv run --project` puts our own environment first on PATH; the agent must get its project's Python instead.
    ours = Path(sys.prefix).resolve()
    if env.get("VIRTUAL_ENV") and Path(env["VIRTUAL_ENV"]).resolve() == ours and not cwd.is_relative_to(ours.parent):
        del env["VIRTUAL_ENV"]
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                      if p and not Path(p).resolve().is_relative_to(ours))
    return env


def watch_for_server(s: Settings, done: threading.Event, patience_s: float = 15) -> None:
    """An agent with nobody answering just looks stuck, so say what to do."""
    first_seen: dict[str, float] = {}
    with httpx.Client(base_url=f"http://127.0.0.1:{s.port}", headers={"Authorization": f"Bearer {s.gateway_token()}"}, timeout=10) as c:
        while not done.wait(min(2, patience_s)):
            try:
                q = c.get("/api/bridge/pending").json()
            except (httpx.HTTPError, ValueError):
                continue
            now = time.monotonic()
            waiting = {r["request_id"] for r in q.get("requests", []) if not r["claimed"]}
            first_seen = {i: first_seen.get(i, now) for i in waiting}
            if not q.get("claimed") and any(now - t >= patience_s for t in first_seen.values()):
                print("\nnokey: your agent is waiting for an answer, and no Claude Code chat is serving.\n"
                      "nokey: open a session connected to companion and type /serve-agent. The agent will carry on.\n",
                      file=sys.stderr, flush=True)
                return


def run(command: list[str], patience_s: float = 15) -> int:
    if not command:
        print("give the command to run, for example: nokey run python my_agent.py", file=sys.stderr)
        return 2
    s = get_settings()
    with contextlib.redirect_stdout(sys.stderr):  # stdout belongs to the agent
        if not process.port_open(s.port) and not start(s):
            return 1
    env = agent_env(s, command, Path.cwd().resolve())
    exe = shutil.which(command[0], path=env.get("PATH"))
    if not exe:
        print(f"command not found: {command[0]}", file=sys.stderr)
        return 127
    done = threading.Event()
    threading.Thread(target=watch_for_server, args=(s, done, patience_s), daemon=True).start()
    child = subprocess.Popen([exe, *command[1:]], env=env)
    try:
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:  # Ctrl+C reaches the agent too; let it finish its own cleanup
                continue
    finally:
        done.set()


def main() -> None:
    p = argparse.ArgumentParser(prog="nokey", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="check the install and print fixes")
    d.add_argument("--restart", action="store_true", help="stop the gateway and start it again first")
    d.add_argument("--project", type=Path, default=Path.cwd())
    c = sub.add_parser("setup", help="connect a project folder to companion")
    c.add_argument("project", type=Path, nargs="?", default=Path.cwd())
    r = sub.add_parser("run", help="run an agent on your Claude Code session, with no API key")
    r.add_argument("command", nargs=argparse.REMAINDER, help="the agent's normal command, e.g. python my_agent.py")
    a = p.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if a.cmd == "run":
        sys.exit(run(a.command[1:] if a.command[:1] == ["--"] else a.command))
    sys.exit(doctor(a.project.resolve(), a.restart) if a.cmd == "doctor" else setup(a.project.resolve()))


if __name__ == "__main__":
    main()

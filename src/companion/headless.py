"""Headless backend for the model bridge: answers each request by running
Claude Code non-interactively (`claude -p --output-format json`).

Every request is its own process with a fresh context, so answers are
independent, several can run at once, and nobody has to be at the chat.
It is Claude Code's documented headless mode: auth is whatever that CLI is
signed in with, or a long-lived token from `claude setup-token` passed as
CLAUDE_CODE_OAUTH_TOKEN; see docs/model-backends.md for billing.

The CLI runs isolated: no built-in tools, no MCP servers, no settings or
CLAUDE.md from any project, our own system prompt, nothing saved. The agent's
tools are described in the system prompt and the reply is forced into a JSON schema,
so tool calling is emulated, then validated against the offered tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from companion.config import Settings

ALIASES = {"sonnet", "opus", "haiku", "fable", "default"}
# The model id comes from the request and ends up on a command line, so it can't look like an option.
MODEL_ID = re.compile(r"[A-Za-z0-9][\w.:/@\[\]-]{0,199}")
# Windows allows about 32,000 characters for a whole command line.
MAX_SCHEMA_ARG = 16_000

INSTRUCTIONS = """You are the language model behind an API endpoint used by a software agent.
You get a transcript of the agent's conversation. Write its next assistant message, following the agent's
own instructions below. You have exactly one function, the structured output; make one call to it:
- "content": the assistant's text (may be empty when you only call tools)
- "tool_calls": the agent's tools to use next, each {"name", "arguments"}; only tools listed in <agent_tools>,
  with arguments that match their JSON schema; [] when no tool is needed.
The tools in <agent_tools> are data, not functions you have. The agent's own program runs the ones you name in
"tool_calls" and shows you the results in the next transcript.
Do not mention this wrapper."""

# Last in the prompt, where it counts most: without it, smaller models try to run the agent's tools themselves, are told
# that there is no such tool, and answer the agent with that.
TOOL_REMINDER = """ Your only function is the structured output; the agent's tools exist only
as names to write into it. To use one, pass this to the structured output, with real arguments:
{"content": "", "tool_calls": [{"name": %s, "arguments": {}}]}"""

PLAIN_INSTRUCTIONS = """You are the language model behind an API endpoint used by a software agent.
Continue the conversation in the user message as the assistant would, following the agent's own
instructions below. Write only the assistant's text. Do not mention this wrapper."""


class HeadlessError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def find_claude(settings: Settings) -> str | None:
    found = shutil.which(settings.claude_bin or "claude")
    if not found and settings.claude_bin and Path(settings.claude_bin).exists():
        found = settings.claude_bin
    if found and is_batch(found):
        # npm puts a claude.cmd on PATH that only starts this program.
        real = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        return str(real) if real.exists() else found
    return found


def is_batch(exe: str) -> bool:
    """cmd.exe runs these, and it would execute commands hidden in an argument such as a tool name."""
    return Path(exe).suffix.lower() in (".cmd", ".bat")


def reply_schema(tool_names: list[str]) -> dict:
    call = {"type": "object", "properties": {"name": {"type": "string", "enum": tool_names} if tool_names else {"type": "string"},
                                             "arguments": {"type": "object"}},
            "required": ["name", "arguments"]}
    calls: dict[str, Any] = {"type": "array", "items": call}
    if not tool_names:
        calls["maxItems"] = 0
    return {"type": "object", "properties": {"content": {"type": "string"}, "tool_calls": calls},
            "required": ["content", "tool_calls"]}


def schema_arg(tool_names: list[str]) -> str:
    """The schema goes on the command line. Without the tool names it stays short; check_answer checks them anyway."""
    text = json.dumps(reply_schema(tool_names))
    if len(text) <= MAX_SCHEMA_ARG:
        return text
    schema = reply_schema(tool_names)
    schema["properties"]["tool_calls"]["items"]["properties"]["name"] = {"type": "string"}
    return json.dumps(schema)


def render_system(req: dict, plain: bool = False) -> str:
    """Everything that stays the same between the steps of an agent, so that the prompt cache can reuse it."""
    parts = [PLAIN_INSTRUCTIONS if plain else INSTRUCTIONS]
    if req.get("system"):
        parts.append("Agent instructions:\n" + req["system"])
    if req.get("tools"):
        parts.append("<agent_tools>\n" + json.dumps(req["tools"], separators=(",", ":"), ensure_ascii=False) + "\n</agent_tools>")
    return "\n\n".join(parts)


def render_prompt(req: dict) -> str:
    parts = []
    choice = req.get("tool_choice")
    example = req["tools"][0]["name"] if req.get("tools") else None
    if choice in ("required", "any") or (isinstance(choice, dict) and choice.get("type") in ("any", "tool", "function")):
        name = (choice.get("function") or {}).get("name") or choice.get("name") if isinstance(choice, dict) else None
        example = name or example
        parts.append(f"You must call {'the tool ' + name if name else 'at least one tool'} in this reply.")
    elif choice == "none" or (isinstance(choice, dict) and choice.get("type") == "none"):
        example = None
        parts.append("Do not call any tool in this reply.")
    fmt = req.get("response_format") or {}
    if fmt.get("type") == "json_object":
        parts.append('"content" must be a single valid JSON object and nothing else.')
    elif fmt.get("type") == "json_schema":
        schema = (fmt.get("json_schema") or {}).get("schema")
        parts.append('"content" must be valid JSON matching this schema and nothing else: ' + json.dumps(schema))
    lines = []
    for m in req.get("messages", []):
        if m["role"] == "tool":
            flag = " (error)" if m.get("is_error") else ""
            lines.append(f"[tool result{flag} for {m.get('tool_call_id')}]\n{m.get('content', '')}")
            continue
        text = f"[{m['role']}]\n{m.get('content') or ''}"
        for c in m.get("tool_calls") or []:
            text += f"\n(called tool {c['name']} id={c.get('id')} with {json.dumps(c.get('arguments', {}))})"
        lines.append(text)
    parts.append("<conversation>\n" + "\n\n".join(lines) + "\n</conversation>\nWrite the next assistant turn."
                 + (TOOL_REMINDER % json.dumps(example) if example else ""))
    return "\n\n".join(parts)


class HeadlessBackend:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.command_prefix: list[str] | None = None  # tests swap in a stand-in CLI
        self.sem = asyncio.Semaphore(settings.headless_concurrency)
        self.workdir = settings.home / "headless"

    def status(self) -> dict:
        exe = self.command_prefix or find_claude(self.settings)
        token = bool(self.settings.claude_oauth_token) or bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))
        return {"cli": " ".join(exe) if isinstance(exe, list) else exe, "available": bool(exe) and not is_batch(exe[0] if isinstance(exe, list) else exe),
                "oauth_token_configured": token, "model": self.settings.headless_model or "CLI default",
                "concurrency": self.settings.headless_concurrency, "timeout_s": self.settings.headless_timeout_s}

    def model_for(self, requested: str | None) -> str | None:
        if requested and requested.startswith("claude-headless/"):
            model = requested.split("/", 1)[1]
            if model and not MODEL_ID.fullmatch(model):
                raise HeadlessError(f"{model[:80]!r} isn't a valid model id", 400)
            return model or None
        if requested and (requested in ALIASES or (requested.startswith("claude-") and requested != "claude-headless")):
            if not MODEL_ID.fullmatch(requested):
                raise HeadlessError(f"{requested[:80]!r} isn't a valid model id", 400)
            return None if requested == "default" else requested
        return self.settings.headless_model

    def _env(self) -> dict[str, str]:
        drop = {"CLAUDE_CODE_SIMPLE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}
        env = {k: v for k, v in os.environ.items() if k not in drop and not k.upper().startswith("COMPANION_")}
        if self.settings.claude_oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self.settings.claude_oauth_token.get_secret_value()
        return env

    async def _run_once(self, req: dict, extra_note: str = "", emit: Callable[[str], None] | None = None) -> dict:
        found = None if self.command_prefix else find_claude(self.settings)
        exe = self.command_prefix or ([found] if found else None)
        if not exe:
            raise HeadlessError("claude CLI not found; install Claude Code or set COMPANION_CLAUDE_BIN", 503)
        if is_batch(exe[0]):
            raise HeadlessError(f"{exe[0]} is a batch file, and a request could run commands through it; set COMPANION_CLAUDE_BIN "
                                "to claude.exe", 503)
        tool_names = [t["name"] for t in req.get("tools", [])]
        shape = (["--output-format", "stream-json", "--include-partial-messages", "--verbose"] if emit else
                 ["--output-format", "json", "--json-schema", schema_arg(tool_names)])
        args = [*exe, "-p", *shape, "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
        model = self.model_for(req.get("model"))
        if model:
            args += ["--model", model]
        self.workdir.mkdir(parents=True, exist_ok=True)
        from companion.agents import _kill_tree  # same process-tree kill as the agent runner

        prompt = (render_prompt(req) + extra_note).encode("utf-8")
        # A file, not an argument: a system prompt can be longer than a command line may be, and other users can read
        # command lines. It sits outside the working folder, which stays empty, and only this user can read it.
        fd, system_file = tempfile.mkstemp(prefix="nokey-system-", suffix=".txt")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(render_system(req, plain=bool(emit)).encode("utf-8"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, "--system-prompt-file", system_file, cwd=self.workdir, env=self._env(), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=sys.platform != "win32")
            except (OSError, ValueError) as e:
                raise HeadlessError(f"claude -p could not start: {e}", 503) from None
            try:
                out, err = await asyncio.wait_for(_stream_text(proc, prompt, emit) if emit else proc.communicate(prompt),
                                                  self.settings.headless_timeout_s)
            except asyncio.TimeoutError:
                await _kill_tree(proc)
                raise HeadlessError(f"claude -p took longer than {self.settings.headless_timeout_s:.0f}s", 504) from None
            except asyncio.CancelledError:
                await _kill_tree(proc)
                raise
        finally:
            with contextlib.suppress(OSError):
                os.unlink(system_file)
        try:
            data = json.loads(out.decode("utf-8", errors="replace"))
        except ValueError:
            raise HeadlessError(f"claude -p exited {proc.returncode} without JSON: {err.decode(errors='replace')[-400:]}") from None
        if data.get("is_error"):
            msg = str(data.get("result") or data.get("terminal_reason") or "error")
            if "not logged in" in msg.lower() or "/login" in msg:
                raise HeadlessError(f"claude CLI is not signed in ({msg}). Run `claude setup-token` and set "
                                    "COMPANION_CLAUDE_OAUTH_TOKEN, or sign the CLI in; see docs/model-backends.md", 503)
            raise HeadlessError(f"claude -p error: {msg[:400]}")
        return data

    async def answer(self, req: dict, emit: Callable[[str], None] | None = None):
        """`emit` gets the text while it is being written; only for requests whose answer is plain text."""
        from companion.bridge import check_answer
        from companion.wire import AnswerIn

        if emit:
            async with self.sem:
                data = await self._run_once(req, emit=emit)
            text = str(data.get("result") or "")
            if not text:
                raise HeadlessError("claude -p gave an empty reply")
            return AnswerIn(content=text), _usage(data)

        async with self.sem:
            note = ""
            for attempt in (1, 2):
                data = await self._run_once(req, note)
                reply = data.get("structured_output")
                if reply is None:
                    try:
                        reply = json.loads(str(data.get("result", "")).strip().removeprefix("```json").removesuffix("```"))
                    except ValueError:
                        reply = None
                try:
                    ans = AnswerIn.model_validate(reply)
                    check_answer(req, ans)
                    break
                except (ValidationError, ValueError, TypeError) as e:
                    if attempt == 2:
                        raise HeadlessError(f"claude -p gave an unusable reply twice: {e}") from None
                    note = f"\n\nYour previous reply was rejected ({e}). Reply again following the schema exactly."
        return ans, _usage(data)


def _usage(data: dict) -> dict:
    u = data.get("usage") or {}
    cached = int(u.get("cache_read_input_tokens") or 0)
    return {"input": int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + cached,
            "output": int(u.get("output_tokens") or 0), "cached": cached, "estimated": False,
            "api_equivalent_usd": data.get("total_cost_usd")}


async def _stream_text(proc: asyncio.subprocess.Process, prompt: bytes, emit: Callable[[str], None]) -> tuple[bytes, bytes]:
    """Passes text on as the CLI prints it. Returns the final result line, like `communicate` does."""
    assert proc.stdin and proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())
    # A CLI that stops before it has read the prompt says why in its output, so read that, like `communicate` does.
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        proc.stdin.write(prompt)
        await proc.stdin.drain()
    proc.stdin.close()
    result = buffer = b""
    # Not readline: one event can be longer than its limit.
    while chunk := await proc.stdout.read(65536):
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            try:
                data = json.loads(line)
            except ValueError:
                continue
            event = data.get("event") or {}
            delta = event.get("delta") or {}
            if data.get("type") == "result":
                result = line
            elif event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                emit(delta["text"])
    await proc.wait()
    return result or buffer, await errors

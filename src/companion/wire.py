"""The API formats agents speak: OpenAI Chat Completions, OpenAI Responses and
Anthropic Messages. Requests become one normalized shape, answers become the
response each SDK expects, streamed or not.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

BRIDGE_MODEL = "claude-session"
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 5_000_000
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class ToolCallIn(BaseModel):
    name: str = Field(max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AnswerIn(BaseModel):
    content: str = Field(default="", max_length=200_000)
    tool_calls: list[ToolCallIn] = Field(default_factory=list, max_length=32)


class DamagedAnswer(AnswerIn):
    """An answer broken on purpose, to see how an agent copes. Only fault injection makes these."""

    cut_off: bool = False
    broken_json: bool = False


# requests ----------------------------------------------------------------------

def _omitted(kind: Any) -> str:
    """Leaves a visible mark, so the model can say it didn't get something instead of guessing."""
    return f"[{kind or 'content'} omitted]"


def _image(part: dict, images: list[dict]) -> str:
    """Stores an image next to the request and returns the mark that stands for it in the text."""
    src = part.get("source") or {}
    url = part.get("image_url") or src.get("url") or ""
    if isinstance(url, dict):
        url = url.get("url") or ""
    if src.get("type") == "base64":
        kind, data = src.get("media_type"), src.get("data") or ""
    elif url.startswith("data:"):
        head, _, data = url.partition(",")
        kind = head.removeprefix("data:").split(";")[0]
    else:
        # Fetching it would let a request make this machine call any address.
        return f"[image not loaded, only inline images are supported: {url[:200] or 'file reference'}]"
    if kind not in IMAGE_TYPES:
        raise HTTPException(400, f"image type {kind} isn't supported; use one of {sorted(IMAGE_TYPES)}")
    try:
        size = len(base64.b64decode(data, validate=True))
    except (binascii.Error, ValueError):
        raise HTTPException(400, "an image isn't valid base64") from None
    if size > MAX_IMAGE_BYTES or len(images) >= MAX_IMAGES:
        raise HTTPException(413, f"at most {MAX_IMAGES} images of up to {MAX_IMAGE_BYTES // 1_000_000} MB each per request")
    images.append({"media_type": kind, "data": data})
    return f"[image {len(images)}]"


def _text(content: Any, images: list[dict]) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if not isinstance(p, dict):
            continue
        kind = p.get("type")
        if kind in ("text", "input_text", "output_text"):
            parts.append(p.get("text", ""))
        elif kind in ("image", "image_url", "input_image"):
            parts.append(_image(p, images))
        else:
            parts.append(_omitted(kind))
    return "\n".join(parts)


def _loads(s: Any) -> Any:
    if isinstance(s, dict):
        return s
    try:
        return json.loads(s or "{}")
    except json.JSONDecodeError:
        return {"_raw": s}


def _with_images(req: dict, images: list[dict]) -> dict:
    return {**req, "images": images} if images else req


def normalize_openai(body: dict) -> dict:
    system, messages, images = [], [], []
    for m in body.get("messages", []):
        role = m.get("role")
        text = _text(m.get("content"), images)
        if role in ("system", "developer"):
            system.append(text)
        elif role == "tool":
            messages.append({"role": "tool", "tool_call_id": m.get("tool_call_id"), "content": text})
        else:
            out = {"role": role, "content": text}
            if m.get("tool_calls"):
                out["tool_calls"] = [
                    {"id": c.get("id"), "name": c["function"]["name"], "arguments": _loads(c["function"].get("arguments"))}
                    for c in m["tool_calls"] if c.get("type", "function") == "function"
                ]
            messages.append(out)
    tools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
              "parameters": t["function"].get("parameters", {})}
             for t in body.get("tools") or [] if t.get("type", "function") == "function"]
    return _with_images({"format": "openai", "model": body.get("model"), "system": "\n\n".join(system), "messages": messages,
                         "tools": tools, "tool_choice": body.get("tool_choice"),
                         "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens"),
                         "response_format": body.get("response_format")}, images)


def normalize_anthropic(body: dict) -> dict:
    images: list[dict] = []
    messages = []
    for m in body.get("messages", []):
        content = m.get("content")
        if isinstance(content, str):
            messages.append({"role": m["role"], "content": content})
            continue
        text, calls = [], []
        for block in content or []:
            kind = block.get("type")
            if kind == "tool_use":
                calls.append({"id": block.get("id"), "name": block.get("name"), "arguments": block.get("input", {})})
            elif kind == "tool_result":
                messages.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                                 "content": _text(block.get("content"), images), "is_error": block.get("is_error", False)})
            elif kind not in ("thinking", "redacted_thinking"):
                text.append(_text([block], images))
        if text or calls:
            out: dict[str, Any] = {"role": m["role"], "content": "\n".join(text)}
            if calls:
                out["tool_calls"] = calls
            messages.append(out)
    tools = [{"name": t["name"], "description": t.get("description", ""), "parameters": t.get("input_schema", {})}
             for t in body.get("tools") or [] if "name" in t and "input_schema" in t]
    req = {"format": "anthropic", "model": body.get("model"), "system": _text(body.get("system"), images), "messages": messages,
           "tools": tools, "tool_choice": body.get("tool_choice"), "max_tokens": body.get("max_tokens")}
    fmt = (body.get("output_config") or {}).get("format") or body.get("output_format")
    if fmt and fmt.get("type") == "json_schema":
        req["response_format"] = {"type": "json_schema", "json_schema": {"schema": fmt.get("schema")}}
    return _with_images(req, images)


class ResponseStore:
    """Conversations behind `previous_response_id`. In memory, so they end with the gateway."""

    def __init__(self, limit: int = 200):
        self.limit = limit
        self.items: OrderedDict[str, tuple[list[dict], list[dict]]] = OrderedDict()

    def get(self, response_id: str) -> tuple[list[dict], list[dict]]:
        if response_id not in self.items:
            raise HTTPException(404, f"previous_response_id {response_id} isn't known; the gateway keeps the last {self.limit} "
                                     "until it restarts")
        return self.items[response_id]

    def put(self, response_id: str, messages: list[dict], images: list[dict]) -> None:
        self.items[response_id] = (messages, images)
        while len(self.items) > self.limit:
            self.items.popitem(last=False)


def normalize_responses(body: dict, store: ResponseStore) -> dict:
    for key in ("background", "conversation", "prompt"):
        if body.get(key):
            raise HTTPException(400, f"`{key}` isn't supported on the Responses API here")
    tools = []
    for t in body.get("tools") or []:
        if t.get("type") != "function":
            raise HTTPException(400, f"OpenAI's hosted tool `{t.get('type')}` isn't available here; only function tools are")
        tools.append({"name": t["name"], "description": t.get("description") or "", "parameters": t.get("parameters") or {}})
    messages: list[dict] = []
    images: list[dict] = []
    if body.get("previous_response_id"):
        old, old_images = store.get(body["previous_response_id"])
        messages, images = list(old), list(old_images)
    system = [body["instructions"]] if body.get("instructions") else []
    items = body.get("input") or []
    for item in [{"role": "user", "content": items}] if isinstance(items, str) else items:
        kind = item.get("type") or "message"
        if kind == "message":
            text = _text(item.get("content"), images)
            if item.get("role") in ("system", "developer"):
                system.append(text)
            else:
                messages.append({"role": item.get("role"), "content": text})
        elif kind == "function_call":
            call = {"id": item.get("call_id"), "name": item.get("name"), "arguments": _loads(item.get("arguments"))}
            # Parallel calls arrive as separate items but belong to one assistant turn.
            if messages and messages[-1]["role"] == "assistant":
                messages[-1] = {**messages[-1], "tool_calls": [*messages[-1].get("tool_calls", []), call]}
            else:
                messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
        elif kind == "function_call_output":
            messages.append({"role": "tool", "tool_call_id": item.get("call_id"), "content": _text(item.get("output"), images)})
        elif kind != "reasoning":
            messages.append({"role": "user", "content": _omitted(kind)})
    req = {"format": "responses", "model": body.get("model"), "system": "\n\n".join(system), "messages": messages,
           "tools": tools, "tool_choice": body.get("tool_choice"), "max_tokens": body.get("max_output_tokens"),
           "response_format": None}
    fmt = (body.get("text") or {}).get("format") or {}
    if fmt.get("type") == "json_schema":
        req["response_format"] = {"type": "json_schema", "json_schema": {"name": fmt.get("name"), "schema": fmt.get("schema")}}
    elif fmt.get("type") == "json_object":
        req["response_format"] = {"type": "json_object"}
    return _with_images(req, images)


# answers -----------------------------------------------------------------------

def _arguments(ans: AnswerIn, args: dict) -> str:
    text = json.dumps(args)
    return text[:max(1, len(text) // 2)] if getattr(ans, "broken_json", False) else text


def openai_response(req: dict, ans: AnswerIn, usage: dict) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": ans.content or None}
    if ans.tool_calls:
        msg["tool_calls"] = [{"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                              "function": {"name": c.name, "arguments": _arguments(ans, c.arguments)}} for c in ans.tool_calls]
    finish = "length" if getattr(ans, "cut_off", False) else "tool_calls" if ans.tool_calls else "stop"
    return {"id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion", "created": int(time.time()),
            "model": req.get("model") or BRIDGE_MODEL,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": usage["input"], "completion_tokens": usage["output"],
                      "total_tokens": usage["input"] + usage["output"],
                      "prompt_tokens_details": {"cached_tokens": usage.get("cached", 0)}}}


def anthropic_response(req: dict, ans: AnswerIn, usage: dict) -> dict:
    content: list[dict] = []
    if ans.content:
        content.append({"type": "text", "text": ans.content})
    for c in ans.tool_calls:
        content.append({"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:24]}", "name": c.name, "input": c.arguments})
    stop = "max_tokens" if getattr(ans, "cut_off", False) else "tool_use" if ans.tool_calls else "end_turn"
    return {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant",
            "model": req.get("model") or BRIDGE_MODEL, "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": usage["input"] - usage.get("cached", 0), "output_tokens": usage["output"],
                      "cache_read_input_tokens": usage.get("cached", 0)}}


def _responses_shell(req: dict, response_id: str) -> dict:
    return {"id": response_id, "object": "response", "created_at": int(time.time()), "status": "in_progress",
            "model": req.get("model") or BRIDGE_MODEL, "output": [], "error": None, "incomplete_details": None,
            "instructions": req.get("system") or None, "metadata": {}, "parallel_tool_calls": True, "temperature": None,
            "top_p": None, "max_output_tokens": req.get("max_tokens"), "tool_choice": req.get("tool_choice") or "auto",
            "tools": [{"type": "function", "strict": False, **t} for t in req.get("tools", [])], "usage": None}


def responses_response(req: dict, ans: AnswerIn, usage: dict) -> dict:
    output: list[dict] = []
    if ans.content or not ans.tool_calls:
        output.append({"type": "message", "id": f"msg_{uuid.uuid4().hex[:24]}", "status": "completed", "role": "assistant",
                       "content": [{"type": "output_text", "text": ans.content, "annotations": []}]})
    for c in ans.tool_calls:
        output.append({"type": "function_call", "id": f"fc_{uuid.uuid4().hex[:24]}", "call_id": f"call_{uuid.uuid4().hex[:24]}",
                       "name": c.name, "arguments": _arguments(ans, c.arguments), "status": "completed"})
    cut = getattr(ans, "cut_off", False)
    return {**_responses_shell(req, f"resp_{uuid.uuid4().hex}"), "status": "incomplete" if cut else "completed",
            "incomplete_details": {"reason": "max_output_tokens"} if cut else None, "output": output,
            "usage": {"input_tokens": usage["input"], "input_tokens_details": {"cached_tokens": usage.get("cached", 0)},
                      "output_tokens": usage["output"], "output_tokens_details": {"reasoning_tokens": 0},
                      "total_tokens": usage["input"] + usage["output"]}}


def conversation_after(req: dict, full: dict) -> list[dict]:
    """The normalized conversation once this Responses answer is part of it."""
    said: dict[str, Any] = {"role": "assistant", "content": ""}
    for item in full["output"]:
        if item["type"] == "message":
            said["content"] = item["content"][0]["text"]
        else:
            said.setdefault("tool_calls", []).append({"id": item["call_id"], "name": item["name"],
                                                      "arguments": _loads(item["arguments"])})
    return [*req["messages"], said]


# streaming -----------------------------------------------------------------------
# Each generator takes the text that arrives before the answer is complete (None is a
# keep-alive), then the finished response, and sends whatever of it is still missing.

Texts = AsyncIterator[str | None]
Finish = Callable[[], Awaitable[dict]]
WAITING = ": waiting for the answer\n\n"


def sse(data: Any, event: str | None = None) -> str:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data)}\n\n"


async def openai_events(req: dict, texts: Texts, finish: Finish) -> AsyncIterator[str]:
    base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion.chunk", "created": int(time.time()),
            "model": req.get("model") or BRIDGE_MODEL}

    def chunk(delta: dict, reason: str | None = None, **extra: Any) -> str:
        return sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}], **extra})

    sent = 0
    async for t in texts:
        if t is None:
            yield WAITING
            continue
        yield chunk({"content": t} if sent else {"role": "assistant", "content": t})
        sent += len(t)
    full = await finish()
    choice = full["choices"][0]
    rest = (choice["message"]["content"] or "")[sent:]
    if rest or not sent:
        yield chunk({"content": rest} if sent else {"role": "assistant", "content": rest})
    for i, c in enumerate(choice["message"].get("tool_calls") or []):
        yield chunk({"tool_calls": [{"index": i, **c}]})
    yield chunk({}, choice["finish_reason"], usage=full["usage"])
    yield "data: [DONE]\n\n"


async def anthropic_events(req: dict, texts: Texts, finish: Finish) -> AsyncIterator[str]:
    def start(usage: dict) -> str:
        return sse({"type": "message_start", "message": {
            "id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant", "content": [],
            "model": req.get("model") or BRIDGE_MODEL, "stop_reason": None, "stop_sequence": None,
            "usage": {**usage, "output_tokens": 0}}}, "message_start")

    def event(kind: str, **data: Any) -> str:
        return sse({"type": kind, **data}, kind)

    def text(t: str) -> str:
        return event("content_block_delta", index=0, delta={"type": "text_delta", "text": t})

    sent = 0
    async for t in texts:
        if t is None:
            yield WAITING
            continue
        if not sent:
            yield start({"input_tokens": 0})
            yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        yield text(t)
        sent += len(t)
    full = await finish()
    if not sent:
        yield start({k: v for k, v in full["usage"].items() if k != "output_tokens"})
    for i, block in enumerate(full["content"]):
        if block["type"] == "text":
            if not sent:
                yield event("content_block_start", index=i, content_block={"type": "text", "text": ""})
            if block["text"][sent:]:
                yield text(block["text"][sent:])
        else:
            yield event("content_block_start", index=i,
                        content_block={"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}})
            yield event("content_block_delta", index=i,
                        delta={"type": "input_json_delta", "partial_json": json.dumps(block["input"])})
        yield event("content_block_stop", index=i)
    yield event("message_delta", delta={"stop_reason": full["stop_reason"], "stop_sequence": None}, usage=full["usage"])
    yield event("message_stop")


async def responses_events(req: dict, texts: Texts, finish: Finish) -> AsyncIterator[str]:
    seq = -1

    def event(kind: str, **data: Any) -> str:
        nonlocal seq
        seq += 1
        return sse({"type": kind, "sequence_number": seq, **data}, kind)

    live_id = f"msg_{uuid.uuid4().hex[:24]}"
    shell = _responses_shell(req, f"resp_{uuid.uuid4().hex}")

    def open_message(item_id: str) -> list[str]:
        at = {"item_id": item_id, "output_index": 0, "content_index": 0}
        return [event("response.output_item.added", output_index=0, item={
                    "type": "message", "id": item_id, "status": "in_progress", "role": "assistant", "content": []}),
                event("response.content_part.added", **at, part={"type": "output_text", "text": "", "annotations": []})]

    yield event("response.created", response=shell)
    yield event("response.in_progress", response=shell)
    sent = 0
    async for t in texts:
        if t is None:
            yield WAITING
            continue
        if not sent:
            for e in open_message(live_id):
                yield e
        yield event("response.output_text.delta", item_id=live_id, output_index=0, content_index=0, delta=t, logprobs=[])
        sent += len(t)
    full = await finish()
    # The finished answer was built separately; the ids the client has already seen win.
    full["id"], full["created_at"] = shell["id"], shell["created_at"]
    for i, item in enumerate(full["output"]):
        if item["type"] == "message":
            item["id"] = live_id
            at = {"item_id": live_id, "output_index": i, "content_index": 0}
            part = item["content"][0]
            if not sent:
                for e in open_message(live_id):
                    yield e
            if part["text"][sent:]:
                yield event("response.output_text.delta", **at, delta=part["text"][sent:], logprobs=[])
            yield event("response.output_text.done", **at, text=part["text"], logprobs=[])
            yield event("response.content_part.done", **at, part=part)
        else:
            at = {"item_id": item["id"], "output_index": i}
            yield event("response.output_item.added", output_index=i, item={**item, "arguments": "", "status": "in_progress"})
            yield event("response.function_call_arguments.delta", **at, delta=item["arguments"])
            yield event("response.function_call_arguments.done", **at, name=item["name"], arguments=item["arguments"])
        yield event("response.output_item.done", output_index=i, item=item)
    yield event("response.incomplete" if full["status"] == "incomplete" else "response.completed", response=full)


BUILD = {"openai": openai_response, "anthropic": anthropic_response, "responses": responses_response}
EVENTS = {"openai": openai_events, "anthropic": anthropic_events, "responses": responses_events}

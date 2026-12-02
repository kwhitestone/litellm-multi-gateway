"""A slow HTTP byte stream. Test gates observe ASGI delivery before releasing upstream."""

import asyncio
import json

import httpx

USAGE = {
    "input_tokens": 11,
    "output_tokens": 7,
    "total_tokens": 18,
    "input_tokens_details": {"cached_tokens": 4},
    "output_tokens_details": {"reasoning_tokens": 2},
}
FUNCTION = {
    "type": "function",
    "name": "read_clock",
    "description": "Read fixture time",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    "strict": True,
}
CALL = {
    "type": "function_call",
    "id": "fc_fixture",
    "call_id": "call_clock",
    "name": "read_clock",
    "arguments": "{}",
    "status": "completed",
}


class Body(httpx.AsyncByteStream):
    def __init__(self, request, lease):
        assert lease is not None and lease.snapshot is not None
        self.lease = lease
        self.request = request
        self.reading = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()

    async def __aiter__(self):
        assert self.lease.snapshot is None
        if any(tool.get('type') == 'web_search' for tool in self.request.get('tools', [])):
            from web_search import frames
            async for frame in frames(self.request):
                yield frame
            return
        items = self.request["input"]

        def text_of(content):
            if isinstance(content, str):
                return content
            if (isinstance(content, list) and len(content) == 1
                    and isinstance(content[0], dict) and content[0].get("type") == "input_text"):
                return content[0].get("text", "")
            return ""

        mode = (
            next((text_of(i.get("content")) for i in items if i.get("role") == "user"), "")
            if isinstance(items, list)
            else items
        )
        self.reading.set()
        if mode == "cancel_initial":
            await self.release.wait()
        history = items if isinstance(items, list) else []
        results = [i for i in history if i.get("type") == "function_call_output"]
        wants_call = self.request.get("tools") and not results
        text = "ok"
        call = CALL
        namespaces = [t for t in self.request.get("tools", []) if t["type"] == "namespace"]
        cli = bool(namespaces)
        if cli:
            print("RECEIPT " + json.dumps({"tools": [(t.get("name"), [m["name"] for m in t.get("tools", [])]) for t in self.request["tools"]]}), flush=True)
        if cli:
            call = dict(CALL, name="get_goal")
        if cli and results:
            text = "goal-received"
        elif results:
            assert CALL in history and results[-1]["call_id"] == CALL["call_id"]
            text = results[-1]["output"]
        msg = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        item = call if wants_call else msg
        active = {
            "id": "resp_fixture",
            "object": "response",
            "created_at": 123,
            "status": "in_progress",
            "model": self.request["model"],
            "output": [],
            "metadata": {"probe": "fixture"},
        }
        final = dict(active, status="completed", output=[item], usage=USAGE)
        events = [
            ("response.created", {"response": active}),
            (
                "response.output_item.added",
                {
                    "output_index": 0,
                    "item": dict(
                        item, status="in_progress", **({"arguments": ""} if wants_call else {"content": []})
                    ),
                },
            ),
        ]
        if wants_call:
            events += [
                (
                    "response.function_call_arguments.delta",
                    {"item_id": call["id"], "output_index": 0, "delta": call["arguments"]},
                ),
                (
                    "response.function_call_arguments.done",
                    {"item_id": call["id"], "output_index": 0, "arguments": call["arguments"], "name": call["name"]},
                ),
            ]
        else:
            events.append(
                (
                    "response.output_text.delta",
                    {"item_id": msg["id"], "output_index": 0, "content_index": 0, "delta": text},
                )
            )
        events.append(("response.output_item.done", {"output_index": 0, "item": item}))
        if mode == "sparse":
            final["output"] = []
        terminal = "response.completed"
        if mode == "incomplete":
            final.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
            terminal = "response.incomplete"
        if mode == "failed":
            final.update(
                status="failed", error={"code": "server_error", "message": "private-fixture-diagnostic"}
            )
            terminal = "response.failed"
        events.append((terminal, {"response": final}))
        for i, (kind, fields) in enumerate(events):
            if i == 1:
                if mode == "cancel":
                    await self.release.wait()
                if mode in ("overload", "bad_retry"):
                    retry = "308" if mode == "overload" else "9999999999"
                    error = {"type": "service_unavailable_error", "code": "server_is_overloaded",
                             "message": "private-fixture-diagnostic", "headers": {"retry-after": retry,
                             "Authorization": "private-fixture-diagnostic"}}
                    for frame in (dict(type="error", error=error), dict(type="response.failed",
                                  response=dict(active, status="failed", error=error, usage=USAGE))):
                        yield ("data: " + json.dumps(frame) + "\n\n").encode()
                    return
                if mode == "encoding":
                    raise httpx.DecodingError("private-fixture-diagnostic")
                if mode == "malformed":
                    yield b'data: {"private-fixture-diagnostic"\n\n'
                    return
                if mode == "conflict":
                    response = dict(active, status="completed", metadata={"reason": "private-fixture-diagnostic"})
                    yield ("event: response.failed\ndata: " + json.dumps(dict(type="response.completed",
                            response=response)) + "\n\n").encode()
                    return
                if mode == "untyped":
                    yield b'data: {"error":{"message":"private-fixture-diagnostic"}}\n\n'
                    return
                if mode == "eof":
                    return
                if mode == "reset":
                    raise httpx.ReadError("private-fixture-diagnostic")
            frame = f"event: {kind}\ndata: " + json.dumps(dict(fields, type=kind, sequence_number=i)) + "\n\n"
            yield frame.encode()
        if mode == "hold_after_terminal":
            await self.release.wait()

    async def aclose(self):
        self.closed.set()

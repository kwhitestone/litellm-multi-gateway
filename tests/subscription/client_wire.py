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
        assert lease is not None and lease.store is not None
        self.lease = lease
        self.request = request
        self.reading = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()

    async def __aiter__(self):
        assert self.lease.store is None
        items = self.request["input"]
        mode = (
            next((i.get("content") for i in items if i.get("role") == "user"), "")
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
        if results:
            assert CALL in history and results[-1]["call_id"] == CALL["call_id"]
            text = results[-1]["output"]
        msg = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        item = CALL if wants_call else msg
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
                    {"item_id": CALL["id"], "output_index": 0, "delta": "{}"},
                ),
                (
                    "response.function_call_arguments.done",
                    {"item_id": CALL["id"], "output_index": 0, "arguments": "{}", "name": CALL["name"]},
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

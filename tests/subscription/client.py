"""Exercise the actual SDK and ASGI app against an HTTP-only fixture upstream."""

import asyncio
import json
import logging
from unittest.mock import patch

import litellm
from openai import APIError, APIStatusError, AsyncOpenAI

from client_wire import CALL, FUNCTION, USAGE


async def consume(sdk, **request):
    try:
        stream = await sdk.responses.create(**request, stream=True)
    except APIStatusError as exc:
        raise AssertionError(f"SDK stream HTTP {exc.status_code}") from None
    async with stream:
        return [event async for event in stream]


def verify_terminal(events, model):
    assert events[0].type == "response.created" and events[-1].type == "response.completed"
    assert [e.sequence_number for e in events] == list(range(len(events)))
    result = events[-1].response
    from litellm.responses.utils import ResponsesAPIRequestUtils

    decoded = ResponsesAPIRequestUtils._decode_responses_api_response_id(result.id)
    assert result.id == events[0].response.id and decoded["response_id"] == "resp_fixture"
    assert result.model == model and result.created_at == 123 and result.metadata == {"probe": "fixture"}
    assert result.usage.model_dump(exclude_none=True) == USAGE
    return result


async def disconnect(app, key, model, bodies, mode, ready=None, cancel_now=None):
    from litellm.proxy import proxy_server as proxy

    data = json.dumps({"input": mode, "stream": True, "model": model}).encode()
    req = app.build_request(
        "POST",
        "/v1/responses",
        content=data,
        headers={"content-type": "application/json", "authorization": "Bearer " + key},
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": req.url.path,
        "raw_path": req.url.raw_path,
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": req.headers.raw,
        "client": ("127.0.0.1", 1),
        "server": ("fixture", 80),
    }
    scope["headers"] = [(k.lower(), v) for k, v in scope["headers"]]
    inbox = asyncio.Queue()
    inbox.put_nowait({"type": "http.request", "body": data, "more_body": False})
    first = asyncio.Event()
    frames = []

    async def send(event):
        if event["type"] == "http.response.body":
            frames.append(event["body"])
            if b"response.created" in event["body"]:
                first.set()

    start = len(bodies)
    async with asyncio.timeout(15):
        task = asyncio.create_task(proxy.app(scope, inbox.get, send))
        try:
            if mode == "cancel_initial":
                while len(bodies) == start:
                    await asyncio.sleep(0.01)
                await bodies[-1].reading.wait()
                assert not first.is_set()
            else:
                await first.wait()
            upstream = bodies[-1]
            if ready is not None:
                ready.set()
                await cancel_now.wait()
            assert not upstream.release.is_set()
            inbox.put_nowait({"type": "http.disconnect"})
            await task
            assert upstream.closed.is_set() and b"response.completed" not in b"".join(frames)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def check(app, keys, model, bodies, attempts, stages):
    sdks = {
        k: AsyncOpenAI(base_url="http://fixture/v1", http_client=app, api_key=key, max_retries=0)
        for k, key in keys.items()
        if k in ("lbw-key", "djq-key", "wyl-key", "wide", "master")
    }
    sdk = sdks["lbw-key"]
    if not stages or "stream" in stages:
        events = await consume(sdk, model=model, input="hello")
        result = verify_terminal(events, bodies[-1].request["model"])
        assert (
            [e.delta for e in events if e.type == "response.output_text.delta"]
            == [result.output_text]
            == ["ok"]
        )
        assert bodies[-1].closed.is_set()
        for mode, code in (("eof", "upstream_premature_eof"), ("reset", "upstream_read_error"),
                           ("encoding", "upstream_decode_error"), ("conflict", "upstream_decode_error"), ("malformed", "upstream_decode_error"), ("untyped", "upstream_decode_error"),
                           ("overload", "server_is_overloaded"), ("bad_retry", "server_is_overloaded")):
            before = len(attempts)
            with patch.object(logging.getLogger("uvicorn.error"), "info") as logs:
                wire = await app.post("/v1/responses", headers={"Authorization": "Bearer " + keys["lbw-key"],
                                      "X-Request-ID": "private-fixture-diagnostic", "X-Kong-Request-ID": "spoof"},
                                      json={"model": model, "input": mode, "stream": True})
            rows = [json.loads(c.args[1]) for c in logs.call_args_list if c.args[0] == "subscription_terminal %s"]
            assert len(rows) == 1 and "private-fixture-diagnostic" not in str(rows)
            receipt = rows[0]
            assert receipt["request_id"] == wire.headers["x-request-id"] and "x-kong-request-id" not in wire.headers
            assert receipt["upstream_request_id"] == "req-0123456789abcdef0123456789abcdef"
            assert receipt["status"] == "failed" and receipt["error_code"] == code and receipt["downstream_finished"]
            assert receipt["retry_after"] == ("308" if mode == "overload" else None)
            assert wire.status_code == 200 and "private-fixture-diagnostic" not in wire.text
            frames = [json.loads(line[6:]) for line in wire.text.splitlines()
                      if line.startswith("data: ") and line[6:] != "[DONE]"]
            assert [f.get("type") for f in frames] == ["response.created", "error", "response.failed"], mode
            error, terminal = frames[-2:]
            assert error["code"] == terminal["response"]["error"]["code"] == code
            assert terminal["response"]["status"] == "failed" and error["sequence_number"] < terminal["sequence_number"]
            assert terminal["response"]["id"] == frames[0]["response"]["id"]
            assert wire.headers["x-request-id"] and attempts[before:] == ["private"] and bodies[-1].closed.is_set()
            if mode == "overload":
                assert terminal["response"]["error"]["headers"] == {"retry-after": "308"}
                assert terminal["response"]["error"]["type"] == "service_unavailable_error"
                assert terminal["response"]["usage"]["total_tokens"] == 18
            elif mode == "bad_retry":
                assert "retry-after" not in wire.text
            else:
                assert terminal["response"].get("usage") is None
        for mode in ("rate_http", "rate_http_missing", "rate_http_invalid", "busy_http"):
            before = len(attempts)
            rate = await app.post("/v1/responses", headers={"Authorization": "Bearer " + keys["lbw-key"]},
                                  json={"model": model, "input": mode, "stream": True})
            assert rate.status_code == (503 if mode == "busy_http" else 429)
            assert rate.headers.get("retry-after") == ("12" if mode == "rate_http" else None)
            assert "private-fixture-diagnostic" not in rate.text and attempts[before:] == ["private"]
        events = await consume(sdk, model=model, input="incomplete")
        assert (
            events[-1].type == "response.incomplete"
            and events[-1].response.incomplete_details.reason == "max_output_tokens"
        )
        for mode in ("cancel", "cancel_initial"):
            with patch.object(logging.getLogger("uvicorn.error"), "info") as logs:
                await disconnect(app, keys["lbw-key"], model, bodies, mode)
            rows = [json.loads(c.args[1]) for c in logs.call_args_list if c.args[0] == "subscription_terminal %s"]
            assert len(rows) == 1 and rows[0]["status"] == "cancelled"
            assert rows[0]["cancel_source"] == "client_disconnect"
        async with asyncio.timeout(10):
            events = await consume(sdk, model=model, input="hold_after_terminal")
        assert events[-1].type == "response.completed" and bodies[-1].closed.is_set()
        print("CHECK incremental_sse_usage_errors_disconnect", flush=True)
    if not stages or "fields" in stages:
        sparse = await consume(sdk, model=model, input="sparse")
        assert verify_terminal(sparse, bodies[-1].request["model"]).output_text == "ok", (
            "missing streamed output"
        )
        sparse_final = await sdk.responses.create(model=model, input="sparse")
        assert sparse_final.output_text == "ok" and sparse_final.usage.total_tokens == 18
        events = await consume(sdk, model=model, input="failed")
        assert events[-1].type == "response.failed" and events[-1].response.status == "failed"
        assert events[-1].response.usage.total_tokens == 18
        assert "private-fixture-diagnostic" not in events[-1].model_dump_json()
        print("CHECK sparse_terminal_and_failed_usage", flush=True)
    if not stages or "tools" in stages:
        for label, clock in zip(("lbw-key", "djq-key", "wyl-key"), ("12:30", "14:05", "22:18"), strict=True):
            data = {
                "model": model,
                "tools": [FUNCTION],
                "tool_choice": "auto",
                "store": False,
                "instructions": "fixture",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "clock?"}]}
                ],
            }
            events = await consume(sdks[label], **data)
            first = verify_terminal(events, bodies[-1].request["model"])
            assert [e.delta for e in events if e.type == "response.function_call_arguments.delta"] == ["{}"]
            assert [e.arguments for e in events if e.type == "response.function_call_arguments.done"] == [
                "{}"
            ]
            call = first.output[0].model_dump(exclude_none=True)
            assert (
                call == CALL
                and bodies[-1].request["tools"] == [FUNCTION]
                and bodies[-1].request["tool_choice"] == "auto"
            )
            data["input"] += [
                call,
                {"type": "function_call_output", "call_id": call["call_id"], "output": clock},
            ]
            final = await sdks[label].responses.create(**data)
            assert bodies[-1].request["input"][-2:] == data["input"][-2:]
            assert final.output_text == clock and final.usage.model_dump(exclude_none=True) == USAGE
        print("CHECK sdk_function_arguments_replay_usage", flush=True)
    if not stages or "acl" in stages:
        before = len(attempts)
        for who in ("wide", "master"):
            try:
                await sdks[who].responses.create(model=model, input="hello", tools=[FUNCTION], stream=True)
            except APIStatusError as exc:
                assert exc.status_code == 403
            else:
                raise AssertionError(f"{who} accepted")
        assert len(attempts) == before
        print("CHECK three_only", flush=True)

    if not stages or "options" in stages:
        data = {
            "model": model,
            "input": "hello",
            "parallel_tool_calls": False,
            "reasoning": {"effort": "medium", "summary": "auto"},
            "text": {"verbosity": "low"},
            "include": ["reasoning.encrypted_content"],
        }
        await consume(sdk, **data)
        body = bodies[-1].request
        assert all(body.get(k) == data[k] for k in ("parallel_tool_calls", "reasoning", "text", "include"))
        print("CHECK bounded_codex_options", flush=True)
    if not stages or "hints" in stages:
        active = await consume(
            sdk,
            model=model,
            input="hello",
            store=False,
            prompt_cache_key="fixture-conversation",
            extra_body={"client_metadata": {"x-codex-turn-metadata": "fixture-turn"}},
        )
        assert active[-1].response.output_text == "ok"
        assert not {"prompt_cache_key", "client_metadata"}.intersection(bodies[-1].request)
        print("CHECK stateless_client_hints", flush=True)
    if not stages or "chat" in stages:
        try:
            result = await sdk.chat.completions.create(
                model=model, messages=[{"role": "user", "content": "hello"}]
            )
        except APIStatusError as exc:
            raise AssertionError(f"SDK chat HTTP {exc.status_code}") from None
        assert result.choices[0].message.content == "ok" and result.usage.total_tokens == 18
        assert attempts[-1] == "private" and bodies[-1].request["store"] is False
        for options in (
            {"stream": True},
            {"tools": [{"type": "function", "function": {"name": "read_clock"}}]},
        ):
            try:
                await sdk.chat.completions.create(
                    model=model, messages=[{"role": "user", "content": "hello"}], **options
                )
            except APIStatusError as exc:
                assert exc.status_code == 400
            else:
                raise AssertionError("unsupported Chat option accepted")
        print("CHECK bounded_native_chat", flush=True)
    if not stages or "cache" in stages:
        from litellm.caching.caching import Cache

        cache = Cache(type="local", supported_call_types=["aresponses", "responses", "acompletion"])
        for name in (model, "chatgpt/gpt-fixture-a"):
            cache.add_cache({"text": "seed"}, model=name, input="hello", stream=True)
            assert cache.get_cache(model=name, input="hello", stream=True) == {"text": "seed"}
        start = len(attempts)
        with (
            patch.object(litellm, "cache", cache),
            patch.object(cache, "async_get_cache", wraps=cache.async_get_cache) as ar,
            patch.object(cache, "get_cache", wraps=cache.get_cache) as sr,
            patch.object(cache, "async_add_cache", wraps=cache.async_add_cache) as aw,
            patch.object(cache, "add_cache", wraps=cache.add_cache) as sw,
        ):
            events = await asyncio.gather(
                *(consume(sdks[k], model=model, input="hello") for k in ("lbw-key", "djq-key", "wyl-key") * 4)
            )
            assert all(es[-1].response.output_text == "ok" for es in events)
            response = await app.post(
                "/v1/responses",
                json={"model": model, "input": "hello", "stream": True},
                headers={"authorization": "Bearer " + keys["wide"]},
            )
            await asyncio.sleep(0)
            assert response.status_code == 403 and attempts[start:] == ["private"] * 12
            assert not any(m.call_count for m in (ar, sr, aw, sw))
        second = "codex_subscription-gpt-fixture-b"
        await consume(sdk, model=second, input="hello")
        assert bodies[-1].request["model"] == "gpt-fixture-b"
        start = len(attempts)
        for options in (
            {"model": "codex_subscription-gpt-unverified"},
            {"tools": [{"type": "web_search", "unknown_option": True}]},
            {"tools": [{"type": "mcp", "server_label": "fixture"}]},
            {"store": True},
            {"previous_response_id": "resp_fixture"},
            {"input": [{"type": "item_reference", "id": "fixture"}]},
            {"stream": "true"},
            {"fallbacks": [second]},
        ):
            req = {"model": model, "input": "hello", "stream": True, **options}
            response = await app.post(
                "/v1/responses", json=req, headers={"authorization": "Bearer " + keys["lbw-key"]}
            )
            assert response.status_code in (400, 403)
        assert attempts[start:] == []
        print("CHECK twelve_streams_zero_cache_reads_writes_two_models", flush=True)

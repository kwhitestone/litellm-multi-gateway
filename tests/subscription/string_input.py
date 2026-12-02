"""String Responses input normalization and upstream 4xx error mapping on the real ASGI app."""

import json
import logging
from unittest.mock import patch

import litellm
import httpx

PRIVATE = "private-fixture-diagnostic"


async def check(app, keys, model, bodies, attempts):
    key = keys["lbw-key"]
    start = len(attempts)

    # 1. A plain string input must leave the gateway as one user message item.
    wire = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                          json={"model": model, "input": "hello", "stream": True})
    assert wire.status_code == 200, wire.status_code
    sent = bodies[-1].request
    assert sent["input"] == [{"type": "message", "role": "user",
                              "content": [{"type": "input_text", "text": "hello"}]}], sent["input"]
    assert attempts[start:] == ["private"]
    frames = [json.loads(line[6:]) for line in wire.text.splitlines()
              if line.startswith("data: ") and line[6:] != "[DONE]"]
    assert [f.get("type") for f in frames][0] == "response.created"
    assert frames[-1]["type"] == "response.completed" and frames[-1]["response"]["output"][0][
        "content"][0]["text"] == "ok"
    print("CHECK string_input_wire_shape", flush=True)

    # 2. Non-streaming string input takes the same normalized shape.
    final = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                           json={"model": model, "input": "hello"})
    assert final.status_code == 200, final.status_code
    assert bodies[-1].request["input"] == [{"type": "message", "role": "user",
                                            "content": [{"type": "input_text", "text": "hello"}]}]
    print("CHECK string_input_non_stream", flush=True)

    # 3. An upstream 400 keeps its status and whitelisted detail instead of becoming 502.
    with patch.object(logging.getLogger("uvicorn.error"), "info") as logs:
        bad = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                             json={"model": model, "input": "bad_request_http", "stream": True})
    assert bad.status_code == 400, bad.status_code
    payload = bad.json()["error"]
    assert payload["code"] == "invalid_request_error" and payload["type"] == "invalid_request_error"
    assert payload["detail"] == "Input must be a list"
    assert payload["origin"] == "upstream" and payload["request_id"] == bad.headers["x-request-id"]
    assert PRIVATE not in bad.text and PRIVATE not in json.dumps(payload)
    rows = [json.loads(c.args[1]) for c in logs.call_args_list if c.args[0] == "subscription_terminal %s"]
    assert len(rows) == 1 and rows[0]["status"] == "failed" and rows[0]["error_code"] == "invalid_request_error"
    assert rows[0]["upstream_request_id"] == "req-0123456789abcdef0123456789abcdef"
    assert rows[0]["request_id"] == bad.headers["x-request-id"]
    print("CHECK upstream_400_detail_mapping", flush=True)

    # 4. A 400 with a non-JSON or oversized detail keeps the status but drops the detail.
    plain = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                           json={"model": model, "input": "bad_request_text", "stream": True})
    assert plain.status_code == 400 and "detail" not in plain.json()["error"]
    noisy = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                           json={"model": model, "input": "bad_request_noisy", "stream": True})
    assert noisy.status_code == 400 and "detail" not in noisy.json()["error"]
    assert PRIVATE not in noisy.text
    print("CHECK upstream_400_detail_guardrails", flush=True)

    # 4c. An error envelope carrying a detail is filtered by the same whitelist:
    #     a 429 keeps its pinned code with no detail; 4xx keeps the status but
    #     drops oversized or structured detail values.
    rate = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                          json={"model": model, "input": "rate_envelope_detail", "stream": True})
    assert rate.status_code == 429, rate.status_code
    rate_payload = rate.json()["error"]
    assert rate_payload["code"] == "rate_limit_exceeded" and "detail" not in rate_payload
    assert PRIVATE not in rate.text
    envelope_noisy = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                    json={"model": model, "input": "envelope_noisy_detail", "stream": True})
    assert envelope_noisy.status_code == 400 and "detail" not in envelope_noisy.json()["error"]
    assert PRIVATE not in envelope_noisy.text
    envelope_struct = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                     json={"model": model, "input": "envelope_structured_detail", "stream": True})
    assert envelope_struct.status_code == 400 and "detail" not in envelope_struct.json()["error"]
    assert PRIVATE not in envelope_struct.text
    print("CHECK upstream_envelope_detail_guardrails", flush=True)

    # 4d. Error identities never cross status classes: a 429/503 body cannot
    #     relabel the pinned rate/overload code, and a 4xx body cannot borrow
    #     the rate/overload identity or open the shared overload gate.
    mislabeled = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                json={"model": model, "input": "rate_envelope_client_code", "stream": True})
    assert mislabeled.status_code == 429, mislabeled.status_code
    assert mislabeled.json()["error"]["code"] == "rate_limit_exceeded"
    assert mislabeled.json()["error"]["type"] == "rate_limit_error"
    mislabeled_busy = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                     json={"model": model, "input": "busy_envelope_client_code", "stream": True})
    assert mislabeled_busy.status_code == 503, mislabeled_busy.status_code
    busy_payload = mislabeled_busy.json()["error"]
    # The overload code is only granted to a 503 whose body actually carries it.
    assert busy_payload["code"] == "server_error", busy_payload
    assert busy_payload["type"] == "service_unavailable_error"
    assert PRIVATE not in mislabeled_busy.text
    borrowed = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                              json={"model": model, "input": "client_envelope_rate_code", "stream": True})
    assert borrowed.status_code == 400, borrowed.status_code
    assert borrowed.json()["error"]["code"] == "server_error"
    assert borrowed.json()["error"].get("type") is None
    gate = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                          json={"model": model, "input": "client_envelope_overload_gate", "stream": True})
    assert gate.status_code == 400, gate.status_code
    assert gate.json()["error"]["code"] == "server_error", gate.json()["error"]
    probe = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                           json={"model": model, "input": "hello", "stream": True})
    assert probe.status_code == 200, (probe.status_code, probe.text[:200])
    print("CHECK upstream_error_identity_classes", flush=True)

    # 4b. A 422-shaped client error keeps its status too.
    unprocessable = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                   json={"model": model, "input": "unprocessable_http", "stream": True})
    assert unprocessable.status_code == 422, unprocessable.status_code
    assert unprocessable.json()["error"]["code"] == "invalid_request_error"
    print("CHECK upstream_422_status", flush=True)

    # 5. Upstream 5xx bodies never cross; the sanitized 502 stays.
    for mode, status in (("server_error_http", 500), ("bad_gateway_http", 502)):
        with patch.object(logging.getLogger("uvicorn.error"), "info") as logs:
            failure = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                     json={"model": model, "input": mode, "stream": True})
        assert failure.status_code == 502, (mode, failure.status_code)
        assert failure.json()["error"]["code"] == "server_error"
        assert PRIVATE not in failure.text
        rows = [json.loads(c.args[1]) for c in logs.call_args_list if c.args[0] == "subscription_terminal %s"]
        assert len(rows) == 1 and rows[0]["error_code"] == "server_error"
    print("CHECK upstream_5xx_still_sanitized", flush=True)

    # 6. Spend rows correlate with the gateway request ID for the 400 case too.
    from litellm.proxy import proxy_server as proxy
    from litellm.proxy.hooks.proxy_track_cost_callback import _ProxyDBLogger
    from litellm.proxy.spend_tracking.spend_tracking_utils import get_logging_payload
    spend_rows = []

    async def capture(**call):
        spend_rows.append(get_logging_payload(call["kwargs"], call["completion_response"],
                                              call["start_time"], call["end_time"]))

    logger = _ProxyDBLogger()
    litellm.callbacks.append(logger)
    try:
        with patch.object(proxy.proxy_logging_obj.db_spend_update_writer, "update_database", capture):
            audited = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                     json={"model": model, "input": "bad_request_http", "stream": True})
        assert audited.status_code == 400
        matching = [r for r in spend_rows if r["request_id"] == audited.headers["x-request-id"]]
        assert len(matching) == 1, [r["request_id"] for r in spend_rows]
        metadata = matching[0]["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert metadata["error_information"]["error_code"] == "invalid_request_error"
        assert PRIVATE not in json.dumps(matching, default=str)
    finally:
        litellm.callbacks.remove(logger)
    print("CHECK upstream_400_spend_audit", flush=True)

    # 7. Tool round-trips starting from a string input keep replaying list items.
    from client_wire import CALL, FUNCTION

    data = {"model": model, "tools": [FUNCTION], "tool_choice": "auto", "store": False,
            "instructions": "fixture", "input": "clock?"}
    first = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                           json={**data, "stream": True})
    assert first.status_code == 200
    assert bodies[-1].request["tools"] == [FUNCTION]
    call = None
    for line in first.text.splitlines():
        if line.startswith("data: ") and line[6:] != "[DONE]":
            frame = json.loads(line[6:])
            if frame.get("type") == "response.output_item.done" and frame["item"]["type"] == "function_call":
                call = frame["item"]
    assert call == CALL, call
    data["input"] = [call, {"type": "function_call_output", "call_id": call["call_id"], "output": "12:30"}]
    second = await app.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                            json={**data, "stream": True})
    assert second.status_code == 200
    assert bodies[-1].request["input"] == data["input"]
    assert "12:30" in second.text
    print("CHECK string_input_tools_replay", flush=True)

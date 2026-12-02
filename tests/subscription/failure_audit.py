"""Observe native failure dispatch, standard logging, spend payload and client separately."""
import asyncio
import json
import logging
from unittest.mock import patch

from litellm.proxy import proxy_server as proxy

import litellm
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy.spend_tracking.spend_tracking_utils import get_logging_payload
from openai import AsyncOpenAI

from client import consume


async def check(app, key, model, markers):
    diagnostic = "private-fixture-diagnostic"
    markers = [*markers, diagnostic]
    hits = dict(client=0, callback=0, standard=0, audit=0, python=0)
    observations = []

    def scan(surface, value):
        hits[surface] += sum(m in str(value) for m in markers)

    class Handler(logging.Handler):
        def emit(self, record):
            scan("python", self.format(record))

    class Observer(CustomLogger):
        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            standard = kwargs["standard_logging_object"]
            payload = get_logging_payload(kwargs, response_obj, start_time, end_time)
            scan("callback", kwargs)
            scan("callback", response_obj)
            scan("standard", standard)
            scan("audit", payload)
            observations.append((payload, standard))

    observer = Observer()
    litellm._async_failure_callback.append(observer)
    litellm.callbacks.append(observer)
    handler = Handler()
    logging.getLogger().addHandler(handler)
    logging.disable(logging.NOTSET)
    sdk = AsyncOpenAI(base_url="http://fixture/v1", http_client=app, api_key=key, max_retries=0)
    spend_rows = []
    async def capture_write(**call):
        # Use the exact native spend-row builder on the DB writer's arguments.
        row = get_logging_payload(call["kwargs"], call["completion_response"], call["start_time"], call["end_time"])
        scan("audit", row)
        spend_rows.append(row)

    with patch.object(proxy.proxy_logging_obj.db_spend_update_writer, "update_database", capture_write):
        frames = await consume(sdk, model=model, input="overload")
    scan("client", [f.model_dump() for f in frames])
    assert frames[-1].response.status == "failed" and frames[-1].response.usage.total_tokens == 18
    async with asyncio.timeout(3):
        while not observations:
            await asyncio.sleep(0.02)
    payload, standard = observations[0]
    from hashlib import sha256
    identity = payload["api_key"] == sha256(key.encode()).hexdigest()
    receipt = dict(callbacks=len(observations), hits=hits, tokens=payload["total_tokens"],
                   identity=identity, status=standard["status"], correlated=bool(payload["request_id"]))
    print("RECEIPT " + json.dumps(receipt), flush=True)
    assert len(observations) == 1 and not any(hits.values())
    assert identity and standard["status"] == "failure" and payload["total_tokens"] == 18 and payload["request_id"]

    assert len(spend_rows) == 1
    metadata = spend_rows[0]["metadata"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    assert metadata["error_information"]["error_code"] == "server_is_overloaded"

"""Private Responses transport. Sanitize errors before LiteLLM sees bytes or exceptions."""
import json

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai._streaming import SSEDecoder

from . import subscription_proxy

ERROR = {"code": "server_error", "message": "subscription upstream failed"}


class OwnerStream(httpx.AsyncByteStream):
    def __init__(self, upstream):
        self.upstream = upstream

    async def __aiter__(self):
        try:
            async for event in SSEDecoder().aiter_bytes(self.upstream.aiter_bytes()):
                if not event.data:
                    continue
                if event.data == "[DONE]":
                    yield b"data: [DONE]\n\n"
                    return
                frame = json.loads(event.data)
                if frame.get("type") == "response.failed":
                    response = frame["response"]
                    frame = {
                        "type": "response.failed",
                        "sequence_number": frame.get("sequence_number", 0),
                        "response": {key: response[key] for key in
                                     ("id", "object", "created_at", "model", "usage") if key in response},
                    }
                    frame["response"].update(status="failed", error=ERROR, output=[])
                elif frame.get("type") == "error" or event.event == "error":
                    frame = dict(type="error", sequence_number=frame.get("sequence_number", 0),
                                 error=ERROR, **ERROR)
                yield b"data: " + json.dumps(frame, separators=(",", ":")).encode() + b"\n\n"
        except Exception:
            raise httpx.ReadError("subscription upstream interrupted") from None

    async def aclose(self):
        await self.upstream.aclose()


class OwnerHTTP(AsyncHTTPHandler):
    def create_client(self, timeout, event_hooks, ssl_verify=None, shared_session=None):
        # chatgpt.com inference only; also used when the handler heals a closed client.
        if subscription_proxy.url() is None:
            return super().create_client(timeout, event_hooks, ssl_verify, shared_session)
        return subscription_proxy.client(httpx.AsyncClient, timeout)

    async def post(self, url, *, headers, timeout, stream, json):
        from .subscription_owner import ScopedAuth

        auth = ScopedAuth()
        wire_headers = {**headers, "Authorization": "Bearer " + auth.get_access_token(),
                        "ChatGPT-Account-Id": auth.get_account_id()}
        request = self.client.build_request("POST", url, headers=wire_headers, timeout=timeout, json=json)
        try:
            response = await self.client.send(request, stream=True, follow_redirects=False)
        except Exception:
            raise httpx.ConnectError("subscription upstream unavailable") from None
        safe_request = httpx.Request("POST", url)
        if not response.is_success:
            await response.aclose()
            safe = httpx.Response(response.status_code, request=safe_request, json={"error": ERROR})
            safe.raise_for_status()
        return httpx.Response(200, request=safe_request, headers={"content-type": "text/event-stream"},
                              stream=OwnerStream(response))

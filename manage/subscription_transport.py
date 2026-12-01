"""Private Responses transport. Only sanitized failures reach the native iterator."""
import asyncio
import json
import re
import time

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai._streaming import SSEDecoder

from . import subscription_proxy

ERROR = {"code": "server_error", "message": "subscription upstream failed"}
LOCAL_MESSAGES = {
    "upstream_premature_eof": "Subscription upstream ended before its terminal event.",
    "upstream_read_error": "The gateway could not read the subscription upstream stream.",
    "upstream_cancelled": "The subscription upstream cancelled this response.",
    "upstream_decode_error": "The gateway received an invalid subscription stream event.",
    "server_is_overloaded": "The subscription upstream is at capacity.",
}
CODES = {"server_is_overloaded", "rate_limit_exceeded", "server_error", "context_length_exceeded"}
TYPES = {"service_unavailable_error", "rate_limit_error", "server_error", "invalid_request_error"}
REQUEST_ID = re.compile(r"(?:req[-_])?(?:[A-Fa-f0-9]{32}|[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12})")


def retry_seconds(value):
    if type(value) is int:
        return value if 0 <= value <= 86400 else None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}", value):
        return None
    value = int(value)
    return value if value <= 86400 else None


def safe_error(raw, previous=None):
    error = dict(previous or ERROR)
    if not isinstance(raw, dict):
        return error
    for field, allowed in (("code", CODES), ("type", TYPES)):
        value = raw.get(field)
        if isinstance(value, str) and value in allowed and (value != "server_error" or field not in error):
            error[field] = value
    headers = raw.get("headers")
    delay = retry_seconds(headers.get("retry-after")) if isinstance(headers, dict) else None
    if delay is not None:
        error["headers"] = {"retry-after": str(delay)}
    return error


def failed_usage(raw):
    if not isinstance(raw, dict):
        return None

    def count(v):
        return type(v) is int and 0 <= v < 2**63

    totals = ("input_tokens", "output_tokens", "total_tokens")
    if not all(count(raw.get(k)) for k in totals):
        return None
    usage = {k: raw[k] for k in totals}
    for name, fields in (("input_tokens_details", ("cached_tokens",)),
                         ("output_tokens_details", ("reasoning_tokens",))):
        detail = raw.get(name)
        if isinstance(detail, dict):
            usage[name] = {k: detail[k] for k in fields if count(detail.get(k))}
    return usage


class OwnerStream(httpx.AsyncByteStream):
    def __init__(self, upstream, grant):
        self.upstream = upstream
        self.grant = grant
        self.response_id = "resp_" + grant.request_id.replace("-", "")
        self.created_at = int(time.time())
        self.sequence = -1

    def failure_frame(self, error, usage=None):
        error = dict(error, message=LOCAL_MESSAGES.get(error["code"], ERROR["message"]))
        delay = retry_seconds(self.upstream.headers.get("retry-after"))
        if delay is not None and "headers" not in error:
            error["headers"] = {"retry-after": str(delay)}
        if "headers" in error:
            error["message"] += " Retry after " + error["headers"]["retry-after"] + " seconds."
        self.grant.error = error
        response = dict(id=self.response_id, object="response", created_at=self.created_at,
                        model=self.grant.model, status="failed", error=error, output=[])
        if usage is not None:
            response["usage"] = usage
        return dict(type="response.failed", sequence_number=self.sequence + 2, response=response)

    async def __aiter__(self):
        events = SSEDecoder().aiter_bytes(self.upstream.aiter_bytes())
        error = None
        usage = None
        deadline = None
        try:
            while True:
                # Give an upstream error's companion terminal a bounded chance to supply usage.
                async with asyncio.timeout_at(deadline):
                    event = await anext(events)
                if not event.data:
                    continue
                if event.data == "[DONE]":
                    break
                frame = json.loads(event.data)
                if not isinstance(frame, dict):
                    raise ValueError
                kind = frame.get("type")
                if event.event not in (None, "", "message", kind):
                    if kind is not None or event.event != "error":
                        raise ValueError
                if kind == "error" or event.event == "error":
                    error = safe_error(frame.get("error", frame), error)
                    deadline = deadline or asyncio.get_running_loop().time() + 1
                    continue
                if kind == "response.cancelled":
                    error = error or dict(ERROR, code="upstream_cancelled")
                    break
                if kind == "response.failed":
                    response = frame.get("response")
                    if not isinstance(response, dict) or response.get("status") != "failed":
                        raise ValueError
                    error = safe_error(response.get("error"), error)
                    usage = failed_usage(response.get("usage"))
                    break
                if error is not None:
                    break
                if not isinstance(kind, str) or not kind.startswith("response.") or "error" in frame:
                    raise ValueError
                response = frame.get("response", {})
                if not isinstance(response, dict) or response.get("error") is not None:
                    raise ValueError
                if kind in ("response.completed", "response.incomplete") and response.get("status") != kind.split(".")[1]:
                    raise ValueError
                if kind == "response.created":
                    rid = response.get("id")
                    if isinstance(rid, str) and re.fullmatch(r"resp_[a-zA-Z0-9_-]{1,128}", rid):
                        self.response_id = rid
                    if type(response.get("created_at")) is int:
                        self.created_at = response["created_at"]
                seq = frame.get("sequence_number")
                self.sequence = max(self.sequence + 1, seq) if type(seq) is int else self.sequence + 1
                yield b"data: " + json.dumps(frame, separators=(",", ":")).encode() + b"\n\n"
                if kind in ("response.completed", "response.incomplete"):
                    return
        except StopAsyncIteration:
            pass
        except (ValueError, httpx.DecodingError, RecursionError):
            error = error or dict(ERROR, code="upstream_decode_error")
        except Exception:
            error = error or dict(ERROR, code="upstream_read_error")
        error = error or dict(ERROR, code="upstream_premature_eof")
        yield b"data: " + json.dumps(self.failure_frame(error, usage)).encode() + b"\n\n"

    async def aclose(self):
        await self.upstream.aclose()


class OwnerHTTP(AsyncHTTPHandler):
    def create_client(self, timeout, event_hooks, ssl_verify=None, shared_session=None):
        if subscription_proxy.url() is None:
            return super().create_client(timeout, event_hooks, ssl_verify, shared_session)
        return subscription_proxy.client(httpx.AsyncClient, timeout)

    async def post(self, url, *, headers, timeout, stream, json):
        from .subscription_owner import ScopedAuth, permit

        grant = permit.get()
        auth = ScopedAuth()
        wire_headers = {**headers, "Authorization": "Bearer " + auth.get_access_token(),
                        "ChatGPT-Account-Id": auth.get_account_id(), "X-Client-Request-Id": grant.request_id}
        request = self.client.build_request("POST", url, headers=wire_headers, timeout=timeout, json=json)
        try:
            response = await self.client.send(request, stream=True, follow_redirects=False)
        except Exception:
            grant.error = dict(ERROR, code="upstream_connect_error")
            raise httpx.ConnectError("subscription upstream unavailable") from None
        upstream_id = response.headers.get("x-request-id", "")
        if REQUEST_ID.fullmatch(upstream_id):
            grant.upstream_id = upstream_id
        safe_request = httpx.Request("POST", url)
        if not response.is_success:
            await response.aclose()
            code = {429: "rate_limit_exceeded"}.get(response.status_code, "server_error")
            grant.error = safe_error({"code": code, "headers": {"retry-after": response.headers.get("retry-after")}})
            grant.http_status = response.status_code
            safe = httpx.Response(response.status_code, request=safe_request, json={"error": grant.error})
            safe.raise_for_status()
        grant.stream = OwnerStream(response, grant)
        return httpx.Response(200, request=safe_request, headers={"content-type": "text/event-stream"},
                              stream=grant.stream)

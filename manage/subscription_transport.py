"""Private Responses transport. Only sanitized failures reach the native iterator."""
import asyncio
from email.utils import parsedate_to_datetime
import math
import json
import re
import time

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai._streaming import SSEDecoder

from . import subscription_proxy

ERROR = {"code": "server_error", "message": "subscription upstream failed"}
# Content increments (not mere protocol frames) counted as first content time.
CONTENT_KINDS = ("response.output_text.delta", "response.function_call_arguments.delta",
                 "response.reasoning_summary_text.delta")
LOCAL_MESSAGES = {
    "upstream_premature_eof": "Subscription upstream ended before its terminal event.",
    "upstream_read_error": "The gateway could not read the subscription upstream stream.",
    "upstream_cancelled": "The subscription upstream cancelled this response.",
    "upstream_decode_error": "The gateway received an invalid subscription stream event.",
    "server_is_overloaded": "The subscription upstream is at capacity.",
}
# invalid_request_error is a client-error code: pinned statuses (429/503) never
# take it from a body, so their rate/overload semantics cannot be overridden.
CODES = {"server_is_overloaded", "rate_limit_exceeded", "server_error", "context_length_exceeded",
         "invalid_request_error"}
TYPES = {"service_unavailable_error", "rate_limit_error", "server_error", "invalid_request_error"}
# Statuses whose bodies may carry client-error identity fields back to the client.
def CLIENT_ERROR(status):
    """A client error whose body may surface whitelisted fields (429 is pinned)."""
    return 400 <= status < 500 and status != 429
REQUEST_ID = re.compile(r"(?:req[-_])?(?:[A-Fa-f0-9]{32}|[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12})")
# FastAPI-style upstream detail ("Input must be a list") is safe to surface on a
# client error; everything else in the body stays private.
DETAIL = re.compile(r"[^\x00-\x1f\x7f]{1,256}")


def retry_seconds(value):
    if type(value) is int:
        return value if 0 <= value <= 86400 else None
    if not isinstance(value, str) or not value.isascii() or len(value) > 64:
        return None
    if re.fullmatch(r"[0-9]{1,5}", value):
        delay = int(value)
    else:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return None
            delay = max(0, math.ceil(date.timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return delay if delay <= 86400 else None


def safe_error(raw, previous=None, client_error=None):
    error = dict(previous or ERROR)
    if not isinstance(raw, dict):
        return error
    for field, allowed in (("code", CODES), ("type", TYPES)):
        value = raw.get(field)
        if not isinstance(value, str) or value not in allowed:
            continue
        # Codes do not cross status classes: the client-error identity is for
        # 4xx bodies, rate/overload identities for pinned statuses and streams.
        if client_error:
            if (field == "code" and value in ("rate_limit_exceeded", "server_is_overloaded")
                    ) or (field == "type" and value in ("rate_limit_error", "service_unavailable_error")):
                continue
        elif value == "invalid_request_error":
            continue
        if value != "server_error" or field not in error:
            error[field] = value
    headers = raw.get("headers")
    if isinstance(headers, dict):
        delays = [retry_seconds(v) for k,v in headers.items() if isinstance(k, str) and k.lower() == "retry-after"]
        delays.append(retry_seconds(error.get("headers", {}).get("retry-after")))
        valid = [v for v in delays if v is not None]
        if valid:
            error["headers"] = {"retry-after": str(max(valid))}
    return error


def retry_delay(error, headers):
    values = (retry_seconds(error.get("headers", {}).get("retry-after")), retry_seconds(headers.get("retry-after")))
    return max((v for v in values if v is not None), default=None)


async def observe_overload(grant, raw, headers):
    # Overload gates open on real overload signals only: a 429/503 body, or an
    # in-band failure frame after a 200 start. Client-error bodies cannot
    # open shared cooldowns.
    status = getattr(grant, "http_status", None)
    if status is not None and status not in (429, 502, 503):
        return
    if not isinstance(raw, dict) or raw.get("code") != "server_is_overloaded":
        return
    if grant.admission is not None:
        fields = safe_error(raw)
        delay = retry_delay(fields, headers)
        await grant.admission.overload(delay, raw.get("scope") == "account")


async def http_failure(response):
    # Only identity-encoded, bounded JSON error envelopes can affect shared state
    # or be surfaced to the client. Anything but 429/503 and other 4xx stays unread.
    status = response.status_code
    if status not in (429, 503) and not CLIENT_ERROR(status):
        return {}
    if response.headers.get("content-encoding", "identity") != "identity":
        return {}
    body = bytearray()
    try:
        async with asyncio.timeout(1):
            async for part in response.aiter_bytes(chunk_size=4096):
                if len(body) + len(part) > 16384:
                    return {}
                body.extend(part)
        data = json.loads(body)
        if not isinstance(data, dict):
            return {}
        if isinstance(data.get("error"), dict):
            return data["error"]
        # FastAPI-style validation errors carry "detail" instead of "error".
        # Only client errors other than 429, which keeps its pinned semantics.
        detail = data.get("detail")
        if CLIENT_ERROR(status) and isinstance(detail, str) and DETAIL.fullmatch(detail):
            return {"code": "invalid_request_error", "type": "invalid_request_error", "detail": detail}
        return {}
    except (ValueError, RecursionError, httpx.HTTPError, TimeoutError):
        return {}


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
        delay = retry_delay(error, self.upstream.headers)
        if delay is not None:
            error["headers"] = {"retry-after": str(delay)}
        if "headers" in error:
            error["message"] += " Retry after " + error["headers"]["retry-after"] + " seconds."
        error.update(origin=self.grant.origin, request_id=self.grant.request_id)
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
                    raw = frame.get("error", frame)
                    await observe_overload(self.grant, raw, self.upstream.headers)
                    error = safe_error(raw, error)
                    deadline = deadline or asyncio.get_running_loop().time() + 1
                    continue
                if kind == "response.cancelled":
                    error = error or dict(ERROR, code="upstream_cancelled")
                    break
                if kind == "response.failed":
                    response = frame.get("response")
                    if not isinstance(response, dict) or response.get("status") != "failed":
                        raise ValueError
                    await observe_overload(self.grant, response.get("error"), self.upstream.headers)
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
                if self.grant.first_event_at is None:
                    self.grant.first_event_at = time.monotonic()
                if self.grant.first_content_at is None and kind in CONTENT_KINDS:
                    self.grant.first_content_at = time.monotonic()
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
        wire_headers = {**headers, "Accept-Encoding": "identity", "Authorization": "Bearer " + auth.get_access_token(),
                        "ChatGPT-Account-Id": auth.get_account_id(), "X-Client-Request-Id": grant.request_id}
        request = self.client.build_request("POST", url, headers=wire_headers, timeout=timeout, json=json)
        grant.origin = "upstream"
        try:
            response = await self.client.send(request, stream=True, follow_redirects=False)
        except Exception:
            grant.origin = "local"
            grant.http_status = 502
            grant.error = dict(ERROR, code="upstream_connect_error", type="service_unavailable_error")
            raise httpx.ConnectError("subscription upstream unavailable") from None
        upstream_id = response.headers.get("x-request-id", "")
        if REQUEST_ID.fullmatch(upstream_id):
            grant.upstream_id = upstream_id
        safe_request = httpx.Request("POST", url)
        if not response.is_success:
            # Client errors (except 429, which keeps its own semantics) keep their
            # status so callers can see real 4xx; 5xx stays sanitized to 502. Set
            # before the body read so shared-state gates see the real status.
            grant.http_status = response.status_code if (
                response.status_code in (429, 503) or CLIENT_ERROR(response.status_code)
            ) else 502
            try:
                raw = await http_failure(response)
                await observe_overload(grant, raw, response.headers)
            finally:
                await response.aclose()
            code = {429: "rate_limit_exceeded", 400: "invalid_request_error"}.get(response.status_code, "server_error")
            error_type = {429: "rate_limit_error", 503: "service_unavailable_error",
                          400: "invalid_request_error"}.get(response.status_code, "server_error")
            grant.error = safe_error({"code": code, "type": error_type,
                                      "headers": {"retry-after": response.headers.get("retry-after")}})
            grant.error = safe_error(raw, grant.error, client_error=CLIENT_ERROR(response.status_code))
            # The merge accepts only the same validated detail http_failure would
            # return: a printable string under the DETAIL cap, and only on client
            # errors other than 429, so the pinned rate and overload semantics
            # cannot be overridden by any client-error body.
            detail = raw.get("detail") if isinstance(raw, dict) else None
            if isinstance(detail, str) and DETAIL.fullmatch(detail) and CLIENT_ERROR(response.status_code):
                grant.error["detail"] = detail
            delay = retry_delay(grant.error, response.headers)
            if delay is not None:
                grant.error["headers"] = {"retry-after": str(delay)}
            safe = httpx.Response(response.status_code, request=safe_request, json={"error": grant.error})
            safe.raise_for_status()
        grant.stream = OwnerStream(response, grant)
        return httpx.Response(200, request=safe_request, headers={"content-type": "text/event-stream"},
                              stream=grant.stream)

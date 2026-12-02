"""Opt-in, single-process 4002 candidate, pinned to the gateway's LiteLLM 1.98.0."""

import asyncio
import concurrent.futures
import hashlib
import inspect
import json
import logging
import re
import secrets
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib.metadata import version
from uuid import uuid4
from urllib.parse import urlsplit

import anyio
import httpx
import litellm
from litellm.types.llms.openai import GenericEvent, ResponseFailedEvent
from fastapi import HTTPException
from litellm.completion_extras.litellm_responses_transformation.handler import responses_api_bridge
from litellm.constants import LITELLM_PROXY_MASTER_KEY_ALIAS
from litellm.llms.chatgpt.chat import transformation as chat
from litellm.llms.chatgpt.common_utils import CHATGPT_API_BASE
from litellm.llms.chatgpt.responses import transformation as responses
from litellm.responses.sse_output_recovery import record_output_item_chunk, record_output_text_chunk
from litellm.proxy import common_request_processing as processing
from litellm.proxy import utils as proxy_utils
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.common_utils.http_parsing_utils import _read_request_body

from .subscription_transport import ERROR, OwnerHTTP, OwnerStream
from .subscription_store import AccessSnapshot
from .subscription_allowlist import StaticAllowlist, explicit_subscription_models, parse_seed

PUBLIC_PREFIX = "codex_subscription-"
DEPLOYMENT_PREFIX = "subscription-owner-4002"
LABELS = {"lbw-key", "djq-key", "wyl-key"}
CREATES = {"/responses", "/v1/responses", "/openai/v1/responses"}
CHATS = {"/v1/chat/completions", "/chat/completions"}
permit = ContextVar("subscription_request", default=None)
credential = ContextVar("subscription_credential", default=None)


@dataclass
class Grant:
    identity: UserAPIKeyAuth
    subject: str
    model: str
    route_type: str
    request_id: str = field(default_factory=lambda: str(uuid4()))
    active: bool = True
    upstream: httpx.Response | None = None
    stream: OwnerStream | None = None
    upstream_id: str | None = None
    error: dict | None = None
    status: str = "pending"
    http_status: int | None = None
    origin: str = "local"
    admission: object = None
    disconnected: object = None
    recheck: object = None
    # Realtime observation anchors (monotonic seconds). Never a secret.
    observed_at: float = 0.0
    first_event_at: float | None = None
    first_content_at: float | None = None


class SubscriptionTrace:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in CREATES | CHATS:
            return await self.app(scope, receive, send)
        started = time.monotonic()
        cancel = None
        sent_end = False
        error_body = None

        async def observed_receive():
            nonlocal cancel
            message = await receive()
            if message["type"] == "http.disconnect" and not sent_end:
                cancel = "client_disconnect"
            return message

        async def observed_send(message):
            nonlocal sent_end, cancel, error_body
            grant = scope.get("subscription_grant")
            if grant and message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message["headers"] if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", grant.request_id.encode()))
                if message["status"] >= 400 and mappable(grant.http_status) and grant.error:
                    error_body = json.dumps({"error": {**grant.error, "origin": grant.origin,
                                                       "request_id": grant.request_id}}).encode()
                    headers = [(k,v) for k,v in headers if k.lower() not in
                               (b"content-length", b"content-type", b"content-encoding", b"retry-after")]
                    headers.extend([(b"content-type", b"application/json"),
                                    (b"content-length", str(len(error_body)).encode())])
                    message = {**message, "status": grant.http_status}
                if message["status"] >= 400 and grant.error and "headers" in grant.error:
                    headers.append((b"retry-after", grant.error["headers"]["retry-after"].encode()))
                message = {**message, "headers": headers}
            if error_body is not None and message["type"] == "http.response.body":
                if message.get("more_body"):
                    return
                message = {**message, "body": error_body}
            try:
                await send(message)
            except OSError:
                cancel = "client_disconnect"
                raise
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                sent_end = True

        try:
            await self.app(scope, observed_receive, observed_send)
        except asyncio.CancelledError:
            cancel = cancel or "task_cancelled"
            raise
        finally:
            grant = scope.get("subscription_grant")
            if grant:
                error = grant.error or {}
                status = grant.status
                if status == "pending":
                    status = "cancelled" if cancel else "failed"
                receipt = dict(request_id=grant.request_id, upstream_request_id=grant.upstream_id,
                               phase="stream" if grant.stream else "dispatch", status=status,
                               origin=grant.origin, error_code=error.get("code"), error_type=error.get("type"),
                               cancel_source=cancel or ("upstream" if error.get("code") == "upstream_cancelled" else None),
                               downstream_finished=sent_end,
                               retry_after=error.get("headers", {}).get("retry-after"),
                               duration_ms=round((time.monotonic() - started) * 1000))
                logging.getLogger("uvicorn.error").info("subscription_terminal %s", json.dumps(receipt))
                if not grant.observed_at:
                    grant.observed_at = started
                _record_sample(grant, receipt)


def _record_sample(grant, receipt):
    """Best-effort realtime sample; identical classification to the terminal receipt."""
    registry = None
    try:
        from . import subscription_metrics as metrics
        registry = metrics.current()
        if registry is None:
            return
        base = grant.observed_at or None

        def mark(value):
            return round((value - base) * 1000) if value is not None and base is not None else None

        wait = getattr(grant.admission, "waited_ms", None) if grant.admission is not None else None
        registry.record(dict(
            model=grant.model, label=grant.subject, status=receipt["status"],
            origin=receipt["origin"], error_code=receipt["error_code"],
            wait_ms=wait, first_event_ms=mark(grant.first_event_at),
            first_content_ms=mark(grant.first_content_at),
            duration_ms=receipt["duration_ms"], ended_at=time.time()))
    except Exception:  # noqa: BLE001 - monitoring must never break inference
        logging.getLogger("uvicorn.error").error("subscription_metrics_sample_failed")
    finally:
        if registry is not None:
            try:
                registry.ticket_close(grant.request_id)
            except Exception:  # noqa: BLE001
                pass


@dataclass
class CredentialLease:
    # Context copies held by provider tasks observe revocation too.
    snapshot: AccessSnapshot | None


def deny():
    raise HTTPException(403, "model access denied")


class ScopedAuth:
    """Native provider instances can be constructed outside a request. Bind at use."""

    def get_api_base(self):
        return CHATGPT_API_BASE

    def get_access_token(self):
        lease = credential.get()
        if lease is None or lease.snapshot is None:
            deny()
        return lease.snapshot.access_token

    def get_account_id(self):
        lease = credential.get()
        if lease is None or lease.snapshot is None:
            deny()
        return lease.snapshot.account_id


def protected(model):
    return isinstance(model, str) and model.startswith((PUBLIC_PREFIX, DEPLOYMENT_PREFIX, "chatgpt/"))


def model_routes(slugs):
    if (
        not isinstance(slugs, list)
        or not slugs
        or any(not isinstance(s, str) or not re.fullmatch(r"gpt-[a-z0-9][a-z0-9.-]{0,95}", s) for s in slugs)
        or len(set(slugs)) != len(slugs)
    ):
        raise ValueError("expected an explicit list of distinct verified GPT model names")
    return {PUBLIC_PREFIX + s: ("chatgpt/" + s, DEPLOYMENT_PREFIX + "-" + s) for s in slugs}


def public_url(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in ('http', 'https') and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def url_citation(value):
    return (
        isinstance(value, dict)
        and set(value) == {'type', 'url', 'title', 'start_index', 'end_index'}
        and value['type'] == 'url_citation'
        and public_url(value['url'])
        and isinstance(value['title'], str)
        and type(value['start_index']) is int and type(value['end_index']) is int
        and 0 <= value['start_index'] <= value['end_index']
    )


def search_call(item):
    action = item.get('action')
    if not (
        set(item) <= {'type', 'id', 'status', 'action'}
        and isinstance(item.get('id'), str) and bool(item['id'])
        and item.get('status') == 'completed'
        and isinstance(action, dict)
    ):
        return False
    kind = action.get('type')
    if kind == 'search':
        return (
            set(action) <= {'type', 'query', 'queries'}
            and ('query' in action or 'queries' in action)
            and isinstance(action.get('query', ''), str)
            and isinstance(action.get('queries', []), list)
            and all(isinstance(query, str) for query in action.get('queries', []))
        )
    if kind == 'open_page':
        return set(action) == {'type', 'url'} and public_url(action['url'])
    if kind == 'find':
        return (set(action) == {'type', 'url', 'pattern'} and public_url(action['url'])
                and isinstance(action['pattern'], str))
    return False


def text_content(value, allowed):
    return isinstance(value, str) or (
        isinstance(value, list)
        and all(
            isinstance(part, dict)
            and set(part) <= {"type", "text", "annotations"}
            and part.get("type") in allowed
            and isinstance(part.get("text"), str)
            and isinstance(part.get('annotations', []), list)
            and all(part.get('type') == 'output_text' and url_citation(annotation)
                    for annotation in part.get('annotations', []))
            for part in value
        )
    )


def input_item(item):
    if not isinstance(item, dict):
        return False
    kind = item.get("type", "message")
    if kind == 'web_search_call':
        return search_call(item)
    if kind == "message":
        return (
            set(item) <= {"type", "role", "content", "id", "status", "phase"}
            and item.get("role") in ("user", "assistant", "system", "developer")
            and text_content(item.get("content"), ("input_text", "output_text"))
        )
    if kind == "function_call":
        return set(item) <= {"type", "id", "call_id", "namespace", "name", "arguments", "status"} and isinstance(item.get("namespace", ""), str) and all(
            isinstance(item.get(k), str) for k in ("name", "call_id", "arguments")
        )
    if kind == "function_call_output":
        return (
            set(item) <= {"type", "id", "call_id", "output", "status"}
            and isinstance(item.get("call_id"), str)
            and text_content(item.get("output"), ("input_text",))
        )
    if kind == "reasoning":
        return (
            set(item) <= {"type", "id", "encrypted_content", "summary", "status"}
            and isinstance(item.get("encrypted_content"), str)
            and text_content(item.get("summary"), ("summary_text",))
        )
    return False


def function_tool(tool):
    return (
        isinstance(tool, dict)
        and tool.get("type") == "function"
        and set(tool) <= {"type", "name", "description", "parameters", "strict"}
        and isinstance(tool.get("name"), str)
        and bool(tool["name"])
        and isinstance(tool.get("parameters", {}), dict)
        and isinstance(tool.get("description", ""), str)
        and isinstance(tool.get("strict", False), bool)
    )


def local_tool(tool):
    if function_tool(tool):
        return True
    if isinstance(tool, dict) and tool.get('type') == 'web_search':
        content_types = tool.get('search_content_types', ['text'])
        return (
            set(tool) <= {'type', 'external_web_access', 'search_content_types'}
            and isinstance(tool.get('external_web_access', True), bool)
            and isinstance(content_types, list) and bool(content_types)
            and all(content_type in ('text', 'image') for content_type in content_types)
            and len(content_types) == len(set(content_types))
        )
    return (
        isinstance(tool, dict)
        and tool.get("type") == "namespace"
        and set(tool) <= {"type", "name", "description", "tools"}
        and isinstance(tool.get("name"), str) and bool(tool["name"])
        and isinstance(tool.get("description", ""), str)
        and isinstance(tool.get("tools"), list) and bool(tool["tools"])
        and all(function_tool(member) for member in tool["tools"])
    )


OPTIONS = {
    "input",
    "instructions",
    "stream",
    "tools",
    "tool_choice",
    "store",
    "reasoning",
    "include",
    "parallel_tool_calls",
    "text",
}


def request_options(data):
    options = {k: data[k] for k in OPTIONS if k in data}
    value = options.get("input")
    tools = options.get("tools", [])
    choice = options.get("tool_choice", "auto")
    reasoning = options.get("reasoning", {})
    text = options.get("text", {})
    if not (
        isinstance(options.get("parallel_tool_calls", False), bool)
        and isinstance(text, dict)
        and set(text) <= {"verbosity", "format"}
        and text.get("verbosity", "medium") in ("low", "medium", "high")
        and text.get("format", {"type": "text"}) == {"type": "text"}
        and (isinstance(value, str) or isinstance(value, list) and all(input_item(i) for i in value))
        and isinstance(options.get("instructions", ""), str)
        and isinstance(options.get("stream", False), bool)
        and options.get("store", False) is False
        and options.get("include", []) in ([], ["reasoning.encrypted_content"])
        and isinstance(reasoning, dict)
        and set(reasoning) <= {"effort", "summary"}
        and all(isinstance(v, str) for v in reasoning.values())
        and isinstance(tools, list)
        and all(local_tool(t) for t in tools)
        and (
            choice in ("auto", "none", "required")
            or isinstance(choice, dict)
            and set(choice) == {"type", "name"}
            and choice["type"] == "function"
            and any(function_tool(t) and t["name"] == choice["name"] for t in tools)
        )
    ):
        raise HTTPException(400, "unsupported subscription request options")
    return options


def chat_messages(data):
    messages = data.get("messages")
    if not (
        data.get("stream", False) is False
        and isinstance(messages, list)
        and messages
        and all(
            isinstance(m, dict)
            and set(m) == {"role", "content"}
            and m["role"] in ("system", "developer", "user", "assistant")
            and isinstance(m["content"], str)
            for m in messages
        )
    ):
        raise HTTPException(400, "subscription Chat supports non-streaming text messages")
    return messages


TERMINALS = {"response.completed", "response.incomplete", "response.failed"}
# Statuses whose error envelope SubscriptionTrace may rewrite downstream.
MAPPED_STATUS = (429, 502, 503)


def mappable(status):
    """True when the gateway's sanitized error may replace the upstream response body."""
    return status is not None and (status in MAPPED_STATUS or 400 <= status < 500)


class StreamAudit:
    """Use the server request ID on the native iterator's private logging copy."""
    def __init__(self, native, grant):
        self.native = native
        self.grant = grant

    def __getattr__(self, name):
        return getattr(self.native, name)

    async def dispatch_success_handlers(self, event, **kwargs):
        response = event.response.model_copy(update={"id": self.grant.request_id})
        await self.native.dispatch_success_handlers(event.model_copy(update={"response": response}), **kwargs)

    async def record_failed_terminal(self):
        from litellm.proxy.hooks.proxy_track_cost_callback import _ProxyDBLogger

        # The Responses client receives a typed failure terminal with HTTP 200.
        # The outer proxy therefore never enters its HTTP failure hook.
        details = self.native.model_call_details
        data = {key: details[key] for key in ("call_type", "combined_usage_object", "response_cost",
                                               "standard_logging_object") if key in details}
        data.update(model=self.grant.model, litellm_call_id=self.grant.request_id,
                    litellm_logging_obj=self.native, custom_llm_provider="chatgpt",
                    metadata={"model_info": {"id": self.native.model_call_details.get("litellm_params", {})
                                             .get("litellm_metadata", {}).get("model_info", {}).get("id")}})
        failure = RuntimeError("subscription upstream failed")
        code = (self.grant.error or {}).get("code")
        if code in {"server_is_overloaded", "upstream_read_error", "upstream_decode_error",
                    "upstream_cancelled", "upstream_premature_eof", "context_length_exceeded", "rate_limit_exceeded"}:
            failure.code = code
        await _ProxyDBLogger().async_post_call_failure_hook(data, failure, self.grant.identity)


async def terminal_events(source):
    # LiteLLM 1.98's Responses iterator owns an httpx.Response but has no aclose.
    # Stop on the protocol terminal even if the backend keeps the socket open.
    items = {}
    texts = {}
    grant = source.logging_obj.grant
    failed = None
    response_id = None
    try:
        async for event in source:
            if event.type == "response.created":
                response_id = event.response.id
            elif event.type == "response.output_item.done":
                record_output_item_chunk(event.model_dump(exclude_unset=True), items)
            elif event.type == "response.output_text.done":
                record_output_text_chunk(event.model_dump(exclude_unset=True), items, texts)
            elif event.type in TERMINALS:
                if event.response.status != event.type.split(".")[1]:
                    raise ValueError("invalid terminal state")
                if not event.response.output and (items or texts):
                    event.response = (
                        source.responses_api_provider_config._build_completed_response_from_chunk(
                            event.model_dump(exclude_unset=True), {**texts, **items}
                        )
                    )
                grant.status = event.response.status
                yield event
                return
            yield event
    except Exception:
        # LiteLLM raises on a failed terminal after recording its real usage.
        failed = source.completed_response
    if failed is None or failed.type != "response.failed":
        failed = ResponseFailedEvent.model_validate(grant.stream.failure_frame(
            dict(ERROR, code="upstream_decode_error")))
    if response_id is not None:
        failed.response.id = response_id
    grant.status = "failed"
    error = failed.response.error
    if grant.route_type == "aresponses":
        try:
            await source.logging_obj.record_failed_terminal()
        except Exception:
            logging.getLogger("uvicorn.error").error("subscription_audit_failed request_id=%s", grant.request_id)
    yield GenericEvent(type="error", sequence_number=failed.sequence_number - 1, code=error["code"],
                       message=error["message"], param=None, origin=grant.origin, request_id=grant.request_id, **({"headers": error["headers"]} if "headers" in error else {}))
    yield failed


SNAPSHOT_POOL = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="subscription-credential")


class OwnerRouter(litellm.Router):
    def __init__(self, store, routes, admission=None):
        self.admission = admission
        self.routes = routes
        self.store = store
        self.transport = OwnerHTTP()
        super().__init__(
            model_list=[
                {
                    "model_name": public,
                    "litellm_params": {"model": provider},
                    "model_info": {"id": deployment, "mode": "responses"},
                }
                for public, (provider, deployment) in routes.items()
            ],
            num_retries=0,
            max_fallbacks=0,
            fallbacks=[],
            context_window_fallbacks=[],
            content_policy_fallbacks=[],
            cache_responses=False,
        )

    async def _aresponses_with_streaming_fallbacks(self, original_function, **kwargs):
        async def guarded(**selected):
            grant = permit.get()
            if (
                grant is None
                or not grant.active
                or self.routes.get(grant.model) != (selected.get("model"), selected["model_info"]["id"])
            ):
                deny()
            provider, deployment = self.routes[grant.model]
            # Construct provider kwargs after selection. None of the request's route,
            # credentials, callbacks, cache controls or destination headers cross here.
            options = request_options(selected)

            async def fresh_snapshot():
                # Dedicated pool: slow DB/OAuth refresh never starves the shared default executor.
                try:
                    return await asyncio.get_running_loop().run_in_executor(SNAPSHOT_POOL, self.store.snapshot)
                except Exception:
                    raise HTTPException(502, "subscription credential unavailable") from None

            snapshot = await fresh_snapshot()
            if not grant.active:
                deny()
            if self.admission is not None:
                from .subscription_backoff import RequestAdmission
                if grant.admission is not None:
                    deny()
                grant.admission = RequestAdmission(self.admission, grant, snapshot.account_id)
                previous_account = snapshot.account_id
                snapshot = None
                waited = await grant.admission.enter()
                if waited:
                    await grant.recheck()
                snapshot = await fresh_snapshot()
                if snapshot.account_id != previous_account:
                    grant.admission.reject('subscription_owner_changed', 1, 503)
                if await grant.disconnected():
                    raise asyncio.CancelledError
                if not grant.active:
                    deny()
            lease = CredentialLease(snapshot)
            context = credential.set(lease)
            try:
                result = await original_function(
                    model=provider,
                    **{**options, "stream": True},
                    litellm_call_id=grant.request_id,
                    api_base=CHATGPT_API_BASE,
                    client=self.transport,
                    extra_headers={"Authorization": "[private]", "ChatGPT-Account-Id": "[private]"},
                    caching=False,
                    cache={"no-cache": True, "no-store": True},
                    litellm_metadata={
                        "user_api_key": grant.identity.api_key,
                        "user_api_key_alias": grant.subject,
                        "user_api_key_user_id": grant.identity.user_id,
                        "user_api_key_team_id": grant.identity.team_id,
                        "user_api_key_org_id": grant.identity.org_id,
                        "user_api_key_budget_reservation": grant.identity.budget_reservation,
                        "model_info": {"id": deployment},
                    },
                )
                lease.snapshot = None
                grant.upstream = result.response
                result.logging_obj = StreamAudit(result.logging_obj, grant)
                events = terminal_events(result)
                if selected.get("stream"):
                    return events
                async for event in events:
                    if event.type in TERMINALS:
                        return event.response
            except Exception:  # noqa: BLE001 - upstream errors can include credential material
                if mappable(grant.http_status) and grant.error:
                    raise HTTPException(grant.http_status, grant.error["code"]) from None
                raise HTTPException(502, "subscription upstream failed") from None
            finally:
                lease.snapshot = None
                credential.reset(context)

        return await super()._aresponses_with_streaming_fallbacks(guarded, **kwargs)


def install(app, store, approved=None, verified_models=None, *, policy=None, admission=None):
    if version("litellm") != "1.98.0" or user_api_key_auth in app.dependency_overrides:
        raise RuntimeError("unexpected gateway dependency configuration")
    if policy is None:
        subjects, models = parse_seed(approved, verified_models)
        policy = StaticAllowlist(subjects, models)
    app.add_middleware(SubscriptionTrace)
    app.state.subscription_allowlist = policy
    if admission is not None:
        # Realtime observer: best-effort heartbeats; never on the inference path.
        try:
            from . import subscription_metrics as metrics
            metrics.ensure_table()
            metrics.activate()
            metrics.current().start_heartbeat()
        except Exception:  # noqa: BLE001 - monitoring must not gate the overlay
            logging.getLogger("uvicorn.error").error("subscription_metrics_unavailable")

    async def current_policy():
        try:
            return await anyio.to_thread.run_sync(policy.cached)
        except Exception:
            deny()

    def eligible(identity):
        role = str(identity.user_role or "").lower()
        return (identity.api_key != LITELLM_PROXY_MASTER_KEY_ALIAS
                and identity.via_virtual_key and not identity.blocked and "admin" not in role
                and explicit_subscription_models(identity.models))

    async def current_key_models(identity):
        if not eligible(identity):
            return ()
        if not hasattr(policy, "key_models"):
            return tuple(identity.models)
        try:
            models = await anyio.to_thread.run_sync(policy.key_models, identity.token)
        except Exception:
            deny()
        return tuple(model for model in models if model in identity.models)

    # 1.98 also calls the Chat config during registration, pricing and selection.
    # Responses authenticates at validate_environment. Keep discovery credential-free.
    def provider_info(self, model, api_base, api_key, custom_llm_provider):
        return CHATGPT_API_BASE, None, "chatgpt"

    responses.Authenticator = ScopedAuth
    chat.Authenticator = ScopedAuth
    chat.ChatGPTConfig._get_openai_compatible_provider_info = provider_info
    # The pinned ChatGPT transform forces store=false/stream=true and drops two
    # ordinary Responses fields used by Codex. Preserve just their validated values.
    native_transform = responses.ChatGPTResponsesAPIConfig.transform_responses_api_request

    def transform(self, model, input, response_api_optional_request_params, litellm_params, headers):
        # The Responses spec allows a plain string input; the subscription upstream
        # now requires the equivalent single user message item. Normalize only the
        # string form — lists (multimodal, tool outputs, reasoning) pass untouched.
        if isinstance(input, str):
            input = [{"type": "message", "role": "user",
                      "content": [{"type": "input_text", "text": input}]}]
        body = native_transform(
            self, model, input, response_api_optional_request_params, litellm_params, headers
        )
        lease = credential.get()
        if lease is not None and lease.snapshot is not None:
            for field in ("parallel_tool_calls", "text"):
                if field in response_api_optional_request_params:
                    body[field] = response_api_optional_request_params[field]
        return body

    responses.ChatGPTResponsesAPIConfig.transform_responses_api_request = transform
    routers = {}

    def router_for(models):
        if models not in routers:
            router = OwnerRouter(store, model_routes(list(models)), admission)
            routers.clear()
            routers[models] = router
        return routers[models]
    native_route = processing.route_request

    async def authorize(**kwargs):
        identity = await user_api_key_auth(**kwargs)
        request = kwargs["request"]
        ref = hashlib.sha256((identity.token or "").encode()).hexdigest()
        header = request.headers.get("authorization", "")
        path = request.url.path
        data = await _read_request_body(request)
        model = data.get("model") if isinstance(data, dict) else None
        aliases = identity.aliases or {}
        target = aliases.get(model, model) if isinstance(model, str) else None
        private = protected(model) or protected(target)
        restricted = eligible(identity)
        subscription_only = restricted and all(name.startswith(PUBLIC_PREFIX) for name in identity.models)
        discovery = request.method == "GET" and path in ("/v1/models", "/models")
        snapshot = await current_policy() if private or subscription_only or (restricted and discovery) else None
        label = snapshot.subjects.get(ref) if snapshot and eligible(identity) else None
        key_models = await current_key_models(identity) if label else ()
        if label and not key_models:
            deny()
        routes = model_routes(list(snapshot.models)) if snapshot and snapshot.models else {}
        if label and discovery:
            if subscription_only:
                identity = identity.model_copy(update={"aliases": {}})
        elif private or label:
            if not (
                label
                and identity.via_virtual_key
                and not identity.blocked
                and path in CREATES | CHATS
                and request.method == "POST"
                and target == model
                and model in routes
                and model in identity.models
                and model in key_models
            ):
                deny()
            if not (
                header.startswith("Bearer sk-")
                and secrets.compare_digest(
                    hashlib.sha256(header[7:].encode()).hexdigest(), identity.token or ""
                )
            ):
                deny()
            allowed = (
                {"messages", "stream"} if path in CHATS else OPTIONS | {"prompt_cache_key", "client_metadata"}
            )
            if set(data) - (allowed | {"model"}):
                raise HTTPException(400, "unsupported subscription request options")
            if path in CHATS:
                chat_messages(data)
            else:
                # Codex attaches conversation hints even for stateless requests. Never
                # propagate them into LiteLLM cache keys, routing metadata or headers.
                metadata = data.get("client_metadata", {})
                if not (
                    isinstance(data.get("prompt_cache_key", ""), str)
                    and isinstance(metadata, dict)
                    and all(isinstance(v, str) for v in metadata.values())
                ):
                    raise HTTPException(400, "invalid client hints")
                request_options(data)
        route_type = "acompletion" if path in CHATS else "aresponses"
        grant = Grant(identity, label, model, route_type) if private and label else None
        if grant:
            grant.disconnected = request.is_disconnected
            grant.recheck = lambda: checked_router(grant)
            request.scope["subscription_grant"] = grant
        token = permit.set(grant)
        try:
            yield identity
        finally:
            permit.reset(token)
            if grant is not None:
                grant.active = False
                if grant.admission is not None:
                    with anyio.CancelScope(shield=True):
                        await grant.admission.close()
                upstream, grant.upstream = grant.upstream, None
                if upstream is not None:
                    with anyio.CancelScope(shield=True):
                        await upstream.aclose()

    authorize.__signature__ = inspect.signature(user_api_key_auth, eval_str=True)

    async def chat_call(data, grant):
        messages = chat_messages(data)
        bridge = responses_api_bridge.transformation_handler
        items, instructions = bridge.convert_chat_completion_messages_to_responses_api(messages)
        safe = {"model": grant.model, "input": items or messages}
        if instructions and items:
            safe["instructions"] = instructions
        call = await native_route(safe, await checked_router(grant), None, "aresponses", grant.identity)
        result = await call
        if result.status != "completed":
            raise HTTPException(502, "subscription Chat did not complete")
        return bridge.transform_response(
            model=grant.model,
            raw_response=result,
            model_response=litellm.ModelResponse(),
            logging_obj=data.get("litellm_logging_obj"),
            request_data=safe,
            messages=messages,
            optional_params={},
            litellm_params={},
            encoding=None,
        )

    async def checked_router(grant):
        snapshot = await current_policy()
        reference = hashlib.sha256((grant.identity.token or "").encode()).hexdigest()
        if (not eligible(grant.identity) or reference not in snapshot.subjects
                or grant.model not in {PUBLIC_PREFIX + slug for slug in snapshot.models}
                or grant.model not in await current_key_models(grant.identity)):
            deny()
        return router_for(snapshot.models)

    async def route(data, llm_router, user_model, route_type, user_api_key_dict=None):
        grant = permit.get()
        if grant is not None:
            if (
                not grant.active
                or user_api_key_dict is not grant.identity
                or route_type != grant.route_type
                or data.get("model") != grant.model
            ):
                deny()
            data["litellm_call_id"] = grant.request_id

            if route_type == "acompletion":
                call = chat_call(data, grant)
            else:
                safe = {"model": grant.model, **request_options(data)}
                call = await native_route(safe, await checked_router(grant), None, route_type, user_api_key_dict)
            if not inspect.isawaitable(call):
                return call

            async def private_call():
                try:
                    return await call
                except Exception:
                    # The outer HTTP failure hook can persist proxy_server_request
                    # when prompt logging is enabled. Give it only the audit identity.
                    start_time = data["litellm_logging_obj"].start_time
                    data.clear()
                    deployment = DEPLOYMENT_PREFIX + "-" + grant.model.removeprefix(PUBLIC_PREFIX)
                    data.update(model=grant.model, custom_llm_provider="chatgpt",
                                litellm_call_id=grant.request_id, metadata={"model_info": {"id": deployment}})
                    # LiteLLM generates a different UUID if its outer logger is absent.
                    logger, _ = litellm.utils.function_setup(original_function=route_type,
                        rules_obj=litellm.utils.Rules(), start_time=start_time, **data)
                    data["litellm_logging_obj"] = logger
                    if grant.error and mappable(grant.http_status):
                        exc = HTTPException(grant.http_status, grant.error["code"])
                        exc.code = grant.error["code"]
                        raise exc from None
                    raise
            return private_call()
        if protected(data.get("model")):
            deny()
        return await native_route(data, llm_router, user_model, route_type, user_api_key_dict)

    native_models = proxy_utils.get_available_models_for_user
    native_info = proxy_utils.create_model_info_response

    async def visible_models(**kwargs):
        identity = kwargs["user_api_key_dict"]
        subscriptions = []
        if eligible(identity):
            snapshot = await current_policy()
            if hashlib.sha256((identity.token or "").encode()).hexdigest() in snapshot.subjects:
                key_models = await current_key_models(identity)
                subscriptions = [PUBLIC_PREFIX + slug for slug in snapshot.models if PUBLIC_PREFIX + slug in key_models]
                if all(name.startswith(PUBLIC_PREFIX) for name in identity.models):
                    return subscriptions
        models = await native_models(**kwargs)
        aliases = identity.aliases or {}
        ordinary = [name for name in models if not protected(name) and not protected(aliases.get(name))]
        return list(dict.fromkeys(ordinary + subscriptions))

    def visible_info(*args, **kwargs):
        info = native_info(*args, **kwargs)
        metadata = info.get("metadata")
        if metadata and "fallbacks" in metadata:
            metadata["fallbacks"] = [name for name in metadata["fallbacks"] if not protected(name)]
        return info

    proxy_utils.get_available_models_for_user = visible_models
    proxy_utils.create_model_info_response = visible_info
    app.dependency_overrides[user_api_key_auth] = authorize
    processing.route_request = route

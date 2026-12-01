"""Opt-in, single-process 4002 candidate, pinned to the gateway's LiteLLM 1.98.0."""

import hashlib
import inspect
import logging
import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.metadata import version

import litellm
from fastapi import HTTPException
from litellm.constants import LITELLM_PROXY_MASTER_KEY_ALIAS
from litellm.llms.chatgpt.chat import transformation as chat
from litellm.llms.chatgpt.common_utils import CHATGPT_API_BASE
from litellm.llms.chatgpt.responses import transformation as responses
from litellm.proxy import common_request_processing as processing
from litellm.proxy import proxy_server as proxy
from litellm.proxy import utils as proxy_utils
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.common_utils.http_parsing_utils import _read_request_body

from .subscription_store import OwnerStore

PUBLIC = "codex_subscription-gpt-5.3-codex"
PROVIDER = "chatgpt/gpt-5.3-codex"
DEPLOYMENT = "subscription-owner-4002"
SELECTORS = frozenset((PUBLIC, PROVIDER, DEPLOYMENT))
LABELS = {"lbw-key", "djq-key", "wyl-key"}
CREATES = {"/responses", "/v1/responses", "/openai/v1/responses"}
permit = ContextVar("subscription_request", default=None)
credential = ContextVar("subscription_credential", default=None)


@dataclass
class Grant:
    identity: UserAPIKeyAuth
    subject: str
    active: bool = True


@dataclass
class CredentialLease:
    # Context copies held by provider tasks observe revocation too.
    store: OwnerStore | None


def deny():
    raise HTTPException(403, "model access denied")


class ScopedAuth:
    """Native provider instances can be constructed outside a request. Bind at use."""

    def get_api_base(self):
        return CHATGPT_API_BASE

    def get_access_token(self):
        lease = credential.get()
        if lease is None or lease.store is None:
            deny()
        return lease.store.get_access_token()

    def get_account_id(self):
        lease = credential.get()
        if lease is None or lease.store is None:
            deny()
        return lease.store.get_account_id()


def protected(model):
    return isinstance(model, str) and (model in SELECTORS or model.startswith("chatgpt/"))


def private_input(data):
    value = data.get("input")
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(
        isinstance(item, dict)
        and set(item) <= {"role", "content"}
        and item.get("role") in ("user", "assistant", "system", "developer")
        and isinstance(item.get("content"), str)
        for item in value
    ):
        return value
    raise HTTPException(400, "subscription candidate requires text input")


class OwnerRouter(litellm.Router):
    def __init__(self, store):
        self.store = store
        super().__init__(
            model_list=[
                {
                    "model_name": PUBLIC,
                    "litellm_params": {"model": PROVIDER},
                    "model_info": {"id": DEPLOYMENT, "mode": "responses"},
                }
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
                or selected["model"] != PROVIDER
                or selected["model_info"]["id"] != DEPLOYMENT
            ):
                deny()
            # Construct provider kwargs after selection. None of the request's route,
            # credentials, callbacks, cache controls or destination headers cross here.
            lease = CredentialLease(self.store)
            context = credential.set(lease)
            try:
                logger = logging.getLogger(__name__)
                logger.log(
                    logging.WARNING if grant.subject == "master" else logging.INFO,
                    "subscription dispatch subject=%s",
                    grant.subject,
                )
                result = await original_function(
                    model=PROVIDER,
                    input=selected["input"],
                    instructions=selected.get("instructions"),
                    api_base=CHATGPT_API_BASE,
                    caching=False,
                    cache={"no-cache": True, "no-store": True},
                    litellm_metadata={
                        "user_api_key": grant.identity.api_key,
                        "user_api_key_alias": grant.subject,
                        "user_api_key_user_id": grant.identity.user_id,
                        "user_api_key_team_id": grant.identity.team_id,
                        "model_info": {"id": DEPLOYMENT},
                    },
                )
                if not hasattr(result, "__aiter__"):
                    return result
                # The native Codex backend always streams, even for a non-streaming
                # client. Consume its terminal event before leaving the authorized call.
                try:
                    async for event in result:
                        if event.type == "response.completed":
                            return event.response
                finally:
                    if hasattr(result, "aclose"):
                        await result.aclose()
                raise RuntimeError("missing terminal response")
            except Exception:  # noqa: BLE001 - upstream errors can include credential material
                raise HTTPException(502, "subscription upstream failed") from None
            finally:
                lease.store = None
                credential.reset(context)

        return await super()._aresponses_with_streaming_fallbacks(guarded, **kwargs)


def install(app, directory, approved):
    if version("litellm") != "1.98.0" or user_api_key_auth in app.dependency_overrides:
        raise RuntimeError("unexpected gateway dependency configuration")
    if (
        set(approved) != LABELS
        or any(not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v) for v in approved.values())
        or len(set(approved.values())) != 3
    ):
        raise ValueError("expected three distinct approved key identity references")
    subjects = {ref: label for label, ref in approved.items()}
    store = OwnerStore(directory)

    # 1.98 also calls the Chat config during registration, pricing and selection.
    # Responses authenticates at validate_environment. Keep discovery credential-free.
    def provider_info(self, model, api_base, api_key, custom_llm_provider):
        return CHATGPT_API_BASE, None, "chatgpt"

    responses.Authenticator = ScopedAuth
    chat.Authenticator = ScopedAuth
    chat.ChatGPTConfig._get_openai_compatible_provider_info = provider_info
    router = OwnerRouter(store)
    native_route = processing.route_request

    async def authorize(**kwargs):
        identity = await user_api_key_auth(**kwargs)
        request = kwargs["request"]
        ref = hashlib.sha256((identity.token or "").encode()).hexdigest()
        label = subjects.get(ref)
        header = request.headers.get("authorization", "")
        if (
            identity.api_key == LITELLM_PROXY_MASTER_KEY_ALIAS
            and isinstance(proxy.master_key, str)
            and header.startswith("Bearer ")
            and secrets.compare_digest(header[7:].encode(), proxy.master_key.encode())
        ):
            label = "master"
        path = request.url.path
        data = await _read_request_body(request)
        model = data.get("model") if isinstance(data, dict) else None
        aliases = identity.aliases or {}
        target = aliases.get(model, model) if isinstance(model, str) else None
        private = protected(model) or protected(target)
        if label in LABELS and request.method == "GET" and path in ("/v1/models", "/models"):
            # This key is entitled only to the subscription, including in discovery.
            identity = identity.model_copy(update={"models": [PUBLIC], "aliases": {}})
        elif private or label in LABELS:
            if not (
                label
                and identity.via_virtual_key
                and not identity.blocked
                and path in CREATES
                and request.method == "POST"
                and target == PUBLIC
                and model == PUBLIC
            ):
                deny()
            if label != "master" and not (
                header.startswith("Bearer sk-")
                and secrets.compare_digest(
                    hashlib.sha256(header[7:].encode()).hexdigest(), identity.token or ""
                )
            ):
                deny()
            if (
                set(data) - {"model", "input", "instructions", "stream"}
                or data.get("stream", False) is not False
            ):
                raise HTTPException(400, "unsupported subscription request options")
            private_input(data)
            if "instructions" in data and not isinstance(data["instructions"], str):
                raise HTTPException(400, "invalid instructions")
        grant = Grant(identity, label) if private and label else None
        token = permit.set(grant)
        try:
            yield identity
        finally:
            if grant is not None:
                grant.active = False
            permit.reset(token)

    authorize.__signature__ = inspect.signature(user_api_key_auth, eval_str=True)

    async def route(data, llm_router, user_model, route_type, user_api_key_dict=None):
        grant = permit.get()
        if grant is not None:
            if (
                not grant.active
                or user_api_key_dict is not grant.identity
                or route_type != "aresponses"
                or data.get("model") != PUBLIC
            ):
                deny()
            safe = {"model": PUBLIC, "input": private_input(data), "instructions": data.get("instructions")}
            return await native_route(safe, router, None, route_type, user_api_key_dict)
        if protected(data.get("model")):
            deny()
        return await native_route(data, llm_router, user_model, route_type, user_api_key_dict)

    native_models = proxy_utils.get_available_models_for_user
    native_info = proxy_utils.create_model_info_response

    async def visible_models(**kwargs):
        identity = kwargs["user_api_key_dict"]
        if (
            identity.via_virtual_key
            and hashlib.sha256((identity.token or "").encode()).hexdigest() in subjects
        ):
            return [PUBLIC]
        models = await native_models(**kwargs)
        aliases = identity.aliases or {}
        return [name for name in models if not protected(name) and not protected(aliases.get(name))]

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

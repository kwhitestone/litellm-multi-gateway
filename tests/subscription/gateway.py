"""Replay sanitized policies through the installed ASGI app. No lifespan or DB connection."""

import asyncio
import base64
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
from litellm.proxy import proxy_server as proxy
from litellm.proxy._types import (
    LiteLLM_TeamTableCachedObj,
    LiteLLM_UserTable,
    UserAPIKeyAuth,
    hash_token,
)

PUBLIC = "codex_subscription-gpt-fixture-a"
PROVIDER = "chatgpt/gpt-fixture-a"
DEPLOYMENT = "subscription-owner-4002-gpt-fixture-a"
LEGACY = "legacy-control"
LABELS = ("lbw-key", "djq-key", "wyl-key")


async def main():
    base = json.loads(Path(os.environ.get("SUBSCRIPTION_TEST_BASELINE", "/fixture.json")).read_text())
    logging.disable(logging.CRITICAL)
    proxy.master_key = "sk-" + secrets.token_hex(24)
    proxy.prisma_client = MagicMock()
    db = proxy.prisma_client.db
    for table in (
        "litellm_usertable",
        "litellm_teamtable",
        "litellm_objectpermissiontable",
        "litellm_teammembership",
        "litellm_verificationtoken",
        "litellm_accesstable",
        "litellm_accessgrouptable",
        "litellm_endusertable",
    ):
        getattr(db, table).find_unique = AsyncMock(return_value=None)
        getattr(db, table).find_first = AsyncMock(return_value=None)
        getattr(db, table).find_many = AsyncMock(return_value=[])
    for user, row in base["users"].items():
        proxy.user_api_key_cache.set_cache(
            key=user, value=LiteLLM_UserTable(user_id=user, models=row["models"] or [], user_role=row["role"])
        )
    proxy.user_api_key_cache.set_cache(
        key="team_id:fixture-team", value=LiteLLM_TeamTableCachedObj(team_id="fixture-team", models=["*"])
    )
    proxy.llm_model_list = [
        {
            "model_name": LEGACY,
            "litellm_params": {
                "model": "openai/gpt-4o",
                "api_base": "https://legacy.invalid/v1",
                "api_key": "fixture",
            },
            "model_info": {"id": "legacy-id"},
        }
    ]
    for name, row in base["ports"]["4002"].items():
        proxy.llm_model_list.append(
            {
                "model_name": name,
                "model_info": {"id": row["id"]},
                "litellm_params": {
                    "model": row["upstream"],
                    "api_base": "https://legacy.invalid/" + row["id"] + "/v1",
                    "api_key": "fixture",
                },
            }
        )
    proxy.llm_router = litellm.Router(model_list=proxy.llm_model_list, num_retries=0)
    proxy.general_settings = {}
    keys = {}
    entries = {}

    def issue_fixture(name, models, **kw):
        secret = "sk-" + secrets.token_hex(24)
        keys[name] = secret
        entry = UserAPIKeyAuth(api_key=secret, models=models, **kw)
        entries[name] = entry
        proxy.user_api_key_cache.set_cache(key=hash_token(secret), value=entry, ttl=3600)

    for label in LABELS:
        issue_fixture(label, [PUBLIC, "codex_subscription-gpt-fixture-b"], key_alias=label, user_id="fixture-user", team_id="fixture-team")
    issue_fixture("wide", [], key_alias="lbw-key")
    for row in base["keys"]:
        uid = row["user"]
        issue_fixture(
            row["ref"],
            row["models"],
            aliases=row["aliases"],
            key_alias=row["alias"],
            user_id=uid,
            team_id="litellm-dashboard" if row["expired"] else row["team"],
            user_role=base["users"].get(uid, {}).get("role"),
            blocked=row["blocked"],
            expires=datetime(2020, 1, 1, tzinfo=UTC) if row["expired"] else None,
        )
    fixtures = {
        "all-proxy": (["all-proxy-models"], {}),
        "star": (["*"], {}),
        "provider-pattern": (["chatgpt/*"], {}),
        "same-user-fourth": ([], {"user_id": "fixture-user"}),
        "same-team-fourth": ([], {"team_id": "fixture-team"}),
        "same-alias": ([PUBLIC], {"key_alias": LABELS[0]}),
        "dashboard-renewed": ([], {"user_role": "proxy_admin", "team_id": "litellm-dashboard"}),
        "admin-virtual": ([], {"user_role": "proxy_admin"}),
        "new-key": ([], {}),
        "private-alias": ([], {"aliases": {"client-alias": PUBLIC}}),
        "all-team": (["all-team-models"], {"team_id": "fixture-team"}),
        "all-team-orphan": (["all-team-models"], {}),
        "metadata-off": ([], {"metadata": {"disable_global_guardrails": True}}),
        "team-wide": ([], {"team_models": ["all-proxy-models"]}),
        "group-unassigned": ([], {"access_group_ids": []}),
        "user-wide": ([], {"user_id": "wide-user"}),
        "user-empty": ([], {"user_id": "empty-user"}),
    }
    for uid, models in (("wide-user", ["all-proxy-models"]), ("empty-user", []), ("fixture-user", [])):
        proxy.user_api_key_cache.set_cache(key=uid, value=LiteLLM_UserTable(user_id=uid, models=models))
    for who, (models, opts) in fixtures.items():
        issue_fixture(who, models, **opts)
    keys["master"] = proxy.master_key
    attempts = []
    observations = {}
    transport_paths = []
    owner_subjects = []
    failing = set()

    bodies = []
    expected_access = "fixture-access-" + secrets.token_hex(8)
    fixture_refresh = "fixture-refresh-" + secrets.token_hex(8)
    PRIVATE = "private-fixture-diagnostic"

    async def wire(self, request, **kwargs):
        if request.url.host == "chatgpt.com":
            assert (
                request.headers["authorization"] == "Bearer " + expected_access
                and request.headers["chatgpt-account-id"] == "fixture"
            )
            from manage.subscription_owner import credential, permit

            grant = permit.get()
            assert request.url.path == "/backend-api/codex/responses"
            assert grant.active and request.headers["x-client-request-id"] == grant.request_id
            current, label = grant.identity, grant.subject
            assert label in LABELS and current.token == entries[label].token
            owner_subjects.append(label)
            attempts.append("private")
            if client_suite:
                from client_wire import Body
                data = json.loads(request.content)

                def wire_input_text(body):
                    items = body.get("input")
                    if isinstance(items, str):
                        return items
                    if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
                        content = items[0].get("content")
                        if (items[0].get("type") == "message" and items[0].get("role") == "user"
                                and isinstance(content, list) and len(content) == 1
                                and isinstance(content[0], dict) and content[0].get("type") == "input_text"
                                and isinstance(content[0].get("text"), str)):
                            return content[0]["text"]
                    return None

                mode = wire_input_text(data)
                if mode == "bad_request_http":
                    return httpx.Response(400, headers={"x-request-id": "req-0123456789abcdef0123456789abcdef"},
                                          json={"detail": "Input must be a list", "private-fixture-diagnostic": "leak"})
                if mode == "bad_request_text":
                    return httpx.Response(400, text="Not Found: private-fixture-diagnostic")
                if mode == "bad_request_noisy":
                    return httpx.Response(400, json={"detail": "x" * 300 + "private-fixture-diagnostic"})
                if mode == "unprocessable_http":
                    return httpx.Response(422, json={"detail": "Instruction list too long"})
                if mode == "rate_envelope_detail":
                    return httpx.Response(429, json={"error": {
                        "code": "rate_limit_exceeded", "type": "rate_limit_error",
                        "detail": PRIVATE + " envelope"}})
                if mode == "envelope_noisy_detail":
                    return httpx.Response(400, json={"error": {
                        "code": "invalid_request_error", "type": "invalid_request_error",
                        "detail": "x" * 300 + PRIVATE}})
                if mode == "envelope_structured_detail":
                    return httpx.Response(400, json={"error": {
                        "code": "invalid_request_error", "type": "invalid_request_error",
                        "detail": [{"msg": PRIVATE, "loc": ["input"]}]}})
                if mode == "rate_envelope_client_code":
                    return httpx.Response(429, json={"error": {
                        "code": "invalid_request_error", "type": "invalid_request_error",
                        "message": PRIVATE + " mislabeled"}})
                if mode == "busy_envelope_client_code":
                    return httpx.Response(503, json={"error": {
                        "code": "invalid_request_error", "type": "invalid_request_error"}})
                if mode == "client_envelope_rate_code":
                    return httpx.Response(400, json={"error": {
                        "code": "rate_limit_exceeded", "type": "rate_limit_error"}})
                if mode == "client_envelope_overload_gate":
                    return httpx.Response(400, headers={"Retry-After": "86400"}, json={"error": {
                        "code": "server_is_overloaded", "scope": "account"}})
                if mode in ("server_error_http", "bad_gateway_http"):
                    return httpx.Response(500 if mode == "server_error_http" else 502,
                                          json={"error": {"message": "private-fixture-diagnostic", "type": "server_error"}})
                if mode == "overload_http":
                    assert request.headers["accept-encoding"] == "identity"
                    return httpx.Response(503, headers={"Retry-After":"2"}, json={"error":{
                        "code":"server_is_overloaded", "type":"service_unavailable_error",
                        "headers":{"retry-after":"1"}, "message":"private-fixture-diagnostic"}})
                if mode in ("rate_http", "rate_http_missing", "rate_http_invalid", "busy_http"):
                    headers = {"rate_http": {"Retry-After": "12"}, "rate_http_invalid": {"Retry-After": "-1"}}.get(mode, {})
                    return httpx.Response(503 if mode == "busy_http" else 429,
                                          headers=headers, text="private-fixture-diagnostic")
                body = Body(data, credential.get())
                bodies.append(body)
                return httpx.Response(200, stream=body, request=request, headers={"content-type": "text/event-stream", "x-request-id": "req-0123456789abcdef0123456789abcdef"})
        elif request.url.host == "legacy.invalid":
            attempts.append("legacy")
        else:
            raise AssertionError("unexpected outbound transport")
        transport_paths.append((request.url.host, request.url.path, json.loads(request.content).get("model")))
        if request.url.host in failing:
            return httpx.Response(
                503, json={"error": {"message": "fixture outage", "type": "server_error"}}, request=request
            )
        if "chat/completions" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "id": "chat_fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }
                    ],
                },
                request=request,
            )
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={
                    "id": "msg_fixture",
                    "type": "message",
                    "role": "assistant",
                    "model": "fixture",
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
                request=request,
            )
        response = {
            "id": "resp_fixture",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "model": "fixture",
            "output": [
                {
                    "id": "msg_fixture",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                }
            ],
        }
        if request.url.host == "chatgpt.com":
            event = {"type": "response.completed", "sequence_number": 1, "response": response}
            return httpx.Response(
                200,
                text="event: response.completed\ndata: " + json.dumps(event) + "\n\n",
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        return httpx.Response(200, json=response, request=request)

    root = Path(tempfile.mkdtemp())
    record = root / "auth.json"
    record.write_text(
        json.dumps(
            {
                "access_token": expected_access,
                "id_token": "fixture",
                "refresh_token": fixture_refresh,
                "expires_at": 4000000000,
                "account_id": "fixture",
            }
        )
    )
    record.chmod(0o600)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy.app, raise_app_exceptions=False), base_url="http://fixture"
    ) as app:

        async def call(who, model=PUBLIC, path="/v1/responses", extra=None):
            data = (
                {"model": model, "input": "hello"}
                if "responses" in path
                else {"model": model, "messages": [{"role": "user", "content": "hello"}], "max_tokens": 10}
            )
            if who in entries:
                proxy.user_api_key_cache.set_cache(key=hash_token(keys[who]), value=entries[who])
            return await app.post(
                path, json={**data, **(extra or {})}, headers={"Authorization": "Bearer " + keys[who]}
            )

        # Patch only providers' real network send, preserving the ASGI client's own transport.
        original = httpx.AsyncClient.send

        async def send(self, req, **kw):
            if self is app or (sys.argv[1:] == ["client", "postgres"] and req.url.host in ("127.0.0.1", "localhost", "::1")):
                return await original(self, req, **kw)
            return await wire(self, req, **kw)

        with patch.object(httpx.AsyncClient, "send", send):

            async def compare_routes():
                decisions = {}
                routes = base["ports"]["4002"]
                for row in base["keys"]:
                    if row["expired"] or row["blocked"]:
                        continue
                    allowed = next((n for n in row["models"] if n in routes), None)
                    alias = next(iter(row["aliases"]), None)
                    selectors = {LEGACY}
                    if allowed:
                        selectors.update((allowed, routes[allowed]["id"], routes[allowed]["upstream"]))
                    if alias:
                        selectors.add(alias)
                    for selector in sorted(selectors):
                        start = len(transport_paths)
                        r = await call(row["ref"], selector, path="/v1/chat/completions")
                        decisions[(row["ref"], selector)] = (r.status_code, tuple(transport_paths[start:]))
                return decisions

            client_suite = sys.argv[1:2] == ["client"]
            before = {} if client_suite else await compare_routes()
            from manage.subscription_owner import install
            from manage.subscription_store import OwnerStore

            # Rebuild ASGI middleware after the pre-install comparison requests.
            proxy.app.middleware_stack = None
            admission = None
            if sys.argv[1:] in (['client', 'backoff'], ['client', 'realtime']):
                from manage.subscription_backoff import PgAdmission
                assert os.environ['BACKOFF_TEST_PRIVATE_PG'] == '1'
                admission = PgAdmission(max_wait=0.15)
            install(proxy.app, OwnerStore(root), {k: hash_token(hash_token(keys[k])) for k in LABELS}, ["gpt-fixture-a", "gpt-fixture-b"], admission=admission)
            if sys.argv[1:] == ['client', 'backoff']:
                from admission_wire import check
                await check(call, admission, PUBLIC, attempts)
                return
            if sys.argv[1:] == ['client', 'realtime']:
                from realtime_wire import check
                await check(call, app, keys, PUBLIC, attempts, bodies)
                return
            if sys.argv[1:] == ['client', 'string_input']:
                from string_input import check
                await check(app, keys, PUBLIC, bodies, attempts)
                return
            if sys.argv[1:] == ['client', 'web_search']:
                from web_search import check
                await check(app, keys, PUBLIC, bodies)
                return
            if sys.argv[1:] == ["client", "postgres"]:
                from postgres_audit import check
                await check(app, keys, PUBLIC, bodies, attempts, [expected_access, fixture_refresh])
                return
            if sys.argv[1:] == ["client", "failure_audit"]:
                from failure_audit import check
                await check(app, keys[LABELS[0]], PUBLIC, [expected_access, fixture_refresh, *keys.values()])
                return
            if sys.argv[1:] == ["client", "codex_failures"]:
                from codex_failures import check
                await check(app, keys[LABELS[0]], PUBLIC)
                return
            if sys.argv[1:] == ["client", "cli"]:
                from cli_roundtrip import check
                await check(proxy.app, PUBLIC, keys[LABELS[0]], bodies)
                return
            if sys.argv[1:] == ["client", "refresh_progress"]:
                from client import disconnect

                # Open two real ASGI streams while the old snapshot is still valid.
                active = asyncio.create_task(call(LABELS[0], extra={"stream": True, "input": "cancel"}))
                async with asyncio.timeout(10):
                    while not bodies:
                        await asyncio.sleep(0.01)
                    streaming = bodies[-1]
                    await streaming.reading.wait()
                cancel_now = asyncio.Event()
                cancel_ready = asyncio.Event()
                cancelling = asyncio.create_task(disconnect(app, keys[LABELS[0]], PUBLIC, bodies,
                                                            "cancel", cancel_ready, cancel_now))
                await asyncio.wait_for(cancel_ready.wait(), 10)
                from litellm.llms.chatgpt.authenticator import Authenticator
                data = json.loads(record.read_text())
                data["expires_at"] = 1
                record.write_text(json.dumps(data))
                entered = threading.Event()
                release = threading.Event()
                calls = []
                loop_thread = threading.get_ident()

                def slow(store, refresh_token):
                    calls.append(threading.get_ident())
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("refresh blocked gateway")
                    new = dict(data, expires_at=4000000000, access_token="fresh", refresh_token="rotated")
                    store._write_auth_file(new)
                    return new

                with patch.object(Authenticator, "_refresh_tokens", slow):
                    pending = asyncio.create_task(call(LABELS[1]))
                    try:
                        assert await asyncio.to_thread(entered.wait, 10)
                        assert calls == [calls[0]] and calls[0] != loop_thread
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        queued = asyncio.create_task(call(LABELS[2]))
                        legacy = await call("wide", LEGACY, "/v1/chat/completions")
                        assert legacy.status_code == 200 and attempts[-1] == "legacy"
                        cancel_now.set()
                        await asyncio.wait_for(cancelling, 2)
                        streaming.release.set()
                        assert b"response.completed" in (await asyncio.wait_for(active, 2)).content
                        assert not queued.done()
                        expected_access = "fresh"
                    finally:
                        release.set()
                        cancel_now.set()
                        streaming.release.set()
                    assert (await queued).status_code == 200
                    assert len(calls) == 1 and json.loads(record.read_text())["refresh_token"] == "rotated"
                print("CHECK refresh_thread_old_route_sse_cancellation_singleflight", flush=True)
                return
            if client_suite:
                from client import check
                await check(app, keys, PUBLIC, bodies, attempts, sys.argv[2:])
                return
            after = await compare_routes()
            assert before == after
            observations["legacy_differential"] = {
                "paired": len(before),
                "statuses": dict(Counter(s for s, _ in before.values())),
                "with_transport": sum(bool(t) for _, t in before.values()),
                "identities": len({k[0] for k in before}),
            }
            assert sum(bool(trace) for _, trace in before.values()) > 0
            attempts.clear()
            for label in LABELS:
                r = await call(label)
                assert r.status_code == 200 and r.json()["output"][0]["content"][0]["text"] == "ok", (
                    label,
                    r.status_code,
                )
            assert attempts == ["private"] * 3 and owner_subjects == list(LABELS)
            observations["owner_responses"] = {label: 1 for label in LABELS}
            observations["legacy_by_ref"] = {
                row["ref"]: [
                    {"input": selector, "status": status, "transport": [list(t) for t in trace]}
                    for (who, selector), (status, trace) in before.items()
                    if who == row["ref"]
                ]
                for row in base["keys"]
                if not row["expired"]
            }
            tally = Counter()
            denied_attempts = len(attempts)
            for row in base["keys"]:
                who = row["ref"]
                for model, path in (
                    (PUBLIC, "/v1/responses"),
                    (PROVIDER, "/v1/chat/completions"),
                    (DEPLOYMENT, "/v1/messages"),
                ):
                    r = await call(who, model, path)
                    if row["expired"]:
                        assert r.status_code == 401 and "expired" in r.text.lower(), (
                            "expired",
                            r.status_code,
                        )
                        tally["expired_401"] += 1
                    else:
                        assert r.status_code == 403 and "model" in r.text.lower(), (
                            "old",
                            row["alias"],
                            r.status_code,
                        )
                        tally["policy_403"] += 1
            for who in ["wide", *fixtures]:
                for model in [PUBLIC, PROVIDER, DEPLOYMENT] + (
                    ["client-alias"] if who == "private-alias" else []
                ):
                    for path in ("/v1/responses", "/v1/chat/completions", "/v1/messages"):
                        r = await call(who, model, path)
                        assert r.status_code == 403 and "model" in r.text.lower(), (
                            who,
                            model,
                            path,
                            r.status_code,
                        )
                        tally["broad_403"] += 1
            assert len(attempts) == denied_attempts
            observations["rejection"] = dict(tally, private_attempts=0, legacy_attempts=0)
            for who in [r["ref"] for r in base["keys"] if not r["expired"]] + ["wide", *fixtures]:
                for path in ("/v1/models", "/model/info"):
                    r = await app.get(path, headers={"Authorization": "Bearer " + keys[who]})
                    assert r.status_code in (200, 401, 403), ("discovery", path, r.status_code)
                    assert not any(n in r.text for n in (PUBLIC, PROVIDER, DEPLOYMENT)), (
                        "discovery leak",
                        who,
                        path,
                    )
                    tally["discovery_" + str(r.status_code)] += 1
            for who in ("wide", "admin-virtual"):
                headers = {"Authorization": "Bearer " + keys[who]}
                unknown = await app.get("/v1/models/fixture-unknown", headers=headers)
                for name in (PUBLIC, DEPLOYMENT):
                    r = await app.get("/v1/models/" + name, headers=headers)
                    assert r.status_code == unknown.status_code and r.status_code in (401, 403, 404), (
                        "detail",
                        who,
                        r.status_code,
                    )
                    tally["detail_" + str(r.status_code)] += 1
            observations["discovery"] = {
                k: v for k, v in tally.items() if k.startswith(("discovery", "detail"))
            }
            for who in LABELS:
                assert (await call(who, LEGACY)).status_code == 403
            assert len(attempts) == denied_attempts
            observations["approved_to_old_denied"] = 3
            # A real local LiteLLM result cache with a pre-existing entry. Prove
            # the backend can hit, then exercise identical requests across identities.
            from litellm.caching.caching import Cache

            cache = Cache(type="local", supported_call_types=["aresponses", "responses", "acompletion"])
            litellm.cache = cache
            for cache_model in (PUBLIC, PROVIDER):
                cache.add_cache({"text": "seeded-private"}, model=cache_model, input="hello")
                assert cache.get_cache(model=cache_model, input="hello") == {"text": "seeded-private"}
            start = len(attempts)
            with (
                patch.object(cache, "async_get_cache", wraps=cache.async_get_cache) as ar,
                patch.object(cache, "get_cache", wraps=cache.get_cache) as sr,
                patch.object(cache, "async_add_cache", wraps=cache.async_add_cache) as aw,
                patch.object(cache, "add_cache", wraps=cache.add_cache) as sw,
            ):
                for who in LABELS:
                    r = await call(who)
                    assert r.status_code == 200 and r.json()["output"][0]["content"][0]["text"] == "ok"
                r = await call("wide")
                assert r.status_code == 403 and attempts[start:] == ["private"] * 3
                assert aw.call_count + sw.call_count == 0
                assert ar.call_count + sr.call_count == 0, ("cache_reads", ar.call_count, sr.call_count)
            observations["result_cache"] = {
                "backend_hit_control": True,
                "identical_owner_calls": 3,
                "transport_attempts": 3,
                "unapproved_denied": True,
                "cache_reads": 0,
                "cache_writes": 0,
            }
            litellm.cache = None
            # Dynamic private options are rejected before routing. Other key metadata
            # never supplies a grant. Native master uses the same restricted route.
            start = len(attempts)
            for options in (
                {"fallbacks": [LEGACY]},
                {"background": True},
                {"user_config": {}},
                {"stream": "true"},
                {"cache": {"no-cache": False}},
                {"metadata": {"disable_global_guardrails": True}},
            ):
                r = await call(LABELS[0], extra=options)
                assert r.status_code in (400, 401, 403), ("options", list(options), r.status_code)
                observations.setdefault("option_status", {})[next(iter(options))] = r.status_code
            for who in LABELS:
                listing = await app.get("/v1/models", headers={"Authorization": "Bearer " + keys[who]})
                assert listing.status_code == 200 and [m["id"] for m in listing.json()["data"]] == [PUBLIC, "codex_subscription-gpt-fixture-b"]
            assert attempts[start:] == []
            observations["private_options_denied"] = 6
            # Inject a legacy outage into the real Router and observe its concrete
            # follow-up selection; the owner deployment is absent from that Router.
            router = proxy.llm_router
            router.num_retries = 1
            router.retry_after = 0
            router.fallbacks = [{LEGACY: [PUBLIC]}]
            selected = []
            choose = router.async_get_available_deployment

            async def record_choice(*args, **kw):
                selected.append(kw.get("model", args[0] if args else None))
                return await choose(*args, **kw)

            failing.add("legacy.invalid")
            start = len(attempts)
            with patch.object(router, "async_get_available_deployment", record_choice):
                r = await call("wide", LEGACY)
            assert (
                r.status_code >= 400
                and PUBLIC in selected
                and attempts[start:].count("legacy") >= 2
                and "private" not in attempts[start:]
            ), ("retry/fallback", r.status_code, selected, attempts[start:])
            observations["legacy_fault"] = {
                "selected": selected,
                "status": r.status_code,
                "attempts": dict(Counter(attempts[start:])),
            }
            failing.clear()
            failing.add("chatgpt.com")
            start = len(attempts)
            r = await call(LABELS[0])
            assert r.status_code >= 400 and "legacy" not in attempts[start:] and "private" in attempts[start:]
            observations["owner_fault"] = {
                "status": r.status_code,
                "attempts": dict(Counter(attempts[start:])),
            }
            failing.clear()
            router.num_retries = 0
            router.fallbacks = []
            # Carry out a synthetic reload via the same native method as backends_sync.
            router.set_model_list(proxy.llm_model_list)
            assert not {PUBLIC, DEPLOYMENT, PROVIDER}.intersection(router.get_model_names())
            start = len(attempts)
            with patch.dict(proxy.general_settings, {"completion_model": PUBLIC}):
                r = await call("wide", LEGACY)
                assert r.status_code == 403 and attempts[start:] == [], ("default", r.status_code)
            observations["default_to_private"] = {"status": r.status_code, "attempts": 0}
            with patch.dict(litellm.model_alias_map, {"fixture-old-alias": PUBLIC}):
                r = await call("wide", "fixture-old-alias")
                assert r.status_code == 403 and attempts[start:] == [], ("global_alias", r.status_code)
            observations["global_alias_to_private"] = {"status": r.status_code, "attempts": 0}
            # Select a real native ChatGPT deployment under an unrelated shared
            # group in this fixture. Verify the decision at the selected deployment.
            router.set_model_list(
                [
                    *proxy.llm_model_list,
                    {
                        "model_name": "fixture-secondary-group",
                        "litellm_params": {"model": PROVIDER},
                        "model_info": {"id": "fixture-secondary-id"},
                    },
                ]
            )
            picks = []

            async def observe(**kw):
                selected_deployment = await choose(**kw)
                picks.append(selected_deployment["model_info"]["id"])
                return selected_deployment

            with patch.object(router, "async_get_available_deployment", observe):
                r = await call("metadata-off", "fixture-secondary-group")
            assert picks == ["fixture-secondary-id"] and r.status_code == 403 and attempts[start:] == [], (
                "shared-provider",
                r.status_code,
                picks,
                attempts[start:],
            )
            observations["shared_provider_selection"] = {
                "status": r.status_code,
                "picks": picks,
                "attempts": 0,
            }
            router.set_model_list(proxy.llm_model_list)
            assert (await call(LABELS[0])).status_code == 200 and attempts[start:] == ["private"]
            observations["post_reload_positive"] = True
            from litellm.llms.chatgpt import authenticator as native

            data = json.loads(record.read_text())
            data["expires_at"] = 1
            record.write_text(json.dumps(data))
            claims = {
                "exp": int(time.time()) + 3600,
                "https://api.openai.com/auth": {"chatgpt_account_id": "fixture"},
            }
            expected_access = (
                "fixture."
                + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
                + ".fixture"
            )
            rotations = []

            def refresh(req):
                assert str(req.url) == native.CHATGPT_OAUTH_TOKEN_URL
                assert json.loads(req.content)["refresh_token"] == fixture_refresh
                rotations.append(1)
                time.sleep(0.04)
                return httpx.Response(
                    200,
                    json={
                        "access_token": expected_access,
                        "id_token": expected_access,
                        "refresh_token": "rotated",
                    },
                )

            start = len(attempts)
            with (
                httpx.Client(transport=httpx.MockTransport(refresh)) as oauth,
                patch.object(native, "_get_httpx_client", return_value=oauth),
            ):
                concurrent = await asyncio.gather(*(
                    call(label, extra={"stream": i % 2 == 0}) for i, label in enumerate(LABELS * 4)
                ))
            for i, response in enumerate(concurrent):
                assert response.status_code == 200
                if i % 2 == 0:
                    frames = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
                    assert frames[-1] == "[DONE]"
                    terminal = json.loads(frames[-2])
                    assert terminal["type"] == "response.completed"
                    output = terminal["response"]["output"]
                else:
                    output = response.json()["output"]
                assert output[0]["content"][0]["text"] == "ok"
            assert len(rotations) == 1 and attempts[start:] == ["private"] * 12
            assert json.loads(record.read_text())["refresh_token"] == "rotated"
            observations["concurrent_asgi"] = {
                "requests": 12,
                "streaming": 6,
                "oauth_refresh": len(rotations),
                "upstream": 12,
                "rotation_persisted": True,
            }
            print("RECEIPT " + json.dumps(observations), flush=True)


if __name__ == "__main__":
    asyncio.run(main())

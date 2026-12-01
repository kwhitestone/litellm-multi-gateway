"""Shared-PG policy and request-boundary regression in an isolated network namespace."""

import hashlib
import json
import os
import time
from unittest.mock import patch

import psycopg2
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from litellm.constants import LITELLM_PROXY_MASTER_KEY_ALIAS
from litellm.proxy._types import UserAPIKeyAuth

from manage import auth, subscription_allowlist as lists, subscription_login as login
from manage import subscription_owner as owner


def sql(statement, args=()):
    with psycopg2.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        cur.execute(statement, args)
        return cur.fetchall() if cur.description else None


def rejected(call):
    try:
        call()
    except (lists.AllowlistError, RuntimeError):
        return
    raise AssertionError("operation should have failed closed")


def main():
    auth.MASTER_KEY = "sk-fixture-master"
    secret = "sk-hotlist-fixture"
    token = hashlib.sha256(secret.encode()).hexdigest()
    reference = hashlib.sha256(token.encode()).hexdigest()
    slug = "gpt-fixture-a"
    public = lists.PREFIX + slug
    seed = ({reference: "fixture-key"}, [slug])
    blue = lists.PgAllowlist(seed=seed)
    green = lists.PgAllowlist(seed=seed)
    assert blue.cached().subjects == seed[0]
    assert green.cached().subjects == seed[0]
    blue.remove_key(reference, "master")
    assert not green.cached().subjects, "revocation must cross pods before TTL expiry"
    assert not lists.PgAllowlist(seed=seed).cached().subjects
    print("CHECK hotlist_revoke_cross_pod_seed_once")

    green.read()
    with patch.object(green, "_connect", side_effect=RuntimeError("fixture database failure")):
        rejected(green.cached)
    print("CHECK hotlist_database_failure_closed")

    sql('CREATE TABLE public."LiteLLM_UserTable" (user_id TEXT PRIMARY KEY, user_role TEXT)')
    sql('CREATE TABLE public."LiteLLM_VerificationToken" '
        '(token TEXT PRIMARY KEY, key_alias TEXT, user_id TEXT, models TEXT[], blocked BOOLEAN, expires TIMESTAMPTZ)')
    sql('INSERT INTO public."LiteLLM_UserTable" VALUES (%s, %s)', ("fixture-admin", "proxy_admin"))
    for label, models, blocked, expiry, user in (
        ("valid", [public], False, None, "fixture"),
        ("wide", [], False, None, "fixture"),
        ("wildcard", [lists.PREFIX + "*"], False, None, "fixture"),
        ("mixed", [public, "legacy"], False, None, "fixture"),
        ("all-proxy", [public, "all-proxy-models"], False, None, "fixture"),
        ("all-team", [public, "all-team-models"], False, None, "fixture"),
        ("normal-wildcard", [public, "legacy-*"], False, None, "fixture"),
        ("internal-provider", [public, "chatgpt/gpt-fixture-a"], False, None, "fixture"),
        ("internal-deployment", [public, "subscription-owner-4002-fixture"], False, None, "fixture"),
        ("blocked", [public], True, None, "fixture"),
        ("expired", [public], False, "2000-01-01", "fixture"),
        ("admin", [public], False, None, "fixture-admin"),
        ("master", [public], False, None, "fixture"),
    ):
        stored = token if label == "valid" else hashlib.sha256(label.encode()).hexdigest()
        if label == "master":
            stored = hashlib.sha256(auth.MASTER_KEY.encode()).hexdigest()
        sql('INSERT INTO public."LiteLLM_VerificationToken" VALUES (%s,%s,%s,%s,%s,%s)',
            (stored, label, user, models, blocked, expiry))
    for candidate in blue.candidates():
        if candidate["label"] in ("valid", "mixed"):
            blue.add_key(candidate["ref"], "master")
        else:
            rejected(lambda: blue.add_key(candidate["ref"], "master"))
    rejected(lambda: blue.add_key("f" * 64, "master"))
    assert reference in green.cached().subjects
    assert all(token not in json.dumps(row) and reference not in json.dumps(row) for row in blue.audit_rows())
    catalog = [{"slug": slug, "visibility": "list", "supported_in_api": True}]
    blue.remove_model(slug, "master")
    assert not green.cached().models
    rejected(lambda: blue.add_model("gpt-invented", catalog, "master"))
    rejected(lambda: blue.add_model("codex-not-gpt", catalog, "master"))
    blue.add_model(slug, catalog, "master")
    assert green.cached().models == (slug,)
    print("CHECK hotlist_candidate_model_validation_audit")

    app = FastAPI()
    app.state.subscription_allowlist = blue
    app.include_router(login.router)
    admin = TestClient(app, cookies={auth.COOKIE_NAME: auth.sign_session(int(time.time()) + 600)})
    anonymous = TestClient(app, follow_redirects=False)
    endpoint = "/manage/api/subscription/allowlist"
    assert anonymous.get(endpoint).status_code == 302
    payload = {"action": "remove_key", "ref": reference}
    assert anonymous.post(endpoint, json=payload).status_code == 302
    assert admin.post(endpoint, json=payload, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert admin.post(endpoint, json=payload, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert admin.get(endpoint).status_code == 200
    assert admin.post(endpoint, json={"action": "invalid"}, headers={"Origin": "https://testserver",
        "X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin"}).status_code == 400
    assert admin.post(endpoint, json={"action": "add_key", "ref": "f" * 64}).status_code in (400, 404)
    print("CHECK hotlist_master_session_same_origin")

    current = UserAPIKeyAuth(api_key=token, models=[public])
    current.via_virtual_key = True

    async def authenticate(request: Request):
        return current

    async def native_route(data, router, user_model, route_type, identity):
        if data["model"] == "legacy":
            assert owner.permit.get() is None
            assert router is None
            assert identity.aliases == {"friendly": "legacy"}
        return {"allowed": True}

    async def native_models(**kwargs):
        identity = kwargs["user_api_key_dict"]
        return list(identity.models) + list((identity.aliases or {}).keys())

    app = FastAPI()
    with patch.object(owner, "user_api_key_auth", authenticate), patch.object(owner, "OwnerRouter"), \
            patch.object(owner.processing, "route_request", native_route), \
            patch.object(owner.proxy_utils, "get_available_models_for_user", native_models):
        owner.install(app, object(), policy=green)

        @app.post("/v1/responses")
        async def respond(request: Request, identity=Depends(authenticate)):
            return await owner.processing.route_request(await request.json(), None, None, "aresponses", identity)

        @app.get("/v1/models")
        async def discovery(identity=Depends(authenticate)):
            return await owner.proxy_utils.get_available_models_for_user(user_api_key_dict=identity)

        client = TestClient(app, headers={"Authorization": "Bearer " + secret})

        def call():
            return client.post("/v1/responses", json={"model": public, "input": "fixture"}).status_code

        assert call() == 200
        sql('UPDATE public."LiteLLM_VerificationToken" SET blocked = TRUE WHERE token = %s', (token,))
        assert call() == 403, "native cached identity must not bypass current blocked state"
        sql('UPDATE public."LiteLLM_VerificationToken" SET blocked = FALSE WHERE token = %s', (token,))
        sql('UPDATE public."LiteLLM_VerificationToken" SET models = %s WHERE token = %s', ([], token))
        assert call() == 403, "native cached models must not bypass current unlimited key"
        sql('UPDATE public."LiteLLM_VerificationToken" SET models = %s, expires = %s WHERE token = %s',
            ([public], "2000-01-01", token))
        assert call() == 403
        sql('UPDATE public."LiteLLM_VerificationToken" SET expires = NULL, user_id = %s WHERE token = %s',
            ("fixture-admin", token))
        assert call() == 403
        sql('UPDATE public."LiteLLM_VerificationToken" SET user_id = %s WHERE token = %s', ("fixture", token))
        assert call() == 200
        other_slug = "gpt-fixture-b"
        blue.add_model(other_slug, [{"slug": other_slug, "visibility": "list", "supported_in_api": True}], "master")
        assert client.get("/v1/models").json() == [public]
        assert client.post("/v1/responses", json={"model": lists.PREFIX + other_slug, "input": "fixture"}).status_code == 403
        blue.remove_model(other_slug, "master")
        blue.remove_key(reference, "master")
        assert call() == 403
        blue.add_key(reference, "master")
        assert call() == 200
        blue.remove_model(slug, "master")
        assert call() == 403
        assert client.get("/v1/models").json() == []
        blue.add_model(slug, catalog, "master")
        assert call() == 200
        with patch.object(green, "_connect", side_effect=RuntimeError("DB down")):
            assert call() == 403
        current = current.model_copy(update={"models": [public, "legacy"], "aliases": {"friendly": "legacy"}})
        sql('UPDATE public."LiteLLM_VerificationToken" SET models = %s WHERE token = %s',
            ([public, "legacy"], token))
        assert call() == 200, "registered explicit mixed key retains subscription access"
        assert set(client.get("/v1/models").json()) == {public, "legacy", "friendly"}
        assert client.post("/v1/responses", json={"model": "legacy", "input": "fixture"}).status_code == 200
        for forbidden in ("chatgpt/" + slug, owner.DEPLOYMENT_PREFIX + "-" + slug,
                          lists.PREFIX + "gpt-unlisted"):
            assert client.post("/v1/responses", json={"model": forbidden, "input": "fixture"}).status_code == 403
        previous = current
        current = current.model_copy(update={"aliases": {"friendly": public}})
        assert client.post("/v1/responses", json={"model": "friendly", "input": "fixture"}).status_code == 403
        assert "friendly" not in client.get("/v1/models").json()
        current = previous
        blue.remove_key(reference, "master")
        assert call() == 403
        assert client.get("/v1/models").json() == ["legacy", "friendly"]
        assert client.post("/v1/responses", json={"model": "legacy", "input": "fixture"}).status_code == 200
        blue.add_key(reference, "master")
        sql('UPDATE public."LiteLLM_VerificationToken" SET models = %s WHERE token = %s', (["legacy"], token))
        assert call() == 403, "current PG membership must intersect cached mixed identity"
        sql('UPDATE public."LiteLLM_VerificationToken" SET models = %s WHERE token = %s',
            ([public, "legacy"], token))
        with patch.object(green, "_connect", side_effect=RuntimeError("DB down")):
            assert call() == 403
            assert client.post("/v1/responses", json={"model": "legacy", "input": "fixture"}).status_code == 200
        print("CHECK hotlist_mixed_native_routes_discovery_aliases_revocation")
        for changes in ({"api_key": LITELLM_PROXY_MASTER_KEY_ALIAS}, {"models": []},
                        {"models": [public, "all-proxy-models"]}, {"blocked": True},
                        {"user_role": "proxy_admin"}, {"token": "0" * 64}, {"via_virtual_key": False}):
            previous = current
            current = current.model_copy(update=changes)
            assert call() == 403
            current = previous
        current = current.model_copy(update={"models": ["legacy"]})
        with patch.object(green, "_connect", side_effect=RuntimeError("DB down")):
            assert client.post("/v1/responses", json={"model": "legacy", "input": "fixture"}).status_code == 200
            current = current.model_copy(update={"models": ["legacy", public]})
            assert client.post("/v1/responses", json={"model": "legacy", "input": "fixture"}).status_code == 200
    print("CHECK hotlist_live_authorization_add_revoke_fail_closed")


if __name__ == "__main__":
    main()

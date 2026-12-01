"""PG-backed owner store + admin login router against a private, throwaway PG."""

import base64
import concurrent.futures
import io
import json
import logging
import os
import threading
import time
from contextlib import redirect_stdout
from unittest.mock import patch

os.environ["GATEWAY_MASTER_KEY"] = "sk-fixture-master"

import httpx
import psycopg2
from fastapi import FastAPI
from fastapi.testclient import TestClient
from litellm.llms.chatgpt import authenticator as native
from litellm.llms.custom_httpx.http_handler import HTTPHandler

from manage import auth, subscription_login, subscription_pgstore as pg

SECRETS = ["fixture-access-old", "fixture-refresh-old", "fixture-refresh-new", "UCODE-1234", "fixture-auth-code"]


def jwt(exp, tag):
    claims = {"exp": exp, "tag": tag, "https://api.openai.com/auth": {"chatgpt_account_id": "acct-fixture"}}
    return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"


def row():
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    with conn, conn.cursor() as cur:
        cur.execute("SELECT state, record_encrypted, generation FROM manage.subscription_owner WHERE id=1")
        r = cur.fetchone()
    conn.close()
    return r


def denied(fn):
    try:
        fn()
    except RuntimeError:
        return True
    return False


def main():
    log = io.StringIO()
    logging.getLogger().addHandler(logging.StreamHandler(log))
    out = io.StringIO()
    with redirect_stdout(out):
        # Disabled/prepared state: fail closed, no row created by readers.
        assert pg.status() == {"state": "absent", "logged_in": False}
        store_a, store_b = pg.PgOwnerStore(), pg.PgOwnerStore()  # two pods
        assert denied(store_a.get_access_token)

        # Admin router: no session -> redirect, never reaches handlers.
        app = FastAPI()
        app.include_router(subscription_login.router)
        anon = TestClient(app, follow_redirects=False)
        for method, path in (("POST", "/manage/api/subscription/login"), ("GET", "/manage/api/subscription/status"),
                             ("POST", "/manage/api/subscription/disable"), ("GET", "/manage/subscription")):
            assert anon.request(method, path).status_code == 302, path
        forged = TestClient(app, follow_redirects=False, cookies={auth.COOKIE_NAME: "x.y"})
        assert forged.post("/manage/api/subscription/login").status_code == 302
        bearer = TestClient(app, follow_redirects=False)
        assert bearer.post("/manage/api/subscription/login",
                           headers={"Authorization": "Bearer sk-fixture-master"}).status_code == 302
        admin = TestClient(app, follow_redirects=False,
                           cookies={auth.COOKIE_NAME: auth.sign_session(int(time.time()) + 600)})

        for site in ("same-site", "cross-site"):
            assert admin.post("/manage/api/subscription/disable", headers={"Sec-Fetch-Site": site}).status_code == 403
        assert pg.status()["state"] == "absent"  # refused before any write

        # Device-code failures: classified, secret-free detail in response and server log.
        import socket
        import ssl
        req = httpx.Request("POST", native.CHATGPT_DEVICE_CODE_URL)

        def connect_error(cause):
            def fail(request):
                try:
                    raise cause
                except Exception as exc:  # noqa: BLE001 - mimic httpcore chaining
                    raise httpx.ConnectError("fixture-refresh-old connect failed", request=request) from exc
            return fail

        def raise_(exc):
            def fail(request):
                raise exc
            return fail

        cases = [
            (connect_error(socket.gaierror(-2, "Name or service not known")), "network/dns"),
            (connect_error(ssl.SSLError(1, "fixture-refresh-old")), "network/tls"),
            (connect_error(ConnectionRefusedError(111, "refused")), "network/connect"),
            (raise_(httpx.ProxyError("fixture-refresh-old", request=req)), "network/proxy"),
            (raise_(httpx.ConnectTimeout("t", request=req)), "timeout"),
            (raise_(httpx.ReadTimeout("t", request=req)), "timeout"),
            (lambda request: httpx.Response(403, text="<html>cloudflare fixture-refresh-old</html>"), "rejected/http-403"),
            (lambda request: httpx.Response(200, json={"user_code": "UCODE-1234"}), "invalid-response"),
        ]
        for handler, kind in cases:
            log.truncate(0)
            log.seek(0)
            # Wrapped in litellm's HTTPHandler so its Timeout/masked-status wrapping is exercised.
            with httpx.Client(transport=httpx.MockTransport(handler)) as client, \
                    patch.object(native, "_get_httpx_client", return_value=HTTPHandler(client=client)):
                r = admin.post("/manage/api/subscription/login")
            assert r.status_code == 502, (kind, r.status_code)
            assert r.json()["detail"] == "device code request failed: " + kind, (kind, r.json())
            assert "kind=" + kind in log.getvalue(), (kind, log.getvalue())
            assert subscription_login._flow["state"] == "idle"  # retry allowed
            assert not any(s in r.text or s in log.getvalue() for s in SECRETS), kind

        polls = []
        exchanges = []
        access = jwt(time.time() + 3600, "old").replace("h.", "fixture-access-old.", 1)

        def upstream(request):
            url = str(request.url)
            if url == native.CHATGPT_DEVICE_CODE_URL:
                return httpx.Response(200, json={"device_auth_id": "dev-1", "user_code": "UCODE-1234", "interval": 5})
            if url == native.CHATGPT_DEVICE_TOKEN_URL:
                polls.append(1)
                return httpx.Response(200, json={"authorization_code": "fixture-auth-code",
                                                 "code_challenge": "c", "code_verifier": "v"})
            assert url == native.CHATGPT_OAUTH_TOKEN_URL
            exchanges.append(request.content)
            if b"refresh_token" in request.content and b"grant_type" in request.content:
                body = json.loads(request.content)
                assert body["refresh_token"] == "fixture-refresh-old"
                time.sleep(0.05)
                new = jwt(time.time() + 3600, "new")
                return httpx.Response(200, json={"access_token": new, "id_token": new,
                                                 "refresh_token": "fixture-refresh-new"})
            return httpx.Response(200, json={"access_token": access, "id_token": access,
                                             "refresh_token": "fixture-refresh-old"})

        with httpx.Client(transport=httpx.MockTransport(upstream)) as client, \
                patch.object(native, "_get_httpx_client", return_value=client):
            r = admin.post("/manage/api/subscription/login")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            assert r.json() == {"verify_url": "https://auth.openai.com/codex/device", "user_code": "UCODE-1234"}
            assert admin.post("/manage/api/subscription/login").status_code in (409,)  # pending or active
            for _ in range(100):
                if subscription_login._flow["state"] != "pending":
                    break
                time.sleep(0.05)
            assert subscription_login._flow["state"] == "done"
            st = admin.get("/manage/api/subscription/status")
            assert st.json()["state"] == "ready" and st.json()["logged_in"]
            assert not any(s in st.text for s in SECRETS)
            state, enc, gen = row()
            assert state == "ready" and gen == 1 and not any(s in enc for s in SECRETS)
            assert admin.post("/manage/api/subscription/login").status_code == 409  # cannot overwrite
            assert denied(lambda: pg.store_login({}))
            other = {"access_token": "a", "id_token": "i", "refresh_token": "r", "account_id": "acct-other",
                     "expires_at": time.time() + 3600}
            assert denied(lambda: pg.store_login(other)) and row()[1] == enc  # ready row never overwritten

            # Valid credential: served without exchange.
            assert store_a.get_access_token() == access and store_b.get_account_id() == "acct-fixture"
            n = len(exchanges)

            # Expire it; 12 concurrent callers over two "pods" -> exactly one refresh.
            conn = psycopg2.connect(os.environ["DATABASE_URL"])
            rec = json.loads(pg.secrets_store.decrypt(enc))
            rec["expires_at"] = 1
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE manage.subscription_owner SET record_encrypted=%s WHERE id=1",
                            (pg.secrets_store.encrypt(json.dumps(rec)),))
            conn.close()
            store_b.lock_key = pg.LOCK_KEY + 1  # pooler/split-lock: row state alone must still serialize
            barrier = threading.Barrier(12)

            def call(i):
                barrier.wait()
                try:
                    return (store_a if i % 2 else store_b).get_access_token()
                except RuntimeError:
                    return None  # split-lock loser fails closed instead of re-spending

            with concurrent.futures.ThreadPoolExecutor(12) as pool:
                tokens = list(pool.map(call, range(12)))
            assert len(exchanges) == n + 1, len(exchanges) - n
            assert {t for t in tokens if t} <= {tokens[-1]} or len({t for t in tokens if t}) == 1
            assert any(tokens) and access not in tokens
            state, enc, gen = row()
            assert gen == 2  # successful refresh advances generation
            assert state == "ready" and json.loads(pg.secrets_store.decrypt(enc))["refresh_token"] == "fixture-refresh-new"

            # Forced interleaving under a split lock: another pod marks 'refreshing' right after
            # this one read 'ready' (same generation). The stale reader must not exchange.
            rec = json.loads(pg.secrets_store.decrypt(enc))
            rec["expires_at"] = 1
            conn = psycopg2.connect(os.environ["DATABASE_URL"])
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE manage.subscription_owner SET record_encrypted=%s WHERE id=1",
                            (pg.secrets_store.encrypt(json.dumps(rec)),))
            native_decrypt = pg.secrets_store.decrypt

            def racing_decrypt(token):
                with conn, conn.cursor() as cur:
                    cur.execute("UPDATE manage.subscription_owner SET state='refreshing' WHERE id=1")
                return native_decrypt(token)

            n = len(exchanges)
            with patch.object(pg.secrets_store, "decrypt", racing_decrypt):
                assert denied(store_b.get_access_token)
            assert len(exchanges) == n
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE manage.subscription_owner SET state='ready' WHERE id=1")
            conn.close()
            enc = row()[1]

            # Ambiguous refresh failure: locked out, never re-spends the token.
            rec = json.loads(pg.secrets_store.decrypt(enc))
            rec["expires_at"] = 1
            conn = psycopg2.connect(os.environ["DATABASE_URL"])
            with conn, conn.cursor() as cur:
                cur.execute("UPDATE manage.subscription_owner SET record_encrypted=%s WHERE id=1",
                            (pg.secrets_store.encrypt(json.dumps(rec)),))
            conn.close()
            n = len(exchanges)
            with patch.object(native.Authenticator, "_refresh_tokens", side_effect=RuntimeError("fixture-refresh-new")):
                try:
                    store_a.get_access_token()
                except RuntimeError as exc:
                    assert "fixture" not in str(exc) and exc.__cause__ is None
                else:
                    raise AssertionError("refresh failure accepted")
            assert row()[0] == "refreshing"
            assert denied(store_b.get_access_token) and len(exchanges) == n
            assert admin.post("/manage/api/subscription/login").status_code == 409  # still active-ish

            # Disable clears the record; readers fail closed; re-login allowed.
            r = admin.post("/manage/api/subscription/disable")
            assert r.json()["state"] == "disabled" and row()[1] is None
            assert denied(store_a.get_access_token)

    leaked = [s for s in SECRETS if s in log.getvalue() or s in out.getvalue()]
    assert not leaked, "secret material in logs"
    print("RECEIPT " + json.dumps({"pgstore": "pass", "single_refresh_two_stores": True,
                                   "lockout_after_ambiguous_refresh": True, "admin_only": True,
                                   "status_secret_free": True, "log_hits": 0}), flush=True)


main()

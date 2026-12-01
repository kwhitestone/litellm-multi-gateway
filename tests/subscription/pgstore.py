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

SECRETS = ["fixture-access-old", "fixture-refresh-old", "fixture-refresh-new", "UCODE-", "fixture-auth-code"]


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


def sql(stmt):
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    with conn, conn.cursor() as cur:
        cur.execute(stmt)
        r = cur.fetchone() if cur.description else None
    conn.close()
    return r


def wait(cond):
    for _ in range(200):
        if cond():
            return True
        time.sleep(0.05)
    return False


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
            assert admin.get("/manage/api/subscription/status").json()["login_flow"] == "idle"  # retry allowed
            assert not any(s in r.text or s in log.getvalue() for s in SECRETS), kind

        polls = []
        exchanges = []
        codes = []
        authorized = threading.Event()
        access = jwt(time.time() + 3600, "old").replace("h.", "fixture-access-old.", 1)
        subscription_login.POLL_SECONDS = 0.05
        pg.LOGIN_STALE_SECONDS = 1

        def upstream(request):
            url = str(request.url)
            if url == native.CHATGPT_DEVICE_CODE_URL:
                codes.append(f"UCODE-{len(codes) + 1}")
                return httpx.Response(200, json={"device_auth_id": "dev-1", "user_code": codes[-1], "interval": 5})
            if url == native.CHATGPT_DEVICE_TOKEN_URL:
                polls.append(json.loads(request.content)["user_code"])
                if not authorized.is_set() or json.loads(request.content)["user_code"] != codes[-1]:
                    return httpx.Response(404)
                return httpx.Response(200, json={"authorization_code": "fixture-auth-code",
                                                 "code_challenge": "c", "code_verifier": "v"})
            if url.startswith(native.CHATGPT_API_BASE + "/models"):
                assert request.method == "GET" and request.url.params.get("client_version")
                assert request.headers["authorization"] == "Bearer " + access
                assert request.headers["chatgpt-account-id"] == "acct-fixture"
                return httpx.Response(200, json={"models": [
                    {"slug": "gpt-fixture-a", "visibility": "list", "supported_in_api": True, "base_instructions": "x"},
                    {"slug": "gpt-fixture-b", "visibility": "hide", "supported_in_api": False}]})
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

        def status(client=None):
            r = (client or admin).get("/manage/api/subscription/status")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            return r.json()

        with httpx.Client(transport=httpx.MockTransport(upstream)) as client, \
                patch.object(native, "_get_httpx_client", return_value=client):
            r = admin.post("/manage/api/subscription/login")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            j = r.json()
            assert j["verify_url"] == "https://auth.openai.com/codex/device" and j["user_code"] == "UCODE-1"
            assert 890 < j["expires_in"] <= 900, j

            # Visible any time: status (refresh / other browser / other pod = fresh client, PG only).
            st = status()
            assert st["login_flow"] == "pending" and st["user_code"] == "UCODE-1", st
            assert st["verify_url"] == j["verify_url"] and 0 < st["expires_in"] <= 900
            other_app = FastAPI()
            other_app.include_router(subscription_login.router)
            other = TestClient(other_app, follow_redirects=False, cookies=dict(admin.cookies))
            assert status(other)["user_code"] == "UCODE-1"
            assert anon.get("/manage/api/subscription/status").status_code == 302
            assert admin.get("/manage/api/subscription/status", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
            assert "UCODE" not in (sql("SELECT login_encrypted FROM manage.subscription_owner")[0] or "")
            assert wait(lambda: "UCODE-1" in polls)  # this pod polls the pending code

            # Start again while pending: same code, no new upstream request, no 409.
            r = admin.post("/manage/api/subscription/login")
            assert r.status_code == 200 and r.json()["user_code"] == "UCODE-1" and len(codes) == 1

            # Renew: new code at once; the old one is dropped and no longer polled.
            r = admin.post("/manage/api/subscription/login?renew=true")
            assert r.status_code == 200 and r.json()["user_code"] == "UCODE-2" and status()["user_code"] == "UCODE-2"
            time.sleep(0.3)
            n = polls.count("UCODE-1")
            time.sleep(0.3)
            assert polls.count("UCODE-1") == n and "UCODE-2" in polls

            # Cancel: code gone everywhere, polling stops.
            r = admin.post("/manage/api/subscription/login/cancel")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            st = status(other)
            assert st["login_flow"] == "idle" and "user_code" not in st, st
            assert sql("SELECT login_encrypted FROM manage.subscription_owner")[0] is None
            time.sleep(0.3)
            n = len(polls)
            time.sleep(0.3)
            assert len(polls) == n
            assert admin.post("/manage/api/subscription/login/cancel",
                              headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
            assert anon.post("/manage/api/subscription/login/cancel").status_code == 302

            # Expiry: becomes failed and the code is cleared.
            assert admin.post("/manage/api/subscription/login").json()["user_code"] == "UCODE-3"
            sql("UPDATE manage.subscription_owner SET login_expires = NOW() - INTERVAL '1 second'")
            st = status()
            assert st["login_flow"] == "failed" and "user_code" not in st, st
            assert sql("SELECT login_encrypted FROM manage.subscription_owner")[0] is None

            # Disable also clears a pending login.
            assert admin.post("/manage/api/subscription/login").json()["user_code"] == "UCODE-4"
            assert admin.post("/manage/api/subscription/disable").status_code == 200
            st = status()
            assert st["login_flow"] == "idle" and "user_code" not in st and st["state"] == "disabled", st
            assert admin.get("/manage/api/subscription/models").status_code == 409  # not logged in

            # A login cancelled after authorization but before the write must not become ready.
            assert admin.post("/manage/api/subscription/login").json()["user_code"] == "UCODE-5"
            flow, poller = sql("SELECT login_flow, login_poller FROM manage.subscription_owner")
            admin.post("/manage/api/subscription/login/cancel")
            assert denied(lambda: pg.store_login({"access_token": "a", "id_token": "i", "refresh_token": "r", "account_id": "acct-fixture",
                                            "expires_at": time.time() + 3600}, flow, poller))
            assert row()[0] == "disabled"

            # Network blip while polling keeps the code.
            flaky = {"n": 0}
            native_poll = subscription_login._poll_once

            def blip(device):
                flaky["n"] += 1
                if flaky["n"] == 1:
                    raise httpx.ConnectError("blip")
                return native_poll(device)

            with patch.object(subscription_login, "_poll_once", blip):
                assert admin.post("/manage/api/subscription/login").json()["user_code"] == "UCODE-6"
                assert wait(lambda: flaky["n"] >= 2) and status()["user_code"] == "UCODE-6"
            admin.post("/manage/api/subscription/login/cancel")

            # Pod that started the flow dies (blue/green): another pod's status read takes over polling.
            assert admin.post("/manage/api/subscription/login").json()["user_code"] == "UCODE-7"
            sql("UPDATE manage.subscription_owner SET login_poller = 'dead-pod', login_beat = NOW() - INTERVAL '1 hour'")
            time.sleep(0.3)  # local poller notices it lost ownership
            authorized.set()
            assert status(other)["user_code"] == "UCODE-7"  # takeover claim
            assert wait(lambda: status()["login_flow"] == "done")
            st = admin.get("/manage/api/subscription/status")
            assert st.json()["state"] == "ready" and st.json()["logged_in"]
            assert not any(s in st.text for s in SECRETS)
            state, enc, gen1 = row()
            assert state == "ready" and gen1 == 2 and not any(s in enc for s in SECRETS)  # disable(1) + login(2)
            assert "user_code" not in st.json() and st.json()["login_flow"] == "done"
            assert admin.post("/manage/api/subscription/login").status_code == 409  # cannot overwrite
            assert denied(lambda: pg.store_login({}))
            other = {"access_token": "a", "id_token": "i", "refresh_token": "r", "account_id": "acct-other",
                     "expires_at": time.time() + 3600}
            assert denied(lambda: pg.store_login(other)) and row()[1] == enc  # ready row never overwritten

            # Valid credential: served without exchange.
            assert store_a.get_access_token() == access and store_b.get_account_id() == "acct-fixture"
            # Real model list of the logged-in account: admin only, slugs + flags, no secrets.
            r = admin.get("/manage/api/subscription/models")
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
            assert r.json() == {"models": [
                {"slug": "gpt-fixture-a", "visibility": "list", "supported_in_api": True},
                {"slug": "gpt-fixture-b", "visibility": "hide", "supported_in_api": False}]}, r.json()
            assert not any(s in r.text for s in SECRETS) and access not in r.text
            assert anon.get("/manage/api/subscription/models").status_code == 302
            assert admin.get("/manage/api/subscription/models", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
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
            assert gen == gen1 + 1  # successful refresh advances generation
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

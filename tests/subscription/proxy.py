"""SUBSCRIPTION_HTTPS_PROXY reaches login, refresh and inference only; unset changes nothing.

usage: proxy.py set|unset|socks   (offline: an in-process CONNECT proxy records targets and refuses them)
"""

import asyncio
import io
import logging
import os
import socket
import sys
import threading
from types import SimpleNamespace
from uuid import uuid4

MODE = sys.argv[1]
targets = []
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(16)
PORT = srv.getsockname()[1]
ADDR = f"127.0.0.1:{PORT}"


def proxy_loop():
    while True:
        conn, _ = srv.accept()
        with conn:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                head += chunk
            targets.append(head.split(b"\r\n", 1)[0].decode())
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")


threading.Thread(target=proxy_loop, daemon=True).start()
os.environ["GATEWAY_MASTER_KEY"] = "sk-fixture-master"
if MODE == "set":
    os.environ["SUBSCRIPTION_HTTPS_PROXY"] = ADDR  # bare host:port -> http://
elif MODE == "socks":
    sys.modules["socksio"] = None  # exercise optional dependency failure even when installed
    os.environ["SUBSCRIPTION_HTTPS_PROXY"] = "socks5h://" + ADDR

log = io.StringIO()
logging.getLogger().addHandler(logging.StreamHandler(log))
logging.getLogger().setLevel(logging.INFO)

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from litellm.llms.chatgpt import authenticator as native  # noqa: E402
from litellm.llms.custom_httpx import http_handler  # noqa: E402

original = native._get_httpx_client
from manage import auth, subscription_login, subscription_pgstore as pg  # noqa: E402
from manage.subscription_owner import CredentialLease, credential, permit  # noqa: E402
from manage.subscription_store import AccessSnapshot  # noqa: E402
from manage.subscription_transport import OwnerHTTP  # noqa: E402

pg.status = lambda: {"state": "absent", "logged_in": False}  # login gate only; no PG needed here
pg.login_view = lambda: {"login_flow": "idle"}
app = FastAPI()
app.include_router(subscription_login.router)
admin = TestClient(app, base_url="https://fixture")
import time  # noqa: E402
admin.cookies.set(auth.COOKIE_NAME, auth.sign_session(int(time.time()) + 600))


def login():
    r = admin.post("/manage/api/subscription/login")
    assert r.status_code == 502, r.status_code
    return r.json()["detail"]


def refresh():
    try:
        subscription_login._DeviceLogin()._refresh_tokens("fixture-refresh")
    except Exception:  # noqa: BLE001
        return
    raise AssertionError("refresh unexpectedly succeeded")


async def infer():
    grant_token = permit.set(SimpleNamespace(request_id=str(uuid4())))
    token = credential.set(CredentialLease(AccessSnapshot("fixture-access", "acct-fixture")))
    try:
        await OwnerHTTP().post("https://chatgpt.com/backend-api/codex/responses", headers={}, timeout=5,
                               stream=True, json={"model": "gpt-fixture"})
    except httpx.ConnectError:
        return
    finally:
        credential.reset(token)
        permit.reset(grant_token)
    raise AssertionError("inference unexpectedly succeeded")


async def other_backend():
    # Ordinary LiteLLM clients (Claude/outsourcing/zai) must not see the subscription proxy.
    try:
        await http_handler.AsyncHTTPHandler(timeout=3).post("https://api.anthropic.com/v1/messages", json={})
    except Exception:  # noqa: BLE001 - offline: direct connect fails
        pass
    try:
        http_handler._get_httpx_client().post("https://open.bigmodel.cn/api", json={})
    except Exception:  # noqa: BLE001
        pass


detail = login()
refresh()
asyncio.run(infer())
asyncio.run(other_backend())
for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
    assert name not in os.environ, name  # never a process-wide proxy

if MODE == "set":
    assert native._get_httpx_client is not original
    assert http_handler._get_httpx_client is not native._get_httpx_client
    assert targets == ["CONNECT auth.openai.com:443 HTTP/1.1", "CONNECT auth.openai.com:443 HTTP/1.1",
                       "CONNECT chatgpt.com:443 HTTP/1.1"], targets
    assert detail == "device code request failed: via-proxy/network/proxy", detail
elif MODE == "socks":
    # Image without socksio: fail closed, nothing sent, distinct category.
    assert detail == "device code request failed: proxy/misconfigured", detail
    assert targets == [], targets
    assert "subscription proxy unusable kind=" in log.getvalue()
else:
    assert native._get_httpx_client is original
    assert targets == [], targets
    assert not detail.startswith("device code request failed: via-proxy"), detail
assert str(PORT) not in log.getvalue() and str(PORT) not in detail, "proxy address leaked"
print("CHECK proxy_" + MODE)

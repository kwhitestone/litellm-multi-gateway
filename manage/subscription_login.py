"""Admin-only device-code login for the subscription owner credential.

Only a master manage session can start, see status or disable. The password is
entered only on the official OpenAI page; this service shows the official URL and
the one-time user code in the start response alone (never in status or logs).
Tokens never leave the process except encrypted into PG.
"""

import logging
import socket
import ssl
import threading

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from litellm.llms.chatgpt.authenticator import Authenticator
from litellm.llms.chatgpt.common_utils import CHATGPT_DEVICE_VERIFY_URL

from . import auth, subscription_pgstore as pgstore, subscription_proxy

def same_origin(request: Request):
    # SameSite=lax still admits sibling subdomains; browsers always send Sec-Fetch-Site.
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        raise HTTPException(403, "cross-site request refused")


subscription_proxy.install()  # login + refresh egress; no-op without SUBSCRIPTION_HTTPS_PROXY
router = APIRouter(prefix="/manage", dependencies=[Depends(auth.require_session), Depends(same_origin)])
NO_STORE = {"Cache-Control": "no-store"}
_lock = threading.Lock()
_flow = {"state": "idle"}  # idle | pending | failed | done; never holds secrets for status


log = logging.getLogger(__name__)


def _failure_kind(exc):
    """Secret-free category; with a subscription proxy, network/timeout failures are tagged via-proxy/."""
    kind, chain = _base_kind(exc)
    if subscription_proxy.url() and kind.startswith(("network/", "timeout")):
        kind = "via-proxy/" + kind
    return kind, chain


def _base_kind(exc):
    """Secret-free category for a device-code failure; never uses exception messages."""
    chain = []
    while exc is not None and exc not in chain:  # native re-raises inside except: original is __context__
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    for kind, types in (("network/dns", socket.gaierror), ("network/tls", ssl.SSLError),
                        ("timeout", httpx.TimeoutException)):
        if any(isinstance(e, types) for e in chain):
            return kind, chain
    if any(isinstance(e, subscription_proxy.ProxyConfigError) for e in chain):
        return "proxy/misconfigured", chain
    for e in chain:
        if isinstance(e, httpx.HTTPStatusError):
            return f"rejected/http-{e.response.status_code}", chain
    if any(isinstance(e, httpx.ProxyError) for e in chain):
        return "network/proxy", chain
    if any(isinstance(e, (httpx.TransportError, OSError)) for e in chain):
        return "network/connect", chain
    return "invalid-response", chain


class _DeviceLogin(Authenticator):
    def __init__(self):  # no HOME token directory
        pass


def _complete(native, device):
    try:
        record = native._build_auth_record(
            native._exchange_code_for_tokens(native._poll_for_authorization_code(device))
        )
        pgstore.store_login(record)
        state = "done"
    except Exception:  # noqa: BLE001 - native errors may echo upstream payloads
        state = "failed"
    with _lock:
        _flow["state"] = state


@router.post("/api/subscription/login")
def start_login():
    with _lock:
        if _flow["state"] == "pending":
            raise HTTPException(409, "login already pending")
        if pgstore.status()["state"] in ("ready", "refreshing"):
            raise HTTPException(409, "subscription active; disable first")
        native = _DeviceLogin()
        try:
            device = native._request_device_code()
        except Exception as exc:  # noqa: BLE001 - native messages may echo upstream payloads
            kind, chain = _failure_kind(exc)
            log.warning("subscription device code request failed kind=%s chain=%s",
                        kind, "<-".join(type(e).__name__ for e in chain))
            raise HTTPException(502, "device code request failed: " + kind) from None
        _flow["state"] = "pending"
    threading.Thread(target=_complete, args=(native, device), daemon=True).start()
    return JSONResponse({"verify_url": CHATGPT_DEVICE_VERIFY_URL, "user_code": device["user_code"]},
                        headers=NO_STORE)


@router.get("/api/subscription/status")
def login_status():
    with _lock:
        flow = _flow["state"]
    return JSONResponse({**pgstore.status(), "login_flow": flow}, headers=NO_STORE)


@router.post("/api/subscription/disable")
def disable():
    pgstore.disable()
    return JSONResponse(pgstore.status(), headers=NO_STORE)


PAGE = """<!doctype html><meta charset=utf-8><title>订阅登录</title>
<h3>订阅 owner 登录（仅管理员）</h3><pre id=s>…</pre>
<button onclick=go()>开始设备码登录</button> <button onclick=off()>停用</button>
<p id=c></p>
<script>
async function st(){let r=await fetch('/manage/api/subscription/status');s.textContent=JSON.stringify(await r.json(),null,1)}
async function go(){let r=await fetch('/manage/api/subscription/login',{method:'POST'});let j=await r.json();
 if(!r.ok){c.textContent=j.detail;return}
 let a=document.createElement('a');a.href=j.verify_url;a.target='_blank';a.rel='noopener';a.textContent=j.verify_url;
 c.replaceChildren('1) 打开官方页面 ',a,' 2) 输入一次性代码（勿外传）: ',Object.assign(document.createElement('b'),{textContent:j.user_code}))}
async function off(){if(confirm('停用并清除订阅凭据？'))await fetch('/manage/api/subscription/disable',{method:'POST'});st()}
st();setInterval(st,5000)
</script>"""


@router.get("/subscription", response_class=HTMLResponse)
def page():
    return HTMLResponse(PAGE, headers=NO_STORE)

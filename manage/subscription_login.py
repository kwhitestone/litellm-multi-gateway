"""Admin-only device-code login for the subscription owner credential.

Only a master manage session can start, see status or disable. The password is
entered only on the official OpenAI page; this service shows the official URL and
the one-time user code to master sessions only (start + status; never in logs or audit). The pending code
lives encrypted in the shared PG row, so it survives page reloads, browsers and pod switches; one flow id
there means at most one active login across blue/green pods.
Tokens never leave the process except encrypted into PG.
"""

import logging
import socket
import ssl
import threading
import time
import uuid
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from litellm.llms.chatgpt import authenticator as native_auth
from litellm.llms.chatgpt.authenticator import DEVICE_CODE_TIMEOUT_SECONDS, Authenticator
from litellm.llms.chatgpt.common_utils import (CHATGPT_API_BASE, CHATGPT_DEVICE_TOKEN_URL, CHATGPT_DEVICE_VERIFY_URL,
                                               get_chatgpt_default_headers)

from . import auth, subscription_pgstore as pgstore, subscription_proxy
from .subscription_allowlist import AllowlistError
from . import subscription_usage

subscription_proxy.install()  # login + refresh egress; no-op without SUBSCRIPTION_HTTPS_PROXY
router = APIRouter(prefix="/manage", dependencies=[Depends(auth.require_session), Depends(auth.same_origin)])
NO_STORE = {"Cache-Control": "no-store"}
_lock = threading.Lock()  # serializes start/renew within this pod; PG arbitrates across pods
POLL_SECONDS = 5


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


def _poll_once(device):
    """One device-token poll (same request as the native loop). Code data, or None while unauthorized."""
    try:
        resp = native_auth._get_httpx_client().post(  # module lookup: honours the subscription proxy
            CHATGPT_DEVICE_TOKEN_URL, json={"device_auth_id": device["device_auth_id"], "user_code": device["user_code"]})
        resp.raise_for_status()  # litellm's HTTPHandler already raises; plain httpx clients do here
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404):  # not authorized yet
            return None
        raise
    data = resp.json()
    if all(k in data for k in ("authorization_code", "code_challenge", "code_verifier")):
        return data
    return None


def _run(device, flow, poller):
    """Polls until authorized, cancelled, replaced, expired or taken over (heartbeat guard in PG)."""
    try:
        while pgstore.beat_login(flow, poller):
            try:
                code = _poll_once(device)
            except httpx.TransportError:  # a network blip must not kill a code the admin may be typing
                code = None
            if code is not None:
                native = _DeviceLogin()
                pgstore.store_login(native._build_auth_record(native._exchange_code_for_tokens(code)), flow, poller)
                return
            time.sleep(POLL_SECONDS)
        pgstore.login_view()  # expired while we polled: mark failed and drop the code
    except Exception as exc:  # noqa: BLE001 - native errors may echo upstream payloads
        log.warning("subscription device login failed kind=%s", _failure_kind(exc)[0])
        try:
            pgstore.end_login(flow, "failed")
        except Exception:  # noqa: BLE001
            pass


def _spawn(device, flow, poller):
    threading.Thread(target=_run, args=(device, flow, poller), daemon=True).start()


def _view():
    """Pending login for the page; resumes polling here if the polling pod went away."""
    view = pgstore.login_view()
    if view.get("_stale"):
        poller = uuid.uuid4().hex
        if pgstore.beat_login(view["_flow"], poller, takeover=True):
            _spawn(view["_device"], view["_flow"], poller)
    out = {k: v for k, v in view.items() if not k.startswith("_")}
    if out["login_flow"] == "pending":
        out["verify_url"] = CHATGPT_DEVICE_VERIFY_URL
    return out


def _code(view):
    if view["login_flow"] != "pending":
        raise HTTPException(409, "login state changed; reload")
    return JSONResponse({k: view[k] for k in ("verify_url", "user_code", "expires_in")}, headers=NO_STORE)


@router.post("/api/subscription/login")
def start_login(renew: bool = False):
    """Shows the pending code if there is one; renew=true replaces it with a fresh one at once."""
    with _lock:
        if pgstore.status()["state"] in ("ready", "refreshing"):
            raise HTTPException(409, "subscription active; disable first")
        view = _view()
        if view["login_flow"] == "pending" and not renew:
            return _code(view)
        try:
            device = _DeviceLogin()._request_device_code()
        except Exception as exc:  # noqa: BLE001 - native messages may echo upstream payloads
            kind, chain = _failure_kind(exc)
            log.warning("subscription device code request failed kind=%s chain=%s",
                        kind, "<-".join(type(e).__name__ for e in chain))
            raise HTTPException(502, "device code request failed: " + kind) from None
        flow, poller = uuid.uuid4().hex, uuid.uuid4().hex
        if pgstore.begin_login(device, flow, poller, DEVICE_CODE_TIMEOUT_SECONDS, replace=renew):
            _spawn(device, flow, poller)
        return _code(_view())  # lost a cross-pod race: show the winner's code


@router.post("/api/subscription/login/cancel")
def cancel_login():
    pgstore.end_login(None, "idle")
    return JSONResponse(_view(), headers=NO_STORE)


@router.get("/api/subscription/status")
def login_status():
    return JSONResponse({**pgstore.status(), **_view()}, headers=NO_STORE)


# shortcut: fixed Codex client version (catalog is filtered by it); bump with the Codex CLI in use.
CODEX_CLIENT_VERSION = "0.167.2"


@router.get("/api/subscription/models")
def models():
    return JSONResponse({"models": model_catalog()}, headers=NO_STORE)


def model_catalog():
    """The logged-in account's real model catalog (slug + flags only); token stays in this process."""
    try:
        snap = pgstore.PgOwnerStore().snapshot()
    except RuntimeError:
        raise HTTPException(409, "subscription credential unavailable (not logged in, locked or DB error)") from None
    headers = {**get_chatgpt_default_headers(snap.access_token, snap.account_id), "accept": "application/json"}
    try:
        resp = native_auth._get_httpx_client().get(  # module lookup: honours the subscription proxy
            CHATGPT_API_BASE + "/models", params={"client_version": CODEX_CLIENT_VERSION}, headers=headers)
        resp.raise_for_status()
        items = resp.json()["models"]
        out = [{k: m.get(k) for k in ("slug", "visibility", "supported_in_api")} for m in items]
    except Exception as exc:  # noqa: BLE001 - upstream bodies may echo account data
        kind = _failure_kind(exc)[0]
        log.warning("subscription model list failed kind=%s", kind)
        raise HTTPException(502, "model list failed: " + kind) from None
    return out


def allowlist_store(request):
    store = getattr(request.app.state, "subscription_allowlist", None)
    if store is None or not hasattr(store, "candidates"):
        raise HTTPException(503, "subscription allowlist requires shared PostgreSQL")
    return store


@router.get("/api/subscription/allowlist")
def allowlist_get(request: Request):
    store = allowlist_store(request)
    try:
        policy = store.read()
        body = {"version": policy.version, "keys": [{"ref": ref, "label": label}
                for ref, label in policy.subjects.items()], "models": policy.models,
                "candidates": store.candidates(), "audit": store.audit_rows()}
    except Exception:
        raise HTTPException(503, "subscription allowlist unavailable") from None
    return JSONResponse(body, headers=NO_STORE)


@router.post("/api/subscription/allowlist")
def allowlist_change(request: Request, data: dict):
    store = allowlist_store(request)
    action = data.get("action")
    ip = request.client.host if request.client else None
    try:
        if action == "add_key" and set(data) == {"action", "ref"}:
            policy = store.add_key(data["ref"], "master-session", ip)
        elif action == "remove_key" and set(data) == {"action", "ref"}:
            policy = store.remove_key(data["ref"], "master-session", ip)
        elif action == "add_model" and set(data) == {"action", "model"}:
            policy = store.add_model(data["model"], model_catalog(), "master-session", ip)
        elif action == "remove_model" and set(data) == {"action", "model"}:
            policy = store.remove_model(data["model"], "master-session", ip)
        else:
            raise AllowlistError("invalid allowlist change")
    except AllowlistError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "subscription allowlist unavailable") from None
    return JSONResponse({"version": policy.version}, headers=NO_STORE)


@router.post("/api/subscription/disable")
def disable():
    pgstore.disable()  # also drops any pending login
    return JSONResponse({**pgstore.status(), **_view()}, headers=NO_STORE)


PAGE = """<!doctype html><meta charset=utf-8><title>订阅登录</title>
<h3>订阅 owner 登录（仅管理员）</h3><pre id=s>…</pre>
<button onclick=go()>开始登录 / 查看设备码</button> <button onclick=go(1)>重新获取设备码</button>
<button onclick=cancel()>取消等待</button> <button onclick=off()>停用</button>
<p id=c></p><p id=e></p>
<script>
let left=0;
function show(j){
 if(j.login_flow!=='pending'||!j.user_code){c.replaceChildren();left=0;return}
 left=j.expires_in;
 let a=document.createElement('a');a.href=j.verify_url;a.target='_blank';a.rel='noopener';a.textContent=j.verify_url;
 c.replaceChildren('1) 打开官方页面 ',a,' 2) 输入一次性代码（勿外传）: ',Object.assign(document.createElement('b'),{textContent:j.user_code}),
  ' 剩余 ',Object.assign(document.createElement('span'),{id:'t'}));tick()}
function tick(){let t=document.getElementById('t');if(t)t.textContent=Math.floor(left/60)+'分'+String(left%60).padStart(2,'0')+'秒'}
async function st(){let r=await fetch('/manage/api/subscription/status');let j=await r.json();
 let {user_code,verify_url,...pub}=j;s.textContent=JSON.stringify(pub,null,1);show(j)}
async function post(u){let r=await fetch(u,{method:'POST'});let j=await r.json();e.textContent=r.ok?'':j.detail;return r.ok}
async function go(renew){if(await post('/manage/api/subscription/login'+(renew?'?renew=true':'')))await st()}
async function cancel(){await post('/manage/api/subscription/login/cancel');st()}
async function off(){if(confirm('停用并清除订阅凭据？'))await post('/manage/api/subscription/disable');st()}
st();setInterval(st,5000);setInterval(()=>{if(left>0){left--;tick();if(!left)st()}},1000)
</script>"""


@router.get("/api/subscription/usage")
def account_usage(refresh: bool = False):
    return JSONResponse(subscription_usage.dashboard(refresh), headers=NO_STORE)


# Realtime observer: short TTL; a read failure surfaces as an explicit error status.
REALTIME_TTL = 3
STALE_GRACE = 7
_realtime_state = {"snapshot": None, "at": 0.0, "error": None, "updated_at": None}


def realtime_projection():
    """Cached cross-pod snapshot; never triggers OAuth or owner refresh."""
    from . import subscription_metrics as metrics
    now = time.monotonic()
    if _realtime_state["snapshot"] is None or now - _realtime_state["at"] >= REALTIME_TTL:
        try:
            snap = metrics.snapshot()
            import datetime
            _realtime_state.update(snapshot=snap, at=now, error=None,
                                   updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
        except Exception:  # noqa: BLE001 - DB details stay out of the response
            _realtime_state["error"] = "实时状态读取失败"
            if _realtime_state["snapshot"] is None:
                return dict(status="unavailable", updated_at=None, error=_realtime_state["error"],
                            max_age_seconds=REALTIME_TTL + STALE_GRACE)
    data = _realtime_state["snapshot"]
    error = _realtime_state["error"]
    if data is not None and not data.get("pods"):
        # No pod ever published: unknown, not a zero-guess.
        return dict(status="unavailable", updated_at=None, error="暂无上报源",
                    max_age_seconds=REALTIME_TTL + STALE_GRACE, **data)
    if data is not None and data.get("stale_pods") and not data.get("fresh"):
        # Every reporting pod is silent: the read succeeded but the data is not live.
        error = error or "全部上报源失联"
    return dict(
        status=("stale" if error else "fresh") if data is not None else "unavailable",
        updated_at=_realtime_state["updated_at"],
        error=error, max_age_seconds=REALTIME_TTL + STALE_GRACE, **data)


@router.get("/api/subscription/realtime")
def realtime_status():
    return JSONResponse(realtime_projection(), headers=NO_STORE)


@router.get("/subscription", response_class=HTMLResponse)
def page():
    panel = Path(__file__).with_name("templates").joinpath("subscription_allowlist.html").read_text()
    usage = Path(__file__).with_name("templates").joinpath("subscription_usage.html").read_text()
    realtime = Path(__file__).with_name("templates").joinpath("subscription_realtime.html").read_text()
    return HTMLResponse(PAGE + usage + realtime + panel, headers=NO_STORE)

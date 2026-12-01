"""Opt-in egress proxy for subscription traffic only (OAuth device login, token refresh, chatgpt.com inference).

SUBSCRIPTION_HTTPS_PROXY (http://, https://, socks5://, socks5h://; bare host:port means http://) is read
here only. No process-wide proxy env is set, so other backends keep their direct egress. The address is
never logged. A bad value fails closed: subscription requests raise ProxyConfigError, the gateway still boots.
"""

import logging
import os

import httpx
from litellm.llms.chatgpt import authenticator
from litellm.llms.custom_httpx.http_handler import (
    HTTPHandler,
    _default_cached_client_timeout,
    blocked_cookie_jar,
    get_default_headers,
)

ENV = "SUBSCRIPTION_HTTPS_PROXY"
log = logging.getLogger(__name__)


class ProxyConfigError(httpx.ProxyError):
    """Value unusable (bad scheme, or SOCKS support missing). Message never contains the value."""


def url():
    value = os.environ.get(ENV, "").strip()
    if value and "://" not in value:
        value = "http://" + value
    return value or None


def _refuse(request):
    raise ProxyConfigError("subscription proxy misconfigured", request=request)


def client(cls, timeout):
    """httpx client through the proxy, shaped like litellm's own (headers, no cookies, redirects)."""
    common = dict(timeout=timeout, headers=get_default_headers(), cookies=blocked_cookie_jar(), follow_redirects=True)
    try:
        return cls(proxy=url(), **common)
    except Exception as exc:  # noqa: BLE001 - message would echo the address
        log.warning("subscription proxy unusable kind=%s; subscription requests fail closed", type(exc).__name__)
        mock = httpx.MockTransport(_refuse)
        return cls(transport=mock, **common)


_installed = None


def install():
    """Route the native ChatGPT authenticator (login + refresh) through the proxy. Idempotent, no-op if unset."""
    global _installed
    if url() is None or _installed is not None:
        return
    _installed = HTTPHandler(client=client(httpx.Client, _default_cached_client_timeout()))
    # Module-global rebind: only litellm.llms.chatgpt.authenticator looks this name up.
    authenticator._get_httpx_client = lambda params=None: _installed
    log.info("subscription egress via proxy")

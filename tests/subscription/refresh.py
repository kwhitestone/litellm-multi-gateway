"""Exercise the installed OAuth client's refresh exchange with an in-memory transport."""

import base64
import concurrent.futures
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx
from litellm.llms.chatgpt import authenticator as native


def check():
    from manage.subscription_store import OwnerStore

    root = Path(tempfile.mkdtemp())
    store = OwnerStore(root)
    try:
        OwnerStore(root)
    except BlockingIOError:
        pass
    else:
        raise AssertionError("second owner acquired directory")
    record = root / "auth.json"
    record.write_text(
        json.dumps(
            {
                "access_token": "old",
                "refresh_token": "old",
                "id_token": "old",
                "account_id": "fixture",
                "expires_at": 1,
            }
        )
    )
    record.chmod(0o644)
    try:
        store.get_access_token()
    except PermissionError:
        pass
    else:
        raise AssertionError("accepted public credential file")
    record.chmod(0o600)
    claims = {"exp": time.time() + 3600, "https://api.openai.com/auth": {"chatgpt_account_id": "fixture"}}
    jwt = "fixture." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".fixture"
    attempts = []

    def upstream(request):
        assert str(request.url) == native.CHATGPT_OAUTH_TOKEN_URL
        assert json.loads(request.content)["refresh_token"] == "old"
        attempts.append(1)
        time.sleep(0.04)
        return httpx.Response(200, json={"access_token": jwt, "id_token": jwt, "refresh_token": "rotated"})

    start = threading.Barrier(12)

    def access(_):
        start.wait()
        assert store.get_access_token() == jwt and store.get_account_id() == "fixture"

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as client,
        patch.object(native, "_get_httpx_client", return_value=client),
    ):
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            list(pool.map(access, range(12)))
        assert len(attempts) == 1 and json.loads(record.read_text())["refresh_token"] == "rotated"
        assert record.stat().st_mode & 0o777 == 0o600
        current = json.loads(record.read_text())
        current.update(expires_at=1, refresh_token="old")
        record.write_text(json.dumps(current))
        with patch("os.replace", side_effect=OSError):
            for _ in range(2):
                try:
                    store.get_access_token()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("write failure did not close store")
        assert len(attempts) == 2 and json.loads(record.read_text()) == current
    os.close(store.fd)  # simulate process exit and reopen after the failed replace
    next_owner = OwnerStore(root)
    try:
        next_owner.get_access_token()
    except RuntimeError:
        pass
    else:
        raise AssertionError("restart reused an uncertain refresh")
    assert not (root / ".auth.next").exists()
    with tempfile.TemporaryDirectory() as empty:
        fresh = OwnerStore(Path(empty))
        with patch.object(native.Authenticator, "_login_device_code", side_effect=AssertionError) as login:
            try:
                fresh.get_access_token()
            except FileNotFoundError:
                pass
            else:
                raise AssertionError("missing credential accepted")
            login.assert_not_called()
    print(
        json.dumps(
            {
                "insecure_mode_denied": True,
                "incomplete_restart_denied": True,
                "no_device_login": True,
                "refresh_threads": 12,
                "concurrent_exchanges": 1,
                "rotated_reloaded": True,
                "second_owner_denied": True,
                "mode": "0600",
                "failed_replace_latched": True,
            }
        )
    )


if __name__ == "__main__":
    check()

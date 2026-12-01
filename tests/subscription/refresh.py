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
    stage = root / ".auth.next"
    assert stage.is_file() and stage.stat().st_mode & 0o777 == 0o600
    assert json.loads(stage.read_text())["refresh_token"] == "rotated"
    staged = stage.read_bytes()
    damaged = json.loads(staged)
    damaged["account_id"] = "other"
    stage.write_text(json.dumps(damaged))
    try:
        next_owner.reconcile()
    except RuntimeError:
        pass
    else:
        raise AssertionError("reconciled mismatched stage")
    assert json.loads(record.read_text()) == current
    stage.write_bytes(staged)
    next_owner.reconcile()
    assert next_owner.snapshot().access_token == jwt
    assert json.loads(record.read_text())["refresh_token"] == "rotated"
    assert not stage.exists() and not (root / ".refreshing").exists()
    record.write_text(json.dumps(current))
    sync = os.fsync

    def fail_after_replace(fd):
        if fd == next_owner.fd and json.loads(record.read_text())["refresh_token"] == "rotated":
            raise OSError("fixture directory sync")
        sync(fd)

    with httpx.Client(transport=httpx.MockTransport(upstream)) as client, patch.object(native, "_get_httpx_client", return_value=client):
        with patch("os.fsync", side_effect=fail_after_replace):
            try:
                next_owner.snapshot()
            except RuntimeError:
                pass
            else:
                raise AssertionError("uncertain directory commit accepted")
        os.close(next_owner.fd)
        reopened = OwnerStore(root)
        reopened.reconcile()
        assert reopened.snapshot().access_token == jwt and len(attempts) == 3
        record.write_text(json.dumps(current))
        with patch.object(reopened, "_refresh_tokens", side_effect=RuntimeError("private-fixture-diagnostic")):
            try:
                reopened.snapshot()
            except RuntimeError as exc:
                assert "private-fixture" not in str(exc)
        for operation in (reopened.reconcile, reopened.snapshot):
            try:
                operation()
            except RuntimeError:
                pass
            else:
                raise AssertionError("unknown exchange reused old record")
        assert len(attempts) == 3
        with tempfile.TemporaryDirectory() as other:
            partial = OwnerStore(Path(other))
            source = Path(other) / "auth.json"
            source.write_text(json.dumps(current))
            source.chmod(0o600)

            def fail_file_sync(fd):
                if os.readlink(f"/proc/self/fd/{fd}").endswith("/.auth.next"):
                    raise OSError("fixture incomplete file")
                sync(fd)

            with patch("os.fsync", side_effect=fail_file_sync):
                try:
                    partial.snapshot()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("uncommitted stage accepted")
            assert not (Path(other) / ".auth.next").exists()
            assert (Path(other) / ".refreshing").exists()
            try:
                partial.reconcile()
            except RuntimeError:
                pass
            else:
                raise AssertionError("partial write reconciled")
            assert len(attempts) == 4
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
                "replace_and_directory_sync_recovered": True,
                "lost_exchange_latched": True,
            }
        )
    )


if __name__ == "__main__":
    check()

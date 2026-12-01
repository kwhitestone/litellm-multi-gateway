"""Exclusive worker-side storage for LiteLLM's native, rotating ChatGPT credential."""

import fcntl
import hashlib
import json
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from litellm.llms.chatgpt.authenticator import TOKEN_EXPIRY_SKEW_SECONDS, Authenticator


@dataclass(frozen=True, repr=False)
class AccessSnapshot:
    access_token: str
    account_id: str


class OwnerStore(Authenticator):
    def __init__(self, directory: Path):
        # Hold the directory inode for the process lifetime; never fall back to HOME.
        self.fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._private(self.fd, directory=True)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.fd)
            raise
        self.pid = os.getpid()
        self.lock = threading.Lock()

    @staticmethod
    def _private(fd, directory=False):
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid != os.geteuid() or mode != (0o700 if directory else 0o600):
            raise PermissionError("invalid subscription storage ownership or permissions")
        if not directory and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
            raise PermissionError("invalid subscription credential file")

    def _check_owner(self):
        if os.getpid() != self.pid:
            raise RuntimeError("owner process changed")
        self._private(self.fd, directory=True)

    def _record(self):
        self._check_owner()
        try:
            os.stat(".refreshing", dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise RuntimeError("incomplete refresh requires reconciliation")
        return self._read_record("auth.json")

    def _read_record(self, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd) as file:
            self._private(fd)
            record = json.load(file)
        self._validate(record)
        return record

    @staticmethod
    def _validate(data):
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), str) and data[k]
            for k in ("access_token", "id_token", "refresh_token", "account_id")
        ):
            raise RuntimeError("incomplete subscription credential")
        if type(data.get("expires_at")) not in (int, float) or not (0 < data["expires_at"] < float("inf")):
            raise RuntimeError("invalid subscription expiry")

    @staticmethod
    def _digest(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def _journal(self, flags):
        fd = os.open(".refreshing", flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.fd)
        file = os.fdopen(fd, "r" if flags == os.O_RDONLY else "a")
        try:
            self._private(fd)
        except BaseException:
            file.close()
            raise
        return file

    @staticmethod
    def _log_digest(file, digest):
        file.write(digest + "\n")
        file.flush()
        os.fsync(file.fileno())

    def _finish(self):
        os.fsync(self.fd)
        os.unlink(".refreshing", dir_fd=self.fd)
        os.fsync(self.fd)

    def reconcile(self):
        """Explicit recovery, under both the process owner lock and the refresh mutex."""
        with self.lock:
            self._check_owner()
            try:
                with self._journal(os.O_RDONLY) as file:
                    old, new = file.read(132).splitlines()
                if old == new or any(len(value) != 64 for value in (old, new)):
                    raise ValueError()
                current = self._read_record("auth.json")
                if self._digest(current) == old:
                    stage = self._read_record(".auth.next")
                    if stage["account_id"] != current["account_id"] or self._digest(stage) != new:
                        raise ValueError()
                    os.replace(".auth.next", "auth.json", src_dir_fd=self.fd, dst_dir_fd=self.fd)
                elif self._digest(current) != new:
                    raise ValueError()
                self._finish()
            except Exception:
                raise RuntimeError("subscription refresh requires reconciliation") from None

    def _write_auth_file(self, data):
        # Called by the native _refresh_tokens inside the process-wide transaction.
        self._validate(data)
        if data["account_id"] != self._refresh_account:
            raise RuntimeError("subscription account changed")
        fd = os.open(
            ".auth.next", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd
        )
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
        except BaseException:
            try:
                os.unlink(".auth.next", dir_fd=self.fd)
            except FileNotFoundError:
                pass
            raise
        with self._journal(os.O_WRONLY | os.O_APPEND) as file:
            self._log_digest(file, self._digest(data))
        os.fsync(self.fd)
        os.replace(".auth.next", "auth.json", src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def snapshot(self):
        with self.lock:
            data = self._record()
            if time.time() < data["expires_at"] - TOKEN_EXPIRY_SKEW_SECONDS:
                return AccessSnapshot(data["access_token"], data["account_id"])
            # Durable marker prevents reusing a possibly spent refresh after an
            # ambiguous exchange, disk failure or process death.
            with self._journal(os.O_WRONLY | os.O_CREAT | os.O_EXCL) as file:
                self._log_digest(file, self._digest(data))
            os.fsync(self.fd)
            self._refresh_account = data["account_id"]
            try:
                new = self._refresh_tokens(data["refresh_token"])
                self._finish()
                return AccessSnapshot(new["access_token"], data["account_id"])
            except Exception:  # noqa: BLE001 - sanitize provider and filesystem errors
                # Native exceptions may incorporate the upstream response body.
                raise RuntimeError("subscription refresh requires reconciliation") from None

    def get_access_token(self):
        return self.snapshot().access_token

    def get_account_id(self):
        return self.snapshot().account_id

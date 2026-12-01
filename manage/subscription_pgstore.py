"""Shared-PG owner store for the native rotating ChatGPT credential.

The record lives encrypted (secrets_store Fernet) in manage.subscription_owner,
so it survives pod replacement without a writable volume. A committed
'refreshing' state makes exactly one process (across blue/green pods) spend the
refresh token (PG session advisory lock); an ambiguous exchange leaves the row locked out until an admin
disables and logs in again.
"""

import json
import threading
import time

from litellm.llms.chatgpt.authenticator import TOKEN_EXPIRY_SKEW_SECONDS, Authenticator

from . import secrets_store
from .subscription_store import AccessSnapshot

TABLE = "manage.subscription_owner"
LOCK_KEY = 0x5B0C0DE  # pg advisory lock id for the single refresher
DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    state TEXT NOT NULL,
    record_encrypted TEXT,
    generation BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"""


def _connect():
    url = secrets_store._db_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    import psycopg2
    # Bounded: a down DB must not pin worker threads for minutes.
    return psycopg2.connect(url, connect_timeout=10, options="-c statement_timeout=15000 -c lock_timeout=10000")


_ready = False


def ensure_table():
    global _ready
    if _ready:
        return
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute('CREATE SCHEMA IF NOT EXISTS "manage"')
            cur.execute(DDL)
        _ready = True
    finally:
        conn.close()


def validate(data):
    if not isinstance(data, dict) or not all(
        isinstance(data.get(k), str) and data[k] for k in ("access_token", "id_token", "refresh_token", "account_id")
    ):
        raise RuntimeError("incomplete subscription credential")
    if type(data.get("expires_at")) not in (int, float) or not (0 < data["expires_at"] < float("inf")):
        raise RuntimeError("invalid subscription expiry")


def status():
    """Secret-free summary for the admin page."""
    ensure_table()
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f"SELECT state, record_encrypted, generation, updated_at FROM {TABLE} WHERE id = 1")
            row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return {"state": "absent", "logged_in": False}
    out = {"state": row[0], "logged_in": row[0] == "ready", "generation": row[2], "updated_at": row[3].isoformat()}
    if row[0] == "ready":
        try:
            out["expires_at"] = int(json.loads(secrets_store.decrypt(row[1]))["expires_at"])
        except Exception:  # noqa: BLE001 - never surface decrypt details
            out["state"] = "unreadable"
            out["logged_in"] = False
    return out


def store_login(record):
    """Persist a freshly logged-in record. Refuses to replace a ready credential."""
    validate(record)
    ensure_table()
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                f"""INSERT INTO {TABLE} AS t (id, state, record_encrypted, generation)
                    VALUES (1, 'ready', %s, 1)
                    ON CONFLICT (id) DO UPDATE SET state = 'ready', record_encrypted = EXCLUDED.record_encrypted,
                        generation = t.generation + 1, updated_at = NOW()
                    WHERE t.state NOT IN ('ready', 'refreshing')""",
                (secrets_store.encrypt(json.dumps(record)),),
            )
            if cur.rowcount != 1:
                raise RuntimeError("subscription already logged in; disable first")
    finally:
        conn.close()


def disable():
    ensure_table()
    conn = _connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                f"""INSERT INTO {TABLE} AS t (id, state, record_encrypted, generation) VALUES (1, 'disabled', NULL, 1)
                    ON CONFLICT (id) DO UPDATE SET state = 'disabled', record_encrypted = NULL,
                        generation = t.generation + 1, updated_at = NOW()"""
            )
    finally:
        conn.close()


class PgOwnerStore(Authenticator):
    def __init__(self):
        # Deliberately skip Authenticator.__init__: it creates a HOME token directory.
        ensure_table()
        self.lock = threading.Lock()
        self.lock_key = LOCK_KEY
        self._pending = None

    def snapshot(self):
        with self.lock:
            conn = _connect()
            conn.autocommit = True  # every state change below is durable on its own
            try:
                with conn.cursor() as cur:
                    # Session advisory lock = one refresher across all pods; released if the process dies.
                    cur.execute("SELECT pg_advisory_lock(%s)", (self.lock_key,))
                    try:
                        return self._locked_snapshot(cur)
                    finally:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (self.lock_key,))
            except Exception:  # noqa: BLE001 - provider/DB errors may contain credential material
                raise RuntimeError("subscription credential unavailable") from None
            finally:
                conn.close()

    def _locked_snapshot(self, cur):
        cur.execute(f"SELECT state, record_encrypted, generation FROM {TABLE} WHERE id = 1")
        row = cur.fetchone()
        if row is None or row[0] != "ready":
            raise RuntimeError()
        data = json.loads(secrets_store.decrypt(row[1]))
        validate(data)
        if time.time() < data["expires_at"] - TOKEN_EXPIRY_SKEW_SECONDS:
            return AccessSnapshot(data["access_token"], data["account_id"])
        # Committed before the exchange: a crash or ambiguous result leaves it locked out.
        cur.execute(f"UPDATE {TABLE} SET state = 'refreshing', updated_at = NOW() "
                    "WHERE id = 1 AND state = 'ready' AND generation = %s",
                    (row[2],))
        if cur.rowcount != 1:
            raise RuntimeError()
        self._pending = None
        self._refresh_account = data["account_id"]
        try:
            self._refresh_tokens(data["refresh_token"])
            new = self._pending
            validate(new)
        finally:
            self._pending = None
        cur.execute(
            f"""UPDATE {TABLE} SET state = 'ready', record_encrypted = %s, generation = generation + 1,
                    updated_at = NOW() WHERE id = 1 AND state = 'refreshing' AND generation = %s""",
            (secrets_store.encrypt(json.dumps(new)), row[2]),
        )
        if cur.rowcount != 1:
            raise RuntimeError()
        return AccessSnapshot(new["access_token"], new["account_id"])

    def _write_auth_file(self, data):
        # Called by native _refresh_tokens; persisted by snapshot() under the generation guard.
        validate(data)
        if data["account_id"] != self._refresh_account:
            raise RuntimeError("subscription account changed")
        self._pending = data

    def get_access_token(self):
        return self.snapshot().access_token

    def get_account_id(self):
        return self.snapshot().account_id

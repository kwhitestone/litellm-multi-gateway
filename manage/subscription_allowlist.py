"""Hot-reloadable subscription allowlist (approved keys + verified GPT models) in the shared PG.

The truth lives in manage.subscription_allowlist (one row, versioned) so every pod, including a
blue/green overlap, judges requests against the same list without a restart. Environment variables
(SUBSCRIPTION_APPROVED_REFS / SUBSCRIPTION_VERIFIED_MODELS) are only a first-time seed: once the row exists
PG wins, so a later restart or rollback never reverts an admin edit. An unreadable list is never "allow":
callers get an exception and must deny. An empty list denies everything.

Writes (admin only, master manage session + same-origin) are validated here and audited in
manage.subscription_allowlist_audit with only the first 12 hex characters of a key reference.
"""

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass

from . import auth, secrets_store

TABLE = "manage.subscription_allowlist"
AUDIT = "manage.subscription_allowlist_audit"
DDL = (
    'CREATE SCHEMA IF NOT EXISTS "manage"',
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        version BIGINT NOT NULL DEFAULT 1,
        refs TEXT NOT NULL,
        models TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    f"""CREATE TABLE IF NOT EXISTS {AUDIT} (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        actor TEXT NOT NULL,
        ip TEXT,
        action TEXT NOT NULL,
        item TEXT NOT NULL,
        version BIGINT)""",
)
SLUG = re.compile(r"gpt-[a-z0-9][a-z0-9.-]{0,95}")
REF = re.compile(r"[a-f0-9]{64}")
LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
PREFIX = "codex_subscription-"
ADMIN_ROLES = ("proxy_admin", "proxy_admin_viewer", "org_admin")
log = logging.getLogger(__name__)


class AllowlistError(Exception):
    """Rejected change; the message is safe to show to the admin."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Policy:
    version: int
    subjects: dict  # key reference (sha256 of the stored token hash) -> label
    models: tuple


def parse_seed(refs, models):
    """Env seed: refs {label: ref}, models [slug]. Strict; raises ValueError."""
    if not isinstance(refs, dict) or not all(
        isinstance(k, str) and LABEL.fullmatch(k) and isinstance(v, str) and REF.fullmatch(v) for k, v in refs.items()
    ) or len(set(refs.values())) != len(refs):
        raise ValueError("expected distinct approved key identity references")
    check_models(models, allow_empty=False)
    return {v: k for k, v in refs.items()}, list(models)


def check_models(models, allow_empty=True):
    if (
        not isinstance(models, list)
        or (not models and not allow_empty)
        or any(not isinstance(s, str) or not SLUG.fullmatch(s) for s in models)
        or len(set(models)) != len(models)
    ):
        raise ValueError("expected a list of distinct GPT model names")


def explicit_subscription_models(models):
    if not isinstance(models, (list, tuple)) or not models:
        return False
    for model in models:
        if (not isinstance(model, str) or not model.strip()
                or any(character in model for character in '*?[]')
                or model in ('all-proxy-models', 'all-team-models')
                or model.startswith(('chatgpt/', 'subscription-owner-4002'))):
            return False
        if model.startswith(PREFIX) and not SLUG.fullmatch(model[len(PREFIX):]):
            return False
    return any(model.startswith(PREFIX) for model in models)


def key_reason(row):
    token, alias, user, models, blocked, expires, expired, role = row
    master_token = hashlib.sha256(auth.MASTER_KEY.encode()).hexdigest() if auth.MASTER_KEY else None
    if token == master_token or token == auth.MASTER_KEY:
        return "master key"
    if blocked:
        return "blocked"
    if expired:
        return "expired"
    if role and "admin" in role.lower():
        return "admin key"
    if not models:
        return "key is not limited to explicit models"
    if not explicit_subscription_models(models):
        return "key must explicitly list subscription and optional ordinary models"
    return ""


def _connect():
    url = secrets_store._db_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    import psycopg2
    # Short bounds: a down DB must fail closed quickly instead of pinning request workers.
    return psycopg2.connect(url, connect_timeout=3, options="-c statement_timeout=4000 -c lock_timeout=4000")


_ready = False


def ensure_tables(conn):
    global _ready
    if _ready:
        return
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (0x5B0C0DF,))  # concurrent first boots of several pods
        for stmt in DDL:
            cur.execute(stmt)
    _ready = True


def _decode(row):
    version, refs, models = row
    refs, models = json.loads(refs), json.loads(models)
    if not isinstance(refs, dict) or not all(REF.fullmatch(k) and isinstance(v, str) for k, v in refs.items()):
        raise RuntimeError("corrupt allowlist")
    check_models(models)
    return Policy(int(version), refs, tuple(models))


class PgAllowlist:
    """Reader (fresh or short-TTL cached) and validated, audited writer."""

    def __init__(self, seed=None, ttl=5.0, connect=None, clock=time.monotonic):
        self.seed = seed  # (subjects, models) or None
        self.ttl, self.clock = ttl, clock
        self._connect = connect or _connect
        self._lock = threading.Lock()
        self._cached = None  # (taken_at, Policy)

    # ---- reads -------------------------------------------------------------------------------------
    def read(self):
        """Fresh read from PG. Raises on any failure (callers deny)."""
        conn = self._connect()
        try:
            ensure_tables(conn)
            with conn, conn.cursor() as cur:
                cur.execute(f"SELECT version, refs, models FROM {TABLE} WHERE id = 1")
                row = cur.fetchone()
                if row is None and self.seed is not None:
                    subjects, models = self.seed() if callable(self.seed) else self.seed
                    cur.execute(
                        f"INSERT INTO {TABLE} (id, version, refs, models) VALUES (1, 1, %s, %s) "
                        "ON CONFLICT (id) DO NOTHING",
                        (json.dumps(subjects), json.dumps(models)),
                    )
                    if cur.rowcount:
                        cur.execute(f"INSERT INTO {AUDIT} (actor, action, item, version) VALUES "
                                    "('env-seed', 'seed', %s, 1)",
                                    (f"{len(subjects)} keys, {len(models)} models",))
                    cur.execute(f"SELECT version, refs, models FROM {TABLE} WHERE id = 1")
                    row = cur.fetchone()
            if row is None:
                return Policy(0, {}, ())  # nothing configured: deny everything
            policy = _decode(row)
        except Exception:  # noqa: BLE001 - never surface driver details
            raise RuntimeError("subscription allowlist unavailable") from None
        finally:
            conn.close()
        with self._lock:
            self._cached = (self.clock(), policy)
        return policy

    def cached(self):
        """Cache content for five seconds, but validate its version in PG on every use."""
        try:
            conn = self._connect()
            try:
                ensure_tables(conn)
                with conn, conn.cursor() as cur:
                    cur.execute(f"SELECT version FROM {TABLE} WHERE id = 1")
                    row = cur.fetchone()
                with self._lock:
                    if (row and self._cached and row[0] == self._cached[1].version
                            and self.clock() - self._cached[0] < self.ttl):
                        return self._cached[1]
            finally:
                conn.close()
            return self.read()
        except Exception:
            with self._lock:
                self._cached = None
            raise RuntimeError("subscription allowlist unavailable") from None

    # ---- writes ------------------------------------------------------------------------------------
    def _mutate(self, actor, ip, edit):
        """edit(subjects, models) -> (action, item); applied atomically on the locked row and audited."""
        self.read()  # makes sure the row exists (seeds if configured)
        conn = self._connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(f"SELECT version, refs, models FROM {TABLE} WHERE id = 1 FOR UPDATE")
                row = cur.fetchone()
                if row is None:  # unseeded and never written: start from the empty list
                    cur.execute(f"INSERT INTO {TABLE} (id, version, refs, models) VALUES (1, 0, '{{}}', '[]') "
                                "ON CONFLICT (id) DO NOTHING")
                    cur.execute(f"SELECT version, refs, models FROM {TABLE} WHERE id = 1 FOR UPDATE")
                    row = cur.fetchone()
                current = _decode(row)
                subjects, models = dict(current.subjects), list(current.models)
                action, item = edit(subjects, models)
                check_models(models)
                version = current.version + 1
                cur.execute(f"UPDATE {TABLE} SET version = %s, refs = %s, models = %s, updated_at = NOW() "
                            "WHERE id = 1", (version, json.dumps(subjects), json.dumps(models)))
                cur.execute(f"INSERT INTO {AUDIT} (actor, ip, action, item, version) VALUES (%s, %s, %s, %s, %s)",
                            (actor, ip, action, item, version))
        finally:
            conn.close()
        with self._lock:
            self._cached = None
        log.info("subscription allowlist %s item=%s version=%s", action, item, version)
        return Policy(version, subjects, tuple(models))

    def add_key(self, ref, actor, ip=None):
        """Approve an EXISTING virtual key by its reference after eligibility checks against the key table."""
        if not isinstance(ref, str) or not REF.fullmatch(ref):
            raise AllowlistError("invalid key reference")
        found = {c["ref"]: c for c in self.candidates()}.get(ref)
        if found is None:
            raise AllowlistError("not an existing virtual key", 404)
        if not found["eligible"]:
            raise AllowlistError("key not eligible: " + found["reason"])

        def edit(subjects, models):
            subjects[ref] = found["label"]
            return "add_key", ref[:12]
        return self._mutate(actor, ip, edit)

    def remove_key(self, ref, actor, ip=None):
        def edit(subjects, models):
            if ref not in subjects:
                raise AllowlistError("key is not on the allowlist", 404)
            del subjects[ref]
            return "remove_key", ref[:12]
        if not isinstance(ref, str) or not REF.fullmatch(ref):
            raise AllowlistError("invalid key reference")
        return self._mutate(actor, ip, edit)

    def add_model(self, slug, catalog, actor, ip=None):
        """catalog: the logged-in account's real model list [{slug, visibility, supported_in_api}]."""
        if not isinstance(slug, str) or not SLUG.fullmatch(slug):
            raise AllowlistError("model must match gpt-*")
        entry = next((m for m in catalog if m.get("slug") == slug), None)
        if entry is None:
            raise AllowlistError("model is not available to the subscription account", 404)
        if entry.get("visibility") != "list" or not entry.get("supported_in_api"):
            raise AllowlistError("model is not publicly listed / API-supported")

        def edit(subjects, models):
            if slug in models:
                raise AllowlistError("model already on the allowlist", 409)
            models.append(slug)
            return "add_model", slug
        return self._mutate(actor, ip, edit)

    def remove_model(self, slug, actor, ip=None):
        def edit(subjects, models):
            if slug not in models:
                raise AllowlistError("model is not on the allowlist", 404)
            models.remove(slug)
            return "remove_model", slug
        if not isinstance(slug, str) or not SLUG.fullmatch(slug):
            raise AllowlistError("invalid model")
        return self._mutate(actor, ip, edit)

    def audit_rows(self, limit=30):
        conn = self._connect()
        try:
            ensure_tables(conn)
            with conn, conn.cursor() as cur:
                cur.execute(f"SELECT ts, actor, ip, action, item, version FROM {AUDIT} ORDER BY id DESC LIMIT %s",
                            (limit,))
                return [{"ts": r[0].isoformat(), "actor": r[1], "ip": r[2], "action": r[3], "item": r[4],
                         "version": r[5]} for r in cur.fetchall()]
        finally:
            conn.close()

    def _key_rows(self, token=None):
        conn = self._connect()
        try:
            ensure_tables(conn)
            with conn, conn.cursor() as cur:
                cur.execute(
                    'SELECT v.token, v.key_alias, v.user_id, v.models, v.blocked, v.expires, '
                    '(v.expires IS NOT NULL AND v.expires < NOW()), u.user_role '
                    'FROM public."LiteLLM_VerificationToken" v '
                    'LEFT JOIN public."LiteLLM_UserTable" u ON u.user_id = v.user_id '
                    + ('WHERE v.token = %s' if token is not None else 'ORDER BY v.key_alias NULLS LAST, v.user_id'),
                    (token,) if token is not None else ())
                return cur.fetchall()
        finally:
            conn.close()

    def key_models(self, token):
        """Validate current key state independently of the native proxy identity cache."""
        rows = self._key_rows(token)
        return tuple(rows[0][3]) if rows and not key_reason(rows[0]) else ()

    def candidates(self):
        """Existing virtual keys with eligibility. Only the reference/alias/user leave; never a key or its hash."""
        out = []
        for row in self._key_rows():
            token, alias, user, models, blocked, expires, expired, role = row
            models = list(models or [])
            reason = key_reason(row)
            label = re.sub(r"[^A-Za-z0-9_.-]", "-", alias or user or "key")[:64] or "key"
            out.append({"ref": hashlib.sha256(token.encode()).hexdigest(), "label": label, "alias": alias,
                        "user_id": user, "models": len(models), "eligible": not reason, "reason": reason})
        return out


class StaticAllowlist:
    """Fixed list (tests / OWNER_DIR mode): no database."""

    def __init__(self, subjects, models):
        self.policy = Policy(1, dict(subjects), tuple(models))

    def read(self):
        return self.policy

    cached = read

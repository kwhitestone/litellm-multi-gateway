"""Read-only usage for a single TEST gateway. Only projected metrics leave this module."""
import json
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from litellm.llms.chatgpt.common_utils import get_chatgpt_default_headers

from . import secrets_store, subscription_pgstore as pgstore, subscription_proxy

# openai/codex rust-v0.167.2, backend-client/src/client/rate_limit_resets.rs
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
PLANS = frozenset("guest free go plus pro prolite promax free_workspace team self_serve_business_prolite "
                  "self_serve_business_usage_based business ent26 enterprise_cbp_automation "
                  "enterprise_cbp_usage_based education quorum k12 enterprise edu edu_plus edu_pro sci sci_plus".split())
TTL = 30
GROUPS = ("all", "lbw", "djq", "wyl", "other")
QUERY = Path(__file__).with_name("subscription_usage.sql").read_text()


def utcnow():
    return datetime.now(timezone.utc)


def project(raw):
    plan = raw.get("plan_type")
    plan = plan if isinstance(plan, str) and plan in PLANS else None
    buckets = [("Codex", raw.get("rate_limit")), ("Code review", raw.get("code_review_rate_limit"))]
    for index, item in enumerate(raw.get("additional_rate_limits") or [], 1):
        if isinstance(item, dict):
            buckets.append((f"附加额度 {index}", item.get("rate_limit")))
    windows = []
    for label, bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        for slot in ("primary_window", "secondary_window"):
            item = bucket.get(slot)
            if not isinstance(item, dict):
                continue
            def integer(name, low, high):
                value = item.get(name)
                return value if type(value) is int and low <= value <= high else None
            used = integer("used_percent", 0, 100)
            seconds = integer("limit_window_seconds", 1, 2**31-1)
            reset = integer("reset_at", 1, 2**34)
            if any(v is not None for v in (used, seconds, reset)):
                windows.append(dict(bucket=label, slot=slot, used_percent=used,
                                    remaining_percent=None if used is None else 100-used,
                                    window_seconds=seconds, reset_at=reset))
    if plan is None and not windows:
        raise ValueError("unavailable schema")
    return {"plan": plan, "windows": windows}


class QuotaHTTPError(Exception):
    def __init__(self, status):
        self.status = status


def fetch_quota():
    proxy = subscription_proxy.url()
    if not proxy or urlsplit(proxy).port != 7897:
        raise ValueError("subscription proxy unavailable")
    snap = pgstore.PgOwnerStore().snapshot()
    headers = get_chatgpt_default_headers(snap.access_token, snap.account_id)
    deadline = time.monotonic() + 12
    with subscription_proxy.client(httpx.Client, httpx.Timeout(5, connect=3)) as client:
        with client.stream("GET", USAGE_URL, headers={**headers, "accept": "application/json",
                                                    "accept-encoding": "identity"},
                           follow_redirects=False) as response:
            if response.status_code != 200:
                raise QuotaHTTPError(response.status_code)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("unexpected usage encoding")
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > 131072 or time.monotonic() > deadline:
                    raise ValueError("usage response exceeded bounds")
                body.extend(chunk)
    return project(json.loads(body))


def read_connection():
    import psycopg2

    dsn = secrets_store._db_url()
    if not dsn:
        raise ValueError("audit database unavailable")
    conn = psycopg2.connect(dsn, connect_timeout=3,
                            options="-c default_transaction_read_only=on -c statement_timeout=6000 -c lock_timeout=1500")
    conn.set_session(readonly=True)
    return conn


def owner_generation():
    with closing(read_connection()) as conn, conn.cursor() as cur:
        cur.execute("SELECT generation FROM manage.subscription_owner WHERE id=1 AND state='ready'")
        row = cur.fetchone()
        return row[0] if row else None


class SnapshotCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.key = None
        self.good = None
        self.updated = None
        self.attempt = float("-inf")
        self.error = None

    def read(self, key, refresh, loader):
        with self.lock:
            if self.key != key:
                self.key, self.good, self.updated = key, None, None
                self.attempt = float("-inf")
            if time.monotonic() - self.attempt >= (3 if refresh or self.error else TTL):
                try:
                    self.good = loader()
                    self.updated = utcnow().isoformat()
                    self.error = None
                except QuotaHTTPError as exc:
                    self.error = f"官方 HTTP {exc.status}"
                except Exception:
                    self.error = "读取失败或字段不可用"
                self.attempt = time.monotonic()
            status = ("stale" if self.error else "fresh") if self.good is not None else "unavailable"
            return dict(status=status, updated_at=self.updated, data=self.good, error=self.error)


official_cache = SnapshotCache()
gateway_cache = SnapshotCache()


def periods(end):
    beijing = timezone(timedelta(hours=8))
    day = end.astimezone(beijing).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"hour": end-timedelta(hours=1), "today": day.astimezone(timezone.utc), "week": end-timedelta(days=7)}


def gateway_stats():
    end = utcnow()
    starts = periods(end)
    params = {key: val.replace(tzinfo=None) for key, val in {**starts, "end": end}.items()}
    metrics = ("requests", "success", "failure", "overload_confirmed", "overload_unknown",
               "input", "input_known", "output", "output_known", "cache", "cache_known")
    rows = {period: {group: dict.fromkeys(metrics, 0) for group in GROUPS} for period in starts}
    with closing(read_connection()) as conn, conn.cursor() as cur:
        cur.execute(QUERY, params)
        for period, group, unique_count, *values in cur.fetchall():
            if unique_count != values[0]:
                raise ValueError("nonunique audit IDs")
            rows[period][group] = dict(zip(metrics, values, strict=True))
    for groups in rows.values():
        if sum(groups[k]["requests"] for k in GROUPS[1:]) != groups["all"]["requests"]:
            raise ValueError("inconsistent audit count")
    return dict(end=end.isoformat(), starts={k:v.isoformat() for k,v in starts.items()}, periods=rows)


def dashboard(refresh):
    # Re-read the generation after an exchange or concurrent disable/login; never reuse the old account.
    unavailable = dict(status="unavailable", updated_at=None, data=None, error="订阅账号不可用或已变更")
    official = unavailable
    try:
        generation = owner_generation()
        if generation is not None:
            result = official_cache.read(generation, refresh, fetch_quota)
            if owner_generation() == generation:
                official = result
    except Exception:
        pass
    return dict(official=official, gateway=gateway_cache.read("gateway", refresh, gateway_stats), ttl_seconds=TTL)

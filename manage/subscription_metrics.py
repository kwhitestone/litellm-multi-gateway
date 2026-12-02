"""Realtime subscription observer: pod heartbeats plus bounded terminal samples.

One row per pod in manage.subscription_metrics holds the live admission tally
and the last terminal samples. Publishing is best-effort: a monitoring failure
must never break inference. Only secret-free projections leave this module.
"""

import hashlib
import json
import logging
import os
import threading
import time
from contextlib import closing

import psycopg2  # noqa: F401 - tests patch the connect entry point

from .subscription_pgstore import _connect

TABLE = "manage.subscription_metrics"
STALE_AFTER = 45          # a pod silent this long may be gone; counts become unknown
SAMPLE_CAP = 120          # bounded sample storage per pod
LATENCY_WINDOW = 300      # seconds of terminal samples kept for latency percentiles
HEARTBEAT_SECONDS = 5     # live-tally publication cadence
log = logging.getLogger("uvicorn.error")
_local = threading.local()


def _pod_id():
    """Stable per-pod identifier: survives restarts of the same pod (container
    hostname in Kubernetes), so a restart upserts its own row instead of
    orphaning one. Hashed: never a host, IP, account or pod name."""
    ident = getattr(_local, "pod", None)
    if ident is None:
        seed = os.environ.get("HOSTNAME") or os.urandom(16)
        ident = _local.pod = hashlib.sha256(seed.encode() if isinstance(seed, str) else seed).hexdigest()[:16]
    return ident


DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    pod TEXT PRIMARY KEY,
    seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    inflight INT NOT NULL,
    queued INT NOT NULL,
    lease_expired_inflight INT NOT NULL,
    gates JSONB NOT NULL DEFAULT '{{}}',
    samples JSONB NOT NULL DEFAULT '[]')"""


def ensure_table():
    with closing(_connect(timeout=2)) as db, db, db.cursor() as cur:
        cur.execute('CREATE SCHEMA IF NOT EXISTS "manage"')
        cur.execute(DDL)


OVERLOAD_CODES = {"server_is_overloaded"}
LOCAL_QUEUE_CODES = {"subscription_cooldown_timeout", "subscription_cooldown_full",
                     "subscription_cooldown_drop", "subscription_admission_unavailable",
                     "subscription_duplicate_dispatch", "subscription_owner_changed"}


def classify(sample):
    """(local_queue_rejected, upstream_overloaded, other_failed, cancelled) flags."""
    if sample.get("status") == "cancelled":
        return False, False, False, True
    if sample.get("status") != "failed":
        return False, False, False, False
    code = sample.get("error_code")
    if sample.get("origin") == "local" or code in LOCAL_QUEUE_CODES:
        return True, False, False, False
    if code in OVERLOAD_CODES:
        return False, True, False, False
    return False, False, True, False


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[rank]


def _latency_projection(rows):
    """{model: {status: {wait_ms/first_event_ms/first_content_ms: {p50, count}, count}}"""
    out = {}
    now = time.time()
    for row in rows:
        for sample in row["samples"]:
            if now - sample.get("ended_at", now) > LATENCY_WINDOW:
                continue
            model = sample.get("model")
            status = sample.get("status", "failed")
            bucket = out.setdefault(model, {}).setdefault(status, {})
            bucket["count"] = bucket.get("count", 0) + 1
            for field in ("wait_ms", "first_event_ms", "first_content_ms"):
                value = sample.get(field)
                if value is not None:
                    bucket.setdefault(field, []).append(value)
    for models in out.values():
        for status, bucket in models.items():
            count = bucket["count"]
            models[status] = {field: dict(p50=_percentile(bucket.get(field), 0.5), count=count)
                              for field in ("wait_ms", "first_event_ms", "first_content_ms")}
            models[status]["count"] = count
    return out


def _errors_projection(rows):
    out = {}
    for row in rows:
        for sample in row["samples"]:
            model = sample.get("model")
            entry = out.setdefault(model, dict(local_queue_rejected=0, upstream_overloaded=0,
                                               other_failed=0, cancelled=0))
            local, overloaded, other, cancelled = classify(sample)
            if local:
                entry["local_queue_rejected"] += 1
            if overloaded:
                entry["upstream_overloaded"] += 1
            if other:
                entry["other_failed"] += 1
            if cancelled:
                entry["cancelled"] += 1
    return out


class MetricsPublisher:
    """Best-effort writer; every method swallows monitoring failures."""

    def __init__(self, pod=None):
        self.pod = pod or _pod_id()

    def publish(self, tickets, samples, gates=None):
        # tickets may be one ticket dict, a list, or the admission state mapping.
        if isinstance(tickets, dict) and "phase" in tickets:
            tickets = [tickets]
        elif isinstance(tickets, dict):
            tickets = list(tickets.values())
        now = time.time()
        inflight = sum(1 for t in tickets if t.get("phase") == "run"
                       and ("expires" not in t or t["expires"] > now))
        queued = sum(1 for t in tickets if t.get("phase") == "wait")
        lease_expired = sum(1 for t in tickets
                            if t.get("phase") == "run" and t.get("expires", 0) <= now)
        try:
            with closing(_connect(timeout=2)) as db, db, db.cursor() as cur:
                # Reap rows from pods that went away (restarts mint new ids).
                cur.execute(f"DELETE FROM {TABLE} WHERE seen_at < NOW() - INTERVAL '1 hour'")
                cur.execute(
                    f"""INSERT INTO {TABLE} (pod, seen_at, inflight, queued, lease_expired_inflight, gates, samples)
                        VALUES (%s, NOW(), %s, %s, %s, %s, %s)
                        ON CONFLICT (pod) DO UPDATE SET seen_at = NOW(), inflight = EXCLUDED.inflight,
                            queued = EXCLUDED.queued, lease_expired_inflight = EXCLUDED.lease_expired_inflight,
                            gates = EXCLUDED.gates, samples = EXCLUDED.samples""",
                    (self.pod, inflight, queued, lease_expired,
                     json.dumps(gates or {}), json.dumps(samples[-SAMPLE_CAP:])))
        except Exception:  # noqa: BLE001 - never break inference for monitoring
            log.error("subscription_metrics_publish_failed")


def snapshot(stale_after=STALE_AFTER):
    """Cross-pod aggregate for the admin API. Raises on DB failure (read path)."""
    with closing(_connect(timeout=3)) as db, db.cursor() as cur:
        cur.execute(f"SET LOCAL statement_timeout = 3000")
        cur.execute(f"""SELECT pod, EXTRACT(EPOCH FROM (NOW() - seen_at))::int AS age,
                             inflight, queued, lease_expired_inflight, gates, samples
                        FROM {TABLE}""")
        rows = [{"pod": r[0], "age": r[1], "inflight": r[2], "queued": r[3],
                 "lease_expired_inflight": r[4], "gates": r[5], "samples": r[6]}
                for r in cur.fetchall()]
        # Shared cooldown truth lives in the admission row, not in per-pod views.
        admission_gates = {}
        try:
            cur.execute("SELECT state->'gates' FROM manage.subscription_admission")
            for (gates,) in cur.fetchall():
                for scope, gate in (gates or {}).items():
                    remaining = max(0, int(gate.get("until", 0)) - time.time())
                    admission_gates[scope] = max(admission_gates.get(scope, 0), remaining)
        except Exception:  # noqa: BLE001 - table may not exist yet
            admission_gates = {}
    now = time.time()
    fresh = [r for r in rows if r["age"] <= stale_after]
    stale = [r for r in rows if r["age"] > stale_after]
    mixed = bool(fresh) and bool(stale)
    # No reporting pod at all: unknown, never a zero-guess.
    counted = (not stale) and bool(rows)
    inflight = sum(r["inflight"] for r in fresh) if counted else None
    queued = sum(r["queued"] for r in fresh) if counted else None
    lease_expired = sum(r["lease_expired_inflight"] for r in fresh) if counted else None
    gates = dict(admission_gates)
    for r in fresh:
        for scope, gate in (r["gates"] or {}).items():
            remaining = max(0, int(gate.get("until", 0) - now))
            gates[scope] = max(gates.get(scope, 0), remaining)
    samples_rows = fresh if not stale else rows
    return dict(
        inflight=inflight, queued=queued, lease_expired_inflight=lease_expired,
        gates={scope: dict(remaining_seconds=v) for scope, v in gates.items()},
        latency=_latency_projection(samples_rows),
        errors=_errors_projection(samples_rows),
        pods=[r["pod"] for r in rows],
        stale_pods=len(stale),
        fresh=not stale,
        mixed_fresh_and_stale=mixed,
    )


# --- per-pod live registry -------------------------------------------------

_active = None          # LiveRegistry once install() ran; None = monitoring off


def activate(registry=None):
    global _active
    _active = registry or LiveRegistry()
    return _active


def current():
    return _active


class LiveRegistry:
    """In-memory live grants plus terminal samples for this pod.

    Every method is best-effort and never raises into the inference path.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.tickets = {}       # request_id -> ticket projection
        self.samples = []
        self.gates = {}         # scope -> until (epoch seconds)
        self.publisher = MetricsPublisher()
        self._beat = None

    # -- live tickets --
    def ticket_open(self, rid, model, phase, expires=None):
        with self.lock:
            self.tickets[rid] = dict(model=model, phase=phase, expires=expires)

    def ticket_phase(self, rid, phase, expires=None):
        with self.lock:
            if rid in self.tickets:
                self.tickets[rid]["phase"] = phase
                if expires is not None:
                    self.tickets[rid]["expires"] = expires

    def ticket_close(self, rid):
        with self.lock:
            self.tickets.pop(rid, None)

    def live_tickets(self):
        with self.lock:
            return [dict(t, rid=rid) for rid, t in self.tickets.items()]

    # -- terminal samples --
    def record(self, sample):
        with self.lock:
            self.samples.append(sample)
            if len(self.samples) > SAMPLE_CAP:
                del self.samples[:-SAMPLE_CAP]

    # -- shared cooldown view --
    def gate(self, scope, until):
        with self.lock:
            prior = self.gates.get(scope, 0)
            if until > prior:
                self.gates[scope] = until

    def gate_clear(self, scope):
        with self.lock:
            self.gates.pop(scope, None)

    # -- publication --
    def publish(self):
        with self.lock:
            tickets = list(self.tickets.values())
            samples = list(self.samples)
            gates = {scope: dict(until=until) for scope, until in self.gates.items()}
        self.publisher.publish(tickets, samples, gates)

    def start_heartbeat(self, interval=HEARTBEAT_SECONDS):
        if self._beat is not None:
            return

        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.publish()
                except Exception:  # noqa: BLE001
                    pass

        thread = threading.Thread(target=loop, daemon=True, name="subscription-metrics")
        thread.start()
        self._beat = thread


def record_gate(scope, until):
    """Note a shared cooldown opened by this pod (epoch seconds)."""
    if _active is not None:
        _active.gate(scope, until)


def record_gate_clear(scope):
    if _active is not None:
        _active.gate_clear(scope)

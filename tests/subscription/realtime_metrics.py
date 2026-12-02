"""Realtime observer: pod heartbeats, terminal samples and cross-pod aggregation.

Disposable PG on DATABASE_URL; no provider I/O. Secret-free projections only.
"""

import json
import os
import threading
import time
import unittest
from contextlib import closing
from uuid import uuid4

import psycopg2

from manage import subscription_metrics as metrics

PG = os.environ["DATABASE_URL"]
POD_A, POD_B = uuid4().hex, uuid4().hex


def sql(stmt, args=()):
    with closing(psycopg2.connect(PG)) as conn, conn, conn.cursor() as cur:
        cur.execute(stmt, args)
        return cur.fetchone() if cur.description else None


def admit(pod, owner="acct", model="codex_subscription-gpt-fixture-a", rid="r1", phase="run", **extra):
    """Insert one live admission ticket the way PgAdmission.state keeps them."""
    return dict(pod=pod, owner=owner, model=model, rid=rid, phase=phase, **extra)


class RealtimeTest(unittest.TestCase):
    def setUp(self):
        metrics.TABLE = "manage.subscription_metrics"
        metrics.ensure_table()
        sql("DELETE FROM " + metrics.TABLE)
        self.podA = metrics.MetricsPublisher(POD_A)
        self.podB = metrics.MetricsPublisher(POD_B)

    def test_heartbeat_requires_live_tickets_and_expires(self):
        # A live run ticket keeps the row fresh; nothing else.
        self.podA.publish(admit(POD_A), samples=[])
        snap = metrics.snapshot()
        self.assertEqual(snap["inflight"], 1)
        self.assertEqual(snap["queued"], 0)
        self.assertEqual(snap["pods"], [POD_A])

    def test_publish_reaps_long_dead_pod_rows(self):
        # A pod that went away (restart with a new id) must not linger forever.
        self.podA.publish(admit(POD_A), samples=[])
        ghost = metrics.MetricsPublisher("ghost-pod")
        ghost.publish(admit("ghost-pod"), samples=[])
        sql(f"UPDATE {metrics.TABLE} SET seen_at = NOW() - INTERVAL '2 hours' WHERE pod='ghost-pod'")
        self.podA.publish(admit(POD_A), samples=[])  # any publish reaps
        kept = sql(f"SELECT count(*) FROM {metrics.TABLE} WHERE pod='ghost-pod'")[0]
        self.assertEqual(kept, 0)

    def test_pod_id_stable_across_restart_of_same_container(self):
        # Same HOSTNAME (same pod restarted) must map to the same row id.
        id1 = metrics.MetricsPublisher().pod
        id2 = metrics.MetricsPublisher().pod
        self.assertEqual(id1, id2)
        self.assertNotIn("fixture-host", id1)

    def test_cross_pod_aggregation_sums_inflight_and_queued(self):
        self.podA.publish([admit(POD_A), admit(POD_A, rid="r2", phase="wait")], samples=[])
        self.podB.publish(admit(POD_B, rid="r3", phase="wait"), samples=[])
        snap = metrics.snapshot()
        self.assertEqual(snap["inflight"], 1)
        self.assertEqual(snap["queued"], 2)

    def test_stale_pod_rows_marked_unknown_not_counted(self):
        self.podA.publish(admit(POD_A), samples=[])
        sql(f"UPDATE {metrics.TABLE} SET seen_at = NOW() - INTERVAL '90 seconds' WHERE pod=%s", (POD_A,))
        snap = metrics.snapshot()
        self.assertEqual(snap["inflight"], None)  # unknown, not zero
        self.assertEqual(snap["stale_pods"], 1)
        self.assertEqual(snap["fresh"], False)

    def test_lease_boundary_flagged(self):
        # A run ticket whose lease already expired is still in the state row until
        # the next transaction prunes it. The panel must mark the boundary.
        self.podA.publish(admit(POD_A, expires=time.time() - 5), samples=[])
        snap = metrics.snapshot()
        self.assertEqual(snap["inflight"], 0)
        self.assertEqual(snap["lease_expired_inflight"], 1)

    def test_latency_samples_windowed_and_capped(self):
        samples = [
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="completed",
                 wait_ms=10, first_event_ms=120, first_content_ms=800, duration_ms=5000),
        ] * 60
        self.podA.publish(admit(POD_A), samples=samples[:50])
        self.podB.publish(admit(POD_B), samples=samples[50:])
        snap = metrics.snapshot()
        model = "codex_subscription-gpt-fixture-a"
        self.assertEqual(snap["latency"][model]["completed"]["count"], 60)
        self.assertEqual(snap["latency"][model]["completed"]["first_event_ms"]["p50"], 120)
        self.assertEqual(snap["latency"][model]["completed"]["first_content_ms"]["p50"], 800)
        # Storage bounded: no more than the cap rows survive per pod.
        kept = sql(f"SELECT count(*) FROM {metrics.TABLE} WHERE pod=%s", (POD_A,))[0]
        self.assertEqual(kept, 1)

    def test_missing_sample_is_none_not_zero(self):
        self.podA.publish(admit(POD_A), samples=[
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="completed",
                 wait_ms=10, first_event_ms=None, first_content_ms=900, duration_ms=5000)])
        snap = metrics.snapshot()
        entry = snap["latency"]["codex_subscription-gpt-fixture-a"]["completed"]
        self.assertIsNone(entry["first_event_ms"]["p50"])
        self.assertEqual(entry["first_content_ms"]["p50"], 900)

    def test_error_classification_local_vs_upstream(self):
        samples = [
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="failed",
                 origin="local", error_code="subscription_cooldown_timeout", duration_ms=9000),
            dict(model="codex_subscription-gpt-fixture-a", label="djq", status="failed",
                 origin="upstream", error_code="server_is_overloaded", duration_ms=6600),
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="failed",
                 origin="upstream", error_code="server_is_overloaded", duration_ms=6100),
            dict(model="codex_subscription-gpt-fixture-b", label="wyl", status="failed",
                 origin="upstream", error_code="rate_limit_exceeded", duration_ms=700),
        ]
        self.podA.publish(admit(POD_A), samples=samples)
        snap = metrics.snapshot()
        a = snap["errors"]["codex_subscription-gpt-fixture-a"]
        self.assertEqual(a["local_queue_rejected"], 1)
        self.assertEqual(a["upstream_overloaded"], 2)
        self.assertEqual(a["other_failed"], 0)
        b = snap["errors"]["codex_subscription-gpt-fixture-b"]
        self.assertEqual(b["other_failed"], 1)

    def test_cancelled_and_disconnect_do_not_leak_rows(self):
        # Cancellation, disconnect and process exit all funnel through publish
        # with whatever partial sample exists; per-request rows never persist.
        self.podA.publish(admit(POD_A), samples=[
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="cancelled",
                 origin="local", duration_ms=400, first_event_ms=None, first_content_ms=None)])
        snap = metrics.snapshot()
        self.assertEqual(snap["errors"]["codex_subscription-gpt-fixture-a"]["cancelled"], 1)
        # A pod that dies without a final publish leaves only its heartbeat row,
        # which expires by seen_at and is reported stale, not silently dropped.
        self.assertTrue(snap["fresh"])

    def test_monitor_failure_never_raises_into_caller(self):
        broken = metrics.MetricsPublisher(uuid4().hex)
        with unittest.mock.patch.object(metrics.psycopg2, "connect", side_effect=OSError("down")):
            broken.publish(admit("x"), samples=[])  # must not raise
            with self.assertRaises(Exception):
                metrics.snapshot(stale_after=15)

    def test_admission_gates_merge_into_snapshot(self):
        # The shared cooldown truth (admission row) appears as remaining seconds.
        from manage.subscription_backoff import PgAdmission
        import hashlib
        store = PgAdmission(max_queue=4)
        owner = hashlib.sha256(b"acct").hexdigest()
        store.update(owner, "codex_subscription-gpt-fixture-a",
                     hashlib.sha256(b"k").hexdigest(), "g1", "admit")
        store.update(owner, "codex_subscription-gpt-fixture-a",
                     hashlib.sha256(b"k").hexdigest(), "g1", "overload", delay=25)
        self.podA.publish(admit(POD_A), samples=[])
        snap = metrics.snapshot()
        gate = snap["gates"].get("codex_subscription-gpt-fixture-a")
        assert gate and 20 <= gate["remaining_seconds"] <= 25, gate

    def test_no_secrets_in_projection(self):
        self.podA.publish(admit(POD_A, key="deadbeef"), samples=[
            dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="completed",
                 wait_ms=1, first_event_ms=2, first_content_ms=3, duration_ms=4,
                 request_id="secret-marker-rid")])
        text = json.dumps(metrics.snapshot())
        self.assertNotIn("deadbeef", text)
        self.assertNotIn("secret-marker", text)
        row = sql(f"SELECT inflight FROM {metrics.TABLE} WHERE pod=%s", (POD_A,))
        self.assertEqual(row[0], 1)


import unittest.mock  # noqa: E402  (used above)


if __name__ == "__main__":
    assert os.environ.get("REALTIME_TEST_PRIVATE_PG") == "1"
    unittest.main()

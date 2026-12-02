"""Wiring: timing marks, per-pod live registry, sample capture, admin API projection.

Runs against the real ASGI app with synthetic provider I/O and disposable PG.
"""

import asyncio
import json
import logging
import os
import sys
import time
from contextlib import closing

import psycopg2


async def check(call, app, keys, PUBLIC, attempts, bodies):
    from manage import subscription_metrics as metrics

    metrics.ensure_table()
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:
        with db, db.cursor() as cur:
            cur.execute("DELETE FROM " + metrics.TABLE)
            # A prior case's overload fixture leaves a 308s shared gate; start clean.
            cur.execute("DROP TABLE IF EXISTS manage.subscription_admission")
    registry = metrics.current()
    assert registry is not None
    registry.samples.clear()
    label = "lbw-key"
    slow = {"stream": True, "input": "hello"}

    # 1. A completing streamed request records a sample with first-event and
    #    first-content timings measured on the real stream path.
    started = time.monotonic()
    r = await call(label, extra=slow)
    assert r.status_code == 200 and "response.completed" in r.text, r.status_code
    sample = registry.samples[-1]
    assert sample["model"] == PUBLIC and sample["label"] == label
    assert sample["status"] == "completed"
    assert isinstance(sample["first_event_ms"], int) and sample["first_event_ms"] >= 0
    assert isinstance(sample["first_content_ms"], int)
    assert sample["first_content_ms"] >= sample["first_event_ms"], sample
    assert "request_id" not in sample and "key" not in sample

    # 2. A locally rejected request records a classified local sample, no timing marks.
    # Open a real model gate in shared PG the way an overload would.
    from manage.subscription_backoff import PgAdmission

    store = PgAdmission(max_wait=0.2)
    import hashlib
    owner = hashlib.sha256(b"fixture").hexdigest()
    store.update(owner, PUBLIC, hashlib.sha256(b"k").hexdigest(), "gate-probe", "overload", delay=2)
    r2 = await call("djq-key", extra=slow)
    assert r2.status_code == 429, r2.status_code
    sample2 = [s for s in registry.samples if s["label"] == "djq-key"][-1]
    assert sample2["status"] == "failed" and sample2["origin"] == "local"
    assert sample2["first_event_ms"] is None and sample2["first_content_ms"] is None
    local, over, other, cancelled = metrics.classify(sample2)
    assert local and not over and not other and not cancelled

    # 3. An upstream overload records an upstream_overloaded sample.
    metrics.record_gate_clear(PUBLIC)
    # Let the synthetic gate expire so the overload reaches the wire.
    await asyncio.sleep(2.3)
    r3 = await call(label, extra={"stream": True, "input": "overload"})
    assert r3.status_code == 200 and "response.failed" in r3.text
    sample3 = [s for s in registry.samples if s["label"] == label][-1]
    assert sample3["error_code"] == "server_is_overloaded"
    assert metrics.classify(sample3)[1] is True

    # 4. Live registry: during an in-flight stream the ticket is visible.
    holder = asyncio.Event()
    release = asyncio.Event()

    original_aiter = type(bodies[0]).__aiter__

    async def held_aiter(self):
        if self.request.get("input") == "hold_stream":
            await holder.wait()
        async for frame in original_aiter(self):
            yield frame

    import manage.subscription_owner as owner_mod
    type(bodies[0]).__aiter__ = held_aiter
    before_bodies = len(bodies)
    # r3's overload opened a long shared gate for PUBLIC; hold on the sibling model.
    sibling = "codex_subscription-gpt-fixture-b"
    inflight = asyncio.create_task(call("wyl-key", model=sibling, extra={"stream": True, "input": "hold_stream"}))
    try:
        async def ticket_running():
            while True:
                live = registry.live_tickets()
                if live and all(t["phase"] == "run" for t in live):
                    return live
                await asyncio.sleep(0.02)
        live = await asyncio.wait_for(ticket_running(), 10)
        assert any((t.get("expires") or 0) > time.time() for t in live)
    finally:
        holder.set()
        type(bodies[0]).__aiter__ = original_aiter
        await asyncio.wait_for(inflight, 10)

    # After completion the ticket leaves the registry (no permanent leak).
    deadline = time.monotonic() + 5
    while registry.live_tickets() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not registry.live_tickets(), registry.live_tickets()

    # 5. Publish produces a cross-pod readable snapshot with the right shape.
    registry.publish()
    snap = metrics.snapshot()
    assert snap["fresh"] is True and snap["stale_pods"] == 0
    assert snap["inflight"] == 0 and snap["queued"] == 0
    assert PUBLIC in snap["errors"]
    assert snap["errors"][PUBLIC]["local_queue_rejected"] >= 1
    assert snap["errors"][PUBLIC]["upstream_overloaded"] >= 1

    # 6. Admin API contract (auth, same-origin, projection shape) is covered by
    #    realtime_api.py against the real router; here only the endpoint sanity.
    ok = await app.get("/manage/api/subscription/realtime")
    assert ok.status_code in (302, 404), ok.status_code

    print("CHECK realtime_wire_timing_registry_and_projection")

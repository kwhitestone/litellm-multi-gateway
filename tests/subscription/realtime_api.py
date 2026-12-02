"""Admin API contract for the realtime endpoint: session, same-origin, projection shape."""

import json
import os
import time
from contextlib import closing
from unittest.mock import patch

os.environ.setdefault("GATEWAY_MASTER_KEY", "sk-fixture-master")

import psycopg2
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from manage import auth, subscription_login, subscription_metrics as metrics
from manage.subscription_login import _realtime_state, REALTIME_TTL


def main():
    metrics.ensure_table()
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:
        with db, db.cursor() as cur:
            cur.execute("DELETE FROM " + metrics.TABLE)

    app = FastAPI()
    app.include_router(subscription_login.router)

    anon = TestClient(app, follow_redirects=False)
    r = anon.get("/manage/api/subscription/realtime")
    assert r.status_code == 302 and r.headers["location"].startswith("/manage/login"), r.status_code
    forged = TestClient(app, follow_redirects=False, cookies={auth.COOKIE_NAME: "x.y"})
    assert forged.get("/manage/api/subscription/realtime").status_code == 302

    admin = TestClient(app, follow_redirects=False,
                       cookies={auth.COOKIE_NAME: auth.sign_session(int(time.time()) + 600)})
    crossed = admin.get("/manage/api/subscription/realtime",
                        headers={"Origin": "https://example.invalid"})
    sibling = admin.get("/manage/api/subscription/realtime", headers={"Sec-Fetch-Site": "same-site"})
    assert crossed.status_code == sibling.status_code == 403

    # No pod has published: unavailable, never a zero-guess.
    _realtime_state.update(snapshot=None, at=0.0, error=None, updated_at=None)
    empty = admin.get("/manage/api/subscription/realtime")
    assert empty.status_code == 200 and empty.headers.get("cache-control") == "no-store"
    body = empty.json()
    assert body["status"] == "unavailable" and body["inflight"] is None and body["updated_at"] is None

    # A publishing pod makes it fresh; DB failure degrades to stale with the last good sample.
    registry = metrics.activate()
    registry.ticket_open("rid", "codex_subscription-gpt-fixture-a", "run",
                         expires=time.time() + 30)
    registry.record(dict(model="codex_subscription-gpt-fixture-a", label="lbw", status="completed",
                         wait_ms=5, first_event_ms=90, first_content_ms=700, duration_ms=4000,
                         ended_at=time.time()))
    registry.publish()
    time.sleep(REALTIME_TTL + 0.2)  # let the cached empty snapshot expire
    ok = admin.get("/manage/api/subscription/realtime")
    body = ok.json()
    assert body["status"] == "fresh" and body["inflight"] == 1 and body["queued"] == 0
    assert body["errors"]["codex_subscription-gpt-fixture-a"]["local_queue_rejected"] == 0
    assert body["latency"]["codex_subscription-gpt-fixture-a"]["completed"]["first_event_ms"]["p50"] == 90
    assert body["latency"]["codex_subscription-gpt-fixture-a"]["completed"]["first_content_ms"]["p50"] == 700
    text = json.dumps(body)
    for marker in ("sk-fixture", "fixture-access", "Bearer"):
        assert marker not in text, marker

    # Every reporting pod silent: read succeeds but status must not be "fresh".
    import psycopg2 as _pg
    with closing(_pg.connect(os.environ["DATABASE_URL"])) as _db:
        with _db, _db.cursor() as _cur:
            _cur.execute(f"UPDATE {metrics.TABLE} SET seen_at = NOW() - INTERVAL '90 seconds'")
    _realtime_state.update(snapshot=None, at=0.0, error=None, updated_at=None)
    silent = admin.get("/manage/api/subscription/realtime")
    assert silent.status_code == 200
    sb = silent.json()
    assert sb["status"] == "stale" and sb["inflight"] is None and sb["error"], sb

    with patch.object(metrics, "snapshot", side_effect=OSError("db down")):
        # force a cache miss
        _realtime_state.update(snapshot=None, at=0.0, error=None, updated_at=None)
        degraded = admin.get("/manage/api/subscription/realtime")
    assert degraded.status_code == 200
    db = degraded.json()
    assert db["status"] == "unavailable" and db["error"], db

    # Page assembly includes all three panels in order.
    page = admin.get("/manage/subscription")
    assert page.status_code == 200
    text = page.text
    for marker in ("订阅 owner 登录", "账号用量", "实时观测", "订阅放行名单"):
        assert marker in text, marker
    assert text.index("账号用量") < text.index("实时观测") < text.index("订阅放行名单")
    print("CHECK realtime_api_admin_contract")


if __name__ == "__main__":
    main()

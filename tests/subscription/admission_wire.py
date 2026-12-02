"""Real router, ASGI, native spend builder and disposable PG; all provider I/O is synthetic."""
import asyncio
import json
import logging
import threading
from dataclasses import replace
from unittest.mock import patch

import litellm
from litellm.proxy import proxy_server as proxy
from litellm.proxy.hooks.proxy_track_cost_callback import _ProxyDBLogger
from litellm.proxy.spend_tracking.spend_tracking_utils import get_logging_payload


async def check(call, admission, model, attempts):
    proxy.general_settings["store_prompts_in_spend_logs"] = True
    rows = []
    async def capture(**kw):
        row = get_logging_payload(kw['kwargs'], kw['completion_response'], kw['start_time'], kw['end_time'])
        rows.append(row)

    async def request(label, text, target=model):
        return await call(label, model=target, extra={'stream': True, 'input': text})

    other = 'codex_subscription-gpt-fixture-b'
    logger = _ProxyDBLogger()
    litellm.callbacks.append(logger)
    try:
        with patch.object(proxy.proxy_logging_obj.db_spend_update_writer, 'update_database', capture):
            original = admission.update
            def unavailable_on_publish(*args, **kwargs):
                if args[4] == 'overload':
                    raise OSError('private-fixture-diagnostic')
                return original(*args, **kwargs)
            with patch.object(admission,'update',unavailable_on_publish):
                busy = await request('lbw-key', 'overload')
            assert not admission.pending  # release flushes the pending signal to shared PG
            assert busy.status_code == 200 and 'response.failed' in busy.text
            start = len(attempts)
            with patch.object(logging.getLogger('uvicorn.error'), 'info') as logs:
                local = await request('djq-key', 'private-admission-marker')
            assert len(attempts) == start, 'another key dispatched during cooldown'
            assert local.status_code == 429 and int(local.headers['retry-after']) > 0
            assert local.headers['x-request-id'] != busy.headers['x-request-id']
            error = local.json()['error']
            assert error['origin'] == 'local' and error['code'] == 'subscription_cooldown_timeout'
            assert 'response.completed' not in local.text and 'usage' not in local.text
            terminal = [json.loads(x.args[1]) for x in logs.call_args_list if x.args[0] == 'subscription_terminal %s']
            assert len(terminal) == 1 and terminal[0]['origin'] == 'local'
            assert terminal[0]['request_id'] == error['request_id'] == local.headers['x-request-id']
            assert (await request('djq-key','hello',other)).status_code == 200
            http = await request('lbw-key','rate_http',other)
            assert http.status_code == 429 and http.json()['error']['origin'] == 'upstream'
            assert http.headers['retry-after'] == '12'
            # An uncoded provider 429 cannot open the overload gate.
            coded = await request('lbw-key','overload_http',other)
            assert coded.status_code == 503 and coded.headers['retry-after'] == '2'
            assert coded.json()['error']['code'] == 'server_is_overloaded'
            assert 'private-fixture-diagnostic' not in coded.text
            for wire in (local, http, coded):
                matching = [r for r in rows if r['request_id'] == wire.headers['x-request-id']]
                assert len(matching) == 1, ('uncorrelated spend',wire.json()['error']['code'],len(matching))
                meta = matching[0]['metadata']
                if isinstance(meta,str):
                    meta = json.loads(meta)
                assert meta['error_information']['error_code'] == wire.json()['error']['code']
                assert 'private-admission-marker' not in str(matching)
            start = len(attempts)
            with patch.object(admission, 'update', side_effect=OSError('private-fixture-diagnostic')):
                closed = await request('lbw-key','hello')
                assert closed.status_code == 503 and closed.json()['error']['code'] == 'subscription_admission_unavailable'
                assert len(attempts) == start
                ordinary = await call('wide','legacy-control','/v1/chat/completions')
                assert ordinary.status_code == 200 and attempts[-1] == 'legacy'
                start = len(attempts)
            # Hold a synthetic waiter, disconnect it, and verify no queued or running lease survives.
            admission.max_wait = 4
            queued = threading.Event()
            original_update = admission.update
            def watched(*args, **kwargs):
                result = original_update(*args, **kwargs)
                if result.state == 'wait':
                    queued.set()
                return result
            with patch.object(admission, 'update', watched):
                pending = asyncio.create_task(request('lbw-key','cancel_in_queue',other))
                assert await asyncio.to_thread(queued.wait, 2)
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            import psycopg2
            from contextlib import closing
            import os
            with closing(psycopg2.connect(os.environ['DATABASE_URL'])) as db, db.cursor() as cur:
                cur.execute("SELECT count(*) FROM manage.subscription_admission a, jsonb_each(a.state->'tickets') t")
                assert cur.fetchone()[0] == 0
            assert len(attempts) == start

            # Owner is replaced while a new probe is waiting. Its old credential must never go on wire.
            from manage.subscription_store import OwnerStore
            before = OwnerStore.snapshot
            snapshots = []
            def changed(store):
                snapshot = before(store)
                snapshots.append(True)
                return snapshot if len(snapshots) == 1 else replace(snapshot, account_id='another-fixture')
            with patch.object(OwnerStore,'snapshot',changed):
                denied = await request('lbw-key','changed_owner',other)
            assert denied.status_code == 503 and denied.json()['error']['code'] == 'subscription_owner_changed'
            assert len(attempts) == start
            probe = await request('djq-key','hello',other)
            assert probe.status_code == 200 and 'response.completed' in probe.text and len(attempts) == start+1
            print('CHECK shared_pg_admission_http_sse_and_spend')
    finally:
        litellm.callbacks.remove(logger)

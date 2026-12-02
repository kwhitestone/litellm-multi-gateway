"""Postgres-backed admission for the single subscription owner, scoped to account + model.

The row lock is held only during a state transition, never during provider I/O.
The DB clock drives all expiry. A generation token fences late probe completions.
"""
import asyncio
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
import time
import threading

import anyio
from fastapi import HTTPException

from .subscription_pgstore import _connect

LEASE = 30
FALLBACK_DELAY = 5
TABLE = 'manage.subscription_admission'
log = logging.getLogger('uvicorn.error')


@dataclass(frozen=True)
class Decision:
    state: str
    retry: int = 0


class PgAdmission:
    def __init__(self, max_queue=32, max_wait=10):
        self.max_queue = max_queue
        self.max_wait = max_wait
        self.ready = False
        self.limiter = anyio.CapacityLimiter(8)
        self.pending = {}
        self.pending_lock = threading.Lock()

    @classmethod
    def configured(cls):
        def bound(name, default, maximum):
            value = int(os.getenv(name, str(default)))
            if not 0 <= value <= maximum:
                raise ValueError('invalid subscription queue setting')
            return value
        return cls(bound('SUBSCRIPTION_QUEUE_LIMIT', 32, 256),
                   bound('SUBSCRIPTION_QUEUE_WAIT_SECONDS', 10, 120))

    def update(self, owner, model, key, rid, action, *, delay=None, account=False, deadline=None):
        # A failed publication stays on this pod until the database accepts it.
        # Serialize replay with the owner row. Never retry a provider request.
        with closing(_connect(timeout=2)) as db, db, db.cursor() as cur:
            if not self.ready:
                cur.execute('SELECT pg_advisory_xact_lock(95469922)')
                cur.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                    owner TEXT PRIMARY KEY, version BIGINT NOT NULL DEFAULT 0,
                    state JSONB NOT NULL DEFAULT '{{}}')""")
            cur.execute(f"INSERT INTO {TABLE}(owner) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
            cur.execute(f"SELECT version,state FROM {TABLE} WHERE owner=%s FOR UPDATE", (owner,))
            version, state = cur.fetchone()
            cur.execute('SELECT extract(epoch FROM clock_timestamp())::double precision')
            now = cur.fetchone()[0]
            with self.pending_lock:
                pending = {k:v for k,v in self.pending.items() if k[0] == owner}
            for (_, scope), (event, end) in pending.items():
                remaining = max(0, math.ceil(end - time.monotonic()))
                self.transition(state, now, scope, key, event, 'overload', remaining, scope == '*')
            if deadline is not None and time.monotonic() >= deadline:
                action = 'timeout'
            decision = self.transition(state, now, model, key, rid, action, delay, account)
            cur.execute(f"UPDATE {TABLE} SET version=version+1,state=%s WHERE owner=%s AND version=%s",
                        (json.dumps(state), owner, version))
            assert cur.rowcount == 1
        with self.pending_lock:
            for k,v in pending.items():
                if self.pending.get(k) == v:
                    self.pending.pop(k)
        self.ready = True
        return decision

    def transition(self, state, now, model, key, rid, action, delay, account):
        gates = state.setdefault('gates', {})
        tickets = state.setdefault('tickets', {})
        served = state.setdefault('served', {})
        for identifier in [i for i, t in tickets.items() if t['expires'] <= now]:
            del tickets[identifier]
        # Keep fair scheduling history only for subjects with live work.
        live_keys = {(scope, t['key']) for t in tickets.values() for scope in (t['model'], '*')}
        live_keys.update(((model, key), ('*', key)))
        live_keys = {scope + ':' + subject for scope, subject in live_keys}
        for gone in served.keys() - live_keys:
            del served[gone]
        ticket = tickets.get(rid)
        scopes = [scope for scope in ('*', model) if scope in gates]
        retry = max([1] + [math.ceil(gates[s]['until'] - now) for s in scopes])

        if action == 'overload':
            scope = '*' if account else model
            until = now + (FALLBACK_DELAY if delay is None else delay)
            prior = gates.get(scope, {})
            gates[scope] = dict(until=max(until, prior.get('until', 0)), epoch=rid, width=1, successes=0)
            return Decision('cooldown')
        if action == 'beat':
            if ticket and ticket['phase'] == 'run':
                ticket['expires'] = now + LEASE
            return Decision('beat')
        if action != 'admit':
            if ticket and action == 'done':
                for s, epoch in ticket['fences'].items():
                    gate = gates.get(s)
                    if gate and gate['epoch'] == epoch:
                        gate['successes'] += 1
                        if gate['successes'] >= gate['width']:
                            gate['successes'] = 0
                            gate['width'] *= 2
                            if gate['width'] >= 8:
                                del gates[s]
            tickets.pop(rid, None)
            return Decision(action, retry)

        def available(name):
            for scope in ('*', name):
                gate = gates.get(scope)
                if gate:
                    active = sum(t['phase'] == 'run' and t['fences'].get(scope) == gate['epoch']
                                 for t in tickets.values())
                    if gate['until'] > now or active >= gate['width']:
                        return False
            return True

        account_gate = '*' in gates
        queue = [t for t in tickets.values() if t['phase'] == 'wait' and (account_gate or t['model'] == model)]
        if ticket is None:
            seq = state['seq'] = state.get('seq', 0) + 1
            ticket = dict(model=model, key=key, seq=seq, phase='wait', fences={}, expires=now+LEASE)
            if queue or not available(model):
                same_key = sum(t['key'] == key for t in queue)
                if len(queue) >= self.max_queue or same_key >= math.ceil(self.max_queue / 2):
                    return Decision('full', retry)
            tickets[rid] = ticket
            queue.append(ticket)
        if ticket['phase'] == 'run':
            return Decision('duplicate')
        ticket['expires'] = now + LEASE
        eligible = (t for t in queue if available(t['model']))
        group = '*' if account_gate else model
        head = min(eligible, key=lambda t: (served.get(group + ':' + t['key'], 0), t['seq']), default=None)
        if head is not ticket:
            return Decision('wait', retry)
        state['clock'] = served[group + ':' + key] = state.get('clock', 0) + 1
        ticket.update(phase='run', fences={s:gates[s]['epoch'] for s in scopes})
        return Decision('run')


class RequestAdmission:
    def __init__(self, store, grant, account):
        self.store = store
        self.grant = grant
        self.owner = hashlib.sha256(account.encode()).hexdigest()
        self.key = hashlib.sha256(grant.identity.token.encode()).hexdigest()
        self.heartbeat = None
        self.closed = False
        self.overloads = {}
        self.waited_ms = None
        self._metrics_ticket_open = False

    async def update(self, action, **fields):
        # Finish the short transaction before cancellation can race its cleanup.
        return await anyio.to_thread.run_sync(lambda: self.store.update(
            self.owner, self.grant.model, self.key, self.grant.request_id, action, **fields), limiter=self.store.limiter)

    def reject(self, code, retry, status):
        self.grant.origin = 'local'
        self.grant.error = dict(code=code, type='service_unavailable_error', origin='local',
                                message='Subscription admission unavailable. Retry after %d seconds.' % retry,
                                headers={'retry-after': str(retry)})
        self.grant.http_status = status
        raise HTTPException(status, code)

    async def enter(self):
        deadline = time.monotonic() + self.store.max_wait
        waited = False
        entered_at = time.monotonic()
        self._metrics_open('wait')
        while True:
            try:
                if waited and await self.grant.disconnected():
                    raise asyncio.CancelledError
                expired = waited and time.monotonic() >= deadline
                result = await self.update('timeout' if expired else 'admit', deadline=deadline if waited else None)
            except Exception:
                self.reject('subscription_admission_unavailable', 1, 503)
            if result.state == 'run':
                if waited and (time.monotonic() >= deadline or await self.grant.disconnected()):
                    result = await self.update('timeout')
                    self.reject('subscription_cooldown_timeout', result.retry, 429)
                if waited:
                    self.waited_ms = round((time.monotonic() - entered_at) * 1000)
                self._metrics_open('run')
                self.heartbeat = asyncio.create_task(self.beat())
                return waited
            if result.state == 'duplicate':
                self.reject('subscription_duplicate_dispatch', 1, 503)
            if result.state != 'wait':
                self.reject('subscription_cooldown_' + result.state, result.retry, 429)
            waited = True
            await asyncio.sleep(max(0, min(0.5, deadline-time.monotonic())))

    def _metrics_open(self, phase):
        # Realtime observation only; every failure is swallowed by the registry.
        try:
            from . import subscription_metrics as metrics
            registry = metrics.current()
            expires = time.time() + LEASE if phase == 'run' else None
            if registry is not None and not self._metrics_ticket_open:
                registry.ticket_open(self.grant.request_id, self.grant.model, phase, expires=expires)
                self._metrics_ticket_open = True
            elif registry is not None:
                registry.ticket_phase(self.grant.request_id, phase, expires=expires)
        except Exception:  # noqa: BLE001
            pass

    async def beat(self):
        while True:
            await asyncio.sleep(LEASE / 3)
            try:
                await self.update('beat')
                self._metrics_renew()
            except Exception:
                log.error('subscription_admission_heartbeat_failed request_id=%s', self.grant.request_id)

    def _metrics_renew(self):
        try:
            from . import subscription_metrics as metrics
            registry = metrics.current()
            if registry is not None:
                registry.ticket_phase(self.grant.request_id, 'run', expires=time.time() + LEASE)
        except Exception:  # noqa: BLE001
            pass

    async def overload(self, delay, account):
        if account in self.overloads and (delay is None or delay == self.overloads[account]):
            return
        try:
            await self.update('overload', delay=delay, account=account)
            self.overloads[account] = delay
        except Exception:
            scope = '*' if account else self.grant.model
            key = (self.owner, scope)
            end = time.monotonic() + (FALLBACK_DELAY if delay is None else delay)
            with self.store.pending_lock:
                previous = self.store.pending.get(key)
                if previous is None or end > previous[1]:
                    self.store.pending[key] = (self.grant.request_id, end)
            log.error('subscription_cooldown_write_failed request_id=%s', self.grant.request_id)
        self._metrics_gate(account)

    def _metrics_gate(self, account):
        try:
            from . import subscription_metrics as metrics
            delay = self.overloads.get(account) or FALLBACK_DELAY
            metrics.record_gate('*' if account else self.grant.model, time.time() + delay)
        except Exception:  # noqa: BLE001
            pass

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.heartbeat:
            self.heartbeat.cancel()
            try:
                await self.heartbeat
            except asyncio.CancelledError:
                pass
        try:
            await self.update('done' if self.grant.status == 'completed' else 'drop')
        except Exception:
            log.error('subscription_admission_release_failed request_id=%s', self.grant.request_id)

"""Shared admission via independent connections to an explicitly disposable Postgres."""
import os
import unittest
from contextlib import closing
import psycopg2
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from manage.subscription_backoff import PgAdmission

class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.owner = uuid4().hex
        self.pod = PgAdmission(max_queue=4)
        self.other = PgAdmission(max_queue=4)

    def call(self, method, ticket, model='a', key='one', **kwargs):
        return self.other.update(self.owner, model, key, ticket, method, **kwargs)

    def test_retry_after_validation(self):
        from unittest.mock import patch
        from manage.subscription_transport import safe_error, retry_seconds
        with patch('manage.subscription_transport.time.time', return_value=120):
            self.assertEqual(retry_seconds('Thu, 01 Jan 1970 00:02:30 GMT'),30)
        for value in (True, -1, 86401, '99999999', 'garbage', '1.5'):
            self.assertIsNone(retry_seconds(value))
        self.assertEqual(safe_error({'headers':{'Retry-After':'3'}},
                         {'headers':{'retry-after':'6'}})['headers']['retry-after'], '6')

    def test_shared_recovery(self):
        self.call('admit', 'initial')
        self.call('admit', 'inflight')
        self.call('overload', 'initial', delay=25)
        self.assertEqual(self.call('admit','b',model='b').state, 'run')
        self.assertGreaterEqual(self.call('admit','q1').retry, 24)
        self.assertEqual(self.call('admit','q2').state,'wait')
        self.assertEqual(self.call('admit','q3').state,'full')
        self.assertEqual(self.call('admit','q4',key='two').state,'wait')
        self.assertEqual(self.call('done','inflight').state,'done')
        self.call('drop','q1')
        self.assertEqual(self.call('timeout','q2').state,'timeout')
        self.assertGreater(self.call('admit','q4',key='two').retry,0)

    def test_probe_fences_and_fairness(self):
        self.call('admit','s')
        self.call('overload','s',delay=0)
        self.assertEqual(self.call('admit','p').state,'run')
        self.assertEqual(self.call('admit','a1').state,'wait')
        self.assertEqual(self.call('admit','a2').state,'wait')
        self.assertEqual(self.call('admit','b1',key='two').state,'wait')
        self.call('done','p')
        self.assertEqual(self.call('admit','a2').state,'wait')
        self.assertEqual(self.call('admit','b1',key='two').state,'run')
        self.assertEqual(self.call('admit','a1').state,'run')
        self.call('overload','a1',delay=1)
        self.call('done','b1',key='two')
        self.assertEqual(self.call('admit','a2').state,'wait')

    def test_cross_pod_single_probe(self):
        self.call('admit','s')
        self.call('overload','s',delay=0,account=True)
        def admit(i):
            pod=(self.pod,self.other)[i%2]
            return pod.update(self.owner, str(i),str(i),str(i),'admit').state
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(admit,range(4))).count('run'),1)

    def test_expired_probe_is_fenced_after_restart(self):
        self.call('admit','seed')
        self.call('overload','seed',delay=0)
        self.assertEqual(self.call('admit','lost').state,'run')
        with closing(psycopg2.connect(os.environ['DATABASE_URL'])) as conn, conn, conn.cursor() as cur:
            cur.execute("SELECT state FROM manage.subscription_admission WHERE owner=%s",(self.owner,))
            issued = cur.fetchone()[0]['tickets']['lost']['expires']
        self.call('beat','lost')
        self.assertEqual(self.call('admit','waiting').state,'wait')
        with closing(psycopg2.connect(os.environ['DATABASE_URL'])) as conn, conn, conn.cursor() as cur:
            cur.execute("SELECT state FROM manage.subscription_admission WHERE owner=%s",(self.owner,))
            self.assertGreater(cur.fetchone()[0]['tickets']['lost']['expires'], issued)
            cur.execute("""UPDATE manage.subscription_admission
                           SET state=jsonb_set(state,'{tickets,lost,expires}','0')
                           WHERE owner=%s""",(self.owner,))
        self.other = PgAdmission()
        self.assertEqual(self.call('admit','waiting').state,'run')
        self.call('done','lost')
        self.assertEqual(self.call('admit','late').state,'wait')

    def test_recovery_opens_after_one_two_four_completions(self):
        self.call('admit','seed')
        self.call('overload','seed',delay=0)
        for width in (1,2,4):
            for n in range(width):
                self.assertEqual(self.call('admit',f'p{width}-{n}').state,'run')
            self.assertEqual(self.call('admit','overflow').state,'wait')
            self.call('drop','overflow')
            for n in range(width):
                self.call('done',f'p{width}-{n}')
        for n in range(12):
            self.assertEqual(self.call('admit',f'normal{n}').state,'run')

    def test_round_robin_and_total_limit(self):
        self.call('admit','seed')
        self.call('overload','seed',delay=0)
        self.call('admit','probe')
        for ticket,key in [('a1','one'),('a2','one'),('b1','two'),('b2','two')]:
            self.assertEqual(self.call('admit',ticket,key=key).state,'wait')
        self.assertEqual(self.call('admit','c1',key='third').state,'full')
        self.call('done','probe')
        self.assertEqual(self.call('admit','a1').state,'wait')
        self.assertEqual(self.call('admit','b1',key='two').state,'run')
        self.assertEqual(self.call('admit','b2',key='two').state,'wait')
        self.assertEqual(self.call('admit','a1').state,'run')

if __name__=='__main__':
    assert os.environ['BACKOFF_TEST_PRIVATE_PG']=='1'
    unittest.main()

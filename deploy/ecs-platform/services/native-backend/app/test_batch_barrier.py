import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from batch_barrier import Barrier, Monitor, identity, iso, process_identity
from gray_provider import atomic_json
from test_native_backend import BackendTests, Worker


class BarrierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name).resolve()
        self.jobs = []
        for n in range(3):
            job = {'id': 'job-'+str(n), 'start_mode': 'barrier', 'status': 'running',
                   'execution': {'nonce': str(n)*32, 'slot': n+1}}
            self.jobs.append(job)
        self.batch_id = identity([{'job_id': job['id']} for job in self.jobs])
        for job in self.jobs:
            job['batch_id'] = self.batch_id
            folder = self.state/'jobs'/job['id']
            folder.mkdir(parents=True)
            atomic_json(folder/'job.json', job)
        self.barrier = Barrier(self.state, self.batch_id)
        self.barrier.freeze(self.jobs)
        self.pid = patch('batch_barrier.process_identity', return_value='123')
        self.pid.start()
        self.addCleanup(self.pid.stop)

    def test_go_rfc3339_nanoseconds_supported_on_python39(self):
        from batch_barrier import epoch
        self.assertEqual(epoch('2026-11-16T12:34:56.123456789Z'),
                         epoch('2026-11-16T12:34:56.123456+00:00'))
        self.assertEqual(epoch('2026-11-16T20:34:56.123456789+08:00'),
                         epoch('2026-11-16T12:34:56.123456+00:00'))
        for digits in ('1', '12', '123', '1234', '12345', '123456', '1234567', '12345678', '123456789'):
            self.assertEqual(epoch('2026-11-16T12:34:56.' + digits + 'Z'),
                             epoch('2026-11-16T12:34:56.' + (digits+'000000')[:6] + 'Z'))
        with self.assertRaises(ValueError):
            epoch('2026-11-16T12:34:56.123456')

    def ready(self, job, token=None):
        self.barrier.register_controller(job, 900)
        atomic_json(self.barrier.directory/(job['id']+'.ready.json'),
                    {'schema': 1, 'batch_id': self.batch_id, 'job_id': job['id'],
                     'token': token or job['execution']['nonce'], 'run_id': 'run', 'task_id': 'task',
                     'ready_at': iso(1000), 'pid': 900, 'process_start_ticks': '123'})

    def test_no_release_until_every_member_ready_and_single_atomic_decision(self):
        for job in self.jobs[:-1]:
            self.ready(job)
        self.assertIsNone(self.barrier.tick(force=True))
        self.ready(self.jobs[-1])
        with ThreadPoolExecutor(max_workers=8) as pool:
            decisions = list(pool.map(lambda _: self.barrier.tick(force=True), range(20)))
        self.assertTrue(all(item == decisions[0] for item in decisions))
        self.assertEqual(decisions[0]['action'], 'release')
        self.assertEqual(len(decisions[0]['members']), 3)
        self.assertAlmostEqual(__import__('batch_barrier').epoch(decisions[0]['release_at']) -
                               __import__('batch_barrier').epoch(decisions[0]['decided_at']), 1, places=3)
        self.assertEqual(self.barrier.abort('late_failure'), decisions[0])

    def test_stale_token_aborts_without_release(self):
        self.ready(self.jobs[0], 'bad-token')
        self.assertEqual(self.barrier.tick(force=True)['action'], 'abort')
        self.assertIn('identity', self.barrier.decision()['reason'])

    def test_dead_reused_or_zombie_controller_cannot_release(self):
        for job in self.jobs:
            self.ready(job)
        with patch('batch_barrier.process_identity', return_value='124'):
            self.assertEqual(self.barrier.tick(force=True)['action'], 'abort')

    def test_worker_loss_before_ready_aborts_all(self):
        job = self.jobs[0]
        atomic_json(self.state/'jobs'/job['id']/'worker-started.json',
                    {'pid': 500, 'process_start_ticks': 'old', 'execution': job['execution']})
        self.assertIn('worker_lost', self.barrier.tick(force=True)['reason'])

    def test_cancel_and_terminal_before_release_abort(self):
        atomic_json(self.state/'jobs'/self.jobs[1]['id']/'worker-cancel.json', {})
        self.assertIn('cancelled', self.barrier.tick(force=True)['reason'])
        self.assertEqual(self.barrier.snapshot()['status'], 'aborted')

    def test_manifest_deadline_not_reset_by_restart(self):
        before = self.barrier.manifest()
        restarted = Barrier(self.state, self.batch_id)
        restarted.freeze(self.jobs)
        self.assertEqual(before, restarted.manifest())
        with patch('batch_barrier.time.time', return_value=__import__('batch_barrier').epoch(before['deadline_at'])+1):
            self.assertEqual(restarted.tick()['reason'], 'readiness_deadline_exceeded')

    def test_scan_throttled_globally_not_per_monitor(self):
        self.assertIsNone(self.barrier.tick(force=True))
        with patch('batch_barrier.process_identity', side_effect=AssertionError('no repeated scan')):
            for _ in range(100):
                self.assertIsNone(self.barrier.tick())

    def test_snapshot_has_only_observed_actual_timings_no_tokens(self):
        for job in self.jobs:
            self.ready(job)
        self.barrier.tick(force=True)
        initial = self.barrier.snapshot()
        self.assertEqual(initial['observed_starts'], 0)
        self.assertIsNone(initial['start_spread_ms'])
        self.assertNotIn('token', json.dumps(initial))
        jobs = copy.deepcopy(self.jobs)
        for i, job in enumerate(jobs[:2]):
            job['result'] = {'native_summary': {'tasks': [{'timing': {
                'harness_run_invoked_at': iso(__import__('batch_barrier').epoch(initial['release_at'])+i*.1), 'start_barrier_wait_duration': 500000000}}]}}
        snapshot = self.barrier.snapshot(jobs)
        self.assertAlmostEqual(snapshot['start_spread_ms'], 100, places=3)
        self.assertEqual(snapshot['members'][0]['wait_ms'], 500)

    def test_hundred_members_wait_for_last_and_cancel_semantics_without_processes(self):
        for abort_before_release in (False,True):
            with self.subTest(abort_before_release=abort_before_release):
                state=self.state/('hundred-abort' if abort_before_release else 'hundred-release')
                jobs=[]
                batch_id='batch-' + ('a' if abort_before_release else 'b')*32
                for i in range(100):
                    job={'id':'hundred-'+str(i),'start_mode':'barrier','status':'running',
                         'batch_id':batch_id,'execution':{'nonce':format(i,'032x'),'slot':i+1}}
                    jobs.append(job)
                    folder=state/'jobs'/job['id'];folder.mkdir(parents=True)
                    atomic_json(folder/'job.json',job)
                barrier=Barrier(state,batch_id);barrier.freeze(jobs)
                def mark(job):
                    barrier.register_controller(job,900)
                    atomic_json(barrier.directory/(job['id']+'.ready.json'),
                        {'schema':1,'batch_id':batch_id,'job_id':job['id'],
                         'token':job['execution']['nonce'],'run_id':'run-'+job['id'],
                         'task_id':'task','ready_at':iso(1000),'pid':900,'process_start_ticks':'123'})
                for job in jobs[:-1]:mark(job)
                self.assertIsNone(barrier.tick(force=True))
                self.assertEqual(barrier.snapshot()['ready'],99)
                with patch('batch_barrier.process_identity',side_effect=AssertionError('scan must be throttled')):
                    for _ in range(100):self.assertIsNone(barrier.tick())
                if abort_before_release:
                    atomic_json(state/'jobs'/jobs[49]['id']/'worker-cancel.json',{})
                mark(jobs[-1])
                with ThreadPoolExecutor(max_workers=8) as pool:
                    outcomes=list(pool.map(lambda _:barrier.tick(force=True),range(16)))
                self.assertEqual(len(outcomes[0]['members']),100)
                self.assertTrue(all(x==outcomes[0] for x in outcomes))
                self.assertEqual(outcomes[0]['action'],'abort' if abort_before_release else 'release')
                self.assertEqual(barrier.abort('late_cancel'),outcomes[0])

    def test_missing_job_keeps_expected_members_without_fabricating_timing(self):
        (self.state/'jobs'/self.jobs[0]['id']/'job.json').unlink()
        value = self.barrier.snapshot()
        self.assertEqual(value['expected'],3)
        self.assertEqual(value['observed_starts'],0)
        self.assertEqual(len(value['members']),3)

    def test_go_zero_time_is_not_an_actual_start(self):
        jobs = copy.deepcopy(self.jobs)
        jobs[0]['result']={'native_summary':{'tasks':[{'timing':{
            'harness_run_invoked_at':'0001-01-01T00:00:00Z'}}]}}
        value=self.barrier.snapshot(jobs)
        self.assertEqual(value['observed_starts'],0)
        self.assertIsNone(value['members'][0]['harness_run_invoked_at'])

    def test_ready_before_parent_controller_registration_waits_safely(self):
        for job in self.jobs:
            self.ready(job)
        path=self.barrier.directory/(self.jobs[0]['id']+'.controller.json')
        binding=path.read_bytes()
        path.unlink()
        self.assertIsNone(self.barrier.tick(force=True))
        path.write_bytes(binding)
        self.assertEqual(self.barrier.tick(force=True)['action'],'release')

    def test_manifest_membership_immutable_and_no_stale_binding(self):
        changed=copy.deepcopy(self.jobs)
        changed[0]['execution']['nonce']='b'*32
        with self.assertRaisesRegex(ValueError,'membership conflict'):
            self.barrier.freeze(changed)
        with self.assertRaisesRegex(ValueError,'identity mismatch'):
            self.barrier.bind(changed[0])

    def test_monitor_observes_abort_without_web_process_and_preserves_release(self):
        cancel = threading.Event()
        monitor = Monitor(self.state, self.jobs[0], cancel)
        self.barrier.abort('test')
        monitor.start()
        self.assertTrue(cancel.wait(1))
        monitor.finish()
        self.assertEqual(self.barrier.decision()['reason'], 'test')


class BarrierBackendTests(BackendTests):
    def test_barrier_frozen_before_any_worker_launch_and_idempotent(self):
        items = [{'job_id':'batch-'+str(n),'architecture':'x86'} for n in range(3)]
        def launch(worker, job, folder, timeout):
            barrier = Barrier(self.service.state, job['batch_id'])
            self.assertEqual(len(barrier.manifest()['members']), 3)
            barrier.bind(job)
            Worker.launches.append(job['id'])
        with patch.object(Worker,'launch',launch):
            first = self.service.submit_batch(items, start_mode='barrier')
            again = self.service.submit_batch(items, start_mode='barrier')
        self.assertEqual(len(Worker.launches), 3)
        self.assertEqual(first['jobs'],again['jobs'])
        self.assertEqual(len(self.service.inventory_snapshot()['batches']),1)
        with self.assertRaisesRegex(ValueError, 'identity conflict'):
            self.service.submit_batch(items, start_mode='independent')

    def test_barrier_cancel_commits_abort_without_peer_killing(self):
        items = [{'job_id':'batch-'+str(n),'architecture':'x86'} for n in range(3)]
        result = self.service.submit_batch(items,start_mode='barrier')
        self.service.cancel(items[0]['job_id'])
        barrier = Barrier(self.service.state,result['jobs'][0]['batch_id'])
        self.assertEqual(barrier.decision()['action'],'abort')
        self.assertFalse((self.service.jobs/items[1]['job_id']/'worker-cancel.json').exists())

    def test_partial_reservation_retry_never_launches_or_allocates_other_members(self):
        items = [{'job_id':'batch-'+str(n),'architecture':'x86'} for n in range(3)]
        reserve = self.service._reserve
        def fail(job_id,*args,**kwargs):
            if job_id == 'batch-1':
                raise OSError('simulated crash')
            return reserve(job_id,*args,**kwargs)
        with patch.object(self.service,'_reserve',side_effect=fail):
            with self.assertRaises(OSError):
                self.service.submit_batch(items,start_mode='barrier')
        with self.assertRaisesRegex(RuntimeError,'partial batch'):
            self.service.submit_batch(items,start_mode='barrier')
        self.assertEqual(len(self.service.list()),1)
        self.assertEqual(Worker.launches,[])


if __name__ == '__main__':
    unittest.main()

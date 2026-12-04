import json
import fcntl
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from concurrent.futures import ThreadPoolExecutor

import native_backend as backend
from native_worker import MODE, unit_name
from native_jobs import GRAY


class Worker:
    launches = []
    unknown = False

    def __init__(self, *args):
        pass

    def prepare(self, job, folder):
        return {'mode': MODE, 'unit': unit_name(job['id']), 'nonce': 'a' * 32}

    def launch(self, job, folder, timeout=15):
        self.launches.append(job['id'])
        if self.unknown:
            raise RuntimeError('ack unknown')

    def status(self, job, folder):
        return 'dead'

    def statuses(self, jobs, root):
        return {job['id']: self.status(job, root / job['id']) for job in jobs}

    def unit_absent(self, job):
        return True

    def cancel(self, job, folder):
        backend.atomic_json(folder / 'worker-cancel.json', {'id': job['id']})


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'api_url': GRAY, 'native': {'public_model_url': 'https://model.example',
            'concurrent_binary': '/pinned/aries', 'concurrent_binary_sha256': 'a' * 64}}))
        self.service = backend.Backend(self.config, self.root / 'state', Worker)
        Worker.launches = []
        Worker.unknown = False
        self.hash = patch('native_jobs.sha', return_value='a' * 64)
        self.hash.start()
        self.addCleanup(self.hash.stop)
        self.lock = patch.object(backend, 'GLOBAL_LOCK', str(self.root / 'legacy.lock'))
        self.lock.start()
        self.addCleanup(self.lock.stop)

    def test_two_hundred_slots_isolated_and_next_not_created(self):
        a = self.service.submit('one', 'x86')
        b = self.service.submit('two', 'arm')
        self.assertEqual((a['execution']['slot'], b['execution']['slot']), (1, 2))
        for job in (a, b):
            config = json.loads((self.service.jobs / job['id'] / 'config.private.json').read_text())
            self.assertEqual(config['native']['public_model_url'],
                             'https://model.example/model-slots/s' + str(job['execution']['slot']))
            self.assertEqual(config['native']['docker_network_subnet'],backend.slot_subnet(job['execution']['slot']))
        batch=self.service.submit_batch([{'job_id':'job-'+str(n),'architecture':'x86'} for n in range(3,201)])
        self.assertEqual([job['execution']['slot'] for job in batch['jobs']], list(range(3,201)))
        self.assertTrue(all(item['state']=='submitted' for item in batch['submissions']))
        self.assertEqual(self.service.occupied(), set(range(1,201)))
        with self.assertRaisesRegex(RuntimeError, 'capacity'):
            self.service.submit('overflow', 'x86')
        self.assertFalse((self.service.jobs / 'overflow').exists())

    def test_restart_and_unknown_ack_do_not_launch_again(self):
        Worker.unknown = True
        with self.assertRaisesRegex(RuntimeError, 'ack unknown'):
            self.service.submit('one', 'x86')
        restarted = backend.Backend(self.config, self.service.state, Worker)
        self.assertEqual(restarted.submit('one', 'x86')['status'], 'queued')
        self.assertEqual(Worker.launches, ['one'])
        self.assertEqual(restarted.occupied(), {1})
        with self.assertRaisesRegex(ValueError, 'identity conflict'):
            restarted.submit('one', 'arm')

    def test_slot_reusable_only_after_confirmed_cleanup_and_empty_unit(self):
        job = self.service.submit('one', 'x86')
        job.update(status='completed', result={'cleanup_confirmed': True,
            'native_cleanup_confirmed': True, 'adapter_stopped': True})
        backend.atomic_json(self.service.jobs / 'one' / 'job.json', job)
        with patch.object(Worker, 'status', return_value='alive'):
            self.assertEqual(self.service.occupied(), {1})
        with patch.object(Worker, 'status', return_value='unknown'):
            self.assertEqual(self.service.occupied(), {1})
        self.assertEqual(self.service.occupied(), set())
        job['result']['native_cleanup_confirmed'] = False
        backend.atomic_json(self.service.jobs / 'one' / 'job.json', job)
        self.assertEqual(self.service.occupied(), {1})

    def test_cancel_is_job_local_and_does_not_write_worker_snapshot(self):
        self.service.submit('one', 'x86')
        self.service.submit('two', 'x86')
        before = (self.service.jobs / 'one' / 'job.json').read_bytes()
        self.service.cancel('one')
        self.assertEqual((self.service.jobs / 'one' / 'job.json').read_bytes(), before)
        self.assertTrue((self.service.jobs / 'one' / 'worker-cancel.json').exists())
        self.assertFalse((self.service.jobs / 'two' / 'worker-cancel.json').exists())

    def test_batch_preserves_unknown_ack_and_retry_never_relaunches(self):
        Worker.unknown=True
        items=[{'job_id':'job-'+str(n),'architecture':'arm' if n%2 else 'x86'} for n in range(100)]
        with patch.object(self.service,'list',wraps=self.service.list) as listing:
            first=self.service.submit_batch(items)
            listing.assert_called_once()
        self.assertEqual(len(first['submissions']),100)
        self.assertTrue(all(item['state']=='unknown' for item in first['submissions']))
        restarted=backend.Backend(self.config,self.service.state,Worker)
        second=restarted.submit_batch(items)
        self.assertEqual(len(Worker.launches),100)
        self.assertEqual({job['execution']['slot'] for job in second['jobs']},set(range(1,101)))
        self.assertEqual(first['submissions'],second['submissions'])

    def test_batch_launch_begins_after_all_jobs_are_durable_and_admission_stays_locked(self):
        items=[{'job_id':'batch-'+str(n),'architecture':'x86'} for n in range(100)]
        def launch(worker,job,folder,timeout):
            self.assertEqual(timeout,4)
            self.assertEqual(len(list(self.service.jobs.glob('*/job.json'))),100)
            with (self.service.state/'admission.lock').open('a+') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertEqual(len(self.service.inventory_snapshot()['jobs']),100)
        with patch.object(Worker,'launch',launch):
            result=self.service.submit_batch(items)
        self.assertTrue(all(item['state']=='submitted' for item in result['submissions']))

    def test_bulk_inventory_queries_worker_status_once_for_clean_jobs(self):
        self.service.submit_batch([{'job_id':'batch-'+str(n),'architecture':'x86'} for n in range(100)])
        for job in self.service.list():
            job.update(status='completed',result={'cleanup_confirmed':True,
                       'native_cleanup_confirmed':True,'adapter_stopped':True})
            backend.atomic_json(self.service.jobs/job['id']/'job.json',job)
        with patch.object(Worker,'statuses',return_value={job['id']:'dead' for job in self.service.list()}) as statuses, \
             patch.object(Worker,'status',side_effect=AssertionError('no per-job probe')), \
             patch.object(self.service,'list',wraps=self.service.list) as listing:
            self.assertEqual(self.service.inventory_snapshot()['occupied'],[])
            statuses.assert_called_once()
            listing.assert_called_once()

    def test_concurrent_batches_reserve_distinct_slots(self):
        groups=[[{'job_id':f'batch-{g}-{n}','architecture':'x86'} for n in range(20)] for g in range(5)]
        with ThreadPoolExecutor(max_workers=5) as pool:
            receipts=list(pool.map(self.service.submit_batch,groups))
        slots=[job['execution']['slot'] for receipt in receipts for job in receipt['jobs']]
        self.assertEqual(len(slots),100)
        self.assertEqual(set(slots),set(range(1,101)))

    def test_invalid_batch_and_production_api_never_create_jobs(self):
        for items in ([], [{'job_id':'same','architecture':'x86'}]*2,
                      [{'job_id':'id-'+str(n),'architecture':'x86'} for n in range(201)],
                      [{'job_id':'one','architecture':'unknown'}]):
            with self.subTest(items=len(items)),self.assertRaises(ValueError):
                self.service.submit_batch(items)
        config=json.loads(self.config.read_text());config['api_url']='https://production.invalid'
        self.config.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError,'gray'):
            self.service.submit_batch([{'job_id':'one','architecture':'x86'}])
        self.assertEqual(self.service.list(),[])
        self.assertEqual(Worker.launches,[])

    def test_incomplete_reservation_never_publishes_partial_job_or_blocks_inventory(self):
        original=backend.create_once
        def interrupted(path,value):
            if Path(path).name=='job.json' and value.get('id')=='second':
                raise OSError('interrupted while staging')
            original(path,value)
        with patch.object(backend,'create_once',side_effect=interrupted),self.assertRaises(OSError):
            self.service.submit_batch([{'job_id':'first','architecture':'x86'},
                                       {'job_id':'second','architecture':'arm'}])
        self.assertEqual(Worker.launches,[])
        self.assertEqual([job['id'] for job in self.service.list()],['first'])
        self.assertFalse((self.service.jobs/'second').exists())
        leftover=self.service.state/'reservations'/'crash-remnant'
        leftover.mkdir();(leftover/'config.private.json').write_text('{}')
        self.assertEqual(self.service.inventory_snapshot()['occupied'],[1])
        import backend_reconciliation as recovery
        with patch.object(recovery,'inspect_host',return_value=[]):
            self.assertEqual(self.service.reconcile('first')['status'],'resolved')
        self.assertEqual(self.service.inventory_snapshot()['occupied'],[])
        self.assertEqual(self.service.get('first')['status'],'cancelled')
        self.assertNotIn('result',self.service.get('first'))

    def test_never_launched_reservation_can_be_proven_aborted_with_or_without_worker_spec(self):
        import backend_reconciliation as recovery
        import native_worker
        for number,with_spec in enumerate((False,True)):
            jid='unstarted-'+str(number)
            with self.service.admission():
                job=self.service._reserve(jid,'x86',number+1,self.service._base_config())
            folder=self.service.jobs/jid
            original=(folder/'job.json').read_bytes()
            if with_spec:
                worker=native_worker.SystemdWorkerBackend(folder/'config.private.json',folder/'config.private.json',self.service.state)
                spec={'job_id':jid,'execution':job['execution'],'job_dir':str(folder),
                      'config':worker.config,'native_config':worker.native_config,'state':worker.state}
                backend.create_once(folder/'worker-spec.json',spec)
            with patch.object(recovery,'inspect_host',return_value=[]), \
                 patch('gray_provider.GrayProvider',side_effect=AssertionError('no cloud access')):
                receipt=self.service.reconcile(jid)
            self.assertEqual(receipt['status'],'resolved')
            self.assertTrue(receipt['worker_never_started'])
            saved=self.service.get(jid)
            self.assertEqual(saved['status'],'cancelled')
            self.assertFalse(saved['execution_started'])
            self.assertNotIn('result',saved)
            self.assertEqual(json.loads((folder/'never-started-original-job.json').read_bytes()),json.loads(original))
            self.assertTrue(recovery.verified_receipt(folder,self.service.state/'slots'/str(number+1)/'native',saved))
            response=Mock(return_value=native_worker.subprocess.CompletedProcess([],4,
                'Id='+job['execution']['unit']+'\nLoadState=not-found',''))
            real_worker=native_worker.SystemdWorkerBackend(folder/'config.private.json',folder/'config.private.json',self.service.state,run=response)
            self.assertEqual(real_worker.status(saved,folder),'dead')
            # A durable launch intent appearing after recovery invalidates it.
            backend.create_once(folder/'worker-launch.json',{'ack':'unknown'})
            self.assertFalse(recovery.verified_receipt(folder,self.service.state/'slots'/str(number+1)/'native',saved))
            self.assertEqual(real_worker.status(saved,folder),'unknown')

    def test_unknown_launch_intent_never_uses_no_execution_recovery(self):
        import backend_reconciliation as recovery
        with self.service.admission():
            job=self.service._reserve('intent','x86',1,self.service._base_config())
        folder=self.service.jobs/job['id']
        backend.create_once(folder/'worker-launch.json',{'ack':'unknown'})
        with patch.object(Worker,'status',return_value='unknown'), \
             patch.object(recovery,'inspect_host',side_effect=AssertionError('cannot release unknown intent')), \
             self.assertRaisesRegex(RuntimeError,'stopped'):
            self.service.reconcile(job['id'])
        self.assertEqual(self.service.occupied(),{1})

    def test_launch_failure_before_durable_intent_is_recoverable_after_submit_returns(self):
        import backend_reconciliation as recovery
        Worker.unknown=True  # This fixture fails before writing a launch intent.
        receipt=self.service.submit_batch([{'job_id':'prelaunch-error','architecture':'x86'}])
        self.assertEqual(receipt['submissions'][0]['state'],'unknown')
        with patch.object(recovery,'inspect_host',return_value=[]):
            self.assertEqual(self.service.reconcile('prelaunch-error')['status'],'resolved')
        self.assertEqual(self.service.occupied(),set())

    def test_never_started_recovery_rejects_live_unit_and_holds_legacy_lock(self):
        import backend_reconciliation as recovery
        with self.service.admission():
            self.service._reserve('reserved','x86',1,self.service._base_config())
        with patch.object(Worker,'unit_absent',return_value=False),patch.object(recovery,'inspect_host') as host:
            self.assertEqual(self.service.reconcile('reserved')['code'],'backend_never_started_unit_unconfirmed')
            host.assert_not_called()
        with (self.root/'legacy.lock').open('a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
            self.assertEqual(self.service.reconcile('reserved')['code'],'backend_reconciliation_native_busy')
        self.assertEqual(self.service.get('reserved')['status'],'queued')


if __name__ == '__main__':
    unittest.main()

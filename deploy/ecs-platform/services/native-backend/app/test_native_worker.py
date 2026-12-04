import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_worker as worker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name).resolve()
        self.run = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.backend = worker.SystemdWorkerBackend(
            self.state / 'provider.json', self.state / 'native.json', self.state, run=self.run)
        self.job, self.folder, self.spec = self.fixture('job-1', slot=1)
        self.provider = Mock()
        self.provider.redact.side_effect = lambda text: text.replace('private-secret', '[redacted]')
        self.provider_factory = Mock(return_value=self.provider)
        self.native = Mock(slot=1)
        self.native.run.return_value = {'status': 'completed', 'replay_available': True}
        self.native_factory = Mock(return_value=self.native)
        signals = patch.object(worker.signal, 'signal')
        signals.start()
        self.addCleanup(signals.stop)

    def fixture(self, job_id, slot):
        folder = self.state / 'jobs' / job_id
        folder.mkdir(parents=True)
        job = {'id': job_id, 'kind': 'ppt_replay', 'sandbox_mode': 'temporary', 'status': 'queued'}
        job['execution'] = dict(self.backend.prepare(job, folder), slot=slot)
        (folder / 'job.json').write_text(json.dumps(job))
        spec = {'job_id': job_id, 'execution': copy.deepcopy(job['execution']),
                'job_dir': str(folder), 'state': str(self.state),
                'config': self.backend.config, 'native_config': self.backend.native_config}
        return job, folder, spec

    def execute(self, spec=None):
        return worker.run_job(spec or self.spec, self.provider_factory, self.native_factory)

    def snapshot(self):
        return json.loads((self.folder / 'job.json').read_text())

    def status_output(self, **overrides):
        fields = {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running',
                  'MainPID': '123', 'Description': self.backend.description(self.job),
                  'ControlGroup': '/system.slice/' + self.job['execution']['unit']}
        fields.update(overrides)
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, '\n'.join(key + '=' + value for key, value in fields.items()), '')

    def test_barrier_worker_monitor_outlives_console_and_is_finished_on_error(self):
        self.job.update(start_mode='barrier', batch_id='batch-test')
        (self.folder/'job.json').write_text(json.dumps(self.job))
        self.native.run.side_effect=RuntimeError('controlled setup failure')
        with patch('batch_barrier.Monitor') as monitor:
            self.assertEqual(self.execute(),1)
            monitor.assert_called_once()
            monitor.return_value.start.assert_called_once()
            monitor.return_value.finish.assert_called_once()
        self.assertEqual(self.snapshot()['status'],'needs_attention')

    def test_launch_is_exclusive_and_unit_is_not_restarted(self):
        self.backend.launch(self.job, self.folder)
        self.assertEqual(json.loads((self.folder / 'worker-spec.json').read_text()), self.spec)
        self.assertEqual(json.loads((self.folder / 'worker-launch.json').read_text())['ack'], 'accepted')
        argv = self.run.call_args.args[0]
        self.assertIn('--property=Restart=no', argv)
        self.assertIn('--unit=' + self.job['execution']['unit'], argv)
        with self.assertRaises(FileExistsError):
            self.backend.launch(self.job, self.folder)
        self.run.assert_called_once()

    def test_failed_launch_ack_is_unknown_and_never_retried(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, '', 'bus unavailable')
        with self.assertRaisesRegex(RuntimeError, 'worker_launch_ack_unknown'):
            self.backend.launch(self.job, self.folder)
        self.assertEqual(json.loads((self.folder / 'worker-launch.json').read_text())['ack'], 'unknown')
        with self.assertRaises(FileExistsError):
            self.backend.launch(self.job, self.folder)
        self.run.assert_called_once()

    def test_launch_timeout_retains_unknown_receipt(self):
        self.run.side_effect = subprocess.TimeoutExpired('systemd-run', 15)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.backend.launch(self.job, self.folder)
        self.assertEqual(json.loads((self.folder / 'worker-launch.json').read_text())['ack'], 'unknown')

    def test_batch_launch_uses_requested_short_ack_timeout(self):
        self.backend.launch(self.job,self.folder,timeout=4)
        self.assertEqual(self.run.call_args.kwargs['timeout'],4)

    def test_bulk_status_reads_one_systemctl_snapshot_for_100_units(self):
        jobs=[self.job]
        for n in range(2,101):
            job,_,_=self.fixture('job-'+str(n),slot=n)
            jobs.append(job)
        rows=[]
        for job in jobs:
            folder=self.state/'jobs'/job['id']
            (folder/'worker-launch.json').write_text(json.dumps({'ack':'accepted'}))
            rows.append('Id='+job['execution']['unit']+'\nLoadState=not-found')
        self.run.return_value=subprocess.CompletedProcess([],0,'\n\n'.join(rows),'')
        result=self.backend.statuses(jobs,self.state/'jobs')
        self.assertEqual(result,{job['id']:'dead' for job in jobs})
        self.run.assert_called_once()
        self.assertEqual(len([arg for arg in self.run.call_args.args[0] if arg.endswith('.service')]),100)

    def test_bulk_missing_duplicate_and_identity_mismatch_remain_unknown(self):
        second,_,_=self.fixture('job-2',slot=2)
        row={'Id':self.job['execution']['unit'],'LoadState':'loaded','ActiveState':'active',
             'SubState':'running','MainPID':'123','Description':self.backend.description(self.job)}
        def block(fields):return '\n'.join(key+'='+value for key,value in fields.items())
        for output in (block(row)+'\n\n'+block(row),block(dict(row,Description='Aries native wrong-owner'))):
            with self.subTest(output=output):
                self.run.return_value=subprocess.CompletedProcess([],0,output,'')
                self.assertEqual(self.backend.statuses([self.job,second],self.state/'jobs'),
                                 {self.job['id']:'unknown',second['id']:'unknown'})
        self.run.return_value=subprocess.CompletedProcess([],1,block(row),'failed')
        self.assertEqual(self.backend.statuses([self.job,second],self.state/'jobs'),
                         {self.job['id']:'unknown',second['id']:'unknown'})

    def test_bulk_status_never_releases_ack_unknown_missing_unit(self):
        (self.folder/'worker-launch.json').write_text(json.dumps({'ack':'unknown'}))
        self.run.return_value=subprocess.CompletedProcess([],0,
            'Id='+self.job['execution']['unit']+'\nLoadState=not-found','')
        self.assertEqual(self.backend.statuses([self.job],self.state/'jobs'),{self.job['id']:'unknown'})

    def test_mixed_existing_and_missing_units_accept_complete_rows_with_exit_four(self):
        second,folder,_=self.fixture('job-2',slot=2)
        (folder/'worker-launch.json').write_text(json.dumps({'ack':'accepted'}))
        first='\n'.join(['Id='+self.job['execution']['unit'],'LoadState=loaded',
                         'ActiveState=active','SubState=running','MainPID=123',
                         'Description='+self.backend.description(self.job)])
        missing='Id='+second['execution']['unit']+'\nLoadState=not-found'
        self.run.return_value=subprocess.CompletedProcess([],4,first+'\n\n'+missing,'some units not found')
        self.assertEqual(self.backend.statuses([self.job,second],self.state/'jobs'),
                         {self.job['id']:'alive',second['id']:'dead'})
        (folder/'worker-launch.json').write_text(json.dumps({'ack':'unknown'}))
        self.assertEqual(self.backend.statuses([self.job,second],self.state/'jobs'),
                         {self.job['id']:'alive',second['id']:'unknown'})

    def test_single_missing_unit_exit_four_requires_positive_launch_receipt(self):
        for ack,expected in [('accepted','dead'),('unknown','unknown')]:
            (self.folder/'worker-launch.json').write_text(json.dumps({'ack':ack}))
            self.run.return_value=subprocess.CompletedProcess([],4,'LoadState=not-found','unit not found')
            self.assertEqual(self.backend.status(self.job,self.folder),expected)

    def test_missing_unit_is_dead_only_after_accepted_launch(self):
        self.status_output(LoadState='not-found')
        for ack, expected in [('unknown', 'unknown'), ('accepted', 'dead')]:
            with self.subTest(ack=ack):
                (self.folder / 'worker-launch.json').write_text(json.dumps({'ack': ack}))
                self.assertEqual(self.backend.status(self.job, self.folder), expected)

    def test_unit_identity_mismatch_is_unknown(self):
        self.status_output(Description='Aries native another-owner')
        self.assertEqual(self.backend.status(self.job, self.folder), 'unknown')
        self.run.reset_mock()
        self.job['execution']['unit'] = worker.unit_name('different-job')
        self.assertEqual(self.backend.status(self.job, self.folder), 'unknown')
        self.run.assert_not_called()

    def test_child_process_keeps_failed_unit_alive_even_without_main_pid(self):
        self.status_output(ActiveState='failed', SubState='failed', MainPID='0')
        procs = Mock()
        procs.read_text.return_value = '456\n'
        with patch.object(Path, 'exists', return_value=True), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(Path, 'rglob', return_value=iter([procs])):
            self.assertEqual(self.backend.status(self.job, self.folder), 'alive')

    def test_empty_cgroup_is_dead_but_unreadable_cgroup_is_unknown(self):
        self.status_output(ActiveState='active', SubState='exited', MainPID='0')
        procs = Mock()
        procs.read_text.return_value = ''
        with patch.object(Path, 'exists', return_value=True), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(Path, 'rglob', side_effect=lambda _: iter([procs])):
            self.assertEqual(self.backend.status(self.job, self.folder), 'dead')
            procs.read_text.side_effect = PermissionError('denied')
            self.assertEqual(self.backend.status(self.job, self.folder), 'unknown')

    def test_scope_or_receipt_mismatch_is_rejected_before_provider_access(self):
        for change in [{'sandbox_mode': 'borrowed'}, {'sandbox_id': 'someone-elses'},
                       {'source_sandbox_id': 'borrowed-id'}, {'status': 'running'},
                       {'kind': 'resources'}, {'id': 'different-job'},
                       {'execution': dict(self.job['execution'], nonce='bad')}]:
            with self.subTest(change=change):
                (self.folder / 'job.json').write_text(json.dumps(dict(self.job, **change)))
                with self.assertRaisesRegex(ValueError, 'worker_job_identity_or_scope_mismatch'):
                    self.execute()
        self.provider_factory.assert_not_called()
        self.assertFalse((self.folder / 'worker-started.json').exists())

    def test_start_record_prevents_duplicate_native_run(self):
        worker.create_once(self.folder / 'worker-started.json', {'pid': 99})
        with self.assertRaises(FileExistsError):
            self.execute()
        self.provider_factory.assert_not_called()

    def test_cancel_before_worker_start_reaches_native_runner(self):
        self.backend.cancel(self.job, self.folder)
        receipt = json.loads((self.folder / 'worker-cancel.json').read_text())
        self.assertEqual(receipt['job_id'], self.job['id'])
        self.assertEqual(receipt['nonce'], self.job['execution']['nonce'])

        def cancelled(job, folder, progress, cancel):
            self.assertTrue(cancel.wait(0))
            progress({'message': 'cancellation observed'})
            self.assertEqual(self.snapshot()['status'], 'cancelling')
            return {'status': 'cancelled'}

        self.native.run.side_effect = cancelled
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.snapshot()['status'], 'cancelled')

    def test_provider_and_native_state_are_isolated_by_job_and_slot(self):
        self.assertEqual(self.execute(), 0)
        self.provider_factory.assert_called_with(self.spec['config'], self.state / 'worker-provider' / 'job-1')
        self.native_factory.assert_called_with(self.provider, self.state / 'slots' / '1' / 'native', self.spec['native_config'])
        self.assertEqual(self.snapshot()['status'], 'completed')
        self.assertTrue(self.snapshot()['replay_available'])
        _, _, second_spec = self.fixture('job-2', slot=2)
        self.native.slot = 2
        self.assertEqual(self.execute(second_spec), 0)
        self.provider_factory.assert_called_with(second_spec['config'], self.state / 'worker-provider' / 'job-2')
        self.native_factory.assert_called_with(self.provider, self.state / 'slots' / '2' / 'native', second_spec['native_config'])
        _, _, last_spec = self.fixture('job-100', slot=100)
        self.native.slot = 100
        self.assertEqual(self.execute(last_spec),0)
        self.native_factory.assert_called_with(self.provider,self.state/'slots'/'100'/'native',last_spec['native_config'])

    def test_mismatched_slot_does_not_start_native_job(self):
        self.native.slot = 2
        self.assertEqual(self.execute(), 1)
        self.native.run.assert_not_called()
        self.assertEqual(self.snapshot()['status'], 'needs_attention')
        self.assertEqual(self.snapshot()['error'], 'worker slot configuration mismatch')

    def test_escaped_error_retains_attention_and_redacts_secret(self):
        self.native.run.side_effect = RuntimeError('failed private-secret')
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.snapshot()['status'], 'needs_attention')
        self.assertEqual(self.snapshot()['error'], 'failed [redacted]')
        self.assertNotIn('result', self.snapshot())


if __name__ == '__main__':
    unittest.main()

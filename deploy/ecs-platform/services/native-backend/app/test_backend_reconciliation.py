import fcntl
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import backend_reconciliation as recovery
from gray_provider import atomic_json
from native_worker import MODE, unit_name

REAL_INSPECT_HOST = recovery.inspect_host


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.jobdir = self.root / 'jobs' / 'test-job'
        self.jobdir.mkdir(parents=True)
        self.state = self.root / 'slots' / '1' / 'native'
        self.private = self.state / 'native-private' / 'test-job'
        self.private.mkdir(parents=True)
        self.legacy_lock = self.root / 'legacy.lock'
        self.legacy_lock.touch()
        (self.state / 'execution.lock').touch()
        self.job = {'id': 'test-job', 'kind': 'ppt_replay', 'sandbox_mode': 'temporary',
                    'status': 'needs_attention', 'result': {'native_run_id': 'run-one'},
                    'execution': {'mode': MODE, 'slot': 1, 'unit': unit_name('test-job'), 'nonce': 'a' * 32}}
        self.original = {'job_id': 'test-job', 'status': 'needs_attention', 'finished_at': 'original-time'}
        self.counter = {'blocked': False, 'attempts': [{'sandbox_id': 'owned-task'}, {'sandbox_id': 'owned-verifier'}]}
        atomic_json(self.jobdir / 'job.json', self.job)
        atomic_json(self.private / 'state.json', self.original)
        atomic_json(self.private / 'adapter-count.json', self.counter)
        self.provider = Mock()
        self.provider._request.return_value = (404, {})
        self.worker = Mock()
        self.worker.status.return_value = 'dead'
        host = patch.object(recovery, 'inspect_host', return_value=[{'name': 'host', 'status': 'passed'}])
        self.host = host.start()
        self.addCleanup(host.stop)

    def reconcile(self):
        return recovery.reconcile(self.jobdir, self.state, self.worker, self.provider, self.legacy_lock)

    def test_exact_absence_releases_only_receipt_and_preserves_historical_files(self):
        paths = [self.jobdir / 'job.json', self.private / 'state.json', self.private / 'adapter-count.json']
        before = [path.read_bytes() for path in paths]
        result = self.reconcile()
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(before, [path.read_bytes() for path in paths])
        self.assertTrue(recovery.verified_receipt(self.jobdir, self.state, self.job))
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.worker.status.call_count, 2)
        self.assertEqual([call.args for call in self.provider._request.call_args_list],
                         [('GET', '/sandboxes/owned-task'), ('GET', '/sandboxes/owned-verifier')])

    def test_modified_job_state_or_counter_invalidates_receipt(self):
        for path in (self.jobdir / 'job.json', self.private / 'state.json', self.private / 'adapter-count.json'):
            with self.subTest(path=path):
                before = path.read_bytes()
                self.assertEqual(self.reconcile()['status'], 'resolved')
                value = json.loads(before)
                value['changed'] = True
                atomic_json(path, value)
                self.assertFalse(recovery.verified_receipt(self.jobdir, self.state, self.job))
                path.write_bytes(before)

    def test_slot_100_uses_own_paths_and_preserves_historical_evidence(self):
        new_state=self.root/'slots'/'100'/'native'
        new_private=new_state/'native-private'/'test-job'
        new_private.parent.mkdir(parents=True)
        self.private.rename(new_private)
        (new_state/'execution.lock').touch()
        self.state,self.private=new_state,new_private
        self.job['execution']['slot']=100
        atomic_json(self.jobdir/'job.json',self.job)
        before=(self.private/'adapter-count.json').read_bytes()
        self.assertEqual(self.reconcile()['status'],'resolved')
        self.assertEqual((self.private/'adapter-count.json').read_bytes(),before)
        self.assertTrue(recovery.verified_receipt(self.jobdir,self.state,self.job))

    def test_slot_100_host_check_uses_new_dedicated_ports(self):
        # Exercise the underlying function despite this fixture's default mock.
        with patch.object(recovery,'inspect_processes',return_value={}), \
             patch.object(recovery,'inspect_containers',return_value={}), \
             patch.object(recovery,'inspect_networks',return_value={}), \
             patch.object(recovery,'inspect_ports',return_value={}) as ports:
            # The module patch is intentionally bypassed using the function
            # saved before setUp installs the reconciliation fixture guard.
            REAL_INSPECT_HOST('test-job',['run-one'],100,Mock())
        ports.assert_called_once_with((21200,22200))

    def test_live_or_unknown_worker_never_scans_or_frees_slot(self):
        for status in ('alive', 'unknown'):
            self.worker.status.return_value = status
            self.assertEqual(self.reconcile()['code'], 'backend_reconciliation_worker_not_dead')
        self.host.assert_not_called()
        self.provider._request.assert_not_called()

    def test_invalid_job_identity_or_execution_never_releases_slot(self):
        for change in ({'id': '../escape'}, {'execution': ['invalid']}):
            atomic_json(self.jobdir / 'job.json', dict(self.job, **change))
            self.assertEqual(self.reconcile()['status'], 'blocked')
            self.assertFalse(recovery.verified_receipt(self.jobdir, self.state, self.job))
        self.provider._request.assert_not_called()

    def test_other_running_slot_blocks_recovery_without_interrupting_it(self):
        with self.legacy_lock.open('r+') as other:
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertEqual(self.reconcile()['code'], 'backend_reconciliation_native_busy')
        self.host.assert_not_called()
        self.provider._request.assert_not_called()

    def test_occupied_slot_lock_blocks_recovery(self):
        with (self.state / 'execution.lock').open('r+') as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.reconcile()['code'], 'backend_reconciliation_native_busy')

    def test_unknown_creation_keeps_slot_blocked(self):
        for counter in ({'blocked': True, 'attempts': []},
                        {'blocked': False, 'attempts': [{'sandbox_id': None}]}):
            atomic_json(self.private / 'adapter-count.json', counter)
            self.assertEqual(self.reconcile()['code'], 'reconciliation_creation_unconfirmed')
        self.provider._request.assert_not_called()

    def test_cloud_present_and_unknown_do_not_free_or_delete(self):
        for status in (200, 403, 503):
            self.provider._request.return_value = (status, {})
            self.assertEqual(self.reconcile()['status'], 'blocked')
            self.assertFalse(recovery.verified_receipt(self.jobdir, self.state, self.job))
        self.assertTrue(all(call.args[0] == 'GET' for call in self.provider._request.call_args_list))

    def test_changed_ledger_during_cloud_probe_is_not_accepted(self):
        def changed(*args, **kwargs):
            atomic_json(self.private / 'state.json', dict(self.original, changed=True))
            return 404, {}
        self.provider._request.side_effect = changed
        self.assertEqual(self.reconcile()['code'], 'reconciliation_state_changed')

    def test_native_residue_and_network_residue_are_blocked(self):
        self.host.side_effect = recovery.Refused('reconciliation_process_present')
        self.assertEqual(self.reconcile()['code'], 'reconciliation_process_present')
        run = Mock()
        run.return_value = subprocess.CompletedProcess([], 0, b'{"Name":"bridge","Labels":""}\n', b'')
        self.assertEqual(recovery.inspect_networks(run)['status'], 'passed')
        for row in ({'Name': 'aries-net-unknown', 'Labels': ''},
                    {'Name': 'unnamed-run', 'Labels': 'aries.run=foreign'}, {'Name': 'broken'}):
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(row).encode(), b'')
            with self.assertRaises(recovery.Refused):
                recovery.inspect_networks(run)


if __name__ == '__main__':
    unittest.main()

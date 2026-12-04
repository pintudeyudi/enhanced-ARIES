from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import native_reconciliation as reconciliation


def atomic(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True))
    temporary.replace(path)


class Provider:
    def __init__(self):
        self.calls = []
        self.responses = {
            'retained': (200, {'sandboxID': 'retained', 'templateID': 'template', 'buildID': 'build'}),
            'verifier': (404, None),
        }
        self.quarantined = False
        self.borrow_owner = 'job-one'
        self.quarantine_error = False

    def _request(self, method, path, timeout):
        self.calls.append((method, path))
        outcome = self.responses[path.rsplit('/', 1)[1]]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def quarantine_benchmark(self, sid, owner, reason):
        if self.quarantine_error or self.borrow_owner not in (None, owner):
            raise RuntimeError('quarantine unavailable or reserved by another job')
        self.quarantined = True
        self.borrow_owner = None
        return {'sandbox_id': sid, 'unsafe': True, 'reuse_blocked': True}


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.private = self.root / 'native-private'
        self.directory = self.private / 'job-one'
        self.directory.mkdir(parents=True)
        self.lock_path = self.root / 'deployment.lock'
        self.lock_path.touch()
        self.provider = Provider()
        self.runner = SimpleNamespace(private=self.private, provider=self.provider)
        self.state = {'job_id': 'job-one', 'status': 'needs_attention',
                      'finished_at': '2026-11-13T08:45:28+00:00',
                      'cleanup_confirmed': False, 'native_cleanup_confirmed': False}
        self.job = {
            'id': 'job-one', 'kind': 'ppt_replay', 'status': 'needs_attention',
            'finished_at': self.state['finished_at'], 'sandbox_mode': 'reused',
            'sandbox_id': 'retained', 'source_sandbox_id': 'retained',
            'result': {
                'status': 'needs_attention', 'execution_stopped': True, 'adapter_stopped': True,
                'forced_controller_stop': False, 'native_run_id': 'run-one',
                'cleanup_confirmed': False, 'native_cleanup_confirmed': False,
                'native_summary': {'run_id': 'run-one', 'infrastructure_cleanup': 'failed',
                                   'tasks': [{'task_id': 'task-one', 'harness_stopped': True,
                                              'bridge_revoked': True, 'harness_status': 'succeeded',
                                              'evaluation_status': 'failed'}]},
            },
        }
        self.counter = {
            'blocked': True,
            'identity': {'borrowed_sandbox_id': 'retained', 'template_id': 'template', 'build_id': 'build'},
            'attempts': [{'handle': 'PRIVATE-verifier-handle', 'timeout': 2100,
                          'reserved_at': '2026-11-13T08:44:28+00:00'}],
            'borrowed': {
                'sandbox_id': 'retained', 'retained': True, 'status': 'released',
                'handle': 'PRIVATE-task-handle', 'run_id': 'run-one', 'task_id': 'task-one',
                'release': {'scope': 'borrowed_task', 'purpose': 'task', 'retained': True,
                            'absence_confirmed': False, 'lease_released': True,
                            'execution_stopped': True, 'processes_clear': True,
                            'run_id': 'run-one', 'task_id': 'task-one'},
            },
        }
        self.host_checks = [{'name': 'host_processes', 'status': 'passed'},
                            {'name': 'host_containers', 'status': 'passed'},
                            {'name': 'shared_ports', 'status': 'passed'}]

    def write_evidence(self):
        atomic(self.directory / 'state.json', self.state)
        atomic(self.directory / 'adapter-count.json', self.counter)
        atomic(self.directory / 'report.json', self.job['result'])

    def reconcile(self, host=None):
        self.write_evidence()
        with patch.object(reconciliation, 'inspect_host', side_effect=host,
                          return_value=deepcopy(self.host_checks)) as inspect:
            receipt = reconciliation.reconcile(self.runner, self.job, self.lock_path, atomic)
        return receipt, inspect

    def assert_blocked(self, receipt, code=None):
        self.assertEqual(receipt['status'], 'blocked')
        self.assertIs(receipt['admission_resolved'], False)
        if code:
            self.assertEqual(receipt['code'], code)
        self.assertEqual(json.loads((self.directory / 'state.json').read_text()), self.state)
        self.assertFalse((self.directory / 'reconciliation.json').exists())

    def test_unknown_500_creation_releases_admission_preserving_evidence_and_quarantine(self):
        self.write_evidence()
        before = {name: (self.directory / name).read_bytes()
                  for name in ('state.json', 'adapter-count.json', 'report.json')}
        job_before = deepcopy(self.job)
        receipt, inspect = self.reconcile()
        self.assertEqual(receipt['status'], 'resolved')
        self.assertIs(receipt['admission_resolved'], True)
        self.assertEqual(receipt['scope'], 'subsequent_harness_admission')
        self.assertEqual(receipt['resource_cleanup']['status'], 'unconfirmed')
        self.assertEqual(receipt['resource_cleanup']['unknown_creation_count'], 1)
        self.assertEqual(receipt['unknown_creations'][0]['attempt_index'], 1)
        self.assertNotIn('PRIVATE-', json.dumps(receipt))
        self.assertTrue(self.provider.quarantined)
        self.assertEqual(inspect.call_count, 2)
        self.assertTrue(all(method == 'GET' for method, _ in self.provider.calls))
        self.assertEqual(self.job, job_before)
        for name in ('adapter-count.json', 'report.json'):
            self.assertEqual((self.directory / name).read_bytes(), before[name])
        self.assertEqual(json.loads((self.directory / 'reconciliation-original-state.json').read_text()),
                         json.loads(before['state.json']))
        state = json.loads((self.directory / 'state.json').read_text())
        self.assertEqual(state['status'], 'reconciled')
        self.assertIs(state['cleanup_confirmed'], False)
        self.assertIs(state['native_cleanup_confirmed'], False)

    def test_existing_independent_verifier_remains_pending(self):
        self.counter['blocked'] = False
        self.counter['attempts'][0]['sandbox_id'] = 'verifier'
        self.provider.responses['verifier'] = (200, {'sandboxID': 'verifier'})
        receipt, _ = self.reconcile()
        self.assertEqual(receipt['status'], 'resolved')
        self.assertEqual(receipt['resource_cleanup']['status'], 'pending')
        self.assertIs(receipt['resource_cleanup']['sandboxes'][0]['absence_confirmed'], False)
        self.assertTrue(self.provider.quarantined)

    def test_independent_cloud_readback_failure_is_unconfirmed_not_absent(self):
        self.counter['blocked'] = False
        self.counter['attempts'][0]['sandbox_id'] = 'verifier'
        self.provider.responses['verifier'] = TimeoutError('private provider detail')
        receipt, _ = self.reconcile()
        self.assertEqual(receipt['status'], 'resolved')
        self.assertEqual(receipt['resource_cleanup']['status'], 'unconfirmed')
        self.assertIs(receipt['resource_cleanup']['sandboxes'][0]['absence_confirmed'], False)
        self.assertNotIn('private provider detail', json.dumps(receipt))

    def test_shared_host_conflicts_and_scan_failures_still_block(self):
        for code in ('reconciliation_process_present', 'reconciliation_container_present',
                     'reconciliation_shared_port_busy', 'reconciliation_process_scan_unconfirmed',
                     'reconciliation_container_scan_unconfirmed', 'reconciliation_shared_port_unconfirmed'):
            with self.subTest(code=code):
                receipt, _ = self.reconcile(host=reconciliation.Refused(code))
                self.assert_blocked(receipt, code)
        self.assertFalse(self.provider.quarantined)

    def test_final_host_recheck_still_blocks(self):
        receipt, _ = self.reconcile(host=[self.host_checks,
                                         reconciliation.Refused('reconciliation_process_present')])
        self.assert_blocked(receipt, 'reconciliation_process_present')
        self.assertTrue(self.provider.quarantined)

    def test_shared_execution_lock_busy_blocks(self):
        with patch.object(reconciliation.fcntl, 'flock', side_effect=BlockingIOError()):
            receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_shared_lock_busy')

    def test_borrowed_quarantine_failure_blocks(self):
        self.provider.quarantine_error = True
        receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_borrowed_quarantine_unconfirmed')

    def test_another_jobs_reservation_is_never_cleared(self):
        self.provider.borrow_owner = 'new-job'
        receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_borrowed_quarantine_unconfirmed')
        self.assertEqual(self.provider.borrow_owner, 'new-job')
        self.assertFalse(self.provider.quarantined)

    def test_borrowed_identity_and_readback_conflicts_block(self):
        for mutation in ('counter_sid', 'source_sid', 'created_sid', 'cloud_build'):
            with self.subTest(mutation=mutation):
                counter_before, job_before = deepcopy(self.counter), deepcopy(self.job)
                if mutation == 'counter_sid':
                    self.counter['identity']['borrowed_sandbox_id'] = 'different'
                elif mutation == 'source_sid':
                    self.job['source_sandbox_id'] = 'different'
                elif mutation == 'created_sid':
                    self.counter['attempts'][0]['sandbox_id'] = 'retained'
                else:
                    self.provider.responses['retained'][1]['buildID'] = 'different'
                receipt, _ = self.reconcile()
                self.assert_blocked(receipt)
                self.counter, self.job = counter_before, job_before
        self.assertFalse(self.provider.quarantined)

    def test_malformed_unknown_reservations_never_relax_admission(self):
        malformed = [None, {}, {'handle': 'secret', 'timeout': 0, 'reserved_at': '2026-11-13T08:44:28+00:00'},
                     {'handle': 'secret', 'timeout': True, 'reserved_at': '2026-11-13T08:44:28+00:00'},
                     {'handle': 'secret', 'timeout': 2100, 'reserved_at': 'not-a-date'},
                     {'handle': 'secret', 'timeout': 2100, 'reserved_at': '2026-11-13T08:44:28'},
                     {'sandbox_id': None}, {'sandbox_id': '../retained'}]
        for attempt in malformed:
            with self.subTest(attempt=attempt):
                self.counter['attempts'] = [attempt]
                receipt, _ = self.reconcile()
                self.assert_blocked(receipt, 'reconciliation_creation_unconfirmed')

    def test_malformed_counter_block_flag_does_not_pass(self):
        self.counter['blocked'] = 'true'
        receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_creation_unconfirmed')

    def test_missing_execution_or_task_isolation_evidence_does_not_relax(self):
        original = deepcopy(self.job)
        for field in ('execution_stopped', 'adapter_stopped', 'forced_controller_stop',
                      'harness_stopped', 'bridge_revoked', 'native_run_id'):
            with self.subTest(field=field):
                self.job = deepcopy(original)
                if field in ('harness_stopped', 'bridge_revoked'):
                    self.job['result']['native_summary']['tasks'][0][field] = False
                elif field == 'forced_controller_stop':
                    self.job['result'][field] = True
                elif field == 'native_run_id':
                    self.job['result'][field] = 'different-run'
                else:
                    self.job['result'][field] = False
                receipt, _ = self.reconcile()
                self.assert_blocked(receipt, 'reconciliation_creation_unconfirmed')

    def test_active_or_mismatched_borrowed_lease_does_not_relax(self):
        original = deepcopy(self.counter)
        for field in ('status', 'task_id', 'processes_clear'):
            with self.subTest(field=field):
                self.counter = deepcopy(original)
                if field == 'processes_clear':
                    self.counter['borrowed']['release'][field] = False
                else:
                    self.counter['borrowed'][field] = 'different'
                receipt, _ = self.reconcile()
                self.assert_blocked(receipt, 'reconciliation_creation_unconfirmed')

    def test_interrupted_without_final_report_keeps_strict_cleanup_requirement(self):
        self.state['status'] = 'running'
        self.state.pop('finished_at')
        self.job['status'] = 'interrupted'
        receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_creation_unconfirmed')

    def test_counter_or_state_changes_during_checks_do_not_release_admission(self):
        for filename in ('adapter-count.json', 'state.json'):
            with self.subTest(filename=filename):
                def change_during_final_check(*args):
                    if inspect.call_count == 2:
                        target = self.directory / filename
                        target.write_text(target.read_text() + '\n')
                    return self.host_checks
                self.write_evidence()
                with patch.object(reconciliation, 'inspect_host', side_effect=change_during_final_check) as inspect:
                    receipt = reconciliation.reconcile(self.runner, self.job, self.lock_path, atomic)
                self.assert_blocked(receipt, 'reconciliation_state_changed')

    def test_original_absence_confirmation_path_still_resolves_without_new_report_fields(self):
        self.job['result'] = {'native_run_id': 'run-one'}
        self.counter['blocked'] = False
        self.counter['attempts'] = [{'sandbox_id': 'verifier'}]
        receipt, _ = self.reconcile()
        self.assertEqual(receipt['status'], 'resolved')
        self.assertTrue(receipt['admission_resolved'])
        self.assertEqual(receipt['resource_cleanup']['status'], 'confirmed')
        self.assertTrue(receipt['resource_cleanup']['sandboxes'][0]['absence_confirmed'])
        self.assertTrue(self.provider.quarantined)

    def test_original_strict_existing_sandbox_path_still_blocks_without_execution_proof(self):
        self.job['result'] = {'native_run_id': 'run-one'}
        self.counter['blocked'] = False
        self.counter['attempts'] = [{'sandbox_id': 'verifier'}]
        self.provider.responses['verifier'] = (200, {'sandboxID': 'verifier'})
        receipt, _ = self.reconcile()
        self.assert_blocked(receipt, 'reconciliation_sandbox_present')

    def test_original_no_create_preflight_path_still_resolves(self):
        self.job.update(sandbox_mode='temporary')
        self.job['result'] = {'reason': 'could not pull Docker image'}
        self.counter = {'blocked': False, 'attempts': []}
        receipt, _ = self.reconcile()
        self.assertEqual(receipt['status'], 'resolved')
        self.assertEqual(receipt['resource_cleanup']['status'], 'confirmed')
        self.assertFalse(self.provider.calls)

    def test_resolved_admission_is_idempotent_without_rewriting_evidence(self):
        receipt, _ = self.reconcile()
        original = (self.directory / 'adapter-count.json').read_bytes()
        with patch.object(reconciliation, 'inspect_host') as inspect:
            repeated = reconciliation.reconcile(self.runner, self.job, self.lock_path, atomic)
        self.assertEqual(repeated, receipt)
        inspect.assert_not_called()
        self.assertEqual((self.directory / 'adapter-count.json').read_bytes(), original)


if __name__ == '__main__':
    unittest.main()

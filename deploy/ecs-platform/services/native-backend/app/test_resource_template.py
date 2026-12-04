"""Temporary resource-template admission/identity/cleanup, with fake providers."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server import ACTIVE, Engine, GrayError


class Provider:
    def __init__(self):
        self.creates, self.deletes, self.acquires, self.releases = [], [], [], []
        self.failure = None

    def redact(self, value):
        return str(value)

    def recover_benchmark_sandboxes(self):
        return []

    def create(self, architecture, **kwargs):
        self.creates.append((architecture, dict(kwargs)))
        if self.failure:
            raise self.failure
        return {'id': 'temporary-exact-build', 'state': 'running',
                'environment': 'gray', 'architecture': architecture,
                'template_id': kwargs.get('template_id', 'default-template'),
                'build_id': kwargs.get('build_id', 'default-build'),
                'image': 'fixture@sha256:' + 'a' * 64,
                'cpu_count': 4, 'memory_mb': 8192, 'sandbox_profile': 'resources'}

    def acquire(self, sid, owner):
        self.acquires.append((sid, owner))

    def release(self, sid, owner):
        self.releases.append((sid, owner))

    def delete(self, sid, owner=None):
        self.deletes.append((sid, owner))
        return {'sandbox_id': sid, 'absence_confirmed': True}


class ResourceTemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.provider = Provider()
        self.engine = Engine(self.provider, self.tmp.name)

    def tearDown(self):
        self.engine.cleanup_recovery_stop.set()
        self.engine.residents.close()
        self.tmp.cleanup()

    def body(self, **extra):
        return {'kind': 'resources', 'architecture': 'x86', 'request_id': 'fixture-request',
                'cases': ['cpu-sysbench-1'], **extra}

    def finish(self, job_id):
        for _ in range(300):
            job = self.engine.get(job_id)
            if job['status'] not in ACTIVE:
                return job
            time.sleep(.01)
        self.fail('fake resource worker did not finish')

    @staticmethod
    def result():
        return {'status': 'completed', 'cases': [], 'execution_stopped': True,
                'environment': {'machine': 'x86_64', 'kernel': 'fixture-kernel'}}

    def test_selected_pair_reaches_creation_and_report_and_owned_cleanup(self):
        body = self.body(template_id='kernel-tuned', build_id='immutable-build')
        with patch('server.run_suite', return_value=self.result()) as suite:
            job = self.finish(self.engine.start(body)['id'])
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(self.provider.creates, [('x86', {
            'purpose': 'benchmark', 'ttl_seconds': 3600, 'job_id': job['id'],
            'template_id': 'kernel-tuned', 'build_id': 'immutable-build'})])
        self.assertEqual(suite.call_args.args[1], 'temporary-exact-build')
        self.assertEqual(self.provider.deletes, [('temporary-exact-build', job['id'])])
        self.assertEqual(self.provider.releases, [('temporary-exact-build', job['id'])])
        self.assertTrue(job['cleanup']['absence_confirmed'])
        self.assertEqual(job['template_id'], 'kernel-tuned')
        self.assertEqual(job['build_id'], 'immutable-build')
        report = json.loads((Path(self.tmp.name) / job['id'] / 'report.json').read_text())
        self.assertEqual(report['sandbox_identity']['template_id'], 'kernel-tuned')
        self.assertEqual(report['sandbox_identity']['build_id'], 'immutable-build')
        self.assertEqual(report['environment']['kernel'], 'fixture-kernel')

    def test_no_selection_preserves_default_call_and_feature_discovery(self):
        with patch('server.run_suite', return_value=self.result()):
            job = self.finish(self.engine.start(self.body())['id'])
        self.assertEqual(self.provider.creates[0], ('x86', {
            'purpose': 'benchmark', 'ttl_seconds': 3600, 'job_id': job['id']}))
        self.assertNotIn('template_id', job)
        self.assertTrue(self.engine.state()['features']['resource_template_selection'])

    def test_invalid_pair_and_incompatible_modes_rejected_before_creation(self):
        invalid = [
            {'template_id': 'only-template'}, {'build_id': 'only-build'},
            {'template_id': None, 'build_id': None},
            {'template_id': 'template', 'build_id': ''},
            {'template_id': '../template', 'build_id': 'build'},
            {'template_id': 'template', 'build_id': True},
            {'template_id': 'template', 'build_id': 'build', 'sandbox_id': 'resident'},
        ]
        for kind in ('ppt_replay', 'custom', 'custom_replay'):
            invalid.append({'kind': kind, 'template_id': 'template', 'build_id': 'build'})
        for extra in invalid:
            with self.subTest(extra=extra), self.assertRaises(GrayError) as error:
                self.engine.start(self.body(**extra))
            self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.provider.creates, [])
        self.assertEqual(self.engine.jobs, {})

    def test_same_pair_is_idempotent_changed_pair_conflicts(self):
        entered, release = threading.Event(), threading.Event()
        def suite(*args, **kwargs):
            entered.set()
            release.wait(3)
            return self.result()
        body = self.body(template_id='template', build_id='build-1')
        with patch('server.run_suite', side_effect=suite):
            first = self.engine.start(body)
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.engine.start(body)['id'], first['id'])
                for change in ({'build_id': 'build-2'}, {'template_id': 'other-template'}):
                    with self.assertRaises(GrayError) as error:
                        self.engine.start({**body, **change})
                    self.assertEqual(error.exception.code, 'request_id_reused_with_different_payload')
            finally:
                release.set()
                self.finish(first['id'])
        self.assertEqual(len(self.provider.creates), 1)

    def test_selected_template_failure_never_retries_default_or_runs_suite(self):
        self.provider.failure = GrayError('gray_build_identity_unconfirmed', 409)
        with patch('server.run_suite') as suite:
            job = self.finish(self.engine.start(self.body(template_id='template', build_id='bad-build'))['id'])
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['error'], 'gray_build_identity_unconfirmed')
        self.assertEqual(len(self.provider.creates), 1)
        self.assertEqual(self.provider.creates[0][1]['build_id'], 'bad-build')
        suite.assert_not_called()
        self.assertEqual(self.provider.deletes, [])


if __name__ == '__main__':
    unittest.main()

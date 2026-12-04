import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import benchmarks
spec = importlib.util.spec_from_file_location('guest_probe', HERE / 'probes/guest_probe.py')
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)


class MockProvider:
    def __init__(self, cancel=None, status='passed'):
        self.calls = []
        self.files = {}
        self.cancel = cancel
        self.status = status

    def write_file(self, sid, path, data):
        assert sid == 'owned-gray-sandbox'
        self.files[path] = data
        self.calls.append(('write', path))

    def run(self, sid, command, timeout, user, cwd):
        assert sid == 'owned-gray-sandbox'
        assert user == 'root' and cwd == '/'
        self.calls.append(('run', command))
        result = {'exit_code': 0, 'stdout': '', 'stderr': ''}
        if command.startswith('python3 '):
            config_path = command.split()[-1]
            cfg = json.loads(self.files[config_path])
            if cfg.get('action') == 'environment':
                data = {'machine': 'x86_64'}
            else:
                data = {'id': cfg['id'], 'status': self.status, 'parameters': cfg['parameters'], 'metrics': [guest.metric('speed', 123, 'events/s')] if self.status == 'passed' else [], 'raw': {'commands': []}, 'duration_seconds': 1}
                if self.cancel:
                    self.cancel.set()
            result['stdout'] = json.dumps(data)
        return result


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        # The provider below only records uploads; no probe/compiler/archive is
        # executed. Keep orchestration fixtures independent of deployment-only
        # source archives while testing the real guest helpers imported above.
        self.probes = tempfile.TemporaryDirectory()
        self.addCleanup(self.probes.cleanup)
        root = Path(self.probes.name)
        for name in ('guest_probe.py', 'resource_native.c', 'stream.c', *benchmarks.SOURCES_TO_UPLOAD):
            (root / name).write_bytes(b'offline mock upload fixture')
        replacement = patch.object(benchmarks, 'PROBES', root)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_allowlist(self):
        self.assertEqual(benchmarks.validate_parameters(['io-seq-read'], {'qd': 16})['qd'], 16)
        for params in ({'size_mib': 8}, {'size_mib': 513}, {'qd': 2}, {'duration_seconds': 999}, {'qd': True}, {'threads': 8}, {'_smoke': True}, {'endpoint': 'production'}):
            with self.assertRaises(ValueError):
                benchmarks.validate_parameters(['io-seq-read'], params)
        for ids in ([], ['unknown'], ['io-seq-read', 'io-seq-read'], 'io-seq-read'):
            with self.assertRaises(ValueError):
                benchmarks.validate_parameters(ids)

    def test_fio_depth_and_bytes(self):
        argv = guest.fio_argv('/fio', '/owned/file', 'read', 'read', 256, 4, 'libaio')
        self.assertIn('--ioengine=libaio', argv)
        self.assertIn('--iodepth=4', argv)
        self.assertIn('--size=268435456', argv)
        self.assertIn('--io_size=1073741824', argv)
        self.assertIn('--runtime=10', argv)
        self.assertIn('--readonly', argv)
        self.assertNotIn('--time_based=1', argv)
        with self.assertRaises(ValueError):
            guest.fio_argv('/fio', '/owned/file', 'read', 'read', 256, 4, 'psync')
        prep = guest.fio_argv('/fio', '/owned/file', 'prep', 'randread', 128, 1, 'psync', prepare=True)
        self.assertIn('--io_size=134217728', prep)
        self.assertIn('--end_fsync=1', prep)
        measured_write = guest.fio_argv('/fio', '/owned/file', 'write', 'write', 128, 1, 'psync')
        self.assertNotIn('--end_fsync=1', measured_write)

    def test_parse_fio_rejects_failed_jobs(self):
        self.assertEqual(guest.parse_fio('warning\n{"jobs":[{"error":0}]}')['jobs'][0]['error'], 0)
        for text in ('{}', '{"jobs":[]}', '{"jobs":[{"error":22}]}', '{"jobs":[{"error":0},{"error":0}]}'):
            with self.assertRaises(ValueError):
                guest.parse_fio(text)

    def test_stream_bytes_and_units(self):
        out = 'Solution Validates\n' + '\n'.join(f'{x}: 12345.6 0.010 0.009 0.011' for x in ('Copy', 'Scale', 'Add', 'Triad'))
        metrics, kernels = guest.stream_metrics(out, 512)
        self.assertEqual(metrics[0]['unit'], 'MB/s')
        self.assertEqual(metrics[1]['unit'], 'ms')
        self.assertEqual(metrics[1]['value'], 9)
        self.assertEqual(kernels[0]['logical_read_bytes_per_iteration'], 512 * 1024 ** 2)
        self.assertEqual(kernels[2]['logical_read_bytes_per_iteration'], 1024 * 1024 ** 2)
        self.assertEqual(kernels[2]['logical_write_bytes_per_iteration'], 512 * 1024 ** 2)
        self.assertEqual(kernels[0]['timed_samples'], 9)
        with self.assertRaises(ValueError):
            guest.stream_metrics(out.replace('Solution Validates', 'Failed Validation'), 512)

    def test_suite_host_orchestrates_and_cleans_only_owned_scratch(self):
        provider = MockProvider()
        events = []
        with tempfile.TemporaryDirectory() as folder:
            result = benchmarks.run_suite(provider, 'owned-gray-sandbox', folder, ['cpu-sysbench-1', 'memory-stream-4', 'fs-smallfiles'], {}, events.append)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(len(result['cases']), 3)
            self.assertEqual(result['scratch_cleanup']['status'], 'removed')
            self.assertEqual(json.loads((Path(folder) / 'report.json').read_text())['status'], 'completed')
            self.assertEqual(len(list(Path(folder).glob('*.json'))), 4)
        commands = [x[1] for x in provider.calls if x[0] == 'run']
        self.assertTrue(all(x.startswith(('mkdir -m 700 -- /tmp/aries-gray-bench-', 'python3 /tmp/aries-gray-bench-', 'rm -rf -- /tmp/aries-gray-bench-')) for x in commands))
        self.assertEqual(sum(x['event'] == 'case_end' for x in events), 3)

    def test_cancel_before_start_does_not_touch_provider(self):
        cancel = threading.Event()
        cancel.set()
        provider = MockProvider()
        with tempfile.TemporaryDirectory() as folder:
            report = benchmarks.run_suite(provider, 'owned-gray-sandbox', folder, ['cpu-sysbench-1'], cancel_event=cancel)
        self.assertEqual(report['status'], 'cancelled')
        self.assertEqual(provider.calls, [])

    def test_cancel_mid_suite_stops_next_case(self):
        cancel = threading.Event()
        provider = MockProvider(cancel)
        with tempfile.TemporaryDirectory() as folder:
            report = benchmarks.run_suite(provider, 'owned-gray-sandbox', folder, ['cpu-sysbench-1', 'cpu-sysbench-4'], cancel_event=cancel)
        self.assertEqual(report['status'], 'cancelled')
        self.assertEqual(len(report['cases']), 1)
        self.assertIn('owned sandbox deletion required', report['scratch_cleanup']['status'])

    def test_unavailable_does_not_manufacture_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            report = benchmarks.run_suite(MockProvider(status='unavailable'), 'owned-gray-sandbox', folder, ['io-seq-read'])
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['cases'][0]['status'], 'unavailable')
        self.assertEqual(report['cases'][0]['metrics'], [])

    def test_borrowed_cancel_waits_for_return_then_cleans_own_scratch(self):
        cancel = threading.Event()
        provider = MockProvider(cancel)
        with tempfile.TemporaryDirectory() as folder:
            report = benchmarks.run_suite(provider, 'owned-gray-sandbox', folder,
                ['cpu-sysbench-1', 'cpu-sysbench-4'], cancel_event=cancel, borrowed=True)
        self.assertEqual(report['status'], 'cancelled')
        self.assertEqual(len(report['cases']), 1)
        self.assertTrue(report['execution_stopped'])
        self.assertTrue(report['safe_to_reuse'])
        self.assertTrue(report['retained'])
        self.assertEqual(report['cache_state'], 'reused_uncontrolled')
        self.assertEqual(report['scratch_cleanup']['status'], 'removed')
        self.assertTrue(provider.calls[-1][1].startswith('rm -rf -- /tmp/aries-gray-bench-'))

    def test_borrowed_unknown_transport_stops_all_work_and_preserves_scratch(self):
        class Ambiguous(MockProvider):
            def run(self, sid, command, **kwargs):
                if command.startswith('python3 ') and 'case-config' in command:
                    cfg=json.loads(self.files[command.split()[-1]])
                    if cfg.get('id'):
                        self.calls.append(('run',command))
                        raise TimeoutError('transport lost; remote process may still run')
                return super().run(sid,command,**kwargs)
        provider=Ambiguous()
        with tempfile.TemporaryDirectory() as folder:
            report=benchmarks.run_suite(provider,'owned-gray-sandbox',folder,
                ['cpu-sysbench-1','cpu-sysbench-4'],borrowed=True)
        self.assertEqual(report['status'],'failed')
        self.assertFalse(report['execution_stopped'])
        self.assertFalse(report['safe_to_reuse'])
        self.assertEqual(report['scratch_cleanup']['status'],'skipped_execution_unknown')
        commands=[c[1] for c in provider.calls if c[0]=='run']
        self.assertFalse(any(c.startswith('rm ') for c in commands))
        self.assertEqual(len(report['cases']),0)

    def test_borrowed_killed_worker_is_not_treated_as_completed_work(self):
        class Killed(MockProvider):
            def run(self,sid,command,**kwargs):
                if command.startswith('python3 ') and json.loads(self.files[command.split()[-1]]).get('id'):
                    self.calls.append(('run',command))
                    return {'exit_code':137,'stdout':'','stderr':'killed'}
                return super().run(sid,command,**kwargs)
        provider=Killed()
        with tempfile.TemporaryDirectory() as folder:
            report=benchmarks.run_suite(provider,'owned-gray-sandbox',folder,['cpu-sysbench-1'],borrowed=True)
        self.assertFalse(report['safe_to_reuse'])
        self.assertEqual(report['scratch_cleanup']['status'],'skipped_execution_unknown')

    def test_borrowed_upload_timeout_does_not_race_scratch_removal(self):
        class UploadPending(MockProvider):
            def write_file(self,*args):raise TimeoutError('remote upload may still be writing')
        provider=UploadPending()
        with tempfile.TemporaryDirectory() as folder:
            report=benchmarks.run_suite(provider,'owned-gray-sandbox',folder,['cpu-sysbench-1'],borrowed=True)
        self.assertFalse(report['safe_to_reuse'])
        self.assertEqual(report['scratch_cleanup']['status'],'skipped_execution_unknown')
        self.assertFalse(any(c[0]=='run' and c[1].startswith('rm ') for c in provider.calls))

    def test_borrowed_cleanup_failure_disables_reuse(self):
        class Dirty(MockProvider):
            def run(self,sid,command,**kwargs):
                if command.startswith('rm '):return {'exit_code':1,'stdout':'','stderr':'permission denied'}
                return super().run(sid,command,**kwargs)
        with tempfile.TemporaryDirectory() as folder:
            report=benchmarks.run_suite(Dirty(),'owned-gray-sandbox',folder,['cpu-sysbench-1'],borrowed=True)
        self.assertTrue(report['execution_stopped'])
        self.assertFalse(report['safe_to_reuse'])
        self.assertEqual(report['scratch_cleanup']['status'],'failed')

    def test_admin_smoke_is_separate_from_user_parameters(self):
        with tempfile.TemporaryDirectory() as folder:
            report = benchmarks.run_suite(MockProvider(), 'owned-gray-sandbox', folder, ['io-seq-read'], _smoke=True)
        self.assertTrue(report['smoke'])
        self.assertEqual(report['parameters']['size_mib'], 8)
        self.assertEqual(report['parameters']['duration_seconds'], 1)


if __name__ == '__main__':
    unittest.main()

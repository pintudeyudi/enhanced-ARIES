import json
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch, mock_open

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_fingerprint as fingerprint
from probes import guest_probe


class Provider:
    def __init__(self, row=None, error=None):
        self.row, self.error, self.calls = row, error, []

    def run(self, sid, command, **kwargs):
        self.calls.append((sid, command, kwargs))
        if self.error:
            raise self.error
        return self.row


def run_script(script, *, missing=()):
    """Exercise the fixed guest precheck using mocked metadata, no tools run."""
    output = []
    def executable(name):
        return None if name in missing else '/usr/bin/' + name
    def exists(path):
        return str(path) not in missing
    with patch('shutil.which', side_effect=executable), patch('os.path.isfile', side_effect=exists), \
            patch('os.access', side_effect=lambda path, mode: exists(path)), \
            patch('builtins.print', side_effect=lambda raw: output.append(raw)):
        exec(script, {})
    return json.loads(output[0])


class FingerprintTests(unittest.TestCase):
    def test_kernel_allowlist_never_reads_environment_or_cmdline(self):
        paths = []
        def read(path):
            paths.append(path)
            return {'status': 'observed', 'value': '1'}
        with patch.object(guest_probe, '_read_kernel_value', side_effect=read):
            result = guest_probe.kernel_snapshot()
        self.assertEqual(set(result['sysctl']), set(guest_probe.SYSCTL_KEYS))
        self.assertEqual(len(paths), len(guest_probe.SYSCTL_KEYS) + len(guest_probe.SYSFS_PATHS))
        self.assertTrue(all(path.startswith(('/proc/sys/', '/sys/')) for path in paths))
        self.assertNotIn('/proc/cmdline', paths)
        self.assertNotIn('/proc/self/environ', paths)
        self.assertIn('host kernel', result['scope'])

    def test_missing_kernel_knob_is_unavailable_not_zero(self):
        with patch('builtins.open', side_effect=FileNotFoundError):
            value = guest_probe._read_kernel_value('/proc/sys/vm/missing')
        self.assertEqual(value, {'status': 'unavailable', 'reason': 'FileNotFoundError'})
        self.assertNotIn('value', value)
        with patch('builtins.open', mock_open(read_data='x' * 4097)):
            self.assertEqual(guest_probe._read_kernel_value('/fixed')['reason'], 'value_too_large')

    def test_snapshot_command_uses_same_bounded_fixed_knobs(self):
        output = []
        with patch('builtins.open', mock_open(read_data='42\n')), \
                patch('builtins.print', side_effect=output.append):
            exec(fingerprint._snapshot_script(), {})
        guest_value = json.loads(output[0])
        provider = Provider({'exit_code': 0, 'stdout': json.dumps(guest_value)})
        result = fingerprint.capture_guest_fingerprint(provider, 'gray-sid')
        self.assertEqual(result['status'], 'observed')
        self.assertTrue(result['execution_stopped'])
        self.assertEqual(result['sysctl']['vm.swappiness']['value'], '42')
        sid, command, options = provider.calls[0]
        self.assertEqual(sid, 'gray-sid')
        self.assertEqual(shlex.split(command)[:4], ['python3', '-I', '-B', '-c'])
        self.assertEqual(options, {'timeout': 30, 'user': 'root', 'cwd': '/'})

    def test_prerequisite_missing_is_blocked_but_execution_finished(self):
        row = run_script(fingerprint._dependency_script('ppt_replay'), missing=('soffice',))
        provider = Provider({'exit_code': 0, 'stdout': json.dumps(row)})
        result = fingerprint.check_harness_dependencies(provider, 'gray-sid', 'ppt_replay')
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['missing_required'], ['command:soffice'])
        self.assertTrue(result['execution_stopped'])
        self.assertFalse(result['model_called'])

    def test_precheck_never_requires_npx_or_task_generated_files(self):
        script = fingerprint._dependency_script('ppt_replay')
        row = run_script(script)
        provider = Provider({'exit_code': 0, 'stdout': json.dumps(row)})
        result = fingerprint.check_harness_dependencies(provider, 'gray-sid', 'ppt_replay')
        self.assertEqual(result['status'], 'passed')
        names = [x['name'] for x in result['checks']]
        self.assertNotIn('command:npx', names)
        self.assertFalse(any(name.startswith('file:/workspace/') for name in names))
        self.assertIn('command:pdftotext', names)
        self.assertFalse(result['task_specific_dependencies_verified'])
        self.assertNotIn('subprocess', script)
        self.assertNotIn('os.system', script)

    def test_custom_uses_generic_prerequisites_not_ppt_requirements(self):
        for kind in ('custom', 'custom_replay'):
            row = run_script(fingerprint._dependency_script(kind), missing=('soffice', 'node'))
            result = fingerprint.check_harness_dependencies(
                Provider({'exit_code': 0, 'stdout': json.dumps(row)}), 'gray-sid', kind)
            self.assertEqual(result['status'], 'passed')
            self.assertNotIn('command:node', [x['name'] for x in result['checks']])

    def test_missing_base_installation_is_blocked_before_harness(self):
        row = run_script(fingerprint._dependency_script('custom'),
                         missing=('/opt/jiuwenswarm/.venv/bin/python',))
        result = fingerprint.check_harness_dependencies(
            Provider({'exit_code': 0, 'stdout': json.dumps(row)}), 'gray-sid', 'custom')
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('command:/opt/jiuwenswarm/.venv/bin/python', result['missing_required'])

    def test_unconfirmed_transport_cannot_release_borrowed_instance(self):
        for provider in (Provider(error=RuntimeError('secret-password')),
                         Provider({'exit_code': False, 'stdout': '{}'}), Provider(None)):
            result = fingerprint.check_harness_dependencies(provider, 'gray-sid', 'custom')
            self.assertEqual(result['status'], 'blocked')
            self.assertFalse(result['execution_stopped'])
            self.assertNotIn('secret-password', json.dumps(result))
        result = fingerprint.capture_guest_fingerprint(Provider(error=TimeoutError('secret')), 'gray-sid')
        self.assertEqual(result['status'], 'unavailable')
        self.assertFalse(result['execution_stopped'])
        self.assertNotIn('secret', json.dumps(result))

    def test_failed_exit_and_invalid_output_are_not_configuration_proof(self):
        for row in ({'exit_code': 127, 'stdout': 'secret error'},
                    {'exit_code': 0, 'stdout': 'x' * 65537},
                    {'exit_code': 0, 'stdout': '{broken'},
                    {'exit_code': 0, 'stdout': '{"schema":1,"status":"observed"}'}):
            result = fingerprint.capture_guest_fingerprint(Provider(row), 'gray-sid')
            self.assertEqual(result['status'], 'unavailable')
            self.assertTrue(result['execution_stopped'])
            self.assertNotIn('secret error', json.dumps(result))

    def test_guest_summary_cannot_hide_missing_check_or_forge_pass(self):
        row = run_script(fingerprint._dependency_script('custom'), missing=('bash',))
        row['status'] = 'passed'
        row['missing_required'] = []
        result = fingerprint.check_harness_dependencies(
            Provider({'exit_code': 0, 'stdout': json.dumps(row)}), 'gray-sid', 'custom')
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('command:bash', result['missing_required'])
        row['checks'] = row['checks'][1:]
        result = fingerprint.check_harness_dependencies(
            Provider({'exit_code': 0, 'stdout': json.dumps(row)}), 'gray-sid', 'custom')
        self.assertEqual(result['reason'], 'guest_precheck_output_invalid')

    def test_invalid_kind_never_reaches_guest(self):
        provider = Provider()
        with self.assertRaises(ValueError):
            fingerprint.check_harness_dependencies(provider, 'gray-sid', 'resources; echo bad')
        self.assertEqual(provider.calls, [])


if __name__ == '__main__':
    unittest.main()

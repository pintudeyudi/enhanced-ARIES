"""Run only on Linux. No cluster commands or cloud APIs are invoked."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import install


class InstallTests(unittest.TestCase):
    def test_native_upgrade_changes_only_pin_and_preserves_old_manifest(self):
        old, new = 'a' * 64, 'b' * 64
        controller = {'spec': {'template': {'spec': {'initContainers': [{
            'name': 'console-binaries', 'image': 'keep-image',
            'command': ['sh', '-ec', 'echo "' + old + '  /console/native/aries" | sha256sum -c -; cp /console/native/aries /console/bin/aries'],
            'volumeMounts': [{'mountPath': '/console/native', 'name': 'runs', 'readOnly': True, 'subPath': 'console-runtime/' + old}]}],
            'containers': [{'name': 'executor'}]}}}}
        before = copy.deepcopy(controller)
        changed = install.repin_native(controller, old, new)
        self.assertEqual(controller, before)
        init = changed['spec']['template']['spec']['initContainers'][0]
        self.assertEqual(init['volumeMounts'][0]['subPath'], 'console-runtime/' + new)
        self.assertIn(new + '  /console/native/aries', init['command'][2])
        self.assertEqual(changed['spec']['template']['spec']['containers'], before['spec']['template']['spec']['containers'])
        with self.assertRaisesRegex(ValueError, 'previous pin'):
            install.repin_native(changed, old, new)
        init['command'][2] = 'unchecked copy'
        with self.assertRaisesRegex(ValueError, 'checksum command'):
            install.repin_native(changed, new, old)

    def test_frontend_only_rejects_native_upgrade_before_any_cluster_operation(self):
        with mock.patch.object(install, 'load_render', side_effect=AssertionError('must not access cluster')), \
             mock.patch('sys.argv', ['install.py', '--frontend-only', '--upgrade-native-from', 'a' * 64]), \
             self.assertRaises(SystemExit):
            install.main()

    def test_existing_runner_lock_serializes_full_updates_without_changing_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.console').mkdir()
            with mock.patch.object(install, 'RUNS', root):
                fd = install.acquire_admission_lock()
                try:
                    info = (root / '.console/runner.lock').stat()
                    self.assertEqual(info.st_uid, (root / '.console').stat().st_uid)
                    self.assertEqual(info.st_mode & 0o777, 0o600)
                    with self.assertRaisesRegex(RuntimeError, 'experiment owns'):
                        install.acquire_admission_lock()
                finally:
                    os.close(fd)
                fd = install.acquire_admission_lock()
                os.close(fd)
                self.assertEqual((root / '.console/runner.lock').stat().st_ino, info.st_ino)

    def test_frontend_only_never_locks_or_updates_execution_components(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = {'spec': {'template': {'spec': {'containers': [{'name': 'executor'}, {'name': 'runner'}]}}}}
            resources = [{'kind': 'ConfigMap', 'metadata': {'name': 'aries-console-web-test'}},
                         {'kind': 'Deployment', 'metadata': {'name': 'aries-console'}}]
            result = {'frontend_resources': resources, 'frontend_config_maps': {'web': 'aries-console-web-test'}}
            with mock.patch.object(install, 'ROOT', Path(directory)), \
                 mock.patch.object(install, 'load_render', return_value=(controller, {'kind': 'Deployment'}, {}, result)), \
                 mock.patch.object(install, 'read', return_value={}), \
                 mock.patch.object(install, 'check_idle', side_effect=AssertionError('must not require idle')), \
                 mock.patch.object(install, 'acquire_admission_lock', side_effect=AssertionError('must not lock executor')), \
                 mock.patch.object(install, 'apply') as apply, \
                 mock.patch.object(install, 'rollout') as rollout, \
                 mock.patch.object(install, 'command', return_value='') as command, \
                 mock.patch('sys.argv', ['install.py', '--frontend-only']):
                install.main()
                self.assertEqual([c.args[0] for c in apply.call_args_list], resources)
                rollout.assert_called_once_with('aries-console')
                self.assertEqual(len(command.call_args_list), 1)
                self.assertIn('--dry-run=server', command.call_args.args[0])
                receipt = json.loads((Path(directory) / 'frontend-installation.json').read_text())
                self.assertTrue(receipt['frontend_only'])
                self.assertFalse(receipt['benchmark_started'])


if __name__ == '__main__':
    unittest.main()

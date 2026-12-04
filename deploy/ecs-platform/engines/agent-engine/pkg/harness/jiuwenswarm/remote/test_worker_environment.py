"""Contained worker environment contract; run on ECS without cloud or model calls."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worker


class WorkerEnvironmentTests(unittest.TestCase):
    def test_binding_overrides_image_defaults_without_host_inheritance(self):
        for declared in (None, {}, {'ORIGINAL': 'task-value', 'PATH': '/workspace/bin:/usr/bin',
                                   'HOME': '/workspace/home', 'NODE_PATH': '/workspace/modules'}):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as directory:
                binding = {'schema_version': 1, 'home': directory, 'workdir': '/workspace'}
                if declared is not None:
                    binding['command_env'] = declared
                path = Path(directory) / 'binding.json'
                path.write_text(json.dumps(binding))
                captured = {}

                def construct(actual):
                    self.assertEqual(actual, binding)
                    captured.update(os.environ)
                    return SimpleNamespace(app=lambda: object())

                web = SimpleNamespace(run_app=mock.Mock())
                with mock.patch.dict(sys.modules, {'aiohttp': SimpleNamespace(web=web)}), \
                     mock.patch.dict(os.environ, {'PATH': '/usr/local/bin:/usr/bin:/bin', 'USER': 'aries-agent'}, clear=True), \
                     mock.patch.object(sys, 'argv', ['worker.py', '--binding', str(path), '--listen', '0.0.0.0:18867']), \
                     mock.patch.object(worker, 'Worker', side_effect=construct), \
                     mock.patch.object(worker.Path, 'is_dir', return_value=True), \
                     mock.patch.object(worker.os, 'chdir') as chdir:
                    worker.main()
                    chdir.assert_called_once_with(directory)
                    web.run_app.assert_called_once()
                if declared:
                    for key, value in declared.items():
                        self.assertEqual(captured[key], value)
                else:
                    self.assertEqual(captured['HOME'], directory)
                    self.assertEqual(captured['NODE_PATH'], '/opt/aries-presentation/node_modules')
                    self.assertTrue(captured['PATH'].startswith(str(Path(sys.executable).parent) + os.pathsep))
                    self.assertNotIn('ORIGINAL', captured)
                self.assertEqual(captured['USER'], 'aries-agent')
                self.assertNotIn('ARIES_MODEL_PROXY_ACCESS_TOKEN', captured)


if __name__ == '__main__':
    unittest.main()

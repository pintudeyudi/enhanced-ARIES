"""Run on Linux only: python3 -m unittest -v test_server.py.

All CLI and hook fixtures are local fake processes. No cluster API, model API,
cloud sandbox or real ARIES command is used by these tests.
"""
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest

from server import APIError, Engine, Redactor, checked_path, make_server, summarize_result


FAKE_CLI = r'''#!PYTHON
import hashlib, json, os, pathlib, signal, sys, time
if '--validate-replay' in sys.argv:
    profile = json.load(open(sys.argv[-1]))
    tape = json.load(open(profile['model']['tape_file']))
    if os.environ.get('FAKE_VALIDATE_FAIL') == '1' or not tape.get('complete'):
        print('private-path private-prompt private-detail', file=sys.stderr)
        sys.exit(2)
    assert profile['model']['mode'] == 'replay'
    assert profile['model']['replay_policy'] in ('strict', 'workload')
    assert not profile['model'].get('base_url') and not profile['model'].get('api_key_env')
    assert 'CLOUD_API_TOKEN' not in os.environ
    print(json.dumps({'schema_version': 1, 'ok': True, 'replay_policy': os.environ.get('FAKE_VALIDATE_POLICY', profile['model']['replay_policy']),
                     'prompt_sha256': profile['custom_prompt']['sha256'], 'source_run_id': tape['source_run_id'],
                     'turns': 3, 'tool_calls': 2}))
    sys.exit(0)
profile = json.load(open(sys.argv[2]))
if profile.get('model', {}).get('mode') == 'replay':
    assert 'MODEL_CUSTOM_API_KEY' not in os.environ
    assert 'DEEPSEEK_API_KEY' not in os.environ
root = pathlib.Path(profile['output_dir'])
mode = os.environ.get('FAKE_MODE', 'ok')
assert sys.argv[1] == 'cloud'
assert profile['name'].startswith('console-')
(root / 'started').write_text(str(os.getpid()))
print('fake tool request', flush=True)
print('example secret=' + os.environ.get('CLOUD_API_TOKEN', ''), flush=True)
was_cancelled = False
def cancel(signum, frame):
    global was_cancelled
    was_cancelled = True
    (root / 'received-sigint').write_text(str(signum))
signal.signal(signal.SIGINT, cancel)
(root / 'ready').write_text('ready')
if mode == 'wait':
    deadline = time.monotonic() + 15
    while not was_cancelled and time.monotonic() < deadline:
        time.sleep(.01)
if mode == 'no-result':
    sys.exit(0)
run = root / 'native-fake'
run.mkdir()
status = 'failed' if mode == 'bad-score' else 'succeeded'
result = {'run_id': 'native-fake', 'name': profile['name'], 'duration': 1000000000,
          'model_sessions': [{'status': 'succeeded'}],
          'infrastructure': {'cleanup': {'status': 'succeeded'}, 'network_policy': 'assumed-unverified'},
          'tasks': [{'task_id': 'merge-ranges', 'started_at': '2026-10-28T00:00:00Z',
                    'harness': {'status': 'succeeded'}, 'evaluation': {'status': status, 'score': 0 if mode == 'bad-score' else 1},
                    'isolation': {'status': 'confirmed'},
                    'cleanup': {'status': 'failed' if mode == 'cleanup-failed' else 'succeeded'}}]}
if profile.get('custom_prompt'):
    custom = profile['custom_prompt']
    assert custom['evaluation'] == 'observation-only'
    assert custom['sha256'] == hashlib.sha256(custom['instruction'].encode()).hexdigest()
    candidate = run / 'custom-prompt-v1-001' / 'evaluation' / 'candidate-1'
    files = candidate / 'files'
    files.mkdir(parents=True)
    output = files / 'report.pptx'
    content = b'PK\x03\x04\x00\xff\x80binary-pptx-fixture'
    output.write_bytes(content)
    manifest = {'schema_version': 1, 'complete': True, 'evaluation': 'observation-only',
                'prompt_sha256': custom['sha256'], 'files': [{'path': 'report.pptx',
                'size_bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest(), 'local_path': str(output)}]}
    if mode == 'custom-capture-empty':
        manifest['files'] = []
    manifest_path = candidate / 'manifest.json'
    raw = json.dumps(manifest).encode()
    manifest_path.write_bytes(raw)
    evaluation = {'status': 'not_enabled', 'verifier_status': 'not_needed', 'score': 0, 'reward': 0,
                  'artifact': {'path': str(manifest_path), 'sha256': hashlib.sha256(raw).hexdigest()}}
    if mode == 'custom-capture-tampered':
        output.write_bytes(b'bad bytes')
    if mode == 'custom-capture-missing':
        evaluation.pop('artifact')
    result['tasks'][0]['task_id'] = 'custom-prompt-v1-001'
    result['tasks'][0]['evaluation'] = evaluation
(run / 'run-result.json').write_text(json.dumps(result))
(run / 'cloud-profile.json').write_text(json.dumps(profile))
(run / 'report.xml').write_text('<testsuite tests="12" failures="0" />')
(run / 'credentials.txt').write_text('must not be downloadable')
model_dir = run / result['tasks'][0]['task_id'] / 'model'
model_dir.mkdir(parents=True, exist_ok=True)
(model_dir / 'tape.json').write_text(json.dumps({'turns': [], 'complete': True, 'source_run_id': 'native-fake'}))
'''

FAKE_HOOK = r'''
import json, os, pathlib, sys
action, directory = sys.argv[1], pathlib.Path(sys.argv[2])
assert action in {'prepare', 'restore'}
profile = json.load(open(directory / 'profile.json'))
(directory / ('hook-' + action)).write_text('called')
if os.environ.get('FAKE_HOOK_FAIL') == action:
    print('fixture hook failed')
    sys.exit(3)
'''


class EngineFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runs = self.root / 'runs'
        self.cli = self.root / 'fake-aries'
        self.cli.write_text(FAKE_CLI.replace('PYTHON', sys.executable, 1))
        self.cli.chmod(0o700)
        self.hook = self.root / 'hook.py'
        self.hook.write_text(FAKE_HOOK)
        self.catalog = self.root / 'catalog.json'
        self.versions = self.root / 'versions.json'
        self.versions.write_text('{"fixed_version": "original"}')
        self.catalog.write_text(json.dumps({'environment': {'name': 'Test', 'credential': 'never-expose'}, 'profiles': [
            {'id': 'smoke', 'name': 'Smoke', 'ready': True, 'workload': 'merge-ranges', 'mode': 'record', 'provider': 'huawei',
             'requires_isolation_assumption': True, 'profile': {'sandbox': {'token_env': 'CLOUD_API_TOKEN'},
             'model': {'api_key': 'do-not-show-profile'}, 'execution': {'concurrency': 1}}},
            {'id': 'custom', 'name': 'Custom prompt', 'ready': True, 'custom_prompt': True, 'prompt_max_bytes': 8192,
             'workload': 'custom-prompt-v1', 'mode': 'record', 'requires_isolation_assumption': False,
             'profile': {'sandbox': {'template': 'fixed-cloud-template'}, 'workload': 'custom-prompt-v1',
                         'versions_file': str(self.versions), 'harness': {'jiuwen_image': 'registry/image@sha256:abc'},
                         'model': {'mode': 'record', 'id': 'fixed-model', 'api_key_env': 'MODEL_CUSTOM_API_KEY', 'base_url': 'https://model.invalid'}}},
            {'id': 'blocked', 'name': 'Blocked', 'ready': False, 'blocked_reason': 'not configured'}],
            'prompt_templates': [{'id': 'ppt-outline', 'name': 'PPT', 'profile_id': 'custom', 'prompt': 'Create a deck', 'private_path': '/do/not/show'}],
            'tapes': [{'id': 't1', 'name': 'Tape', 'path': '/private/internal-tape'}]}))
        self.engines = []
        self.engine = self.new_engine()

    def new_engine(self, **env):
        environment = dict(os.environ, CLOUD_API_TOKEN='not-for-browser-secret-938127', **env)
        engine = Engine(self.catalog, self.runs, cli=str(self.cli), helper=str(self.hook), environment=environment, check_port=0)
        self.engines.append(engine)
        return engine

    def tearDown(self):
        for engine in self.engines:
            engine.shutdown(3)
        self.temp.cleanup()

    def start(self, engine=None):
        return (engine or self.engine).start({'profile_id': 'smoke', 'acknowledge_cost': True, 'assume_network_isolation': True})

    def start_custom(self, engine=None, **fields):
        payload = {'profile_id': 'custom', 'acknowledge_cost': True, 'assume_network_isolation': False,
                   'prompt': 'Create a short PPT and save it to output/report.pptx.', 'task_name': 'My deck'}
        payload.update(fields)
        return (engine or self.engine).start(payload)

    def wait(self, ident, engine=None):
        engine = engine or self.engine
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            job = engine.get_job(ident)
            if job['status'] in {'succeeded', 'completed', 'failed', 'canceled', 'needs_attention'}:
                engine.threads[ident].join(2)
                return job
            time.sleep(.01)
        self.fail('fake CLI did not finish')

    def wait_ready(self, ident, engine):
        deadline = time.monotonic() + 5
        ready = Path(engine.get_job(ident)['output_dir']) / 'ready'
        while time.monotonic() < deadline:
            if ready.exists():
                return
            time.sleep(.01)
        self.fail('fake CLI not ready')


class EngineTests(EngineFixture):
    def test_custom_prompt_preserves_exact_text_hash_and_private_evidence(self):
        prompt = '  请制作一个 PPT。\n保留原始空白\r\n'
        job = self.wait(self.start_custom(prompt=prompt, task_name='测试任务', template_id='ppt-outline')['id'])
        self.assertEqual(job['status'], 'completed')
        profile_path = self.engine.jobs_dir / job['id'] / 'profile.json'
        profile = json.loads(profile_path.read_text())
        private_path = profile_path.parent / 'task.private.json'
        evidence = json.loads(private_path.read_text())
        self.assertEqual(profile['custom_prompt']['instruction'], prompt)
        self.assertEqual(evidence['prompt'], prompt)
        self.assertEqual(profile['custom_prompt']['sha256'], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertEqual(profile['sandbox']['template'], 'fixed-cloud-template')
        self.assertEqual(profile_path.stat().st_mode & 0o777, 0o400)
        self.assertEqual(private_path.stat().st_mode & 0o777, 0o400)
        public = self.engine.public_job(job)
        self.assertEqual(public['name'], '测试任务')
        self.assertEqual(public['verification_type'], 'observation_only')
        self.assertEqual(public['quality_status'], 'not_scored')
        self.assertEqual(public['template_id'], 'ppt-outline')
        self.assertIsNone(public['score'])
        self.assertIsNone(public['tasks'][0]['score'])
        self.assertEqual(public['checks']['evaluation'], 'not_scored')
        self.assertEqual(public['checks']['artifacts'], 'succeeded')
        self.assertFalse(job['successful'])
        self.assertNotIn('private_path', self.engine.state()['prompt_templates'][0])
        result = json.loads(Path(job['result_path']).read_text())
        result['tasks'][0]['evaluation']['status'] = 'not_run'
        omitted = summarize_result(result, custom=True, capture_verified=True)
        self.assertFalse(omitted['execution_completed'])
        self.assertEqual(omitted['checks']['evaluation'], 'failed')

    def test_custom_prompt_rejects_invalid_or_oversized_inputs(self):
        for fields in [{'prompt': ''}, {'prompt': ' \n'}, {'prompt': 'bad\x00prompt'},
                       {'prompt': '字' * 2731}, {'prompt': '\ud800'}, {'prompt': 123},
                       {'task_name': 'bad\nname'}, {'task_name': 'x' * 121},
                       {'template_id': 'cloud-template-id-not-prompt-template'}, {'template_id': 123}]:
            with self.subTest(fields=fields), self.assertRaises(APIError):
                self.start_custom(**fields)
        self.assertFalse(self.engine.jobs)

    def test_fixed_benchmark_and_replay_cannot_accept_prompt_override(self):
        for fields in [{'prompt': 'do another task'}, {'task_name': 'different'}, {'template_id': 'ppt-outline'}]:
            with self.subTest(fields=fields), self.assertRaises(APIError):
                self.engine.start({'profile_id': 'smoke', 'acknowledge_cost': True, 'assume_network_isolation': True, **fields})
        custom_profile = next(p for p in self.engine.catalog['profiles'] if p['id'] == 'custom')
        custom_profile['profile']['model']['mode'] = 'replay'
        with self.assertRaises(APIError):
            self.start_custom()

    def test_custom_capture_failure_cannot_report_completed(self):
        engine = self.new_engine(FAKE_MODE='custom-capture-tampered')
        job = self.wait(self.start_custom(engine)['id'], engine)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['checks']['artifacts'], 'failed')
        self.assertIsNone(job['score'])

    def test_custom_capture_missing_is_not_execution_success(self):
        engine = self.new_engine(FAKE_MODE='custom-capture-missing')
        job = self.wait(self.start_custom(engine)['id'], engine)
        self.assertEqual(job['status'], 'failed')
        self.assertFalse(job['execution_completed'])

    def test_custom_empty_capture_is_completed_without_quality_score(self):
        engine = self.new_engine(FAKE_MODE='custom-capture-empty')
        job = self.wait(self.start_custom(engine)['id'], engine)
        self.assertEqual(job['status'], 'completed')
        self.assertIsNone(job['score'])
        self.assertFalse(any(a.get('kind') == 'custom-output' for a in job['artifacts']))
        self.assertIsNone(engine.state()['active_run_id'])
        self.assertTrue(engine.log(job['id'], 0)['complete'])
        with self.assertRaises(APIError):
            engine.cancel(job['id'])
        restarted = self.new_engine()
        self.assertEqual(restarted.get_job(job['id'])['status'], 'completed')
        self.assertEqual(self.wait(self.start_custom(restarted)['id'], restarted)['status'], 'completed')

    def test_binary_custom_artifact_download_is_exact_and_signed(self):
        job = self.wait(self.start_custom()['id'])
        artifact = next(a for a in job['artifacts'] if a.get('kind') == 'custom-output')
        name, body = self.engine.artifact(job['id'], artifact['id'])
        self.assertEqual(name, 'report.pptx')
        self.assertEqual(body, b'PK\x03\x04\x00\xff\x80binary-pptx-fixture')
        artifact['name'] = 'renamed.pptx'
        with self.assertRaises(APIError) as raised:
            self.engine.artifact(job['id'], artifact['id'])
        self.assertEqual(raised.exception.status, 403)

    def test_binary_custom_artifact_modified_after_registration_is_blocked(self):
        job = self.wait(self.start_custom()['id'])
        artifact = next(a for a in job['artifacts'] if a.get('kind') == 'custom-output')
        path = Path(job['result_path']).parent / artifact['relative_path']
        original = path.read_bytes()
        path.write_bytes(b'X' * len(original))
        with self.assertRaises(APIError) as raised:
            self.engine.artifact(job['id'], artifact['id'])
        self.assertEqual(raised.exception.status, 409)

    def test_custom_manifest_traversal_symlink_and_digest_are_rejected(self):
        job = self.wait(self.start_custom()['id'])
        result = json.loads(Path(job['result_path']).read_text())
        root = Path(job['result_path']).parent
        evidence = result['tasks'][0]['evaluation']['artifact']
        manifest_path = Path(evidence['path'])
        original = json.loads(manifest_path.read_text())
        for field, value in [('path', '../escape.pptx'), ('local_path', '/etc/passwd'), ('sha256', '0' * 64), ('size_bytes', -1)]:
            manifest = json.loads(json.dumps(original))
            manifest['files'][0][field] = value
            raw = json.dumps(manifest).encode()
            manifest_path.write_bytes(raw)
            evidence['sha256'] = hashlib.sha256(raw).hexdigest()
            with self.subTest(field=field), self.assertRaises((APIError, ValueError)):
                self.engine._captured_artifacts(result, root, job['id'], job['prompt_sha256'])
        raw = json.dumps(original).encode()
        manifest_path.write_bytes(raw)
        evidence['sha256'] = hashlib.sha256(raw).hexdigest()
        output = Path(original['files'][0]['local_path'])
        target = self.root / 'external.pptx'
        target.write_bytes(output.read_bytes())
        output.unlink()
        output.symlink_to(target)
        with self.assertRaises(APIError):
            self.engine._captured_artifacts(result, root, job['id'], job['prompt_sha256'])

    def test_success_requires_all_contracts_and_registers_tape(self):
        start = self.start()
        job = self.wait(start['id'])
        self.assertEqual(job['status'], 'succeeded')
        self.assertTrue(job['adapter_restored'])
        self.assertEqual(job['checks']['model'], 'succeeded')
        self.assertEqual(job['checks']['score'], 1)
        state = json.dumps(self.engine.state())
        for secret in ['do-not-show-profile', '/private/internal-tape', 'not-for-browser-secret-938127', 'never-expose']:
            self.assertNotIn(secret, state)
        self.assertEqual(len(job['tapes']), 1)
        self.assertFalse(job['tapes'][0]['ready'])
        names = [a['name'] for a in job['artifacts']]
        self.assertIn('report.xml', names)
        self.assertNotIn('model/tape.json', names)
        self.assertNotIn('credentials.txt', names)
        log = self.engine.log(job['id'], 0)
        self.assertNotIn('not-for-browser-secret-938127', log['text'])
        self.assertIn('[REDACTED]', log['text'])

    def test_imported_log_is_delivered_only_once(self):
        source = self.runs / 'imported'
        source.mkdir(parents=True)
        result = {'run_id': 'old', 'tasks': [], 'duration': 0}
        (source / 'run-result.json').write_text(json.dumps(result))
        job = self.engine.state()['runs'][0]
        first = self.engine.log(job['id'], 0)
        second = self.engine.log(job['id'], first['next_offset'])
        self.assertTrue(first['text'])
        self.assertEqual(second['text'], '')

    def test_exit_zero_without_result_is_not_success_and_blocks(self):
        engine = self.new_engine(FAKE_MODE='no-result')
        job = self.wait(self.start(engine)['id'], engine)
        self.assertEqual(job['exit_code'], 0)
        self.assertEqual(job['status'], 'needs_attention')
        with self.assertRaises(APIError) as raised:
            self.start(engine)
        self.assertEqual(raised.exception.status, 409)

    def test_cleanup_failure_blocks_next_run(self):
        engine = self.new_engine(FAKE_MODE='cleanup-failed')
        job = self.wait(self.start(engine)['id'], engine)
        self.assertEqual(job['status'], 'needs_attention')
        self.assertEqual(job['checks']['cleanup'], 'failed')
        with self.assertRaises(APIError):
            self.start(engine)

    def test_failed_score_has_failed_status_even_cli_zero(self):
        engine = self.new_engine(FAKE_MODE='bad-score')
        job = self.wait(self.start(engine)['id'], engine)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['score'], 0)

    def test_restore_failure_blocks_next_run(self):
        engine = self.new_engine(FAKE_HOOK_FAIL='restore')
        job = self.wait(self.start(engine)['id'], engine)
        self.assertEqual(job['status'], 'needs_attention')
        self.assertFalse(job['adapter_restored'])

    def test_prepare_failure_does_not_launch_native_cli(self):
        engine = self.new_engine(FAKE_HOOK_FAIL='prepare')
        job = self.wait(self.start(engine)['id'], engine)
        self.assertEqual(job['status'], 'failed')
        self.assertFalse((Path(job['output_dir']) / 'started').exists())
        self.assertTrue((engine.jobs_dir / job['id'] / 'hook-restore').exists())

    def test_concurrent_requests_start_only_one_native_cli(self):
        engine = self.new_engine(FAKE_MODE='wait')
        gate = threading.Barrier(8)
        def launch():
            gate.wait()
            try:
                return self.start(engine)['id']
            except APIError as exc:
                return exc.status
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: launch(), range(8)))
        self.assertEqual(results.count(409), 7)
        ident = next(v for v in results if isinstance(v, str))
        self.wait_ready(ident, engine)
        engine.cancel(ident)
        self.assertEqual(self.wait(ident, engine)['status'], 'canceled')

    def test_cross_process_flock_rejects_another_engine(self):
        # Two independent Engine instances cannot rely on one in-memory mutex.
        first = self.new_engine(FAKE_MODE='wait')
        second = self.new_engine(FAKE_MODE='wait')
        ident = self.start(first)['id']
        with self.assertRaises(APIError) as raised:
            self.start(second)
        self.assertEqual(raised.exception.status, 409)
        self.wait_ready(ident, first)
        first.cancel(ident)
        self.wait(ident, first)

    def test_cancel_signals_real_process_group_and_waits_for_cleanup(self):
        engine = self.new_engine(FAKE_MODE='wait')
        ident = self.start(engine)['id']
        self.wait_ready(ident, engine)
        canceled = engine.cancel(ident)
        self.assertEqual(canceled['status'], 'canceling')
        job = self.wait(ident, engine)
        self.assertEqual((Path(job['output_dir']) / 'received-sigint').read_text(), str(int(signal.SIGINT)))
        self.assertEqual(job['status'], 'canceled')
        self.assertEqual(job['checks']['cleanup'], 'succeeded')

    def test_restart_preserves_uncertainty_instead_of_retry(self):
        engine = self.new_engine(FAKE_MODE='wait')
        ident = self.start(engine)['id']
        self.wait_ready(ident, engine)
        restarted = self.new_engine()
        self.assertEqual(restarted.get_job(ident)['status'], 'needs_attention')
        with self.assertRaises(APIError):
            self.start(restarted)
        engine.cancel(ident)
        self.wait(ident, engine)

    def test_stale_engine_rechecks_persisted_cleanup_blocker(self):
        first = self.new_engine(FAKE_MODE='cleanup-failed')
        stale = self.new_engine()
        self.wait(self.start(first)['id'], first)
        with self.assertRaises(APIError) as raised:
            self.start(stale)
        self.assertEqual(raised.exception.status, 409)

    def test_shutdown_requests_native_sigint(self):
        engine = self.new_engine(FAKE_MODE='wait')
        ident = self.start(engine)['id']
        self.wait_ready(ident, engine)
        engine.shutdown(5)
        self.assertEqual(engine.get_job(ident)['status'], 'canceled')

    def test_paths_traversal_and_symlinks_are_rejected(self):
        ordinary = self.root / 'ordinary.txt'
        ordinary.write_text('safe')
        (self.root / 'link.txt').symlink_to(ordinary)
        for relative in ['../ordinary.txt', '/etc/passwd', 'link.txt', 'x/../ordinary.txt', './ordinary.txt']:
            with self.subTest(path=relative), self.assertRaises(APIError):
                checked_path(self.root, relative)

    def test_browser_cannot_override_cli_profile_or_network_flag(self):
        for payload in [
            {'profile_id': 'smoke', 'acknowledge_cost': True, 'command': 'rm -rf /'},
            {'profile_id': 'smoke', 'acknowledge_cost': True, 'assume_network_isolation': False},
            {'profile_id': 'smoke', 'acknowledge_cost': 'true', 'assume_network_isolation': True},
            {'profile_id': 'blocked', 'acknowledge_cost': True},
        ]:
            with self.subTest(payload=payload), self.assertRaises(APIError):
                self.engine.start(payload)

    def test_secret_redaction_nested_and_auth_headers(self):
        redactor = Redactor({'ARIES_TOKEN': 'env-secret-value'})
        value = redactor.object({'token': 'anything', 'message': 'env-secret-value Authorization: Bearer abcdef12345', 'nested': ['password=letmein']})
        encoded = json.dumps(value)
        self.assertNotIn('env-secret-value', encoded)
        self.assertNotIn('abcdef12345', encoded)
        self.assertNotIn('letmein', encoded)
        self.assertEqual(value['token'], '[REDACTED]')

    def test_historical_runs_are_imported_with_safe_artifacts(self):
        job = self.wait(self.start()['id'])
        original = Path(job['result_path'])
        copied = self.runs / 'old-smoke' / 'native-old'
        copied.mkdir(parents=True)
        (copied / 'run-result.json').write_bytes(original.read_bytes())
        self.engine.history_at = 0
        imported = [j for j in self.engine.state()['runs'] if j['source'] == 'imported']
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]['status'], 'succeeded')
        name, body = self.engine.artifact(imported[0]['id'], imported[0]['artifacts'][0]['id'])
        self.assertEqual(name, 'run-result.json')
        self.assertIn(b'native-fake', body)

    def test_history_metadata_is_allowlisted_and_native_evidence_wins(self):
        job = self.wait(self.start()['id'])
        result = json.loads(Path(job['result_path']).read_text())
        result['provider'] = 'native-provider'
        copied = self.runs / 'annotated-history'
        copied.mkdir()
        path = copied / 'run-result.json'
        original = json.dumps(result)
        path.write_text(original)
        self.engine.catalog['history_metadata'] = {'native-fake': {
            'provider': 'catalog-provider', 'workload': 'merge-ranges',
            'harness': 'JiuwenSwarm', 'mode': 'record',
            'status': 'failed', 'score': 0, 'checks': {'cleanup': 'failed'},
            'result_path': '/etc/passwd'}}
        self.engine.history_at = 0
        imported = [j for j in self.engine.state()['runs'] if j['source'] == 'imported'][0]
        self.assertEqual(imported['provider'], 'native-provider')
        self.assertEqual(imported['workload'], 'merge-ranges')
        self.assertEqual(imported['harness'], 'JiuwenSwarm')
        self.assertEqual(imported['mode'], 'record')
        self.assertEqual(imported['status'], 'succeeded')
        self.assertEqual(imported['checks']['cleanup'], 'succeeded')
        self.assertEqual(imported['score'], 1)
        self.assertNotIn('result_path', imported)
        self.assertEqual(path.read_text(), original)


class ReplayTests(EngineFixture):
    def recorded(self):
        return self.wait(self.start_custom(prompt='  精确保留\r\n提示词。\n', template_id='ppt-outline')['id'])

    def submit(self, source, engine=None, **fields):
        payload = {'acknowledge_cost': True, 'request_id': 'request-test-0000000001', **fields}
        return (engine or self.engine).replay(source['id'], payload)

    def test_offline_preview_has_no_lifecycle_effects_or_private_fields(self):
        source = self.recorded()
        before = set(self.engine.jobs_dir.iterdir())
        preview = self.engine.replay_options(source['id'])
        self.assertTrue(preview['ready'])
        self.assertEqual(preview['turns'], 3)
        self.assertEqual(preview['policy'], 'workload')
        self.assertEqual(preview['allowed_policies'], ['workload', 'strict'])
        self.assertEqual(preview['timing'], 'zero')
        self.assertEqual(preview['sandbox_template'], 'fixed-cloud-template')
        self.assertEqual(preview['harness_image'], 'registry/image@sha256:abc')
        self.assertEqual(set(self.engine.jobs_dir.iterdir()), before)
        self.assertIsNone(self.engine.active())
        public = json.dumps(preview)
        for private in (str(self.root), 'MODEL_CUSTOM_API_KEY', 'source-tape.private', 'model.invalid'):
            self.assertNotIn(private, public)

    def test_replay_preserves_inputs_and_creates_independent_result(self):
        source = self.recorded()
        source_bytes = {p: p.read_bytes() for p in (self.engine.jobs_dir / source['id']).iterdir() if p.is_file()}
        tape_path = Path(source['tapes'][0]['path'])
        tape = tape_path.read_bytes()
        self.engine.environment.update(MODEL_CUSTOM_API_KEY='do-not-pass', DEEPSEEK_API_KEY='do-not-pass-either')
        replay = self.wait(self.submit(source)['id'])
        self.assertEqual(replay['status'], 'completed')
        self.assertNotEqual(replay['id'], source['id'])
        self.assertEqual(replay['mode'], 'replay')
        self.assertEqual(replay['replay_timing'], 'zero')
        self.assertEqual(replay['replay_policy'], 'workload')
        self.assertEqual(replay['replay_source_run_id'], source['id'])
        self.assertIsNone(replay['score'])
        new_profile = json.loads((self.engine.jobs_dir / replay['id'] / 'profile.json').read_text())
        old_profile = json.loads((self.engine.jobs_dir / source['id'] / 'profile.json').read_text())
        for field in ('custom_prompt', 'harness', 'sandbox'):
            self.assertEqual(new_profile[field], old_profile[field])
        self.assertEqual(Path(new_profile['model']['tape_file']).read_bytes(), tape)
        self.assertEqual(Path(new_profile['versions_file']).read_bytes(), self.versions.read_bytes())
        self.assertNotEqual(new_profile['model']['tape_file'], str(tape_path))
        self.assertNotIn('base_url', new_profile['model'])
        self.assertNotIn('api_key_env', new_profile['model'])
        self.assertEqual(source_bytes, {p: p.read_bytes() for p in source_bytes})
        self.assertEqual(tape, tape_path.read_bytes())
        public = self.engine.public_job(replay)
        self.assertNotIn('replay_model_key_env', public)
        self.assertNotIn('replay_request_id', public)
        self.assertFalse(public['replay']['available'])
        # Artifact signatures and independent download registration still work.
        artifact = next(a for a in public['artifacts'] if a['name'] == 'report.pptx')
        self.assertTrue(self.engine.artifact(replay['id'], artifact['id'])[1].startswith(b'PK'))

    def test_duplicate_request_survives_restart_and_conflicting_payload_rejected(self):
        source = self.recorded()
        first = self.wait(self.submit(source, timing='recorded')['id'])
        restarted = self.new_engine()
        retry = self.submit(source, restarted, timing='recorded')
        self.assertEqual(retry['id'], first['id'])
        self.assertEqual(len(restarted.jobs), 2)
        with self.assertRaises(APIError) as error:
            self.submit(source, restarted, timing='zero')
        self.assertEqual(error.exception.status, 409)
        with self.assertRaises(APIError) as error:
            self.submit(source, restarted, timing='recorded', policy='strict')
        self.assertEqual(error.exception.status, 409)

    def test_explicit_strict_is_preserved_without_policy_fallback(self):
        source = self.recorded()
        preview = self.engine.replay_options(source['id'], 'strict')
        self.assertTrue(preview['ready'])
        self.assertEqual(preview['policy'], 'strict')
        replay = self.wait(self.submit(source, policy='strict')['id'])
        self.assertEqual(replay['replay_policy'], 'strict')
        native = json.loads((self.engine.jobs_dir / replay['id'] / 'profile.json').read_text())
        self.assertEqual(native['model']['replay_policy'], 'strict')
        self.engine.environment['FAKE_VALIDATE_POLICY'] = 'workload'
        self.assertFalse(self.engine.replay_options(source['id'], 'strict')['ready'])
        with self.assertRaises(APIError):
            self.submit(source, policy='strict', request_id='request-policy-mismatch-0001')
        with self.assertRaises(APIError):
            self.engine.replay_options(source['id'], 'auto')

    def test_concurrent_retries_start_exactly_one_replay(self):
        source = self.recorded()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.submit(source), range(2)))
        self.assertEqual(results[0]['id'], results[1]['id'])
        self.wait(results[0]['id'])
        self.assertEqual(len(self.engine.jobs), 2)

    def test_invalid_payloads_have_no_job_effects(self):
        source = self.recorded()
        for fields in ({'policy': 'auto'}, {'policy': []}, {'timing': 'workload'}, {'timing': []}, {'acknowledge_cost': False},
                       {'request_id': '../invalid'}, {'prompt': 'different'}, {'profile_id': 'custom'},
                       {'assume_network_isolation': True}, {'tape_file': '/tmp/other'}):
            with self.subTest(fields=fields), self.assertRaises(APIError):
                self.submit(source, **fields)
        self.assertEqual(len(self.engine.jobs), 1)

    def test_bad_source_tape_profile_or_prompt_rejected_without_start(self):
        source = self.recorded()
        tape = Path(source['tapes'][0]['path'])
        private = self.engine.jobs_dir / source['id'] / 'task.private.json'
        original_tape, original_private = tape.read_bytes(), private.read_bytes()
        for kind in ('tampered_tape', 'incomplete_tape', 'wrong_prompt', 'wrong_source_id'):
            with self.subTest(kind=kind):
                tape.write_bytes(original_tape)
                private.chmod(0o600)
                private.write_bytes(original_private)
                source['tapes'][0]['sha256'] = hashlib.sha256(original_tape).hexdigest()
                if kind == 'tampered_tape':
                    tape.write_text('{}')
                elif kind in {'incomplete_tape', 'wrong_source_id'}:
                    content = json.loads(original_tape)
                    content['complete' if kind == 'incomplete_tape' else 'source_run_id'] = False if kind == 'incomplete_tape' else 'wrong-native'
                    tape.write_text(json.dumps(content))
                    source['tapes'][0]['sha256'] = hashlib.sha256(tape.read_bytes()).hexdigest()
                else:
                    value = json.loads(original_private)
                    value['prompt'] = 'changed'
                    private.write_text(json.dumps(value))
                self.assertFalse(self.engine.replay_options(source['id'])['ready'])
                with self.assertRaises(APIError):
                    self.submit(source)
                self.assertEqual(len(self.engine.jobs), 1)
                self.assertEqual(len(list(self.engine.jobs_dir.iterdir())), 1)

    def test_nonterminal_failed_and_fixed_sources_blocked(self):
        source = self.recorded()
        for status in ('running', 'failed', 'needs_attention', 'canceled'):
            source['status'] = status
            self.assertFalse(self.engine.replay_options(source['id'])['ready'])
            with self.assertRaises(APIError):
                self.submit(source)
        source['status'] = 'completed'
        source['custom_prompt'] = False
        self.assertFalse(self.engine.replay_options(source['id'])['ready'])
        source['custom_prompt'] = True

    def test_copy_preflight_failure_removes_unstarted_directory(self):
        source = self.recorded()
        original = self.engine._validate_replay
        count = 0
        def validate(native):
            nonlocal count
            count += 1
            if count == 2:
                raise APIError(409, 'fixture changed after first validation')
            return original(native)
        self.engine._validate_replay = validate
        with self.assertRaises(APIError):
            self.submit(source)
        self.assertEqual(len(self.engine.jobs), 1)
        self.assertEqual(len(list(self.engine.jobs_dir.iterdir())), 1)
        self.assertFalse(self.engine._persisted_blocker())


class HTTPTests(EngineFixture):
    # HTTP contract tests share fixture setup, not the full engine test cases.
    def setUp(self):
        super().setUp()
        self.web = self.root / 'web'
        self.web.mkdir()
        (self.web / 'index.html').write_text('<html>console</html>')
        self.server = make_server(self.engine, self.web, 'https://console.example', port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        super().tearDown()

    def request(self, method, path, value=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        body = json.dumps(value) if value is not None else None
        supplied = {'Content-Type': 'application/json', 'X-Aries-Console': '1', 'Origin': 'https://console.example'}
        supplied.update(headers or {})
        connection.request(method, path, body, supplied)
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def test_http_state_and_unknown_routes(self):
        status, body = self.request('GET', '/api/state')
        self.assertEqual(status, 200)
        self.assertIn('profiles', json.loads(body))
        self.assertEqual(self.request('GET', '/api/not-real')[0], 404)
        self.assertEqual(self.request('GET', '/%2e%2e/catalog.json')[0], 400)
        self.assertEqual(self.request('GET', '/')[0], 200)

    def test_static_configmap_projection_symlinks_are_supported(self):
        projected = self.web / '..2026_10_28_123456'
        projected.mkdir()
        (projected / 'index.html').write_text('<html>projected console</html>')
        (projected / 'app.js').write_text('console.log("projected app")')
        (projected / 'style.css').write_text('body { color: black; }')
        (self.web / '..data').symlink_to(projected.name, target_is_directory=True)
        (self.web / 'index.html').unlink()
        for name in ['index.html', 'app.js', 'style.css']:
            (self.web / name).symlink_to('..data/' + name)
            status, body = self.request('GET', '/' + name)
            self.assertEqual(status, 200)
            self.assertEqual(body, (projected / name).read_bytes())
        self.assertEqual(self.request('GET', '/')[0], 200)

    def test_api_only_backend_serves_state_without_frontend_files(self):
        self.server.web_root = None
        self.assertEqual(self.request('GET', '/api/health')[0], 200)
        self.assertEqual(self.request('GET', '/api/state')[0], 200)
        self.assertEqual(self.request('GET', '/')[0], 404)
        self.assertEqual(self.request('GET', '/app.js')[0], 404)

    def test_static_symlink_escape_and_non_allowlisted_files_are_rejected(self):
        private = self.root / 'private.js'
        private.write_text('private-secret')
        (self.web / 'app.js').symlink_to(private)
        self.assertEqual(self.request('GET', '/app.js')[0], 403)
        (self.web / 'credentials.json').write_text('{"secret":"private"}')
        self.assertEqual(self.request('GET', '/credentials.json')[0], 404)
        self.assertEqual(self.request('GET', '/..data/app.js')[0], 404)

    def test_csrf_and_content_type_rejections_do_not_start_task(self):
        value = {'profile_id': 'smoke', 'acknowledge_cost': True, 'assume_network_isolation': True}
        for headers in [
            {'Origin': 'https://attacker.example'}, {'Origin': ''},
            {'X-Aries-Console': ''}, {'Content-Type': 'text/plain'}, {'Sec-Fetch-Site': 'cross-site'}]:
            with self.subTest(headers=headers):
                self.assertIn(self.request('POST', '/api/runs', value, headers)[0], (403, 415))
        self.assertFalse(self.engine.jobs)

    def test_http_launch_detail_log_and_artifact(self):
        status, body = self.request('POST', '/api/runs', {'profile_id': 'smoke', 'acknowledge_cost': True, 'assume_network_isolation': True})
        self.assertEqual(status, 202)
        ident = json.loads(body)['run']['id']
        self.wait(ident)
        status, body = self.request('GET', '/api/runs/' + ident)
        run = json.loads(body)['run']
        self.assertEqual(run['status'], 'succeeded')
        self.assertEqual(self.request('GET', '/api/runs/' + ident + '/log?offset=-1')[0], 400)
        self.assertEqual(self.request('GET', '/api/runs/' + ident + '/artifacts/not-registered')[0], 404)
        url = '/' + run['artifacts'][0]['url']
        self.assertEqual(self.request('GET', url)[0], 200)

    def test_http_replay_preview_launch_retry_detail_and_artifact(self):
        source = self.wait(self.start_custom()['id'])
        endpoint = '/api/runs/' + source['id'] + '/replay'
        status, body = self.request('GET', endpoint)
        self.assertEqual(status, 200)
        preview = json.loads(body)['replay']
        self.assertTrue(preview['ready'])
        self.assertEqual(preview['source_run_id'], source['id'])
        self.assertEqual(preview['policy'], 'workload')
        status, body = self.request('GET', endpoint + '?policy=strict')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['replay']['policy'], 'strict')
        self.assertEqual(len(self.engine.jobs), 1)
        payload = {'acknowledge_cost': True, 'request_id': 'http-replay-idempotency-0001', 'timing': 'recorded', 'policy': 'strict'}
        status, body = self.request('POST', endpoint, payload)
        self.assertEqual(status, 202, body)
        replay = json.loads(body)['run']
        self.assertEqual(replay['replay_source_run_id'], source['id'])
        self.assertEqual(replay['replay_timing'], 'recorded')
        self.assertEqual(replay['replay_policy'], 'strict')
        self.wait(replay['id'])
        status, body = self.request('POST', endpoint, payload)
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)['run']['id'], replay['id'])
        status, body = self.request('GET', '/api/runs/' + replay['id'])
        self.assertEqual(status, 200)
        detail = json.loads(body)['run']
        self.assertEqual(detail['status'], 'completed')
        self.assertEqual(detail['mode'], 'replay')
        artifact = next(a for a in detail['artifacts'] if a['name'] == 'report.pptx')
        status, downloaded = self.request('GET', '/' + artifact['url'])
        self.assertEqual(status, 200)
        self.assertTrue(downloaded.startswith(b'PK'))
        self.assertNotIn(str(self.root), body.decode())
        self.assertEqual(len(self.engine.jobs), 2)

    def test_http_replay_csrf_allowlist_and_routing_fail_before_start(self):
        source = self.wait(self.start_custom()['id'])
        endpoint = '/api/runs/' + source['id'] + '/replay'
        payload = {'acknowledge_cost': True, 'request_id': 'http-replay-idempotency-0002'}
        for headers in ({'Origin': 'https://attacker.example'}, {'Origin': ''}, {'X-Aries-Console': ''},
                        {'Content-Type': 'text/plain'}, {'Sec-Fetch-Site': 'cross-site'}):
            with self.subTest(headers=headers):
                self.assertIn(self.request('POST', endpoint, payload, headers)[0], (403, 415))
        for override in ({'prompt': 'different'}, {'profile_id': 'other'}, {'source_run_id': 'other'},
                         {'tape_file': '/tmp/private'}, {'timing': 'synthetic'}, {'policy': 'auto'}, {'request_id': ''}):
            with self.subTest(override=override):
                status, body = self.request('POST', endpoint, {**payload, **override})
                self.assertEqual(status, 400, body)
                self.assertIn('error', json.loads(body))
        for query in ('?policy=auto', '?policy=workload&policy=strict'):
            self.assertEqual(self.request('GET', endpoint + query)[0], 400)
        for method in ('GET', 'POST'):
            self.assertEqual(self.request(method, '/api/runs/not-found/replay', payload if method == 'POST' else None)[0], 404)
            self.assertEqual(self.request(method, endpoint + '/extra', payload if method == 'POST' else None)[0], 404)
        self.assertEqual(len(self.engine.jobs), 1)
        self.assertEqual(len(list(self.engine.jobs_dir.iterdir())), 1)

    def test_http_replay_validation_failure_has_safe_wrapper_and_no_effects(self):
        source = self.wait(self.start_custom()['id'])
        endpoint = '/api/runs/' + source['id'] + '/replay'
        self.engine.environment['FAKE_VALIDATE_FAIL'] = '1'
        status, body = self.request('GET', endpoint)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)['replay']['ready'])
        self.assertNotIn('private-prompt', body.decode())
        status, body = self.request('POST', endpoint, {'acknowledge_cost': True, 'request_id': 'http-replay-idempotency-0003'})
        self.assertEqual(status, 409)
        self.assertIn('error', json.loads(body))
        self.assertNotIn('private-path', body.decode())
        self.assertEqual(len(self.engine.jobs), 1)


if __name__ == '__main__':
    unittest.main()

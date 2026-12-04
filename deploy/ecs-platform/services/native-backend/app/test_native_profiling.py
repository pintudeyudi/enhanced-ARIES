"""Run only in an isolated ECS candidate copy; no cloud calls or real tasks."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

import native_jobs as native
import native_profiling as profiling
import server
import test_native_jobs as fixtures


class SelectionTests(unittest.TestCase):
    def test_default_off_and_explicit_off(self):
        self.assertEqual(profiling.selection(), {'enabled': False})
        self.assertEqual(profiling.selection({'enabled': False}), {'enabled': False})

    def test_enabled_defaults_and_subset(self):
        self.assertEqual(profiling.selection({'enabled': True})['tools'], list(profiling.TOOLS))
        self.assertEqual(profiling.selection({'enabled': True, 'tools': ['pidstat', 'perf']}),
                         {'enabled': True, 'tools': ['perf', 'pidstat']})

    def test_invalid_selection_rejected(self):
        for value in (True, [], 'true', {}, {'enabled': 1}, {'enabled': 'true'},
                      {'enabled': True, 'path': '/tmp/unsafe'},
                      {'enabled': False, 'tools': ['perf']}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                profiling.selection(value)

    def test_empty_unknown_duplicate_or_non_array_tools_rejected(self):
        for tools in ([], ['shell'], ['perf', 'perf'], [None], 'perf', {'perf': True}):
            with self.subTest(tools=tools), self.assertRaises(ValueError):
                profiling.selection({'enabled': True, 'tools': tools})

    def test_profile_config_retains_tool_choices_and_archive_token_reference(self):
        config = profiling.profile_config({'enabled': True, 'tools': ['perf', 'vmstat']})
        self.assertTrue(config['enabled'])
        self.assertTrue(config['external_harness'])
        self.assertEqual([x['name'] for x in config['tools']], ['perf', 'vmstat'])
        self.assertGreaterEqual(config['max_file_bytes'], 512 << 20)
        self.assertEqual(config['archive_token_env'], 'ARIES_PROFILING_ARCHIVE_TOKEN')

    def test_archive_upload_endpoint_matches_server_route(self):
        config = profiling.profile_config({'enabled': True, 'tools': ['perf']})
        # The controller posts the configured URL verbatim; only the download URL adds a path.
        request = Request(config['archive_url'], data=b'archive fixture', method='POST')
        self.assertEqual(request.type, 'http')
        self.assertEqual(request.host, '127.0.0.1:8090')
        self.assertEqual(request.selector, '/v1/archives')
        self.assertEqual(config['archive_public_url'], 'https://94.74.91.208:9527')


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.NativeTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.runner = self.f.runner
        self.candidate_source = self.f.root / 'profiling-source'
        self.adapter = self.candidate_source / 'adapters/agentsphere/agentsphere.py'
        self.adapter.parent.mkdir(parents=True)
        self.adapter.write_text('candidate adapter')
        self.candidate = self.f.root / 'aries-profiling'
        self.candidate.write_text('candidate binary')
        self.custom_candidate = self.f.root / 'aries-custom-profiling'
        self.custom_candidate.write_text('candidate custom binary')
        self.runner.cfg.update(profiling_source_root=str(self.candidate_source),
                               profiling_adapter_sha256='a' * 64,
                               profiling_binary=str(self.candidate), profiling_binary_sha256='b' * 64)
        self.f.provider.borrowed_native_template = Mock(return_value={
            **self.f.config['native_templates']['x86'], 'architecture': 'x86'})
        self.borrowed = self.f.root / 'aries-borrowed'
        self.borrowed.write_text('existing borrowed binary')
        source_profile = json.loads(self.f.profile.read_text())
        source_profile['profiling'] = {'enabled': True, 'tools': [{'name': 'sar'}]}
        self.f.profile.write_text(json.dumps(source_profile))
        self.addCleanup(patch.stopall)
        patch.object(native, 'sha', side_effect=self.mock_sha).start()
        self.archive = patch.object(native, 'archive_environment', return_value={
            'ARIES_PROFILING_ARCHIVE_TOKEN': 'fixture-private-token'}).start()
        patch.object(self.runner, '_borrowed_binary', return_value=self.borrowed).start()

    def mock_sha(self, path):
        path = Path(path)
        if path == self.adapter:
            return 'a' * 64
        if path == self.candidate:
            return 'b' * 64
        if path == self.custom_candidate:
            return 'c' * 64
        return self.f.mock_sha(path)

    def make_job(self, kind, enabled=False, borrowed=False, name='run'):
        job = {'id': name, 'kind': kind, 'architecture': 'x86', 'profiling': {'enabled': enabled}}
        if enabled:
            job['profiling']['tools'] = ['perf', 'pidstat']
        if borrowed:
            job.update(sandbox_mode='reused', sandbox_id='retained')
        if kind == 'custom':
            job.update(prompt='Generate five slides', acknowledge_real_model=True)
        if kind == 'custom_replay':
            job['source_job_id'] = 'recorded'
        return job

    def recorded(self):
        directory = self.runner.private / 'recorded'
        directory.mkdir()
        p, _, _, _, _ = self.runner._profile(self.make_job('custom', name='recorded'), directory)
        # The old recording was profiled; replay must use the new request's choice.
        p['profiling'] = {'enabled': True, 'tools': [{'name': 'sar'}]}
        native.atomic(directory / 'profile.private.json', p)
        tape = directory / 'tape.json'
        tape.write_text('{}')
        index = {'eligible': True, 'source_kind': 'custom', 'native_run_id': 'source-run',
                 'tape_file': str(tape), 'tape_sha256': native.TAPE_SHA,
                 'profile_sha256': native.BINARY_SHA, 'versions_sha256': native.BINARY_SHA,
                 'prompt_sha256': p['custom_prompt']['sha256']}
        native.atomic(directory / 'replay-index.private.json', index)
        return patch.object(self.runner, '_validate', return_value={
            'source_run_id': 'source-run', 'prompt_sha256': index['prompt_sha256']})

    def run_profile(self, job):
        directory = self.f.directory / job['id']
        directory.mkdir()
        return self.runner._profile(job, directory)

    def test_off_uses_original_binary_and_removes_inherited_profile(self):
        for kind in ('ppt_replay', 'custom'):
            for borrowed in (False, True):
                with self.subTest(kind=kind, borrowed=borrowed):
                    p, binary, _, env, _ = self.run_profile(self.make_job(kind, borrowed=borrowed, name=f'{kind}-{borrowed}'))
                    self.assertNotIn('profiling', p)
                    expected = self.borrowed if borrowed else self.f.source / 'bin/aries' if kind == 'ppt_replay' else self.f.custom
                    self.assertEqual(binary, expected)
                    self.assertNotIn('ARIES_PROFILING_ARCHIVE_TOKEN', env)
        self.archive.assert_not_called()

    def test_custom_replay_off_does_not_inherit_recording_profiling(self):
        with self.recorded() as validate:
            p, binary, _, env, _ = self.run_profile(self.make_job('custom_replay'))
        self.assertNotIn('profiling', p)
        self.assertEqual(binary, self.f.custom)
        self.assertEqual(validate.call_args.args[0], self.f.custom)
        self.assertEqual(env, {})

    def test_new_and_reused_ppt_paths_select_independent_profiling_binary(self):
        for borrowed in (False, True):
            with self.subTest(borrowed=borrowed):
                job = self.make_job('ppt_replay', True, borrowed, name=f'ppt-{borrowed}')
                p, binary, _, env, _ = self.run_profile(job)
                self.assertEqual(binary, self.candidate)
                self.assertEqual([x['name'] for x in p['profiling']['tools']], ['perf', 'pidstat'])
                self.assertEqual(p['profiling']['archive_url'], 'http://127.0.0.1:8090/v1/archives')
                self.assertNotIn('fixture-private-token', json.dumps(p))
                self.assertEqual(env['ARIES_PROFILING_ARCHIVE_TOKEN'], 'fixture-private-token')
                self.assertEqual(self.runner._paths(job)['source'], self.candidate_source)
                self.assertEqual(self.runner._paths(job)['adapter'], self.adapter)

    def test_non_ppt_profiling_binary_is_explicitly_rejected(self):
        for kind in ('custom', 'custom_replay'):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'profiling_only_supported_for_ppt_replay'):
                self.runner.profiling_binary({'kind': kind})
        self.archive.assert_not_called()

    def test_candidate_hash_mismatch_rejected(self):
        self.runner.cfg['profiling_binary_sha256'] = 'd' * 64
        with self.assertRaisesRegex(ValueError, 'profiling_runtime_hash_mismatch'):
            self.runner.profiling_binary({'kind': 'ppt_replay'})


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.provider = fixtures.Provider()
        self.native = Mock()
        self.native.capabilities.return_value = {kind: {'available': True, 'reusable': True} for kind in native.KINDS}
        self.engine = server.Engine(self.provider, self.temp.name, native=self.native)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.engine.residents.close)

    def body(self, **extra):
        return {'kind': 'ppt_replay', 'architecture': 'x86', 'request_id': 'fixture-request', **extra}

    def test_invalid_profiling_is_400_before_task_creation(self):
        for value in ({'enabled': True, 'tools': []}, {'enabled': True, 'tools': ['unknown']}, {'enabled': 'true'}):
            with self.subTest(value=value), self.assertRaises(server.GrayError) as failure:
                self.engine.start(self.body(profiling=value))
            self.assertEqual(failure.exception.status, 400)
        self.assertEqual(self.engine.jobs, {})
        self.native.profiling_binary.assert_not_called()

    def test_non_ppt_profiling_rejected_before_binary_or_task_creation(self):
        for kind in ('resources', 'custom', 'custom_replay'):
            with self.subTest(kind=kind), self.assertRaises(server.GrayError) as failure:
                self.engine.start(self.body(kind=kind, profiling={'enabled': True}))
            self.assertEqual(failure.exception.status, 400)
            self.assertEqual(failure.exception.code, 'profiling_only_supported_for_ppt_replay')
        self.assertEqual(self.engine.jobs, {})
        self.native.profiling_binary.assert_not_called()

    def test_missing_ppt_candidate_returns_409_without_creating_task(self):
        self.native.profiling_binary.side_effect = ValueError('profiling_capable_controller_not_ready')
        with self.assertRaises(server.GrayError) as failure:
            self.engine.start(self.body(profiling={'enabled': True}))
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, 'profiling_capable_controller_not_ready')
        self.assertEqual(self.engine.jobs, {})

    def test_default_off_persists_and_does_not_probe_candidate(self):
        with patch.object(server.threading.Thread, 'start'):
            job = self.engine.start(self.body())
        self.assertEqual(job['profiling'], {'enabled': False})
        self.native.profiling_binary.assert_not_called()

    def test_selected_tools_persist_and_idempotent_retry_returns_same_job(self):
        body = self.body(profiling={'enabled': True, 'tools': ['pidstat', 'perf']})
        with patch.object(server.threading.Thread, 'start'):
            first = self.engine.start(body)
            again = self.engine.start(body)
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(first['profiling'], {'enabled': True, 'tools': ['perf', 'pidstat']})
        self.native.profiling_binary.assert_called_once_with({'kind': 'ppt_replay'}, verify=False)
        with self.assertRaises(server.GrayError) as failure:
            self.engine.start(self.body(profiling={'enabled': False}))
        self.assertEqual(failure.exception.code, 'request_id_reused_with_different_payload')


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.requested = {'enabled': True, 'tools': ['perf', 'pidstat']}

    def index(self, name='guest', status='completed', captures=None, attempt=1):
        directory = self.root / name / 'command-profile'
        artifact_root = directory if attempt == 1 else directory / f'stop-attempt-{attempt}'
        path = artifact_root / 'profile-index.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'status': status, 'tools': captures if captures is not None else [
            {'name': 'perf', 'status': 'completed'}, {'name': 'pidstat', 'status': 'completed'}]}))
        manifest = directory / ('export-manifest.json' if attempt == 1 else f'export-manifest-{attempt}.json')
        manifest.write_text(json.dumps({'schema_version': 1, 'collector_stopped': True,
                                      'artifact_root': '.' if attempt == 1 else f'stop-attempt-{attempt}',
                                      'files': [{'path': path.name, 'bytes': path.stat().st_size, 'status': 'exported'}]}))
        return path

    def receipt(self, **overrides):
        value = {'status': 'uploaded', 'url': 'https://94.74.91.208:9527/v1/archives/test-archive/download',
                 'sha256': 'a' * 64, 'bytes': 3 << 30, 'name': 'profiling.tar.gz', **overrides}
        (self.root / 'profiling-archive.json').write_text(json.dumps(value))

    def test_disabled_and_no_artifacts(self):
        self.assertEqual(profiling.public_receipt(self.root, {'enabled': False}), {'enabled': False, 'status': 'disabled'})
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'no_artifacts')
        self.assertEqual(result['tools'], self.requested['tools'])
        self.assertEqual(result['tool_statuses']['perf'], {'status': 'not_observed', 'captures': 0})
        self.assertNotIn('download_url', result)

    def test_index_without_archive_is_archive_failed(self):
        self.index()
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'archive_failed')
        self.assertNotIn('download_url', result)

    def test_successful_archive_uses_existing_link_without_reading_large_artifacts(self):
        self.index()
        self.receipt()
        raw = self.root / 'guest/command-profile/perf.data'
        with raw.open('wb') as stream:
            stream.truncate(3 << 30)
        manifest = raw.parent / 'export-manifest.json'
        value = json.loads(manifest.read_text())
        value['files'].append({'path': raw.name, 'bytes': 3 << 30, 'status': 'exported'})
        manifest.write_text(json.dumps(value))
        original = Path.open
        def no_large_read(path, *args, **kwargs):
            self.assertNotEqual(path, raw, 'public receipt must not read or copy profiling bytes')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('do not read binary bytes')), patch.object(Path, 'open', no_large_read):
            result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'archived')
        self.assertEqual(result['download_url'], '/v1/archives/test-archive/download')
        self.assertEqual(result['bytes'], 3 << 30)
        self.assertEqual(result['sha256'], 'a' * 64)

    def test_incomplete_export_stays_downloadable_but_is_partial(self):
        self.index()
        self.receipt()
        manifest = self.root / 'guest/command-profile/export-manifest.json'
        original = json.loads(manifest.read_text())
        variants = (
            {**original, 'collector_stopped': False},
            {**original, 'files': []},
            {**original, 'files': [{'path': 'perf.data', 'bytes': 123, 'status': 'failed'}]},
            {**original, 'files': [{'path': 'missing.data', 'bytes': 123, 'status': 'exported'}]},
            {**original, 'files': [{**original['files'][0], 'bytes': 999}]},
        )
        for value in variants:
            with self.subTest(value=value):
                manifest.write_text(json.dumps(value))
                result = profiling.public_receipt(self.root, self.requested)
                self.assertEqual(result['status'], 'partial')
                self.assertIn('download_url', result)
        manifest.write_text('invalid JSON')
        self.assertEqual(profiling.public_receipt(self.root, self.requested)['status'], 'partial')
        manifest.unlink()
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'partial')
        self.assertIn('download_url', result)

    def test_latest_export_retry_is_authoritative_in_each_domain(self):
        self.index('guest', status='partial')
        self.index('guest', attempt=2)
        self.index('harness')
        self.receipt()
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'archived')
        self.assertEqual(result['tool_statuses']['perf']['captures'], 2)
        latest = self.root / 'guest/command-profile/export-manifest-2.json'
        value = json.loads(latest.read_text())
        value['collector_stopped'] = False
        latest.write_text(json.dumps(value))
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'partial')
        self.assertIn('download_url', result)

    def test_partial_in_one_domain_is_not_hidden_by_other_domain(self):
        self.index('guest')
        self.index('harness', status='partial', captures=[{'name': 'perf', 'status': 'blocked'}])
        self.receipt()
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['tool_statuses']['perf'], {'status': 'partial', 'captures': 2})
        self.assertIn('download_url', result)

    def test_missing_selected_capture_is_partial(self):
        self.index(captures=[{'name': 'perf', 'status': 'completed'}])
        self.receipt()
        result = profiling.public_receipt(self.root, self.requested)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['tool_statuses']['pidstat']['status'], 'not_observed')

    def test_untrusted_or_failed_archive_is_not_downloadable(self):
        self.index()
        for overrides in ({'status': 'failed'}, {'url': 'https://evil.example/v1/archives/ok/download'},
                          {'url': 'http://94.74.91.208:9527/v1/archives/ok/download'},
                          {'url': 'https://user:password@94.74.91.208:9527/v1/archives/ok/download'},
                          {'url': 'https://94.74.91.208:9527/v1/archives/ok/download?token=private'},
                          {'url': 'https://94.74.91.208:9527/v1/archives/ok/download#private'},
                          {'url': 'https://94.74.91.208:9527/v1/archives/../download'},
                          {'sha256': 'invalid'}):
            with self.subTest(overrides=overrides):
                self.receipt(**overrides)
                result = profiling.public_receipt(self.root, self.requested)
                self.assertEqual(result['status'], 'archive_failed')
                self.assertNotIn('download_url', result)
                self.assertNotIn('password', json.dumps(result))
                self.assertNotIn('token=private', json.dumps(result))

    def test_corrupt_archive_and_symlink_receipts_are_not_downloadable(self):
        self.index()
        path = self.root / 'profiling-archive.json'
        path.write_text('invalid JSON')
        self.assertEqual(profiling.public_receipt(self.root, self.requested)['status'], 'archive_failed')
        self.receipt()
        path.rename(self.root / 'original.json')
        path.symlink_to(self.root / 'original.json')
        self.assertNotIn('download_url', profiling.public_receipt(self.root, self.requested))


if __name__ == '__main__':
    unittest.main()

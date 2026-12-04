import json
import itertools
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock
import native_jobs as native
import native_gray_adapter as wrapper
import native_reconciliation as reconciliation
import sys
import types


class Provider:
    def __init__(self):
        self.requests = []
    def redact(self, value):
        return str(value).replace('secret-test-value', '[REDACTED]')
    def _template_gate(self, value):
        self.requests.append(value)
        return value
    def _request(self, *args, **kwargs):
        self.requests.append(args)
        return 404, None
    def borrowed_native_connection(self,sid,owner):
        return {'sandboxID':sid,'envdVersion':'0.5.0','envdAccessToken':'private-envd','trafficAccessToken':'private-traffic'}
    def borrowed_native_template(self,sid,owner):
        return {'template_id':'template','build_id':'build','image':'image@sha256:test','cpu_count':4,'memory_mb':8192,'architecture':'x86'}


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        (self.source / 'bin').mkdir(parents=True)
        (self.source / 'adapters/agentsphere').mkdir(parents=True)
        (self.source / 'bin/aries').write_text('test')
        (self.source / 'adapters/agentsphere/agentsphere.py').write_text('test')
        self.custom = self.root / 'aries-custom'; self.custom.write_text('test')
        self.python = self.root / 'python'; self.python.write_text('test')
        self.tape = self.root / 'tape.json'; self.tape.write_text('{}')
        self.versions = self.root / 'versions.json'; self.versions.write_text('{}')
        self.profile = self.root / 'profile.json'
        self.profile.write_text(json.dumps({'workload': 'llm-development-pptx-v1', 'placement': 'external', 'model': {'mode': 'replay', 'base_url': 'https://api.deepseek.com', 'api_key_env': 'DEEPSEEK_API_KEY', 'tape_file': str(self.tape)}, 'harness': {'backend': 'kubernetes', 'kubernetes': {'namespace': 'old'}, 'jiuwen_image': native.HARNESS_IMAGE}, 'sandbox': {'adapter_url': 'http://old'}, 'versions_file': str(self.versions)}))
        self.envfile = self.root / 'model.env'; self.envfile.write_text('DEEPSEEK_API_KEY="secret-test-value"\nHUAWEI_AGENTSPHERE_API_URL=https://production.invalid\n'); self.envfile.chmod(0o600)
        template = {'template_id': 'template', 'build_id': 'build', 'image': 'image@sha256:test', 'cpu_count': 4, 'memory_mb': 8192}
        self.config = {'api_url': native.GRAY, 'api_key': 'test-provider-key', 'gateway_url': 'https://default.gateway', 'native_templates': {'x86': template, 'arm': dict(template)}, 'native': {'source_root': str(self.source), 'binary': str(self.source / 'bin/aries'), 'custom_binary': str(self.custom), 'python': str(self.python), 'ppt_profile': str(self.profile), 'model_env_file': str(self.envfile)}}
        self.configfile = self.root / 'config.json'; self.configfile.write_text(json.dumps(self.config));self.configfile.chmod(0o600)
        self.provider = Provider()
        self.runner = native.NativeRunner(self.provider, self.root / 'state', self.configfile)
        self.directory = self.runner.private / 'testjob'; self.directory.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def mock_sha(self, path):
        p = Path(path)
        if p.name == 'agentsphere.py':return native.ADAPTER_SHA
        if p.name == 'tape.json':return native.TAPE_SHA
        if p == self.custom:return native.CUSTOM_SHA
        return native.BINARY_SHA

    def test_adapter_import_pins_frozen_server_before_console_directory(self):
        adapter = self.source / 'adapters/agentsphere/agentsphere.py'
        e2b = self.source / 'adapters/e2b'; e2b.mkdir()
        (e2b / 'server.py').write_text('class Adapter: pass\n')
        adapter.write_text('import sys\nfrom pathlib import Path\nsys.path.insert(1, str(Path(__file__).resolve().parents[1] / "e2b"))\nfrom server import Adapter\n')
        app = self.root / 'app';app.mkdir()
        (app / 'server.py').write_text('raise RuntimeError("console server must never be imported")\n')
        with patch.object(sys, 'path', [str(app)] + list(sys.path)), patch.dict(sys.modules):
            sys.modules.pop('server', None)
            loaded = wrapper.load_frozen_adapter(adapter)
            self.assertEqual(loaded.Adapter.__module__, 'server')
            self.assertEqual(Path(sys.modules['server'].__file__).resolve(), (e2b / 'server.py').resolve())

    def test_adapter_rejects_previously_bound_wrong_server(self):
        e2b = self.source / 'adapters/e2b';e2b.mkdir()
        (e2b / 'server.py').write_text('class Adapter: pass\n')
        fake = types.ModuleType('server');fake.__file__ = '/unexpected/server.py'
        with patch.dict(sys.modules, {'server': fake}):
            with self.assertRaises(RuntimeError):
                wrapper.load_frozen_adapter(self.source / 'adapters/agentsphere/agentsphere.py')

    def test_model_env_only_passes_allowed_model_keys(self):
        self.assertEqual(native.read_model_env(self.envfile), {'DEEPSEEK_API_KEY': 'secret-test-value'})
        self.envfile.chmod(0o644)
        with self.assertRaises(ValueError):native.read_model_env(self.envfile)

    def test_production_config_rejected(self):
        self.config['api_url'] = 'https://agentsandbox.cn-southwest-2.myhuaweicloud.com'
        self.configfile.write_text(json.dumps(self.config))
        with self.assertRaises(ValueError):native.NativeRunner(self.provider, self.root / 'bad', self.configfile)

    def test_capability_contract_and_blocker(self):
        self.assertTrue(self.runner.capabilities()['ppt_replay']['available'])
        self.assertTrue(self.runner.capabilities()['custom']['available'])
        native.atomic(self.directory / 'state.json', {'status': 'needs_attention'})
        cap = self.runner.capabilities()
        self.assertFalse(cap['ppt_replay']['available'])
        self.assertEqual(cap['ppt_replay']['blocked_jobs'], ['testjob'])

    def test_fixed_ppt_profile_strips_upstream_credentials_and_k8s(self):
        with patch.object(native, 'sha', side_effect=self.mock_sha):
            p, binary, template, env, validation = self.runner._profile({'id': 'fixed', 'kind': 'ppt_replay', 'architecture': 'arm'}, self.directory)
        self.assertEqual(p['model']['timing'], 'zero')
        self.assertNotIn('base_url', p['model'])
        self.assertNotIn('api_key_env', p['model'])
        self.assertEqual(env, {})
        self.assertNotIn('kubernetes', p['harness'])
        self.assertNotIn('backend', p['harness'])
        self.assertEqual(p['sandbox']['adapter_url'], 'http://127.0.0.1:38983')
        self.assertEqual(p['execution']['attempts'], 1)
        self.assertEqual(p['sandbox_backend'], 'huawei-agentsphere')

    def test_custom_requires_explicit_model_ack_and_binds_prompt(self):
        job = {'id': 'record', 'kind': 'custom', 'architecture': 'x86', 'prompt': 'Make five slides'}
        with patch.object(native, 'sha', side_effect=self.mock_sha):
            with self.assertRaises(ValueError):self.runner._profile(job, self.directory)
            job['acknowledge_real_model'] = True
            p, _, _, env, _ = self.runner._profile(job, self.directory)
        self.assertEqual(p['model']['mode'], 'record')
        self.assertNotIn('tape_file', p['model'])
        self.assertEqual(p['workload'], 'custom-prompt-v1')
        self.assertEqual(p['custom_prompt']['sha256'], native.hashlib.sha256(job['prompt'].encode()).hexdigest())
        self.assertEqual(set(env), {'DEEPSEEK_API_KEY'})
        self.assertFalse(p['sandbox']['assume_network_isolation'])

    def test_custom_replay_rejects_ineligible_source_before_start(self):
        src = self.runner.private / 'recorded';src.mkdir()
        native.atomic(src / 'replay-index.private.json', {'eligible': False, 'source_kind': 'custom'})
        with patch.object(native, 'sha', side_effect=self.mock_sha):
            with self.assertRaises(ValueError):self.runner._profile({'id': 'replay', 'kind': 'custom_replay', 'architecture': 'arm', 'source_job_id': 'recorded'}, self.directory)
        self.assertEqual(self.provider.requests, [])

    def test_borrowed_requires_new_protocol_binary_with_exact_hash(self):
        with self.assertRaises(ValueError):self.runner._borrowed_binary('ppt_replay')
        binary=self.root/'aries-borrowed';binary.write_bytes(b'explicit task lease client')
        self.runner.cfg.update(borrowed_binary=str(binary),borrowed_binary_sha256=native.sha(binary))
        self.assertEqual(self.runner._borrowed_binary('ppt_replay'),binary)
        binary.write_bytes(b'changed')
        with self.assertRaises(ValueError):self.runner._borrowed_binary('ppt_replay')

    def test_all_native_profiles_select_the_pinned_lease_binary(self):
        borrowed_binary=self.root/'borrowed-client';borrowed_binary.write_bytes(b'client')
        with patch.object(native,'sha',side_effect=self.mock_sha),patch.object(self.runner,'_borrowed_binary',return_value=borrowed_binary) as select:
            for kind in ('ppt_replay','custom'):
                job={'id':'borrowed-'+kind,'kind':kind,'architecture':'x86','sandbox_mode':'reused','sandbox_id':'owned-test'}
                if kind=='custom':job.update(prompt='make five slides',acknowledge_real_model=True)
                folder=self.directory/kind;folder.mkdir()
                _,binary,_,_,_=self.runner._profile(job,folder)
                self.assertEqual(binary,borrowed_binary)
                select.assert_called_with(kind)
            source=self.runner.private/'recorded';source.mkdir()
            p,_,_,_,_=self.runner._profile({'id':'recorded','kind':'custom','architecture':'x86','prompt':'make five slides','acknowledge_real_model':True},source)
            native.atomic(source/'profile.private.json',p)
            tape=source/'tape.json';tape.write_text('{}')
            index={'eligible':True,'source_kind':'custom','native_run_id':'native-source','tape_file':str(tape),
                   'tape_sha256':native.TAPE_SHA,'profile_sha256':native.BINARY_SHA,'versions_sha256':native.BINARY_SHA,
                   'prompt_sha256':p['custom_prompt']['sha256']}
            native.atomic(source/'replay-index.private.json',index)
            with patch.object(self.runner,'_validate',return_value={'source_run_id':'native-source','prompt_sha256':index['prompt_sha256']}) as validate:
                _,binary,_,_,_=self.runner._profile({'id':'borrowed-replay','kind':'custom_replay','architecture':'x86','sandbox_mode':'reused','sandbox_id':'owned-test','source_job_id':'recorded'},self.directory)
                self.assertEqual(binary,borrowed_binary)
                select.assert_called_with('custom_replay')
                self.assertEqual(validate.call_args.args[0],borrowed_binary)

    def run_with_counter(self,counter,borrowed=True,projection=None,force_controller=False,job_id='native-test'):
        job={'id':job_id,'kind':'ppt_replay','architecture':'x86'}
        if borrowed:job.update(sandbox_mode='reused',sandbox_id='retained')
        directory=self.runner.private/job['id']
        profile={'sandbox':{'template':'template:build'},'model':{'mode':'replay','timing':'zero'}}
        template=self.config['native_templates']['x86']
        spawned=[]
        class Process:
            pid=12345
            def __init__(self,exit_code,is_adapter=False):self.exit_code=exit_code;self.is_adapter=is_adapter
            def poll(self):return self.exit_code
            @property
            def returncode(self):return self.exit_code
        def popen(argv,**kwargs):
            spawned.append(argv)
            if 'native_gray_adapter.py' in str(argv[1]):
                native.atomic(directory/'adapter-count.json',counter)
                return Process(None,is_adapter=True)
            runs=directory/'runs'/'native-run';runs.mkdir(parents=True)
            (runs/'run-result.json').write_text('{}')
            return Process(0)
        def terminate(process,*args):
            if process:process.exit_code=0
            return bool(process and force_controller and not process.is_adapter)
        project=projection if projection is not None else {'native_cleanup_confirmed':True,'execution_completed':True,'artifacts':[],'cases':[]}
        checks=[{'name':'host_processes','status':'passed'}, {'name':'host_containers','status':'passed'}, {'name':'shared_ports','status':'passed'}]
        with patch.object(self.runner,'_profile',return_value=(profile,self.source/'bin/aries',template,{},None)), patch.object(native,'GLOBAL_LOCK',str(self.root/'native.lock')), patch.object(reconciliation,'inspect_host',return_value=checks) as guard, patch.object(native.subprocess,'Popen',side_effect=popen), patch.object(self.runner,'_health',return_value=True), patch.object(self.runner,'_terminate',side_effect=terminate), patch.object(self.runner,'_project',return_value=project), patch.object(native.time,'monotonic',side_effect=itertools.count(step=100)):
            result=self.runner.run(job,self.root/('public-'+job_id),lambda e:None,threading.Event())
        guard.assert_called_once_with(job['id'], [])
        self.assertEqual(result['host_admission']['status'], 'passed')
        self.assertEqual(result['host_admission']['checks'], checks)
        return result,spawned

    def test_live_host_guard_blocks_before_start_without_creating_cleanup_lock(self):
        profile={'sandbox':{'template':'template:build'},'model':{'mode':'replay','timing':'zero'}}
        template=self.config['native_templates']['x86']
        history=self.runner.private/'historical-job'
        history.mkdir()
        native.atomic(history/'state.json', {'status':'reconciled',
                      'reconciliation':{'status':'resolved','admission_resolved':True}})
        original_history=(history/'state.json').read_bytes()
        codes=('reconciliation_process_present', 'reconciliation_container_present',
               'reconciliation_shared_port_busy', 'reconciliation_process_scan_unconfirmed')
        lock_path=self.root/'native.lock'
        for borrowed in (False, True):
            for index, code in enumerate(codes):
                job={'id':f'guard-{borrowed}-{index}', 'kind':'ppt_replay', 'architecture':'x86'}
                if borrowed:
                    job.update(sandbox_mode='reused', sandbox_id='retained')
                def refuse(job_id, run_ids):
                    self.assertEqual(job_id, job['id'])
                    self.assertEqual(run_ids, [])
                    # The guard must run under the same lock used by the CLI.
                    with lock_path.open('a+') as other:
                        with self.assertRaises(BlockingIOError):
                            native.fcntl.flock(other, native.fcntl.LOCK_EX | native.fcntl.LOCK_NB)
                    raise reconciliation.Refused(code)
                with self.subTest(borrowed=borrowed, code=code), \
                     patch.object(self.runner, '_profile', return_value=(profile,self.source/'bin/aries',template,{},None)), \
                     patch.object(native, 'GLOBAL_LOCK', str(lock_path)), \
                     patch.object(reconciliation, 'inspect_host', side_effect=refuse) as guard, \
                     patch.object(native.subprocess, 'Popen') as spawn, \
                     patch.object(self.provider, 'borrowed_native_connection') as connect, \
                     patch.object(self.provider, '_request') as cloud:
                    result=self.runner.run(job,self.root/job['id'],lambda e:None,threading.Event())
                    guard.assert_called_once_with(job['id'], [])
                    spawn.assert_not_called()
                    connect.assert_not_called()
                    cloud.assert_not_called()
                    self.assertEqual(result['status'], 'failed')
                    self.assertEqual(result['host_admission']['code'], code)
                    self.assertTrue(result['cleanup_confirmed'])
                    self.assertTrue(result['native_cleanup_confirmed'])
                    self.assertTrue(result['adapter_stopped'])
                    self.assertEqual(result['cleanup'], [])
                    self.assertEqual(self.runner._blocked_jobs(), [])
                    self.assertEqual((history/'state.json').read_bytes(), original_history)
                    self.assertFalse((self.runner.private/job['id']/'adapter-count.json').exists())
                    self.assertTrue(result['execution_stopped'])
                    if borrowed:
                        self.assertTrue(result['safe_to_reuse'])

    def test_native_success_retains_task_and_only_reconciles_evaluation(self):
        release={'lease_released':True,'scope':'borrowed_task','retained':True,'absence_confirmed':False,'execution_stopped':True,'processes_clear':True,'run_id':'run','task_id':'task','purpose':'task'}
        counter={'identity':{'template_id':'template','build_id':'build'},'attempts':[{'sandbox_id':'evaluation'}],
                 'borrowed':{'sandbox_id':'retained','handle':'task-handle','run_id':'run','task_id':'task','status':'released','release':release}}
        result,spawned=self.run_with_counter(counter)
        self.assertEqual(result['status'],'completed')
        self.assertTrue(result['safe_to_reuse']);self.assertTrue(result['retained'])
        self.assertEqual(result['cleanup'],[{'sandbox_id':'evaluation','absence_confirmed':True}])
        self.assertFalse(any(len(x)>1 and x[1]=='/sandboxes/retained' for x in self.provider.requests if isinstance(x,tuple)))
        self.assertIn('--borrowed-connection-file',spawned[0])
        self.assertNotIn('private-envd',json.dumps(result))
        self.assertEqual(result['workspace_policy'],'benchmark_managed_workdir_reset')

    def test_borrowed_id_in_created_counter_is_never_deleted(self):
        counter={'identity':{'template_id':'template','build_id':'build'},'attempts':[{'sandbox_id':'retained'}],
                 'borrowed':{'sandbox_id':'retained','handle':'task-handle','status':'active'}}
        result,_=self.run_with_counter(counter)
        self.assertEqual(result['status'],'needs_attention')
        self.assertFalse(result['safe_to_reuse'])
        self.assertTrue(result['cleanup'][0]['retained'])
        self.assertFalse(any(len(x)>1 and x[1]=='/sandboxes/retained' for x in self.provider.requests if isinstance(x,tuple)))

    def test_unreleased_native_lease_never_unlocks_even_with_no_created_boxes(self):
        result,_=self.run_with_counter({'attempts':[],'borrowed':{'sandbox_id':'retained','handle':'task-handle','status':'active'}})
        self.assertFalse(result['safe_to_reuse']);self.assertFalse(result['execution_stopped'])
        self.assertEqual(result['status'],'needs_attention')

    def test_preflight_failure_does_not_call_cloud(self):
        result = self.runner.run({'id': 'newjob', 'kind': 'invalid', 'architecture': 'x86'}, self.root / 'public', lambda event: None, threading.Event())
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['cleanup_confirmed'])
        self.assertTrue(result['native_cleanup_confirmed'])
        self.assertTrue(result['execution_stopped'])
        self.assertEqual(self.provider.requests, [])

    def test_temporary_scoring_creation_unknown_keeps_cleanup_failed_but_execution_stopped(self):
        counter={'blocked':True,'identity':{'template_id':'template','build_id':'build'},
                 'attempts':[{'sandbox_id':'task-sandbox'}, {'reserved_at':'2026-11-14T00:00:00+00:00','timeout':600}]}
        projection={'native_cleanup_confirmed':False,'execution_completed':False,'artifacts':[],'cases':[],
                    'native_run_id':'native-run', 'native_summary':{'run_id':'native-run',
                    'infrastructure_cleanup':'failed','tasks':[{'task_id':'task',
                    'harness_stopped':True,'bridge_revoked':True}]}}
        result,_=self.run_with_counter(counter,borrowed=False,projection=projection)
        self.assertEqual(result['status'],'needs_attention')
        self.assertTrue(result['execution_stopped'])
        self.assertTrue(result['adapter_stopped'])
        self.assertFalse(result['forced_controller_stop'])
        self.assertFalse(result['cleanup_confirmed'])
        self.assertFalse(result['native_cleanup_confirmed'])
        self.assertEqual(result['cleanup'][-1]['reason'],'create identity was not confirmed')

    def test_temporary_stopping_requires_complete_matching_isolation_evidence(self):
        base={'native_cleanup_confirmed':False,'execution_completed':False,'artifacts':[],'cases':[],
              'native_run_id':'native-run', 'native_summary':{'run_id':'native-run',
              'tasks':[{'task_id':'task','harness_stopped':True,'bridge_revoked':True}]}}
        cases=[('forced',lambda p:None,True),
               ('bridge_active',lambda p:p['native_summary']['tasks'][0].update(bridge_revoked=False),False),
               ('harness_active',lambda p:p['native_summary']['tasks'][0].update(harness_stopped=False),False),
               ('run_mismatch',lambda p:p['native_summary'].update(run_id='different-run'),False),
               ('invalid_run',lambda p:p.update(native_run_id='bad run id'),False),
               ('empty_tasks',lambda p:p['native_summary'].update(tasks=[]),False),
               ('bad_task_id',lambda p:p['native_summary']['tasks'][0].update(task_id=''),False),
               ('another_task_active',lambda p:p['native_summary']['tasks'].append({'task_id':'second','harness_stopped':True,'bridge_revoked':False}),False),
               ('missing_summary',lambda p:p.pop('native_summary'),False)]
        for name, mutate, forced in cases:
            projection=json.loads(json.dumps(base));mutate(projection)
            with self.subTest(name=name),patch.object(self.runner,'_blocked_jobs',return_value=[]):
                result,_=self.run_with_counter({'blocked':True,'attempts':[{}]},borrowed=False,
                                              projection=projection,force_controller=forced,job_id=name)
                self.assertFalse(result['execution_stopped'])
                self.assertEqual(result['status'],'needs_attention')

    def test_graceful_sigint_does_not_discard_verified_cleanup(self):
        child = Mock();child.pid = 10002;child.poll.side_effect = [None, None, 130]
        with patch.object(native.os, 'killpg') as kill:
            forced = self.runner._terminate(child)
        self.assertFalse(forced)
        kill.assert_called_once_with(10002, native.signal.SIGINT)

    def test_cancel_signals_only_registered_process(self):
        child = Mock();child.poll.return_value = None;child.pid = 10001
        event = threading.Event()
        self.runner.children['owned'] = {'runner': child, 'cancel': event}
        with patch.object(native.os, 'killpg') as kill:
            self.runner.cancel('owned')
            kill.assert_called_once_with(10001, native.signal.SIGINT)
        self.assertTrue(event.is_set())


if __name__ == '__main__':unittest.main()

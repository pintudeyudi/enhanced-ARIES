"""Offline selected-template admission and prerequisite checks."""
from copy import deepcopy
import json
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, Mock

import native_backend as backend
import native_jobs as native
import native_gray_adapter as adapter
from batch_barrier import Barrier
from gray_provider import GRAY_API
import test_native_backend as fixtures
import test_native_slots as slots
from test_sandbox_fingerprint import run_script
from sandbox_fingerprint import _dependency_script


def snapshot(arch, tid, bid):
    return {'catalog_source':GRAY_API,'template_id':tid,'build_id':bid,'architecture':arch,
            'role':'ppt','image':'gray/ppt@sha256:'+'a'*64,'cpu_count':4,'memory_mb':8192,
            'harness_compatibility':'precheck_required','verified_at':'2026-11-19T00:00:00Z'}


class SelectedBackendTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.BackendTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.calls=[]
        def resolve(arch,role,tid,bid):
            self.calls.append((arch,role,tid,bid));return snapshot(arch,tid,bid)
        self.provider=NS(resolve_template=resolve)
        self.service=backend.Backend(self.f.config,self.f.service.state,fixtures.Worker,lambda *_:self.provider)
        self.scriptroot=self.f.root/'script-batches'
        self.guard=patch.object(backend,'SCRIPT_BATCHES',self.scriptroot);self.guard.start();self.addCleanup(self.guard.stop)

    def items(self,count):
        return [{'job_id':'selected-'+str(n),'architecture':'arm' if n%2 else 'x86',
                 'template_selection':{'template_id':'chosen-'+('arm' if n%2 else 'x86'),'build_id':'build'}} for n in range(count)]

    def test_200_selected_jobs_resolve_once_per_arch_and_retries_observe(self):
        items=self.items(200);receipt=self.service.submit_batch(items)
        self.assertEqual(len(receipt['jobs']),200);self.assertEqual(len(self.calls),2)
        self.assertEqual({j['execution']['slot'] for j in receipt['jobs']},set(range(1,201)))
        for job in receipt['jobs']:
            config=json.loads((self.service.jobs/job['id']/'config.private.json').read_text())
            self.assertEqual(config['native_templates'][job['architecture']],job['template_snapshot'])
            self.assertEqual(job['template_selection'],items[int(job['id'].split('-')[-1])]['template_selection'])
        self.service.submit_batch(items)
        self.assertEqual(len(fixtures.Worker.launches),200);self.assertEqual(len(self.calls),2)
        changed=deepcopy(items);changed[0]['template_selection']['build_id']='changed'
        with self.assertRaisesRegex(ValueError,'identity conflict'):self.service.submit_batch(changed)
        self.assertEqual(len(fixtures.Worker.launches),200)

    def test_all_fresh_resolves_finish_before_any_reservation(self):
        def fail(arch,*args):
            self.assertEqual(list(self.service.jobs.iterdir()),[])
            if arch=='x86':raise RuntimeError('build no longer ready')
            return snapshot(arch,args[-2],args[-1])
        self.provider.resolve_template=fail
        with self.assertRaisesRegex(RuntimeError,'no longer ready'):self.service.submit_batch(self.items(2))
        self.assertEqual(list(self.service.jobs.iterdir()),[]);self.assertEqual(fixtures.Worker.launches,[])

    def test_wrong_arch_image_resources_and_origin_fail_closed(self):
        for change in ({'architecture':'arm'},{'image':'unversioned:latest'},{'cpu_count':2},
                       {'memory_mb':4096},{'catalog_source':'https://production.invalid'},{'build_id':'wrong'},
                       {'harness_compatibility':'unsupported_resources'}):
            self.provider.resolve_template=lambda arch,role,tid,bid:{**snapshot(arch,tid,bid),**change}
            with self.subTest(change=change),self.assertRaises(ValueError):self.service.submit_batch(self.items(1))
        self.assertEqual(list(self.service.jobs.iterdir()),[]);self.assertEqual(fixtures.Worker.launches,[])

    def test_crashed_uncertain_script_ownership_blocks_without_live_lock(self):
        folder=self.scriptroot/'old';folder.mkdir(parents=True);path=folder/'batch.json'
        for row in ({}, {'status':'running','cleanup_confirmed':True,'unknown_creation_count':0},
                    {'status':'failed','cleanup_confirmed':False,'unknown_creation_count':0},
                    {'status':'failed','cleanup_confirmed':True,'unknown_creation_count':1},
                    {'status':'passed','cleanup_confirmed':True,'unknown_creation_count':False}):
            path.write_text(json.dumps(row))
            for submit in (lambda:self.service.submit('one','x86'),lambda:self.service.submit_batch(self.items(1))):
                with self.assertRaisesRegex(RuntimeError,'script batch ownership'):submit()
        path.write_text('{broken')
        with self.assertRaises(RuntimeError):self.service.submit_batch(self.items(1))
        self.assertEqual(fixtures.Worker.launches,[])
        path.write_text(json.dumps({'status':'failed','cleanup_confirmed':True,'unknown_creation_count':0}))
        self.assertEqual(len(self.service.submit_batch(self.items(1))['jobs']),1)

    def test_barrier_freeze_200_and_reject_201_before_writing(self):
        jobs=[{'id':'job-'+str(n),'execution':{'nonce':'token-'+str(n),'slot':n+1}} for n in range(200)]
        for count in (100,200):
            gate=Barrier(self.f.root,'batch-'+str(count));self.assertEqual(len(gate.freeze(jobs[:count])['members']),count)
        gate=Barrier(self.f.root,'batch-overflow')
        with self.assertRaises(ValueError):gate.freeze(jobs+[{'id':'overflow'}])
        self.assertFalse(gate.directory.exists())


class SelectedRunnerTests(unittest.TestCase):
    def setUp(self):
        self.slots=slots.SlotTests();self.slots.setUp();self.addCleanup(self.slots.doCleanups)
        self.f=self.slots.fixture;self.runner=self.slots.runner(200)
        self.pair={'template_id':'chosen','build_id':'ready'};self.snap=snapshot('x86','chosen','ready')
        self.job={'id':'selected','kind':'ppt_replay','architecture':'x86','sandbox_mode':'temporary',
                  'template_selection':self.pair,'template_snapshot':self.snap}
        self.f.provider.resolve_template=Mock(return_value=deepcopy(self.snap))

    def test_profile_uses_selected_pair_and_rejects_changed_image(self):
        with patch.object(native,'sha',side_effect=self.f.mock_sha):
            profile,*_=self.runner._profile(self.job,self.f.directory)
            self.assertEqual(profile['sandbox']['template'],'chosen:ready')
            self.assertEqual(profile['model']['proxy_listen'],'127.0.0.1:21300')
            self.f.provider.resolve_template.assert_called_once_with('x86','harness','chosen','ready')
            self.f.provider.resolve_template.return_value={**self.snap,'image':'gray/ppt@sha256:'+'b'*64}
            with self.assertRaisesRegex(ValueError,'changed after admission'):self.runner._profile(self.job,self.f.directory)

    def test_failed_prerequisite_retained_and_cleanup_still_checked(self):
        outcome={'status':'blocked','execution_stopped':True,'missing_required':['command:node']}
        def fail(job,directory):
            native.atomic(directory/'adapter-count.json',{'identity':{'template_id':'chosen','build_id':'ready'},
                'attempts':[{'sandbox_id':'owned-test','template_preflight':outcome}]})
            raise RuntimeError('preflight rejected')
        with patch.object(self.runner,'_profile',side_effect=fail),patch.object(native,'GLOBAL_LOCK',str(self.f.root/'global.lock')):
            report=self.runner.run(self.job,self.f.root/'public',lambda _:None,threading.Event())
        self.assertEqual(report['status'],'failed');self.assertEqual(report['reason'],'harness_template_dependencies_unavailable')
        self.assertEqual(report['template_preflight'][0]['missing_required'],['command:node'])
        self.assertTrue(report['cleanup_confirmed']);self.assertTrue(report['native_cleanup_confirmed'])

    def test_selected_job_enables_adapter_precheck(self):
        sock=Mock();sock.__enter__=Mock(return_value=sock);sock.__exit__=Mock(return_value=False)
        sock.connect_ex.return_value=1
        with patch.object(native,'sha',side_effect=self.f.mock_sha), \
                patch.object(native,'GLOBAL_LOCK',str(self.f.root/'global.lock')), \
                patch.object(native.socket,'socket',return_value=sock), \
                patch.object(native.subprocess,'Popen',side_effect=RuntimeError('offline spawn blocked')) as spawn:
            report=self.runner.run(self.job,self.f.root/'public',lambda _:None,threading.Event())
        self.assertEqual(spawn.call_count,1)
        self.assertIn('--ppt-dependency-precheck',spawn.call_args.args[0])
        self.assertEqual(report['status'],'failed')


class AdapterPreflightTests(unittest.TestCase):
    def test_fixed_check_missing_and_transport_error_block(self):
        for missing,status in (((),'passed'),(('node',),'blocked')):
            raw=run_script(_dependency_script('ppt_replay'),missing=missing)
            command=Mock(return_value=NS(exit_code=0,stdout=json.dumps(raw)))
            result=adapter.template_preflight(NS(commands=NS(run=command)),'owned')
            self.assertEqual(result['status'],status)
            self.assertFalse(result['task_specific_dependencies_verified']);self.assertTrue(result['execution_stopped'])
            self.assertEqual(command.call_args.kwargs,{'request_timeout':35,'timeout':30,'user':'root','cwd':'/'})
        failed=adapter.template_preflight(NS(commands=NS(run=Mock(side_effect=TimeoutError))),'owned')
        self.assertEqual(failed['status'],'blocked');self.assertFalse(failed['execution_stopped'])

    def test_adapter_blocks_connect_and_persists_failure_before_task(self):
        class Failure(Exception):pass
        sandbox=NS(connection_config=NS(api_url=adapter.GRAY,sandbox_headers={'e2b-sandbox-id':'owned','x-access-token':'test','e2b-traffic-access-token':'test'}),envd_api_url='https://gateway.test')
        class Connection:
            def __init__(self):self.api_url=adapter.GRAY;self.gateway_url='https://gateway.test'
            def connect(self,*_):return sandbox
        record={};saved=[];blocked=[]
        state=NS(options=NS(expected_template='t',expected_build='b',expected_gateway='https://gateway.test',ppt_dependency_precheck=True),
                 mutex=threading.RLock(),architecture_checked=True,owned=lambda sid:record if sid=='owned' else None,
                 persist=lambda:saved.append(deepcopy(record)),block=blocked.append)
        cls=adapter.install_connection(NS(Connection=Connection,Failure=Failure),state)
        outcome={'status':'blocked','execution_stopped':True,'missing_required':['command:node']}
        with patch.object(adapter,'template_preflight',return_value=outcome) as check:
            with self.assertRaises(Failure):cls().connect({'sandboxID':'owned'},30)
        self.assertEqual(saved,[{'template_preflight':outcome}]);self.assertEqual(blocked,['harness_template_dependencies_unavailable'])
        check.assert_called_once_with(sandbox,'owned')

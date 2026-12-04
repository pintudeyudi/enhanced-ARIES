"""200-slot bridge contract. No backend process, cloud or SDK runs in tests."""
from copy import deepcopy
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import mock_open, patch
import uuid

import concurrent_replays as bridge
import concurrent_backend_rpc as rpc
from gray_provider import GrayError


def job(jid,arch='x86',slot=1):
    return {'id':jid,'kind':'ppt_replay','architecture':arch,'sandbox_mode':'temporary','status':'running',
        'created_at':'2026-11-13T00:00:00+00:00','execution':{'mode':'systemd-native-v1','slot':slot,'nonce':'DO-NOT-EXPOSE-NONCE'},
        'logs':[],'result':{}}

class CloudFake:
    def __init__(self):self.calls=[];self.jobs={};self.busy=set();self.available=True;self.fail=None;self.lose_batch_ack=False
    def __call__(self,action,**fields):
        self.calls.append((action,deepcopy(fields)))
        if action=='inventory':return {'available':self.available,'reason':None,'max_concurrency':200,'templates':[],
            'slots':[{'slot':n,'occupied':n in self.busy} for n in range(1,201)],'jobs':list(self.jobs.values())}
        if action=='submit_batch':
            jobs=[];submissions=[]
            for item in fields['jobs']:
                jid=item['job_id'];state='submitted'
                try:
                    if self.fail:self.fail(jid,item)
                    value=job(jid,item['architecture'],len(self.jobs)+1);value['start_mode']=fields.get('start_mode','independent')
                    if 'template_selection' in item:value['template_selection']=deepcopy(item['template_selection'])
                    self.jobs[jid]=value;jobs.append(deepcopy(value))
                except Exception:state='unknown'
                submissions.append({'id':jid,'architecture':item['architecture'],'state':state,'error':None})
            if self.lose_batch_ack:raise TimeoutError('SECRET-LOST-ACK')
            return {'jobs':jobs,'submissions':submissions}
        if action=='get_jobs':
            return {'jobs':[deepcopy(self.jobs[jid]) for jid in fields['job_ids'] if jid in self.jobs],
                    'missing_ids':[jid for jid in fields['job_ids'] if jid not in self.jobs]}
        jid=fields.get('job_id')
        if action=='submit':
            if self.fail:self.fail(jid,fields)
            value=job(jid,fields['architecture'],len(self.jobs)+1);self.jobs[jid]=value;return deepcopy(value)
        if action=='get_job':
            if jid not in self.jobs:raise GrayError('concurrent_job_not_found',404)
            return deepcopy(self.jobs[jid])
        if action=='cancel':self.jobs[jid]['status']='cancelling';return deepcopy(self.jobs[jid])
        if action=='reconcile':return {'status':'blocked','code':'worker_alive'}
        raise AssertionError(action)

class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.fake=CloudFake();self.service=bridge.ConcurrentReplays(self.root,self.fake)
        self.rid=str(uuid.uuid4());self.body={'request_id':self.rid,'architectures':['x86','arm']}
    def error(self,code,fn,*args):
        with self.assertRaises(GrayError) as caught:fn(*args)
        self.assertEqual(caught.exception.code,code)
    def test_legacy_two_member_batch_fixed_ids_in_one_rpc(self):
        result=self.service.submit(self.body)
        self.assertEqual(result['batch']['status'],'submitted');self.assertEqual(len(result['jobs']),2)
        calls=[fields for action,fields in self.fake.calls if action=='submit_batch']
        self.assertEqual(calls,[{'start_mode':'independent','jobs':[{'job_id':'parallel-'+self.rid+'-1','architecture':'x86'},
                                      {'job_id':'parallel-'+self.rid+'-2','architecture':'arm'}]}])
        self.assertEqual((self.root/(self.rid+'.json')).stat().st_mode&0o777,0o600)
        self.assertNotIn('payload_sha256',result['batch'])
        self.assertEqual(result['batch']['start_mode'],'independent')
    def test_mode_is_persisted_forwarded_and_bound_to_request_identity(self):
        body={**self.body,'start_mode':'barrier'}
        answer=self.service.submit(body)
        self.assertEqual(answer['batch']['start_mode'],'barrier')
        call=next(fields for action,fields in self.fake.calls if action=='submit_batch')
        self.assertEqual(call['start_mode'],'barrier')
        self.error('request_id_conflict',self.service.submit,self.body)
        self.error('request_id_conflict',self.service.submit,{**self.body,'start_mode':'independent'})
        self.service.submit(body)
        self.assertEqual(sum(action=='submit_batch' for action,_ in self.fake.calls),1)
    def test_legacy_architecture_hash_accepts_only_independent_retries_without_rewriting_history(self):
        self.service.submit(self.body)
        path=self.root/(self.rid+'.json');old=json.loads(path.read_text());old.pop('start_mode')
        old['payload_sha256']=hashlib.sha256(json.dumps(self.body['architectures'],separators=(',',':')).encode()).hexdigest()
        bridge.atomic(path,old);before=path.read_bytes()
        for body in (self.body,{**self.body,'start_mode':'independent'}):
            self.assertEqual(self.service.submit(body)['batch']['start_mode'],'independent')
        self.error('request_id_conflict',self.service.submit,{**self.body,'start_mode':'barrier'})
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(sum(action=='submit_batch' for action,_ in self.fake.calls),1)
    def test_invalid_modes_are_rejected_before_persisting_or_dispatching(self):
        for mode in ('',None,False,{},[],123,'parallel'):
            self.error('invalid_concurrent_start_mode',self.service.submit,{**self.body,'start_mode':mode})
        self.assertEqual(self.fake.calls,[]);self.assertFalse(list(self.root.glob('*.json')))
    def test_duplicate_and_restarted_submission_only_reads_existing_jobs(self):
        self.service.submit(self.body);other=bridge.ConcurrentReplays(self.root,self.fake)
        for _ in range(3):self.assertEqual(other.submit(self.body)['batch']['status'],'submitted')
        self.assertEqual(sum(action=='submit_batch' for action,_ in self.fake.calls),1)
        self.error('request_id_conflict',other.submit,{**self.body,'architectures':['arm','x86']})
    def test_validation_prevents_arbitrary_config_endpoint_command_template_and_bad_arch(self):
        for extra in ({'endpoint':'https://production'},{'template_id':'other'},{'command':'shell'},{'profiling':True},{'prompt':'real model'}):
            self.error('invalid_concurrent_request',self.service.submit,{**self.body,**extra})
        for architectures in ([],['x86']*201,'x86'):
            self.error('invalid_concurrent_request',self.service.submit,{**self.body,'architectures':architectures})
        self.error('architecture_not_allowed',self.service.submit,{**self.body,'architectures':['ppc']})
        self.error('invalid_concurrent_request_id',self.service.submit,{**self.body,'request_id':'../../bad'})
        self.assertEqual(self.fake.calls,[])
    def test_capacity_or_legacy_busy_is_rejected_before_batch_and_submit(self):
        for busy,available in ((set(range(1,200)),True),(set(),False)):
            self.fake.busy=busy;self.fake.available=available
            self.error('concurrent_capacity_unavailable',self.service.submit,self.body)
        self.assertFalse(list(self.root.glob('*.json')));self.assertFalse(any(a=='submit_batch' for a,_ in self.fake.calls))
    def test_unknown_batch_ack_recovers_readonly_and_never_resubmits(self):
        self.fake.lose_batch_ack=True;first=self.service.submit(self.body)
        self.assertEqual(first['batch']['status'],'unknown')
        self.assertEqual([j['state'] for j in first['batch']['jobs']],['unknown','unknown'])
        self.assertNotIn('SECRET',json.dumps(first))
        other=bridge.ConcurrentReplays(self.root,self.fake);again=other.submit(self.body)
        self.assertEqual(again['batch']['status'],'submitted');self.assertEqual(len(again['jobs']),2)
        self.assertEqual(sum(a=='submit_batch' for a,_ in self.fake.calls),1)
    def test_interrupted_partial_reservation_uses_explicit_negative_receipt_only_after_dispatch(self):
        def fail(jid,fields):
            if jid.endswith('-2'):raise RuntimeError('reservation interrupted')
        self.fake.fail=fail;self.fake.lose_batch_ack=True
        self.service.submit(self.body)
        original=self.service.rpc
        def observe(action,**fields):
            value=original(action,**fields)
            if action=='get_jobs':value['not_started_ids']=list(value['missing_ids'])
            return value
        self.service.rpc=observe
        path=self.root/(self.rid+'.json');before=path.read_bytes()
        self.assertTrue(json.loads(before)['dispatch_settled'])
        # Inventory lacks the backend admission lock and never closes missing members.
        inventory=self.service.inventory()['batches'][0]
        self.assertEqual([item['state'] for item in inventory['jobs']],['submitted','unknown'])
        recovered=self.service.get_batch(self.rid)['batch']
        self.assertEqual([item['state'] for item in recovered['jobs']],['submitted','not_started'])
        self.assertEqual(recovered['jobs'][1]['error'],'submission_not_started')
        self.assertEqual(path.read_bytes(),before)
        self.service.submit(self.body)
        self.assertEqual(sum(action=='submit_batch' for action,_ in self.fake.calls),1)
    def test_negative_observation_does_not_close_old_or_unsettled_console_crash_intents(self):
        self.service.submit(self.body);self.fake.jobs={}
        path=self.root/(self.rid+'.json');stored=json.loads(path.read_text())
        original=self.service.rpc
        def observe(action,**fields):
            value=original(action,**fields)
            if action=='get_jobs':value['not_started_ids']=list(value['missing_ids'])
            return value
        self.service.rpc=observe
        for settled,state in ((None,'unknown'),(False,'submitting'),(False,'unknown'),(True,'submitted')):
            with self.subTest(settled=settled,state=state):
                value=deepcopy(stored)
                if settled is None:value.pop('dispatch_settled')
                else:value['dispatch_settled']=settled
                for item in value['jobs']:item['state']=state
                bridge.atomic(path,value)
                answer=self.service.get_batch(self.rid)['batch']
                self.assertEqual([item['state'] for item in answer['jobs']],
                                 ['submitted' if state=='submitted' else 'unknown']*2)
    def test_get_batch_waits_for_the_sole_dispatch_to_settle(self):
        entered=threading.Event();release=threading.Event();observed=threading.Event();errors=[]
        original=self.service.rpc
        def rpc_call(action,**fields):
            if action=='submit_batch':
                entered.set()
                if not release.wait(3):raise AssertionError('test dispatch was not released')
            if action=='get_jobs':observed.set()
            return original(action,**fields)
        self.service.rpc=rpc_call;other=bridge.ConcurrentReplays(self.root,rpc_call)
        def run(fn):
            try:fn()
            except Exception as exc:errors.append(exc)
        submitter=threading.Thread(target=run,args=(lambda:self.service.submit(self.body),))
        reader=threading.Thread(target=run,args=(lambda:other.get_batch(self.rid),))
        submitter.start();self.assertTrue(entered.wait(2));reader.start()
        try:self.assertFalse(observed.wait(.1))
        finally:release.set();submitter.join(3);reader.join(3)
        self.assertEqual(errors,[]);self.assertTrue(observed.is_set())
    def test_malformed_negative_receipts_do_not_change_unknown_to_not_started(self):
        self.fake.fail=lambda *args:(_ for _ in ()).throw(RuntimeError('no reservation'))
        self.service.submit(self.body);original=self.service.rpc
        missing=['parallel-'+self.rid+'-'+str(n) for n in (1,2)]
        for negative in (['foreign'],[missing[0],missing[0]],'missing',[{}]):
            def observe(action,**fields):
                value=original(action,**fields)
                if action=='get_jobs':value['not_started_ids']=negative
                return value
            self.service.rpc=observe
            self.assertEqual(self.service.get_batch(self.rid)['batch']['status'],'unknown')
    def test_partial_second_ack_uncertain_is_durable_and_not_queued(self):
        def fail(jid,fields):
            if jid.endswith('-2'):raise TimeoutError('SECRET')
        self.fake.fail=fail;value=self.service.submit(self.body)
        self.assertEqual(value['batch']['status'],'partial');self.assertNotIn('SECRET',json.dumps(value))
        for _ in range(3):self.service.get_batch(self.rid);self.service.inventory();self.service.submit(self.body)
        self.assertEqual(sum(a=='submit_batch' for a,_ in self.fake.calls),1)
    def test_planned_and_submitting_intents_survive_crash_without_automatic_dispatch(self):
        body={**self.body,'architectures':['x86']};fingerprint=hashlib.sha256(json.dumps(['x86'],separators=(',',':')).encode()).hexdigest()
        for state,expected in (('planned','failed'),('submitting','unknown')):
            value={'id':self.rid,'request_id':self.rid,'architectures':['x86'],'payload_sha256':fingerprint,
                'created_at':bridge.utc(),'jobs':[{'id':'parallel-'+self.rid+'-1','architecture':'x86','state':state}]}
            bridge.atomic(self.root/(self.rid+'.json'),value)
            other=bridge.ConcurrentReplays(self.root,self.fake)
            self.assertEqual(other.submit(body)['batch']['status'],expected)
        self.assertFalse(any(a=='submit_batch' for a,_ in self.fake.calls))
    def test_two_console_instances_concurrent_same_uuid_submit_once(self):
        services=[self.service,bridge.ConcurrentReplays(self.root,self.fake)];gate=threading.Barrier(4);errors=[]
        def run(index):
            try:gate.wait();services[index%2].submit(self.body)
            except Exception as exc:errors.append(exc)
        threads=[threading.Thread(target=run,args=(i,)) for i in range(4)]
        for t in threads:t.start()
        for t in threads:t.join(3)
        self.assertEqual(errors,[]);self.assertEqual(sum(a=='submit_batch' for a,_ in self.fake.calls),1)
    def test_inventory_contains_historical_backend_jobs_and_only_reads(self):
        self.fake.jobs['backend-historical']=job('backend-historical')
        result=self.service.inventory();self.assertEqual(result['jobs'][0]['id'],'backend-historical')
        self.assertEqual([a for a,_ in self.fake.calls],['inventory'])
    def test_cancel_and_reconcile_are_job_local_and_not_submit(self):
        self.fake.jobs['backend-one']=job('backend-one');self.fake.jobs['backend-two']=job('backend-two')
        self.assertEqual(self.service.cancel('backend-one')['status'],'cancelling')
        self.assertEqual(self.service.reconcile('backend-one')['status'],'blocked')
        self.assertEqual(self.fake.jobs['backend-two']['status'],'running');self.assertFalse(any(a=='submit_batch' for a,_ in self.fake.calls))
    def test_hundred_member_batch_persists_all_intents_before_one_mutating_rpc(self):
        self.body['architectures']=['x86','arm']*50
        def check_intent(jid,fields):
            stored=json.loads((self.root/(self.rid+'.json')).read_text())
            self.assertEqual(len(stored['jobs']),100)
            self.assertTrue(all(item['state']=='submitting' for item in stored['jobs']))
            self.assertFalse(stored['dispatch_settled'])
        self.fake.fail=check_intent
        value=self.service.submit(self.body)
        self.assertEqual(value['batch']['status'],'submitted');self.assertEqual(len(value['jobs']),100)
        self.assertEqual(value['jobs'][-1]['id'],'parallel-'+self.rid+'-100')
        self.assertEqual([action for action,_ in self.fake.calls],['inventory','submit_batch'])
        self.fake.calls=[]
        for _ in range(2):self.assertEqual(len(self.service.get_batch(self.rid)['jobs']),100)
        self.assertEqual([action for action,_ in self.fake.calls],['get_jobs','get_jobs'])
        self.fake.calls=[];self.service.inventory()
        self.assertEqual([action for action,_ in self.fake.calls],['inventory'])
    def test_lost_batch_rpc_before_creation_keeps_all_unknown_on_repeated_reads(self):
        original=self.service.rpc
        def fail(action,**fields):
            if action=='submit_batch':raise TimeoutError('PRIVATE')
            return original(action,**fields)
        self.service.rpc=fail
        first=self.service.submit(self.body)
        self.assertEqual(first['batch']['status'],'unknown')
        self.service.rpc=original
        for _ in range(3):self.assertEqual(self.service.submit(self.body)['batch']['status'],'unknown')
        self.assertFalse(any(a=='submit_batch' for a,_ in self.fake.calls))
    def test_invalid_slot_inventory_fails_closed_before_intent(self):
        snapshot=self.fake('inventory');self.fake.calls=[]
        for mutation in ('short','duplicate','bool','old_limit'):
            value=deepcopy(snapshot)
            if mutation=='short':value['slots'].pop()
            if mutation=='duplicate':value['slots'][-1]['slot']=1
            if mutation=='bool':value['slots'][0]['slot']=True
            if mutation=='old_limit':value['max_concurrency']=2
            self.service.rpc=lambda *a,**kw:value
            self.error('concurrent_backend_unavailable',self.service.submit,self.body)
        self.assertFalse(list(self.root.glob('*.json')))
    def test_malformed_batch_ack_is_all_unknown_and_never_retried(self):
        original=self.service.rpc
        def malformed(action,**fields):
            result=original(action,**fields)
            if action=='submit_batch':result['submissions'].pop()
            return result
        self.service.rpc=malformed
        self.assertEqual(self.service.submit(self.body)['batch']['status'],'unknown')
        self.service.rpc=original
        self.assertEqual(self.service.submit(self.body)['batch']['status'],'submitted')
        self.assertEqual(sum(a=='submit_batch' for a,_ in self.fake.calls),1)
    def test_inventory_host_capacity_is_a_numeric_allowlist(self):
        snapshot=self.fake('inventory')
        snapshot['host_capacity']={'cpu_count':2,'total_memory_mib':8192,'available_memory_mib':float('inf'),
                                   'load_1m':-1,'private_path':'/root/secret','token':'SECRET'}
        self.service.rpc=lambda *a,**kw:snapshot
        value=self.service.inventory()
        self.assertEqual(value['host_capacity'],{'cpu_count':2,'total_memory_mib':8192,
                                                'available_memory_mib':None,'load_1m':None})
        self.assertTrue(value['available']);self.assertEqual(value['max_concurrency'],200)
        self.assertNotIn('SECRET',json.dumps(value))
    def test_fixed_python_rpc_isolated_module_path_and_no_environment_credentials(self):
        value={'ok':True,'result':{'ok':True}}
        with patch.object(bridge.subprocess,'run',return_value=NS(returncode=0,stdout=json.dumps(value).encode(),stderr=b'SECRET')) as run:
            bridge.ConcurrentReplays._rpc('get_job',job_id='backend-historical')
        args,kwargs=run.call_args
        self.assertEqual(args[0],[bridge.PYTHON,'-I',str(bridge.RPC)])
        self.assertEqual(json.loads(kwargs['input']),{'action':'get_job','job_id':'backend-historical'})
        self.assertEqual(set(kwargs['env']),{'PATH','LANG'});self.assertFalse(kwargs.get('shell',False))
        with patch.object(bridge.subprocess,'run',side_effect=subprocess.TimeoutExpired('SECRET',1)):
            self.error('concurrent_backend_request_unconfirmed',bridge.ConcurrentReplays._rpc,'inventory')

class RPCTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.jobs=self.root/'jobs';self.jobs.mkdir();self.legacy=self.root/'legacy.lock';self.legacy.touch()
        self.config={'api_key':'SECRET-API-KEY','native_templates':{arch:{'template_id':'template-'+arch,'build_id':'build-'+arch,
            'cpu_count':4,'memory_mb':8192} for arch in ('x86','arm')}}
        self.backend=NS(jobs=self.jobs,state=self.root,inventory_snapshot=lambda:{'occupied':[],'occupied_job_ids':[],'jobs':[]},get=MockGet({}))
        self.backend_lock=threading.Lock();self.backend.admission=lambda:self.backend_lock
    def test_public_projection_excludes_nonce_secrets_and_host_private_paths(self):
        raw=job('backend-one');raw.update(config='/opt/secret.json',logs=[{'message':'at /opt/private/log token SECRET-API-KEY'}])
        raw['result']={'performance':{'tools':[{'duration_ns':123,'path':'/root/private'}],'api_key':'SECRET-API-KEY'},
                       'native_summary':{'tasks':[{'evaluation_score':1}]},'private_config':'/opt/a','cleanup_confirmed':True}
        value=rpc.public_job(raw,rpc.known_secrets(self.config));encoded=json.dumps(value)
        for forbidden in ('DO-NOT-EXPOSE-NONCE','SECRET-API-KEY','/opt/','/root/','private_config'):
            self.assertNotIn(forbidden,encoded)
        self.assertEqual(value['result']['performance']['tools'][0]['duration_ns'],123)
        self.assertEqual(value['result']['native_summary']['tasks'][0]['evaluation_score'],1)
    def test_legacy_exclusive_lock_blocks_inventory_without_mutating(self):
        with self.legacy.open('r+') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            value=rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
            self.assertFalse(value['available']);self.assertEqual(value['reason'],'legacy_native_task_active')
        self.assertTrue(rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)['available'])
    def test_inventory_summary_keeps_comparison_metrics_without_tool_rows(self):
        raw=job('backend-one');raw['result']={'performance':{'summary':{'tool_time_seconds':12.5},'tools':[{'large':'row'}]},
            'native_summary':{'tasks':[{'task_id':'ppt','evaluation_score':1,'command':'omitted'}]}}
        value=rpc.public_job(raw,detail=False)
        self.assertEqual(value['result']['performance']['summary']['tool_time_seconds'],12.5)
        self.assertNotIn('tools',value['result']['performance']);self.assertNotIn('logs',value)
        self.assertEqual(value['result']['native_summary']['tasks'],[{'task_id':'ppt','evaluation_score':1}])
    def test_never_started_public_fields_do_not_claim_cleanup_or_export_arbitrary_evidence(self):
        raw=job('never-launched');raw.update(status='cancelled',execution_started=False,admission_recovery='never_started')
        for detail in (False,True):
            value=rpc.public_job(raw,detail=detail)
            self.assertIs(value['execution_started'],False)
            self.assertEqual(value['admission_recovery'],'never_started')
            self.assertTrue(all(value is None for value in value['cleanup'].values()))
        raw.update(execution_started='false',admission_recovery={'token':'SECRET'})
        value=rpc.public_job(raw)
        self.assertNotIn('execution_started',value);self.assertNotIn('admission_recovery',value)
    def test_hundred_slot_inventory_uses_one_backend_snapshot(self):
        calls=[]
        self.backend.inventory_snapshot=lambda:(calls.append('snapshot') or {'occupied':[1,200],'occupied_job_ids':['slot200','slot1'],
                                                                            'jobs':[job('slot200',slot=200),job('slot1',slot=1)]})
        value=rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
        self.assertEqual(calls,['snapshot']);self.assertEqual(value['max_concurrency'],200)
        self.assertEqual(len(value['slots']),200);self.assertTrue(value['slots'][-1]['occupied'])
        self.assertEqual(value['jobs'][0]['execution']['slot'],200)
        self.backend.inventory_snapshot=lambda:{'occupied':list(range(1,201)),
            'occupied_job_ids':['slot'+str(n) for n in range(1,201)],'jobs':[job('slot'+str(n),slot=n) for n in range(1,201)]}
        self.assertFalse(rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)['available'])
    def test_out_of_range_or_duplicate_slots_fail_closed(self):
        for slots in ([0],[201],[True],[1,1]):
            with self.subTest(slots=slots):
                self.backend.inventory_snapshot=lambda:{'occupied':slots,'occupied_job_ids':[],'jobs':[]}
                with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
        for slot in (0,201,True):
            with self.assertRaises(rpc.RPCError):rpc.public_job(job('bad-slot',slot=slot))
    def test_old_occupied_job_is_visible_ahead_of_newer_history(self):
        active=job('old-unknown',slot=100);active['created_at']='2020-01-01T00:00:00+00:00'
        history=[job('recent-'+str(n)) for n in range(250)]
        self.backend.inventory_snapshot=lambda:{'occupied':[100],'occupied_job_ids':['old-unknown'],'jobs':history+[active]}
        value=rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
        self.assertEqual(value['jobs'][0]['id'],'old-unknown')
        self.assertEqual(len(value['jobs']),201);self.assertEqual(value['occupied_job_ids'],['old-unknown'])
    def test_invalid_occupied_job_identity_list_fails_closed(self):
        for identities in (None,['missing'],['one','one']):
            self.backend.inventory_snapshot=lambda:{'occupied':[1],'occupied_job_ids':identities,'jobs':[job('one')]}
            with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
    def test_host_capacity_reads_os_and_proc_without_limiting_slots(self):
        memory='MemTotal:       8388608 kB\nMemAvailable:   3145728 kB\nSwapTotal: 0 kB\n'
        with patch.object(rpc.os,'cpu_count',return_value=2),patch.object(rpc.os,'getloadavg',return_value=(1.25,2,3)),\
                patch.object(rpc.Path,'open',mock_open(read_data=memory)):
            value=rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
        self.assertEqual(value['host_capacity'],{'cpu_count':2,'total_memory_mib':8192.0,
                                                'available_memory_mib':3072.0,'load_1m':1.25})
        self.assertTrue(value['available']);self.assertEqual(len(value['slots']),200)
    def test_host_capacity_missing_measurements_are_null(self):
        with patch.object(rpc.os,'cpu_count',return_value=None),patch.object(rpc.os,'getloadavg',side_effect=OSError()),\
                patch.object(rpc.Path,'open',side_effect=FileNotFoundError()):
            self.assertEqual(rpc.host_capacity(),dict.fromkeys(rpc.CAPACITY_FIELDS))
    def test_host_capacity_projection_rejects_non_numeric_nonfinite_and_negative_values(self):
        for bad in (True,'123',{},[],float('nan'),float('inf'),-1,10**1000):
            with self.subTest(kind=type(bad).__name__):
                self.assertEqual(rpc.host_capacity_projection(dict.fromkeys(rpc.CAPACITY_FIELDS,bad)),
                                 dict.fromkeys(rpc.CAPACITY_FIELDS))
        self.assertEqual(rpc.host_capacity_projection(None),dict.fromkeys(rpc.CAPACITY_FIELDS))
        self.assertIsNone(rpc.host_capacity_projection({'cpu_count':1.5})['cpu_count'])
        self.assertEqual(rpc.host_capacity_projection(dict.fromkeys(rpc.CAPACITY_FIELDS,0)),dict.fromkeys(rpc.CAPACITY_FIELDS,0))
    def test_submit_hundred_in_one_backend_call_with_compact_redacted_results(self):
        rid=str(uuid.uuid4());items=[{'job_id':'parallel-'+rid+'-'+str(i),'architecture':'arm' if i%2 else 'x86'} for i in range(1,201)]
        calls=[]
        def submit(items,start_mode='independent'):
            self.assertEqual(start_mode,'independent')
            calls.append(deepcopy(items))
            records=[job(item['job_id'],item['architecture'],index) for index,item in enumerate(items,1)]
            for record in records:record['logs']=[{'message':'SECRET-API-KEY'}]
            return {'jobs':records,'submissions':[{'id':item['job_id'],'architecture':item['architecture'],'state':'submitted','error':None} for item in items]}
        self.backend.submit_batch=submit
        value=rpc.dispatch({'action':'submit_batch','jobs':items},self.backend,self.config,self.legacy)
        self.assertEqual(calls,[items]);self.assertEqual(len(value['jobs']),200)
        self.assertEqual(value['jobs'][-1]['execution']['slot'],200)
        self.assertNotIn('logs',value['jobs'][0]);self.assertNotIn('SECRET',json.dumps(value));self.assertNotIn('NONCE',json.dumps(value))
    def test_batch_rpc_ids_must_be_contiguous_same_uuid_and_within_limit(self):
        rid=str(uuid.uuid4());first={'job_id':'parallel-'+rid+'-1','architecture':'x86'}
        second={'job_id':'parallel-'+rid+'-2','architecture':'arm'}
        self.backend.submit_batch=lambda *args,**kwargs:self.fail('invalid request reached backend')
        invalid=[[],[first]*201,[first,first],[second,first],
                 [first,{'job_id':'parallel-'+str(uuid.uuid4())+'-2','architecture':'arm'}],
                 [{**first,'job_id':'parallel-'+rid+'-0'}],
                 [{**first,'job_id':'parallel-'+rid+'-101'}],
                 [{**first,'command':'shell'}],[{**first,'architecture':'ppc'}]]
        for items in invalid:
            with self.subTest(count=len(items)):
                with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'submit_batch','jobs':items},self.backend,self.config,self.legacy)
    def test_legacy_single_submit_accepts_index_100_and_200_but_not_201(self):
        rid=str(uuid.uuid4());self.backend.submit=lambda jid,arch:job(jid,arch,100)
        value=rpc.dispatch({'action':'submit','job_id':'parallel-'+rid+'-100','architecture':'x86'},self.backend,self.config,self.legacy)
        self.assertEqual(value['execution']['slot'],100)
        rpc.dispatch({'action':'submit','job_id':'parallel-'+rid+'-200','architecture':'x86'},self.backend,self.config,self.legacy)
        with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'submit','job_id':'parallel-'+rid+'-201','architecture':'x86'},self.backend,self.config,self.legacy)
    def test_bulk_observation_reports_missing_without_mutating_or_exporting_logs(self):
        raw=job('existing',slot=99);raw['logs']=[{'message':'large'}]
        self.backend.get=MockGet({'existing':raw})
        value=rpc.dispatch({'action':'get_jobs','job_ids':['existing','missing']},self.backend,self.config,self.legacy)
        self.assertEqual(value['missing_ids'],['missing']);self.assertEqual(value['jobs'][0]['id'],'existing')
        self.assertEqual(value['not_started_ids'],['missing'])
        self.assertNotIn('logs',value['jobs'][0])
        for ids in ([],['existing']*2,['x']*201,['../private'],[{}]):
            with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'get_jobs','job_ids':ids},self.backend,self.config,self.legacy)
    def test_negative_observation_waits_for_backend_reservations_to_finish(self):
        started=threading.Event();finished=threading.Event();answers=[];errors=[]
        def observe():
            started.set()
            try:answers.append(rpc.dispatch({'action':'get_jobs','job_ids':['reserved','absent']},
                                             self.backend,self.config,self.legacy))
            except Exception as exc:errors.append(exc)
            finally:finished.set()
        with self.backend_lock:
            reader=threading.Thread(target=observe);reader.start();self.assertTrue(started.wait(2))
            self.assertFalse(finished.wait(.1))
            self.backend.get=MockGet({'reserved':job('reserved')})
        reader.join(3)
        self.assertEqual(errors,[]);self.assertTrue(finished.is_set())
        self.assertEqual(answers[0]['not_started_ids'],['absent'])
        self.assertEqual(answers[0]['jobs'][0]['id'],'reserved')
    def test_missing_job_inside_an_existing_directory_is_not_a_negative_receipt(self):
        (self.jobs/'incomplete').mkdir()
        with self.assertRaisesRegex(rpc.RPCError,'concurrent_backend_ownership_incomplete'):
            rpc.dispatch({'action':'get_jobs','job_ids':['incomplete']},self.backend,self.config,self.legacy)
    def test_partial_batch_receipt_only_exports_safe_submission_states(self):
        rid=str(uuid.uuid4());items=[{'job_id':'parallel-'+rid+'-'+str(i),'architecture':'x86'} for i in (1,2)]
        self.backend.submit_batch=lambda _,**kwargs:{'jobs':[job(items[0]['job_id'])],
            'submissions':[{'id':items[0]['job_id'],'architecture':'x86','state':'submitted','error':None},
                           {'id':items[1]['job_id'],'architecture':'x86','state':'unknown','error':'SECRET-API-KEY'}]}
        value=rpc.dispatch({'action':'submit_batch','jobs':items},self.backend,self.config,self.legacy)
        self.assertEqual(value['submissions'][1]['state'],'unknown');self.assertNotIn('SECRET',json.dumps(value))
        self.backend.submit_batch=lambda _,**kwargs:{'jobs':[],'submissions':[]}
        with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'submit_batch','jobs':items},self.backend,self.config,self.legacy)
    def test_orphan_backend_reservation_disables_admission(self):
        (self.jobs/'incomplete').mkdir()
        with self.assertRaisesRegex(rpc.RPCError,'concurrent_backend_ownership_incomplete'):
            rpc.dispatch({'action':'inventory'},self.backend,self.config,self.legacy)
    def test_only_fixed_actions_and_temporary_replay_scope_allowed(self):
        for request in ({'action':'shell','command':'whoami'},{'action':'inventory','config':'/other'},
            {'action':'submit','job_id':'other','architecture':'x86'}):
            with self.assertRaises(rpc.RPCError):rpc.dispatch(request,self.backend,self.config,self.legacy)
        raw=job('backend-one');raw['kind']='custom';self.backend.get=MockGet({'backend-one':raw})
        self.backend.cancel=lambda _:self.fail('must not cancel foreign scope')
        with self.assertRaises(rpc.RPCError):rpc.dispatch({'action':'cancel','job_id':'backend-one'},self.backend,self.config,self.legacy)
    def artifact(self):
        folder=self.jobs/'backend-one';(folder/'artifacts').mkdir(parents=True)
        raw=b'public PPT bytes';digest=hashlib.sha256(raw).hexdigest();path=folder/'artifacts'/'deck.pptx';path.write_bytes(raw)
        record=job('backend-one');record['result']={'artifacts':[{'path':'artifacts/deck.pptx','name':'deck.pptx','sha256':digest,'bytes':len(raw)}]}
        (folder/'job.json').write_text(json.dumps(record));return folder,path,digest,record
    def test_artifact_bound_to_existing_manifest_digest_bytes_and_no_symlink(self):
        folder,path,digest,record=self.artifact();receipt=rpc.artifact_receipt(self.root,'backend-one',digest)
        self.assertEqual(receipt['path'],str(path));self.assertTrue(receipt['name'].endswith('.pptx'))
        path.write_bytes(b'changed')
        with self.assertRaises(rpc.RPCError):rpc.artifact_receipt(self.root,'backend-one',digest)
        path.unlink();outside=self.root/'outside';outside.write_bytes(b'public PPT bytes');path.symlink_to(outside)
        with self.assertRaises(rpc.RPCError):rpc.artifact_receipt(self.root,'backend-one',digest)
    def test_absolute_traversal_and_duplicate_artifact_entries_rejected(self):
        folder,path,digest,record=self.artifact()
        for relative in ('../config.private.json',str(path),'artifacts/../../private','artifacts\\deck.pptx'):
            record['result']['artifacts'][0]['path']=relative;(folder/'job.json').write_text(json.dumps(record))
            with self.assertRaises(rpc.RPCError):rpc.artifact_receipt(self.root,'backend-one',digest)
        record['result']['artifacts'][0]['path']='artifacts/deck.pptx';record['result']['artifacts']*=2
        (folder/'job.json').write_text(json.dumps(record))
        with self.assertRaises(rpc.RPCError):rpc.artifact_receipt(self.root,'backend-one',digest)
    def test_reconciliation_does_not_export_binding_execution_or_nonce(self):
        self.backend.get=MockGet({'backend-one':job('backend-one')})
        self.backend.reconcile=lambda _:{'status':'resolved','code':'ok','binding':{'execution':{'nonce':'SECRET'}},
            'checks':[{'name':'sandbox_absence','status':'passed','http_status':404}],'deleted_sandboxes':False}
        value=rpc.dispatch({'action':'reconcile','job_id':'backend-one'},self.backend,self.config,self.legacy)
        self.assertNotIn('binding',value);self.assertFalse(value['deleted_sandboxes']);self.assertEqual(value['checks'][0]['http_status'],404)

class MockGet:
    def __init__(self,values):self.values=values
    def __call__(self,jid):
        if jid not in self.values:raise FileNotFoundError()
        return deepcopy(self.values[jid])

if __name__=='__main__':unittest.main()

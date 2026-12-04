"""Offline fixtures only. No config credentials, cloud requests or real sandboxes."""
import fcntl,json,subprocess,sys,tempfile,threading,unittest,uuid
from unittest.mock import patch
from pathlib import Path
import script_batches as m
from gray_provider import GrayError,atomic_json
T={'architecture':'x86','template_id':'template-fixture','build_id':'build-fixture','image':'registry/fixture@sha256:'+'a'*64,'cpu_count':4,'memory_mb':8192}
class Backend:
    prepare=staticmethod(m.SystemdScriptBackend.prepare)
    def __init__(self):self.specs=[];self.state='alive';self.ambiguous=False
    def launch(self,folder,spec):
        self.specs.append(spec)
        if self.ambiguous:raise subprocess.TimeoutExpired('systemd-run',15)
    def status(self,*args):return self.state
class World:
    def __init__(self):
        self.count=1;self.created=[];self.executed=[];self.deleted=[];self.providers={};self.lock=threading.Lock();self.gate=None
        self.result_patch={};self.ambiguous=None;self.prepare_failure=None;self.delete_fails=False;self.transport_fails=False;self.started=threading.Event();self.block=None
    def factory(self,config,state):return Provider(self,state)
class Provider:
    def __init__(self,w,state=None):
        self.w=w;self.state=Path(state) if state else None;self.i=int(self.state.parent.name) if state else -1;self.files={};self.snap={'attempt_status':'not_found'}
        if self.state:
            self.state.mkdir(parents=True,exist_ok=True)
            if (self.state/'fake.json').exists():self.snap=json.loads((self.state/'fake.json').read_text())
            w.providers[self.i]=self
    def save(self):atomic_json(self.state/'fake.json',self.snap)
    def redact(self,t):return str(t).replace('FAKE_SECRET','[REDACTED]')
    def resolve_template(self,*args):return dict(T)
    def create(self,*args,**kw):
        assert kw['purpose']=='interactive' and kw['ttl_seconds']==3600 and kw['operation_id'].endswith('-'+str(self.i))
        if self.i==self.w.ambiguous:
            self.snap={'attempt_status':'ambiguous'};self.save();raise GrayError('gray_creation_unconfirmed')
        self.snap={'attempt_status':'identified','sandbox_id':'sid-'+str(self.i),'owned':True,'identity_matches':True,'deleted':False,'connection_check':{'status':'verified'}};self.save()
        with self.w.lock:self.w.created.append(self.i)
        return dict(T,id=self.snap['sandbox_id'],owned=True,connectable=True)
    def creation_operation_snapshot(self,op):return dict(self.snap)
    def run(self,sid,cmd,**kw):
        assert kw.get('cwd')=='/'
        if 'command -v python3' in cmd:return {'exit_code':1 if self.i==self.w.prepare_failure else 0,'stdout':'','stderr':''}
        assert cmd.startswith('python3 /tmp/script-')
        with self.w.lock:
            self.w.executed.append(self.i)
            assert len(self.w.created)==self.w.count
            assert all(any(k.endswith('/payload.json') for k in p.files) for p in self.w.providers.values())
        self.w.started.set()
        if self.w.gate:self.w.gate.wait(timeout=60)
        if self.w.block:self.w.block.wait(timeout=30)
        if self.w.transport_fails:raise GrayError('sandbox_command_failed')
        return {'exit_code':0,'stdout':'','stderr':''}
    def write_file(self,sid,path,data):self.files[path]=data
    def read_file(self,sid,path):return json.dumps({'schema':'aries-guest-script-v1','started_at':'fixture','finished_at':'fixture','guest_duration_seconds':.02,'exit_code':0,'timed_out':False,'error':None,'stdout':'=cmd FAKE_SECRET','stderr':'error-output','stdout_bytes':18,'stderr_bytes':12,'stdout_truncated':False,'stderr_truncated':False,**self.w.result_patch}).encode()
    def delete(self,sid):
        if self.w.delete_fails:raise GrayError('gray_deletion_unconfirmed')
        self.snap['deleted']=True;self.save()
        with self.w.lock:self.w.deleted.append(self.i)
        if self.w.block:self.w.block.set()
        return {'absence_confirmed':True}
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.guard=self.root/'global.lock';self.guard.touch();self.jobs=self.root/'jobs';self.jobs.mkdir();self.w=World();self.b=Backend();self.api=m.ScriptBatches(self.root/'batches',self.root/'fake-config',Provider(self.w),self.b,self.jobs)
    def tearDown(self):self.tmp.cleanup()
    def body(self,count=1,inline=False):
        return {'request_id':str(uuid.uuid4()),'count':count,'architecture':'x86','template_id':T['template_id'],'build_id':T['build_id'],'script':{'mode':'inline','content':'echo hello','interpreter':'sh','args':['hello world']} if inline else {'mode':'path','path':'/task','args':['a; touch /NOT_RUN']},'timeout_seconds':1,'prepare_timeout_seconds':600}
    def submit(self,body):
        self.w.count=body['count'];self.api.submit(body);return dict(self.b.specs[-1],global_lock=str(self.guard),native_jobs=str(self.jobs))
    def runone(self,body=None):
        body=body or self.body();spec=self.submit(body);result=m.run_worker(spec,self.w.factory);self.b.state='dead';return body,spec,result
    def test_200_actual_threads_all_ready_gate(self):
        self.w.gate=threading.Barrier(200);body,spec,r=self.runone(self.body(200))
        self.assertEqual(r['status'],'passed');self.assertEqual(len(set(self.w.executed)),200);self.assertEqual(len(set(self.w.deleted)),200)
        self.assertEqual((r['ready_count'],r['completed_count'],r['cleanup_count']),(200,200,200));self.assertTrue(r['cleanup_confirmed']);self.assertIsNotNone(r['release_at']);self.assertIsNotNone(r['start_spread_ms']);self.assertEqual(len({str(p.state) for p in self.w.providers.values()}),200)
        self.assertTrue(self.api.inventory()['available']);self.assertNotIn('members',self.api.inventory()['batches'][0])
    def test_path_args_no_shell_and_csv_redaction(self):
        body,spec,r=self.runone();p=self.w.providers[0];payload=json.loads(next(v for k,v in p.files.items() if k.endswith('/payload.json')))
        self.assertEqual(payload['argv'],['/task','a; touch /NOT_RUN']);s=self.api.artifact(body['request_id'],'csv')[0].read_text();self.assertIn("'=cmd [REDACTED]",s);self.assertNotIn('FAKE_SECRET',s);self.assertEqual(r['members'][0]['guest_duration_seconds'],.02)
    def test_inline_uploaded_preparation(self):
        body,spec,r=self.runone(self.body(inline=True));p=self.w.providers[0];k=next(k for k in p.files if k.endswith('/inline'));payload=json.loads(next(v for k,v in p.files.items() if k.endswith('/payload.json')))
        self.assertEqual(p.files[k],b'echo hello');self.assertEqual(payload['argv'],['sh',k,'hello world']);self.assertNotIn('content',self.api.get(body['request_id'])['batch']['script'])
    def test_input_rejects_no_launch(self):
        for patch in ({'count':201},{'timeout_seconds':2401},{'prepare_timeout_seconds':601},{'architecture':'other'},{'cwd':'relative'}):
            body=self.body();body.update(patch)
            with self.assertRaises(GrayError):self.api.submit(body)
        self.assertEqual(self.b.specs,[])
    def test_idempotency_ambiguous_launch_no_retry(self):
        self.b.ambiguous=True;body=self.body();self.submit(body);self.api.submit(body);m.ScriptBatches(self.api.root,self.api.config,Provider(self.w),self.b,self.jobs).submit(body);self.assertEqual(len(self.b.specs),1)
        body['count']=2
        with self.assertRaises(GrayError) as got:self.api.submit(body)
        self.assertEqual(got.exception.code,'script_request_id_conflict')
        body['count']=999
        with self.assertRaises(GrayError) as got:self.api.submit(body)
        self.assertEqual(got.exception.code,'script_request_id_conflict')
    def test_crash_reconcile_cleanup_only(self):
        body=self.body();spec=self.submit(body);worker=m.BatchWorker(spec,self.w.factory);worker.prepare(0);self.b.state='dead';self.api.reconcile(body['request_id']);clean=dict(self.b.specs[-1],global_lock=str(self.guard),native_jobs=str(self.jobs));r=m.run_worker(clean,self.w.factory)
        self.assertTrue(r['cleanup_confirmed']);self.assertEqual(len(self.w.created),1);self.assertEqual(self.w.executed,[]);self.assertEqual(len(self.w.deleted),1)
        with self.assertRaises((ValueError,FileExistsError)):m.run_worker(spec,self.w.factory)
    def test_unknown_create_holds_capacity(self):
        self.w.ambiguous=0;body,spec,r=self.runone();self.assertEqual(r['status'],'needs_attention');self.assertEqual(r['unknown_creation_count'],1);self.assertFalse(self.api.inventory()['available']);self.api.reconcile(body['request_id']);clean=dict(self.b.specs[-1],global_lock=str(self.guard),native_jobs=str(self.jobs));r=m.run_worker(clean,self.w.factory);self.assertEqual(r['unknown_creation_count'],1);self.assertEqual(self.w.executed,[])
    def test_preflight_failure_no_gate_release(self):
        self.w.prepare_failure=0;body,spec,r=self.runone(self.body(16));self.assertEqual(self.w.executed,[]);self.assertNotIn('release_at',r);self.assertTrue(r['cleanup_confirmed']);self.assertEqual(r['status'],'failed')
    def test_transport_failure_never_passed(self):
        self.w.transport_fails=True;body,spec,r=self.runone();self.assertEqual(r['status'],'failed');self.assertEqual(r['members'][0]['exit_code'],0);self.assertEqual(r['members'][0]['transport_error'],'sandbox_command_failed')
    def test_cleanup_not_confirmed_never_claims_stopped(self):
        self.w.delete_fails=True;body,spec,r=self.runone();self.assertEqual(r['status'],'needs_attention');self.assertFalse(r['cleanup_confirmed']);self.assertNotIn('process_stopped_by_deletion',r['members'][0]);self.api.cancel(body['request_id']);self.assertFalse(self.api.get(body['request_id'])['batch']['cleanup_confirmed'])
    def test_cancel_deletes_owned(self):
        self.w.block=threading.Event();body=self.body();spec=self.submit(body);result=[];thread=threading.Thread(target=lambda:result.append(m.run_worker(spec,self.w.factory)));thread.start();self.assertTrue(self.w.started.wait(10));self.api.cancel(body['request_id']);thread.join(20);self.assertFalse(thread.is_alive());self.assertEqual(result[0]['status'],'cancelled');self.assertTrue(result[0]['members'][0]['process_stopped_by_deletion'])
    def test_global_shared_lock_blocks_create(self):
        with open(self.guard) as f:
            fcntl.flock(f,fcntl.LOCK_SH);body,spec,r=self.runone()
        self.assertEqual(self.w.created,[]);self.assertEqual(r['status'],'failed');self.assertEqual(r['error'],'script_global_capacity_busy')
    def test_native_unclean_blocks_submit(self):
        f=self.jobs/'fixture';f.mkdir();atomic_json(f/'job.json',{'status':'failed','result':{'cleanup_confirmed':False}});self.assertFalse(self.api.inventory()['available'])
        with self.assertRaises(GrayError) as got:self.api.submit(self.body())
        self.assertEqual(got.exception.code,'script_native_capacity_unconfirmed');self.assertEqual(self.b.specs,[])
    def test_artifact_and_preview_guards(self):
        with self.assertRaises(GrayError):self.api.artifact('../outside','json')
        text,truncated=m._preview('文'*10000);self.assertLessEqual(len(text.encode()),4096);self.assertTrue(truncated);self.assertEqual(m._csv_text(' \t=cmd'),"' \t=cmd")
    def test_invalid_result_metrics_never_passed(self):
        for change in ({'exit_code':False},{'guest_duration_seconds':float('nan')},{'timed_out':0},{'stdout_bytes':-1}):
            with self.subTest(change=change):
                self.w.result_patch=change
                body,spec,r=self.runone()
                self.assertEqual(r['status'],'failed')
                self.assertEqual(r['members'][0]['status'],'execution_unknown')
    def test_cleanup_truthiness_does_not_release_capacity(self):
        body,spec,r=self.runone();folder=Path(spec['folder']);batch=json.loads((folder/'batch.json').read_text())
        batch['cleanup_confirmed']='true';atomic_json(folder/'batch.json',batch)
        self.assertFalse(self.api.inventory()['available'])
        batch['cleanup_confirmed']=True;batch['unknown_creation_count']=False;atomic_json(folder/'batch.json',batch)
        self.assertFalse(self.api.inventory()['available'])

class SystemdTests(unittest.TestCase):
    def test_unit_nonce_pid_starttime_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);rid=str(uuid.uuid4());execution=m.SystemdScriptBackend.prepare(rid,0,'run')
            fields={'Id':execution['unit'],'LoadState':'loaded','ActiveState':'active','SubState':'running','MainPID':'123','Description':m.SystemdScriptBackend.description(rid,execution),'ControlGroup':'/system.slice/'+execution['unit']}
            def run(*args,**kw):return subprocess.CompletedProcess(args,0,'\n'.join(k+'='+v for k,v in fields.items()),'')
            backend=m.SystemdScriptBackend(run)
            atomic_json(folder/'worker-0-started.json',{'pid':123,'process_start_ticks':'456','execution':execution})
            with patch.object(m,'_start_ticks',return_value='456'):
                self.assertEqual(backend.status(folder,rid,execution),'alive')
            with patch.object(m,'_start_ticks',return_value='457'):
                self.assertEqual(backend.status(folder,rid,execution),'unknown')
            fields['Description']='different owner'
            with patch.object(m,'_start_ticks',return_value='456'):
                self.assertEqual(backend.status(folder,rid,execution),'unknown')
    def test_missing_unit_unknown_ack_never_proves_dead(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);rid=str(uuid.uuid4());execution=m.SystemdScriptBackend.prepare(rid,0,'run')
            def run(*args,**kw):return subprocess.CompletedProcess(args,4,'Id='+execution['unit']+'\nLoadState=not-found\n','')
            backend=m.SystemdScriptBackend(run)
            atomic_json(folder/'worker-0-launch.json',{'ack':'unknown'})
            self.assertEqual(backend.status(folder,rid,execution),'unknown')
            atomic_json(folder/'worker-0-launch.json',{'ack':'accepted'})
            self.assertEqual(backend.status(folder,rid,execution),'dead')
    def test_launch_intent_persists_before_timeout_no_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);rid=str(uuid.uuid4());execution=m.SystemdScriptBackend.prepare(rid,0,'run');spec={'request_id':rid,'execution':execution}
            def run(*args,**kw):raise subprocess.TimeoutExpired('systemd-run',15)
            backend=m.SystemdScriptBackend(run)
            with self.assertRaises(subprocess.TimeoutExpired):backend.launch(folder,spec)
            self.assertEqual(json.loads((folder/'worker-0-launch.json').read_text())['ack'],'unknown')
            with self.assertRaises(FileExistsError):backend.launch(folder,spec)

class WrapperTests(unittest.TestCase):
    def runfixture(self,source,timeout=10):
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp);(f/'wrapper.py').write_text(m.GUEST_WRAPPER);p={'argv':[sys.executable,'-c',source],'cwd':tmp,'timeout':timeout,'output_limit':m.OUTPUT_BYTES,'result_path':str(f/'result.json')};(f/'payload.json').write_text(json.dumps(p));subprocess.run([sys.executable,str(f/'wrapper.py'),str(f/'payload.json')],check=True,timeout=20);return json.loads((f/'result.json').read_text())
    def test_both_streams_bounded_monotonic(self):
        r=self.runfixture("import sys;sys.stdout.write('x'*100000);sys.stderr.write('y'*100001)");self.assertEqual(r['exit_code'],0);self.assertEqual((r['stdout_bytes'],r['stderr_bytes']),(100000,100001));self.assertEqual(len(r['stdout']),m.OUTPUT_BYTES);self.assertTrue(r['stdout_truncated'] and r['stderr_truncated']);self.assertGreater(r['guest_duration_seconds'],0)
    def test_own_process_timeout(self):
        r=self.runfixture('import time;time.sleep(5)',.1);self.assertTrue(r['timed_out']);self.assertNotEqual(r['exit_code'],0);self.assertLess(r['guest_duration_seconds'],3)
if __name__=='__main__':unittest.main()

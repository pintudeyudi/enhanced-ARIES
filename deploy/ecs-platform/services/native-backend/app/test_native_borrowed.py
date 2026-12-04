import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from native_borrowed import install_borrowed_adapter,process_snapshot
from native_gray_adapter import GateState,install_connection,GRAY


class Failure(Exception):
    def __init__(self,code,status=400):self.code,self.status=code,status;super().__init__(code)


class State:
    def __init__(self):
        self.mutex=threading.RLock();self.data={};self.restart_closed=False;self.saved=[];self.audits=[]
        self.options=SimpleNamespace(expected_template='ppt',expected_build='build')
    def persist(self):self.saved.append(json.loads(json.dumps(self.data)))
    def audit(self,*args,**kwargs):self.audits.append((args,kwargs))


class BaseAdapter:
    def __init__(self):
        self.lock=threading.RLock();self.records={};self.live={};self.jobs={};self.retained_output_bytes=0
        self.deleted=[];self.created=[];self.request_timeout=30
        self.box=SimpleNamespace(sandbox_id='existing',commands=SimpleNamespace())
        self.sdk=SimpleNamespace(request=lambda *a,**kw:(200,{'state':'running'}),connect=lambda *a:self.box)
    def persist(self):pass
    def remember_cloud_id(self,handle,sid):self.records[handle]['cloud_id']=sid
    def create(self,body):
        handle=body['sandbox'];self.records[handle]={'state':'allocating'}
        box=self.create_sandbox(handle,body['template'],body['timeout_seconds'],body['allow_internet_access'])
        self.records[handle].update(state='active',cloud_id=box.sandbox_id)
        self.live[handle]=box;self.jobs[handle]={}
        return {'sandbox':handle,'state':'active'}
    def create_sandbox(self,handle,*args):
        self.created.append(handle);return SimpleNamespace(sandbox_id='verifier')
    def kill(self,body):
        self.deleted.append(self.records[body['sandbox']]['cloud_id']);return {'absence_confirmed':True}
    def dispatch(self,action,body):
        if action=='start':return self.start(body)
        if action=='upload':return self.upload(body)
        if action=='kill':return self.kill(body)
        raise Failure('unknown_operation',404)
    def start(self,body):
        # Match the real adapter gap: entry active check, payload validation,
        # then a later lock for job reservation and SDK submission.
        handle=body['sandbox']
        with self.lock:
            if self.records[handle]['state']!='active':raise Failure('sandbox_not_active',409)
        if getattr(self,'before_registration',None):
            self.before_registration.set();self.continue_registration.wait(2)
        job=SimpleNamespace(condition=threading.Condition(),done=True,events=[{'exit_code':0}],bytes=0,released=False)
        with self.lock:self.jobs[handle][body['process']]=job
        return {'process':body['process']}
    def upload(self,body):raise TimeoutError('remote upload outcome unknown')


class BorrowedTests(unittest.TestCase):
    def setUp(self):
        self.state=State();module=SimpleNamespace(AgentSphereAdapter=BaseAdapter,Failure=Failure)
        self.cls=install_borrowed_adapter(module,self.state,{'sandboxID':'existing'})
        self.adapter=self.cls()
        self.snapshot=patch('native_borrowed.process_snapshot',return_value={(1,100)})
        self.snapshot.start()
    def tearDown(self):self.snapshot.stop()
    def body(self,**kwargs):
        return {'sandbox':'task-handle','template':'ppt:build','timeout_seconds':2100,
                'purpose':'task','run_id':'run-1','task_id':'task-1','allow_internet_access':True,**kwargs}
    def test_task_and_verifier_are_explicit_not_first_create_order(self):
        with self.assertRaises(Failure):self.adapter.create(self.body(purpose='evaluation',allow_internet_access=False))
        body=self.body();body.pop('purpose')
        with self.assertRaises(Failure):self.adapter.create(body)
        self.assertEqual(self.adapter.created,[])
        task=self.adapter.create(self.body())
        self.assertTrue(task['borrowed_task']);self.assertEqual(task['scope'],'borrowed_task')
        self.assertEqual(task['run_id'],'run-1');self.assertTrue(task['retained'])
        with self.assertRaises(Failure):self.adapter.create(self.body(sandbox='second-task'))
        with self.assertRaises(Failure):self.adapter.create(self.body(sandbox='bad-verifier',purpose='evaluation',run_id='other',allow_internet_access=False))
        self.adapter.create(self.body(sandbox='verifier-handle',purpose='evaluation',allow_internet_access=False))
        self.assertEqual(self.adapter.created,['verifier-handle'])
        release=self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
        self.assertTrue(release['lease_released']);self.assertFalse(release['absence_confirmed'])
        self.assertEqual(release['task_id'],'task-1');self.assertTrue(release['processes_clear'])
        self.assertEqual(self.adapter.deleted,[])
        self.adapter.kill({'sandbox':'verifier-handle'})
        self.assertEqual(self.adapter.deleted,['verifier'])
        self.assertEqual(self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'}),release)

    def test_unknown_command_submission_blocks_release_without_delete(self):
        self.adapter.create(self.body());self.adapter.jobs['task-handle']['unknown']=None
        with self.assertRaises(Failure):self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
        self.assertEqual(self.adapter.deleted,[])
        self.assertNotEqual(self.state.data['borrowed']['status'],'released')

    def test_release_rejects_wrong_or_missing_occurrence_binding(self):
        self.adapter.create(self.body())
        for body in ({'sandbox':'task-handle'}, {'sandbox':'task-handle','purpose':'task','run_id':'other','task_id':'task-1'}, {'sandbox':'task-handle','purpose':'evaluation','run_id':'run-1','task_id':'task-1'}):
            with self.assertRaises(Failure):self.adapter.kill(body)
            self.assertEqual(self.adapter.records['task-handle']['state'],'active')
        self.assertEqual(self.adapter.close(),[])
        self.assertEqual(self.adapter.deleted,[])
        self.assertEqual(self.state.data['borrowed']['status'],'released')

    def test_failed_terminal_receipt_blocks_release(self):
        self.adapter.create(self.body())
        self.adapter.jobs['task-handle']['process']=SimpleNamespace(condition=threading.Condition(),done=True,events=[{'error_code':'process_transport_failed'}])
        with self.assertRaises(Failure):self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
        self.assertEqual(self.adapter.deleted,[])

    def test_new_guest_process_or_restart_without_handle_never_claims_clean(self):
        self.adapter.create(self.body())
        with patch('native_borrowed.process_snapshot',return_value={(1,100),(42,200)}):
            with self.assertRaises(Failure) as error:self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
            self.assertEqual(error.exception.code,'borrowed_descendant_processes_remain')
        self.adapter.live.clear()
        with self.assertRaises(Failure):self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
        self.assertEqual(self.adapter.deleted,[])

    def test_task_network_policy_cannot_relabel_a_verifier(self):
        with self.assertRaises(Failure):self.adapter.create(self.body(allow_internet_access=False))
        self.assertEqual(self.adapter.records,{})

    def test_kill_drains_start_admitted_before_job_registration(self):
        self.adapter.create(self.body())
        entered=threading.Event();resume=threading.Event()
        self.adapter.before_registration=entered;self.adapter.continue_registration=resume
        starts=[];releases=[];failures=[]
        def start():
            try:starts.append(self.adapter.dispatch('start',{'sandbox':'task-handle','process':'one'}))
            except BaseException as exc:failures.append(exc)
        def kill():
            try:releases.append(self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'}))
            except BaseException as exc:failures.append(exc)
        starting=threading.Thread(target=start);starting.start()
        self.assertTrue(entered.wait(1));self.assertEqual(self.adapter.admitted,1)
        stopping=threading.Thread(target=kill);stopping.start()
        for _ in range(100):
            if self.adapter.lease_closing:break
            time.sleep(.005)
        try:
            self.assertTrue(self.adapter.lease_closing)
            self.assertEqual(releases,[])
            self.assertTrue(stopping.is_alive())
            self.assertEqual(self.adapter.records['task-handle']['state'],'active')
            with self.assertRaises(Failure):self.adapter.dispatch('start',{'sandbox':'task-handle','process':'late'})
            self.assertEqual(self.adapter.admitted,1)
        finally:
            resume.set();starting.join(2);stopping.join(2)
        self.assertFalse(starting.is_alive());self.assertFalse(stopping.is_alive())
        self.assertEqual(failures,[])
        self.assertEqual(starts,[{'process':'one'}])
        self.assertTrue(releases[0]['lease_released'])
        self.assertEqual(self.adapter.admitted,0)
        self.assertEqual(self.adapter.deleted,[])

    def test_unknown_admitted_upload_blocks_release_after_handler_returns(self):
        self.adapter.create(self.body())
        with self.assertRaises(TimeoutError):self.adapter.dispatch('upload',{'sandbox':'task-handle'})
        self.assertEqual(self.adapter.admitted,0)
        self.assertTrue(self.adapter.admission_uncertain)
        with self.assertRaises(Failure):self.adapter.kill({'sandbox':'task-handle','purpose':'task','run_id':'run-1','task_id':'task-1'})
        self.assertTrue(self.adapter.lease_closing)
        self.assertNotEqual(self.state.data['borrowed']['status'],'released')
        self.assertEqual(self.adapter.deleted,[])

    def test_connection_gate_hard_rejects_borrowed_physical_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts=SimpleNamespace(counter_file=str(Path(tmp)/'count.json'),audit_log=str(Path(tmp)/'audit.jsonl'),expected_template='ppt',expected_build='build',expected_image='image@sha256:test',expected_gateway='https://gateway.example',expected_api_architecture='x86_64',expected_guest_architecture='x86_64',borrowed_sandbox_id='existing')
            gate=GateState(opts)
            class BaseConnection:
                def __init__(self):self.api_url=GRAY;self.gateway_url=opts.expected_gateway
            module=SimpleNamespace(Connection=BaseConnection,Failure=Failure)
            cls=install_connection(module,gate)
            try:
                with self.assertRaises(Failure) as error:cls().request('DELETE','/sandboxes/existing')
                self.assertEqual(error.exception.code,'borrowed_physical_delete_forbidden')
                self.assertEqual(gate.max_creations,1)
            finally:
                import os
                os.close(gate.audit_fd);os.close(gate.lock_fd)


if __name__=='__main__':unittest.main()

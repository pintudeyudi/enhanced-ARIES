"""Resident reuse lifecycle tests use only fake providers; no cloud calls."""
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server import Engine, GrayError


class Provider:
    def __init__(self):
        self.lock=threading.RLock()
        self.locks={}
        self.quarantined={}
        self.deleted=[]
        self.prepared=[]
        self.released=[]
        self.terminals=set()
        self.recovery=[]

    def redact(self,value):return str(value)
    def recover_benchmark_sandboxes(self):return self.recovery
    def reserve_job(self,sid,arch,owner,kind='resources'):
        with self.lock:
            if arch!='x86':raise GrayError('sandbox_architecture_mismatch',409)
            if sid in self.locks:raise GrayError('sandbox_busy',409)
            if sid in self.quarantined:raise GrayError('sandbox_quarantined',409)
            if sid in self.terminals:raise GrayError('sandbox_terminal_active',409)
            self.locks[sid]=owner;self.prepared.append((sid,owner))
            return {'id':sid,'state':'running','architecture':'x86','owned':True,'allowed':True,'locked':True}
    def prepare_benchmark(self,sid,arch,owner):
        if self.locks.get(sid)!=owner:raise GrayError('sandbox_busy',409)
        return {'id':sid,'state':'running','architecture':'x86','owned':True,'allowed':True,'locked':True}
    prepare_harness=prepare_benchmark
    def release(self,sid,owner):
        with self.lock:
            if self.locks.get(sid)==owner:self.locks.pop(sid)
            self.released.append((sid,owner))
    def quarantine_benchmark(self,sid,owner,reason):
        with self.lock:
            self.quarantined[sid]=reason
            if self.locks.get(sid)==owner:self.locks.pop(sid)
    def delete(self,sid,owner=None):
        with self.lock:
            if sid in self.locks and self.locks[sid]!=owner:raise GrayError('sandbox_busy',409)
            self.deleted.append(sid)
        return {'absence_confirmed':True}


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.provider=Provider()
        self.engine=Engine(self.provider,self.tmp.name)
        self.engines=[self.engine]
    def tearDown(self):
        for engine in self.engines:engine.residents.close()
        self.tmp.cleanup()
    def body(self,request='test',**extra):
        return {'kind':'resources','architecture':'x86','request_id':request,
                'cases':['cpu-sysbench-1'],'sandbox_id':'resident-test',**extra}
    def finish(self,jid):
        for _ in range(300):
            job=self.engine.get(jid)
            if job['status'] not in ('queued','creating','running','cleaning','cancelling'):return job
            time.sleep(.01)
        self.fail('worker did not finish')
    @staticmethod
    def safe_result(status='completed'):
        return {'status':status,'cases':[],'execution_stopped':True,'safe_to_reuse':True,
                'scratch_cleanup':{'status':'removed','path':'/tmp/aries-gray-bench-test'}}

    def test_success_keeps_box_and_allows_repeat_without_creating(self):
        with patch('server.run_suite',return_value=self.safe_result()) as suite:
            first=self.engine.start(self.body())
            self.assertEqual(self.finish(first['id'])['status'],'completed')
            second=self.engine.start(self.body('second'))
            job=self.finish(second['id'])
        self.assertEqual(suite.call_count,2)
        self.assertTrue(suite.call_args.kwargs['borrowed'])
        self.assertEqual(self.provider.deleted,[])
        self.assertEqual(len(self.provider.prepared),2)
        self.assertEqual(job['source_sandbox_id'],'resident-test')
        self.assertEqual(job['cache_state'],'reused_uncontrolled')
        self.assertTrue(job['cleanup']['retained'])
        self.assertFalse(job['cleanup']['quarantined'])

    def test_known_case_failure_keeps_box_and_unlocks(self):
        with patch('server.run_suite',return_value=self.safe_result('failed')):
            job=self.finish(self.engine.start(self.body())['id'])
        self.assertEqual(job['status'],'failed')
        self.assertEqual(self.provider.deleted,[])
        self.assertFalse(self.provider.locks)
        self.assertFalse(self.provider.quarantined)

    def test_duplicate_and_competing_submit_and_cancel_keep_exclusion(self):
        entered=threading.Event();finish=threading.Event()
        def suite(*args,**kwargs):
            entered.set();finish.wait(3)
            return self.safe_result('cancelled' if args[6].is_set() else 'completed')
        with patch('server.run_suite',side_effect=suite):
            first=self.engine.start(self.body())
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.engine.start(self.body())['id'],first['id'])
            self.assertEqual(len(self.provider.prepared),1)
            with self.assertRaises(GrayError):self.engine.start(self.body('competing'))
            cancelled=self.engine.cancel(first['id'])
            self.assertEqual(cancelled['status'],'cancelling')
            self.assertEqual(self.provider.deleted,[])
            self.assertIn('resident-test',self.provider.locks)
            with self.assertRaises(GrayError):self.provider.delete('resident-test')
            finish.set()
            job=self.finish(first['id'])
        self.assertEqual(job['status'],'cancelled')
        self.assertTrue(job['cleanup']['retained'])
        self.assertFalse(self.provider.locks)
        self.assertEqual(self.provider.deleted,[])

    def test_unknown_outcome_is_retained_and_quarantined(self):
        result={'status':'failed','cases':[],'execution_stopped':False,'safe_to_reuse':False,
                'scratch_cleanup':{'status':'skipped_execution_unknown'}}
        with patch('server.run_suite',return_value=result):
            job=self.finish(self.engine.start(self.body())['id'])
        self.assertEqual(self.provider.deleted,[])
        self.assertTrue(job['cleanup']['quarantined'])
        self.assertIn('resident-test',self.provider.quarantined)
        with self.assertRaises(GrayError):self.engine.start(self.body('retry'))

    def test_uncaught_worker_failure_does_not_unlock(self):
        with patch('server.run_suite',side_effect=RuntimeError('transport failed')):
            job=self.finish(self.engine.start(self.body())['id'])
        self.assertEqual(job['status'],'failed')
        self.assertTrue(job['cleanup']['quarantined'])
        self.assertEqual(self.provider.deleted,[])

    def test_architecture_and_terminal_gate_reject_before_enqueue(self):
        with self.assertRaises(GrayError):self.engine.start(self.body(architecture='arm'))
        self.provider.terminals.add('resident-test')
        with self.assertRaises(GrayError):self.engine.start(self.body('terminal'))
        self.assertEqual(self.engine.jobs,{})
        self.assertEqual(self.provider.prepared,[])

    def test_native_incompatible_fields_and_endpoint_override_stay_rejected(self):
        for body in (self.body(kind='ppt_replay'), self.body(endpoint='https://production.example')):
            with self.assertRaises(GrayError):self.engine.start(body)
        self.assertEqual(self.provider.prepared,[])

    def test_all_native_kinds_keep_selected_box_and_release_only_safe_lease(self):
        class Native:
            def capabilities(self):return {kind:{'available':True,'reusable':True} for kind in ('ppt_replay','custom','custom_replay')}
            def run(inner,job,*args):return {**self.safe_result(),'borrowed_lease':{'status':'released'}}
        self.engine.native=Native()
        self.engine.jobs['source']={'id':'source','kind':'custom','replay_available':True,'status':'completed',
            'request_id':'old','request_digest':'old','created_at':'2026-11-03T00:00:00+00:00'}
        for kind in ('ppt_replay','custom','custom_replay'):
            body={'kind':kind,'architecture':'x86','request_id':kind,'sandbox_id':'resident-test'}
            if kind=='custom':body.update(prompt='make a document',acknowledge_real_model=True)
            if kind=='custom_replay':body['source_job_id']='source'
            result=self.finish(self.engine.start(body)['id'])
            self.assertEqual(result['status'],'completed')
            self.assertTrue(result['cleanup']['retained'])
            self.assertEqual(result['cleanup']['native_lease']['status'],'released')
        self.assertEqual(self.provider.deleted,[])

    def test_slow_fresh_gate_does_not_hold_engine_lock(self):
        entered=threading.Event();ready=threading.Event()
        def prepare(sid,arch,owner):
            entered.set();ready.wait(2)
            return {'id':sid,'state':'running'}
        with patch.object(self.provider,'prepare_benchmark',side_effect=prepare),patch('server.run_suite',return_value=self.safe_result()):
            job=self.engine.start(self.body())
            self.assertTrue(entered.wait(1))
            self.assertTrue(self.engine.lock.acquire(timeout=.1))
            self.engine.lock.release()
            self.assertEqual(self.engine.get(job['id'])['status'],'creating')
            ready.set();self.finish(job['id'])

    def test_template_precheck_blocks_before_native_and_quarantines_only_unknown_execution(self):
        from unittest.mock import Mock
        native=Mock()
        native.capabilities.return_value={'ppt_replay':{'available':True,'reusable':True}}
        self.engine.native=native
        box={'id':'resident-test','template_id':'chosen-template','build_id':'chosen-build','harness_compatibility':'precheck_required'}
        body={'kind':'ppt_replay','architecture':'x86','request_id':'precheck','sandbox_id':'resident-test'}
        for stopped in (True,False):
            outcome={'status':'blocked','missing_required':['command:soffice'],'execution_stopped':stopped}
            with patch.object(self.provider,'prepare_harness',return_value=box),patch('server.check_harness_dependencies',return_value=outcome):
                result=self.finish(self.engine.start({**body,'request_id':'precheck-'+str(stopped)})['id'])
            self.assertEqual(result['status'],'failed')
            self.assertEqual(result['cleanup']['quarantined'],not stopped)
            self.assertFalse(result['result']['benchmark_started'])
            self.assertEqual(result['result']['sandbox_identity']['build_id'],'chosen-build')
            self.assertEqual(result['template_preflight']['missing_required'],['command:soffice'])
        native.run.assert_not_called();self.assertEqual(self.provider.deleted,[])

    def test_valid_selected_harness_preserves_fingerprint_and_identity(self):
        from unittest.mock import Mock
        native=Mock();native.capabilities.return_value={'ppt_replay':{'available':True,'reusable':True}}
        native.run.return_value=self.safe_result();self.engine.native=native
        box={'id':'resident-test','template_id':'chosen','build_id':'fixed','harness_compatibility':'precheck_required'}
        precheck={'status':'passed','checks':[],'execution_stopped':True}
        fp={'status':'observed','kernel_release':'fixture-kernel','execution_stopped':True}
        with patch.object(self.provider,'prepare_harness',return_value=box),patch('server.check_harness_dependencies',return_value=precheck),patch('server.capture_guest_fingerprint',return_value=fp):
            result=self.finish(self.engine.start({'kind':'ppt_replay','architecture':'x86','request_id':'valid-template','sandbox_id':'resident-test'})['id'])
        self.assertEqual(result['status'],'completed');native.run.assert_called_once()
        self.assertEqual(result['result']['sandbox_identity']['build_id'],'fixed')
        self.assertEqual(result['result']['environment']['kernel'],'fixture-kernel')
        self.assertFalse(result['cleanup']['quarantined'])

    def test_restart_quarantines_without_deleting_even_recovery_record(self):
        folder=Path(self.tmp.name)/'restart';folder.mkdir()
        job={**self.body(),'id':'restart','status':'running','sandbox_mode':'reused',
             'source_sandbox_id':'resident-test','created_at':'2026-11-03T00:00:00+00:00',
             'request_digest':'unused','logs':[]}
        (folder/'job.json').write_text(json.dumps(job))
        self.provider.recovery=[{'sandbox_id':'resident-test','job_id':'restart'}]
        restarted=Engine(self.provider,self.tmp.name);self.engines.append(restarted)
        time.sleep(.03)
        self.assertEqual(restarted.get('restart')['status'],'interrupted')
        self.assertEqual(self.provider.deleted,[])
        self.assertIn('resident-test',self.provider.quarantined)

    def test_shutdown_keeps_running_borrowed_and_blocks_new_submit(self):
        entered=threading.Event();finish=threading.Event()
        def suite(*args,**kwargs):
            entered.set();finish.wait(3);return self.safe_result('cancelled')
        with patch('server.run_suite',side_effect=suite):
            job=self.engine.start(self.body());self.assertTrue(entered.wait(1))
            self.engine.stop()
            self.assertEqual(self.provider.deleted,[])
            with self.assertRaises(GrayError):self.engine.start(self.body('shutdown'))
            self.engine.quarantine_unfinished_borrowed()
            self.assertIn('resident-test',self.provider.quarantined)
            finish.set();self.finish(job['id'])


if __name__=='__main__':unittest.main()

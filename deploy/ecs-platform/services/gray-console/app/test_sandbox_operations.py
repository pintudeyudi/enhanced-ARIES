import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from sandbox_operations import SandboxOperations
from gray_provider import GrayError
from server import Engine

class Provider:
    def __init__(self):
        self.started=threading.Event();self.release=threading.Event();self.calls=0;self.fail=None
        self.snapshot={'attempt_status':'not_found'}
    def redact(self,s):return str(s).replace('SECRET','[REDACTED]')
    def create(self,architecture,**kw):
        self.calls+=1;self.create_kwargs=kw;self.snapshot={'attempt_status':'reserved'}
        self.started.set();kw['on_progress']('create_submit');self.release.wait(3)
        if self.fail:raise self.fail
        self.snapshot={'attempt_status':'ready','sandbox_id':'box','owned':True,'deleted':False,'identity_matches':True}
        return self.get('box')
    def get(self,sid):return {'id':sid,'allowed':True,'architecture':'x86','state':'running'}
    def creation_operation_snapshot(self,_):return self.snapshot.copy()
    def list_sandboxes(self):return []
    def template_inventory(self):self.release.wait(3);return [{'status':'ready'}]

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Provider()
        self.ops=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        self.body={'request_id':'test-one','architecture':'x86','ttl_seconds':1800}
    def tearDown(self):
        self.p.release.set()
        deadline=time.monotonic()+4
        while self.ops.busy() and time.monotonic()<deadline:time.sleep(.01)
        self.tmp.cleanup()
    def wait(self,status):
        for _ in range(300):
            row=self.ops.get('test-one')
            if row['status']==status:return row
            time.sleep(.01)
        self.fail('operation never reached '+status)
    def test_slow_cloud_returns_immediately_and_retries_same_id_once(self):
        start=time.monotonic();first=self.ops.start(self.body)
        self.assertLess(time.monotonic()-start,.25)
        self.assertTrue(self.p.started.wait(1))
        self.assertEqual(self.ops.start(self.body)['id'],first['id'])
        self.assertEqual(self.p.calls,1)
        with self.assertRaises(GrayError):self.ops.start({**self.body,'architecture':'arm'})
        with self.assertRaises(GrayError):self.ops.start({**self.body,'request_id':'different'})
        self.assertIn('等待平台分配',self.ops.get('test-one')['phase'])
        self.p.release.set();row=self.wait('ready')
        self.assertEqual(row['sandbox_id'],'box')
        self.assertNotIn('digest',row)
        persisted=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        self.assertEqual(persisted.start(self.body)['status'],'ready')
        self.assertEqual(self.p.calls,1)
    def test_unknown_create_blocks_new_request_even_after_browser_retry(self):
        self.p.fail=GrayError('network_unknown');self.p.release.set()
        self.ops.start(self.body);self.wait('uncertain')
        self.assertEqual(self.ops.start(self.body)['status'],'uncertain')
        with self.assertRaises(GrayError):self.ops.start({**self.body,'request_id':'other'})
        self.assertEqual(self.p.calls,1)
    def test_restart_recovers_ready_ledger_without_recreating_or_deleting(self):
        self.p.release.set();self.ops.start(self.body);self.wait('ready')
        self.ops.update(self.ops.records['test-one'],status='running')
        other=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        for _ in range(100):
            if not other.busy():break
            time.sleep(.01)
        self.assertEqual(other.get('test-one')['status'],'ready')
        self.assertEqual(self.p.calls,1)
    def test_restart_before_reservation_cannot_create(self):
        record={**self.body,'id':'test-one','status':'queued','created_at':'2026-11-03T00:00:00+00:00'}
        self.ops.update(record)
        other=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        for _ in range(100):
            if not other.busy():break
            time.sleep(.01)
        self.assertEqual(other.get('test-one')['status'],'failed')
        self.assertEqual(self.p.calls,0)
    def test_inventory_not_blocked_by_template_refresh(self):
        e=Engine(self.p,Path(self.tmp.name)/'jobs')
        start=time.monotonic();data=e.sandbox_inventory()
        self.assertLess(time.monotonic()-start,.25)
        self.assertEqual(data['sandboxes'],[])
        self.assertTrue(data['templates_refreshing'])
        self.p.release.set()
        for _ in range(100):
            if not e.template_refreshing:break
            time.sleep(.01)
        self.assertEqual(e.sandbox_inventory()['templates'],[{'status':'ready'}])
    def test_unknown_fields_fail_closed(self):
        for extra in ({'endpoint':'production'},{'template_id':'any'},{'ttl_seconds':True}):
            with self.assertRaises(GrayError):self.ops.start({**self.body,**extra})
        self.assertEqual(self.p.calls,0)
    def test_selected_template_build_is_pinned_and_changes_idempotency(self):
        body={**self.body,'template_id':'template-new','build_id':'build-fixed'}
        self.ops.start(body)
        self.assertTrue(self.p.started.wait(1))
        self.assertEqual(self.p.create_kwargs['template_id'],'template-new')
        self.assertEqual(self.p.create_kwargs['build_id'],'build-fixed')
        self.assertEqual(self.ops.start(body)['id'],'test-one')
        with self.assertRaises(GrayError):self.ops.start({**body,'build_id':'new-build'})
        self.assertEqual(self.p.calls,1)
        self.p.release.set();self.wait('ready')
    def test_partial_or_invalid_template_selector_never_submits(self):
        for fields in ({'build_id':'build'},{'template_id':'template','build_id':None},
                       {'template_id':'../production','build_id':'build'},
                       {'template_id':'template','build_id':'https://prod'}):
            with self.assertRaises(GrayError):self.ops.start({**self.body,**fields})
        self.assertEqual(self.p.calls,0)
    def test_recovered_selected_identity_mismatch_is_not_ready(self):
        self.p.release.set()
        self.ops.start({**self.body,'template_id':'tpl','build_id':'build'});self.wait('ready')
        self.ops.update(self.ops.records['test-one'],status='running')
        other=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        for _ in range(100):
            if not other.busy():break
            time.sleep(.01)
        row=other.get('test-one')
        self.assertEqual(row['status'],'uncertain')
        self.assertEqual(row['error'],'recovered_sandbox_template_mismatch')
        self.assertEqual(self.p.calls,1)
    def test_rejected_but_identified_sandbox_stays_blocked_until_deleted(self):
        def rejected(*args,**kwargs):
            self.p.snapshot={'attempt_status':'rejected','sandbox_id':'box','owned':True,'deleted':False,'identity_matches':True}
            raise GrayError('gray_creation_unconfirmed')
        self.p.create=rejected
        self.ops.start(self.body);self.wait('uncertain')
        with self.assertRaises(GrayError):self.ops.start({**self.body,'request_id':'other'})
        other=SandboxOperations(self.p,self.tmp.name,lambda x:x)
        for _ in range(100):
            if not other.busy():break
            time.sleep(.01)
        self.assertEqual(other.get('test-one')['status'],'uncertain')
        self.p.snapshot['deleted']=True
        self.assertEqual(other.get('test-one')['status'],'failed')

    def test_resident_create_and_failure_keep_identity_without_duplicate_create(self):
        residents=Mock()
        residents.set.side_effect=GrayError('sandbox_renewal_expiry_unconfirmed')
        residents.snapshot.return_value={'sandbox_id':'box','status':'error','enabled':True,'error':'sandbox_renewal_expiry_unconfirmed'}
        self.ops.residents=residents
        self.p.release.set()
        body={**self.body,'keepalive_hours':4}
        self.ops.start(body);row=self.wait('ready')
        self.assertEqual(row['sandbox_id'],'box')
        self.assertEqual(row['ttl_seconds'],3600)
        self.assertEqual(row['keepalive_error'],'sandbox_renewal_expiry_unconfirmed')
        self.assertEqual(row['residency']['status'],'error')
        self.assertEqual(self.ops.start(body)['status'],'ready')
        self.assertEqual(self.p.calls,1)
        residents.set.assert_called_once_with('box',4)
    def test_resident_hours_validation_precedes_create(self):
        for hours in (True,2,24,-1):
            with self.assertRaisesRegex(GrayError,'invalid_keepalive_hours'):
                self.ops.start({**self.body,'keepalive_hours':hours})
        with self.assertRaisesRegex(GrayError,'resident_manager_unavailable'):
            self.ops.start({**self.body,'keepalive_hours':1})
        self.assertEqual(self.p.calls,0)
    def test_recover_resident_creation_does_not_replay_keepalive_setup(self):
        residents=Mock();residents.snapshot.return_value=None;residents.set.return_value={'enabled':True,'status':'active'}
        self.ops.residents=residents
        self.p.release.set();self.ops.start({**self.body,'keepalive_hours':1});self.wait('ready')
        self.ops.update(self.ops.records['test-one'],status='running')
        residents.set.reset_mock()
        other=SandboxOperations(self.p,self.tmp.name,lambda x:x,residents=residents)
        for _ in range(100):
            if not other.busy():break
            time.sleep(.01)
        self.assertEqual(other.get('test-one')['status'],'ready')
        self.assertEqual(other.get('test-one')['keepalive_error'],'resident_setup_interrupted')
        residents.set.assert_not_called();self.assertEqual(self.p.calls,1)

if __name__=='__main__':unittest.main()

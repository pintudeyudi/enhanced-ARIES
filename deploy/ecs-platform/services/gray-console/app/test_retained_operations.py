"""Retained diagnostics admission/recovery/recheck contract; fake cloud only."""
from copy import deepcopy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from gray_provider import GrayError, utc
from sandbox_operations import SandboxOperations
from server import Server


class Provider:
    def __init__(self):
        self.calls=[];self.snapshots={};self.boxes={};self.result='failed'
        self.entered=threading.Event();self.release=threading.Event();self.release.set()
    def redact(self,value):return str(value).replace('SECRET','[REDACTED]')
    def create(self,architecture,**kwargs):
        rid=kwargs['operation_id'];sid='sid-'+rid
        self.calls.append(('create',rid));kwargs['on_progress']('connection_check')
        check={'status':'failed','code':'guest_connection_failed','message':'连接失败',
               'http_status':503,'exception_type':'TimeoutError','checked_at':utc()}
        box={'id':sid,'allowed':True,'architecture':architecture,'state':'running',
             'connectable':False,'diagnostic_retained':True,'connection_check':check,
             'end_at':'2026-11-13T18:00:00+00:00','template_id':kwargs.get('template_id','template-1'),
             'build_id':kwargs.get('build_id','build-1')}
        self.boxes[sid]=box
        self.snapshots[rid]={'attempt_status':'connection_failed','sandbox_id':sid,'owned':True,
            'identity_matches':True,'deleted':False,'diagnostic_retained':True,'connection_check':deepcopy(check)}
        return deepcopy(box)
    def get(self,sid):
        self.calls.append(('get',sid))
        if sid not in self.boxes:raise GrayError('sandbox_not_found',404)
        return deepcopy(self.boxes[sid])
    def creation_operation_snapshot(self,rid):return deepcopy(self.snapshots.get(rid,{'attempt_status':'not_found'}))
    def recheck_connection(self,sid):
        self.calls.append(('recheck',sid));self.entered.set();self.release.wait(3)
        if sid not in self.boxes:raise GrayError('sandbox_not_found',404)
        box=self.boxes[sid];box['diagnostic_retained']=self.result!='verified';box['connectable']=self.result=='verified'
        box['connection_check']={**box['connection_check'],'status':self.result,
            'code':None if self.result=='verified' else 'guest_still_unreachable','checked_at':utc()}
        snapshot=next(row for row in self.snapshots.values() if row['sandbox_id']==sid)
        snapshot.update(attempt_status='ready' if self.result=='verified' else 'connection_failed',
            diagnostic_retained=box['diagnostic_retained'],connection_check=deepcopy(box['connection_check']))
        return deepcopy(box)


class RetainedOperationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.provider=Provider();self.residents=Mock()
        self.ops=SandboxOperations(self.provider,self.temp.name,lambda value:value,self.residents)
        self.body={'request_id':'request-1','architecture':'x86','ttl_seconds':1800}
        self.managers=[self.ops]
    def tearDown(self):
        self.provider.release.set()
        for ops in self.managers:self.wait_idle(ops)
        self.temp.cleanup()
    def wait_idle(self,ops=None):
        ops=ops or self.ops;deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            with ops.lock:idle=not ops.busy() and not ops.retained_checks and not ops.rechecking
            if idle:return
            time.sleep(.005)
        self.fail('background operation did not finish')
    def create(self,**changes):
        self.ops.start({**self.body,**changes});self.wait_idle()
        return self.ops.get(changes.get('request_id',self.body['request_id']))
    def restart(self):
        ops=SandboxOperations(self.provider,self.temp.name,lambda value:value,self.residents)
        self.managers.append(ops);self.wait_idle(ops);return ops
    def test_failed_connection_is_retained_and_does_not_block_another_create(self):
        first=self.create(keepalive_hours=4)
        self.assertEqual(first['status'],'connection_failed');self.assertTrue(first['diagnostic_retained'])
        self.assertEqual(first['sandbox_id'],'sid-request-1');self.assertEqual(first['connection_check']['http_status'],503)
        self.assertTrue(first['manual_renewal_required']);self.residents.set.assert_not_called()
        same=self.ops.start({**self.body,'keepalive_hours':4});self.assertEqual(same['sandbox_id'],first['sandbox_id'])
        second=self.create(request_id='request-2')
        self.assertEqual(second['status'],'connection_failed');self.assertEqual(sum(c[0]=='create' for c in self.provider.calls),2)
    def test_repeated_polling_is_readonly_bounded_and_preserves_elapsed_finish(self):
        row=self.create();finish=row['finished_at'];self.provider.calls.clear()
        self.ops.retained_check_after.clear()
        for _ in range(8):self.ops.get('request-1');self.ops.list()
        self.wait_idle()
        self.assertEqual([c[0] for c in self.provider.calls],['get'])
        self.assertEqual(self.ops.get('request-1')['finished_at'],finish)
    def test_restart_connection_failed_and_inflight_recheck_never_auto_runs_guest(self):
        self.create();self.provider.calls.clear()
        for status in ('connection_failed','rechecking'):
            self.ops.update(self.ops.records['request-1'],status=status)
            ops=self.restart();row=ops.get('request-1')
            self.assertEqual(row['status'],'connection_failed');self.assertFalse(ops.busy())
        self.assertTrue(self.provider.calls);self.assertTrue(all(call[0]=='get' for call in self.provider.calls))
        self.residents.set.assert_not_called()
    def test_running_operation_recovers_retained_snapshot_instead_of_global_uncertain(self):
        self.create();self.ops.update(self.ops.records['request-1'],status='running')
        ops=self.restart();self.assertEqual(ops.get('request-1')['status'],'connection_failed')
        self.managers.remove(self.ops)  # The simulated old process is stopped.
        ops.start({**self.body,'request_id':'new-after-restart'});self.wait_idle(ops)
        self.assertEqual(ops.get('new-after-restart')['status'],'connection_failed')
    def test_explicit_recheck_is_async_deduplicated_and_keeps_original_ttl(self):
        row=self.create(keepalive_hours=4);original_end=row['sandbox']['end_at']
        self.provider.release.clear();self.provider.result='verified'
        before=time.monotonic();pending=self.ops.recheck_connection('request-1')
        self.assertLess(time.monotonic()-before,.2);self.assertEqual(pending['status'],'rechecking')
        self.assertTrue(self.provider.entered.wait(1))
        for _ in range(5):self.assertEqual(self.ops.recheck_connection('request-1')['status'],'rechecking');self.ops.get('request-1')
        self.assertEqual(sum(c[0]=='recheck' for c in self.provider.calls),1)
        # Only this check is busy; new creation admission remains independent.
        self.ops.start({**self.body,'request_id':'second-while-rechecking'})
        self.provider.release.set();self.wait_idle();ready=self.ops.get('request-1')
        self.assertEqual(ready['status'],'ready');self.assertFalse(ready['diagnostic_retained'])
        self.assertEqual(ready['sandbox']['end_at'],original_end);self.assertTrue(ready['manual_renewal_required'])
        self.ops.recheck_connection('request-1');self.assertEqual(sum(c[0]=='recheck' for c in self.provider.calls),1)
        self.residents.set.assert_not_called()
    def test_failed_recheck_updates_diagnosis_without_duplicate_creation(self):
        self.create();self.ops.recheck_connection('request-1');self.wait_idle();row=self.ops.get('request-1')
        self.assertEqual(row['status'],'connection_failed');self.assertEqual(row['connection_check']['code'],'guest_still_unreachable')
        self.assertEqual(sum(c[0]=='create' for c in self.provider.calls),1);self.residents.set.assert_not_called()
    def test_explicit_deletion_ledger_bypasses_throttle_and_clears_live_box(self):
        self.create();self.provider.calls.clear();self.provider.snapshots['request-1']['deleted']=True
        row=self.ops.get('request-1')
        self.assertEqual(row['status'],'failed');self.assertTrue(row['absence_confirmed'])
        self.assertIsNone(row['sandbox']);self.assertFalse(row['diagnostic_retained']);self.assertEqual(self.provider.calls,[])
    def test_ttl_absence_and_read_errors_are_not_confused(self):
        self.create();self.ops.retained_check_after.clear()
        with patch.object(self.provider,'get',side_effect=GrayError('gray_control_transport_failed',502)):
            row=self.ops.get('request-1')
        self.assertEqual(row['status'],'connection_failed');self.assertNotIn('absence_confirmed',row)
        self.assertEqual(row['diagnostic_refresh_error'],'gray_control_transport_failed')
        self.ops.retained_check_after.clear();self.provider.boxes.clear();row=self.ops.get('request-1')
        self.assertEqual(row['status'],'failed');self.assertTrue(row['absence_confirmed']);self.assertIsNone(row['sandbox'])
    def test_recheck_404_clears_retained_without_auto_recreate(self):
        self.create();self.provider.boxes.clear();self.ops.recheck_connection('request-1');self.wait_idle()
        row=self.ops.get('request-1');self.assertEqual(row['status'],'failed');self.assertTrue(row['absence_confirmed'])
        self.assertEqual(sum(c[0]=='create' for c in self.provider.calls),1)
    def test_old_readonly_result_cannot_overwrite_successful_recheck(self):
        self.create();old=deepcopy(self.provider.boxes['sid-request-1']);started=threading.Event();release=threading.Event()
        def slow_get(sid):started.set();release.wait(3);return old
        self.ops.retained_check_after.clear()
        with patch.object(self.provider,'get',side_effect=slow_get):
            self.ops.refresh_retained(self.ops.records['request-1'],background=True)
            self.assertTrue(started.wait(1));self.provider.result='verified';self.ops.recheck_connection('request-1')
            deadline=time.monotonic()+2
            while self.ops.connection_rechecks and time.monotonic()<deadline:time.sleep(.005)
            self.assertEqual(self.ops.records['request-1']['status'],'ready')
            release.set();self.wait_idle()
        self.assertEqual(self.ops.get('request-1')['status'],'ready')
    def test_verified_recovery_does_not_start_keepalive_or_repeat_uname(self):
        self.create(keepalive_hours=4);self.provider.result='verified';self.ops.recheck_connection('request-1');self.wait_idle()
        self.ops.update(self.ops.records['request-1'],status='rechecking');self.provider.calls.clear()
        ops=self.restart();self.assertEqual(ops.get('request-1')['status'],'ready')
        self.assertTrue(all(c[0]=='get' for c in self.provider.calls));self.residents.set.assert_not_called()
    def test_wrong_identity_is_never_promoted_to_ready(self):
        self.create();self.provider.boxes['sid-request-1']['architecture']='arm';self.ops.retained_check_after.clear()
        row=self.ops.get('request-1');self.assertEqual(row['status'],'connection_failed')
        self.assertEqual(row['diagnostic_refresh_error'],'recovered_sandbox_identity_unconfirmed')
        self.assertFalse(any(c[0]=='recheck' for c in self.provider.calls))


class RetainedHttpTests(unittest.TestCase):
    def test_recheck_route_auth_origin_empty_fields_and_same_operation(self):
        operation=Mock(return_value={'id':'request-1','status':'rechecking'})
        engine=SimpleNamespace(provider=None,sandbox_operations=SimpleNamespace(recheck_connection=operation))
        server=Server(('127.0.0.1',0),engine,'x'*40,'https://console.example:9527')
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        good={'X-Aries-Proxy-Token':'x'*40,'Content-Type':'application/json','X-Aries-Console':'1','Origin':'https://console.example:9527'}
        def request(body,headers=good,path='/api/sandbox-operations/request-1/recheck'):
            c=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=2)
            try:
                c.request('POST',path,json.dumps(body).encode(),headers);reply=c.getresponse()
                return reply.status,json.loads(reply.read())
            finally:c.close()
        try:
            self.assertEqual(request({},{} )[0],401)
            self.assertEqual(request({},{**good,'Origin':'https://other.example'})[0],403)
            self.assertEqual(request({'sandbox_id':'other'})[0],400)
            self.assertEqual(request([])[0],400)
            self.assertEqual(request({},path='/api/sandbox-operations/request-1/recheck?force=true')[0],400)
            operation.assert_not_called()
            status,body=request({});self.assertEqual(status,202);self.assertEqual(body['operation']['status'],'rechecking')
            operation.assert_called_once_with('request-1')
        finally:server.shutdown();server.server_close();thread.join()


if __name__=='__main__':unittest.main()

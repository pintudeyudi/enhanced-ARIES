"""Tencent Stop/terminal exclusion tests. All cloud traffic is fake."""
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import provider as p


class DeleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        cfg=self.root/'config.json'
        cfg.write_text(json.dumps({'api_url':p.API,'api_key':'fake-e2b-key',
            'native_secret_id':'fake-id','native_secret_key':'fake-secret'}));cfg.chmod(0o600)
        self.client=p.TencentClient(cfg);self.status='RUNNING';self.calls=[];self.managers=[]
        self.native_row={'InstanceId':'sandbox-selected','ToolId':'sdt-selected','CreateTime':'2026-11-12T02:00:00Z'}
        self.client.native_call=self.native
        self.terminals=p.Terminals(self.client,self.root/'state')
    def tearDown(self):
        for manager in self.managers:manager.shutdown(2)
        self.tmp.cleanup()
    def native(self,action,data):
        self.calls.append((action,dict(data)))
        if action=='DescribeSandboxInstanceList':
            return {'InstanceSet':[{**self.native_row,'Status':self.status,'Token':'DO-NOT-EXPOSE'}]}
        if action=='StopSandboxInstance':self.status='STOPPED';return {'RequestId':'provider-stop-123'}
        self.fail('unexpected cloud mutation '+action)
    def manager(self):
        m=p.SandboxDeletions(self.client,self.root/'state',self.terminals);self.managers.append(m);return m
    def wait(self,m,rid='request-delete-123'):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            with m.lock:busy=bool(m.threads)
            if not busy:return m.get(rid,refresh=False)
            time.sleep(.005)
        self.fail('worker did not finish')
    def error(self,code,fn,*args,**kwargs):
        with self.assertRaises(p.Error) as caught:fn(*args,**kwargs)
        self.assertEqual(caught.exception.code,code)
    def seed_session(self,sid='sandbox-selected',tid='terminal-own',state='running'):
        session={'id':tid,'sid':sid,'state':state,'pid':77,'marker':tid,'created_at':p.utc(),
                 'last_used':time.monotonic(),'data':'output','base':0,'pending':'','exit_code':None,
                 'op_lock':threading.RLock()}
        self.terminals.sessions[tid]=session;self.terminals.save();return session
    def seed_operation(self,m,state='unknown',**changes):
        with m.transaction() as rows:
            rows['request-delete-123']={'request_id':'request-delete-123','sandbox_id':'sandbox-selected',
                'state':state,'created_at':p.utc(),'updated_at':p.utc(),'template_id':'sdt-selected',
                'identity_verified':True,'submission_attempted':True,'terminal_closed':False,**changes}

    def test_stop_exact_identity_then_confirm_closes_only_owned_target(self):
        target=self.seed_session();other=self.seed_session('another-sandbox','another-terminal')
        m=self.manager();m.create('sandbox-selected','sandbox-selected','request-delete-123');r=self.wait(m)
        self.assertEqual(r['state'],'stopped');self.assertTrue(r['terminal_closed'])
        self.assertEqual(self.calls,[('DescribeSandboxInstanceList',{'InstanceIds':['sandbox-selected']}),
            ('StopSandboxInstance',{'InstanceId':'sandbox-selected'}),
            ('DescribeSandboxInstanceList',{'InstanceIds':['sandbox-selected']})])
        self.assertEqual(target['state'],'closed');self.assertEqual(other['state'],'running')
        self.assertNotIn('DO-NOT-EXPOSE',json.dumps(r));self.assertEqual(m.journal.stat().st_mode&0o777,0o600)
        m.get('request-delete-123');m.create('sandbox-selected','sandbox-selected','request-delete-123')
        self.assertEqual(sum(a=='StopSandboxInstance' for a,_ in self.calls),1)

    def test_paused_can_stop_without_resume_and_existing_stopped_is_noop(self):
        for state in ('PAUSED','STOPPED'):
            with self.subTest(state=state):
                self.status=state;m=self.manager()
                rid='request-delete-'+state.lower();m.create('sandbox-selected','sandbox-selected',rid);r=self.wait(m,rid)
                self.assertEqual(r['state'],'stopped')
                self.assertFalse(any(a.startswith('Resume') for a,_ in self.calls))
                self.assertEqual(sum(a=='StopSandboxInstance' for a,_ in self.calls),1 if state=='PAUSED' else 0)
            self.calls.clear();m.journal.unlink()

    def test_validation_confirmation_and_missing_credentials_do_no_cloud_calls(self):
        m=self.manager()
        for sid,confirm,rid,code in [('https://wrong','https://wrong','request-delete-123','invalid_identifier'),
            ('sandbox-selected','other-sandbox','request-delete-123','sandbox_confirmation_mismatch'),
            ('sandbox-selected','sandbox-selected','short','invalid_request_id')]:
            self.error(code,m.create,sid,confirm,rid)
        self.client.native_enabled=False
        self.error('tencent_deletion_credentials_unavailable',m.create,'sandbox-selected','sandbox-selected','request-delete-123')
        self.assertEqual(self.calls,[])

    def test_fresh_native_identity_mismatch_or_unsupported_state_prevents_stop(self):
        for changes in ({'InstanceId':'wrong-id'},{'ToolId':None},{'Status':'UNKNOWN'}):
            m=self.manager();original=dict(self.native_row)
            self.native_row.update(changes)
            if 'Status' in changes:self.status=changes['Status']
            m.create('sandbox-selected','sandbox-selected','request-delete-123');r=self.wait(m)
            self.assertEqual(r['state'],'failed');self.assertFalse(any(a=='StopSandboxInstance' for a,_ in self.calls))
            m.journal.unlink();self.native_row=original;self.status='RUNNING';self.calls.clear()

    def test_no_response_only_readonly_reconciliation_and_restart_no_duplicate(self):
        original=self.client.native_call
        def uncertain(action,data):
            if action=='StopSandboxInstance':
                self.calls.append((action,data));raise p.NativeError('tencent_native_request_unconfirmed',ambiguous=True)
            return original(action,data)
        self.client.native_call=uncertain;target=self.seed_session();m=self.manager()
        m.create('sandbox-selected','sandbox-selected','request-delete-123');r=self.wait(m)
        self.assertEqual(r['state'],'unknown');self.assertEqual(target['state'],'running')
        restarted=self.manager()
        for _ in range(3):
            self.assertEqual(restarted.create('sandbox-selected','sandbox-selected','request-delete-123')['state'],'unknown')
            self.assertEqual(restarted.get('request-delete-123')['state'],'unknown')
        self.error('sandbox_deletion_in_progress',restarted.create,'sandbox-selected','sandbox-selected','new-request-delete')
        self.assertEqual(sum(a=='StopSandboxInstance' for a,_ in self.calls),1)
        self.status='STOPPED';r=restarted.get('request-delete-123')
        self.assertEqual(r['state'],'stopped');self.assertEqual(target['state'],'closed')

    def test_concurrent_submission_once_and_request_conflict(self):
        m=self.manager();gate=threading.Barrier(6);errors=[]
        def submit():
            try:gate.wait();m.create('sandbox-selected','sandbox-selected','request-delete-123')
            except Exception as exc:errors.append(exc)
        threads=[threading.Thread(target=submit) for _ in range(6)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2)
        self.wait(m);self.assertEqual(errors,[])
        self.assertEqual(sum(a=='StopSandboxInstance' for a,_ in self.calls),1)
        self.error('request_id_conflict',m.create,'another-sandbox','another-sandbox','request-delete-123')

    def test_restart_while_stop_pending_and_late_result_never_reposts(self):
        original=self.client.native_call;entered=threading.Event();release=threading.Event()
        def delayed(action,data):
            if action=='StopSandboxInstance':entered.set();release.wait(2)
            return original(action,data)
        self.client.native_call=delayed;m=self.manager()
        m.create('sandbox-selected','sandbox-selected','request-delete-123');self.assertTrue(entered.wait(1))
        restarted=self.manager();self.assertEqual(restarted.get('request-delete-123')['state'],'unknown')
        self.error('sandbox_deletion_pending',self.terminals.open,'sandbox-selected')
        release.set();self.wait(m);self.assertEqual(restarted.get('request-delete-123')['state'],'stopped')
        self.assertEqual(sum(a=='StopSandboxInstance' for a,_ in self.calls),1)

    def test_pending_blocks_target_input_resize_open_close_but_not_other_sid(self):
        m=self.manager();target=self.seed_session();self.seed_operation(m)
        calls=[];other=self.seed_session('another-sandbox','other-terminal')
        other['box']=NS(pty=NS(send_stdin=lambda *a,**kw:calls.append('other-input')))
        self.error('sandbox_deletion_pending',self.terminals.open,'sandbox-selected')
        self.error('sandbox_deletion_pending',self.terminals.write,'terminal-own','hello')
        self.error('sandbox_deletion_pending',self.terminals.close,'terminal-own')
        from test_provider import sdk_modules
        with patch.dict('sys.modules',sdk_modules()):
            self.error('sandbox_deletion_pending',self.terminals.resize,'terminal-own',100,30)
        self.terminals.write('other-terminal','hello');self.assertEqual(calls,['other-input'])
        with patch.object(self.client,'list',return_value={'sandboxes':[{'id':'sandbox-selected','state':'running'}],'next_cursor':None}):
            row=self.terminals.inventory()['sandboxes'][0]
        self.assertFalse(row['connectable']);self.assertEqual(row['deletion_state'],'unknown')
        self.assertEqual(target['state'],'running')

    def test_opening_terminal_rejects_delete_before_cloud_and_reservation(self):
        self.seed_session(state='opening');m=self.manager()
        self.error('terminal_opening',m.create,'sandbox-selected','sandbox-selected','request-delete-123')
        self.assertEqual(self.calls,[])
        self.assertEqual(json.loads(m.journal.read_text())['operations'],{})

    def test_native_failed_or_query_404_is_not_success(self):
        m=self.manager();self.seed_operation(m)
        self.status='STOP_FAILED';r=m.get('request-delete-123')
        self.assertEqual(r['state'],'failed');self.assertFalse(r['terminal_closed'])
        self.seed_operation(m)
        with patch.object(self.client,'native_instance',side_effect=p.Error('created_sandbox_not_found',404)):
            r=m.get('request-delete-123')
        self.assertEqual(r['state'],'unknown');self.assertFalse(r['terminal_closed'])

    def test_query_identity_change_stays_unknown_and_old_get_cannot_undo_stopped(self):
        m=self.manager();self.seed_operation(m,native_created_at='2026-11-12T02:00:00Z')
        self.native_row['ToolId']='different-template';r=m.get('request-delete-123')
        self.assertEqual(r['state'],'unknown')
        self.native_row['ToolId']='sdt-selected';self.status='STOPPED';r=m.get('request-delete-123')
        self.assertEqual(r['state'],'stopped')
        stale=m._update('request-delete-123',state='unknown',error_code='stale_query')
        self.assertEqual(stale['state'],'stopped');self.assertIsNone(stale['error'])

    def test_definite_rejection_fails_unfreezes_and_never_repeats_same_request(self):
        m=self.manager()
        with patch.object(self.client,'stop_instance',side_effect=p.NativeError('tencent_native_request_rejected',ambiguous=False)) as stop:
            m.create('sandbox-selected','sandbox-selected','request-delete-123');r=self.wait(m)
            self.assertEqual(r['state'],'failed');self.assertEqual(m.states(),{})
            m.create('sandbox-selected','sandbox-selected','request-delete-123');stop.assert_called_once_with('sandbox-selected')

    def test_pending_journal_survives_restart_before_submission_without_cloud_mutation(self):
        m=self.manager();self.seed_operation(m,state='validating',submission_attempted=False,identity_verified=False)
        restarted=self.manager();r=restarted.get('request-delete-123')
        self.assertEqual(r['state'],'unknown');self.assertFalse(any(a=='StopSandboxInstance' for a,_ in self.calls))

    def test_stop_transport_timeout_is_ambiguous_fixed_host_and_no_secret_leak(self):
        calls=[]
        class Connection:
            def __init__(self,host,**kwargs):calls.append(('host',host))
            def request(self,method,path,**kwargs):calls.append(('request',method,path))
            def getresponse(self):raise TimeoutError('DO-NOT-EXPOSE')
            def close(self):pass
        # Restore real fixed-endpoint client transport.
        with patch.object(self.client,'native_call',p.TencentClient.native_call.__get__(self.client)),patch.object(p.http.client,'HTTPSConnection',Connection):
            with self.assertRaises(p.NativeError) as caught:self.client.stop_instance('sandbox-selected')
        self.assertTrue(caught.exception.ambiguous);self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception))
        self.assertEqual(calls,[('host',p.NATIVE_HOST),('request','POST','/')])


if __name__=='__main__':unittest.main()

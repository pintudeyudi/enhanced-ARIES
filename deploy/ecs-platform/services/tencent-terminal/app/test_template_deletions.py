"""Account template deletion tests. Every cloud request is mocked."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import provider as p
import test_service


class TemplateDeleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        cfg=self.root/'config.json';cfg.write_text(json.dumps({'api_url':p.API,'api_key':'fake-key',
            'native_secret_id':'fake-id','native_secret_key':'fake-secret'}));cfg.chmod(0o600)
        self.client=p.TencentClient(cfg);self.managers=[];self.calls=[];self.instances=[];self.deleted=False
        self.tool={'ToolId':'sdt-selected','ToolName':'selected','ToolType':'custom','Status':'ACTIVE',
            'CreateTime':'2026-11-13T00:00:00Z','CustomConfiguration':{'Image':'registry.example/private/image:1',
            'Resources':{'CPU':'2','Memory':'4Gi'},'ImageCredential':{'Password':'DO-NOT-EXPOSE'}}}
        self.client.native_call=self.native
    def tearDown(self):
        for m in self.managers:m.shutdown(2)
        self.tmp.cleanup()
    def native(self,action,data):
        self.calls.append((action,copy.deepcopy(data)))
        if action=='DescribeSandboxToolList':
            rows=[] if self.deleted else [copy.deepcopy(self.tool)]
            return {'SandboxToolSet':rows,'TotalCount':len(rows)}
        if action=='DescribeSandboxInstanceList':
            offset=data.get('Offset',0);limit=data.get('Limit',100)
            return {'InstanceSet':copy.deepcopy(self.instances[offset:offset+limit]),'TotalCount':len(self.instances)}
        if action=='DeleteSandboxTool':self.deleted=True;return {'RequestId':'provider-delete-123'}
        self.fail('unexpected action '+action)
    def manager(self,creations=None):
        m=p.TemplateDeletions(self.client,self.root/'state',creations);self.managers.append(m);return m
    def wait(self,m,rid='request-template-delete'):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            with m.lock:busy=bool(m.threads)
            if not busy:return m.get(rid,refresh=False)
            time.sleep(.005)
        self.fail('worker did not finish')
    def error(self,code,fn,*a,**kw):
        with self.assertRaises(p.Error) as caught:fn(*a,**kw)
        self.assertEqual(caught.exception.code,code)
    def submit(self,m,rid='request-template-delete'):
        m.create('sdt-selected','sdt-selected',rid);return self.wait(m,rid)
    def seed(self,m,state='unknown',**changes):
        with m.transaction() as rows:
            rows['request-template-delete']={'request_id':'request-template-delete','template_id':'sdt-selected',
                'template_name':'selected','state':state,'created_at':p.utc(),'updated_at':p.utc(),
                'identity_verified':True,'identity_sha256':m.identity(self.tool),'submission_attempted':True,
                'blocking_instances':[],**changes}
    def test_exact_custom_identity_delete_and_complete_absence_confirmed_once(self):
        m=self.manager();r=self.submit(m)
        self.assertEqual(r['state'],'deleted');self.assertIsNone(r['error'])
        self.assertEqual([x for x in self.calls if x[0]=='DeleteSandboxTool'],[('DeleteSandboxTool',{'ToolId':'sdt-selected'})])
        self.assertFalse(any(a in ('StopSandboxInstance','StartSandboxInstance','CreateSandboxTool') for a,_ in self.calls))
        self.assertEqual(m.journal.stat().st_mode&0o777,0o600)
        self.assertNotIn('DO-NOT-EXPOSE',json.dumps(r));self.assertNotIn('registry.example',json.dumps(r))
        m.get(r['id']);m.create('sdt-selected','sdt-selected',r['id'])
        self.assertEqual(sum(a=='DeleteSandboxTool' for a,_ in self.calls),1)
    def test_account_builtin_types_are_not_public_and_can_delete_without_image(self):
        for kind in ('code-interpreter','browser','computer','mobile','SANDBOX_TOOL_TYPE_CODE_INTERPRETER'):
            with self.subTest(kind=kind):
                self.tool['ToolType']=kind;self.tool.pop('CustomConfiguration',None);self.deleted=False
                m=self.manager();r=self.submit(m,'request-'+kind.replace('_','-'));self.assertEqual(r['state'],'deleted')
                m.journal.unlink()
    def test_public_unknown_type_missing_custom_image_and_unstable_status_reject(self):
        original=copy.deepcopy(self.tool)
        for change in ({'IsPublic':True},{'IsShared':True},{'Public':'yes'},{'ToolType':'unknown'},
                       {'Status':'CREATING'},{'Status':'DELETING'},{'CustomConfiguration':{}}):
            with self.subTest(change=change):
                self.tool={**copy.deepcopy(original),**change};m=self.manager();r=self.submit(m)
                self.assertEqual((r['state'],r['error']),('failed','template_not_deletable'))
                self.assertFalse(any(a=='DeleteSandboxTool' for a,_ in self.calls));m.journal.unlink()
    def test_confirmation_input_and_missing_credentials_make_no_cloud_calls(self):
        m=self.manager()
        self.error('template_confirmation_mismatch',m.create,'sdt-selected','sdt-other','request-template-delete')
        self.error('invalid_identifier',m.create,'https://bad','https://bad','request-template-delete')
        self.error('invalid_request_id',m.create,'sdt-selected','sdt-selected','short')
        self.client.native_enabled=False
        self.error('tencent_template_deletion_credentials_unavailable',m.create,'sdt-selected','sdt-selected','request-template-delete')
        self.assertEqual(self.calls,[])
    def test_every_non_stopped_instance_blocks_and_is_identified_without_secrets(self):
        for state in ('RUNNING','PAUSED','STARTING','STOPPING','UNKNOWN','FAILED',None):
            self.instances=[{'InstanceId':'active-sandbox','ToolId':'sdt-selected','Status':state,'Token':'DO-NOT-EXPOSE'}]
            m=self.manager();r=self.submit(m)
            self.assertEqual((r['state'],r['error']),('failed','template_has_active_instances'))
            self.assertEqual(r['blocking_instances'],[{'sandbox_id':'active-sandbox','state':state or 'UNKNOWN'}])
            self.assertFalse(any(a=='DeleteSandboxTool' for a,_ in self.calls));m.journal.unlink()
    def test_stopped_history_paginated_and_second_page_active_prevents_delete(self):
        self.instances=[{'InstanceId':'old-'+str(i),'ToolId':'sdt-selected','Status':'STOPPED'} for i in range(100)]
        self.instances.append({'InstanceId':'current-sandbox','ToolId':'sdt-selected','Status':'PAUSED'})
        m=self.manager();r=self.submit(m)
        self.assertEqual(r['error'],'template_has_active_instances')
        self.assertEqual([d['Offset'] for a,d in self.calls if a=='DescribeSandboxInstanceList'],[0,100])
        self.instances.pop();m.journal.unlink();self.calls.clear();m=self.manager();r=self.submit(m)
        self.assertEqual(r['state'],'deleted')
    def test_unconfirmed_listing_count_partial_and_identity_never_authorize(self):
        original=self.client.native_call
        for reply in ({'InstanceSet':[]},{'InstanceSet':[],'TotalCount':1},
                      {'InstanceSet':[],'TotalCount':0,'NextToken':'more'},
                      {'InstanceSet':[{'InstanceId':'wrong','ToolId':'sdt-other','Status':'STOPPED'}],'TotalCount':1}):
            def incomplete(action,data,reply=reply):
                return reply if action=='DescribeSandboxInstanceList' else original(action,data)
            self.client.native_call=incomplete;m=self.manager();r=self.submit(m)
            self.assertEqual(r['state'],'failed');self.assertFalse(any(a=='DeleteSandboxTool' for a,_ in self.calls))
            m.journal.unlink()
    def test_exact_template_absence_before_attempt_is_failed_not_deleted(self):
        self.deleted=True;m=self.manager();r=self.submit(m)
        self.assertEqual((r['state'],r['error']),('failed','tencent_template_not_found'))
        self.assertFalse(any(a=='DeleteSandboxTool' for a,_ in self.calls))
    def test_timeout_unknown_same_rid_restart_and_new_rid_never_repeat(self):
        original=self.client.native_call
        def uncertain(action,data):
            if action=='DeleteSandboxTool':
                self.calls.append((action,data));raise p.NativeError('tencent_native_request_unconfirmed',ambiguous=True)
            return original(action,data)
        self.client.native_call=uncertain;m=self.manager();r=self.submit(m);self.assertEqual(r['state'],'unknown')
        restarted=self.manager()
        for _ in range(2):
            self.assertEqual(restarted.create('sdt-selected','sdt-selected',r['id'])['state'],'unknown')
            self.assertEqual(restarted.get(r['id'])['state'],'unknown')
        self.error('template_deletion_in_progress',restarted.create,'sdt-selected','sdt-selected','different-request')
        self.assertEqual(sum(a=='DeleteSandboxTool' for a,_ in self.calls),1)
        self.deleted=True;self.assertEqual(restarted.get(r['id'])['state'],'deleted')
    def test_pre_submit_restart_is_definite_failed_unlocks_and_does_not_post(self):
        m=self.manager();self.seed(m,state='validating',identity_verified=False,submission_attempted=False)
        restarted=self.manager();self.deleted=True;r=restarted.get('request-template-delete')
        self.assertEqual((r['state'],r['error']),('failed','template_deletion_interrupted_before_submit'))
        self.assertFalse(self.calls)
        restarted.check_creation('sdt-selected')
        self.deleted=False;self.assertEqual(self.submit(restarted,'explicit-after-restart')['state'],'deleted')
    def test_empty_missing_count_permission_error_or_identity_change_stays_unknown(self):
        m=self.manager();self.seed(m)
        for reply in ({'SandboxToolSet':[]},{'SandboxToolSet':[],'TotalCount':1},
                      {'SandboxToolSet':[],'TotalCount':0,'NextToken':'more'}):
            with patch.object(self.client,'native_call',return_value=reply):
                self.assertEqual(m.get('request-template-delete')['state'],'unknown')
        with patch.object(self.client,'native_call',side_effect=p.NativeError('tencent_native_request_rejected')):
            self.assertEqual(m.get('request-template-delete')['state'],'unknown')
        self.tool['CreateTime']='different';self.assertEqual(m.get('request-template-delete')['state'],'unknown')
        self.deleted=True;self.assertEqual(m.get('request-template-delete')['state'],'deleted')
        self.assertEqual(m._update('request-template-delete',state='unknown')['state'],'deleted')
    def test_accepted_request_retains_deleting_until_native_absence(self):
        m=self.manager()
        with patch.object(self.client,'delete_template',return_value={'RequestId':'accepted-1'}) as delete:
            r=self.submit(m);self.assertEqual(r['state'],'deleting')
            m.get(r['id']);delete.assert_called_once_with('sdt-selected')
        self.deleted=True;self.assertEqual(m.get(r['id'])['state'],'deleted')
    def test_native_resource_in_use_definite_failure_allows_later_explicit_new_operation(self):
        m=self.manager()
        with patch.object(self.client,'delete_template',side_effect=p.NativeError('tencent_native_request_rejected',ambiguous=False)) as delete:
            r=self.submit(m);self.assertEqual(r['state'],'failed')
            m.create('sdt-selected','sdt-selected',r['id']);delete.assert_called_once()
        self.assertEqual(self.submit(m,'next-explicit-request')['state'],'deleted')
    def test_concurrent_same_rid_is_single_submission_and_other_payload_conflicts(self):
        m=self.manager();gate=threading.Barrier(6);errors=[]
        def submit():
            try:gate.wait();m.create('sdt-selected','sdt-selected','request-template-delete')
            except Exception as exc:errors.append(exc)
        threads=[threading.Thread(target=submit) for _ in range(6)]
        for t in threads:t.start()
        for t in threads:t.join(2)
        self.wait(m);self.assertEqual(errors,[]);self.assertEqual(sum(a=='DeleteSandboxTool' for a,_ in self.calls),1)
        self.error('request_id_conflict',m.create,'sdt-other','sdt-other','request-template-delete')
    def test_same_request_id_across_two_template_locks_cannot_overwrite_identity(self):
        m=self.manager();gate=threading.Barrier(2);results=[];errors=[]
        def check(_):gate.wait(2)
        def submit(tid):
            try:results.append(m.create(tid,tid,'request-template-delete'))
            except p.Error as exc:errors.append(exc.code)
        # The two callers have different template flocks, so the journal must
        # repeat its rid/payload check when it writes the reservation.
        with patch.object(m,'check_creation',side_effect=check):
            workers=[threading.Thread(target=submit,args=(tid,)) for tid in ('sdt-selected','sdt-other')]
            for worker in workers:worker.start()
            for worker in workers:worker.join(3)
        self.wait(m)
        self.assertEqual(errors,['request_id_conflict']);self.assertEqual(len(results),1)
        with m.transaction(write=False) as rows:
            self.assertEqual(rows['request-template-delete']['template_id'],results[0]['template_id'])
    def test_restart_during_native_delete_only_reconciles_old_attempt(self):
        original=self.client.native_call;entered=threading.Event();release=threading.Event()
        def delayed(action,data):
            if action=='DeleteSandboxTool':entered.set();release.wait(2)
            return original(action,data)
        self.client.native_call=delayed;m=self.manager()
        m.create('sdt-selected','sdt-selected','request-template-delete');self.assertTrue(entered.wait(1))
        restarted=self.manager()
        self.assertEqual(restarted.get('request-template-delete')['state'],'unknown')
        self.error('template_deletion_in_progress',restarted.create,'sdt-selected','sdt-selected','another-request')
        release.set();self.wait(m)
        self.assertEqual(restarted.get('request-template-delete')['state'],'deleted')
        self.assertEqual(sum(a=='DeleteSandboxTool' for a,_ in self.calls),1)
    def test_template_change_after_instance_preflight_prevents_delete(self):
        original=self.client.native_call
        def changed(action,data):
            reply=original(action,data)
            if action=='DescribeSandboxInstanceList':self.tool['CustomConfiguration']['Image']='another-image'
            return reply
        self.client.native_call=changed;m=self.manager();r=self.submit(m)
        self.assertEqual((r['state'],r['error']),('failed','tencent_template_identity_mismatch'))
        self.assertFalse(any(a=='DeleteSandboxTool' for a,_ in self.calls))
    def test_creation_reservation_blocks_delete_and_delete_reservation_blocks_start(self):
        c=p.SandboxCreations(self.client,self.root/'state');self.managers.append(c);m=self.manager(c)
        with c.transaction() as rows:
            rows['creation-pending-1']={'request_id':'creation-pending-1','template_id':'sdt-selected','state':'unknown'}
        self.error('template_creation_in_progress',m.create,'sdt-selected','sdt-selected','request-template-delete')
        self.assertEqual(self.calls,[])
        with c.transaction() as rows:rows.clear()
        self.seed(m)
        self.error('template_deletion_in_progress',c.create,'sdt-selected',300,'creation-new-123')
        self.assertEqual(self.calls,[])
        self.deleted=True;self.assertEqual(m.get('request-template-delete')['state'],'deleted')
        self.error('template_already_deleted',c.create,'sdt-selected',300,'creation-new-123')
    def test_catalogue_flags_preserve_old_terminals_and_credentials_not_exposed(self):
        c=p.SandboxCreations(self.client,self.root/'state');self.managers.append(c)
        self.assertFalse(c.templates()['deletion_enabled']);m=self.manager(c)
        row=c.templates()['templates'][0];self.assertTrue(row['deletable']);self.assertIsNone(row['deletion_state'])
        self.seed(m);catalogue=c.templates();row=catalogue['templates'][0]
        self.assertTrue(catalogue['deletion_enabled']);self.assertFalse(row['deletable']);self.assertFalse(row['creatable'])
        self.assertEqual((row['deletion_id'],row['deletion_state']),('request-template-delete','unknown'))
        self.assertNotIn('DO-NOT-EXPOSE',json.dumps(catalogue))
    def test_delete_transport_has_no_retry_and_ambiguous_response_is_sanitized(self):
        calls=[]
        class Connection:
            def __init__(self,host,**kw):calls.append(('host',host))
            def request(self,method,path,**kw):calls.append(('request',method,path,json.loads(kw['body'])))
            def getresponse(self):raise TimeoutError('DO-NOT-EXPOSE')
            def close(self):pass
        with patch.object(self.client,'native_call',p.TencentClient.native_call.__get__(self.client)),patch.object(p.http.client,'HTTPSConnection',Connection):
            with self.assertRaises(p.NativeError) as caught:self.client.delete_template('sdt-selected')
        self.assertTrue(caught.exception.ambiguous);self.assertNotIn('DO-NOT-EXPOSE',str(caught.exception))
        self.assertEqual(calls,[('host',p.NATIVE_HOST),('request','POST','/',{'ToolId':'sdt-selected'})])


class TemplateDeleteHttpTests(unittest.TestCase):
    setUp=test_service.ServiceTests.setUp
    tearDown=test_service.ServiceTests.tearDown
    request=test_service.ServiceTests.request
    def test_auth_origin_full_confirmation_and_strict_fields_before_component(self):
        calls=[];self.server.template_deletions=NS(create=lambda *a:calls.append(a) or {'id':a[2],'state':'validating'},
            get=lambda rid:calls.append(('get',rid)) or {'id':rid,'state':'unknown'})
        body={'template_id':'sdt-selected','confirm_template_id':'sdt-selected','request_id':'request-template-delete'}
        for changed,headers,expected in [(body,{},401),(body,{**self.mutation,'Origin':'https://elsewhere'},403),
            ({**body,'confirm_template_id':'other'},self.mutation,400),({**body,'force':True},self.mutation,400)]:
            self.assertEqual(self.request('/api/template-deletions','POST',changed,headers)[0],expected)
        self.assertEqual(calls,[])
        self.assertEqual(self.request('/api/template-deletions','POST',body,self.mutation)[0],202)
        self.assertEqual(calls,[('sdt-selected','sdt-selected','request-template-delete')])
        self.assertEqual(self.request('/api/template-deletions/request-template-delete')[0],200)
        self.assertEqual(calls[-1],('get','request-template-delete'))
        self.assertEqual(self.request('/api/template-deletions/request-template-delete?force=1')[0],400)
        self.assertEqual(self.terminals.calls,[])
    def test_optional_component_unavailable_keeps_old_surface(self):
        body={'template_id':'sdt-selected','confirm_template_id':'sdt-selected','request_id':'request-template-delete'}
        self.assertEqual(self.request('/api/template-deletions','POST',body,self.mutation)[0],503)
        self.assertEqual(self.request('/api/template-deletions/request-template-delete')[0],503)
        self.assertEqual(self.request('/api/health')[0],200)


if __name__=='__main__':unittest.main()

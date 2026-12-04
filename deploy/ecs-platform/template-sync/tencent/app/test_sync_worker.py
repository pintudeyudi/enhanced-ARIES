import copy
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

import sync_worker as s

D='sha256:'+'a'*64
IMAGE=s.SOURCE_REPO+'@'+D
RID='sync-test-12345678'

def config():
    return {'gray_api_url':s.GRAY_API,'gray_gateway_id':s.GATEWAY,'target_repository':s.TARGET_REPO,
            'gray_api_key':'private-gray-test','native_secret_id':'private-id-test','native_secret_key':'private-key-test',
            'role_arn':'qcs::cam::uin/100000000001:roleName/test_pull'}

class Cloud:
    def __init__(self):
        self.template={'templateID':'source-tid','gatewayID':s.GATEWAY,'buildID':'source-bid','arch':'x86_64','names':['ARIES test']}
        self.build={'templateID':'source-tid','buildID':'source-bid','status':'ready','cpuCount':4,'memoryMB':8192,
                    'fromImage':IMAGE,'readyCmd':s.KNOWN_READY,'steps':[]}
        self.calls=[];self.limit=10;self.usage=2;self.row=None;self.mutation_error=None;self.create_reply={'ToolId':'sdt-test'};self.private_error=None
    def gray(self,path):
        if path=='/v2/templates':return [copy.deepcopy(self.template)]
        if '/builds/' in path:return copy.deepcopy(self.build)
        return copy.deepcopy(self.template)
    def quota(self):return {'limit':self.limit,'usage':self.usage,'available':max(0,self.limit-self.usage)}
    def private_repository(self):
        if self.private_error:raise self.private_error
        return True
    def native(self,action,body):
        self.calls.append((action,copy.deepcopy(body)))
        if action=='CreateSandboxTool':
            if self.mutation_error:raise self.mutation_error
            self.row={**copy.deepcopy(body),'ToolId':'sdt-test','Status':'SANDBOX_TOOL_STATUS_ACTIVE'}
            return self.create_reply
        if action=='DescribeSandboxToolList':return {'SandboxToolSet':[copy.deepcopy(self.row)] if self.row else []}
        raise AssertionError(action)

class Registry:
    def __init__(self):self.calls=[];self.auth_error=None;self.copy_error=None;self.verify_error=None;self.inspect_error=None
    def inspect(self,image):
        if self.inspect_error:raise self.inspect_error
        return {'source_manifest_digest':D,'platform_digest':D,'config_digest':'sha256:'+'b'*64,'platform':'linux/amd64'}
    def auth(self,target=False):
        if self.auth_error:raise self.auth_error
        return '/private/mock-auth'
    def absent(self,image):self.calls.append(('absent',image))
    def copy(self,source,target):
        self.calls.append(('copy',source,target))
        if self.copy_error:raise self.copy_error
    def verify(self,target,digest):
        self.calls.append(('verify',target,digest))
        if self.verify_error:raise self.verify_error

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.c=config();self.cloud=Cloud();self.registry=Registry();self.worker=s.Worker(self.c,self.temp.name,self.cloud,self.registry)
    def plan(self):return self.worker.preview('source-tid','source-bid')
    def submit(self,plan=None):
        plan=plan or self.plan()
        with patch.object(s.threading.Thread,'start',lambda _:None):self.worker.create(RID,plan['plan_id'])
        self.worker.execute(RID)
        return self.worker.get(RID,False)
    def assert_code(self,code,call):
        with self.assertRaises(s.Error) as cm:call()
        self.assertEqual(cm.exception.code,code)
    def test_fixed_endpoints_and_repository(self):
        for key,value in [('gray_api_url','https://agentsandbox.cn-southwest-2.myhuaweicloud.com'),('gray_gateway_id','other'),('target_repository','evil/repo')]:
            with self.subTest(key=key):
                c=config();c[key]=value
                with self.assertRaises(s.Error):s.Cloud(c)
    def test_source_identity_and_gateway(self):
        for key,value in [('templateID','wrong'),('gatewayID','wrong')]:
            with self.subTest(key=key):
                old=self.cloud.template[key];self.cloud.template[key]=value
                self.assert_code('gray_template_identity_mismatch',lambda:self.worker.source('source-tid','source-bid'))
                self.cloud.template[key]=old
    def test_missing_steps_requires_exact_recipe(self):
        del self.cloud.build['steps']
        self.assertIn('source_steps_manual_review_required',self.plan()['reasons'])
        recipe={'template_id':'source-tid','build_id':'source-bid','image':IMAGE,'empty_steps_verified':True,
                'ready_cmd_sha256':s.sha(s.KNOWN_READY.encode()),'evidence':'local-reviewed-create-receipt.json'}
        self.c['verified_recipes']=[recipe]
        self.assertTrue(self.plan()['supported'])
        recipe['build_id']='other'
        self.assertFalse(self.plan()['supported'])
    def test_nonempty_steps_cannot_be_overridden(self):
        self.cloud.build['steps']=[{'type':'run','args':['touch /x']}]
        self.c['verified_recipes']=[{'template_id':'source-tid','build_id':'source-bid','image':IMAGE,'empty_steps_verified':True,
                                   'ready_cmd_sha256':s.sha(s.KNOWN_READY.encode()),'evidence':'receipt'}]
        self.assertFalse(self.plan()['supported'])
    def test_arm_unknown_ready_and_secret_not_exposed(self):
        self.cloud.template['arch']='arm64';self.cloud.build['readyCmd']='echo private-gray-test'
        self.cloud.build['envVars']={'KEY':'do-not-output'}
        result=self.plan()
        self.assertIn('arm_or_unknown_architecture_unsupported',result['reasons'])
        self.assertIn('source_ready_command_manual_review_required',result['reasons'])
        self.assertNotIn('private-gray-test',json.dumps(result));self.assertNotIn('do-not-output',json.dumps(result))
    def test_preview_collects_independent_blocks(self):
        self.cloud.usage=10;self.cloud.private_error=s.Error('target_repository_private_unconfirmed')
        self.registry.auth_error=s.Error('registry_credentials_unavailable');del self.cloud.build['steps']
        plan=self.plan()
        self.assertEqual(plan['quota']['available'],0)
        self.assertTrue({'template_quota_exhausted','target_repository_private_unconfirmed','registry_credentials_unavailable','source_steps_manual_review_required'}<=set(plan['reasons']))
        self.assertEqual(self.registry.calls,[]);self.assertEqual(self.cloud.calls,[])
        self.assert_code('sync_plan_blocked',lambda:self.worker.create(RID,plan['plan_id']))
    def test_happy_path_uses_immutable_image_and_defaults(self):
        job=self.submit();self.assertEqual(job['state'],'ready');self.assertFalse(job['runtime_verified'])
        body=next(b for a,b in self.cloud.calls if a=='CreateSandboxTool')
        self.assertEqual(body['RoleArn'],self.c['role_arn']);self.assertNotIn('Env',body['CustomConfiguration'])
        self.assertEqual(body['CustomConfiguration']['Resources'],{'CPU':'4','Memory':'8192Mi'})
        self.assertEqual(body['CustomConfiguration']['Command'],s.COMMAND)
        self.assertTrue(body['CustomConfiguration']['Image'].endswith('@'+D))
        self.assertEqual([x[0] for x in self.registry.calls],['absent','copy','verify'])
        self.assertEqual(self.registry.calls[1][1],s.SOURCE_REPO+'@'+D)
        self.assertEqual(self.worker.journal.stat().st_mode&0o777,0o600)
    def test_same_request_concurrent_single_dispatch(self):
        plan=self.plan()
        gate=threading.Event();original=self.worker.execute
        def execute(request_id):gate.wait(2);original(request_id)
        with patch.object(self.worker,'execute',execute):
            with ThreadPoolExecutor(max_workers=8) as pool:
                jobs=list(pool.map(lambda _:self.worker.create(RID,plan['plan_id']),range(8)))
            gate.set()
            with self.worker.lock:threads=list(self.worker.threads)
            for thread in threads:thread.join(3)
        self.assertEqual({j['request_id'] for j in jobs},{RID})
        self.assertEqual(len([a for a,b in self.cloud.calls if a=='CreateSandboxTool']),1)
        self.assertEqual(len([c for c in self.registry.calls if c[0]=='copy']),1)
    def test_conflicts_and_same_plan_never_resubmit(self):
        plan=self.plan()
        with patch.object(s.threading.Thread,'start',lambda _:None):self.worker.create(RID,plan['plan_id'])
        self.assert_code('request_id_conflict',lambda:self.worker.create(RID,'f'*64))
        self.assert_code('sync_plan_already_submitted',lambda:self.worker.create('different-request',plan['plan_id']))
    def test_restart_unknown_no_recreate(self):
        plan=self.plan()
        with patch.object(s.threading.Thread,'start',lambda _:None):self.worker.create(RID,plan['plan_id'])
        other=s.Worker(self.c,self.temp.name,self.cloud,self.registry)
        self.assertEqual(other.create(RID,plan['plan_id'])['state'],'unknown')
        other.execute(RID)
        self.assertEqual(self.registry.calls,[]);self.assertEqual(self.cloud.calls,[])
    def test_source_and_configuration_changes_block_before_copy(self):
        for change,error in [(lambda:self.cloud.build.update(memoryMB=4096),'source_changed_since_preview'),(lambda:self.c.update(role_arn='qcs::cam::uin/123:roleName/test'),'configuration_changed_since_preview')]:
            with self.subTest(error=error):
                with tempfile.TemporaryDirectory() as state:
                    self.worker=s.Worker(self.c,state,self.cloud,self.registry);plan=self.plan();change()
                    job=self.submit(plan);self.assertEqual(job['state'],'failed');self.assertEqual(job['error_code'],error)
        self.assertEqual(self.registry.calls,[])
    def test_copy_and_create_uncertainty_never_retries(self):
        for stage in ('copy','create','missing_id'):
            with self.subTest(stage=stage),tempfile.TemporaryDirectory() as state:
                self.cloud=Cloud();self.registry=Registry();self.worker=s.Worker(self.c,state,self.cloud,self.registry)
                if stage=='copy':self.registry.copy_error=s.Error('registry_operation_timeout',ambiguous=True)
                elif stage=='create':self.cloud.mutation_error=s.Error('tencent_request_unconfirmed',ambiguous=True)
                else:self.cloud.create_reply={}
                plan=self.plan();job=self.submit(plan);self.assertEqual(job['state'],'unknown')
                count=len(self.cloud.calls);self.worker.create(RID,plan['plan_id']);self.worker.execute(RID)
                self.assertEqual(len(self.cloud.calls),count)
    def test_known_tool_is_persisted_before_verification(self):
        self.submit();self.cloud.row['CustomConfiguration']['Image']='unexpected'
        job=self.worker.get(RID);self.assertEqual(job['state'],'unknown');self.assertEqual(job['template_id'],'sdt-test')
        self.assertEqual(job['error_code'],'target_template_configuration_mismatch')
    def test_effective_resources_and_runtime_configuration(self):
        self.submit();row=copy.deepcopy(self.cloud.row);row['CustomConfiguration']['Resources']={'CPU':'4000m','Memory':'8Gi'}
        self.cloud.row=row;self.assertEqual(self.worker.get(RID)['state'],'ready')
        for field,value in [('Command',['other']),('Args',['x']),('Ports',[]),('Probe',{}),('Resources',{'CPU':'2','Memory':'8Gi'})]:
            with self.subTest(field=field):
                self.cloud.row=copy.deepcopy(row);self.cloud.row['CustomConfiguration'][field]=value
                self.assertEqual(self.worker.get(RID)['state'],'unknown')
        self.cloud.row=copy.deepcopy(row);self.cloud.row['NetworkConfiguration']={'NetworkMode':'PRIVATE'}
        self.assertEqual(self.worker.get(RID)['state'],'unknown')
    def test_empty_args_null_response_is_equivalent(self):
        self.submit();self.cloud.row['CustomConfiguration']['Args']=None
        self.assertEqual(self.worker.get(RID)['state'],'ready')
        self.assertIsNone(self.cloud.row['CustomConfiguration']['Args'])
    def test_empty_args_nonempty_response_is_rejected(self):
        self.submit();self.cloud.row['CustomConfiguration']['Args']=['unexpected']
        job=self.worker.get(RID)
        self.assertEqual(job['state'],'unknown')
        self.assertEqual(job['error_code'],'target_template_configuration_mismatch')
    def test_empty_args_wrong_type_is_rejected(self):
        self.submit();row=copy.deepcopy(self.cloud.row)
        for value in ('',{},0,False,()):
            with self.subTest(value=value):
                self.cloud.row=copy.deepcopy(row);self.cloud.row['CustomConfiguration']['Args']=value
                job=self.worker.get(RID)
                self.assertEqual(job['state'],'unknown')
                self.assertEqual(job['error_code'],'target_template_configuration_mismatch')
    def test_empty_args_missing_field_is_equivalent(self):
        self.submit();del self.cloud.row['CustomConfiguration']['Args']
        self.assertEqual(self.worker.get(RID)['state'],'ready')
        self.assertNotIn('Args',self.cloud.row['CustomConfiguration'])
    def test_null_args_cannot_replace_expected_nonempty_args(self):
        self.submit();body=self.worker.tool_body(self.plan(),RID)
        body['CustomConfiguration']['Args']=['required']
        self.cloud.row['CustomConfiguration']['Args']=None
        self.assert_code('target_template_configuration_mismatch',lambda:self.worker.validate_tool(self.cloud.row,body,'sdt-test'))
    def test_missing_args_cannot_replace_expected_nonempty_args(self):
        self.submit();body=self.worker.tool_body(self.plan(),RID)
        body['CustomConfiguration']['Args']=['required']
        del self.cloud.row['CustomConfiguration']['Args']
        self.assert_code('target_template_configuration_mismatch',lambda:self.worker.validate_tool(self.cloud.row,body,'sdt-test'))
    def test_empty_args_cannot_replace_expected_nonempty_args(self):
        self.submit();body=self.worker.tool_body(self.plan(),RID)
        body['CustomConfiguration']['Args']=['required']
        for value in ([],{},'',0,False,()):
            with self.subTest(value=value):
                self.cloud.row['CustomConfiguration']['Args']=value
                self.assert_code('target_template_configuration_mismatch',lambda:self.worker.validate_tool(self.cloud.row,body,'sdt-test'))
    def test_quota_rechecked_before_mutation(self):
        plan=self.plan();self.cloud.usage=10;job=self.submit(plan)
        self.assertEqual(job['error_code'],'template_quota_exhausted');self.assertEqual(self.registry.calls,[])
    def test_native_declared_rejection_does_not_recreate(self):
        self.cloud.mutation_error=s.Error('tencent_request_rejected')
        plan=self.plan();job=self.submit(plan);self.assertEqual(job['state'],'failed');self.assertTrue(job['image_copied'])
        self.assertEqual(self.worker.create(RID,plan['plan_id'])['state'],'failed')
    def test_private_registry_requires_pull_role_before_submission(self):
        self.c.pop('role_arn')
        self.assertIn('target_role_unconfigured',self.plan()['reasons'])
        for role in ('plain role','qcs::cam::uin/123:roleName/test\n','qcs::cam::uin/nope:roleName/test'):
            self.c['role_arn']=role
            self.assertIn('target_role_invalid',self.plan()['reasons'])
    def test_unknown_blocks_other_plan_and_preserves_same_request(self):
        self.registry.copy_error=s.Error('registry_operation_timeout',ambiguous=True)
        first=self.plan();job=self.submit(first);self.assertEqual(job['state'],'unknown')
        self.cloud.build['memoryMB']=4096;second=self.plan()
        self.assertNotEqual(first['plan_id'],second['plan_id'])
        self.assert_code('sync_worker_busy',lambda:self.worker.create('other-request-123',second['plan_id']))
        self.assertEqual(self.worker.create(RID,first['plan_id'])['state'],'unknown')
    def test_copy_reconciliation_is_readonly_and_never_implies_runtime_success(self):
        raw=b'{"schemaVersion":2}'
        self.registry.copy_error=s.Error('registry_operation_timeout',ambiguous=True)
        plan=self.plan();job=self.submit(plan)
        with self.worker.transaction() as data:
            data['plans'][plan['plan_id']]['platform_digest']='sha256:'+s.sha(raw)
        calls=copy.deepcopy(self.cloud.calls);registry_calls=copy.deepcopy(self.registry.calls)
        for response,expected in [(None,'target_tag_not_found'),(b'wrong','target_digest_mismatch'),(raw,'exact_digest_verified')]:
            with self.subTest(expected=expected),patch.object(self.registry,'raw',return_value=response,create=True) as read:
                result=self.worker.get(RID)
                self.assertEqual(result['copy_reconciliation'],expected)
                self.assertEqual(result['state'],'unknown');self.assertIsNone(result['template_id'])
                self.assertFalse(result['runtime_verified']);read.assert_called_once_with(plan['target_image'],True,True)
        self.assertTrue(result['image_copied'])
        self.assertEqual(self.cloud.calls,calls);self.assertEqual(self.registry.calls,registry_calls)
        with patch.object(self.registry,'raw',side_effect=s.Error('registry_network_failed'),create=True):
            result=self.worker.get(RID)
        self.assertEqual(result['copy_reconciliation'],'check_unconfirmed');self.assertEqual(result['copy_check_error'],'registry_network_failed')
        self.assertEqual(result['state'],'unknown')
    def test_failure_receipt_contains_stage_and_only_safe_error_details(self):
        details={'upstream_action':'CreateSandboxTool','upstream_code':'MissingParameter.RoleArn','upstream_request_id':'abcdefgh-1234'}
        self.cloud.mutation_error=s.Error('tencent_request_rejected',details=details)
        result=self.submit()
        self.assertEqual(result['failed_stage'],'creating');self.assertEqual(result['error_details'],details)

    def balance_failure(self,legacy=True):
        self.cloud.mutation_error=s.Error('tencent_request_rejected',ambiguous=legacy,details={
            'upstream_action':'CreateSandboxTool','upstream_code':s.BALANCE_CODE,'upstream_request_id':'balance-12345678'})
        plan=self.plan();job=self.submit(plan)
        self.assertEqual(job['state'],'unknown' if legacy else 'failed')
        return plan,job
    def inventory(self,rows=None,total=None,error=None):
        original=self.cloud.native
        rows=rows if rows is not None else [{'ToolId':'sdt-existing','ToolName':'unrelated'}]
        def native(action,body):
            if action=='DescribeSandboxToolList' and 'ToolIds' not in body:
                self.cloud.calls.append((action,copy.deepcopy(body)))
                if error:raise error
                offset=body['Offset'];return {'TotalCount':len(rows) if total is None else total,'SandboxToolSet':copy.deepcopy(rows[offset:offset+100])}
            return original(action,body)
        self.cloud.native=native
    def test_legacy_balance_reconciliation_requires_full_inventory_and_preserves_receipt(self):
        plan,before=self.balance_failure();self.inventory()
        copies=len(self.registry.calls);creates=len([1 for action,_ in self.cloud.calls if action=='CreateSandboxTool'])
        after=self.worker.get(RID)
        self.assertEqual(after['state'],'failed');self.assertTrue(after['target_absence_verified'])
        self.assertEqual(after['remediation_code'],'recharge_tencent_account_then_resubmit')
        for field in ('error_code','error_details','failed_stage','image_copied','copy_attempted','create_attempted'):
            self.assertEqual(after[field],before[field])
        self.assertEqual(len(self.registry.calls),copies)
        self.assertEqual(len([1 for action,_ in self.cloud.calls if action=='CreateSandboxTool']),creates)
    def test_balance_target_exists_partial_zero_permission_and_duplicate_stay_unknown(self):
        cases=['target','partial','zero','permission','duplicate','changed_total']
        for case in cases:
            with self.subTest(case=case),tempfile.TemporaryDirectory() as state:
                self.cloud=Cloud();self.registry=Registry();self.worker=s.Worker(self.c,state,self.cloud,self.registry)
                plan,_=self.balance_failure()
                if case=='target':self.inventory([{'ToolId':'sdt-present','ToolName':plan['target_name']}])
                elif case=='partial':self.inventory(total=2)
                elif case=='zero':self.inventory([])
                elif case=='permission':self.inventory(error=s.Error('tencent_request_rejected'))
                elif case=='duplicate':self.inventory([{'ToolId':'sdt-same','ToolName':'a'},{'ToolId':'sdt-same','ToolName':'b'}])
                else:
                    self.inventory([{'ToolId':'sdt-'+str(i),'ToolName':'other'} for i in range(101)])
                    original=self.cloud.native
                    def changing(action,body):
                        result=original(action,body)
                        if body.get('Offset')==100:result['TotalCount']=102
                        return result
                    self.cloud.native=changing
                after=self.worker.get(RID)
                self.assertEqual(after['state'],'unknown');self.assertFalse(after['target_absence_verified'])
                self.assert_code('sync_plan_already_submitted',lambda:self.worker.create('new-request-123',plan['plan_id']))
    def test_other_ambiguous_failure_cannot_reconcile_as_balance(self):
        plan,_=self.balance_failure()
        with self.worker.transaction() as data:data['jobs'][RID]['error_details']['upstream_code']='FailedOperation.Other'
        self.inventory()
        with patch.object(self.registry,'raw',return_value=None,create=True):after=self.worker.get(RID)
        self.assertEqual(after['state'],'unknown');self.assertNotIn('target_absence_verified',after)
        self.assertFalse(any(a=='DescribeSandboxToolList' for a,_ in self.cloud.calls))
    def test_balance_explicit_retry_reuses_digest_without_copy_and_changes_client_token(self):
        plan,_=self.balance_failure();self.inventory();self.worker.get(RID)
        self.cloud.mutation_error=None;before=len(self.registry.calls)
        with patch.object(s.threading.Thread,'start',lambda _:None):job=self.worker.create('new-balance-request',plan['plan_id'])
        self.assertEqual(job['resumed_from'],RID);self.assertTrue(job['reuse_verified_image'])
        self.worker.execute('new-balance-request');job=self.worker.get('new-balance-request',False)
        self.assertEqual(job['state'],'ready');self.assertTrue(job['image_reused']);self.assertFalse(job['copy_attempted'])
        self.assertEqual([call[0] for call in self.registry.calls[before:]],['verify'])
        bodies=[body for action,body in self.cloud.calls if action=='CreateSandboxTool']
        self.assertEqual(len(bodies),2);self.assertNotEqual(bodies[0]['ClientToken'],bodies[1]['ClientToken'])
        self.assertEqual(bodies[0]['CustomConfiguration']['Image'],bodies[1]['CustomConfiguration']['Image'])
        self.assert_code('sync_plan_already_submitted',lambda:self.worker.create('third-request-123',plan['plan_id']))
    def test_balance_retry_rechecks_immutable_source_role_digest_private_quota_and_absence(self):
        cases=['source','role','digest','private','quota','target','permission']
        for case in cases:
            with self.subTest(case=case),tempfile.TemporaryDirectory() as state:
                self.c=config();self.cloud=Cloud();self.registry=Registry();self.worker=s.Worker(self.c,state,self.cloud,self.registry)
                plan,_=self.balance_failure();self.inventory();self.worker.get(RID)
                self.cloud.mutation_error=None
                with patch.object(s.threading.Thread,'start',lambda _:None):self.worker.create('retry-check-12345',plan['plan_id'])
                if case=='source':self.cloud.build['memoryMB']=4096
                elif case=='role':self.c['role_arn']='qcs::cam::uin/123:roleName/changed'
                elif case=='digest':self.registry.verify_error=s.Error('target_digest_mismatch')
                elif case=='private':self.cloud.private_error=s.Error('target_repository_private_unconfirmed')
                elif case=='quota':self.cloud.usage=10
                elif case=='target':self.inventory([{'ToolId':'sdt-found','ToolName':plan['target_name']}])
                elif case=='permission':self.inventory(error=s.Error('tencent_request_rejected'))
                before=len(self.registry.calls);self.worker.execute('retry-check-12345')
                after=self.worker.get('retry-check-12345',False)
                self.assertEqual(after['state'],'failed');self.assertFalse(after['create_attempted'])
                self.assertFalse(any(call[0]=='copy' for call in self.registry.calls[before:]))
                self.assertEqual(len([1 for action,_ in self.cloud.calls if action=='CreateSandboxTool']),1)
    def test_balance_inventory_pagination_complete_and_bounded(self):
        self.inventory([{'ToolId':'sdt-'+str(i),'ToolName':'other'} for i in range(101)])
        self.assertEqual(self.worker.target_template_absent('wanted'),101)
        self.assertEqual([body['Offset'] for action,body in self.cloud.calls if action=='DescribeSandboxToolList'],[0,100])
    def test_balance_inventory_nonempty_next_token_stays_unknown(self):
        self.balance_failure();self.inventory();original=self.cloud.native
        def tokenized(action,body):
            result=original(action,body)
            if action=='DescribeSandboxToolList':result['NextToken']='more-templates-remain'
            return result
        self.cloud.native=tokenized
        result=self.worker.get(RID)
        self.assertEqual(result['state'],'unknown');self.assertFalse(result['target_absence_verified'])
        self.assertEqual(result['balance_check_error'],'target_template_inventory_unconfirmed')
    def test_balance_resume_preserves_same_request_idempotency_and_global_gate(self):
        plan,_=self.balance_failure();self.inventory();self.worker.get(RID)
        before=copy.deepcopy(self.cloud.calls)
        self.assertEqual(self.worker.create(RID,plan['plan_id'])['state'],'failed')
        self.assertEqual(self.cloud.calls,before)
        with self.worker.transaction() as data:
            other=copy.deepcopy(data['jobs'][RID]);other.update(request_id='other-unknown-job',id='other-unknown-job',plan_id='e'*64,state='unknown')
            data['jobs']['other-unknown-job']=other
        self.assert_code('sync_worker_busy',lambda:self.worker.create('balance-retry-blocked',plan['plan_id']))
    def test_unreconciled_definite_balance_failure_cannot_resume(self):
        plan,_=self.balance_failure(legacy=False)
        self.assert_code('sync_plan_already_submitted',lambda:self.worker.create('too-early-retry',plan['plan_id']))

class CloudTests(unittest.TestCase):
    def test_only_exact_balance_failure_is_definite(self):
        for code in (s.BALANCE_CODE,'FailedOperation.Other','FailedOperation.InsufficientBalance.Other'):
            payload={'Response':{'Error':{'Code':code},'RequestId':'balance-12345678'}}
            connection=types.SimpleNamespace(request=lambda *a,**k:None,getresponse=lambda:types.SimpleNamespace(status=200,read=lambda _:s.encoded(payload)),close=lambda:None)
            with self.subTest(code=code),patch.object(s.http.client,'HTTPSConnection',return_value=connection),self.assertRaises(s.Error) as cm:
                s.Cloud(config()).native('CreateSandboxTool',{})
            self.assertEqual(cm.exception.ambiguous,code!=s.BALANCE_CODE)
    def test_native_request_is_fixed_and_signed_without_redirect(self):
        c=s.Cloud(config());connection=types.SimpleNamespace(request=lambda *a,**k:None,getresponse=lambda:types.SimpleNamespace(status=200,read=lambda _:b'{"Response":{"ToolId":"sdt-test"}}'),close=lambda:None)
        with patch.object(s.http.client,'HTTPSConnection',return_value=connection) as factory,patch.object(connection,'request') as request,patch.object(s.time,'time',return_value=1700000000):
            self.assertEqual(c.native('CreateSandboxTool',{'ToolName':'test'})['ToolId'],'sdt-test')
        self.assertEqual(factory.call_args.args[0],'ags.tencentcloudapi.com')
        kwargs=request.call_args.kwargs
        self.assertEqual(request.call_args.args,('POST','/'));self.assertEqual(kwargs['headers']['X-TC-Version'],'2025-09-20')
        self.assertEqual(kwargs['headers']['X-TC-Region'],'ap-guangzhou')
        self.assertRegex(kwargs['headers']['Authorization'],r'TC3-HMAC-SHA256 Credential=private-id-test/2023-11-14/ags/tc3_request, SignedHeaders=content-type;host, Signature=[0-9a-f]{64}$')
        with patch.object(s.http.client,'HTTPSConnection') as factory,self.assertRaises(s.Error):c.native('DeleteSandboxTool',{})
        factory.assert_not_called()
    def test_quota_and_private_repository_strict_fields(self):
        c=s.Cloud(config())
        with patch.object(c,'native',return_value={'AccountQuotaOverview':{'Quota':{'SandboxTools':10},'Usage':{'SandboxTools':10}}}):self.assertEqual(c.quota(),{'limit':10,'usage':10,'available':0})
        for public in (1,False,'0',None):
            with self.subTest(public=public),patch.object(c,'native',return_value={'Data':{'RepoName':'sbtest/aries-jiuwenswarm','Server':'ccr.ccs.tencentyun.com','Public':public}}),self.assertRaises(s.Error):c.private_repository()
        with patch.object(c,'native',return_value={'Data':{'RepoName':'sbtest/aries-jiuwenswarm','Server':'ccr.ccs.tencentyun.com','Public':0}}):self.assertTrue(c.private_repository())
    def test_native_diagnostic_fields_exclude_free_text_and_invalid_identifiers(self):
        for code,request_id in [('MissingParameter.RoleArn','f8b79915-1234'),('unsafe secret=x','not a request')]:
            payload={'Response':{'Error':{'Code':code,'Message':'password=do-not-output'},'RequestId':request_id}}
            connection=types.SimpleNamespace(request=lambda *a,**k:None,getresponse=lambda:types.SimpleNamespace(status=200,read=lambda _:s.encoded(payload)),close=lambda:None)
            with self.subTest(code=code),patch.object(s.http.client,'HTTPSConnection',return_value=connection),self.assertRaises(s.Error) as cm:
                s.Cloud(config()).native('CreateSandboxTool',{})
            details=cm.exception.details;self.assertEqual(details['upstream_action'],'CreateSandboxTool')
            self.assertNotIn('do-not-output',json.dumps(details));self.assertNotIn('Message',details)
            if code.startswith('Missing'):self.assertEqual(details['upstream_code'],code);self.assertEqual(details['upstream_request_id'],request_id)
            else:self.assertNotIn('upstream_code',details);self.assertNotIn('upstream_request_id',details)

class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.auth=Path(self.temp.name)/'auth';self.auth.write_text('{}');self.auth.chmod(0o600)
        self.registry=s.Registry({'source_authfile':str(self.auth),'target_authfile':str(self.auth)})
    def blobs(self,arch='amd64',env=None):
        cfg=s.encoded({'architecture':arch,'os':'linux','config':{'Env':env or ['PATH=/bin']}})
        manifest=s.encoded({'schemaVersion':2,'config':{'digest':'sha256:'+s.sha(cfg)},'layers':[]})
        return cfg,manifest,'sha256:'+s.sha(manifest)
    def test_single_manifest_and_index_select_exact_amd64(self):
        cfg,manifest,digest=self.blobs()
        index=s.encoded({'manifests':[{'digest':digest,'platform':{'architecture':'amd64','os':'linux'}},{'digest':D,'platform':{'architecture':'arm64','os':'linux'}}]})
        index_digest='sha256:'+s.sha(index)
        with patch.object(self.registry,'raw',side_effect=[index,manifest]),patch.object(self.registry,'run',return_value=cfg):
            info=self.registry.inspect(s.SOURCE_REPO+'@'+index_digest)
        self.assertEqual(info['platform_digest'],digest);self.assertEqual(info['source_manifest_digest'],index_digest)
    def test_config_uses_raw_blob_not_pretty_oci_config(self):
        # A Docker-format raw config retains its original ordering/whitespace
        # and Docker-specific fields. Default --config renders a different
        # OCIConfig representation and cannot be used to validate its digest.
        raw=b'{"architecture":"amd64","os":"linux","docker_version":"27.5.1","config":{"Env":["PATH=/bin"]},"rootfs":{"type":"layers","diff_ids":[]}}'
        pretty=(json.dumps(json.loads(raw),indent=4)+'\n').encode()
        manifest=s.encoded({'schemaVersion':2,'config':{'digest':'sha256:'+s.sha(raw)},'layers':[]})
        digest='sha256:'+s.sha(manifest)
        def render(args,**kwargs):return raw if '--raw' in args else pretty
        with patch.object(self.registry,'raw',return_value=manifest),patch.object(self.registry,'run',side_effect=render) as run:
            info=self.registry.inspect(s.SOURCE_REPO+'@'+digest)
        self.assertEqual(info['config_digest'],'sha256:'+s.sha(raw))
        self.assertIn('--config',run.call_args.args[0]);self.assertIn('--raw',run.call_args.args[0])
        for changed in (pretty,raw+b'\n',raw.replace(b'27.5.1',b'27.5.2')):
            with self.subTest(changed_sha=s.sha(changed)),patch.object(self.registry,'raw',return_value=manifest),patch.object(self.registry,'run',return_value=changed),self.assertRaises(s.Error) as cm:
                self.registry.inspect(s.SOURCE_REPO+'@'+digest)
            self.assertEqual(cm.exception.code,'source_config_digest_mismatch')
    def test_config_arch_secret_and_hash_fail_closed(self):
        for arch,env,error in [('arm64',None,'source_image_architecture_mismatch'),('amd64',['API_KEY=private'],'source_image_secret_environment')]:
            cfg,manifest,digest=self.blobs(arch,env)
            with patch.object(self.registry,'raw',return_value=manifest),patch.object(self.registry,'run',return_value=cfg),self.assertRaises(s.Error) as cm:
                self.registry.inspect(s.SOURCE_REPO+'@'+digest)
            self.assertEqual(cm.exception.code,error)
        cfg,manifest,digest=self.blobs()
        with patch.object(self.registry,'raw',return_value=manifest),patch.object(self.registry,'run',return_value=b'{}'),self.assertRaises(s.Error) as cm:self.registry.inspect(s.SOURCE_REPO+'@'+digest)
        self.assertEqual(cm.exception.code,'source_config_digest_mismatch')
    def test_only_exact_gpg_public_fingerprint_is_allowed(self):
        for name,value,allowed in [('GPG_KEY','A1b2'*10,True),('API_KEY','A1b2'*10,False),
                                   ('OTHER_KEY','A1b2'*10,False),('gpg_key','A1b2'*10,False),
                                   ('GPG_KEY','A'*64,False),('GPG_KEY','A'*39,False),
                                   ('GPG_KEY','Z'*40,False),('GPG_KEY','private-material',False)]:
            with self.subTest(name=name,length=len(value)):
                cfg,manifest,digest=self.blobs(env=[name+'='+value])
                with patch.object(self.registry,'raw',return_value=manifest),patch.object(self.registry,'run',return_value=cfg):
                    if allowed:self.assertEqual(self.registry.inspect(s.SOURCE_REPO+'@'+digest)['platform'],'linux/amd64')
                    else:
                        with self.assertRaises(s.Error) as cm:self.registry.inspect(s.SOURCE_REPO+'@'+digest)
                        self.assertEqual(cm.exception.code,'source_image_secret_environment')
    def test_registry_missing_auth_tls_and_existing_tag(self):
        for stderr,absent in [(b'manifest unknown',True),(b'unauthorized',False),(b'TLS error',False)]:
            with patch.object(s.subprocess,'run',return_value=types.SimpleNamespace(returncode=1,stdout=b'',stderr=stderr)):
                if absent:self.assertIsNone(self.registry.raw(s.TARGET_REPO+':new',True,True))
                else:
                    with self.assertRaises(s.Error):self.registry.raw(s.TARGET_REPO+':new',True,True)
        with patch.object(self.registry,'raw',return_value=b'{}'),self.assertRaises(s.Error) as cm:self.registry.absent(s.TARGET_REPO+':new')
        self.assertEqual(cm.exception.code,'target_tag_already_exists')
    def test_copy_preserves_digest_without_shell_or_credentials(self):
        with patch.object(self.registry,'absent'),patch.object(s.subprocess,'run',return_value=types.SimpleNamespace(returncode=0,stdout=b'',stderr=b'')) as run:
            self.registry.copy(s.SOURCE_REPO+'@'+D,s.TARGET_REPO+':new')
        args,kwargs=run.call_args
        self.assertIn('--preserve-digests',args[0]);self.assertNotIn('shell',kwargs);self.assertEqual(kwargs['timeout'],1800)
        self.assertNotIn('HOME',kwargs['env']);self.assertIn('--src-authfile',args[0])
    def test_registry_diagnostics_are_classified_without_echoing_stderr(self):
        for message,error in [(b'unauthorized: secret=value','registry_authentication_failed'),
                              (b'x509: secret=value','registry_tls_failed'),
                              (b'no such host secret=value','registry_network_failed'),
                              (b'no space left on device secret=value','registry_storage_unavailable')]:
            with self.subTest(error=error),patch.object(s.subprocess,'run',return_value=types.SimpleNamespace(returncode=1,stdout=b'',stderr=message)),self.assertRaises(s.Error) as cm:
                self.registry.raw(s.TARGET_REPO+':new',True,True)
            self.assertEqual(cm.exception.code,error);self.assertNotIn('secret',str(cm.exception))
    def test_source_reference_and_private_auth_file(self):
        for value in [s.SOURCE_REPO+':latest','evil/image@'+D,s.SOURCE_REPO+'@'+D+';cmd']:
            with self.assertRaises(s.Error):s.parse_image(value)
        self.auth.chmod(0o644)
        with self.assertRaises(s.Error):self.registry.auth()

class HttpTests(unittest.TestCase):
    def call(self,method,path,body=None,token='x'*40):
        handler=s.Handler.__new__(s.Handler);handler.command=method;handler.path=path
        handler.headers=Message();handler.headers['X-Aries-Proxy-Token']=token;handler.headers['Content-Type']='application/json'
        raw=s.encoded(body) if body is not None else b'';handler.headers['Content-Length']=str(len(raw));handler.rfile=io.BytesIO(raw)
        worker=types.SimpleNamespace(catalog=lambda:{'templates':[]},create=lambda r,p:{'request_id':r},preview=lambda t,b:{'source':t})
        handler.server=types.SimpleNamespace(worker=worker,token='x'*40);result=[];handler.reply=lambda d,status=200:result.append((status,d))
        handler.dispatch();return result[0]
    def test_authentication_and_fixed_routes(self):
        self.assertEqual(self.call('GET','/api/source-templates',token='bad')[0],401)
        self.assertEqual(self.call('GET','/api/source-templates?url=evil')[0],400)
        self.assertEqual(self.call('GET','/api/source-templates'),(200,{'templates':[]}))
    def test_extra_resource_url_and_credentials_rejected(self):
        for key in ['url','cpu_count','memory_mb','credentials','command']:
            self.assertEqual(self.call('POST','/api/sync-jobs',{'request_id':RID,'plan_id':'a'*64,key:'x'})[0],400)
        self.assertEqual(self.call('POST','/api/sync-jobs',{'request_id':RID,'plan_id':'a'*64})[0],202)

if __name__=='__main__':unittest.main()

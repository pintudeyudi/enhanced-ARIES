"""Offline-only boundaries: fake gray catalog, registry and target adapter."""
import copy,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import sync_worker as s
D='sha256:'+'a'*64
IMAGE=s.SOURCE_REPO+'@'+D
RID='sync-test-12345678'
class Cloud:
    def __init__(self):
        self.template={'templateID':'source-tid','gatewayID':s.GATEWAY,'buildID':'source-bid','arch':'x86_64','names':['ARIES test']}
        self.build={'templateID':'source-tid','buildID':'source-bid','status':'ready','cpuCount':4,'memoryMB':8192,'fromImage':IMAGE,'readyCmd':s.KNOWN_READY,'steps':[]}
    def gray(self,path):
        if path=='/v2/templates':return [copy.deepcopy(self.template)]
        return copy.deepcopy(self.build if '/builds/' in path else self.template)
class Registry:
    def __init__(self):self.digest=D;self.calls=[]
    def inspect(self,image):
        self.calls.append(image)
        return {'source_manifest_digest':self.digest,'platform_digest':self.digest,'config_digest':'sha256:'+'b'*64,'platform':'linux/amd64'}
class Target:
    def __init__(self):self.revision=1;self.calls=[];self.fail=None;self.result={};self.before_mutation=None
    def configuration(self):return {'provider':'volcengine','mode':'fake','revision':self.revision}
    def preview(self,source,image):return {'supported':True,'reasons':[],'mode':'fake','warnings':[]}
    def execute(self,plan,request_id,checkpoint):
        checkpoint(state='importing',stage='import_image',external_mutation_attempted=True)
        if self.before_mutation:self.before_mutation()
        self.calls.append(('import',plan['source']['image']))
        if self.fail:raise self.fail
        checkpoint(image_imported=True)
        checkpoint(state='creating',stage='create_template',external_mutation_attempted=True)
        self.calls.append(('create',plan['target_name']))
        return {'state':'ready','template_id':'tpl-test','target_identity_verified':True,'image_imported':True,'image_digest_verified':False}
    def refresh(self,job,plan):self.calls.append(('read',job.get('template_id')));return self.result
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.c={'gray_api_url':s.GRAY_API,'gray_gateway_id':s.GATEWAY,'enable_submissions':True}
        self.cloud=Cloud();self.registry=Registry();self.target=Target()
        self.worker=s.Worker(self.c,self.temp.name,self.cloud,self.registry,self.target)
    def plan(self):return self.worker.preview('source-tid','source-bid')
    def queue(self,plan=None,rid=RID):
        plan=plan or self.plan()
        with patch.object(s.threading.Thread,'start',lambda _:None):return self.worker.create(rid,plan['plan_id'])
    def submit(self,plan=None):
        self.queue(plan);self.worker.execute(RID);return self.worker.get(RID,False)
    def code(self,code,fn):
        with self.assertRaises(s.Error) as cm:fn()
        self.assertEqual(cm.exception.code,code)
    def test_default_target_and_submission_switch_block(self):
        self.worker.target=s.DisabledTarget();p=self.plan()
        self.assertIn('target_native_creation_not_configured',p['reasons'])
        self.code('sync_plan_blocked',lambda:self.queue(p));self.assertEqual(self.target.calls,[])
        self.worker.target=self.target;self.c['enable_submissions']=False
        self.assertIn('sync_submission_disabled',self.plan()['reasons'])
    def test_fixed_gray_endpoint_and_source_repository(self):
        self.code('gray_endpoint_required',lambda:s.Cloud({**self.c,'gray_api_url':'https://production.example'}))
        for image in ('https://evil/image','swr.cn-southwest-2.myhuaweicloud.com/other/repo@'+D,IMAGE+'?x'):
            self.cloud.build['fromImage']=image;self.assertFalse(self.plan()['supported'])
    def test_gateway_identity_fail_closed(self):
        self.cloud.template['gatewayID']='other';self.code('gray_template_identity_mismatch',self.plan)
        self.assertEqual(self.target.calls,[])
    def test_missing_steps_unknown_command_arm_unsupported(self):
        del self.cloud.build['steps'];self.cloud.build['readyCmd']='curl https://arbitrary';self.cloud.template['arch']='arm64'
        self.assertTrue({'source_steps_manual_review_required','source_ready_command_manual_review_required','arm_or_unknown_architecture_unsupported'}.issubset(self.plan()['reasons']))
        self.assertEqual(self.registry.calls,[])
    def test_exact_reviewed_recipe_for_missing_steps(self):
        del self.cloud.build['steps'];self.cloud.build['readyCmd']=None
        self.c['verified_recipes']=[{'template_id':'source-tid','build_id':'source-bid','image':IMAGE,'empty_steps_verified':True,'ready_cmd_sha256':s.sha(s.encoded(None)),'evidence':'reviewed-result.json'}]
        self.assertTrue(self.plan()['supported']);self.c['verified_recipes'][0]['build_id']='other'
        self.assertFalse(self.plan()['supported'])
    def test_preview_stable_and_readonly(self):
        self.assertEqual(self.plan()['plan_id'],self.plan()['plan_id']);self.assertEqual(self.target.calls,[])
    def test_mutation_receipt_durable_before_dispatch(self):
        def check():
            job=json.loads((Path(self.temp.name)/'sync.private.json').read_text())['jobs'][RID]
            self.assertTrue(job['external_mutation_attempted']);self.assertEqual(job['mutation_events'][0]['stage'],'import_image')
        self.target.before_mutation=check;job=self.submit()
        self.assertEqual(job['state'],'ready');self.assertFalse(job['runtime_verified']);self.assertFalse(job['image_digest_verified'])
        self.assertEqual(len(job['mutation_events']),2)
        self.assertEqual((Path(self.temp.name)/'sync.private.json').stat().st_mode&0o777,0o600)
    def test_request_id_idempotent_and_no_duplicate_plan(self):
        p=self.plan();self.submit(p);before=list(self.target.calls)
        self.assertEqual(self.worker.create(RID,p['plan_id'])['state'],'ready');self.assertEqual(self.target.calls,before)
        self.code('sync_plan_already_submitted',lambda:self.worker.create('another-request',p['plan_id']))
        self.code('request_id_conflict',lambda:self.worker.create(RID,'b'*64))
    def test_configuration_drift_before_mutation(self):
        self.queue();self.target.revision=2;self.worker.execute(RID)
        self.assertEqual(self.worker.get(RID,False)['error_code'],'configuration_changed_since_preview');self.assertEqual(self.target.calls,[])
    def test_digest_drift_before_mutation(self):
        self.queue();self.registry.digest='sha256:'+'c'*64;self.worker.execute(RID)
        self.assertEqual(self.worker.get(RID,False)['error_code'],'source_changed_since_preview');self.assertEqual(self.target.calls,[])
    def test_timeout_unknown_no_replay_and_blocks_new_jobs(self):
        self.target.fail=TimeoutError('private freeform upstream message');job=self.submit()
        self.assertEqual(job['state'],'unknown');self.assertNotIn('private freeform',json.dumps(job))
        self.worker.execute(RID);self.assertEqual(len(self.target.calls),1)
        self.target.revision=2;p2=self.plan();self.code('sync_worker_busy',lambda:self.worker.create('another-request',p2['plan_id']))
    def test_restart_preserves_identity_marks_unfinished_unknown(self):
        p=self.plan();self.queue(p);restarted=s.Worker(self.c,self.temp.name,self.cloud,self.registry,self.target)
        job=restarted.get(RID,False);self.assertEqual(job['state'],'unknown');self.assertEqual(job['plan_id'],p['plan_id']);self.assertEqual(self.target.calls,[])
    def test_duplicate_mutation_stage_rejected(self):
        self.queue();self.worker.checkpoint(RID,state='creating',stage='create_template',external_mutation_attempted=True)
        self.code('mutation_stage_already_attempted',lambda:self.worker.checkpoint(RID,state='creating',stage='create_template',external_mutation_attempted=True))
    def test_readback_cannot_claim_ready_without_evidence(self):
        self.queue();self.worker.active_requests.clear();self.worker.update(RID,state='unknown',external_mutation_attempted=True)
        self.target.result={'state':'ready','template_id':'tpl-test'};job=self.worker.get(RID)
        self.assertEqual(job['state'],'unknown');self.assertEqual(job['error_code'],'target_verification_incomplete');self.assertEqual(self.target.calls,[('read',None)])
    def test_stale_readback_does_not_regress_completed_job(self):
        self.queue();self.worker.active_requests.clear();self.worker.update(RID,state='creating',external_mutation_attempted=True)
        def stale(job,plan):
            self.worker.update(RID,state='ready',template_id='tpl-test',target_identity_verified=True,image_imported=True)
            return {'state':'creating'}
        self.target.refresh=stale
        self.assertEqual(self.worker.get(RID)['state'],'ready')
    def test_service_lease_rejects_second_process_before_journal_recovery(self):
        lease=s.service_lease(self.temp.name)
        try:self.code('sync_service_already_running',lambda:s.service_lease(self.temp.name))
        finally:os.close(lease)
    def test_poll_during_active_mutation_does_not_run_recovery(self):
        self.queue();self.worker.update(RID,state='importing',image_import_ticket_id='ticket-test')
        self.target.result={'state':'unknown','error_code':'sync_reconciliation_required'}
        self.assertEqual(self.worker.get(RID)['state'],'importing');self.assertEqual(self.target.calls,[])
    def test_catalog_readonly(self):
        self.assertEqual(self.worker.catalog()['templates'][0]['template_id'],'source-tid');self.assertEqual(self.target.calls,[])
if __name__=='__main__':unittest.main()

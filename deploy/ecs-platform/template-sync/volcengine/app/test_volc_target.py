"""Offline target adapter contract tests. No cloud or registry calls."""
import copy,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import sync_worker as s
import volc_target as v
from test_sync_worker import Cloud,Registry as SourceRegistry

MANIFEST={'schemaVersion':2,'config':{'digest':'sha256:'+'b'*64},'layers':[]}
RAW=s.encoded(MANIFEST);D='sha256:'+s.sha(RAW)
IMAGE={'source_manifest_digest':D,'platform_digest':D,'config_digest':MANIFEST['config']['digest'],'platform':'linux/amd64'}
class Native:
    def __init__(self):self.calls=[];self.phase='Running';self.conditions=[];self.tag_rows=[];self.status='success'
    def call(self,action,**kw):
        self.calls.append((action,copy.deepcopy(kw)))
        if action=='list_registries':items=[{'name':v.REGISTRY,'status':{'phase':self.phase,'conditions':self.conditions}}]
        elif action=='list_repositories':items=[{'name':v.REPOSITORY,'namespace':v.NAMESPACE,'access_level':'Private'}]
        elif action=='list_domains':items=[{'domain':v.REGISTRY_HOST}]
        elif action=='list_tags':items=copy.deepcopy(self.tag_rows)
        elif action=='get_authorization_token':return {'username':'private-user','token':'private-token'}
        elif action=='precache_sandbox_images':return {'ticket_id':'ticket-test'}
        elif action=='get_sandbox_image_precache_ticket':return {'ticket_id':'ticket-test','status':self.status}
        else:raise AssertionError(action)
        return {'items':items,'total_count':len(items)}
class E2B:
    def __init__(self):self.calls=[];self.name=None;self.resources=None;self.status='ready';self.reply_ids={'templateID':'tpl-test','buildID':'build-test'}
    def call(self,method,path,body=None):
        self.calls.append((method,path,copy.deepcopy(body)))
        if path=='/templates':return []
        if path=='/v3/templates':self.name=body['name'];self.resources=body;return self.reply_ids
        if method=='POST' and path.startswith('/v2/templates/'):return {}
        if '/status' in path:return {'templateID':'tpl-test','buildID':'build-test','status':self.status}
        if path=='/templates/tpl-test':return {'templateID':'tpl-test','buildID':'build-test','activeBuildID':'build-test','buildStatus':'ready','functionID':'builder-test','names':[self.name],'aliases':[],'cpuCount':self.resources['cpuCount'],'memoryMB':self.resources['memoryMB']}
        raise AssertionError((method,path))
class Registry:
    def __init__(self):self.calls=[];self.raw=RAW;self.authfile=None;self.fail_copy=False;self.inspects=0;self.fail_inspect_at=0
    def auth(self):return '/private/source-auth.json'
    def run(self,argv,**kw):
        self.calls.append((list(argv),kw))
        if argv[0]=='copy':
            self.authfile=argv[argv.index('--dest-authfile')+1]
            assert Path(self.authfile).stat().st_mode&0o777==0o600
            assert Path(self.authfile).parent.stat().st_mode&0o777==0o700
            assert 'private-token' not in ' '.join(argv)
            if self.fail_copy:raise s.Error('registry_network_failed')
            return b''
        if argv[0]=='inspect':
            self.inspects+=1
            if self.inspects==self.fail_inspect_at:raise s.Error('registry_network_failed')
            return self.raw
        raise AssertionError(argv)
class TargetTests(unittest.TestCase):
    def setUp(self):
        self.config={'volc_api_key':'private-e2b','target_repository':v.TARGET_REPO}
        self.native=Native();self.e2b=E2B();self.registry=Registry()
        self.target=v.Target(self.config,self.native,self.e2b,self.registry,sleep=lambda _:None)
        self.source={'template_id':'source-tid','build_id':'source-bid','cpu_count':4,'memory_mb':8192,'image':s.SOURCE_REPO+'@'+D}
        dest,name=self.target.destination(self.source,IMAGE)
        self.plan={'source':self.source,**IMAGE,'target_image':dest,'target_name':name}
        self.checkpoints=[]
    def checkpoint(self,**kw):self.checkpoints.append(copy.deepcopy(kw))
    def code(self,code,fn):
        with self.assertRaises(s.Error) as cm:fn()
        self.assertEqual(cm.exception.code,code);return cm.exception
    def test_preview_only_reads_no_token_or_mutation(self):
        self.assertTrue(self.target.preview(self.source,IMAGE)['supported'])
        self.assertFalse(any(x[0] in ('get_authorization_token','precache_sandbox_images') for x in self.native.calls))
        self.assertFalse(any(x[0]=='POST' for x in self.e2b.calls));self.assertEqual(self.registry.calls,[])
    def test_stopped_balance_exact_reason(self):
        self.native.phase='Stopped';self.native.conditions=['Balance']
        self.assertEqual(self.target.preview(self.source,IMAGE)['reasons'],['target_registry_stopped_balance'])
        self.assertEqual(len(self.native.calls),1)
    def test_existing_target_tag_rejected(self):
        self.native.tag_rows=[{'name':'existing','digest':D}]
        self.assertIn('target_tag_already_exists',self.target.preview(self.source,IMAGE)['reasons'])
    def test_success_exact_copy_build_payload_and_separate_runtime_evidence(self):
        result=self.target.execute(self.plan,'request-test',self.checkpoint)
        self.assertEqual(result['state'],'ready');self.assertTrue(result['image_digest_verified'])
        self.assertTrue(result['target_identity_verified']);self.assertNotIn('runtime_verified',result)
        post=[x for x in self.e2b.calls if x[0]=='POST']
        self.assertEqual(post[0][2],{'name':self.plan['target_name'],'cpuCount':4,'memoryMB':8192})
        self.assertEqual(post[1][2],{'steps':[],'force':False,'fromImage':self.plan['target_image']})
        self.assertEqual([x['stage'] for x in self.checkpoints if x.get('external_mutation_attempted')],['copy_image','precache_image','register_template','trigger_build'])
        self.assertFalse(Path(self.registry.authfile).exists())
        self.assertIn('--preserve-digests',self.registry.calls[0][0])
        self.assertNotIn('private-token',json.dumps(result));self.assertNotIn('private-token',json.dumps(self.checkpoints))
    def test_copy_failure_ambiguous_and_authfile_removed(self):
        self.registry.fail_copy=True
        exc=self.code('registry_network_failed',lambda:self.target.execute(self.plan,'request-test',self.checkpoint))
        self.assertTrue(exc.ambiguous);self.assertFalse(Path(self.registry.authfile).exists())
        self.assertFalse(any(x[0]=='precache_sandbox_images' for x in self.native.calls))
    def test_digest_mismatch_prevents_precache_and_build(self):
        self.registry.raw=b'wrong'
        self.code('target_digest_mismatch',lambda:self.target.execute(self.plan,'request-test',self.checkpoint))
        self.assertFalse(any(x[0]=='precache_sandbox_images' for x in self.native.calls));self.assertFalse(any(x[0]=='POST' for x in self.e2b.calls))
    def test_precache_failure_never_registers_template(self):
        self.native.status='failed'
        self.code('target_precache_failed',lambda:self.target.execute(self.plan,'request-test',self.checkpoint))
        self.assertFalse(any(x[0]=='POST' for x in self.e2b.calls));self.assertFalse(Path(self.registry.authfile).exists())
    def test_malformed_registration_is_unknown(self):
        self.e2b.reply_ids={}
        exc=self.code('target_template_id_unconfirmed',lambda:self.target.execute(self.plan,'request-test',self.checkpoint))
        self.assertTrue(exc.ambiguous);self.assertEqual(len([x for x in self.e2b.calls if x[0]=='POST']),1)
    def test_build_error_is_not_ready(self):
        self.e2b.status='error'
        self.code('target_template_build_failed',lambda:self.target.execute(self.plan,'request-test',self.checkpoint))
    def test_unknown_recovery_reads_only_and_does_not_continue_creation(self):
        result=self.target.refresh({'image_import_ticket_id':'ticket-test'},self.plan)
        self.assertEqual(result['state'],'unknown');self.assertEqual(result['error_code'],'sync_reconciliation_required')
        self.assertEqual([x[0] for x in self.native.calls],['get_sandbox_image_precache_ticket']);self.assertEqual(self.e2b.calls,[])
    def test_readback_resource_mismatch_fails(self):
        self.e2b.name=self.plan['target_name'];self.e2b.resources={'cpuCount':8,'memoryMB':8192}
        self.code('target_template_resources_mismatch',lambda:self.target.validate_template('tpl-test','build-test',self.plan))
class RecoveryTests(unittest.TestCase):
    def test_final_registry_read_failure_recovers_readonly_to_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            cloud=Cloud();source_registry=SourceRegistry();source_registry.digest=D
            cloud.build['fromImage']=s.SOURCE_REPO+'@'+D
            native=Native();e2b=E2B();registry=Registry();registry.fail_inspect_at=3
            config={'gray_api_url':s.GRAY_API,'gray_gateway_id':s.GATEWAY,'enable_submissions':True,'volc_api_key':'private-e2b'}
            target=v.Target(config,native,e2b,registry,sleep=lambda _:None)
            worker=s.Worker(config,folder,cloud,source_registry,target)
            plan=worker.preview('source-tid','source-bid')
            with patch.object(s.threading.Thread,'start',lambda _:None):worker.create('recovery-test',plan['plan_id'])
            worker.execute('recovery-test');job=worker.get('recovery-test',False)
            self.assertEqual(job['state'],'unknown');self.assertEqual(job['template_id'],'tpl-test');self.assertEqual(job['build_id'],'build-test')
            native.tag_rows=[{'name':job['target_image'].rsplit(':',1)[1],'digest':D}]
            posts=len([x for x in e2b.calls if x[0]=='POST'])
            self.assertEqual(worker.get('recovery-test')['state'],'ready')
            self.assertEqual(len([x for x in e2b.calls if x[0]=='POST']),posts)
    def test_submitted_poll_failures_remain_ambiguous(self):
        native=Native();e2b=E2B();target=v.Target({'volc_api_key':'private'},native,e2b,Registry())
        with patch.object(native,'call',side_effect=s.Error('volc_native_request_unconfirmed')):
            with self.assertRaises(s.Error) as exc:target.precache_status('ticket-test')
            self.assertTrue(exc.exception.ambiguous)
        with patch.object(e2b,'call',side_effect=s.Error('volc_e2b_request_unconfirmed')):
            with self.assertRaises(s.Error) as exc:target.build_status('tpl-test','build-test')
            self.assertTrue(exc.exception.ambiguous)
class Reply:
    status=202
    def read(self,_):return b''
class Connection:
    calls=[]
    def __init__(self,host,timeout,context):self.calls.append(('connect',host,timeout,context.check_hostname,context.verify_mode))
    def request(self,*args,**kw):self.calls.append(('request',args,kw))
    def getresponse(self):return Reply()
    def close(self):pass
class E2BTests(unittest.TestCase):
    def test_202_empty_body_trigger_is_success_and_tls_is_verified(self):
        Connection.calls=[]
        with patch('volc_target.http.client.HTTPSConnection',Connection):
            e=v.E2B({'volc_api_key':'private-test'})
            self.assertEqual(e.call('POST','/v2/templates/tpl-test/builds/bid',{'steps':[],'force':False,'fromImage':'image'}),{})
        self.assertEqual(Connection.calls[0][1],v.API_HOST);self.assertTrue(Connection.calls[0][3])
        self.assertEqual(Connection.calls[1][2]['headers']['X-API-Key'],'private-test')
    def test_invalid_paths_and_endpoint_rejected_before_network(self):
        with self.assertRaises(s.Error):v.E2B({'volc_api_url':'https://evil','volc_api_key':'x'})
        e=v.E2B({'volc_api_key':'x'})
        for method,path in [('POST','/v2/sandboxes'),('DELETE','/templates/tpl-test'),('GET','/templates?key=evil')]:
            with self.assertRaises(s.Error):e.call(method,path)
if __name__=='__main__':unittest.main()

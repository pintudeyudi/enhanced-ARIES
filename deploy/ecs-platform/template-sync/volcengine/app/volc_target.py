"""Reviewed CR publication -> veFaaS precache -> E2B template build adapter.

No sandbox is created. All credentials stay server-side. Mutating stages are
called only from Worker.execute after a durable checkpoint supplied by Worker.
"""
import base64
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
import time
import uuid
from sync_worker import Error,Registry,SOURCE_REPO,DIGEST,encoded,sha,ident

API='https://api.vefaas-e2b.sandbox-cn-beijing.volcapig.com'
API_HOST='api.vefaas-e2b.sandbox-cn-beijing.volcapig.com'
CR_HOST='cr.cn-beijing.volcengineapi.com'
FAAS_HOST='vefaas.cn-beijing.volcengineapi.com'
REGION='cn-beijing'
REGISTRY='sbtest'
REGISTRY_HOST='sbtest-cn-beijing.cr.volces.com'
NAMESPACE='sbtest'
REPOSITORY='aries-jiuwenswarm'
TARGET_REPO=REGISTRY_HOST+'/'+NAMESPACE+'/'+REPOSITORY

class Native:
    """SDK signing with explicit endpoints, bounded calls and no SDK retries."""
    ACTIONS={
        'list_registries':('cr','ListRegistriesRequest'),
        'list_repositories':('cr','ListRepositoriesRequest'),
        'list_domains':('cr','ListDomainsRequest'),
        'list_tags':('cr','ListTagsRequest'),
        'get_authorization_token':('cr','GetAuthorizationTokenRequest'),
        'precache_sandbox_images':('vefaas','PrecacheSandboxImagesRequest'),
        'get_sandbox_image_precache_ticket':('vefaas','GetSandboxImagePrecacheTicketRequest')}
    def __init__(self,c):
        self.c=c;self.clients={};self.modules={}
    def call(self,action,**body):
        if action not in self.ACTIONS:raise Error('native_action_forbidden',400)
        service,model=self.ACTIONS[action]
        if service not in self.clients:
            import importlib
            from importlib.metadata import version
            import volcenginesdkcore as core
            for package in ('volcenginesdk-core','volcenginesdk-'+service):
                try:installed=version(package)
                except Exception:installed='unknown'
                if installed!='5.0.59':raise Error('native_sdk_version_unverified',503)
            module=importlib.import_module('volcenginesdk'+service)
            cfg=core.Configuration()
            ak=self.c.get('native_access_key');sk=self.c.get('native_secret_key')
            if not isinstance(ak,str) or not ak or not isinstance(sk,str) or not sk:raise Error('volc_credentials_unavailable',503)
            cfg.ak,cfg.sk=ak,sk;cfg.session_token=self.c.get('native_session_token') or ''
            cfg.region=REGION;cfg.scheme='https';cfg.host=CR_HOST if service=='cr' else FAAS_HOST
            cfg.verify_ssl=True;cfg.auto_retry=False;cfg.num_max_retries=0
            cfg.connect_timeout,cfg.read_timeout=10,30;cfg.debug=False;cfg.log_level=100
            self.modules[service]=module
            self.clients[service]=getattr(module,'CRApi' if service=='cr' else 'VEFAASApi')(core.ApiClient(cfg))
        module=self.modules[service]
        # Convert only known generated filter models; no arbitrary SDK methods.
        if 'filter' in body:
            filter_models={'list_registries':'FilterForListRegistriesInput','list_repositories':'FilterForListRepositoriesInput','list_tags':'FilterForListTagsInput'}
            body={**body,'filter':getattr(module,filter_models[action])(**body['filter'])}
        mutation=action=='precache_sandbox_images'
        try:
            reply=getattr(self.clients[service],action)(getattr(module,model)(**body),_request_timeout=30).to_dict()
            if not isinstance(reply,dict):raise Error('volc_native_response_invalid',ambiguous=mutation)
            return reply
        except Error:raise
        except Exception as exc:
            details={'upstream_action':action};status=getattr(exc,'status',None)
            try:
                meta=json.loads(getattr(exc,'body','{}')).get('ResponseMetadata',{})
                code=(meta.get('Error') or {}).get('Code')
                if isinstance(code,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,127}',code):details['upstream_code']=code
                request_id=meta.get('RequestId')
                if isinstance(request_id,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',request_id):details['upstream_request_id']=request_id
            except Exception:pass
            definite=status in (400,401,403,404,409,422,429)
            raise Error('volc_native_request_rejected' if definite else 'volc_native_request_unconfirmed',
                        ambiguous=mutation and not definite,details=details) from None

class E2B:
    def __init__(self,c):
        if c.get('volc_api_url',API)!=API:raise Error('volc_endpoint_required',500)
        self.c=c
    def call(self,method,path,body=None):
        read=method=='GET' and (path=='/templates' or re.fullmatch(r'/templates/[A-Za-z0-9_-]+(?:/builds/[A-Za-z0-9_-]+(?:/status(?:\?logsOffset=0&limit=100)?)?)?',path))
        write=method=='POST' and (path=='/v3/templates' or re.fullmatch(r'/v2/templates/[A-Za-z0-9_-]+/builds/[A-Za-z0-9_-]+',path))
        if not read and not write:raise Error('volc_e2b_path_forbidden',400)
        key=self.c.get('volc_api_key')
        if not isinstance(key,str) or not key:raise Error('volc_e2b_credentials_unavailable',503)
        conn=http.client.HTTPSConnection(API_HOST,timeout=30,context=ssl.create_default_context())
        try:
            conn.request(method,path,body=encoded(body) if body is not None else None,
                         headers={'X-API-Key':key,'Accept':'application/json','Content-Type':'application/json','Host':API_HOST})
            r=conn.getresponse();raw=r.read((4<<20)+1)
            if r.status not in (200,201,202,204):
                raise Error('volc_e2b_request_rejected' if 400<=r.status<500 else 'volc_e2b_request_unconfirmed',
                            ambiguous=write and not 400<=r.status<500,details={'http_status':r.status})
            if len(raw)>4<<20:raise Error('volc_e2b_response_invalid',ambiguous=write)
            if not raw and (r.status==204 or write and path.startswith('/v2/templates/') and r.status==202):return {}
            reply=json.loads(raw)
            if not isinstance(reply,(dict,list)):raise ValueError()
            return reply
        except Error:raise
        except Exception:raise Error('volc_e2b_request_unconfirmed',ambiguous=write) from None
        finally:conn.close()

class Target:
    def __init__(self,config,native=None,e2b=None,registry=None,sleep=time.sleep,clock=time.monotonic):
        self.c=config;self.native=native or Native(config);self.e2b=e2b or E2B(config)
        self.registry=registry or Registry(config);self.sleep,self.clock=sleep,clock
        if config.get('target_repository',TARGET_REPO)!=TARGET_REPO:raise Error('target_repository_not_approved',500)
    def configuration(self):
        return {'provider':'volcengine','mode':'cr_copy_precache_e2b_build','region':REGION,
                'target_repository':TARGET_REPO,'api_url':API,'native_version':'2024-06-06',
                'cr_version':'2022-05-12','recipe':'from_image_empty_steps','image_address':'unique_tag_digest_verified'}
    def destination(self,source,image):
        suffix=sha(encoded({'source':source,'image':image,'target':self.configuration()}))[:24]
        return TARGET_REPO+':gray-sync-'+suffix,'aries-gray-'+suffix
    @staticmethod
    def rows(reply,maximum=100):
        rows=reply.get('items');count=reply.get('total_count')
        if not isinstance(rows,list) or type(count) is not int or not 0<=count<=maximum or len(rows)!=count:
            raise Error('target_registry_inventory_unconfirmed',409)
        if any(not isinstance(x,dict) for x in rows):raise Error('target_registry_inventory_unconfirmed',409)
        return rows
    def preflight(self):
        rows=self.rows(self.native.call('list_registries',page_number=1,page_size=100,filter={'names':[REGISTRY]}))
        if len(rows)!=1 or rows[0].get('name')!=REGISTRY:raise Error('target_registry_not_found',409)
        status=rows[0].get('status') or {}
        if status.get('phase')!='Running':
            reason='target_registry_stopped_balance' if status.get('phase')=='Stopped' and 'Balance' in (status.get('conditions') or []) else 'target_registry_not_running'
            raise Error(reason,409)
        rows=self.rows(self.native.call('list_repositories',registry=REGISTRY,page_number=1,page_size=100,
                                       filter={'namespaces':[NAMESPACE],'names':[REPOSITORY]}))
        if len(rows)!=1 or (rows[0].get('namespace'),rows[0].get('name'),rows[0].get('access_level'))!=(NAMESPACE,REPOSITORY,'Private'):
            raise Error('target_repository_private_unconfirmed',409)
        domains=self.rows(self.native.call('list_domains',registry=REGISTRY,page_number=1,page_size=100))
        if not any(row.get('domain')==REGISTRY_HOST for row in domains):raise Error('target_registry_domain_unconfirmed',409)
    def tags(self,image):
        if not re.fullmatch(re.escape(TARGET_REPO)+r':gray-sync-[a-f0-9]{24}',image):raise Error('target_reference_invalid',400)
        tag=image.rsplit(':',1)[1]
        return self.rows(self.native.call('list_tags',registry=REGISTRY,namespace=NAMESPACE,repository=REPOSITORY,
                                         filter={'names':[tag],'types':['Image']},page_number=1,page_size=100))
    def absent(self,image):
        if self.tags(image):raise Error('target_tag_already_exists',409)
    def template_absent(self,name):
        rows=self.e2b.call('GET','/templates')
        if not isinstance(rows,list) or len(rows)>1000:raise Error('target_template_inventory_unconfirmed',409)
        for row in rows:
            if not isinstance(row,dict):raise Error('target_template_inventory_unconfirmed',409)
            names=[]
            for field in ('names','aliases','tags'):
                values=row.get(field) or []
                if not isinstance(values,list):raise Error('target_template_inventory_unconfirmed',409)
                names.extend(values)
            if name in names:raise Error('target_template_name_already_exists',409)
    def preview(self,source,image):
        dest,name=self.destination(source,image);reasons=[]
        try:self.preflight();self.absent(dest);self.template_absent(name)
        except Error as exc:reasons.append(exc.code)
        if not isinstance(self.c.get('volc_api_key'),str) or not self.c.get('volc_api_key'):reasons.append('volc_e2b_credentials_unavailable')
        return {'supported':not reasons,'reasons':reasons,'target_image':dest,'target_name':name,
                'mode':'cr_copy_precache_e2b_build',
                'warnings':['目标使用唯一镜像标签，复制、预热与构建前后校验同一 amd64 manifest 摘要',
                            '源 readyCmd 不迁移，采用历史已成功的火山 from_image 默认就绪流程',
                            '模板就绪不等于已运行验证；未创建测试沙箱']}
    @contextmanager
    def target_auth(self):
        response=self.native.call('get_authorization_token',registry=REGISTRY,expires_at=int(time.time())+7200)
        username,token=response.get('username'),response.get('token')
        if not isinstance(username,str) or not username or not isinstance(token,str) or not token:raise Error('target_registry_credentials_unavailable',503)
        with tempfile.TemporaryDirectory(prefix='aries-volc-registry-') as folder:
            os.chmod(folder,0o700);path=Path(folder)/'auth.json'
            data={'auths':{REGISTRY_HOST:{'auth':base64.b64encode((username+':'+token).encode()).decode()}}}
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as out:out.write(encoded(data))
            try:yield str(path)
            finally:path.unlink(missing_ok=True)
    def verify_image(self,image,digest,config_digest,auth):
        try:
            self.tags(image)  # Same explicit registry scope as read-only preflight.
            raw=self.registry.run(['inspect','--authfile',auth,'--raw','docker://'+image])
        except Error as exc:
            raise Error(exc.code,exc.status,ambiguous=True,details=exc.details) from None
        if 'sha256:'+sha(raw)!=digest:raise Error('target_digest_mismatch',409)
        try:manifest=json.loads(raw)
        except Exception:raise Error('target_manifest_invalid',409) from None
        if manifest.get('config',{}).get('digest')!=config_digest or 'manifests' in manifest:raise Error('target_config_digest_mismatch',409)
    def precache_status(self,ticket):
        try:row=self.native.call('get_sandbox_image_precache_ticket',ticket_id=ticket)
        except Error as exc:raise Error(exc.code,exc.status,ambiguous=True,details=exc.details) from None
        if row.get('ticket_id') not in (None,ticket):raise Error('precache_identity_mismatch',409,ambiguous=True)
        status=row.get('status')
        if not isinstance(status,str):raise Error('precache_state_unconfirmed',ambiguous=True)
        return status.lower()
    def build_status(self,tid,bid):
        try:row=self.e2b.call('GET','/templates/'+ident(tid)+'/builds/'+ident(bid)+'/status?logsOffset=0&limit=100')
        except Error as exc:raise Error(exc.code,exc.status,ambiguous=True,details=exc.details) from None
        if not isinstance(row,dict) or (row.get('templateID'),row.get('buildID'))!=(tid,bid):
            raise Error('target_build_identity_mismatch',ambiguous=True)
        status=row.get('status')
        if status not in ('building','waiting','ready','error'):raise Error('target_build_state_unconfirmed',ambiguous=True)
        return status
    def validate_template(self,tid,bid,plan):
        try:row=self.e2b.call('GET','/templates/'+ident(tid))
        except Error as exc:raise Error(exc.code,exc.status,ambiguous=True,details=exc.details) from None
        source=plan['source']
        if not isinstance(row,dict) or row.get('templateID')!=tid:raise Error('target_template_identity_mismatch',ambiguous=True)
        if row.get('buildStatus')!='ready' or row.get('buildID')!=bid or row.get('activeBuildID')!=bid:
            raise Error('target_template_build_unconfirmed',ambiguous=True)
        names=row.get('names') or [];aliases=row.get('aliases') or []
        if not isinstance(names,list) or not isinstance(aliases,list) or plan['target_name'] not in names+aliases:
            raise Error('target_template_name_mismatch',ambiguous=True)
        if type(row.get('cpuCount')) is not int or type(row.get('memoryMB')) is not int or (row.get('cpuCount'),row.get('memoryMB'))!=(source['cpu_count'],source['memory_mb']):
            raise Error('target_template_resources_mismatch',ambiguous=True)
        # Existing responses do not echo fromImage. Identity/resources may be
        # verified, but the image binding remains submitted-request evidence.
        try:function_id=ident(row.get('functionID'))
        except Error:raise Error('target_function_id_unconfirmed',ambiguous=True) from None
        return {'template_id':tid,'build_id':bid,'function_id':function_id,
                'build_status':'ready','target_identity_verified':True,
                'verification_notes':['源与目标 CR 的 amd64 manifest/config 摘要一致',
                    '唯一标签在预热和构建前后校验；fromImage 是已发送请求证据，平台未回显该字段',
                    '源 readyCmd 不迁移，采用火山 from_image 默认就绪流程',
                    '模板 ID、build ID、名称和 CPU/内存已回读；未创建沙箱进行运行验证']}
    def execute(self,plan,request_id,checkpoint):
        source=plan['source'];image={k:plan[k] for k in ('source_manifest_digest','platform_digest','config_digest','platform')}
        dest,name=self.destination(source,image)
        if (plan['target_image'],plan['target_name'])!=(dest,name):raise Error('target_plan_identity_mismatch',409)
        self.preflight();self.absent(dest);self.template_absent(name)
        with self.target_auth() as auth:
            checkpoint(state='importing',stage='copy_image',external_mutation_attempted=True)
            try:
                self.registry.run(['copy','--preserve-digests','--src-authfile',self.registry.auth(),'--dest-authfile',auth,
                                   'docker://'+SOURCE_REPO+'@'+plan['platform_digest'],'docker://'+dest],timeout=1800)
            except Error as exc:raise Error(exc.code,exc.status,ambiguous=True) from None
            self.verify_image(dest,plan['platform_digest'],plan['config_digest'],auth)
            checkpoint(image_digest_verified=True,image_import_status='copied_exact_digest')
            checkpoint(state='importing',stage='precache_image',external_mutation_attempted=True)
            reply=self.native.call('precache_sandbox_images',image_urls=[dest],client_token=str(uuid.uuid5(uuid.NAMESPACE_URL,'aries-volc-sync:'+request_id)))
            try:ticket=ident(reply.get('ticket_id'))
            except (Error,AttributeError):raise Error('precache_ticket_unconfirmed',ambiguous=True) from None
            checkpoint(image_import_ticket_id=ticket,image_import_status='precache_submitted')
            deadline=self.clock()+1800
            while True:
                status=self.precache_status(ticket);checkpoint(image_import_status=status)
                if status=='success':break
                if status in ('failed','canceled','cancelled'):raise Error('target_precache_failed',409)
                if self.clock()>=deadline:raise Error('target_precache_timeout',ambiguous=True)
                self.sleep(10)
            self.verify_image(dest,plan['platform_digest'],plan['config_digest'],auth)
            checkpoint(image_imported=True,image_import_status='success')
            self.template_absent(name)
            checkpoint(state='creating',stage='register_template',external_mutation_attempted=True)
            registered=self.e2b.call('POST','/v3/templates',{'name':name,'cpuCount':source['cpu_count'],'memoryMB':source['memory_mb']})
            try:tid,bid=ident(registered.get('templateID')),ident(registered.get('buildID'))
            except (Error,AttributeError):raise Error('target_template_id_unconfirmed',ambiguous=True) from None
            checkpoint(template_id=tid,build_id=bid,build_status='registered')
            checkpoint(state='creating',stage='trigger_build',external_mutation_attempted=True)
            self.e2b.call('POST','/v2/templates/'+tid+'/builds/'+bid,{'steps':[],'force':False,'fromImage':dest})
            checkpoint(build_status='submitted')
            deadline=self.clock()+1800
            while True:
                status=self.build_status(tid,bid);checkpoint(build_status=status)
                if status=='ready':break
                if status=='error':raise Error('target_template_build_failed',409)
                if self.clock()>=deadline:raise Error('target_template_build_timeout',ambiguous=True)
                self.sleep(3)
            checkpoint(state='verifying')
            result=self.validate_template(tid,bid,plan)
            self.verify_image(dest,plan['platform_digest'],plan['config_digest'],auth)
            return {'state':'ready','image_imported':True,'image_digest_verified':True,**result}
    def refresh(self,job,plan):
        # Recovery only reads; it never resumes copy, precache, registration or
        # build dispatch. An unknown registration with no ID needs reconciliation.
        tid,bid=job.get('template_id'),job.get('build_id')
        if not tid or not bid:
            if job.get('image_import_ticket_id'):
                status=self.precache_status(job['image_import_ticket_id'])
                if status in ('failed','canceled','cancelled'):
                    return {'state':'failed','image_import_status':status,'image_imported':False,
                            'error_code':'target_precache_failed'}
                return {'state':'unknown','image_import_status':status,
                        'image_imported':status=='success','error_code':'sync_reconciliation_required'}
            return {}
        status=self.build_status(tid,bid)
        if status=='error':return {'state':'failed','build_status':status,'error_code':'target_template_build_failed'}
        if status!='ready':return {'state':'creating','build_status':status,'error_code':None}
        result=self.validate_template(tid,bid,plan)
        rows=self.tags(plan['target_image']);tag=plan['target_image'].rsplit(':',1)[1]
        if len(rows)!=1 or rows[0].get('name')!=tag or rows[0].get('digest')!=plan['platform_digest']:
            raise Error('target_digest_unconfirmed',ambiguous=True)
        # No token issuance is needed for polling; CR readback confirms digest.
        return {'state':'ready','image_imported':job.get('image_imported') is True,
                'image_digest_verified':True,**result}

#!/usr/bin/env python3
"""Huawei gray to Volcengine sync coordinator.

Only Gray GETs and registry inspection are built in. Target creation is provided
by a separately reviewed adapter; absent that adapter all submissions are disabled.
No sandbox creation, deletion, registry copy or vendor endpoint guessing occurs here.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

GRAY_API='https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
GRAY_HOST='agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
GATEWAY='34097c21-1f1f-4653-9e7c-cc8ae1bc98a7'
SOURCE_REPO='swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm'
TARGET_PROVIDER='volcengine'
REGION='cn-beijing'
ID=re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
DIGEST=re.compile(r'sha256:[a-f0-9]{64}\Z')
HEALTH="import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:49983/health',timeout=3); assert r.status==204"
KNOWN_READY='python3 -I -c '+shlex.quote(HEALTH)
FINAL={'ready','failed','unknown'}

class Error(Exception):
    def __init__(self,code,status=502,ambiguous=False,details=None):
        self.code,self.status,self.ambiguous=code,status,ambiguous
        self.details=details or {}
        super().__init__(code)

def utc():return dt.datetime.now(dt.timezone.utc).isoformat()
def encoded(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
def sha(value):return hashlib.sha256(value).hexdigest()
def ident(value):
    if not isinstance(value,str) or not ID.fullmatch(value):raise Error('invalid_identifier',400)
    return value
def rid(value):
    ident(value)
    if len(value)<8:raise Error('invalid_request_id',400)
    return value
def private(path):
    p=Path(path)
    if not p.is_absolute() or p.is_symlink() or not p.is_file() or p.stat().st_mode&0o077:raise Error('private_file_required',503)
    return p
def atomic(path,data):
    temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,'wb') as f:f.write(encoded(data));f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
        fd=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:temp.unlink(missing_ok=True)
def service_lease(state):
    root=Path(state).absolute()
    if root.is_symlink():raise Error('invalid_state_directory',500)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(root/'service.lock',os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        os.close(fd);raise Error('sync_service_already_running',409) from None
    return fd

def safe_text(value,limit=160):
    if not isinstance(value,str) or len(value)>limit or any(ord(c)<32 for c in value):return ''
    return value

class Cloud:
    def __init__(self,config):
        self.c=config
        if config.get('gray_api_url')!=GRAY_API or config.get('gray_gateway_id')!=GATEWAY:raise Error('gray_endpoint_required',500)
    def gray(self,path):
        if not re.fullmatch(r'/(?:v2/templates|templates/[A-Za-z0-9_-]+(?:/builds/[A-Za-z0-9_-]+)?)',path):raise Error('gray_path_forbidden',400)
        key=self.c.get('gray_api_key')
        if not isinstance(key,str) or not key:raise Error('gray_credentials_unavailable',503)
        conn=http.client.HTTPSConnection(GRAY_HOST,timeout=15,context=ssl.create_default_context())
        try:
            conn.request('GET',path,headers={'X-API-Key':key,'Accept':'application/json','Host':GRAY_HOST})
            response=conn.getresponse();raw=response.read((4<<20)+1)
            if response.status!=200 or len(raw)>4<<20:raise Error('gray_read_failed')
            return json.loads(raw)
        except Error:raise
        except Exception:raise Error('gray_read_failed') from None
        finally:conn.close()
class Registry:
    def __init__(self,config):self.c=config
    def run(self,args,timeout=90,missing_ok=False):
        binary=self.c.get('skopeo_path','/usr/bin/skopeo')
        if not isinstance(binary,str) or not Path(binary).is_absolute():raise Error('skopeo_path_invalid',503)
        try:
            p=subprocess.run([binary]+args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                             timeout=timeout,env={'PATH':'/usr/local/bin:/usr/bin:/bin','LANG':'C.UTF-8'},check=False)
        except subprocess.TimeoutExpired:raise Error('registry_operation_timeout',ambiguous=True) from None
        except Exception:raise Error('registry_operation_failed') from None
        if p.returncode:
            # Only an explicit manifest-not-found is absence; auth/TLS/network
            # failures cannot authorize a write into an existing repository.
            message=p.stderr.lower()
            if missing_ok and (b'manifest unknown' in message or b'manifest_unknown' in message):return None
            # Categorize locally; raw stderr may include registry URLs or
            # authentication material and must never reach the HTTP response.
            if any(v in message for v in (b'unauthorized',b'authentication required',b'denied: requested access')):raise Error('registry_authentication_failed')
            if any(v in message for v in (b'x509:',b'certificate signed by unknown authority',b'tls handshake')):raise Error('registry_tls_failed')
            if any(v in message for v in (b'no such host',b'connection refused',b'connection reset',b'i/o timeout',b'network is unreachable')):raise Error('registry_network_failed')
            if b'no space left on device' in message:raise Error('registry_storage_unavailable')
            raise Error('registry_operation_failed')
        if len(p.stdout)>8<<20:raise Error('registry_response_too_large')
        return p.stdout
    def auth(self):
        path=self.c.get('source_authfile')
        code='source_registry_credentials_unavailable'
        if not isinstance(path,str) or not path:raise Error(code,503)
        try:return str(private(path))
        except (Error,OSError):raise Error(code,503) from None
    def raw(self,reference):
        if not re.fullmatch(re.escape(SOURCE_REPO)+r'@sha256:[a-f0-9]{64}',reference):
            raise Error('registry_reference_forbidden',400)
        return self.run(['inspect','--authfile',self.auth(),'--raw','docker://'+reference])
    def inspect(self,image):
        repository,image_digest=parse_image(image);raw=self.raw(repository+'@'+image_digest)
        if 'sha256:'+sha(raw)!=image_digest:raise Error('source_digest_mismatch',409)
        manifest=json.loads(raw);platform_digest=image_digest
        if 'manifests' in manifest:
            candidates=[m for m in manifest['manifests'] if m.get('platform',{}).get('os')=='linux' and m.get('platform',{}).get('architecture')=='amd64']
            if len(candidates)!=1 or not DIGEST.fullmatch(candidates[0].get('digest','')):raise Error('source_amd64_manifest_unconfirmed',409)
            platform_digest=candidates[0]['digest'];raw=self.raw(repository+'@'+platform_digest)
            if 'sha256:'+sha(raw)!=platform_digest:raise Error('source_digest_mismatch',409)
            manifest=json.loads(raw)
        if 'manifests' in manifest or not isinstance(manifest.get('layers'),list) or not DIGEST.fullmatch(manifest.get('config',{}).get('digest','')):
            raise Error('source_image_manifest_invalid',409)
        # --config alone decodes OCIConfig and pretty-prints it; that output
        # cannot be hashed against the manifest. --config --raw writes the
        # exact ConfigBlob bytes. Never strip whitespace or normalize JSON.
        config_raw=self.run(['inspect','--authfile',self.auth(),'--config','--raw','docker://'+repository+'@'+platform_digest])
        if 'sha256:'+sha(config_raw)!=manifest['config']['digest']:
            raise Error('source_config_digest_mismatch',409)
        config=json.loads(config_raw)
        if config.get('os')!='linux' or config.get('architecture')!='amd64':raise Error('source_image_architecture_mismatch',409)
        env=config.get('config',{}).get('Env') or []
        if not isinstance(env,list):raise Error('source_image_config_invalid',409)
        for value in env:
            if not isinstance(value,str) or '=' not in value:raise Error('source_image_config_invalid',409)
            key,val=value.split('=',1)
            # The reviewed Python base image exposes its public signing-key
            # fingerprint. Only this exact key and 40-hex fingerprint are
            # exempt; arbitrary *_KEY variables remain forbidden.
            if key=='GPG_KEY' and re.fullmatch(r'[0-9A-Fa-f]{40}',val):continue
            if val and re.search(r'(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIALS?|AUTH)(?:_|$)',key,re.I):raise Error('source_image_secret_environment',409)
        return {'source_manifest_digest':image_digest,'platform_digest':platform_digest,'config_digest':manifest['config']['digest'],'platform':'linux/amd64'}
def parse_image(value):
    if not isinstance(value,str):raise Error('source_digest_required',409)
    match=re.fullmatch(re.escape(SOURCE_REPO)+r'(?::[A-Za-z0-9_.-]+)?@(sha256:[a-f0-9]{64})',value)
    if not match:raise Error('source_image_not_approved',409)
    return SOURCE_REPO,match[1]

class DisabledTarget:
    """Safe default until the native creation contract has been verified."""
    def configuration(self):return {'provider':TARGET_PROVIDER,'mode':'unconfigured'}
    def preview(self,source,image):
        return {'supported':False,'reasons':['target_native_creation_not_configured'],
                'mode':'unconfigured','warnings':[]}
    def execute(self,plan,request_id,checkpoint):raise Error('target_native_creation_not_configured',503)
    def refresh(self,job,plan):return {}

class Worker:
    def __init__(self,config,state,cloud=None,registry=None,target=None):
        self.c=config;self.cloud=cloud or Cloud(config);self.registry=registry or Registry(config)
        self.target=target or DisabledTarget()
        self.root=Path(state).absolute();self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.journal=self.root/'sync.private.json';self.lock=threading.RLock();self.threads=set();self.active_requests=set()
        if self.root.is_symlink():raise Error('invalid_state_directory',500)
        with self.transaction() as data:
            for job in data['jobs'].values():
                if job['state'] not in FINAL:job.update(state='unknown',error_code='sync_interrupted',updated_at=utc())
    @contextmanager
    def transaction(self):
        with self.lock:
            fd=os.open(self.root/'sync.lock',os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                data=json.loads(private(self.journal).read_text()) if self.journal.exists() else {'schema':1,'plans':{},'jobs':{}}
                if data.get('schema')!=1 or not isinstance(data.get('plans'),dict) or not isinstance(data.get('jobs'),dict):raise Error('invalid_sync_journal',500)
                yield data;atomic(self.journal,data)
            finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    def redact(self,value):
        for key in ('gray_api_key','volc_api_key','native_access_key','native_secret_key','native_session_token'):
            secret=self.c.get(key)
            if isinstance(secret,str) and secret:value=value.replace(secret,'[REDACTED]')
        return value
    def source(self,tid,bid,template=None):
        ident(tid);ident(bid)
        if template is None:template=self.cloud.gray('/templates/'+tid)
        if not isinstance(template,dict) or template.get('templateID')!=tid or template.get('gatewayID')!=GATEWAY:raise Error('gray_template_identity_mismatch',409)
        builds=template.get('builds') or []
        if not isinstance(builds,list):raise Error('gray_build_inventory_invalid')
        ids=[b.get('buildID') for b in builds if isinstance(b,dict)]+[template.get('buildID')]
        if bid not in ids:raise Error('gray_build_not_listed',409)
        build=self.cloud.gray('/templates/'+tid+'/builds/'+bid)
        if not isinstance(build,dict) or (build.get('templateID'),build.get('buildID'))!=(tid,bid):raise Error('gray_build_identity_mismatch',409)
        reasons=[];warnings=[];architecture=template.get('arch');image=build.get('fromImage');ready=build.get('readyCmd');ready_sha=sha(ready.encode() if isinstance(ready,str) else encoded(ready))
        if architecture!='x86_64':reasons.append('arm_or_unknown_architecture_unsupported')
        if build.get('status')!='ready':reasons.append('source_build_not_ready')
        try:parse_image(image)
        except Error as exc:reasons.append(exc.code);image=None
        cpu=build.get('cpuCount');memory=build.get('memoryMB')
        if type(cpu) is not int or not 1<=cpu<=64 or type(memory) is not int or not 512<=memory<=262144 or memory%512:reasons.append('source_resources_unsupported')
        verified=next((r for r in self.c.get('verified_recipes',[]) if isinstance(r,dict) and
                      (r.get('template_id'),r.get('build_id'),r.get('image'))==(tid,bid,image) and
                      r.get('empty_steps_verified') is True and r.get('ready_cmd_sha256')==ready_sha and safe_text(r.get('evidence'),512)),None)
        if 'steps' not in build:
            steps_status='verified_recipe_empty' if verified else 'missing_not_migrated'
        elif build['steps']==[]:steps_status='explicit_empty'
        elif isinstance(build['steps'],list):steps_status='nonempty_not_migrated'
        else:steps_status='invalid_not_migrated'
        # Copy the base image and resource specification, not source build
        # recipes. Missing/untranslated recipe metadata does not need review
        # approval; it remains visible and must never imply full equivalence.
        if steps_status=='missing_not_migrated':warnings.append('源 Build 未返回 steps，构建配方未验证；仅复制基础镜像与 CPU/内存，不保证包含源构建步骤的产物')
        elif steps_status in ('nonempty_not_migrated','invalid_not_migrated'):warnings.append('源 steps 未迁移；目标使用空构建步骤，仅复制基础镜像与 CPU/内存，不保证源构建步骤及其产物等价')
        ready_source_status='missing_not_migrated' if ready in (None,'') else ('known_not_migrated' if ready==KNOWN_READY or verified else 'unverified_not_migrated')
        warnings.append('源 readyCmd 不迁移，目标使用本同步适配器默认启动/就绪流程；源探针与目标探针不声明等价')
        start_status='missing_not_migrated' if 'startCmd' not in build else ('absent' if build['startCmd'] in (None,'') else 'nonempty_not_migrated')
        if start_status=='missing_not_migrated':warnings.append('源 Build 未返回 startCmd；目标使用本同步适配器默认启动流程，源启动配置未验证')
        elif start_status=='nonempty_not_migrated':warnings.append('源 startCmd 未迁移，目标使用本同步适配器默认启动流程；运行兼容性尚未验证')
        names=template.get('names') or template.get('aliases') or []
        name=self.redact(safe_text(names[0]) if isinstance(names,list) and names else tid)
        return {'template_id':tid,'build_id':bid,'name':name,'architecture':architecture if architecture in ('x86_64','arm64') else 'unknown',
                'image':image,'cpu_count':cpu if type(cpu) is int else None,'memory_mb':memory if type(memory) is int else None,
                'sync_scope':'base_image_and_resources','recipe_equivalence_verified':False,
                'steps_status':steps_status,'steps_sha256':sha(encoded({'present':'steps' in build,'value':build.get('steps')})),
                'start_cmd_status':start_status,'start_cmd_sha256':sha(encoded({'present':'startCmd' in build,'value':build.get('startCmd')})),
                'ready_cmd_status':'target_default','source_ready_cmd_status':ready_source_status,'warnings':warnings,
                'ready_cmd_sha256':ready_sha,'build_status':build.get('status') if build.get('status') in ('ready','error','building','waiting') else 'unknown',
                'supported':not reasons,'reasons':reasons,'catalog_source':GRAY_API}
    def catalog(self):
        listing=self.cloud.gray('/v2/templates')
        if not isinstance(listing,list) or len(listing)>128:raise Error('gray_catalog_invalid')
        ids=[]
        for row in listing:
            if not isinstance(row,dict):raise Error('gray_catalog_invalid')
            tid=ident(row.get('templateID'))
            if tid in ids:raise Error('gray_catalog_duplicate')
            ids.append(tid)
        def load(tid):
            try:
                template=self.cloud.gray('/templates/'+tid)
                if not isinstance(template,dict) or template.get('templateID')!=tid or template.get('gatewayID')!=GATEWAY:raise Error('gray_template_identity_mismatch')
                builds=template.get('builds') or [];bids=[]
                if not isinstance(builds,list):raise Error('gray_build_inventory_invalid')
                for bid in [template.get('buildID')]+[r.get('buildID') for r in builds if isinstance(r,dict)]:
                    if bid and bid not in bids:bids.append(ident(bid))
                if len(bids)>16:raise Error('gray_build_inventory_limit')
                return [self.source(tid,bid,template) for bid in bids]
            except Error as exc:return [{'template_id':tid,'build_id':None,'name':tid,'supported':False,'reasons':[exc.code]}]
        with ThreadPoolExecutor(max_workers=4) as pool:rows=[row for group in pool.map(load,ids) for row in group]
        return {'templates':rows,'source':GRAY_API,'target_provider':TARGET_PROVIDER,'checked_at':utc()}
    def configuration_sha(self):
        # The adapter returns public semantic settings only, never credentials.
        return sha(encoded({'target':self.target.configuration(),'source_repository':SOURCE_REPO,
                            'verified_recipes':self.c.get('verified_recipes',[]),
                            'enable_submissions':self.c.get('enable_submissions') is True}))
    def preview(self,tid,bid):
        source=self.source(tid,bid);reasons=list(source['reasons']);image={};target={}
        if not reasons:
            try:image=self.registry.inspect(source['image'])
            except Error as exc:reasons.append(exc.code)
        if image:
            try:
                target=self.target.preview(source,image)
                if not isinstance(target,dict) or type(target.get('supported')) is not bool or not isinstance(target.get('reasons'),list):
                    raise Error('target_preview_invalid')
                if target['supported'] is not True:reasons.extend(target['reasons'] or ['target_not_ready'])
            except Error as exc:reasons.append(exc.code)
        if self.c.get('enable_submissions') is not True:reasons.append('sync_submission_disabled')
        configuration_sha=self.configuration_sha()
        identity={'source':source,'image':image,'configuration_sha256':configuration_sha}
        plan_id=sha(encoded(identity))
        # The source remains a digest reference; an imported image is not
        # described as a copied registry object unless the adapter proves that.
        plan={'plan_id':plan_id,'source':source,**image,'target_provider':TARGET_PROVIDER,
              'target_image':target.get('target_image',source.get('image')),
              'target_name':target.get('target_name','aries-gray-'+plan_id[:24]),
              'target_mode':target.get('mode','unconfigured'),
              'steps_status':source['steps_status'],'ready_cmd_status':source['ready_cmd_status'],
              'configuration_sha256':configuration_sha,'supported':not reasons,
              'reasons':list(dict.fromkeys(reasons)),'created_at':utc(),
              'warnings':source['warnings']+['仅同步基础镜像与 CPU/内存，运行验证单独记录，不声明完整配方已复制',
                          '内核、NUMA、绑核、缓存、磁盘和网络策略不声明跨云等价']+target.get('warnings',[])}
        with self.transaction() as data:
            if len(data['plans'])>=1000 and plan_id not in data['plans']:raise Error('sync_plan_limit',409)
            data['plans'][plan_id]=plan
        return plan
    def create(self,request_id,plan_id):
        rid(request_id)
        if not isinstance(plan_id,str) or not re.fullmatch('[a-f0-9]{64}',plan_id):raise Error('invalid_plan_id',400)
        with self.transaction() as data:
            old=data['jobs'].get(request_id)
            if old:
                if old['plan_id']!=plan_id:raise Error('request_id_conflict',409)
                return dict(old)
            plan=data['plans'].get(plan_id)
            if not plan:raise Error('sync_plan_not_found',404)
            if not plan['supported'] or self.c.get('enable_submissions') is not True:raise Error('sync_plan_blocked',409)
            # Historical unknown/failed outcomes remain recorded, but cannot
            # lock new explicit requests. Only real work holds this gate.
            # The adapter rechecks deterministic target names/tags before any
            # mutation, so an existing target is a concrete conflict.
            if self.active_requests or any(j['state'] not in FINAL for j in data['jobs'].values()):raise Error('sync_worker_busy',409)
            if len(data['jobs'])>=1000:raise Error('sync_job_limit',409)
            job={'request_id':request_id,'id':request_id,'plan_id':plan_id,'source':plan['source'],
                 'target_image':plan['target_image'],'target_name':plan['target_name'],
                 'target_provider':TARGET_PROVIDER,'target_mode':plan['target_mode'],
                 'platform_digest':plan['platform_digest'],'state':'queued','template_id':None,'build_id':None,
                 'created_at':utc(),'updated_at':utc(),'error_code':None,
                 'external_mutation_attempted':False,'mutation_events':[],
                 'image_imported':False,'image_digest_verified':False,'target_identity_verified':False,
                 'runtime_verified':False}
            data['jobs'][request_id]=job
        thread=threading.Thread(target=self.execute,args=(request_id,),daemon=True)
        with self.lock:self.threads.add(thread);self.active_requests.add(request_id)
        try:thread.start()
        except Exception:
            with self.lock:self.threads.discard(thread);self.active_requests.discard(request_id)
            self.update(request_id,state='failed',error_code='sync_worker_start_failed')
        return self.get(request_id,False)
    def update(self,request_id,**fields):
        with self.transaction() as data:
            data['jobs'][request_id].update(fields,updated_at=utc())
            return dict(data['jobs'][request_id])
    def checkpoint(self,request_id,**fields):
        """Adapter calls BEFORE each external mutation, and after known replies.

        Append-only mutation entries make an interrupted/ambiguous operation
        visible. Never put credentials or upstream free-form errors in fields.
        """
        allowed={'state','stage','external_mutation_attempted','template_id','build_id','build_status','function_id',
                 'image_import_ticket_id','image_imported','image_digest_verified',
                 'target_identity_verified','target_status','image_import_status',
                 'target_image','error_code','error_details','verification_notes'}
        if set(fields)-allowed:raise Error('adapter_checkpoint_invalid',500)
        if fields.get('state') not in (None,'importing','creating','verifying','unknown','failed'):
            raise Error('adapter_checkpoint_invalid',500)
        if fields.get('external_mutation_attempted') not in (None,True):raise Error('adapter_checkpoint_invalid',500)
        with self.transaction() as data:
            job=data['jobs'][request_id]
            if fields.get('external_mutation_attempted'):
                stage=fields.get('stage')
                if not isinstance(stage,str) or not re.fullmatch('[a-z_]{1,64}',stage):raise Error('adapter_stage_invalid',500)
                if any(e['stage']==stage for e in job['mutation_events']):raise Error('mutation_stage_already_attempted',409)
                job['mutation_events'].append({'stage':stage,'attempted_at':utc()})
            job.update(fields,updated_at=utc())
            return dict(job)
    def apply_target_result(self,request_id,result,expected_updated_at=None):
        allowed={'state','template_id','build_id','build_status','function_id','image_import_ticket_id','image_imported',
                 'image_digest_verified','target_identity_verified','target_status',
                 'image_import_status','target_image','error_code','error_details','verification_notes'}
        if not isinstance(result,dict) or set(result)-allowed or result.get('state') not in FINAL|{'importing','creating','verifying'}:
            raise Error('target_result_invalid',ambiguous=True)
        with self.transaction() as data:
            job=data['jobs'][request_id]
            # A slow readback must not overwrite a newer mutation receipt or a
            # completed job. The adapter never runs under the journal lock.
            if expected_updated_at is not None and job['updated_at']!=expected_updated_at:return dict(job)
            merged={**job,**result}
            if result['state']=='ready':
                try:ident(merged.get('template_id'))
                except Error:raise Error('target_template_id_unconfirmed',ambiguous=True) from None
                if merged.get('target_identity_verified') is not True or merged.get('image_imported') is not True:
                    raise Error('target_verification_incomplete',ambiguous=True)
            job.update(result,updated_at=utc())
            return dict(job)
    def execute(self,request_id):
        try:
            with self.transaction() as data:
                job=data['jobs'][request_id]
                if job['state']!='queued' or job['external_mutation_attempted']:return
                job.update(state='validating',updated_at=utc());plan=dict(data['plans'][job['plan_id']])
            if self.c.get('enable_submissions') is not True:raise Error('sync_submission_disabled',409)
            if plan['configuration_sha256']!=self.configuration_sha():raise Error('configuration_changed_since_preview',409)
            if self.source(plan['source']['template_id'],plan['source']['build_id'])!=plan['source']:
                raise Error('source_changed_since_preview',409)
            actual=self.registry.inspect(plan['source']['image'])
            if any(actual.get(k)!=plan.get(k) for k in ('source_manifest_digest','platform_digest','config_digest')):
                raise Error('source_changed_since_preview',409)
            check=self.target.preview(plan['source'],actual)
            if not isinstance(check,dict) or check.get('supported') is not True:
                # Preserve actionable conflicts rather than hiding them behind
                # a generic gate (no existing image/template is overwritten).
                reasons=check.get('reasons',[]) if isinstance(check,dict) else []
                conflict=next((r for r in reasons if r in ('target_tag_already_exists','target_template_name_already_exists')),None)
                raise Error(conflict or 'target_preflight_blocked',409)
            result=self.target.execute(plan,request_id,lambda **fields:self.checkpoint(request_id,**fields))
            self.apply_target_result(request_id,result)
        except Exception as exc:
            try:
                job=self.get(request_id,False)
                uncertain=job['external_mutation_attempted'] and (not isinstance(exc,Error) or exc.ambiguous)
                self.update(request_id,state='unknown' if uncertain else 'failed',
                            error_code=exc.code if isinstance(exc,Error) else 'sync_operation_failed',
                            failed_stage=job['state'],error_details=exc.details if isinstance(exc,Error) else {})
            except Exception:pass
        finally:
            with self.lock:self.threads.discard(threading.current_thread());self.active_requests.discard(request_id)
    def get(self,request_id,refresh=True):
        rid(request_id)
        with self.transaction() as data:
            if request_id not in data['jobs']:raise Error('sync_job_not_found',404)
            job=dict(data['jobs'][request_id]);plan=dict(data['plans'][job['plan_id']])
        with self.lock:active=request_id in self.active_requests
        if not refresh or active or job['state'] in ('queued','validating','failed','ready'):return job
        # A refresh never dispatches a cloud mutation, including for unknown jobs.
        try:
            result=self.target.refresh(dict(job),dict(plan))
            return self.apply_target_result(request_id,result,job['updated_at']) if result else job
        except Error as exc:
            return self.apply_target_result(request_id,{'state':'unknown','error_code':exc.code,'error_details':exc.details},job['updated_at'])
        except Exception:return self.apply_target_result(request_id,{'state':'unknown','error_code':'target_readback_unconfirmed'},job['updated_at'])
    def jobs(self):
        with self.transaction() as data:return {'jobs':sorted(data['jobs'].values(),key=lambda j:j['created_at'],reverse=True)}

class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,worker,token):self.worker,self.token=worker,token;super().__init__(address,Handler)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,data,status=200):
        raw=encoded(data);self.send_response(status)
        for k,v in {'Content-Type':'application/json; charset=utf-8','Content-Length':str(len(raw)),
                    'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}.items():self.send_header(k,v)
        self.end_headers();self.wfile.write(raw)
    def body(self,allowed):
        if self.headers.get_content_type()!='application/json' or self.headers.get('Transfer-Encoding'):raise Error('invalid_json_request',400)
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 1<=length<=16384:raise ValueError()
            body=json.loads(self.rfile.read(length),parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
        except Exception:raise Error('invalid_json_request',400) from None
        if not isinstance(body,dict) or set(body)!=allowed:raise Error('invalid_fields',400)
        return body
    def do_GET(self):self.dispatch()
    def do_POST(self):self.dispatch()
    def dispatch(self):
        try:
            supplied=self.headers.get('X-Aries-Proxy-Token','')
            if not hmac.compare_digest(supplied.encode(),self.server.token.encode()):raise Error('authentication_required',401)
            u=urlsplit(self.path)
            if u.query or u.fragment:raise Error('query_forbidden',400)
            path=u.path;worker=self.server.worker
            if self.command=='GET':
                if path=='/api/health':return self.reply({'ok':True,'source':GRAY_API,'target_provider':TARGET_PROVIDER,
                                                       'submissions_enabled':worker.c.get('enable_submissions') is True})
                if path=='/api/source-templates':return self.reply(worker.catalog())
                if path=='/api/sync-jobs':return self.reply(worker.jobs())
                match=re.fullmatch(r'/api/sync-jobs/([A-Za-z0-9_-]{8,128})',path)
                if match:return self.reply(worker.get(match[1]))
            if self.command=='POST':
                if path=='/api/preview':
                    body=self.body({'template_id','build_id'});return self.reply(worker.preview(body['template_id'],body['build_id']))
                if path=='/api/sync-jobs':
                    body=self.body({'request_id','plan_id'});return self.reply(worker.create(body['request_id'],body['plan_id']),202)
            raise Error('not_found',404)
        except Error as exc:self.reply({'error':exc.code},exc.status)
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:self.reply({'error':'internal_error'},500)

def main():
    # Adapters importing Error share the same class when launched as a script.
    sys.modules.setdefault('sync_worker',sys.modules[__name__])
    ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);ap.add_argument('--state',required=True)
    ap.add_argument('--proxy-token-file',required=True);ap.add_argument('--port',type=int,default=19532);args=ap.parse_args()
    os.umask(0o077);config=json.loads(private(args.config).read_text());token=private(args.proxy_token_file).read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,512}',token):raise Error('invalid_proxy_token',500)
    # A reviewed target adapter must be installed and explicitly selected.
    target=None
    if config.get('target_adapter') in ('volc_native','volc_e2b'):
        from volc_target import Target
        target=Target(config)
    elif config.get('target_adapter') not in (None,'disabled'):raise Error('target_adapter_not_supported',500)
    lease=service_lease(args.state);server=None
    try:
        worker=Worker(config,args.state,target=target);server=Server(('127.0.0.1',args.port),worker,token)
        server.serve_forever()
    finally:
        if server is not None:server.server_close()
        os.close(lease)

if __name__=='__main__':main()

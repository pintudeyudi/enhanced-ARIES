#!/usr/bin/env python3
"""Fixed gray-to-Tencent template synchronization; standard-library service.

Registry bytes and templates are mutated only by an explicitly submitted job.
No sandbox instances, model requests, existing tag changes or deletions occur.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import datetime as dt
from decimal import Decimal, InvalidOperation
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
import shutil
import threading
import time
import uuid
from urllib.parse import urlsplit
import runtime_layer

GRAY_API='https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
GRAY_HOST='agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
GATEWAY='34097c21-1f1f-4653-9e7c-cc8ae1bc98a7'
SOURCE_REPO='swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm'
TARGET_REPO='ccr.ccs.tencentyun.com/sbtest/aries-jiuwenswarm'
REGION='ap-guangzhou'
ID=re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
DIGEST=re.compile(r'sha256:[a-f0-9]{64}\Z')
COMMAND=['/usr/bin/tini','-g','--','/opt/aries-envd/envd','-isnotfc','-port','49983']
PORTS=[{'Name':n,'Port':p,'Protocol':'TCP'} for n,p in [('envd',49983),('jiuwen-worker',18867),('jiuwen-agent',18866)]]
PROBE={'HttpGet':{'Path':'/health','Port':49983,'Scheme':'HTTP'},'ReadyTimeoutMs':30000,'ProbeTimeoutMs':1000,'ProbePeriodMs':1000,'SuccessThreshold':1,'FailureThreshold':30}
HEALTH="import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:49983/health',timeout=3); assert r.status==204"
KNOWN_READY='python3 -I -c '+shlex.quote(HEALTH)
FINAL={'ready','failed','unknown'}
BALANCE_CODE='FailedOperation.InsufficientBalance'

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
def safe_text(value,limit=160):
    if not isinstance(value,str) or len(value)>limit or any(ord(c)<32 for c in value):return ''
    return value

class Cloud:
    def __init__(self,config):
        self.c=config
        if config.get('gray_api_url')!=GRAY_API or config.get('gray_gateway_id')!=GATEWAY:raise Error('gray_endpoint_required',500)
        if config.get('target_repository')!=TARGET_REPO:raise Error('target_repository_not_approved',500)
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
    def native(self,action,body):
        services={'DescribeRepositoryPersonal':('tcr','2019-09-24'),'DescribeQuotaOverview':('ags','2025-09-20'),
                  'DescribeSandboxToolList':('ags','2025-09-20'),'CreateSandboxTool':('ags','2025-09-20')}
        if action not in services:raise Error('native_action_forbidden',400)
        service,version=services[action];host=service+'.tencentcloudapi.com';mutation=action=='CreateSandboxTool'
        secret_id=self.c.get('native_secret_id');secret_key=self.c.get('native_secret_key')
        if not isinstance(secret_id,str) or not secret_id or not isinstance(secret_key,str) or not secret_key:raise Error('tencent_credentials_unavailable',503)
        payload=encoded(body);ts=int(time.time());date=dt.datetime.fromtimestamp(ts,dt.timezone.utc).strftime('%Y-%m-%d')
        canonical='POST\n/\n\ncontent-type:application/json; charset=utf-8\nhost:'+host+'\n\ncontent-type;host\n'+sha(payload)
        scope=date+'/'+service+'/tc3_request';string='TC3-HMAC-SHA256\n'+str(ts)+'\n'+scope+'\n'+sha(canonical.encode())
        def sign(k,s):return hmac.new(k,s.encode(),hashlib.sha256).digest()
        signature=hmac.new(sign(sign(sign(('TC3'+secret_key).encode(),date),service),'tc3_request'),string.encode(),hashlib.sha256).hexdigest()
        headers={'Host':host,'Content-Type':'application/json; charset=utf-8','X-TC-Action':action,'X-TC-Version':version,
                 'X-TC-Region':REGION,'X-TC-Timestamp':str(ts),'Authorization':'TC3-HMAC-SHA256 Credential='+secret_id+'/'+scope+', SignedHeaders=content-type;host, Signature='+signature}
        if self.c.get('native_token'):headers['X-TC-Token']=self.c['native_token']
        conn=http.client.HTTPSConnection(host,timeout=30,context=ssl.create_default_context())
        try:
            conn.request('POST','/',body=payload,headers=headers);r=conn.getresponse();raw=r.read((4<<20)+1)
            if r.status!=200 or len(raw)>4<<20:raise Error('tencent_request_unconfirmed',ambiguous=mutation)
            outer=json.loads(raw);reply=outer.get('Response') if isinstance(outer,dict) else None
            if not isinstance(reply,dict):raise Error('tencent_response_invalid',ambiguous=mutation)
            if reply.get('Error'):
                code=reply['Error'].get('Code','') if isinstance(reply['Error'],dict) else ''
                definite=code==BALANCE_CODE or code.split('.')[0] in {'AuthFailure','InvalidParameter','InvalidParameterValue','MissingParameter','UnauthorizedOperation','UnsupportedOperation','ResourceNotFound','LimitExceeded','RequestLimitExceeded','ResourceUnavailable'}
                # Never expose Tencent's free-form Message: it can contain
                # caller-supplied values. Keep only bounded machine fields.
                details={'upstream_action':action}
                if isinstance(code,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9.]{0,127}',code):details['upstream_code']=code
                request_id=reply.get('RequestId')
                if isinstance(request_id,str) and re.fullmatch(r'[A-Za-z0-9_-]{8,128}',request_id):details['upstream_request_id']=request_id
                raise Error('tencent_request_rejected',ambiguous=mutation and not definite,details=details)
            return reply
        except Error:raise
        except Exception:raise Error('tencent_request_unconfirmed',ambiguous=mutation) from None
        finally:conn.close()
    def quota(self):
        data=self.native('DescribeQuotaOverview',{}).get('AccountQuotaOverview',{})
        limit=(data.get('Quota') or {}).get('SandboxTools');usage=(data.get('Usage') or {}).get('SandboxTools')
        if type(limit) is not int or type(usage) is not int or min(limit,usage)<0:raise Error('template_quota_unconfirmed')
        return {'limit':limit,'usage':usage,'available':max(0,limit-usage)}
    def private_repository(self):
        row=self.native('DescribeRepositoryPersonal',{'RepoName':TARGET_REPO.split('/',1)[1]}).get('Data',{})
        if row.get('RepoName')!=TARGET_REPO.split('/',1)[1] or row.get('Server')!='ccr.ccs.tencentyun.com' or type(row.get('Public')) is not int or row['Public']!=0:
            raise Error('target_repository_private_unconfirmed',409)
        return True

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
    def auth(self,target=False):
        path=self.c.get('target_authfile' if target else 'source_authfile')
        code=('target' if target else 'source')+'_registry_credentials_unavailable'
        if not isinstance(path,str) or not path:raise Error(code,503)
        try:return str(private(path))
        except (Error,OSError):raise Error(code,503) from None
    def raw(self,reference,target=False,missing_ok=False):
        expected=TARGET_REPO if target else SOURCE_REPO
        if not (reference.startswith(expected+'@sha256:') or target and reference.startswith(expected+':')):raise Error('registry_reference_forbidden',400)
        return self.run(['inspect','--authfile',self.auth(target),'--raw','docker://'+reference],missing_ok=missing_ok)
    def inspect(self,image,include_runtime=False):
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
        info={'source_manifest_digest':image_digest,'platform_digest':platform_digest,'config_digest':manifest['config']['digest'],'platform':'linux/amd64'}
        if include_runtime:
            try:
                bundle=runtime_layer.load_bundle(self.c.get('runtime_bundle_dir','/opt/aries-template-sync/runtime'))
                info['runtime']=runtime_layer.build_metadata(manifest,config,platform_digest,bundle)['summary']
                info['target_digest']=info['runtime']['target_digest']
            except runtime_layer.RuntimeLayerError as exc:raise Error(exc.code,409) from None
        return info
    def absent(self,target):
        if self.raw(target,True,True) is not None:raise Error('target_tag_already_exists',409)
    def copy(self,source,target):
        self.absent(target)
        self.run(['copy','--preserve-digests','--src-authfile',self.auth(),'--dest-authfile',self.auth(True),
                  'docker://'+source,'docker://'+target],timeout=1800)
    def verify(self,target,digest):
        if 'sha256:'+sha(self.raw(target,True))!=digest:raise Error('target_digest_mismatch',409)
    def copy_compatible(self,source,target,state,expected,before_push,request_id):
        """Only invoked by an explicit sync job; no Docker daemon or guest."""
        source_digest=source.rsplit('@',1)[-1]
        if source!=SOURCE_REPO+'@'+source_digest or not DIGEST.fullmatch(source_digest):raise Error('registry_reference_forbidden',400)
        root=Path(state)/'runtime-staging';root.mkdir(mode=0o700,exist_ok=True)
        if root.is_symlink():raise Error('runtime_staging_path_invalid',503)
        # Source blobs remain compressed on disk; scan/decompress via streams.
        if shutil.disk_usage(root).free<expected['source_compressed_bytes']+expected['added_layer_bytes']+(256<<20):
            raise Error('runtime_staging_space_insufficient',409)
        try:
            bundle=runtime_layer.load_bundle(self.c.get('runtime_bundle_dir','/opt/aries-template-sync/runtime'))
            runtime_layer.cleanup_stale_staging(state)
            with runtime_layer.owned_staging(state,request_id) as staging_path:
                staging=str(staging_path)
                self.run(['copy','--preserve-digests','--src-authfile',self.auth(),'docker://'+source,'dir:'+staging],timeout=1800)
                receipt=runtime_layer.adapt_directory(staging,source_digest,bundle,expected)
                self.absent(target)
                # A local preparation failure must not be recorded as an
                # ambiguous cloud write. Mark the boundary immediately here.
                before_push()
                self.run(['copy','--preserve-digests','--dest-authfile',self.auth(True),'dir:'+staging,'docker://'+target],timeout=1800)
                self.verify(target,expected['target_digest'])
                return receipt
        except runtime_layer.RuntimeLayerError as exc:raise Error(exc.code,409) from None

def parse_image(value):
    if not isinstance(value,str):raise Error('source_digest_required',409)
    match=re.fullmatch(re.escape(SOURCE_REPO)+r'(?::[A-Za-z0-9_.-]+)?@(sha256:[a-f0-9]{64})',value)
    if not match:raise Error('source_image_not_approved',409)
    return SOURCE_REPO,match[1]

class Worker:
    def __init__(self,config,state,cloud=None,registry=None):
        self.c=config;self.cloud=cloud or Cloud(config);self.registry=registry or Registry(config)
        self.root=Path(state).absolute();self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.staging_recovered=runtime_layer.cleanup_stale_staging(self.root)
        self.journal=self.root/'sync.private.json';self.lock=threading.RLock();self.threads=set();self.active_requests=set()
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
        for key in ('gray_api_key','native_secret_id','native_secret_key','native_token'):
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
        return {'templates':rows,'source':GRAY_API,'target_repository':TARGET_REPO,'checked_at':utc()}
    def preview(self,tid,bid):
        source=self.source(tid,bid);reasons=list(source['reasons']);image_info={};quota=None
        if not reasons:
            try:image_info=self.registry.inspect(source['image'],include_runtime=True)
            except Error as exc:reasons.append(exc.code)
        try:
            quota=self.cloud.quota()
            if not quota['available']:reasons.append('template_quota_exhausted')
        except Error as exc:reasons.append(exc.code)
        for check in (self.cloud.private_repository,lambda:self.registry.auth(),lambda:self.registry.auth(True)):
            try:check()
            except Error as exc:reasons.append(exc.code)
        role=self.c.get('role_arn')
        if not role:reasons.append('target_role_unconfigured')
        elif not isinstance(role,str) or not re.fullmatch(r'qcs::cam::uin/\d+:roleName/[A-Za-z0-9_+=,.@-]{1,128}',role):reasons.append('target_role_invalid')
        configuration_sha=self.configuration_sha()
        identity={'source':source,'image':image_info,'configuration_sha256':configuration_sha}
        plan_id=sha(encoded(identity));target=TARGET_REPO+':gray-sync-'+plan_id[:24]
        plan={'plan_id':plan_id,'source':source,**image_info,'target_image':target,'target_name':'aries-gray-'+plan_id[:24],
              'steps_status':source['steps_status'],'ready_cmd_status':source['ready_cmd_status'],'quota':quota,
              'configuration_sha256':configuration_sha,'supported':not reasons,'reasons':list(dict.fromkeys(reasons)),'created_at':utc(),
              'warnings':source['warnings']+['仅同步基础镜像与 CPU/内存；内核、NUMA、绑核及宿主缓存策略不随镜像迁移',
                          '同步时自动追加已校验的静态 tini/envd 兼容层，源业务镜像层和文件保留；目标 digest 与源 digest 不同',
                          '目标 init 以 root 启动；source-entry.json 保存原 OCI 入口字段摘要及源配置 digest，可据此找回原业务入口，原业务入口不自动执行',
                          '完整源层与兼容目录碰撞检查在推送前执行；同步完成不等于已经创建沙箱验证运行',
                          '仅保留源CPU与内存；磁盘容量、网络和平台启动策略不声明等价']}
        with self.transaction() as data:
            if len(data['plans'])>=1000 and plan_id not in data['plans']:raise Error('sync_plan_limit',409)
            data['plans'][plan_id]=plan
        return plan
    def configuration_sha(self):
        return sha(encoded({'target_repository':TARGET_REPO,'role_arn':self.c.get('role_arn') or '',
                            'command':COMMAND,'runtime':runtime_layer.identity(),'runtime_bundle_dir':self.c.get('runtime_bundle_dir','/opt/aries-template-sync/runtime'),
                            'args':[],'ports':PORTS,'probe':PROBE,'network':'PUBLIC'}))
    def balance_rejected(self,job):
        details=job.get('error_details') or {}
        return (job.get('error_code')=='tencent_request_rejected' and job.get('create_attempted') is True and
                job.get('image_copied') is True and not job.get('template_id') and job.get('failed_stage')=='creating' and
                details.get('upstream_action')=='CreateSandboxTool' and details.get('upstream_code')==BALANCE_CODE)
    def target_template_absent(self,name):
        # Absence requires a complete, consistent, unfiltered inventory.
        # A valid TotalCount=0 with no rows also proves absence.
        offset=0;total=None;seen=set();found=False
        for _ in range(10):
            reply=self.cloud.native('DescribeSandboxToolList',{'Offset':offset,'Limit':100})
            if reply.get('NextToken'):raise Error('target_template_inventory_unconfirmed',409)
            count=reply.get('TotalCount');rows=reply.get('SandboxToolSet')
            if type(count) is not int or not 0<=count<=1000 or not isinstance(rows,list):raise Error('target_template_inventory_unconfirmed',409)
            if total is None:total=count
            if count!=total or len(rows)!=min(100,total-offset):raise Error('target_template_inventory_unconfirmed',409)
            for row in rows:
                if not isinstance(row,dict):raise Error('target_template_inventory_unconfirmed',409)
                tool_id=row.get('ToolId');tool_name=row.get('ToolName')
                if not isinstance(tool_id,str) or not ID.fullmatch(tool_id) or tool_id in seen or not safe_text(tool_name):raise Error('target_template_inventory_unconfirmed',409)
                seen.add(tool_id);found=found or tool_name==name
            offset+=len(rows)
            if offset==total:
                if found:raise Error('target_template_name_already_exists',409)
                return total
        raise Error('target_template_inventory_unconfirmed',409)
    def reconcile_balance(self,request_id,job,plan):
        try:
            count=self.target_template_absent(plan['target_name'])
            return self.update(request_id,state='failed',target_absence_verified=True,
                               balance_reconciliation='target_absent_verified',balance_check_error=None,
                               template_inventory_count=count,balance_checked_at=utc(),
                               remediation_code='recharge_tencent_account_then_resubmit')
        except Error as exc:
            return self.update(request_id,target_absence_verified=False,balance_reconciliation='check_unconfirmed',
                               balance_check_error=exc.code,balance_checked_at=utc(),
                               remediation_code='recharge_tencent_account_then_reconcile')
        except Exception:
            return self.update(request_id,target_absence_verified=False,balance_reconciliation='check_unconfirmed',
                               balance_check_error='target_template_inventory_unconfirmed',balance_checked_at=utc(),
                               remediation_code='recharge_tencent_account_then_reconcile')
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
            if not plan['supported']:raise Error('sync_plan_blocked',409)
            previous=[j for j in data['jobs'].values() if j['plan_id']==plan_id]
            # Every new request is independent. Only the existing verified
            # balance-rejection recovery can reuse an immutable copied image;
            # all other submissions check the real target tag/name for conflicts.
            reusable=[j for j in previous if j['state']=='failed' and self.balance_rejected(j) and j.get('target_absence_verified') is True]
            resumed=max(reusable,key=lambda j:(j['created_at'],j['request_id'])) if reusable else None
            if self.active_requests or any(j['state'] not in FINAL for j in data['jobs'].values()):raise Error('sync_worker_busy',409)
            if len(data['jobs'])>=1000:raise Error('sync_job_limit',409)
            job={'request_id':request_id,'id':request_id,'plan_id':plan_id,'source':plan['source'],'target_image':plan['target_image'],
                 'target_name':plan['target_name'],'platform_digest':plan['platform_digest'],'state':'queued','template_id':None,
                 'created_at':utc(),'updated_at':utc(),'error_code':None,'copy_attempted':False,'image_copied':False,'create_attempted':False,
                 'runtime_verified':False}
            if plan.get('runtime'):job.update(target_digest=plan['target_digest'],runtime=plan['runtime'])
            if resumed:job.update(resumed_from=resumed['request_id'],reuse_verified_image=True)
            data['jobs'][request_id]=job
        worker=threading.Thread(target=self.execute,args=(request_id,),daemon=True)
        with self.lock:self.threads.add(worker);self.active_requests.add(request_id)
        try:worker.start()
        except Exception:
            with self.lock:self.threads.discard(worker);self.active_requests.discard(request_id)
            self.update(request_id,state='failed',error_code='sync_worker_start_failed')
        return self.get(request_id,False)
    def update(self,request_id,**fields):
        with self.transaction() as data:data['jobs'][request_id].update(fields,updated_at=utc());return dict(data['jobs'][request_id])
    def execute(self,request_id):
        try:
            with self.transaction() as data:
                job=data['jobs'][request_id]
                if job['state']!='queued' or job['copy_attempted'] or job['create_attempted']:return
                job.update(state='validating',updated_at=utc());plan=dict(data['plans'][job['plan_id']])
            if plan.get('configuration_sha256')!=self.configuration_sha():raise Error('configuration_changed_since_preview',409)
            if self.source(plan['source']['template_id'],plan['source']['build_id'])!=plan['source']:raise Error('source_changed_since_preview',409)
            actual=self.registry.inspect(plan['source']['image'],include_runtime=True)
            if any(actual[k]!=plan[k] for k in ('source_manifest_digest','platform_digest','config_digest')):raise Error('source_changed_since_preview',409)
            if actual.get('runtime')!=plan.get('runtime') or actual.get('target_digest')!=plan.get('target_digest'):raise Error('runtime_plan_changed_since_preview',409)
            self.cloud.private_repository()
            if not self.cloud.quota()['available']:raise Error('template_quota_exhausted',409)
            self.target_template_absent(plan['target_name'])
            if job.get('reuse_verified_image'):
                self.registry.verify(plan['target_image'],plan.get('target_digest',plan['platform_digest']))
                self.update(request_id,image_copied=True,image_reused=True)
            else:
                self.registry.absent(plan['target_image'])
                self.update(request_id,state='copying',runtime_stage='preparing_compatible_image')
                receipt=self.registry.copy_compatible(SOURCE_REPO+'@'+plan['platform_digest'],plan['target_image'],self.root,plan['runtime'],
                            lambda:self.update(request_id,copy_attempted=True,runtime_stage='pushing_compatible_image'),request_id)
                self.update(request_id,image_copied=True,runtime=receipt,runtime_stage='compatible_image_verified')
            if not self.cloud.quota()['available']:raise Error('template_quota_exhausted',409)
            self.target_template_absent(plan['target_name'])
            body=self.tool_body(plan,request_id)
            self.update(request_id,state='creating',create_attempted=True)
            reply=self.cloud.native('CreateSandboxTool',body)
            try:tool_id=ident(reply.get('ToolId'))
            except (Error,AttributeError):raise Error('target_template_id_unconfirmed',ambiguous=True) from None
            self.update(request_id,template_id=tool_id)
            for _ in range(30):
                job=self.get(request_id,True)
                if job['state'] in FINAL:return
                time.sleep(2)
            self.update(request_id,state='unknown',error_code='target_template_readiness_unconfirmed')
        except Exception as exc:
            try:
                job=self.get(request_id,False)
                ambiguous=(job['create_attempted'] and (not isinstance(exc,Error) or exc.ambiguous)) or (job['copy_attempted'] and not job['image_copied'])
                self.update(request_id,state='unknown' if ambiguous else 'failed',error_code=exc.code if isinstance(exc,Error) else 'sync_operation_failed',
                            failed_stage=job['state'],error_details=exc.details if isinstance(exc,Error) else {},
                            remediation_code='recharge_tencent_account_then_reconcile' if isinstance(exc,Error) and exc.details.get('upstream_code')==BALANCE_CODE else None)
            except Exception:pass
        finally:
            with self.lock:self.threads.discard(threading.current_thread());self.active_requests.discard(request_id)
    def tool_body(self,plan,request_id):
        source=plan['source'];description='ARIES gray source='+source['template_id']+' build='+source['build_id']+' image='+plan['platform_digest']
        if len(description)>200:raise Error('source_description_too_long',409)
        body={'ToolName':plan['target_name'],'ToolType':'custom','Description':description,'DefaultTimeout':'1800s',
                'ClientToken':'aries-gray-sync-'+sha(request_id.encode())[:40],
                'NetworkConfiguration':{'NetworkMode':'PUBLIC'},'Persistent':False,
                'CustomConfiguration':{'Image':plan['target_image']+'@'+plan.get('target_digest',plan['platform_digest']),'ImageRegistryType':'personal',
                                       'Command':plan.get('runtime',{}).get('command',COMMAND),'Args':[],'Ports':PORTS,'Probe':PROBE,
                                       'Resources':{'CPU':str(source['cpu_count']),'Memory':str(source['memory_mb'])+'Mi'}}}
        if self.c.get('role_arn'):body['RoleArn']=self.c['role_arn']
        return body
    def validate_tool(self,row,body,tool_id):
        custom=row.get('CustomConfiguration') or {};expected=body['CustomConfiguration']
        if not isinstance(custom,dict):raise Error('target_template_identity_mismatch',409)
        if any(row.get(k)!=v for k,v in {'ToolId':tool_id,'ToolName':body['ToolName'],'Description':body['Description']}.items()):
            raise Error('target_template_identity_mismatch',409)
        if any(custom.get(k)!=expected[k] for k in ('Image','Command')):raise Error('target_template_configuration_mismatch',409)
        # Tencent omits an empty argument list or serializes it as JSON null.
        # Only normalize those responses when the requested list was empty.
        actual_args=custom.get('Args')
        if actual_args is None and expected['Args']==[]:actual_args=[]
        if actual_args!=expected['Args']:raise Error('target_template_configuration_mismatch',409)
        if row.get('NetworkConfiguration',{}).get('NetworkMode')!='PUBLIC':raise Error('target_template_configuration_mismatch',409)
        if body.get('RoleArn') and row.get('RoleArn')!=body['RoleArn']:raise Error('target_template_configuration_mismatch',409)
        resources=custom.get('Resources') or {}
        def quantity(value,memory=False):
            if not isinstance(value,(str,int)) or isinstance(value,bool):raise ValueError()
            match=re.fullmatch(r'(\d+(?:\.\d+)?)(m|Mi|Gi)?',str(value))
            if not match:raise ValueError()
            unit=match[2];factor=({'Mi':1,'Gi':1024} if memory else {None:1,'m':Decimal('0.001')}).get(unit)
            if factor is None:raise ValueError()
            return Decimal(match[1])*factor
        try:
            if quantity(resources.get('CPU'))!=quantity(expected['Resources']['CPU']) or quantity(resources.get('Memory'),True)!=quantity(expected['Resources']['Memory'],True):raise ValueError()
        except (ValueError,InvalidOperation):raise Error('target_template_resources_mismatch',409) from None
        actual_ports=custom.get('Ports');actual_probe=custom.get('Probe')
        if not isinstance(actual_ports,list) or len(actual_ports)!=len(PORTS) or sorted(({k:p.get(k) for k in ('Name','Port','Protocol')} for p in actual_ports),key=lambda p:p['Name'])!=sorted(PORTS,key=lambda p:p['Name']):
            raise Error('target_template_configuration_mismatch',409)
        if not isinstance(actual_probe,dict) or any(actual_probe.get(k)!=v for k,v in PROBE.items()):raise Error('target_template_configuration_mismatch',409)
    def get(self,request_id,refresh=True):
        rid(request_id)
        with self.transaction() as data:
            if request_id not in data['jobs']:raise Error('sync_job_not_found',404)
            job=dict(data['jobs'][request_id]);plan=dict(data['plans'][job['plan_id']])
        if not refresh:return job
        if job['state'] in ('unknown','failed') and self.balance_rejected(job):return self.reconcile_balance(request_id,job,plan)
        if job['state']=='failed':return job
        if not job.get('template_id'):
            # An interrupted copy may have completed before the local process
            # lost its response. Reconcile by exact digest without any writes
            # to registries or Tencent. Keep unknown until an operator resolves
            # the uncompleted/unconfirmed template step; never auto-create.
            if job['state']=='unknown' and job.get('copy_attempted'):
                try:
                    raw=self.registry.raw(plan['target_image'],True,True)
                    if raw is None:
                        return self.update(request_id,copy_reconciliation='target_tag_not_found',copy_check_error=None,copy_checked_at=utc())
                    if 'sha256:'+sha(raw)!=plan.get('target_digest',plan['platform_digest']):
                        return self.update(request_id,copy_reconciliation='target_digest_mismatch',copy_check_error=None,copy_checked_at=utc())
                    return self.update(request_id,image_copied=True,copy_reconciliation='exact_digest_verified',copy_check_error=None,copy_checked_at=utc())
                except Error as exc:
                    return self.update(request_id,copy_reconciliation='check_unconfirmed',copy_check_error=exc.code,copy_checked_at=utc())
                except Exception:
                    return self.update(request_id,copy_reconciliation='check_unconfirmed',copy_check_error='registry_response_invalid',copy_checked_at=utc())
            return job
        try:
            rows=self.cloud.native('DescribeSandboxToolList',{'ToolIds':[job['template_id']],'Offset':0,'Limit':100}).get('SandboxToolSet')
            if not isinstance(rows,list) or len(rows)!=1:raise Error('target_template_identity_unconfirmed')
            row=rows[0];body=self.tool_body(plan,request_id)
            self.validate_tool(row,body,job['template_id'])
            status=row.get('Status');status=status.removeprefix('SANDBOX_TOOL_STATUS_') if isinstance(status,str) else ''
            if status=='ACTIVE':return self.update(request_id,state='ready',error_code=None)
            if status=='CREATING':return self.update(request_id,state='creating',error_code=None)
            if status in ('FAILED','DELETING'):return self.update(request_id,state='failed',error_code='target_template_not_active')
            raise Error('target_template_state_unconfirmed')
        except Error as exc:return self.update(request_id,state='unknown',error_code=exc.code,error_details=exc.details)
        except Exception:return self.update(request_id,state='unknown',error_code='target_template_response_invalid')
    def jobs(self):
        with self.transaction() as data:return {'jobs':sorted(data['jobs'].values(),key=lambda j:j['created_at'],reverse=True)}

class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,worker,token):self.worker,self.token=worker,token;super().__init__(address,Handler)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,data,status=200):
        raw=encoded(data);self.send_response(status)
        for k,v in {'Content-Type':'application/json; charset=utf-8','Content-Length':str(len(raw)),'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}.items():self.send_header(k,v)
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
                if path=='/api/health':return self.reply({'ok':True,'source':GRAY_API,'target_repository':TARGET_REPO})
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
    ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);ap.add_argument('--state',required=True);ap.add_argument('--proxy-token-file',required=True);ap.add_argument('--port',type=int,default=19531);args=ap.parse_args()
    os.umask(0o077);config=json.loads(private(args.config).read_text());token=private(args.proxy_token_file).read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,512}',token):raise Error('invalid_proxy_token',500)
    worker=Worker(config,args.state);server=Server(('127.0.0.1',args.port),worker,token)
    try:server.serve_forever()
    finally:server.server_close()

if __name__=='__main__':main()

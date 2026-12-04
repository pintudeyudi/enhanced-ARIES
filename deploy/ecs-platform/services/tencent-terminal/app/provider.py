"""Fixed-endpoint Tencent AGS terminal and optional native lifecycle management.

The regional E2B API key suffices for existing terminals. Optional account
credentials are used for native template listing, creation and explicit stop.
Tencent E2B setup: https://cloud.tencent.com.cn/document/product/1814/123816
Tencent envd: https://cloud.tencent.cn/document/product/1814/137275
The deployed E2B 2.58.0 constructor binds an existing sandbox without the
connect/resume/timeout mutations made by the class-level Sandbox.connect().
"""
from __future__ import annotations
import codecs, datetime as dt, fcntl, hashlib, hmac, http.client, json, os, re, ssl, threading, time, uuid
from contextlib import contextmanager
from decimal import Decimal,InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

API='https://api.ap-guangzhou.tencentags.com'
HOST='api.ap-guangzhou.tencentags.com'
DOMAIN='ap-guangzhou.tencentags.com'
ID=re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
MAX_OUTPUT=2<<20
CREATE_WAIT_SECONDS=15
NATIVE_HOST='ags.tencentcloudapi.com'
NATIVE_REGION='ap-guangzhou'
NATIVE_VERSION='2025-09-20'
NATIVE_ACTIONS={'DescribeSandboxToolList','StartSandboxInstance','DescribeSandboxInstanceList','StopSandboxInstance','DeleteSandboxTool'}
TTL={'min':300,'max':3600,'default':1800}

def utc():return dt.datetime.now(dt.timezone.utc).isoformat()
class Error(Exception):
    def __init__(self,code,status=502):self.code,self.status=code,status;super().__init__(code)
class NativeError(Error):
    def __init__(self,code,status=502,ambiguous=False,upstream_code=None,upstream_message=None,upstream_request_id=None):
        super().__init__(code,status);self.ambiguous=ambiguous
        self.upstream_code=upstream_code;self.upstream_message=upstream_message;self.upstream_request_id=upstream_request_id
def ident(s):
    if not isinstance(s,str) or not ID.fullmatch(s):raise Error('invalid_identifier',400)
    return s
def integer(v,low,high):
    if type(v) is not int or not low<=v<=high:raise Error('invalid_number',400)
    return v
def credential(v):
    return isinstance(v,str) and 0<len(v)<=8192 and all(32<ord(c)<127 for c in v)
def text_field(v,limit):
    if v is None:return None
    if not isinstance(v,str) or len(v)>limit or any(ord(c)<32 for c in v):raise Error('invalid_tencent_listing')
    return v
def number_field(v):
    if v is not None and (type(v) is not int or not 0<=v<1<<63):raise Error('invalid_tencent_listing')
    return v
def private(path):
    p=Path(path)
    if p.is_symlink() or p.stat().st_mode&0o077:raise Error('private_file_permissions_required',500)
    return p

def atomic(path,data):
    p=Path(path);t=p.with_name(p.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(t,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,'w') as f:json.dump(data,f);f.flush();os.fsync(f.fileno())
        os.replace(t,p)
    finally:t.unlink(missing_ok=True)

class TencentClient:
    def __init__(self,config):
        c=json.loads(private(config).read_text())
        if not isinstance(c,dict):raise Error('invalid_configuration',500)
        self.key=c.get('api_key')
        if c.get('api_url')!=API or c.get('domain',DOMAIN)!=DOMAIN:raise Error('unapproved_tencent_endpoint',500)
        if not credential(self.key):raise Error('invalid_credential',500)
        self.secrets={self.key};self.secret_lock=threading.RLock()
        # Optional account credentials enable native lifecycle operations. Existing
        # E2B listing/terminal connections remain available without them.
        self.native_secret_id=c.get('native_secret_id');self.native_secret_key=c.get('native_secret_key');self.native_token=c.get('native_token')
        self.native_enabled=(credential(self.native_secret_id) and credential(self.native_secret_key)
                             and (self.native_token is None or credential(self.native_token)))
        for value in (self.native_secret_id,self.native_secret_key,self.native_token):
            if credential(value):self.secrets.add(value)
    def native_headers(self,action,payload,timestamp=None):
        if not self.native_enabled:raise Error('tencent_template_credentials_unavailable',503)
        if action not in NATIVE_ACTIONS:raise Error('native_action_forbidden',400)
        ts=int(time.time()) if timestamp is None else integer(timestamp,0,1<<40)
        date=dt.datetime.fromtimestamp(ts,dt.timezone.utc).strftime('%Y-%m-%d')
        canonical=('POST\n/\n\ncontent-type:application/json; charset=utf-8\nhost:'+NATIVE_HOST+
                   '\n\ncontent-type;host\n'+hashlib.sha256(payload).hexdigest())
        scope=date+'/ags/tc3_request'
        string='TC3-HMAC-SHA256\n'+str(ts)+'\n'+scope+'\n'+hashlib.sha256(canonical.encode()).hexdigest()
        def sign(k,s):return hmac.new(k,s.encode(),hashlib.sha256).digest()
        signature=hmac.new(sign(sign(sign(('TC3'+self.native_secret_key).encode(),date),'ags'),'tc3_request'),string.encode(),hashlib.sha256).hexdigest()
        headers={'Content-Type':'application/json; charset=utf-8','Host':NATIVE_HOST,'X-TC-Action':action,
                 'X-TC-Version':NATIVE_VERSION,'X-TC-Timestamp':str(ts),'X-TC-Region':NATIVE_REGION,
                 'Authorization':'TC3-HMAC-SHA256 Credential='+self.native_secret_id+'/'+scope+', SignedHeaders=content-type;host, Signature='+signature}
        if self.native_token:headers['X-TC-Token']=self.native_token
        return headers
    def native_call(self,action,data):
        payload=json.dumps(data,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
        headers=self.native_headers(action,payload)
        conn=http.client.HTTPSConnection(NATIVE_HOST,timeout=15,context=ssl.create_default_context())
        mutation=action in ('StartSandboxInstance','StopSandboxInstance','DeleteSandboxTool')
        try:
            conn.request('POST','/',body=payload,headers=headers)
            response=conn.getresponse();raw=response.read((8<<20)+1)
            if len(raw)>8<<20:raise NativeError('tencent_native_response_too_large',ambiguous=mutation)
            if response.status!=200:raise NativeError('tencent_native_http_error',ambiguous=mutation)
            body=json.loads(raw)
            reply=body.get('Response') if isinstance(body,dict) else None
            if not isinstance(reply,dict):raise NativeError('tencent_native_response_invalid',ambiguous=mutation)
            if reply.get('Error'):
                code=reply['Error'].get('Code','') if isinstance(reply['Error'],dict) else ''
                # Internal/unknown failures after a mutation can follow acceptance.
                definite=isinstance(code,str) and code.split('.')[0] in {'AuthFailure','InvalidParameter','InvalidParameterValue','MissingParameter','UnauthorizedOperation','UnsupportedOperation','ResourceNotFound','LimitExceeded','RequestLimitExceeded','ResourceUnavailable','ResourceInUse'}
                # A container start error is an explicit failed startup, not a lost response.
                definite=definite or code in {'FailedOperation.ContainerStart','FailedOperation.InsufficientBalance'}
                def clean(value,limit):
                    return self.redact(re.sub(r'[\x00-\x1f\x7f]', ' ',str(value or '')))[:limit]
                upstream_code=clean(code,160)
                if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,159}',upstream_code):upstream_code='Unspecified'
                raise NativeError('tencent_native_request_rejected',ambiguous=mutation and not definite,
                                  upstream_code=upstream_code,upstream_message=clean(reply['Error'].get('Message'),1000),
                                  upstream_request_id=clean(reply.get('RequestId'),160))
            return reply
        except Error:raise
        except Exception:raise NativeError('tencent_native_request_unconfirmed' if mutation else 'tencent_native_unreachable',ambiguous=mutation) from None
        finally:conn.close()
    def template_public(self,row):
        if not isinstance(row,dict):raise Error('invalid_tencent_template_listing')
        tid=ident(row.get('ToolId'));name=self.redact(text_field(row.get('ToolName') or tid,256))
        raw_status=text_field(row.get('Status','unknown'),80)
        status={'SANDBOX_TOOL_STATUS_ACTIVE':'ACTIVE','SANDBOX_TOOL_STATUS_CREATING':'CREATING',
                'SANDBOX_TOOL_STATUS_DELETING':'DELETING','SANDBOX_TOOL_STATUS_FAILED':'FAILED',
                'SANDBOX_TOOL_STATUS_ISOLATED':'ISOLATED'}.get(raw_status,raw_status)
        raw_kind=text_field(row.get('ToolType','unknown'),80)
        kind={'SANDBOX_TOOL_TYPE_CODE_INTERPRETER':'code-interpreter','SANDBOX_TOOL_TYPE_CUSTOM':'custom',
              'SANDBOX_TOOL_TYPE_BROWSER':'browser','SANDBOX_TOOL_TYPE_COMPUTER':'computer',
              'SANDBOX_TOOL_TYPE_MOBILE':'mobile'}.get(raw_kind,raw_kind)
        custom=row.get('CustomConfiguration') or {}
        network=row.get('NetworkConfiguration') or {}
        if not isinstance(custom,dict) or not isinstance(network,dict):raise Error('invalid_tencent_template_listing')
        resources=custom.get('Resources') or {}
        if not isinstance(resources,dict):raise Error('invalid_tencent_template_listing')
        def quantity(v):
            if v in (None,''):return None
            if not isinstance(v,str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:m|Ki|Mi|Gi|Ti|K|M|G|T)?',v):return None
            return v
        ports=custom.get('Ports') or []
        declared=isinstance(ports,list) and any(isinstance(p,dict) and p.get('Port')==49983 and p.get('Protocol','TCP')=='TCP' for p in ports)
        support='standard' if kind=='code-interpreter' else 'declared' if declared else 'unconfirmed'
        active=status=='ACTIVE'
        # The native account-scoped directory is the ownership boundary. Never
        # offer deletion for shared/public or incompletely described tools.
        # Builtin *types* can still describe tools created in the current account.
        public=any(row.get(k) not in (None,False) for k in ('IsPublic','Public','IsShared'))
        known=kind in ('custom','code-interpreter','browser','computer','mobile')
        shape=kind!='custom' or isinstance(custom.get('Image'),str) and bool(custom['Image'].strip())
        # ISOLATED is returned by the live account catalogue. It cannot create
        # instances, but can enter the normal deletion preflight; the native
        # delete API remains authoritative after identity and instance checks.
        deletable=known and shape and status in ('ACTIVE','FAILED','ISOLATED') and not public
        return {'id':tid,'name':name,'status':status,'cpu':quantity(resources.get('CPU')),
                'memory':quantity(resources.get('Memory')),'kind':kind,
                'network':text_field(network.get('NetworkMode'),80),'creatable':active,
                'connectable':active and support!='unconfirmed','terminal_support':support,
                'deletable':deletable,'deletion_reason':None if deletable else '仅允许删除账号内身份明确的可用、失败或已隔离模板（ACTIVE / FAILED / ISOLATED）；公有、正在创建或删除、类型或状态不明的模板不能删除',
                'reason':None if active and support!='unconfirmed' else '终端能力待创建后确认' if active else '模板当前不是 ACTIVE，不能创建'}
    def template_record(self,tid):
        """Exact native identity lookup. Only a complete successful empty result is absence."""
        ident(tid)
        data=self.native_call('DescribeSandboxToolList',{'ToolIds':[tid],'Offset':0,'Limit':100})
        rows=data.get('SandboxToolSet');total=data.get('TotalCount')
        if (not isinstance(rows,list) or len(rows)>1 or type(total) is not int or total!=len(rows)
                or data.get('NextToken')):raise Error('template_query_incomplete',502)
        if not rows:return None
        if not isinstance(rows[0],dict) or rows[0].get('ToolId')!=tid:raise Error('tencent_template_identity_mismatch',409)
        return rows[0]
    def template_instances(self,tid):
        """Bounded complete account query; every state except explicit STOPPED blocks."""
        ident(tid);offset=0;seen=set();blockers=[];expected_total=None
        for _ in range(100):
            data=self.native_call('DescribeSandboxInstanceList',{'ToolId':tid,'Offset':offset,'Limit':100})
            rows=data.get('InstanceSet');total=data.get('TotalCount')
            if (not isinstance(rows,list) or len(rows)>100 or type(total) is not int or not 0<=total<=10000
                    or data.get('NextToken') or expected_total is not None and total!=expected_total):
                raise Error('template_instance_query_incomplete',502)
            expected_total=total
            for row in rows:
                if not isinstance(row,dict) or row.get('ToolId')!=tid:raise Error('template_instance_identity_mismatch',409)
                sid=ident(row.get('InstanceId'))
                if sid in seen:raise Error('template_instance_query_incomplete',502)
                seen.add(sid)
                state=text_field(row.get('Status'),80) or 'UNKNOWN'
                state=state.removeprefix('SANDBOX_INSTANCE_STATUS_')
                if state!='STOPPED':blockers.append({'sandbox_id':sid,'state':state})
            offset+=len(rows)
            if offset>total or not rows and offset<total:raise Error('template_instance_query_incomplete',502)
            if blockers:return blockers
            if offset==total:return []
        raise Error('template_instance_query_limit',502)
    def delete_template(self,tid):
        # No ClientToken is supported: the caller must persist a single attempt.
        return self.native_call('DeleteSandboxTool',{'ToolId':ident(tid)})
    def templates(self):
        if not self.native_enabled:return {'provider':'tencent','enabled':False,'reason':'未配置腾讯原生 API 凭据；现有沙箱连接不受影响','templates':[],'ttl':TTL}
        rows=[];seen=set();offset=0
        for _ in range(100):
            data=self.native_call('DescribeSandboxToolList',{'Offset':offset,'Limit':100})
            batch=data.get('SandboxToolSet')
            if not isinstance(batch,list) or len(batch)>100:raise Error('invalid_tencent_template_listing')
            for raw in batch:
                row=self.template_public(raw)
                if row['id'] in seen:raise Error('duplicate_tencent_template_identity')
                seen.add(row['id']);rows.append(row)
            total=data.get('TotalCount')
            if total is not None and (type(total) is not int or not 0<=total<=10000):raise Error('invalid_tencent_template_listing')
            offset+=len(batch)
            if len(batch)<100 or total is not None and offset>=total:break
        else:raise Error('tencent_template_listing_limit')
        return {'provider':'tencent','enabled':True,'reason':None,'templates':rows,'ttl':TTL}
    def template(self,tid):
        ident(tid)
        if not self.native_enabled:raise Error('tencent_template_credentials_unavailable',503)
        data=self.native_call('DescribeSandboxToolList',{'ToolIds':[tid]})
        rows=data.get('SandboxToolSet')
        if not isinstance(rows,list):raise Error('invalid_tencent_template_listing')
        if not rows:raise Error('tencent_template_not_found',404)
        if len(rows)!=1 or not isinstance(rows[0],dict) or rows[0].get('ToolId')!=tid:raise Error('tencent_template_identity_mismatch',409)
        row=self.template_public(rows[0])
        if not row['creatable']:raise Error('tencent_template_not_active',409)
        return row
    def start_template(self,tid,ttl,token):
        # Deliberately omit CustomConfiguration: inherit the selected template.
        return self.native_call('StartSandboxInstance',{'ToolId':ident(tid),'Timeout':str(integer(ttl,300,3600))+'s',
                                'ClientToken':token,'AuthMode':'TOKEN'})
    def native_instance(self,sid):
        data=self.native_call('DescribeSandboxInstanceList',{'InstanceIds':[ident(sid)]})
        rows=data.get('InstanceSet')
        if not isinstance(rows,list):raise Error('invalid_tencent_instance_listing')
        if not rows:raise Error('created_sandbox_not_found',404)
        if len(rows)!=1 or not isinstance(rows[0],dict) or rows[0].get('InstanceId')!=sid:raise Error('sandbox_identity_mismatch',409)
        return rows[0]
    def stop_instance(self,sid):
        # AGS Stop permanently releases the instance; history may remain.
        # The caller must verify native STOPPED rather than trust RequestId.
        return self.native_call('StopSandboxInstance',{'InstanceId':ident(sid)})
    def terminal_available(self,sid,tid):
        try:
            row=self.info(sid)
            ok=(row.get('templateID')==tid and row.get('state')=='running' and row.get('domain')==DOMAIN
                and isinstance(row.get('envdVersion'),str)
                and re.fullmatch(r'\d+\.\d+\.\d+(?:[+.-][A-Za-z0-9.-]+)?',row['envdVersion'])
                and credential(row.get('envdAccessToken'))
                and (row.get('trafficAccessToken') is None or credential(row['trafficAccessToken'])))
            return bool(ok)
        except Error:return False
    def get(self,path):
        # All paths are built internally. Redirects are never followed.
        if not isinstance(path,str) or not path.startswith('/') or path.startswith('//') or any(ord(x)<32 or ord(x)==127 for x in path):raise Error('invalid_provider_path',400)
        c=http.client.HTTPSConnection(HOST,timeout=15,context=ssl.create_default_context())
        try:
            c.request('GET',path,headers={'X-API-Key':self.key,'Accept':'application/json'})
            r=c.getresponse();raw=r.read((4<<20)+1)
            if len(raw)>4<<20:raise Error('provider_response_too_large')
            if r.status==404:raise Error('sandbox_not_found',404)
            if r.status in (401,403):raise Error('tencent_credential_rejected',502)
            if r.status>=300:raise Error('tencent_api_unavailable',502)
            return json.loads(raw),dict((k.lower(),v) for k,v in r.getheaders())
        except Error:raise
        except Exception:raise Error('tencent_api_unreachable',502) from None
        finally:c.close()
    def list(self,cursor=''):
        if not isinstance(cursor,str) or len(cursor)>4096 or any(ord(x)<32 or ord(x)==127 for x in cursor):raise Error('invalid_cursor',400)
        params={'limit':50}
        if cursor:params['nextToken']=cursor
        data,headers=self.get('/v2/sandboxes?'+urlencode(params))
        if not isinstance(data,list) or len(data)>50:raise Error('invalid_tencent_listing')
        rows=[]
        for d in data:
            if not isinstance(d,dict):raise Error('invalid_tencent_listing')
            sid=ident(d.get('sandboxID'))
            rows.append({'id':sid,'template_id':self.redact(text_field(d.get('templateID',''),128)),
                         'state':self.redact(text_field(d.get('state','unknown'),40)),
                         'started_at':self.redact(text_field(d.get('startedAt'),64)),'end_at':self.redact(text_field(d.get('endAt'),64)),
                         'cpu_count':number_field(d.get('cpuCount')),'memory_mb':number_field(d.get('memoryMB'))})
        next_cursor=text_field(headers.get('x-next-token'),4096)
        return {'sandboxes':rows,'next_cursor':next_cursor or None,'provider':'tencent'}
    def info(self,sid):
        d,_=self.get('/sandboxes/'+ident(sid))
        if not isinstance(d,dict) or d.get('sandboxID')!=sid:raise Error('sandbox_identity_mismatch')
        return d
    def connect(self,sid):
        # Construct from authenticated GET. SDK connect() would extend TTL to at
        # least its default or resume a paused sandbox, neither is needed here.
        d=self.info(sid)
        if d.get('state')!='running':raise Error('sandbox_not_running',409)
        # The actual regional GET response includes this domain. Do not infer
        # it from ambient E2B settings or fall back to a different cloud.
        if d.get('domain')!=DOMAIN:raise Error('sandbox_domain_unconfirmed',409)
        version=d.get('envdVersion');token=d.get('envdAccessToken')
        if not isinstance(version,str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:[+.-][A-Za-z0-9.-]+)?',version):raise Error('envd_version_unconfirmed')
        if not credential(token):raise Error('envd_token_unconfirmed')
        if os.environ.get('E2B_SANDBOX_URL'):raise Error('ambient_sandbox_route_forbidden',500)
        from importlib.metadata import version as installed
        if installed('e2b')!='2.58.0':raise Error('sdk_version_mismatch',500)
        from e2b import Sandbox
        from e2b.connection_config import ConnectionConfig
        from packaging.version import Version
        traffic=d.get('trafficAccessToken')
        if traffic is not None and not credential(traffic):raise Error('traffic_token_unconfirmed')
        with self.secret_lock:
            self.secrets.add(token)
            if traffic:self.secrets.add(traffic)
        cc=ConnectionConfig(api_url=API,api_key=self.key,domain='aries-response-domain-required.invalid',debug=False,
            http_version='1.1',retries=0,request_timeout=15,
            extra_sandbox_headers={'E2b-Sandbox-Id':sid,'E2b-Sandbox-Port':'49983','X-Access-Token':token})
        box=Sandbox(sandbox_id=sid,sandbox_domain=d['domain'],envd_version=Version(version),envd_access_token=token,
                    traffic_access_token=traffic,connection_config=cc)
        if (box.sandbox_id!=sid or box.sandbox_domain!=DOMAIN or
                box.envd_api_url!='https://49983-'+sid+'.'+DOMAIN):raise Error('sandbox_domain_unconfirmed')
        return box
    def redact(self,s):
        if s is None:return None
        with self.secret_lock:
            for secret in sorted(self.secrets,key=len,reverse=True):s=s.replace(secret,'[REDACTED]')
        return s
    def redact_chunk(self,pending,text,final=False):
        """Hold a possible secret suffix until another chunk (or stream EOF)."""
        raw=pending+text
        with self.secret_lock:
            secrets=tuple(sorted(self.secrets,key=len,reverse=True));cut=len(raw)
            if not final and secrets:
                # Complete matches are emitted redacted now. Only an unmatched
                # trailing fragment which could become a secret is retained;
                # short shell prompts must not wait for a token-length buffer.
                matches=list(re.finditer('|'.join(re.escape(x) for x in secrets),raw))
                tail_start=matches[-1].end() if matches else 0
                for secret in secrets:
                    for n in range(min(len(secret)-1,len(raw)-tail_start),0,-1):
                        if raw.endswith(secret[:n]):cut=min(cut,len(raw)-n);break
            return self.redact(raw[:cut]),raw[cut:]

class SandboxCreations:
    """Persist before mutation; never repeat an uncertain Start request.

    Cross-process flock plus journal reload prevents overlapping old/new service
    processes from issuing the same operation twice. Restarted pre-SID work is
    conservatively unknown; GET only reconciles known sandbox identities.
    """
    def __init__(self,client,state):
        self.client=client;self.root=Path(state);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.journal=self.root/'sandbox-creations.private.json';self.lock_path=self.root/'sandbox-creations.lock'
        self.lock=threading.RLock();self.threads=set();self.stopping=False;self.template_deletions=None
        with self.transaction() as rows:
            for row in rows.values():
                if row['state'] in ('validating','creating') and not row.get('sandbox_id'):
                    row.update(state='unknown',reason='创建服务中断，结果待确认；不会自动重复创建',error_code='creation_interrupted',updated_at=utc())
    @contextmanager
    def transaction(self):
        with self.lock:
            fd=os.open(self.lock_path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                data=json.loads(private(self.journal).read_text()) if self.journal.exists() else {'schema':1,'operations':{}}
                if data.get('schema')!=1 or not isinstance(data.get('operations'),dict):raise Error('invalid_creation_journal',500)
                rows=data['operations']
                for rid,row in rows.items():
                    self.request_id(rid)
                    if not isinstance(row,dict) or row.get('request_id')!=rid or row.get('state') not in ('validating','creating','running','failed','unknown'):
                        raise Error('invalid_creation_journal',500)
                yield rows
                atomic(self.journal,{'schema':1,'operations':rows})
            finally:
                fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    @staticmethod
    def request_id(value):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',value):raise Error('invalid_request_id',400)
        return value
    @staticmethod
    def public(row):
        fields=('request_id','template_id','template_name','ttl_seconds','state','sandbox_id','reason','error_code',
                'created_at','updated_at','connectable','terminal_support','cpu','memory','kind','network',
                'upstream_code','upstream_message','upstream_request_id')
        return {'id':row['request_id'],**{k:row.get(k) for k in fields}}
    @staticmethod
    def fingerprint(tid,ttl):return hashlib.sha256(json.dumps({'template_id':tid,'ttl_seconds':ttl},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def templates(self):
        result=self.client.templates()
        if self.template_deletions is not None:return self.template_deletions.decorate(result)
        result['deletion_enabled']=False
        for row in result.get('templates',[]):row.update(deletable=False,deletion_id=None,deletion_state=None)
        return result
    def inventory_extra(self):
        """Fresh native view of only this console's unexpired creations.

        Tencent's E2B list can omit native-created instances. One bounded native
        request supplements it; no cached running state or secret response
        object is exposed, and absent credentials keep the old list usable.
        """
        result={'sandboxes':[],'checked_ids':[],'enabled':bool(self.client.native_enabled),'warnings':[]}
        if not self.client.native_enabled:return result
        now=dt.datetime.now(dt.timezone.utc)
        def moment(value):
            if not isinstance(value,str) or len(value)>64:return None
            try:
                parsed=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
                return parsed if parsed.tzinfo is not None else None
            except ValueError:return None
        with self.transaction() as rows:
            candidates=[]
            for record in rows.values():
                created=moment(record.get('created_at'));ttl=record.get('ttl_seconds');sid=record.get('sandbox_id')
                if (isinstance(sid,str) and ID.fullmatch(sid) and created is not None and type(ttl) is int
                        and 300<=ttl<=3600 and created<=now<created+dt.timedelta(seconds=ttl)
                        and record.get('state') in ('creating','running','unknown')):
                    candidates.append((created,dict(record)))
        candidates.sort(key=lambda pair:pair[0],reverse=True)
        selected={}
        for _,record in candidates:
            selected.setdefault(record['sandbox_id'],record)
            if len(selected)>=100:break
        if not selected:return result
        try:
            reply=self.client.native_call('DescribeSandboxInstanceList',{'InstanceIds':list(selected),'Offset':0,'Limit':100})
            instances=reply.get('InstanceSet')
            if not isinstance(instances,list) or len(instances)>100:raise Error('invalid_tencent_instance_listing')
            total=reply.get('TotalCount')
            if total is not None and (type(total) is not int or total<0):raise Error('invalid_tencent_instance_listing')
            if reply.get('NextToken') or total is not None and total>len(instances):
                result['warnings']=['native_inventory_partial']
                return result
            by_id={};duplicates=set()
            for instance in instances:
                if not isinstance(instance,dict):raise Error('invalid_tencent_instance_listing')
                sid=instance.get('InstanceId')
                if not isinstance(sid,str) or sid not in selected:
                    result['warnings'].append('native_inventory_unrequested_identity');continue
                if sid in by_id:duplicates.add(sid)
                by_id[sid]=instance
            # Only a successful native query supersedes E2B rows for these IDs.
            result['checked_ids']=list(selected)
            verified_at=utc()
            for sid,instance in by_id.items():
                record=selected[sid]
                if sid in duplicates or instance.get('ToolId')!=record['template_id']:
                    result['warnings'].append('native_inventory_identity_mismatch');continue
                if instance.get('Status')!='RUNNING':continue
                end=moment(instance.get('ExpiresAt'));started=moment(instance.get('CreateTime'))
                if end is not None and end<=now:continue
                custom=instance.get('CustomConfiguration') or {};resources=custom.get('Resources') if isinstance(custom,dict) else None
                resources=resources if isinstance(resources,dict) else {}
                def quantity(value,kind):
                    if not isinstance(value,str) or len(value)>40:return None
                    match=re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)(m|Ki|Mi|Gi|Ti)?',value)
                    if not match:return None
                    suffix=match[2] or ''
                    factors={'':Decimal(1),'m':Decimal('0.001')} if kind=='cpu' else {'':Decimal(1)/(1024*1024),'Ki':Decimal(1)/1024,'Mi':Decimal(1),'Gi':Decimal(1024),'Ti':Decimal(1024*1024)}
                    if suffix not in factors:return None
                    try:number=Decimal(match[1])*factors[suffix]
                    except InvalidOperation:return None
                    if not 0<number<1<<40:return None
                    return int(number) if number==int(number) else float(number)
                cpu=quantity(resources.get('CPU'),'cpu');memory=quantity(resources.get('Memory'),'memory')
                result['sandboxes'].append({'id':sid,'template_id':record['template_id'],'state':'running',
                    'started_at':started.isoformat() if started else None,'end_at':end.isoformat() if end else None,
                    'cpu_count':cpu,'memory_mb':memory,'source':'native-console-journal','verified_at':verified_at,
                    'terminal_support':record.get('terminal_support','unconfirmed')})
            result['warnings']=sorted(set(result['warnings']))
            return result
        except Error:
            result.update(sandboxes=[],checked_ids=[],warnings=['native_inventory_unavailable'])
            return result
    def create(self,tid,ttl,rid):
        if self.template_deletions is None:return self._create(tid,ttl,rid)
        ident(tid);integer(ttl,300,3600);self.request_id(rid)
        with self.template_deletions.guard(tid):
            with self.transaction() as rows:
                if rid in rows:
                    if rows[rid].get('payload_sha256')!=self.fingerprint(tid,ttl):raise Error('request_id_conflict',409)
                    return self.public(rows[rid])
            self.template_deletions.check_creation(tid)
            return self._create(tid,ttl,rid)
    def _create(self,tid,ttl,rid):
        ident(tid);integer(ttl,300,3600);self.request_id(rid);fingerprint=self.fingerprint(tid,ttl)
        with self.transaction() as rows:
            if rid in rows:
                if rows[rid].get('payload_sha256')!=fingerprint:raise Error('request_id_conflict',409)
                return self.public(rows[rid])
            if self.stopping:raise Error('service_stopping',503)
        # Re-read the exact ID now; stale browser catalogue cannot authorize it.
        template=self.client.template(tid)
        with self.transaction() as rows:
            if rid in rows:
                if rows[rid].get('payload_sha256')!=fingerprint:raise Error('request_id_conflict',409)
                return self.public(rows[rid])
            if self.stopping:raise Error('service_stopping',503)
            if len(rows)>=5000:raise Error('creation_journal_limit',409)
            if sum(r['state'] in ('validating','creating') for r in rows.values())>=4:raise Error('creation_limit',409)
            row={'request_id':rid,'template_id':tid,'template_name':template['name'],'ttl_seconds':ttl,
                 'payload_sha256':fingerprint,'state':'validating','sandbox_id':None,'reason':None,'error_code':None,
                 'created_at':utc(),'updated_at':utc(),'connectable':False,'submission_attempted':False,
                 **{k:template.get(k) for k in ('terminal_support','cpu','memory','kind','network')}}
            rows[rid]=row
        worker=threading.Thread(target=self._execute,args=(rid,),daemon=True)
        with self.lock:self.threads.add(worker)
        try:worker.start()
        except Exception:
            with self.lock:self.threads.discard(worker)
            self._update(rid,state='failed',reason='创建工作线程未启动，未发送创建请求',error_code='creation_worker_unavailable')
        return self.get(rid,refresh=False)
    def _update(self,rid,**values):
        with self.transaction() as rows:
            row=rows[rid];row.update(**values,updated_at=utc());return self.public(row)
    def _execute(self,rid):
        try:
            with self.transaction() as rows:
                row=rows[rid]
                if row['state']!='validating' or row.get('submission_attempted'):return
                row.update(state='creating',submission_attempted=True,updated_at=utc())
                tid,ttl=row['template_id'],row['ttl_seconds']
            token='aries-console-'+hashlib.sha256(rid.encode()).hexdigest()[:48]
            try:
                reply=self.client.start_template(tid,ttl,token)
                instance=reply.get('Instance') if isinstance(reply,dict) else None
                sid=instance.get('InstanceId') if isinstance(instance,dict) else None
                ident(sid)
                # Start has allocated something: persist SID before any follow-up.
                self._update(rid,sandbox_id=sid,state='creating')
            except Exception as exc:
                definite=isinstance(exc,NativeError) and not exc.ambiguous
                self._update(rid,state='failed' if definite else 'unknown',
                             reason=('腾讯创建失败：'+getattr(exc,'upstream_code','')+' · '+getattr(exc,'upstream_message','')) if definite and getattr(exc,'upstream_code',None) else '腾讯 API 明确拒绝创建' if definite else '本次结果尚未返回，可继续创建新的沙箱；原请求记录保留',
                             error_code=exc.code if isinstance(exc,Error) else 'creation_result_unconfirmed',
                             upstream_code=getattr(exc,'upstream_code',None),upstream_message=getattr(exc,'upstream_message',None),
                             upstream_request_id=getattr(exc,'upstream_request_id',None))
                return
            self.get(rid,refresh=True)
        except Exception:
            # The persisted attempted bit is authoritative after any crash or
            # storage failure. Never recover by issuing another Start request.
            try:self._update(rid,state='unknown',reason='创建状态待核对；不会自动重复创建',error_code='creation_result_unconfirmed')
            except Exception:pass
        finally:
            with self.lock:self.threads.discard(threading.current_thread())
    def get(self,rid,refresh=True):
        self.request_id(rid)
        with self.transaction() as rows:
            if rid not in rows:raise Error('creation_not_found',404)
            current=dict(rows[rid])
        sid=current.get('sandbox_id')
        if not refresh or not sid or current['state']=='failed':return self.public(current)
        try:
            instance=self.client.native_instance(sid)
            if instance.get('ToolId')!=current['template_id']:
                return self._update(rid,state='unknown',connectable=False,reason='创建后的模板身份不匹配，请人工核对',error_code='created_template_mismatch')
            state=instance.get('Status')
            if state=='RUNNING':
                available=self.client.terminal_available(sid,current['template_id'])
                return self._update(rid,state='running',connectable=available,error_code=None,
                                    reason=None if available else '沙箱已运行；终端连接能力待确认，可刷新查询')
            if state in ('STARTING','PENDING','CREATING'):
                return self._update(rid,state='creating',connectable=False,reason='腾讯正在启动沙箱',error_code=None)
            if state in ('FAILED','STOPPED','STOPPING','DELETING','TERMINATED'):
                return self._update(rid,state='failed',connectable=False,reason='沙箱未处于运行态：'+state,error_code='created_sandbox_not_running')
            return self._update(rid,state='unknown',connectable=False,reason='腾讯返回的实例状态尚未确认',error_code='created_sandbox_state_unconfirmed')
        except Error as exc:
            return self._update(rid,state='unknown',connectable=False,reason='暂未查证创建后的实例状态；不会自动重复创建',error_code=exc.code)
    def shutdown(self,timeout=20):
        with self.lock:self.stopping=True;threads=list(self.threads)
        end=time.monotonic()+timeout
        for thread in threads:thread.join(max(0,end-time.monotonic()))

class TemplateDeletions:
    """Explicit account-tool deletion, single submission and read-only recovery.

    Native DeleteSandboxTool has no idempotency token. Persisting an attempt
    before the call means timeout/restart can only query, never automatically
    send Delete again. A common template lock serializes local Start reservations.
    """
    STATES=('validating','deleting','deleted','failed','unknown')
    BLOCKING=('validating','deleting','deleted','unknown')
    def __init__(self,client,state,creations=None):
        self.client=client;self.creations=creations;self.root=Path(state)
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.journal=self.root/'template-deletions.private.json';self.lock_path=self.root/'template-deletions.lock'
        self.lock=threading.RLock();self.threads=set();self.stopping=False
        with self.transaction() as rows:
            for row in rows.values():
                if row['state'] in ('validating','deleting'):
                    # The fsynced attempt bit precedes the only Delete call.
                    # A definite False proves no mutation was sent, so do not
                    # leave a permanent unknown lock after a validation crash.
                    before=row.get('submission_attempted') is False
                    row.update(state='failed' if before else 'unknown',
                               reason='服务在提交前中断，未发送删除请求；可重新确认后操作' if before else '模板删除服务中断；仅查询状态，不自动重复删除',
                               error_code='template_deletion_interrupted_before_submit' if before else 'template_deletion_interrupted',updated_at=utc())
        if creations is not None:creations.template_deletions=self
    @contextmanager
    def guard(self,tid):
        ident(tid)
        path=self.root/('template-operation-'+hashlib.sha256(tid.encode()).hexdigest()+'.lock')
        fd=os.open(path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
        try:fcntl.flock(fd,fcntl.LOCK_EX);yield
        finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    @contextmanager
    def transaction(self,write=True):
        with self.lock:
            fd=os.open(self.lock_path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                data=json.loads(private(self.journal).read_text()) if self.journal.exists() else {'schema':1,'operations':{}}
                if not isinstance(data,dict) or data.get('schema')!=1 or not isinstance(data.get('operations'),dict):
                    raise Error('invalid_template_deletion_journal',500)
                rows=data['operations']
                for rid,row in rows.items():
                    SandboxCreations.request_id(rid)
                    if (not isinstance(row,dict) or row.get('request_id')!=rid or row.get('state') not in self.STATES
                            or not isinstance(row.get('template_id'),str) or not ID.fullmatch(row['template_id'])):
                        raise Error('invalid_template_deletion_journal',500)
                yield rows
                if write:
                    atomic(self.journal,{'schema':1,'operations':rows})
                    directory=os.open(self.root,os.O_RDONLY)
                    try:os.fsync(directory)
                    finally:os.close(directory)
            finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    @staticmethod
    def public(row):
        fields=('request_id','template_id','template_name','state','reason','error_code','created_at','updated_at','blocking_instances')
        return {'id':row['request_id'],**{k:row.get(k) for k in fields},'error':row.get('error_code')}
    def states(self):
        with self.transaction(write=False) as rows:
            result={}
            for row in rows.values():
                old=result.get(row['template_id'])
                # A blocked/confirmed operation always wins over older failed attempts.
                if old is None or old['state'] not in self.BLOCKING or row['state'] in self.BLOCKING:
                    result[row['template_id']]=self.public(row)
            return result
    def decorate(self,catalogue):
        catalogue=dict(catalogue);catalogue['deletion_enabled']=bool(self.client.native_enabled and not self.stopping)
        states=self.states();items=[]
        for original in catalogue.get('templates',[]):
            row=dict(original);op=states.get(row.get('id'))
            row.update(deletion_id=op['id'] if op else None,deletion_state=op['state'] if op else None)
            if not catalogue['deletion_enabled']:row.update(deletable=False,deletion_reason='模板删除服务不可用')
            if op and op['state'] in self.BLOCKING:
                row.update(deletable=False,creatable=False,connectable=False,
                           deletion_reason='模板已删除' if op['state']=='deleted' else '模板删除结果待确认，请查询原操作')
            items.append(row)
        catalogue['templates']=items;return catalogue
    def check_creation(self,tid):
        row=self.states().get(tid)
        if row and row['state'] in self.BLOCKING:
            raise Error('template_already_deleted' if row['state']=='deleted' else 'template_deletion_in_progress',409)
    def _update(self,rid,**values):
        with self.transaction() as rows:
            row=rows[rid]
            if row['state']=='deleted' and values.get('state','deleted')!='deleted':return self.public(row)
            row.update(**values,updated_at=utc());return self.public(row)
    @staticmethod
    def identity(raw):
        custom=raw.get('CustomConfiguration') or {}
        identity={k:raw.get(k) for k in ('ToolId','ToolType','CreateTime','CreatedAt')}
        identity['image']=custom.get('Image') if isinstance(custom,dict) else None
        return hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def create(self,tid,confirm,rid):
        ident(tid);ident(confirm);SandboxCreations.request_id(rid)
        if tid!=confirm:raise Error('template_confirmation_mismatch',400)
        with self.guard(tid):
            with self.transaction(write=False) as rows:
                if rid in rows:
                    if rows[rid]['template_id']!=tid:raise Error('request_id_conflict',409)
                    return self.public(rows[rid])
            if not self.client.native_enabled:raise Error('tencent_template_deletion_credentials_unavailable',503)
            if self.stopping:raise Error('service_stopping',503)
            self.check_creation(tid)
            if self.creations is not None:
                with self.creations.transaction() as rows:
                    # An unresolved historical Start must not block deletion forever.
                    # The worker queries current provider instances before Delete;
                    # active or unknown cloud instances still prevent deletion.
                    if any(r.get('template_id')==tid and r.get('state') in ('validating','creating') for r in rows.values()):
                        raise Error('template_creation_in_progress',409)
            with self.transaction() as rows:
                if rid in rows:
                    if rows[rid]['template_id']!=tid:raise Error('request_id_conflict',409)
                    return self.public(rows[rid])
                if len(rows)>=5000:raise Error('template_deletion_journal_limit',409)
                if sum(r['state'] in ('validating','deleting') for r in rows.values())>=4:raise Error('template_deletion_limit',409)
                rows[rid]={'request_id':rid,'template_id':tid,'template_name':None,'state':'validating',
                           'created_at':utc(),'updated_at':utc(),'reason':'正在核对账号模板及关联实例',
                           'error_code':None,'blocking_instances':[],'identity_verified':False,'submission_attempted':False}
        worker=threading.Thread(target=self._execute,args=(rid,),daemon=True)
        with self.lock:self.threads.add(worker)
        try:worker.start()
        except Exception:
            with self.lock:self.threads.discard(worker)
            self._update(rid,state='failed',reason='删除线程未启动，未发送请求',error_code='template_deletion_worker_unavailable')
        return self.get(rid,refresh=False)
    def _execute(self,rid):
        try:
            with self.transaction(write=False) as rows:
                current=dict(rows[rid])
                if current['state']!='validating' or current.get('submission_attempted'):return
            tid=current['template_id']
            try:
                raw=self.client.template_record(tid)
                if raw is None:raise Error('tencent_template_not_found',404)
                template=self.client.template_public(raw)
                if not template['deletable']:raise Error('template_not_deletable',409)
                self._update(rid,template_name=template['name'])
                blockers=self.client.template_instances(tid)
                if blockers:
                    self._update(rid,state='failed',reason='模板仍有关联活动或状态不明实例；未删除，也未停止任何实例',
                                 error_code='template_has_active_instances',blocking_instances=blockers[:100])
                    return
                # Do not trust an old catalogue or a template changed during pagination.
                checked=self.client.template_record(tid)
                if checked is None or self.identity(raw)!=self.identity(checked):raise Error('tencent_template_identity_mismatch',409)
                if not self.client.template_public(checked)['deletable']:raise Error('template_not_deletable',409)
            except Exception as exc:
                self._update(rid,state='failed',reason='模板身份或关联实例核对未通过，未发送删除请求',
                             error_code=exc.code if isinstance(exc,Error) else 'template_deletion_preflight_failed')
                return
            with self.transaction() as rows:
                row=rows[rid]
                if row['state']!='validating' or row.get('submission_attempted'):return
                row.update(identity_verified=True,identity_sha256=self.identity(raw),submission_attempted=True,
                           state='deleting',updated_at=utc(),reason='删除已提交，等待腾讯核实模板消失',error_code=None)
            try:
                reply=self.client.delete_template(tid)
                request=reply.get('RequestId') if isinstance(reply,dict) else None
                if not isinstance(request,str) or not ID.fullmatch(request):raise NativeError('template_delete_response_unconfirmed',ambiguous=True)
                self._update(rid,provider_request_id=request,submission_accepted=True)
            except Exception as exc:
                definite=isinstance(exc,NativeError) and not exc.ambiguous
                self._update(rid,state='failed' if definite else 'unknown',
                             reason='腾讯 API 明确拒绝删除；模板或关联实例可能已变化' if definite else '删除响应未确认；仅查询状态，不重复删除',
                             error_code=exc.code if isinstance(exc,Error) else 'template_deletion_unconfirmed')
                return
            self.get(rid)
        except Exception:
            try:self._update(rid,state='unknown',reason='模板删除状态待核实；不会自动重发',error_code='template_deletion_unconfirmed')
            except Exception:pass
        finally:
            with self.lock:self.threads.discard(threading.current_thread())
    def get(self,rid,refresh=True):
        SandboxCreations.request_id(rid)
        with self.transaction(write=False) as rows:
            if rid not in rows:raise Error('template_deletion_not_found',404)
            current=dict(rows[rid])
        if not refresh or current['state'] in ('validating','deleted','failed'):return self.public(current)
        if current.get('submission_attempted') is False:
            return self._update(rid,state='failed',reason='服务在提交前中断，未发送删除请求；可重新确认后操作',
                                error_code='template_deletion_interrupted_before_submit')
        try:
            raw=self.client.template_record(current['template_id'])
            if not current.get('identity_verified') or not current.get('submission_attempted'):
                return self._update(rid,state='unknown',reason='服务在提交前中断，不能确认删除；不会自动发送请求',error_code='template_deletion_interrupted')
            if raw is None:
                return self._update(rid,state='deleted',reason='腾讯原生账号查询已确认模板消失；未停止实例，也未删除镜像',error_code=None)
            if self.identity(raw)!=current.get('identity_sha256'):raise Error('tencent_template_identity_mismatch',409)
            state=self.client.template_public(raw)['status']
            if state=='DELETING' or current.get('submission_accepted'):
                return self._update(rid,state='deleting',reason='腾讯仍能查到模板，继续等待删除完成；不重发请求',error_code=None)
            return self._update(rid,state='unknown',reason='模板仍存在，删除结果未确认；仅查询，不自动重试',error_code='template_deletion_unconfirmed')
        except Exception as exc:
            return self._update(rid,state='unknown',reason='暂时无法完整核实模板是否删除；不会自动重发',
                                error_code=exc.code if isinstance(exc,Error) else 'template_deletion_query_unconfirmed')
    def shutdown(self,timeout=20):
        with self.lock:self.stopping=True;threads=list(self.threads)
        deadline=time.monotonic()+timeout
        for thread in threads:thread.join(max(0,deadline-time.monotonic()))

class SandboxDeletions:
    """One durable Stop request per confirmed SID; GET only reconciles.

    Stop releases an instance, not its template or historical control-plane
    record. A lost reply/restart never triggers an automatic repeat. Only a
    fresh, identity-checked native STOPPED confirms successful release.
    """
    STATES=('validating','stopping','stopped','failed','unknown')
    BLOCKING=('validating','stopping','stopped','unknown')
    def __init__(self,client,state,terminals=None):
        self.client=client;self.terminals=terminals;self.root=Path(state)
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.journal=self.root/'sandbox-deletions.private.json';self.lock_path=self.root/'sandbox-deletions.lock'
        self.lock=threading.RLock();self.threads=set();self.stopping=False
        with self.transaction() as rows:
            for row in rows.values():
                if row['state'] in ('validating','stopping'):
                    row.update(state='unknown',reason='删除服务中断，需查询停止结果；不会自动重复发送停止请求',
                               error_code='deletion_interrupted',updated_at=utc())
        if terminals is not None:terminals.deletions=self
    @contextmanager
    def transaction(self,write=True):
        with self.lock:
            fd=os.open(self.lock_path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                data=json.loads(private(self.journal).read_text()) if self.journal.exists() else {'schema':1,'operations':{}}
                if not isinstance(data,dict) or data.get('schema')!=1 or not isinstance(data.get('operations'),dict):
                    raise Error('invalid_deletion_journal',500)
                rows=data['operations']
                for rid,row in rows.items():
                    SandboxCreations.request_id(rid)
                    if (not isinstance(row,dict) or row.get('request_id')!=rid or row.get('state') not in self.STATES
                            or not isinstance(row.get('sandbox_id'),str) or not ID.fullmatch(row['sandbox_id'])):
                        raise Error('invalid_deletion_journal',500)
                yield rows
                if write:atomic(self.journal,{'schema':1,'operations':rows})
            finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    @staticmethod
    def public(row):
        fields=('request_id','sandbox_id','state','reason','error_code','created_at','updated_at','terminal_closed')
        return {'id':row['request_id'],**{k:row.get(k) for k in fields},'error':row.get('error_code')}
    def states(self):
        with self.transaction(write=False) as rows:
            result={}
            for row in rows.values():
                if row['state'] in self.BLOCKING:result[row['sandbox_id']]=self.public(row)
            return result
    def check_terminal(self,sid):
        current=self.states().get(sid)
        if current is not None:raise Error('sandbox_stopped' if current['state']=='stopped' else 'sandbox_deletion_pending',409)
    def _update(self,rid,**values):
        with self.transaction() as rows:
            row=rows[rid]
            # Concurrent GETs can finish out of order; stale RUNNING may never
            # replace a confirmed STOPPED result.
            if row['state']=='stopped' and values.get('state','stopped')!='stopped':return self.public(row)
            row.update(**values,updated_at=utc());return self.public(row)
    def _identity(self,instance,sid,expected=None):
        if not isinstance(instance,dict) or instance.get('InstanceId')!=sid:
            raise Error('sandbox_identity_mismatch',409)
        tid=instance.get('ToolId')
        if not isinstance(tid,str) or not ID.fullmatch(tid):raise Error('sandbox_template_identity_unconfirmed',409)
        if expected:
            if expected.get('template_id') and tid!=expected['template_id']:raise Error('sandbox_template_identity_mismatch',409)
            created=expected.get('native_created_at')
            if created and instance.get('CreateTime')!=created:raise Error('sandbox_creation_identity_mismatch',409)
        return tid
    def create(self,sid,confirm,rid):
        ident(sid);ident(confirm);SandboxCreations.request_id(rid)
        if sid!=confirm:raise Error('sandbox_confirmation_mismatch',400)
        # Use the same lock order as Terminals.open: terminal lock -> journal.
        # An in-flight PTY opening is not safe to freeze halfway through.
        terminal_lock=self.terminals.lock if self.terminals is not None else self.lock
        with terminal_lock:
            with self.transaction() as rows:
                if rid in rows:
                    if rows[rid]['sandbox_id']!=sid:raise Error('request_id_conflict',409)
                    return self.public(rows[rid])
                if not self.client.native_enabled:raise Error('tencent_deletion_credentials_unavailable',503)
                if self.stopping:raise Error('service_stopping',503)
                for row in rows.values():
                    if row['sandbox_id']==sid and row['state'] in self.BLOCKING:
                        raise Error('sandbox_already_stopped' if row['state']=='stopped' else 'sandbox_deletion_in_progress',409)
                if self.terminals is not None and any(s['sid']==sid and s['state']=='opening' for s in self.terminals.sessions.values()):
                    raise Error('terminal_opening',409)
                if len(rows)>=5000:raise Error('deletion_journal_limit',409)
                if sum(r['state'] in ('validating','stopping') for r in rows.values())>=4:raise Error('deletion_limit',409)
                rows[rid]={'request_id':rid,'sandbox_id':sid,'state':'validating','created_at':utc(),'updated_at':utc(),
                           'reason':'正在核对腾讯实例身份','error_code':None,'terminal_closed':False,
                           'submission_attempted':False,'identity_verified':False}
        worker=threading.Thread(target=self._execute,args=(rid,),daemon=True)
        with self.lock:self.threads.add(worker)
        try:worker.start()
        except Exception:
            with self.lock:self.threads.discard(worker)
            self._update(rid,state='failed',reason='删除工作线程未启动，未发送停止请求',error_code='deletion_worker_unavailable')
        return self.get(rid,refresh=False)
    def _confirmed_stopped(self,rid):
        result=self._update(rid,state='stopped',reason='腾讯已确认停止并释放；平台历史记录可能仍保留',error_code=None)
        if self.terminals is not None:
            try:
                self.terminals.sandbox_stopped(result['sandbox_id'])
                result=self._update(rid,terminal_closed=True)
            except Exception:
                # Cloud release remains true; retry only local session cleanup.
                result=self._update(rid,terminal_closed=False,reason='腾讯已确认停止；本地终端状态待再次清理',error_code='terminal_cleanup_pending')
        return result
    def _execute(self,rid):
        attempted=False
        try:
            with self.transaction() as rows:
                current=dict(rows[rid])
                if current['state']!='validating' or current.get('submission_attempted'):return
            sid=current['sandbox_id']
            try:
                instance=self.client.native_instance(sid);tid=self._identity(instance,sid)
                state=instance.get('Status')
                if state not in ('RUNNING','PAUSED','STOPPING','STOPPED'):raise Error('sandbox_state_not_deletable',409)
                created=text_field(instance.get('CreateTime'),64)
            except Exception as exc:
                self._update(rid,state='failed',reason='腾讯实例身份或状态未通过核对，未发送停止请求',
                             error_code=exc.code if isinstance(exc,Error) else 'deletion_preflight_failed')
                return
            with self.transaction() as rows:
                row=rows[rid]
                if row['state']!='validating' or row.get('submission_attempted'):return
                row.update(template_id=tid,native_created_at=created,identity_verified=True,
                           state='stopping',updated_at=utc(),reason='等待腾讯确认停止并释放',error_code=None)
                if state in ('RUNNING','PAUSED'):
                    row['submission_attempted']=True;attempted=True
            if state=='STOPPED':self._confirmed_stopped(rid);return
            if attempted:
                try:
                    reply=self.client.stop_instance(sid)
                    request=reply.get('RequestId') if isinstance(reply,dict) else None
                    if not isinstance(request,str) or not ID.fullmatch(request):raise NativeError('stop_response_unconfirmed',ambiguous=True)
                    self._update(rid,provider_request_id=request,submission_accepted=True)
                except Exception as exc:
                    definite=isinstance(exc,NativeError) and not exc.ambiguous
                    self._update(rid,state='failed' if definite else 'unknown',
                                 reason='腾讯 API 明确拒绝停止请求' if definite else '停止请求结果待核对；只查询状态，不自动重发',
                                 error_code=exc.code if isinstance(exc,Error) else 'deletion_result_unconfirmed')
                    return
            self.get(rid)
        except Exception:
            try:self._update(rid,state='unknown',reason='停止状态待核对；不会自动重复发送停止请求',error_code='deletion_result_unconfirmed')
            except Exception:pass
        finally:
            with self.lock:self.threads.discard(threading.current_thread())
    def get(self,rid,refresh=True):
        SandboxCreations.request_id(rid)
        with self.transaction(write=False) as rows:
            if rid not in rows:raise Error('deletion_not_found',404)
            current=dict(rows[rid])
        if not refresh or current['state'] in ('validating','failed'):return self.public(current)
        if current['state']=='stopped':
            return self._confirmed_stopped(rid) if not current.get('terminal_closed') and self.terminals is not None else self.public(current)
        try:
            instance=self.client.native_instance(current['sandbox_id']);self._identity(instance,current['sandbox_id'],current)
            if not current.get('identity_verified'):
                # A restart before preflight/attempt is uncertain locally. GET
                # can confirm an already-stopped SID but must never send Stop.
                if instance.get('Status')!='STOPPED':
                    return self._update(rid,state='unknown',reason='删除服务在提交前中断；未确认停止，不会自动发请求',error_code='deletion_interrupted')
            state=instance.get('Status')
            if state=='STOPPED':return self._confirmed_stopped(rid)
            if state in ('STOP_FAILED','STOPPING_FAILED'):
                return self._update(rid,state='failed',reason='腾讯报告停止失败，请检查实例状态后人工重试',error_code='sandbox_stop_failed')
            if state=='STOPPING':
                return self._update(rid,state='stopping',reason='腾讯正在停止实例',error_code=None)
            if state in ('RUNNING','PAUSED') and current['state']=='stopping' and current.get('submission_accepted'):
                return self._update(rid,state='stopping',reason='停止请求已受理，等待腾讯确认；不会重复发送',error_code=None)
            return self._update(rid,state='unknown',reason='腾讯尚未确认停止；仅查询状态，不自动重发',error_code='sandbox_stop_unconfirmed')
        except Exception as exc:
            return self._update(rid,state='unknown',reason='暂时无法核实腾讯停止结果；不会自动重发',
                                error_code=exc.code if isinstance(exc,Error) else 'deletion_query_unconfirmed')
    def shutdown(self,timeout=20):
        with self.lock:self.stopping=True;threads=list(self.threads)
        deadline=time.monotonic()+timeout
        for thread in threads:thread.join(max(0,deadline-time.monotonic()))

class Terminals:
    def __init__(self,client,state):
        self.client=client;self.root=Path(state);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.lock=threading.RLock();self.sessions={};self.stopping=False;self.creating=0;self.deletions=None
        p=self.root/'sessions.private.json'
        if p.exists():
            for record in json.loads(private(p).read_text()).get('sessions',[]):
                if record['state'] in ('opening','running','unknown'):
                    ident(record['id']);ident(record['sid'])
                    if record.get('marker')!=record['id']:raise Error('invalid_terminal_journal',500)
                    if record.get('pid') is not None:integer(record['pid'],1,1<<31)
                    record.update(state='unknown',data='',pending='',base=0,last_used=time.monotonic(),exit_code=None,op_lock=threading.RLock())
                    self.sessions[record['id']]=record
        self.save()
    def save(self):
        with self.lock:
            atomic(self.root/'sessions.private.json',{'sessions':[{k:s.get(k) for k in ('id','sid','state','pid','created_at','marker','reason')} for s in self.sessions.values() if s['state']!='closed']})
    def inventory(self,cursor='',supplement=None):
        result=self.client.list(cursor)
        if supplement is not None:
            # Fresh native rows supersede this console's corresponding E2B
            # rows, including omissions/stopped instances. No duplicate SID.
            checked=set(supplement.get('checked_ids',[]));merged={}
            for row in result['sandboxes']:
                if row['id'] not in checked:merged.setdefault(row['id'],row)
            for row in supplement.get('sandboxes',[]):merged[row['id']]=row
            result['sandboxes']=list(merged.values())
            result['native_inventory']={'enabled':supplement.get('enabled',False),'queried':len(checked),
                                        'included':len(supplement.get('sandboxes',[])),'warnings':supplement.get('warnings',[])}
        with self.lock:
            deletion_states=self.deletions.states() if self.deletions is not None else {}
            for row in result['sandboxes']:
                session=next((s for s in self.sessions.values() if s['sid']==row['id'] and s['state'] in ('opening','running','unknown')),None)
                row['connectable']=row['state']=='running' and not session
                if session:
                    row['terminal_state']=session['state'];row['terminal_id']=session['id'];row['terminal_reason']=session.get('reason')
                deletion=deletion_states.get(row['id'])
                if deletion:
                    row.update(connectable=False,deletion_id=deletion['id'],deletion_state=deletion['state'])
        return result
    def open(self,sid,cols=100,rows=30):
        ident(sid);integer(cols,20,400);integer(rows,5,200)
        with self.lock:
            if self.stopping:raise Error('service_stopping',503)
            if self.deletions is not None:self.deletions.check_terminal(sid)
            if self.creating>=8:raise Error('terminal_limit',409)
            old=next((s for s in self.sessions.values() if s['sid']==sid and s['state'] in ('opening','running','unknown')),None)
            if old:
                if old['state']=='running':return self.public(old)
                raise Error('terminal_state_unconfirmed' if old['state']=='unknown' else 'terminal_opening',409)
            if sum(s['state']!='closed' for s in self.sessions.values())>=8:raise Error('terminal_limit',409)
            # Remove closed output buffers on the next new session.
            self.sessions={k:s for k,s in self.sessions.items() if s['state']!='closed'}
            tid='tencent-'+uuid.uuid4().hex;s={'id':tid,'sid':sid,'state':'opening','data':'','pending':'','base':0,'pid':None,'created_at':utc(),'last_used':time.monotonic(),'exit_code':None,'marker':tid,'op_lock':threading.RLock()}
            self.sessions[tid]=s;self.save()
        with s['op_lock']:
            attempted=False
            try:
                box=self.client.connect(sid)
                from e2b.sandbox.commands.command_handle import PtySize
                with self.lock:
                    if self.stopping:raise Error('service_stopping',503)
                    if self.deletions is not None:self.deletions.check_terminal(sid)
                attempted=True
                handle=self.create_pty(s,box,PtySize(cols=cols,rows=rows))
                with self.lock:s.update(box=box,handle=handle,pid=handle.pid,state='running');self.save()
                threading.Thread(target=self.pump,args=(s,),daemon=True).start()
                with self.lock:stopping=self.stopping
                if stopping:
                    self.close(tid)
                    raise Error('service_stopping',503)
                return self.public(s)
            except Exception as e:
                with self.lock:
                    if s['state']!='closed':
                        s['state']='unknown' if attempted else 'closed'
                        s['reason']='terminal_open_unconfirmed' if attempted else 'connect_failed'
                    self.save()
                if isinstance(e,Error):raise
                raise Error('terminal_open_unconfirmed' if attempted else 'terminal_connect_failed') from None
    def create_pty(self,s,box,size):
        # SDK 2.58 ignores request_timeout on create: the stream's 3600-second
        # timeout also covers its opening handshake. Never repeat this mutation
        # after a short browser wait; retain an unknown session and reconcile any
        # late handle using its marker before terminating only that PTY.
        ready=threading.Event();guard=threading.Lock();result={'abandoned':False}
        with self.lock:self.creating+=1
        def worker():
            try:
                try:
                    handle=box.pty.create(size,user='root',cwd='/',envs={'ARIES_TENCENT_TERMINAL_SESSION':s['id']},timeout=3600,request_timeout=15)
                    integer(handle.pid,1,1<<31);outcome={'handle':handle}
                except Exception as error:outcome={'error':error}
                with guard:
                    abandoned=result['abandoned']
                    if not abandoned:result.update(outcome);ready.set()
                if abandoned and 'handle' in outcome:
                    with s['op_lock']:
                        with self.lock:
                            s.update(box=box,handle=outcome['handle'],pid=outcome['handle'].pid)
                            if s['state']!='closed':s.update(state='unknown',reason='terminal_open_unconfirmed')
                            self.save()
                        threading.Thread(target=self.pump,args=(s,),daemon=True).start()
                        try:self.close(s['id'])
                        except Exception:pass
            finally:
                with self.lock:self.creating-=1
        try:threading.Thread(target=worker,daemon=True).start()
        except Exception:
            with self.lock:self.creating-=1
            raise
        ready.wait(CREATE_WAIT_SECONDS)
        with guard:
            if not ready.is_set():
                result['abandoned']=True
                raise Error('terminal_open_unconfirmed')
            if 'error' in result:raise result['error']
            return result['handle']
    def public(self,s):return {'id':s['id'],'sandbox_id':s['sid'],'state':s['state'],'cursor':0}
    def append(self,s,text,final=False):
        with self.lock:
            visible,s['pending']=self.client.redact_chunk(s.get('pending',''),text,final)
            s['data']+=visible
            if len(s['data'])>MAX_OUTPUT:n=len(s['data'])-MAX_OUTPUT;s['base']+=n;s['data']=s['data'][n:]
    def pump(self,s):
        dec=codecs.getincrementaldecoder('utf-8')('replace');handle=s['handle']
        terminal_state='unknown';exit_code=None
        try:
            r=handle.wait(on_pty=lambda b:self.append(s,dec.decode(b)),on_stdout=lambda t:self.append(s,t),on_stderr=lambda t:self.append(s,t))
            exit_code=r.exit_code
            if type(exit_code) is not int:raise Error('terminal_exit_unconfirmed')
            terminal_state='closed'
        except Exception as e:
            exit_code=getattr(e,'exit_code',None)
            if type(exit_code) is int:terminal_state='closed'
            self.append(s,'\r\n[终端输出流已结束]\r\n')
        finally:
            # Publish stream EOF only after its final bytes are visible. Otherwise
            # the polling browser can stop on closed before fetching the tail.
            with self.lock:
                self.append(s,dec.decode(b'',final=True),final=True)
                s['exit_code']=exit_code if type(exit_code) is int else None
                s['state']='closed' if s.get('kill_confirmed') else terminal_state
                s['reason']='stream_disconnected' if s['state']=='unknown' else None
                s.pop('handle',None)
                if s['state']=='closed':s.pop('box',None)
                self.save()
    def get(self,tid,running=False):
        ident(tid)
        with self.lock:
            s=self.sessions.get(tid)
            if not s:raise Error('terminal_not_found',404)
            if running and s['state']!='running':raise Error('terminal_not_running',409)
            if running and self.deletions is not None:self.deletions.check_terminal(s['sid'])
            s['last_used']=time.monotonic();return s
    def read(self,tid,cursor=0):
        integer(cursor,0,1<<50);s=self.get(tid)
        with self.lock:
            available=s['base']+len(s['data'])
            if cursor>available:raise Error('invalid_cursor',400)
            start=max(cursor,s['base']);end=min(available,start+65536)
            return {'id':tid,'sandbox_id':s['sid'],'state':s['state'],'output':s['data'][start-s['base']:end-s['base']],'cursor':end,'truncated':cursor<s['base'],'closed':s['state'] not in ('opening','running') and end==available,'exit_code':s['exit_code']}
    def write(self,tid,data):
        if not isinstance(data,str) or len(data.encode())>65536:raise Error('invalid_terminal_input',400)
        s=self.get(tid)
        with s['op_lock']:
            self.get(tid,True)
            try:s['box'].pty.send_stdin(s['pid'],data.encode(),request_timeout=15)
            except Exception:raise Error('terminal_input_unconfirmed') from None
        return {'ok':True}
    def resize(self,tid,cols,rows):
        integer(cols,20,400);integer(rows,5,200);s=self.get(tid)
        from e2b.sandbox.commands.command_handle import PtySize
        with s['op_lock']:
            self.get(tid,True)
            try:s['box'].pty.resize(s['pid'],PtySize(cols=cols,rows=rows),request_timeout=15)
            except Exception:raise Error('terminal_resize_failed') from None
        return {'ok':True}
    def close(self,tid):
        s=self.get(tid)
        # Serialize close with open/input/resize. In particular, two DELETEs
        # cannot both inspect and then signal a PID which might be reused.
        with s['op_lock']:
            with self.lock:
                if s['state']=='closed':return {'ok':True,'state':'closed'}
                if s['state']=='opening':raise Error('terminal_opening',409)
                if self.deletions is not None:self.deletions.check_terminal(s['sid'])
            try:
                box=s.get('box')
                if box is None:
                    try:box=self.client.connect(s['sid'])
                    except Error as e:
                        if e.code!='sandbox_not_found':raise
                        with self.lock:s.update(kill_confirmed=True,state='closed',reason=None);self.save()
                        return {'ok':True,'state':'closed'}
                processes=box.commands.list(request_timeout=15)
                if not isinstance(processes,(list,tuple)):raise Error('terminal_process_list_unconfirmed')
                matches=[];at_pid=None
                for process in processes:
                    pid=getattr(process,'pid',None);envs=getattr(process,'envs',None)
                    if type(pid) is not int or pid<=0:raise Error('terminal_process_list_unconfirmed')
                    if pid==s.get('pid'):at_pid=process
                    if isinstance(envs,dict) and envs.get('ARIES_TENCENT_TERMINAL_SESSION')==s['marker']:matches.append(process)
                if s.get('pid'):
                    if at_pid is None:result=False
                    elif (not isinstance(getattr(at_pid,'envs',None),dict) or
                          at_pid.envs.get('ARIES_TENCENT_TERMINAL_SESSION')!=s['marker']):raise Error('terminal_identity_unconfirmed',409)
                    else:result=box.pty.kill(s['pid'],request_timeout=15)
                else:
                    # A create whose response was lost may still be in flight.
                    # No matching process in one snapshot is NOT proof of absence.
                    if len(matches)!=1:raise Error('terminal_identity_unconfirmed',409)
                    with self.lock:s['pid']=matches[0].pid;self.save()
                    result=box.pty.kill(s['pid'],request_timeout=15)
                if type(result) is not bool:raise Error('terminal_close_unconfirmed')
            except Exception as e:
                with self.lock:
                    if s['state']!='closed':s.update(state='unknown',reason='terminal_close_unconfirmed')
                    self.save()
                if isinstance(e,Error):raise
                raise Error('terminal_close_unconfirmed') from None
            with self.lock:s.update(kill_confirmed=True,state='closed',reason=None);self.save()
            return {'ok':True,'state':'closed'}
    def sandbox_stopped(self,sid):
        """Mark only this console's sessions closed after native STOPPED.

        The guest is already released. Do not reconnect, resume, or send a kill
        to a stale PID; a late output-pump EOF honors kill_confirmed.
        """
        ident(sid)
        with self.lock:
            for session in self.sessions.values():
                if session['sid']==sid:
                    session.update(kill_confirmed=True,state='closed',reason='sandbox_stopped')
                    session.pop('box',None)
            self.save()
    def reap_idle(self):
        with self.lock:ids=[s['id'] for s in self.sessions.values() if s['state']=='running' and time.monotonic()-s['last_used']>600]
        for tid in ids:
            try:self.close(tid)
            except Exception:pass
    def shutdown(self):
        with self.lock:self.stopping=True;ids=list(self.sessions)
        for tid in ids:
            try:self.close(tid)
            except Exception:pass
        self.save()

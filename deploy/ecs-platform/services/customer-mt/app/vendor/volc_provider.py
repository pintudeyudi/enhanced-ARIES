"""Fixed-endpoint veFaaS terminals and durable template-based creation."""
from __future__ import annotations
import codecs, datetime as dt, fcntl, hashlib, http.client, json, os, queue, re, ssl, threading, time, uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

API='https://api.vefaas-e2b.sandbox-cn-beijing.volcapig.com'
HOST='api.vefaas-e2b.sandbox-cn-beijing.volcapig.com'
DOMAIN='vefaas-e2b.sandbox-cn-beijing.volcapig.com'
ID=re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
MAX_OUTPUT=2<<20
CREATE_WAIT_SECONDS=15
TTL={'min':300,'max':3600,'default':1800}
INVENTORY_DETAIL_LIMIT=4
INVENTORY_CANDIDATE_LIMIT=32
INVENTORY_DETAIL_WAIT_SECONDS=16

def utc():return dt.datetime.now(dt.timezone.utc).isoformat()
class Error(Exception):
    def __init__(self,code,status=502):self.code,self.status=code,status;super().__init__(code)
class CreationError(Error):
    def __init__(self,code,status=502,ambiguous=True):
        super().__init__(code,status);self.ambiguous=ambiguous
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
    if not isinstance(v,str) or len(v)>limit or any(ord(c)<32 for c in v):raise Error('invalid_volc_listing')
    return v
def number_field(v):
    if v is not None and (type(v) is not int or not 0<=v<1<<63):raise Error('invalid_volc_listing')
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

class VolcClient:
    def __init__(self,config):
        c=json.loads(private(config).read_text());self.key=c['api_key']
        if c.get('api_url')!=API or c.get('domain',DOMAIN)!=DOMAIN:raise Error('unapproved_volc_endpoint',500)
        if not credential(self.key):raise Error('invalid_credential',500)
        self.secrets={self.key};self.secret_lock=threading.RLock()
    def template_public(self,row):
        if not isinstance(row,dict):raise Error('invalid_volc_template_listing')
        tid=ident(row.get('templateID'));status=text_field(row.get('buildStatus','unknown'),40)
        names=row.get('names') or row.get('aliases') or []
        if not isinstance(names,list) or len(names)>100:raise Error('invalid_volc_template_listing')
        for value in names:text_field(value,256)
        name=self.redact(names[0] if names else tid)
        cpu=number_field(row.get('cpuCount'));memory=number_field(row.get('memoryMB'))
        build_id=row.get('buildID')
        if build_id is not None:ident(build_id)
        function_id=row.get('functionID')
        if function_id is not None:ident(function_id)
        version=row.get('envdVersion')
        declared=isinstance(version,str) and bool(re.fullmatch(r'\d+\.\d+\.\d+(?:[+.-][A-Za-z0-9.-]+)?',version))
        ready=status=='ready'
        return {'id':tid,'name':name,'status':status,'creatable':ready,'build_id':build_id,'function_id':function_id,
                'cpu':str(cpu) if cpu is not None else None,'memory':str(memory)+'Mi' if memory is not None else None,
                'kind':'e2b-template','network':None,'connectable':ready and declared,
                'terminal_support':'declared' if declared else 'unconfirmed',
                'reason':None if ready and declared else '终端能力待创建后确认' if ready else '模板当前不是 ready，不能创建'}
    def templates(self):
        # This deployed veFaaS endpoint implements GET /templates. Its /v2/
        # template catalogue was verified 404; do not silently switch APIs.
        data,headers=self.get('/templates')
        if not isinstance(data,list) or len(data)>1000:raise Error('invalid_volc_template_listing')
        if headers.get('x-next-token'):raise Error('volc_template_catalog_incomplete')
        rows=[];seen=set()
        for raw in data:
            row=self.template_public(raw)
            if row['id'] in seen:raise Error('duplicate_volc_template_identity')
            seen.add(row['id']);rows.append(row)
        return {'provider':'volcengine','enabled':True,'reason':None,'templates':rows,'ttl':TTL}
    def template(self,tid):
        ident(tid)
        try:data,_=self.get('/templates/'+tid)
        except Error as exc:
            if exc.code=='sandbox_not_found':raise Error('volc_template_not_found',404) from None
            raise
        if not isinstance(data,dict) or data.get('templateID')!=tid:raise Error('volc_template_identity_mismatch',409)
        row=self.template_public(data)
        if not row['creatable']:raise Error('volc_template_not_ready',409)
        return row
    def start_template(self,tid,ttl,rid):
        # metadata is only a tracking marker. The provider has no confirmed
        # idempotency token; the durable local journal enforces single dispatch.
        body=json.dumps({'templateID':ident(tid),'timeout':integer(ttl,300,3600),
                         'metadata':{'aries_console_request_id':rid},'envVars':{}},separators=(',',':')).encode()
        conn=http.client.HTTPSConnection(HOST,timeout=30,context=ssl.create_default_context())
        try:
            conn.request('POST','/v2/sandboxes',body=body,headers={'X-API-Key':self.key,'Accept':'application/json','Content-Type':'application/json'})
            response=conn.getresponse();raw=response.read((4<<20)+1)
            if len(raw)>4<<20:raise CreationError('volc_creation_response_too_large')
            if response.status not in (200,201):
                definite=response.status in (400,401,403,404,422,429)
                raise CreationError('volc_creation_rejected' if definite else 'volc_creation_unconfirmed',ambiguous=not definite)
            reply=json.loads(raw)
            if not isinstance(reply,dict):raise CreationError('volc_creation_response_invalid')
            return reply
        except Error:raise
        except Exception:raise CreationError('volc_creation_unconfirmed') from None
        finally:conn.close()
    @staticmethod
    def terminal_available(row):
        version=row.get('envdVersion')
        return bool(row.get('state')=='running' and row.get('domain')==DOMAIN
                    and isinstance(version,str) and re.fullmatch(r'\d+\.\d+\.\d+(?:[+.-][A-Za-z0-9.-]+)?',version)
                    and credential(row.get('envdAccessToken'))
                    and (row.get('trafficAccessToken') is None or credential(row['trafficAccessToken'])))
    def get(self,path):
        # All paths are built internally. Redirects are never followed.
        if not isinstance(path,str) or not path.startswith('/') or path.startswith('//') or any(ord(x)<32 or ord(x)==127 for x in path):raise Error('invalid_provider_path',400)
        c=http.client.HTTPSConnection(HOST,timeout=15,context=ssl.create_default_context())
        try:
            c.request('GET',path,headers={'X-API-Key':self.key,'Accept':'application/json'})
            r=c.getresponse();raw=r.read((4<<20)+1)
            if len(raw)>4<<20:raise Error('provider_response_too_large')
            if r.status==404:raise Error('sandbox_not_found',404)
            if r.status in (401,403):raise Error('volc_credential_rejected',502)
            if r.status>=300:raise Error('volc_api_unavailable',502)
            return json.loads(raw),dict((k.lower(),v) for k,v in r.getheaders())
        except Error:raise
        except Exception:raise Error('volc_api_unreachable',502) from None
        finally:c.close()
    def list(self,cursor=''):
        if not isinstance(cursor,str) or len(cursor)>4096 or any(ord(x)<32 or ord(x)==127 for x in cursor):raise Error('invalid_cursor',400)
        params={'limit':50}
        if cursor:params['nextToken']=cursor
        data,headers=self.get('/v2/sandboxes?'+urlencode(params))
        if not isinstance(data,list) or len(data)>50:raise Error('invalid_volc_listing')
        rows=[]
        for d in data:
            if not isinstance(d,dict):raise Error('invalid_volc_listing')
            sid=ident(d.get('sandboxID'))
            metadata=d.get('metadata');rid=metadata.get('aries_console_request_id') if isinstance(metadata,dict) else None
            if not isinstance(rid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',rid):rid=None
            rows.append({'id':sid,'template_id':self.redact(text_field(d.get('templateID',''),128)),
                         'creation_request_id':rid,
                         'state':self.redact(text_field(d.get('state','unknown'),40)),
                         'started_at':self.redact(text_field(d.get('startedAt'),64)),'end_at':self.redact(text_field(d.get('endAt'),64)),
                         'cpu_count':number_field(d.get('cpuCount')),'memory_mb':number_field(d.get('memoryMB'))})
        next_cursor=text_field(headers.get('x-next-token'),4096)
        return {'sandboxes':rows,'next_cursor':next_cursor or None,'provider':'volcengine'}
    def info(self,sid):
        d,_=self.get('/sandboxes/'+ident(sid))
        if not isinstance(d,dict) or d.get('sandboxID')!=sid:raise Error('sandbox_identity_mismatch')
        return d
    def connect(self,sid):
        # Construct from authenticated GET. SDK connect() would extend TTL to at
        # least its default or resume a paused sandbox, neither is needed here.
        d=self.info(sid)
        if d.get('state')!='running':raise Error('sandbox_not_running',409)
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
    """Local durable single-dispatch operations; never resend an unknown POST."""
    def __init__(self,client,state):
        self.client=client;self.root=Path(state);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.journal=self.root/'sandbox-creations.private.json';self.lock_path=self.root/'sandbox-creations.lock'
        self.lock=threading.RLock();self.threads=set();self.stopping=False
        self.inventory_slots=threading.BoundedSemaphore(INVENTORY_DETAIL_LIMIT)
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
                    if not isinstance(row,dict) or row.get('request_id')!=rid or row.get('state') not in ('validating','creating','running','failed','unknown','ended'):
                        raise Error('invalid_creation_journal',500)
                yield rows
                atomic(self.journal,{'schema':1,'operations':rows})
            finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    @staticmethod
    def request_id(value):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',value):raise Error('invalid_request_id',400)
        return value
    @staticmethod
    def public(row):
        fields=('request_id','template_id','template_name','build_id','function_id','provider_template_id','ttl_seconds','state','sandbox_id','reason','error_code',
                'created_at','updated_at','connectable','terminal_support','cpu','memory','kind','network',
                'running_confirmed_at','ended_at','absence_confirmed_at','absence_basis')
        return {'id':row['request_id'],**{k:row.get(k) for k in fields}}
    @staticmethod
    def fingerprint(tid,ttl):return hashlib.sha256(json.dumps({'template_id':tid,'ttl_seconds':ttl},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def templates(self):return self.client.templates()
    def create(self,tid,ttl,rid):
        ident(tid);integer(ttl,300,3600);self.request_id(rid);fingerprint=self.fingerprint(tid,ttl)
        with self.transaction() as rows:
            if rid in rows:
                if rows[rid].get('payload_sha256')!=fingerprint:raise Error('request_id_conflict',409)
                return self.public(rows[rid])
            if self.stopping:raise Error('service_stopping',503)
        # An explicit stable ID is checked against fresh details. An alias that
        # resolves to another templateID is not silently substituted.
        template=self.client.template(tid)
        with self.transaction() as rows:
            if rid in rows:
                if rows[rid].get('payload_sha256')!=fingerprint:raise Error('request_id_conflict',409)
                return self.public(rows[rid])
            if self.stopping:raise Error('service_stopping',503)
            if len(rows)>=5000:raise Error('creation_journal_limit',409)
            if sum(r['state'] in ('validating','creating') for r in rows.values())>=4:raise Error('creation_limit',409)
            rows[rid]={'request_id':rid,'template_id':tid,'template_name':template['name'],'ttl_seconds':ttl,
                'payload_sha256':fingerprint,'state':'validating','sandbox_id':None,'reason':None,'error_code':None,
                'created_at':utc(),'updated_at':utc(),'connectable':False,'submission_attempted':False,'running_confirmed_at':None,
                **{k:template.get(k) for k in ('build_id','function_id','terminal_support','cpu','memory','kind','network')}}
        worker=threading.Thread(target=self._execute,args=(rid,),daemon=True)
        with self.lock:self.threads.add(worker)
        try:worker.start()
        except Exception:
            with self.lock:self.threads.discard(worker)
            self._update(rid,state='failed',reason='创建工作线程未启动，未发送创建请求',error_code='creation_worker_unavailable')
        return self.get(rid,refresh=False)
    def _update(self,rid,**values):
        with self.transaction() as rows:
            row=rows[rid]
            # An older concurrent detail response cannot revive a confirmed end.
            if row['state']=='ended':return self.public(row)
            if 'running_confirmed_at' in values and row.get('running_confirmed_at'):
                values['running_confirmed_at']=row['running_confirmed_at']
            row.update(**values,updated_at=utc());return self.public(row)
    @staticmethod
    def absence_basis(record,now):
        """Evidence for a missing exact SID, never an inference of why it ended."""
        def timestamp(value):
            try:
                parsed=dt.datetime.fromisoformat(value)
                return parsed if parsed.tzinfo is not None and parsed<=now else None
            except (TypeError,ValueError):return None
        try:ident(record.get('sandbox_id'))
        except Error:return None
        if timestamp(record.get('running_confirmed_at')) is not None:
            return 'prior_running_confirmed'
        # Only pre-upgrade records may use the legacy evidence path. New records
        # carry this key even before their first successful running observation.
        if 'running_confirmed_at' in record or record.get('submission_attempted') is not True:return None
        provider_id=record.get('provider_template_id')
        try:
            ident(provider_id);ident(record.get('template_id'))
            if provider_id!=record['template_id'] and provider_id!=ident(record.get('function_id')):return None
            ttl=integer(record.get('ttl_seconds'),300,3600)
        except Error:return None
        created=timestamp(record.get('created_at'))
        if created is not None and (now-created).total_seconds()>=ttl+60:
            return 'legacy_verified_identity_ttl_elapsed'
        return None
    def _confirm_absence(self,rid,sid,expected_updated_at):
        with self.transaction() as rows:
            row=rows[rid]
            if row['state']=='ended':return self.public(row)
            # Recheck the latest durable identity/evidence after the unlocked GET.
            if row.get('sandbox_id')!=sid or row.get('updated_at')!=expected_updated_at:return self.public(row)
            now=dt.datetime.now(dt.timezone.utc);basis=self.absence_basis(row,now)
            if basis:
                stamp=now.isoformat()
                row.update(state='ended',connectable=False,reason='该请求的实例现已不存在，可新建另一个',
                           error_code=None,ended_at=stamp,absence_confirmed_at=stamp,absence_basis=basis,updated_at=stamp)
            else:
                row.update(state='unknown',connectable=False,reason='暂未查证创建后的实例状态；不会自动重复创建',
                           error_code='sandbox_not_found',updated_at=now.isoformat())
            return self.public(row)
    def _execute(self,rid):
        try:
            with self.transaction() as rows:
                row=rows[rid]
                if row['state']!='validating' or row.get('submission_attempted'):return
                row.update(state='creating',submission_attempted=True,updated_at=utc())
                tid,ttl=row['template_id'],row['ttl_seconds']
            try:
                reply=self.client.start_template(tid,ttl,rid)
                sid=reply.get('sandboxID') if isinstance(reply,dict) else None
                ident(sid)
                # Persist identity before GET/metadata checks or any other IO.
                self._update(rid,sandbox_id=sid,state='creating')
            except Exception as exc:
                definite=isinstance(exc,CreationError) and not exc.ambiguous
                self._update(rid,state='failed' if definite else 'unknown',
                    reason='火山 API 明确拒绝创建' if definite else '创建请求结果未确认；不会自动重复创建，请查询或人工核对',
                    error_code=exc.code if isinstance(exc,Error) else 'creation_result_unconfirmed')
                return
            self.get(rid,refresh=True)
        except Exception:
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
        if not refresh or not sid or current['state'] in ('failed','ended'):return self.public(current)
        info_received=False
        try:
            info=self.client.info(sid)
            info_received=True
            metadata=info.get('metadata');marker=metadata.get('aries_console_request_id') if isinstance(metadata,dict) else None
            if not self.template_matches(current,info.get('templateID'),marker):
                return self._update(rid,state='unknown',connectable=False,reason='创建后的模板身份不匹配，请人工核对',error_code='created_template_mismatch')
            if info.get('domain')!=DOMAIN:
                return self._update(rid,state='unknown',connectable=False,reason='沙箱域名尚未通过固定火山入口校验',error_code='sandbox_domain_unconfirmed')
            identity={'provider_template_id':info['templateID']}
            status=info.get('state')
            if status=='running':
                available=self.client.terminal_available(info)
                return self._update(rid,**identity,state='running',connectable=available,error_code=None,running_confirmed_at=utc(),
                                    reason=None if available else '沙箱已运行；终端连接能力待确认，可刷新查询')
            if status in ('creating','starting','pending'):
                return self._update(rid,**identity,state='creating',connectable=False,reason='火山正在启动沙箱',error_code=None)
            if status in ('failed','stopped','stopping','deleted','deleting','terminated'):
                return self._update(rid,**identity,state='failed',connectable=False,reason='沙箱未处于运行态：'+status,error_code='created_sandbox_not_running')
            return self._update(rid,**identity,state='unknown',connectable=False,reason='沙箱未确认处于运行态；不会自动恢复或重新创建',error_code='created_sandbox_state_unconfirmed')
        except Error as exc:
            if not info_received and exc.code=='sandbox_not_found' and exc.status==404:
                return self._confirm_absence(rid,sid,current.get('updated_at'))
            return self._update(rid,state='unknown',connectable=False,reason='暂未查证创建后的实例状态；不会自动重复创建',error_code=exc.code)
    @staticmethod
    def template_matches(record,provider_id,marker):
        # Only the exact function mapping returned by the selected template's
        # pre-submit detail is trusted. Never derive an identity from the SID.
        if provider_id==record['template_id']:return True
        return bool(record.get('function_id') and provider_id==record['function_id'] and marker==record['request_id'])
    def decorate_inventory(self,result):
        try:
            with self.transaction() as records:
                by_sid={}
                for record in records.values():
                    sid=record.get('sandbox_id')
                    if sid:by_sid.setdefault(sid,[]).append(dict(record))
        except Exception:
            warnings=list(result.get('warnings',[]))
            if 'known_sandbox_inventory_unavailable' not in warnings:warnings.append('known_sandbox_inventory_unavailable')
            return {**result,'warnings':warnings}
        rows=[]
        for raw in result['sandboxes']:
            row=dict(raw);provider_id=row.get('template_id');row['provider_template_id']=provider_id
            matches=by_sid.get(row['id'],[])
            if len(matches)==1 and self.template_matches(matches[0],provider_id,row.get('creation_request_id')):
                row['template_id']=matches[0]['template_id']
                row['template_name']=matches[0]['template_name']
            rows.append(row)
        return {**result,'sandboxes':rows}
    def supplement_inventory(self,result):
        """Fresh detail fallback for recent console creations omitted by listing.

        The shared semaphore also bounds overlapping HTTP requests. A response
        deadline does not wait for a stalled detail worker or free its slot;
        that slot is held until the actual read-only request ends.
        """
        existing={row['id'] for row in result['sandboxes']};now=dt.datetime.now(dt.timezone.utc)
        try:
            with self.transaction() as records:
                candidates={}
                for record in records.values():
                    sid=record.get('sandbox_id')
                    if not sid or sid in existing or record['state']=='failed':continue
                    try:
                        created=dt.datetime.fromisoformat(record['created_at']);ttl=integer(record['ttl_seconds'],300,3600)
                        if created.tzinfo is None or not 0<=(now-created).total_seconds()<ttl:continue
                    except (Error,KeyError,TypeError,ValueError):continue
                    candidates.setdefault(sid,[]).append(dict(record))
            records=sorted((v[0] for v in candidates.values() if len(v)==1),key=lambda r:r['created_at'],reverse=True)
        except Exception:return {**result,'warnings':list(result.get('warnings',[]))+['known_sandbox_inventory_unavailable']}
        completed=queue.Queue();partial=len(records)>INVENTORY_CANDIDATE_LIMIT
        def inspect(record):
            row=None;failed=False
            try:
                sid=record['sandbox_id'];info=self.client.info(sid)
                metadata=info.get('metadata');marker=metadata.get('aries_console_request_id') if isinstance(metadata,dict) else None
                if (info.get('sandboxID')!=sid or info.get('domain')!=DOMAIN or
                        not self.template_matches(record,info.get('templateID'),marker)):
                    raise Error('known_sandbox_identity_mismatch')
                if info.get('state')=='running':
                    row={'id':sid,'template_id':info['templateID'],'creation_request_id':marker if marker==record['request_id'] else None,
                         'state':'running','started_at':text_field(info.get('startedAt'),64),'end_at':text_field(info.get('endAt'),64),
                         'cpu_count':number_field(info.get('cpuCount')),'memory_mb':number_field(info.get('memoryMB')),
                         'connectable':self.client.terminal_available(info),'source':'console_created_detail','checked_at':utc()}
            except Exception:failed=True
            finally:self.inventory_slots.release()
            completed.put((row,failed))
        remaining=records[:INVENTORY_CANDIDATE_LIMIT];position=0;pending=0
        rows=list(result['sandboxes']);deadline=time.monotonic()+INVENTORY_DETAIL_WAIT_SECONDS
        while time.monotonic()<deadline:
            while position<len(remaining) and time.monotonic()<deadline:
                if not self.inventory_slots.acquire(blocking=False):break
                record=remaining[position];position+=1
                worker=threading.Thread(target=inspect,args=(record,),daemon=True)
                try:worker.start();pending+=1
                except Exception:self.inventory_slots.release();partial=True
            if not pending:break
            try:row,failed=completed.get(timeout=max(0,deadline-time.monotonic()))
            except queue.Empty:partial=True;break
            pending-=1
            partial=partial or failed
            if row is not None and row['id'] not in existing:existing.add(row['id']);rows.append(row)
        partial=partial or position<len(remaining) or pending>0
        out={**result,'sandboxes':rows}
        if partial:out['warnings']=list(result.get('warnings',[]))+['known_sandbox_inventory_partial']
        return out
    def shutdown(self,timeout=35):
        with self.lock:self.stopping=True;threads=list(self.threads)
        end=time.monotonic()+timeout
        for worker in threads:worker.join(max(0,end-time.monotonic()))

class Terminals:
    def __init__(self,client,state):
        self.client=client;self.root=Path(state);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.lock=threading.RLock();self.sessions={};self.stopping=False;self.creating=0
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
    def inventory(self,cursor='',creations=None):
        result=self.client.list(cursor)
        if creations is not None:
            if not cursor:result=creations.supplement_inventory(result)
            result=creations.decorate_inventory(result)
        with self.lock:
            for row in result['sandboxes']:
                session=next((s for s in self.sessions.values() if s['sid']==row['id'] and s['state'] in ('opening','running','unknown')),None)
                row['connectable']=row.get('connectable',True) and row['state']=='running' and not session
                if session:
                    row['terminal_state']=session['state'];row['terminal_id']=session['id'];row['terminal_reason']=session.get('reason')
        return result
    def open(self,sid,cols=100,rows=30):
        ident(sid);integer(cols,20,400);integer(rows,5,200)
        with self.lock:
            if self.stopping:raise Error('service_stopping',503)
            if self.creating>=8:raise Error('terminal_limit',409)
            old=next((s for s in self.sessions.values() if s['sid']==sid and s['state'] in ('opening','running','unknown')),None)
            if old:
                if old['state']=='running':return self.public(old)
                raise Error('terminal_state_unconfirmed' if old['state']=='unknown' else 'terminal_opening',409)
            if sum(s['state']!='closed' for s in self.sessions.values())>=8:raise Error('terminal_limit',409)
            # Remove closed output buffers on the next new session.
            self.sessions={k:s for k,s in self.sessions.items() if s['state']!='closed'}
            tid='volc-'+uuid.uuid4().hex;s={'id':tid,'sid':sid,'state':'opening','data':'','pending':'','base':0,'pid':None,'created_at':utc(),'last_used':time.monotonic(),'exit_code':None,'marker':tid,'op_lock':threading.RLock()}
            self.sessions[tid]=s;self.save()
        with s['op_lock']:
            attempted=False
            try:
                box=self.client.connect(sid)
                from e2b.sandbox.commands.command_handle import PtySize
                with self.lock:
                    if self.stopping:raise Error('service_stopping',503)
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
                    handle=box.pty.create(size,user='root',cwd='/',envs={'ARIES_VOLC_TERMINAL_SESSION':s['id']},timeout=3600,request_timeout=15)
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
                    if isinstance(envs,dict) and envs.get('ARIES_VOLC_TERMINAL_SESSION')==s['marker']:matches.append(process)
                if s.get('pid'):
                    if at_pid is None:result=False
                    elif (not isinstance(getattr(at_pid,'envs',None),dict) or
                          at_pid.envs.get('ARIES_VOLC_TERMINAL_SESSION')!=s['marker']):raise Error('terminal_identity_unconfirmed',409)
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

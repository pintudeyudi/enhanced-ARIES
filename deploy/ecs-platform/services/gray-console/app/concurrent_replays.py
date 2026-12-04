"""Durable, non-queuing console admission to the separately pinned replay backend."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import uuid

from gray_provider import GrayError
from concurrent_backend_rpc import STATE, artifact_receipt, host_capacity_projection, public_barrier, selected_templates, RPCError

PYTHON='/opt/aries-artifacts/agentsphere-compatibility-1/venv/bin/python'
RPC=Path(__file__).with_name('concurrent_backend_rpc.py')
MAX_CONCURRENCY=200
START_MODES=('independent','barrier')

def utc():return datetime.now(timezone.utc).isoformat()

def request_id(value):
    try:
        if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError()
    except (ValueError,AttributeError):raise GrayError('invalid_concurrent_request_id',400) from None
    return value

def atomic(path,value):
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,'w') as stream:json.dump(value,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        directory=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:temporary.unlink(missing_ok=True)

class ConcurrentReplays:
    def __init__(self,state_dir,rpc=None):
        self.root=Path(state_dir);self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.root.is_symlink():raise GrayError('concurrent_state_unavailable',500)
        self.lock=threading.RLock();self.rpc=rpc or self._rpc
    @staticmethod
    def _rpc(action,**fields):
        timeout={'inventory':45,'submit':120,'submit_batch':240,'get_jobs':30,
                 'get_job':20,'cancel':30,'reconcile':120,'artifact':30}[action]
        try:
            run=subprocess.run([PYTHON,'-I',str(RPC)],input=json.dumps({'action':action,**fields}).encode(),
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,check=False,
                env={'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8'})
            if run.returncode or len(run.stdout)>8<<20:raise ValueError()
            reply=json.loads(run.stdout)
            if not isinstance(reply,dict) or type(reply.get('ok')) is not bool:raise ValueError()
            if not reply['ok']:
                code=reply.get('error');status=reply.get('status',503)
                if not isinstance(code,str) or not code.replace('_','').isalnum() or type(status) is not int or status not in (400,403,404,409,503):raise ValueError()
                raise GrayError(code,status)
            return reply['result']
        except GrayError:raise
        except Exception:raise GrayError('concurrent_backend_request_unconfirmed',503) from None
    @contextmanager
    def admission(self):
        with self.lock:
            fd=os.open(self.root/'admission.lock',os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
            try:fcntl.flock(fd,fcntl.LOCK_EX);yield
            finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    def _path(self,rid):return self.root/(request_id(rid)+'.json')
    def _read(self,rid):
        path=self._path(rid)
        if not path.exists():raise GrayError('concurrent_batch_not_found',404)
        if path.is_symlink() or path.stat().st_size>1<<20:raise GrayError('invalid_concurrent_batch',500)
        try:
            value=json.loads(path.read_text())
            if value.get('request_id')!=rid or not isinstance(value.get('jobs'),list):raise ValueError()
            architectures=value['architectures']
            if not isinstance(architectures,list) or not 1<=len(architectures)<=MAX_CONCURRENCY or any(a not in ('x86','arm') for a in architectures):raise ValueError()
            if value.get('start_mode','independent') not in START_MODES:raise ValueError()
            selections=selected_templates(value['template_selections'],architectures) if 'template_selections' in value else None
            if 'dispatch_settled' in value and type(value['dispatch_settled']) is not bool:raise ValueError()
            if len(value['jobs'])!=len(architectures):raise ValueError()
            for index,(item,arch) in enumerate(zip(value['jobs'],architectures),1):
                if item['id']!='parallel-'+rid+'-'+str(index) or item['architecture']!=arch:raise ValueError()
                if item.get('template_selection')!=(selections[arch] if selections is not None else None):raise ValueError()
                if item['state'] not in ('planned','submitting','submitted','unknown','not_started'):raise ValueError()
                if value.get('dispatch_settled') is True and item['state'] in ('planned','submitting'):raise ValueError()
            return value
        except Exception:raise GrayError('invalid_concurrent_batch',500) from None
    def _save(self,batch):
        batch['updated_at']=utc();atomic(self._path(batch['request_id']),batch)
    @staticmethod
    def _public(batch):
        value=deepcopy(batch);value.pop('payload_sha256',None);value.pop('dispatch_settled',None)
        value.setdefault('start_mode','independent')
        for item in value['jobs']:
            if item['state']=='submitting':item['state']='unknown';item.setdefault('error','submission_ack_unconfirmed')
            elif item['state']=='planned':item['state']='not_started';item.setdefault('error','batch_submission_interrupted')
        states=[item['state'] for item in value['jobs']]
        value['status']=('submitted' if all(s=='submitted' for s in states) else
            'partial' if 'submitted' in states else 'unknown' if 'unknown' in states else 'failed')
        return value
    @staticmethod
    def _job(job,jid,architecture=None,start_mode=None,template_selection=None):
        if (not isinstance(job,dict) or job.get('id')!=jid or job.get('kind')!='ppt_replay'
                or job.get('sandbox_mode')!='temporary' or architecture and job.get('architecture')!=architecture
                or start_mode is not None and job.get('start_mode','independent')!=start_mode
                or template_selection is not None and job.get('template_selection')!=template_selection):
            raise GrayError('concurrent_job_identity_unconfirmed',503)
        return job
    @staticmethod
    def _slots(inventory):
        slots=inventory.get('slots') if isinstance(inventory,dict) else None
        if (not isinstance(inventory,dict) or inventory.get('max_concurrency')!=MAX_CONCURRENCY
                or type(inventory.get('available')) is not bool
                or not isinstance(slots,list) or len(slots)!=MAX_CONCURRENCY
                or any(not isinstance(x,dict) or type(x.get('slot')) is not int
                       or type(x.get('occupied')) is not bool for x in slots)
                or {x['slot'] for x in slots}!=set(range(1,MAX_CONCURRENCY+1))):
            raise GrayError('concurrent_backend_unavailable',409)
        return slots
    @staticmethod
    def _barrier(batch,jobs,barriers):
        if batch.get('start_mode','independent')!='barrier':return None
        expected={item['id'] for item in batch['jobs']};known={job.get('batch_id') for job in jobs}
        if not isinstance(barriers,list):raise ValueError()
        matches=[]
        for value in barriers:
            if not isinstance(value,dict):raise ValueError()
            member_ids={item.get('job_id') for item in value.get('members',[]) if isinstance(item,dict)}
            if value.get('batch_id') in known or member_ids&expected:
                result=public_barrier(value)
                if member_ids!=expected or known-{result['batch_id']}:raise ValueError()
                matches.append(result)
        if len(matches)>1:raise ValueError()
        return matches[0] if matches else None
    def _observe(self,batch,available_jobs=None,available_barriers=None):
        row=deepcopy(batch);jobs=[];not_started=set()
        eligible=[item for item in row['jobs'] if item['state'] not in ('planned','not_started')]
        if available_jobs is None and eligible:
            try:
                snapshot=self.rpc('get_jobs',job_ids=[item['id'] for item in eligible])
                if not isinstance(snapshot,dict) or not isinstance(snapshot.get('jobs'),list):raise ValueError()
                available_jobs={}
                expected={item['id']:item for item in eligible}
                for job in snapshot['jobs']:
                    jid=job.get('id') if isinstance(job,dict) else None
                    if jid not in expected or jid in available_jobs:raise ValueError()
                    available_jobs[jid]=self._job(job,jid,expected[jid]['architecture'],batch.get('start_mode','independent'),expected[jid].get('template_selection'))
                available_barriers=snapshot.get('barriers',[])
                missing=snapshot.get('missing_ids')
                if (not isinstance(missing,list) or any(not isinstance(jid,str) for jid in missing)
                        or len(missing)!=len(set(missing)) or set(missing)&set(available_jobs)
                        or set(missing)|set(available_jobs)!=set(expected)):raise ValueError()
                negative=snapshot.get('not_started_ids',[])
                if (not isinstance(negative,list) or any(not isinstance(jid,str) for jid in negative)
                        or len(negative)!=len(set(negative)) or not set(negative).issubset(missing)):raise ValueError()
                # A missing record is conclusive only after our sole dispatch
                # has returned (or its RPC process has been killed and waited).
                # A Console crash can leave a child not yet holding the backend
                # lock, so old/unsettled intents retain their unknown state.
                if batch.get('dispatch_settled') is True:not_started=set(negative)
            except Exception:
                for item in eligible:item['observation_error']='concurrent_job_read_unconfirmed'
                return {'batch':self._public(row),'jobs':[]}
        for item in row['jobs']:
            if item['state'] in ('planned','not_started'):continue
            try:
                job=(available_jobs or {}).get(item['id'])
                if job is None:
                    if item['state']=='unknown' and item['id'] in not_started:
                        item.update(state='not_started',error='submission_not_started')
                    continue
                self._job(job,item['id'],item['architecture'],batch.get('start_mode','independent'),item.get('template_selection'));item.update(state='submitted',error=None);jobs.append(job)
            except GrayError as exc:
                item['observation_error']=exc.code
            except Exception:item['observation_error']='concurrent_job_read_unconfirmed'
        try:
            barrier=self._barrier(row,jobs,available_barriers or [])
            if barrier:row['barrier']=barrier
        except Exception:row['barrier_observation_error']='concurrent_barrier_state_unconfirmed'
        return {'batch':self._public(row),'jobs':jobs}
    def inventory(self):
        try:
            inventory=self.rpc('inventory')
            self._slots(inventory)
            if not isinstance(inventory.get('jobs'),list):raise ValueError()
        except Exception:
            inventory={'available':False,'reason':'concurrent_backend_unavailable','max_concurrency':MAX_CONCURRENCY,
                'templates':[],'slots':[{'slot':n,'occupied':None} for n in range(1,MAX_CONCURRENCY+1)],'jobs':[]}
        inventory['host_capacity']=host_capacity_projection(inventory.get('host_capacity'))
        by_id={j.get('id'):j for j in inventory['jobs'] if isinstance(j,dict)}
        batches=[]
        try:
            paths=sorted(self.root.glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:200]
            for path in paths:batches.append(self._observe(self._read(path.stem),by_id,inventory.get('barriers',[]))['batch'])
        except Exception:inventory.update(available=False,reason='concurrent_batch_state_unconfirmed')
        return {**inventory,'batches':batches}
    def get_batch(self,rid):
        with self.admission():
            return self._observe(self._read(request_id(rid)))
    def submit(self,body):
        if (not isinstance(body,dict) or set(body)-{'request_id','architectures','start_mode','template_selections'}
                or not {'request_id','architectures'}.issubset(body)):raise GrayError('invalid_concurrent_request',400)
        rid=request_id(body['request_id']);architectures=body['architectures']
        start_mode=body.get('start_mode','independent')
        if start_mode not in START_MODES:raise GrayError('invalid_concurrent_start_mode',400)
        if not isinstance(architectures,list) or not 1<=len(architectures)<=MAX_CONCURRENCY:raise GrayError('invalid_concurrent_request',400)
        if any(a not in ('x86','arm') for a in architectures):raise GrayError('architecture_not_allowed',400)
        try:selections=selected_templates(body['template_selections'],architectures) if 'template_selections' in body else None
        except RPCError as exc:raise GrayError(exc.code,exc.status) from None
        payload={'architectures':architectures,'start_mode':start_mode}
        if selections is not None:payload['template_selections']=selections
        fingerprint=hashlib.sha256(json.dumps(payload,
                                            sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with self.admission():
            if self._path(rid).exists():
                batch=self._read(rid)
                expected=fingerprint
                # The old format hashed architectures only and always started
                # independently. It can never be upgraded by reusing its UUID.
                if 'start_mode' not in batch and selections is None:
                    expected=hashlib.sha256(json.dumps(architectures,separators=(',',':')).encode()).hexdigest()
                if batch.get('start_mode','independent')!=start_mode or batch.get('payload_sha256')!=expected:
                    raise GrayError('request_id_conflict',409)
                return self._observe(batch)
            if len(list(self.root.glob('*.json')))>=2000:raise GrayError('concurrent_batch_limit',409)
            try:inventory=self.rpc('inventory')
            except Exception:raise GrayError('concurrent_backend_unavailable',409) from None
            slots=self._slots(inventory)
            if not inventory.get('available') or sum(not slot['occupied'] for slot in slots)<len(architectures):
                raise GrayError('concurrent_capacity_unavailable',409)
            batch={'id':rid,'request_id':rid,'architectures':deepcopy(architectures),'start_mode':start_mode,'payload_sha256':fingerprint,
                'dispatch_settled':False,
                'status':'submitting','created_at':utc(),'updated_at':utc(),'jobs':[
                    {'id':'parallel-'+rid+'-'+str(i),'architecture':arch,'state':'submitting','error':None}
                    for i,arch in enumerate(architectures,1)]}
            if selections is not None:
                batch['template_selections']=deepcopy(selections)
                for item in batch['jobs']:item['template_selection']=deepcopy(selections[item['architecture']])
            # Persist the entire intent before the only mutating RPC. Lost ACKs
            # are observed on retry; no member of this request is redispatched.
            self._save(batch);jobs=[];receipt={}
            try:
                receipt=self.rpc('submit_batch',start_mode=start_mode,jobs=[{'job_id':item['id'],'architecture':item['architecture'],
                    **({'template_selection':item['template_selection']} if 'template_selection' in item else {})}
                                                     for item in batch['jobs']])
                jobs,submissions=self._submission_receipt(batch,receipt)
                for item in batch['jobs']:item.update(submissions[item['id']])
            except Exception:
                for item in batch['jobs']:item.update(state='unknown',error='submission_ack_unconfirmed')
            batch['dispatch_settled']=True
            result=self._public(batch);batch['status']=result['status'];self._save(batch)
            # Barrier observations are live projections, never written over the
            # durable submission receipt or used as authority to relaunch.
            try:
                barrier=self._barrier(batch,jobs,receipt.get('barriers',[]))
                if barrier:result['barrier']=barrier
            except Exception:result['barrier_observation_error']='concurrent_barrier_state_unconfirmed'
            return {'batch':result,'jobs':jobs}
    def _submission_receipt(self,batch,receipt):
        if not isinstance(receipt,dict) or not isinstance(receipt.get('jobs'),list) or not isinstance(receipt.get('submissions'),list):
            raise GrayError('concurrent_submission_unconfirmed',503)
        expected={item['id']:item['architecture'] for item in batch['jobs']}
        jobs={};submissions={}
        for job in receipt['jobs']:
            jid=job.get('id') if isinstance(job,dict) else None
            if jid not in expected or jid in jobs:raise GrayError('concurrent_submission_unconfirmed',503)
            selected=next(item.get('template_selection') for item in batch['jobs'] if item['id']==jid)
            jobs[jid]=self._job(job,jid,expected[jid],batch.get('start_mode','independent'),selected)
        for row in receipt['submissions']:
            jid=row.get('id') if isinstance(row,dict) else None
            if (jid not in expected or jid in submissions or row.get('architecture')!=expected[jid]
                    or row.get('state') not in ('submitted','unknown','not_started')
                    or row['state']=='submitted' and jid not in jobs
                    or row['state']=='not_started' and jid in jobs):
                raise GrayError('concurrent_submission_unconfirmed',503)
            state=row['state']
            submissions[jid]={'state':state,'error':None if state=='submitted' else
                             'submission_ack_unconfirmed' if state=='unknown' else 'submission_not_started'}
        if set(submissions)!=set(expected):raise GrayError('concurrent_submission_unconfirmed',503)
        return list(jobs.values()),submissions
    def get_job(self,job_id):
        from concurrent_backend_rpc import checked
        try:checked(job_id)
        except RPCError as exc:raise GrayError(exc.code,exc.status) from None
        return self._job(self.rpc('get_job',job_id=job_id),job_id)
    def cancel(self,job_id):
        self.get_job(job_id)
        return self._job(self.rpc('cancel',job_id=job_id),job_id)
    def reconcile(self,job_id):
        self.get_job(job_id)
        return self.rpc('reconcile',job_id=job_id)
    def artifact(self,job_id,digest):
        # Recheck the actual manifest and bytes in this process; never trust a
        # path supplied by a browser or by a malformed subprocess response.
        self.get_job(job_id)
        try:receipt=artifact_receipt(STATE,job_id,digest)
        except RPCError as exc:raise GrayError(exc.code,exc.status) from None
        return Path(receipt['path']),receipt['name']

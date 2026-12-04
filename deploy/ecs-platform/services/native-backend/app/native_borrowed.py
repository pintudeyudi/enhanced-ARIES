"""Explicit task leases for the gray adapter; never claims physical absence.

The native Go client must send task/verifier identity and understand the lease
release response. A verifier always receives its own newly created sandbox.
"""
import hashlib
import json
import re
import shlex
import threading
import time
from contextlib import contextmanager


PROCESS_SNAPSHOT = '''import os,json
exclude=set(); pid=os.getpid()
while pid>1 and pid not in exclude:
 exclude.add(pid)
 try:
  row=open('/proc/%s/stat'%pid).read().rsplit(')',1)[1].split(); pid=int(row[1])
 except (OSError,ValueError,IndexError): break
rows=[]
for entry in os.listdir('/proc'):
 if not entry.isdigit() or int(entry) in exclude: continue
 try:
  row=open('/proc/'+entry+'/stat').read().rsplit(')',1)[1].split()
  if row[0] != 'Z': rows.append([int(entry),int(row[19])])
 except (OSError,ValueError,IndexError): continue
print(json.dumps(sorted(rows)))
'''


def process_snapshot(sandbox, timeout):
    result=sandbox.commands.run('python3 -c '+shlex.quote(PROCESS_SNAPSHOT),user='root',cwd='/',timeout=30,request_timeout=timeout)
    if result.exit_code != 0:
        raise ValueError('borrowed_process_snapshot_failed')
    rows=json.loads(result.stdout)
    if not isinstance(rows,list) or any(not isinstance(r,list) or len(r)!=2 or any(type(v) is not int or v<0 for v in r) for r in rows):
        raise ValueError('borrowed_process_snapshot_invalid')
    return {tuple(r) for r in rows}


def install_borrowed_adapter(module,state,connection):
    original=module.AgentSphereAdapter
    Failure=module.Failure
    sid=connection['sandboxID']
    options=state.options
    identity=re.compile(r'[A-Za-z0-9_.:/-]{1,512}\Z')

    class BorrowedAdapter(original):
        def __init__(self,*args,**kwargs):
            self.lease_context=threading.local()
            self.admission=threading.Condition(threading.RLock())
            self.admitted=0
            self.lease_closing=False
            self.admission_uncertain=False
            super().__init__(*args,**kwargs)

        @contextmanager
        def _admit(self,action,body):
            with state.mutex:
                lease=state.data.get('borrowed',{})
                borrowed=isinstance(body,dict) and bool(lease.get('handle')) and body.get('sandbox')==lease['handle']
            if not borrowed or getattr(self.lease_context,'admission_depth',0):
                yield
                return
            with self.admission:
                if self.lease_closing:raise Failure('borrowed_lease_closing',409)
                self.admitted+=1
                self.lease_context.admission_depth=1
            try:
                yield
            except BaseException as exc:
                # A transport failure on an admitted write/submission may have
                # taken effect remotely. Do not turn handler exit into proof.
                if action in ('start','upload','stdin','kill_process') and (not isinstance(exc,Failure) or getattr(exc,'status',500)>=500):
                    with self.admission:self.admission_uncertain=True
                    with state.mutex:
                        state.data['borrowed']['admission_error']='accepted_mutation_outcome_unconfirmed'
                        state.persist()
                raise
            finally:
                with self.admission:
                    self.lease_context.admission_depth=0
                    self.admitted-=1
                    self.admission.notify_all()

        def dispatch(self,action,body):
            if action in ('health','status','create','kill'):
                return super().dispatch(action,body)
            with self._admit(action,body):return super().dispatch(action,body)

        def start(self,body):
            # HTTP dispatch is covered above; direct internal callers receive
            # the same barrier without double-counting nested dispatch/start.
            with self._admit('start',body):return super().start(body)

        def create(self,body):
            if not isinstance(body,dict):raise Failure('object_required')
            purpose=body.get('purpose')
            run_id,task_id=body.get('run_id'),body.get('task_id')
            if purpose not in ('task','evaluation') or any(not isinstance(v,str) or not identity.fullmatch(v) for v in (run_id,task_id)):
                raise Failure('borrowed_explicit_task_identity_required',400)
            if body.get('allow_internet_access') is not (purpose=='task'):
                raise Failure('borrowed_purpose_network_policy_mismatch',403)
            with state.mutex:
                lease=state.data.setdefault('borrowed',{'sandbox_id':sid,'retained':True})
                if lease.get('sandbox_id') != sid:raise Failure('borrowed_identity_changed',409)
                if purpose=='task':
                    if state.restart_closed or lease.get('handle'):raise Failure('borrowed_task_lease_already_bound',409)
                    # Durable identity binding before returning any authority.
                    lease.update(handle=body.get('sandbox'),run_id=run_id,task_id=task_id,status='binding')
                    state.persist()
                elif lease.get('run_id') != run_id or not lease.get('handle'):
                    raise Failure('verifier_run_identity_mismatch',403)
            self.lease_context.body=body
            try:
                value=super().create(body)
                if purpose=='task':value.update(borrowed_task=True,scope='borrowed_task',purpose='task',run_id=run_id,task_id=task_id,retained=True)
                return value
            finally:self.lease_context.body=None

        def create_sandbox(self,handle,template,timeout,internet):
            body=getattr(self.lease_context,'body',None)
            if not body or body.get('sandbox') != handle:raise Failure('borrowed_create_context_missing',403)
            if body['purpose']=='evaluation':return super().create_sandbox(handle,template,timeout,internet)
            if template != options.expected_template+':'+options.expected_build:raise Failure('borrowed_template_mismatch',403)
            self.remember_cloud_id(handle,sid)
            # request() performs a real gray GET and validates the fixed identity;
            # existing TTL is not rewritten to the native creation TTL.
            status,detail=self.sdk.request('GET','/sandboxes/'+sid,timeout=self.request_timeout)
            if status!=200 or detail.get('state','running')!='running':raise Failure('borrowed_sandbox_not_running',409)
            sandbox=self.sdk.connect(connection,self.request_timeout)
            baseline=process_snapshot(sandbox,self.request_timeout)
            with state.mutex:
                state.data['borrowed'].update(status='active',baseline_processes=[list(x) for x in sorted(baseline)])
                state.persist()
            state.audit('borrowed_task_bound',sandbox_id=sid,reason='existing_task_sandbox_no_create')
            return sandbox

        def kill(self,body):
            handle=body.get('sandbox') if isinstance(body,dict) else None
            with state.mutex:
                lease=state.data.get('borrowed',{})
                borrowed=bool(handle and handle==lease.get('handle'))
            if not borrowed:return super().kill(body)
            if body.get('purpose')!='task' or body.get('run_id')!=lease.get('run_id') or body.get('task_id')!=lease.get('task_id'):
                raise Failure('borrowed_release_identity_mismatch',403)
            # Close admission BEFORE observing jobs. Base start() checks entry
            # before it registers a command: a request already past that check
            # must finish registering/submitting before any release snapshot.
            with self.admission:
                self.lease_closing=True
                deadline=time.monotonic()+15
                while self.admitted and time.monotonic()<deadline:
                    self.admission.wait(min(.2,max(0,deadline-time.monotonic())))
                if self.admitted or self.admission_uncertain or lease.get('admission_error'):
                    raise Failure('borrowed_admitted_operations_unconfirmed',409)
            with self.lock:
                record=self.records.get(handle)
                if not record or record.get('cloud_id')!=sid:raise Failure('borrowed_lease_identity_unconfirmed',409)
                if lease.get('status')=='released':return dict(lease['release'])
                record['state']='releasing'
                self.persist()
                jobs=list(self.jobs.get(handle,{}).values())
                sandbox=self.live.get(handle)
            # A detached controller or unknown command submission is not proof
            # that the remote workloads ended. Never kill/delete the whole box.
            if sandbox is None or 'baseline_processes' not in lease or any(j is None for j in jobs):
                raise Failure('borrowed_execution_unconfirmed',409)
            deadline=time.monotonic()+10
            for job in jobs:
                with job.condition:
                    while not job.done and time.monotonic()<deadline:job.condition.wait(min(.2,max(0,deadline-time.monotonic())))
                    if not job.done or not job.events or 'error_code' in job.events[-1] or type(job.events[-1].get('exit_code')) is not int:
                        raise Failure('borrowed_execution_unconfirmed',409)
            try:
                active=process_snapshot(sandbox,self.request_timeout)
                baseline={tuple(row) for row in lease['baseline_processes']}
                if active-baseline:raise Failure('borrowed_descendant_processes_remain',409)
            except Failure:raise
            except Exception:raise Failure('borrowed_process_snapshot_unconfirmed',502) from None
            release={'lease_released':True,'scope':'borrowed_task','retained':True,'absence_confirmed':False,
                     'purpose':'task','run_id':lease['run_id'],'task_id':lease['task_id'],
                     'execution_stopped':True,'processes_clear':True,'workspace_policy':'benchmark_managed_workdir_reset'}
            with self.lock,state.mutex:
                record['state']='lease_released'
                self.live.pop(handle,None)
                removed=self.jobs.pop(handle,{})
                self.retained_output_bytes-=sum(j.bytes for j in removed.values() if j is not None)
                for job in removed.values():
                    if job is not None:job.released=True
                self.persist()
                lease.update(status='released',release=release)
                state.persist()
            state.audit('borrowed_task_lease_released',sandbox_id=sid,reason='physical_sandbox_retained')
            return release

        def close(self):
            with self.lock:
                self.stopping=True
                handles=list(self.records)
            failed=[]
            for handle in handles:
                body={'sandbox':handle}
                lease=state.data.get('borrowed',{})
                if handle==lease.get('handle'):
                    body.update(purpose='task',run_id=lease.get('run_id'),task_id=lease.get('task_id'))
                try:self.kill(body)
                except Exception:failed.append(handle)
            return failed

    module.AgentSphereAdapter=BorrowedAdapter
    return BorrowedAdapter

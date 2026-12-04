#!/usr/bin/env python3
"""Fixed-release subprocess boundary. No backend modules enter the console process."""
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sys

APP=Path('/opt/aries-native-backend/releases/concurrent-scripts-20261119-r1/app')
CONFIG=APP.parent/'backend.private.json'
STATE=Path('/opt/aries-native-backend/state')
GRAY='https://agentsandbox-gray.cn-southwest-2.myhuaweicloud.com'
GATEWAY='https://default-sandbox-gateway-gm2daojxmm.agentgateway.cn-southwest-2.huaweicloud-agentnetwork.com'
ID=re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
MAX_CONCURRENCY=200
START_MODES=('independent','barrier')
BATCH_ID=re.compile(r'batch-[a-f0-9]{32}\Z')
PARALLEL_ID=re.compile(r'parallel-([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})-([1-9]|[1-9][0-9]|1[0-9]{2}|200)\Z')
DIGEST=re.compile(r'[a-f0-9]{64}\Z')
PRIVATE_KEY=re.compile(r'(?:secret|password|credential|authorization|api.?key|token|nonce|private|(?:^|_)path(?:$|_)|(?:^|_)directory(?:$|_)|(?:^|_)file(?:$|_)|config|environment|envvars|env_vars)',re.I)
PRIVATE_PATH=re.compile(r'(?<![A-Za-z0-9])/(?:opt|root|home|Users|tmp|private|var|etc|run)(?:/[^\s\"\x27<>\]\[},]*)?')
CAPACITY_FIELDS=('cpu_count','total_memory_mib','available_memory_mib','load_1m')

class RPCError(Exception):
    def __init__(self,code,status=503):self.code,self.status=code,status;super().__init__(code)

def checked(value):
    if not isinstance(value,str) or not ID.fullmatch(value):raise RPCError('invalid_concurrent_job_id',400)
    return value

def selected_pair(value):
    if not isinstance(value,dict) or set(value)!={'template_id','build_id'}:
        raise RPCError('invalid_concurrent_template_selection',400)
    try:return {key:checked(value[key]) for key in ('template_id','build_id')}
    except RPCError:raise RPCError('invalid_concurrent_template_selection',400) from None

def selected_templates(value,architectures):
    if (not isinstance(value,dict) or set(value)-{'x86','arm'}
            or not set(architectures).issubset(value)):
        raise RPCError('invalid_concurrent_template_selection',400)
    return {arch:selected_pair(pair) for arch,pair in value.items()}

def host_capacity_projection(value):
    """Only finite, nonnegative measurements may cross the public boundary."""
    source=value if isinstance(value,dict) else {}
    result={key:None for key in CAPACITY_FIELDS}
    for key in CAPACITY_FIELDS:
        number=source.get(key)
        if type(number) not in (int,float) or number<0 or key=='cpu_count' and type(number) is not int:continue
        try:
            if math.isfinite(number):result[key]=number
        except (OverflowError,ValueError):pass
    return result

def host_capacity():
    """Read a lightweight host snapshot; measurements never cap admission."""
    value={}
    try:value['cpu_count']=os.cpu_count()
    except (OSError,AttributeError):pass
    try:value['load_1m']=os.getloadavg()[0]
    except (OSError,AttributeError,IndexError):pass
    try:
        with Path('/proc/meminfo').open() as stream:raw=stream.read(65537)
        if len(raw)<=65536:
            memory={}
            for line in raw.splitlines():
                match=re.fullmatch(r'(MemTotal|MemAvailable):\s+([0-9]+)\s+kB\s*',line)
                if match:memory[match[1]]=int(match[2])
            for source,target in (('MemTotal','total_memory_mib'),('MemAvailable','available_memory_mib')):
                if source in memory:value[target]=memory[source]/1024
    except (OSError,UnicodeError,ValueError,OverflowError):pass
    return host_capacity_projection(value)

def read_json(path,limit=16<<20):
    path=Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size>limit:raise RPCError('concurrent_backend_evidence_unavailable')
    value=json.loads(path.read_text())
    if not isinstance(value,dict):raise RPCError('concurrent_backend_evidence_invalid')
    return value

def known_secrets(value):
    values=[]
    def walk(obj,private=False):
        if isinstance(obj,dict):
            for k,v in obj.items():walk(v,private or bool(PRIVATE_KEY.search(str(k))))
        elif isinstance(obj,list):
            for v in obj:walk(v,private)
        elif private and isinstance(obj,str) and len(obj)>=6:values.append(obj)
    walk(value)
    return sorted(set(values),key=len,reverse=True)

def clean(value,secrets=(),depth=0):
    if depth>20:return '[OMITTED]'
    if isinstance(value,str):
        for secret in secrets:value=value.replace(secret,'[REDACTED]')
        value=re.sub(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+',r'\1[REDACTED]',value)
        return PRIVATE_PATH.sub('[PRIVATE_PATH]',value)[:16000]
    if value is None or type(value) in (bool,int,float):return value
    if isinstance(value,list):return [clean(v,secrets,depth+1) for v in value[:2000]]
    if isinstance(value,dict):
        return {str(k):clean(v,secrets,depth+1) for k,v in list(value.items())[:1000]
                if not PRIVATE_KEY.search(str(k)) and str(k) not in ('unit','command_env','argv','binding')}
    return None

def artifacts(job):
    result=[]
    for item in (job.get('result') or {}).get('artifacts',[]):
        if not isinstance(item,dict):continue
        digest=item.get('sha256');path=item.get('path');size=item.get('bytes')
        if not isinstance(digest,str) or not DIGEST.fullmatch(digest) or not isinstance(path,str):continue
        parts=PurePosixPath(path).parts
        if not parts or parts[0]!='artifacts' or '..' in parts or '\\' in path or PurePosixPath(path).is_absolute():continue
        name=item.get('name')
        if not isinstance(name,str) or not name or len(name)>256 or any(ord(c)<32 for c in name):name=digest[:12]
        result.append({'id':digest,'sha256':digest,'name':Path(name).name,
                       'bytes':size if type(size) is int and size>=0 else None,
                       'url':'/api/concurrent-replays/jobs/'+checked(job.get('id'))+'/artifacts/'+digest})
    return result[:32]

def public_barrier(value,secrets=()):
    """Bounded evidence projection; absent measurements stay unknown."""
    if (not isinstance(value,dict) or not isinstance(value.get('batch_id'),str)
            or not BATCH_ID.fullmatch(value['batch_id']) or value.get('mode')!='barrier'
            or value.get('status') not in ('preparing','released','aborted')):
        raise RPCError('concurrent_barrier_state_unconfirmed')
    count=value.get('expected');members=value.get('members')
    if type(count) is not int or not 1<=count<=MAX_CONCURRENCY or not isinstance(members,list) or len(members)!=count:
        raise RPCError('concurrent_barrier_state_unconfirmed')
    def timestamp(raw):
        if raw is None:return None
        try:
            if not isinstance(raw,str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)',raw):raise ValueError()
            # Go trims zeroes in RFC3339Nano; Python 3.9 only accepts 3/6
            # fractional digits. Normalize for validation, preserve evidence.
            parsed=re.sub(r'\.(\d+)(?=Z|[+-]\d\d:\d\d$)',lambda m:'.'+(m[1]+'000000')[:6],raw).replace('Z','+00:00')
            if datetime.fromisoformat(parsed).tzinfo is None:raise ValueError()
        except (TypeError,ValueError):raise RPCError('concurrent_barrier_state_unconfirmed') from None
        return raw
    def number(raw,signed=False):
        if raw is None:return None
        try:
            if type(raw) not in (int,float) or not math.isfinite(raw) or not signed and raw<0:raise ValueError()
        except (ValueError,OverflowError):raise RPCError('concurrent_barrier_state_unconfirmed') from None
        return raw
    rows=[];seen=set()
    for member in members:
        if not isinstance(member,dict):raise RPCError('concurrent_barrier_state_unconfirmed')
        jid=checked(member.get('job_id'))
        if jid in seen:raise RPCError('concurrent_barrier_state_unconfirmed')
        seen.add(jid);rows.append({'job_id':jid,'ready_at':timestamp(member.get('ready_at')),
            'harness_run_invoked_at':timestamp(member.get('harness_run_invoked_at')),
            'wait_ms':number(member.get('wait_ms')),'start_offset_ms':number(member.get('start_offset_ms'),True)})
    ready=sum(row['ready_at'] is not None for row in rows)
    observed=sum(row['harness_run_invoked_at'] is not None for row in rows)
    if (type(value.get('ready')) is not int or value['ready']!=ready
            or type(value.get('observed_starts')) is not int or value['observed_starts']!=observed):
        raise RPCError('concurrent_barrier_state_unconfirmed')
    result={key:value[key] for key in ('batch_id','mode','status','expected','ready','observed_starts')}
    result.update({key:timestamp(value.get(key)) for key in ('created_at','deadline_at','release_at')})
    reason=value.get('abort_reason')
    if reason is not None and not isinstance(reason,str):raise RPCError('concurrent_barrier_state_unconfirmed')
    result.update(abort_reason=clean(reason,secrets),start_spread_ms=number(value.get('start_spread_ms')),members=rows)
    if result['status']=='released' and (result['release_at'] is None or ready!=count):raise RPCError('concurrent_barrier_state_unconfirmed')
    if observed==0 and result['start_spread_ms'] is not None:raise RPCError('concurrent_barrier_state_unconfirmed')
    return result

def public_barriers(values,jobs,secrets=()):
    if not isinstance(values,list):raise RPCError('concurrent_barrier_state_unconfirmed')
    result=[];seen=set()
    for value in values:
        item=public_barrier(value,secrets);bid=item['batch_id']
        if bid in seen:raise RPCError('concurrent_barrier_state_unconfirmed')
        seen.add(bid);members={row['job_id'] for row in item['members']}
        if any(job.get('batch_id')==bid and job['id'] not in members for job in jobs):raise RPCError('concurrent_barrier_state_unconfirmed')
        result.append(item)
    return result

def attach_barriers(jobs,barriers,detail=False):
    by_id={row['batch_id']:row for row in barriers}
    for job in jobs:
        value=by_id.get(job.get('batch_id'))
        if value:
            job['batch_barrier']={k:deepcopy(v) for k,v in value.items() if k!='members'}
            if detail:job['batch_barrier']['members']=deepcopy(value['members'])
    return jobs

def read_barriers(backend,jobs,secrets=()):
    ids=sorted({j['batch_id'] for j in jobs if j.get('start_mode')=='barrier'})
    return public_barriers(backend.batch_snapshots(ids),jobs,secrets) if ids else []

def public_job(job,secrets=(),detail=True):
    checked(job.get('id'))
    if job.get('kind')!='ppt_replay' or job.get('sandbox_mode')!='temporary' or job.get('architecture') not in ('x86','arm'):raise RPCError('concurrent_job_scope_unconfirmed',409)
    execution=job.get('execution') or {}
    if execution.get('mode')!='systemd-native-v1' or type(execution.get('slot')) is not int or not 1<=execution['slot']<=MAX_CONCURRENCY:
        raise RPCError('concurrent_job_scope_unconfirmed',409)
    secrets=tuple(secrets)+tuple(x for x in (execution.get('nonce'),) if isinstance(x,str) and x)
    names=('id','name','kind','architecture','sandbox_mode','status','created_at','updated_at','started_at','finished_at',
           'error','progress','sandbox_id','replay_available','profiling')
    value={k:clean(job[k],secrets) for k in names if k in job}
    if 'template_selection' in job:
        value['template_selection']=selected_pair(job['template_selection'])
        snapshot=job.get('template_snapshot') or {}
        value['template_snapshot']={k:clean(snapshot[k],secrets) for k in
            ('template_id','build_id','architecture','image','name','cpu_count','memory_mb','verified_at','harness_compatibility') if k in snapshot}
    if job.get('start_mode','independent') not in START_MODES:raise RPCError('concurrent_job_scope_unconfirmed',409)
    value['start_mode']=job.get('start_mode','independent')
    if value['start_mode']=='barrier':
        if not isinstance(job.get('batch_id'),str) or not BATCH_ID.fullmatch(job['batch_id']):raise RPCError('concurrent_job_scope_unconfirmed',409)
        value['batch_id']=job['batch_id']
    if type(job.get('execution_started')) is bool:value['execution_started']=job['execution_started']
    if job.get('admission_recovery')=='never_started':value['admission_recovery']='never_started'
    value['execution']={'mode':'systemd-native-v1','slot':execution.get('slot')}
    value['artifacts']=clean(artifacts(job),secrets)
    if job.get('started_at'):
        try:
            start=datetime.fromisoformat(job['started_at']);end=datetime.fromisoformat(job['finished_at']) if job.get('finished_at') else datetime.now(timezone.utc)
            value['elapsed_seconds']=max(0,(end-start).total_seconds())
            if job.get('finished_at'):value['duration_seconds']=value['elapsed_seconds']
        except (TypeError,ValueError):pass
    value['duration_scope']='端到端耗时，包含沙箱创建、工具准备、Harness 启动、起跑等待、回放、评分和清理'
    report=job.get('result') or {}
    value['cleanup']={k:report.get(k) for k in ('cleanup_confirmed','native_cleanup_confirmed','adapter_stopped')}
    if detail:
        value['logs']=clean(job.get('logs',[])[-300:],secrets)
        permitted=('schema','suite','job_id','kind','architecture','started_at','finished_at','status','reason','cases',
            'cleanup','cleanup_confirmed','native_cleanup_confirmed','adapter_stopped','execution_completed','execution_stopped',
            'native_run_id','native_summary','performance','model_mode','timing','verifier_egress_isolation','exit_code',
            'profiling','notes','forced_controller_stop','controller_binary_sha256','execution_slot','template_preflight')
        value['result']={k:clean(report[k],secrets) for k in permitted if k in report}
        value['result']['artifacts']=value['artifacts']
    else:
        # Inventory stays compact, while retaining the measurements used by
        # the comparison table. Tool/command rows are fetched only on detail.
        performance=report.get('performance') or {};summary=performance.get('summary') if isinstance(performance,dict) else None
        native=report.get('native_summary') or {};tasks=native.get('tasks',[]) if isinstance(native,dict) else []
        value['result']={'performance':{'summary':clean(summary,secrets)},'native_summary':{'tasks':[
            {k:clean(task[k],secrets) for k in ('task_id','evaluation_score','evaluation_status') if k in task}
            for task in tasks[:64] if isinstance(task,dict)]}}
    return value

def artifact_receipt(state,job_id,digest):
    checked(job_id)
    if not isinstance(digest,str) or not DIGEST.fullmatch(digest):raise RPCError('invalid_artifact_digest',400)
    root=Path(state);folder=root/'jobs'/job_id
    if root.is_symlink() or (root/'jobs').is_symlink() or folder.is_symlink():raise RPCError('concurrent_artifact_forbidden',403)
    job=read_json(folder/'job.json');checked(job.get('id'))
    if job['id']!=job_id or job.get('kind')!='ppt_replay' or job.get('sandbox_mode')!='temporary':raise RPCError('concurrent_job_scope_unconfirmed',409)
    items=[a for a in (job.get('result') or {}).get('artifacts',[]) if isinstance(a,dict) and a.get('sha256')==digest]
    if len(items)!=1:raise RPCError('concurrent_artifact_not_found',404)
    item=items[0];relative=item.get('path')
    if not isinstance(relative,str) or '\\' in relative:raise RPCError('concurrent_artifact_forbidden',403)
    parts=PurePosixPath(relative).parts
    if len(parts)<2 or parts[0]!='artifacts' or '..' in parts or PurePosixPath(relative).is_absolute():raise RPCError('concurrent_artifact_forbidden',403)
    path=folder
    for part in parts:
        path=path/part
        if path.is_symlink():raise RPCError('concurrent_artifact_forbidden',403)
    if not path.is_file() or (folder/'artifacts').resolve() not in path.resolve().parents:raise RPCError('concurrent_artifact_forbidden',403)
    size=path.stat().st_size
    if size>32<<20 or type(item.get('bytes')) is not int or size!=item['bytes']:raise RPCError('concurrent_artifact_size_mismatch',409)
    if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise RPCError('concurrent_artifact_hash_mismatch',409)
    suffix=path.suffix if re.fullmatch(r'\.[A-Za-z0-9]{1,8}',path.suffix) else '.bin'
    return {'path':str(path),'name':digest[:12]+suffix,'sha256':digest,'bytes':size}

def legacy_available(path):
    try:
        fd=os.open(path,os.O_RDWR|getattr(os,'O_NOFOLLOW',0))
        try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        finally:os.close(fd)
        return True,None
    except BlockingIOError:return False,'legacy_native_task_active'
    except OSError:return False,'legacy_execution_guard_unavailable'

def templates(config):
    rows=[]
    for architecture in ('x86','arm'):
        row=(config.get('native_templates') or {}).get(architecture)
        if not isinstance(row,dict):raise RPCError('concurrent_templates_unavailable')
        checked(row.get('template_id'));checked(row.get('build_id'))
        rows.append({'architecture':architecture,'template_id':row['template_id'],'build_id':row['build_id'],
                     'name':row.get('name') or '固定 PPT 回放模板 · '+architecture,
                     'cpu_count':row.get('cpu_count'),'memory_mb':row.get('memory_mb')})
    return rows

def dispatch(request,backend,config,legacy_lock):
    if not isinstance(request,dict):raise RPCError('invalid_concurrent_rpc_request',400)
    action=request.get('action');allowed={'inventory':set(),'submit':{'job_id','architecture','template_selection'},'submit_batch':{'jobs','start_mode'},
        'get_jobs':{'job_ids'},'get_job':{'job_id'},
        'cancel':{'job_id'},'reconcile':{'job_id'},'artifact':{'job_id','digest'}}
    if action not in allowed:raise RPCError('invalid_concurrent_rpc_request',400)
    required=allowed[action]-({'start_mode'}if action=='submit_batch'else {'template_selection'}if action=='submit'else set())
    if set(request)-({'action'}|allowed[action]) or not required.issubset(request):raise RPCError('invalid_concurrent_rpc_request',400)
    secrets=known_secrets(config)
    if action=='inventory':
        if any(p.is_symlink() or not (p/'job.json').is_file() for p in backend.jobs.iterdir() if p.is_dir() or p.is_symlink()):
            raise RPCError('concurrent_backend_ownership_incomplete')
        snapshot=backend.inventory_snapshot()
        if not isinstance(snapshot,dict) or not isinstance(snapshot.get('jobs'),list):raise RPCError('concurrent_slot_state_unconfirmed')
        occupied=snapshot.get('occupied')
        if (not isinstance(occupied,(list,set,tuple)) or any(type(n) is not int or not 1<=n<=MAX_CONCURRENCY for n in occupied)
                or len(set(occupied))!=len(occupied)):raise RPCError('concurrent_slot_state_unconfirmed')
        busy=set(occupied);jobs=snapshot['jobs'];occupied_ids=snapshot.get('occupied_job_ids')
        by_id={}
        for job in jobs:
            if not isinstance(job,dict):raise RPCError('concurrent_slot_state_unconfirmed')
            jid=checked(job.get('id'))
            if jid in by_id:raise RPCError('concurrent_slot_state_unconfirmed')
            by_id[jid]=job
        if (not isinstance(occupied_ids,list) or any(not isinstance(jid,str) for jid in occupied_ids)
                or len(occupied_ids)!=len(set(occupied_ids)) or not set(occupied_ids).issubset(by_id)):
            raise RPCError('concurrent_slot_state_unconfirmed')
        occupied_ids=set(occupied_ids)
        occupied_slots=set()
        for jid in occupied_ids:
            slot=(by_id[jid].get('execution') or {}).get('slot')
            if type(slot) is not int or not 1<=slot<=MAX_CONCURRENCY:raise RPCError('concurrent_slot_state_unconfirmed')
            occupied_slots.add(slot)
        if occupied_slots!=busy:raise RPCError('concurrent_slot_state_unconfirmed')
        ordered=sorted(jobs,key=lambda j:j.get('created_at',''),reverse=True)
        # Old long-running or uncertain workers must remain visible even after
        # more than 200 newer jobs have completed. Reuse the occupancy scan.
        selected=[j for j in ordered if j['id'] in occupied_ids]
        selected.extend([j for j in ordered if j['id'] not in occupied_ids][:200])
        snapshots=snapshot.get('batches',[])
        if not isinstance(snapshots,list) or any(not isinstance(row,dict) for row in snapshots):raise RPCError('concurrent_barrier_state_unconfirmed')
        selected_batches={j.get('batch_id') for j in selected if j.get('start_mode')=='barrier'}
        barriers=public_barriers([row for row in snapshots if row.get('batch_id') in selected_batches],selected,secrets)
        public=attach_barriers([public_job(j,secrets,False) for j in selected],barriers)
        okay,reason=legacy_available(legacy_lock)
        return {'available':okay and len(busy)<MAX_CONCURRENCY,
                'reason':reason or ('concurrent_capacity_occupied' if len(busy)==MAX_CONCURRENCY else None),
                'max_concurrency':MAX_CONCURRENCY,'templates':clean(templates(config),secrets),
                'slots':[{'slot':n,'occupied':n in busy} for n in range(1,MAX_CONCURRENCY+1)],
                'occupied_job_ids':sorted(occupied_ids),'jobs':public,'barriers':barriers,
                'host_capacity':host_capacity()}
    if action=='get_jobs':
        ids=request['job_ids']
        if (not isinstance(ids,list) or not 1<=len(ids)<=MAX_CONCURRENCY
                or any(not isinstance(jid,str) for jid in ids) or len(set(ids))!=len(ids)):
            raise RPCError('invalid_concurrent_rpc_request',400)
        for jid in ids:checked(jid)
        jobs=[];missing=[]
        # Serialize this observation with all reservations and launches. The
        # bridge additionally requires its durable dispatch-settled evidence
        # before treating these absent IDs as a negative submission receipt.
        with backend.admission():
            for jid in ids:
                try:job=backend.get(jid)
                except FileNotFoundError:
                    folder=backend.jobs/jid
                    if folder.exists() or folder.is_symlink():raise RPCError('concurrent_backend_ownership_incomplete') from None
                    missing.append(jid);continue
                if not isinstance(job,dict) or job.get('id')!=jid:raise RPCError('concurrent_job_scope_unconfirmed',409)
                jobs.append(public_job(job,secrets,False))
        barriers=read_barriers(backend,jobs,secrets)
        return {'jobs':attach_barriers(jobs,barriers),'barriers':barriers,'missing_ids':missing,'not_started_ids':list(missing)}
    if action=='submit_batch':
        items=request['jobs']
        start_mode=request.get('start_mode','independent')
        if start_mode not in START_MODES:raise RPCError('invalid_concurrent_start_mode',400)
        if not isinstance(items,list) or not 1<=len(items)<=MAX_CONCURRENCY:raise RPCError('invalid_concurrent_rpc_request',400)
        batch_id=None
        for index,item in enumerate(items,1):
            if not isinstance(item,dict) or set(item)-{'job_id','architecture','template_selection'} or not {'job_id','architecture'}.issubset(item):raise RPCError('invalid_concurrent_rpc_request',400)
            if 'template_selection' in item:selected_pair(item['template_selection'])
            jid=checked(item['job_id']);match=PARALLEL_ID.fullmatch(jid)
            if not match or int(match[2])!=index or batch_id not in (None,match[1]):raise RPCError('invalid_concurrent_job_id',400)
            batch_id=match[1]
            if item['architecture'] not in ('x86','arm'):raise RPCError('architecture_not_allowed',400)
        receipt=backend.submit_batch(items,start_mode=start_mode)
        if not isinstance(receipt,dict) or not isinstance(receipt.get('jobs'),list) or not isinstance(receipt.get('submissions'),list):
            raise RPCError('concurrent_submission_unconfirmed')
        expected={item['job_id']:item['architecture'] for item in items};jobs={};submissions={}
        selections={item['job_id']:item.get('template_selection') for item in items}
        for job in receipt['jobs']:
            jid=job.get('id') if isinstance(job,dict) else None
            if jid not in expected or jid in jobs or job.get('architecture')!=expected[jid]:raise RPCError('concurrent_submission_unconfirmed')
            if job.get('template_selection')!=selections[jid]:raise RPCError('concurrent_submission_unconfirmed')
            jobs[jid]=public_job(job,secrets,False)
            if jobs[jid]['start_mode']!=start_mode:raise RPCError('concurrent_submission_unconfirmed')
        for row in receipt['submissions']:
            jid=row.get('id') if isinstance(row,dict) else None
            if (jid not in expected or jid in submissions or row.get('architecture')!=expected[jid]
                    or row.get('state') not in ('submitted','unknown','not_started')
                    or row['state']=='submitted' and jid not in jobs
                    or row['state']=='not_started' and jid in jobs):raise RPCError('concurrent_submission_unconfirmed')
            state=row['state']
            submissions[jid]={'id':jid,'architecture':row['architecture'],'state':state,
                              'error':None if state=='submitted' else 'submission_ack_unconfirmed'
                              if state=='unknown' else 'submission_not_started'}
        if set(submissions)!=set(expected):raise RPCError('concurrent_submission_unconfirmed')
        barriers=read_barriers(backend,list(jobs.values()),secrets)
        return {'jobs':attach_barriers(list(jobs.values()),barriers),'submissions':list(submissions.values()),'barriers':barriers}
    job_id=checked(request.get('job_id'))
    if action=='submit':
        if not PARALLEL_ID.fullmatch(job_id):raise RPCError('invalid_concurrent_job_id',400)
        if request['architecture'] not in ('x86','arm'):raise RPCError('architecture_not_allowed',400)
        extra={'template_selection':selected_pair(request['template_selection'])} if 'template_selection' in request else {}
        job=backend.submit(job_id,request['architecture'],**extra)
        if (not isinstance(job,dict) or job.get('id')!=job_id or job.get('architecture')!=request['architecture']
                or job.get('template_selection')!=extra.get('template_selection')):
            raise RPCError('concurrent_submission_unconfirmed')
        return public_job(job,secrets)
    try:job=backend.get(job_id)
    except FileNotFoundError:raise RPCError('concurrent_job_not_found',404) from None
    public_job(job,secrets,False)  # Validate historical job scope before actions.
    if action=='get_job':return attach_barriers([public_job(job,secrets)],read_barriers(backend,[job],secrets),True)[0]
    if action=='cancel':
        job=backend.cancel(job_id)
        return attach_barriers([public_job(job,secrets)],read_barriers(backend,[job],secrets),True)[0]
    if action=='reconcile':
        receipt=backend.reconcile(job_id)
        return {k:clean(receipt[k],secrets) for k in ('schema','status','code','checked_at','checks','historical_evidence_unchanged','deleted_sandboxes','terminated_processes','scope') if k in receipt}
    return artifact_receipt(backend.state,job_id,request['digest'])

def main():
    try:
        raw=sys.stdin.buffer.read((256<<10)+1)
        if len(raw)>256<<10:raise RPCError('invalid_concurrent_rpc_request',400)
        request=json.loads(raw)
        if sys.platform!='linux':raise RPCError('concurrent_backend_host_unavailable')
        config=read_json(CONFIG,1<<20)
        if config.get('api_url')!=GRAY or config.get('gateway_url')!=GATEWAY:raise RPCError('concurrent_backend_endpoint_unconfirmed')
        profile=read_json((config.get('native') or {}).get('ppt_profile',''),1<<20)
        if profile.get('workload')!='llm-development-pptx-v1' or profile.get('placement')!='external' or profile.get('model',{}).get('mode')!='replay':raise RPCError('concurrent_replay_profile_unconfirmed')
        sys.path.insert(0,str(APP))
        from native_backend import Backend, GLOBAL_LOCK
        if Path(sys.modules['native_backend'].__file__).resolve()!=APP/'native_backend.py':raise RPCError('concurrent_backend_release_unconfirmed')
        result=dispatch(request,Backend(CONFIG,STATE),config,GLOBAL_LOCK)
        response={'ok':True,'result':result}
    except RPCError as exc:response={'ok':False,'error':exc.code,'status':exc.status}
    except Exception:response={'ok':False,'error':'concurrent_backend_request_unconfirmed','status':503}
    encoded=json.dumps(response,ensure_ascii=False,allow_nan=False)
    if len(encoded.encode())>8<<20:encoded=json.dumps({'ok':False,'error':'concurrent_backend_response_too_large','status':503})
    print(encoded)

if __name__=='__main__':main()
